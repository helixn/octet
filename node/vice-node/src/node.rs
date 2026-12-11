//! vicd — Vice City testnet node (Phase 2c+2d): chain store, mempool,
//! JSON-RPC, P2P broadcast/sync. Single-threaded consensus state; threads
//! are I/O only. Testnet consensus params by default (--mainnet switches to
//! the v0.3 genesis profile, 4 GiB light-path cache).
use std::collections::HashMap;
use std::io::{BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use vice_core::addr::vk_from_bytes;
use vice_core::checkpoint::Checkpoint;
use vice_core::tx::{merkle_root, validate_block, Block, BlockHeader,
                    Transaction, UtxoSet};
use vice_core::{block_seed, gen_cache, Params};

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs()
}

/// Deep-reorg cap without a checkpoint (VC/checkpoint/1, docs/pow.md §7):
/// a candidate chain that rewrites more than this many tip blocks and does
/// NOT cross a validated checkpoint is rejected outright. The cap is pure
/// fork-choice hygiene — it bounds how far a sudden majority-hashrate rewrite
/// can reach before operators notice; crossing a finalized checkpoint lifts
/// the cap (that rewrite is impossible anyway — the checkpointed block must
/// match by definition, so everything beyond it stays allowed).
pub const MAX_REORG_DEPTH: usize = 500;

// ---- shielded-parcel relay journal -----------------------------------------
// Parcel wire format (fixed 2548 B):
//   [0..4)     magic "VCP1"
//   [4..236)   payment (232 B): envelope digests at 128..160 and 192..224
//   [236..1392)  envelope 0 (1156 B)
//   [1392..2548) envelope 1 (1156 B)
// The digest scheme (domain-separated BLAKE2b-256, 4-byte-LE length
// prefixes) lives in vice_core::pool so the pool, the envelope binding and
// the predicate share ONE implementation.
pub(crate) const PARCEL_LEN: usize = vice_core::pool::PARCEL_LEN;
const PARCEL_MAX_RECORDS: usize = 65536;

#[cfg(test)]
pub(crate) fn envelope_digest(env: &[u8]) -> [u8; 32] {
    vice_core::pool::envelope_digest(env)
}

/// Strict parcel validation (no journal side effects) — callable from tests.
pub(crate) fn validate_parcel(bytes: &[u8]) -> Result<(), String> {
    vice_core::pool::validate_parcel(bytes)
}

pub struct NodeState {
    params: Params,
    jobs: HashMap<String, Block>,
    note_tree: vice_core::notes::NoteMerkleTree,
    spent_nullifiers: std::collections::HashSet<String>,
    /// Tier-3 shielded pool: tree + root window + nullifiers + budget.
    /// Rebuilt ONLY from the canonical chain (apply_unchecked replay) —
    /// never persisted separately, so a reorg can never desync it.
    pool: vice_core::pool::PoolState,
    /// Explicit testnet dry-run mode, fixed before replay of the chain.
    pool_no_verify: bool,
    datadir: PathBuf,
    cache: Vec<Vec<u8>>,
    seed_epoch: Vec<u8>,
    blocks: Vec<Block>,
    utxo: UtxoSet,
    mempool: HashMap<String, Transaction>,
    /// Candidate blocks whose parent is not in the canonical chain yet
    /// (M1 orphan stash, bounded): lets a heavier fork arrive out of order
    /// and still win the cumulative-work comparison.
    orphans: HashMap<String, Block>, // block id -> block
    miner_commit: String,
    peers: Vec<String>,
    /// Shielded-parcel relay journal: fixed 2548-byte records, append-only.
    shielded_parcels: Vec<Vec<u8>>,
    shielded_index: HashMap<Vec<u8>, u32>, // raw bytes -> 1-based sequence
    // ---- checkpoint finality (VC/checkpoint/1) -----------------------------
    /// Configured signer verification keys as hex (signer index == position).
    /// Empty ⇒ the feature is inert: submissions are rejected, nothing to
    /// enforce, but the RPC routes still answer.
    checkpoint_signers: Vec<String>,
    /// Pre-parsed signer keys (validated once at open).
    checkpoint_vks: Vec<[u8; vice_core::addr::VK_LEN]>,
    /// Quorum size: a checkpoint is FINALIZED once this many distinct
    /// configured signers have signatures that verify.
    checkpoint_threshold: usize,
    /// The stored checkpoint set (strictly increasing heights; may contain
    /// partial, not-yet-finalized entries collected via RPC/peers).
    checkpoints: Vec<Checkpoint>,
}

impl NodeState {
    pub fn new(params: Params, datadir: PathBuf, miner_commit: String,
           peers: Vec<String>) -> Self {
        Self::open(params, datadir, miner_commit, peers, false).expect("open node")
    }

    pub fn open(params: Params, datadir: PathBuf, miner_commit: String,
                peers: Vec<String>, pool_no_verify: bool) -> Result<Self, String> {
        Self::open_cfg(params, datadir, miner_commit, peers, pool_no_verify,
                       Vec::new(), 0)
    }

    /// Open with checkpoint finality configured. `checkpoint_signers` are
    /// hex ML-DSA-65 verification keys (index = signer index used by the
    /// RPC/CLI). An empty signer list makes the feature inert.
    #[allow(clippy::too_many_arguments)]
    pub fn open_cfg(params: Params, datadir: PathBuf, miner_commit: String,
                    peers: Vec<String>, pool_no_verify: bool,
                    checkpoint_signers: Vec<String>,
                    checkpoint_threshold: usize) -> Result<Self, String> {
        std::fs::create_dir_all(&datadir).map_err(|e| format!("node data directory: {e}"))?;
        // signer keys are validated ONCE at open — every later path may
        // assume they parse
        let mut checkpoint_vks = Vec::with_capacity(checkpoint_signers.len());
        for (i, hex_vk) in checkpoint_signers.iter().enumerate() {
            let raw = hex::decode(hex_vk)
                .map_err(|e| format!("checkpoint signer {i}: bad hex vk: {e}"))?;
            if vk_from_bytes(&raw).is_none() {
                return Err(format!(
                    "checkpoint signer {i}: not a {}-byte ML-DSA-65 vk",
                    vice_core::addr::VK_LEN
                ));
            }
            let mut vk = [0u8; vice_core::addr::VK_LEN];
            vk.copy_from_slice(&raw);
            checkpoint_vks.push(vk);
        }
        if !checkpoint_vks.is_empty()
            && !(1..=checkpoint_vks.len()).contains(&checkpoint_threshold)
        {
            return Err(format!(
                "checkpoint threshold {checkpoint_threshold} is outside 1..{} \
                 (configured signers)",
                checkpoint_vks.len()
            ));
        }
        let seed_epoch =
            vice_core::epoch_seed(0, &[0x11u8; 32]);
        let cache =
            gen_cache(&seed_epoch, params.profile.cache_words);
        let mut st = NodeState {
            params,
            jobs: HashMap::new(),
            note_tree: vice_core::notes::NoteMerkleTree::new(),
            spent_nullifiers: std::collections::HashSet::new(),
            pool: vice_core::pool::PoolState::new(&[0u8; 32]),
            pool_no_verify,
            datadir,
            cache,
            seed_epoch,
            blocks: Vec::new(),
            utxo: UtxoSet::new(),
            mempool: HashMap::new(),
            orphans: HashMap::new(),
            miner_commit,
            peers,
            shielded_parcels: Vec::new(),
            shielded_index: HashMap::new(),
            checkpoint_signers,
            checkpoint_vks,
            checkpoint_threshold,
            checkpoints: Vec::new(),
        };
        // load_or_genesis seeds the pool scope from the genesis block id
        // before the first replay step
        st.load_or_genesis()?;
        st.load_shielded_journal();
        st.load_checkpoints()?;
        Ok(st)
    }

    fn chain_path(&self) -> PathBuf {
        self.datadir.join("chain.jsonl")
    }

    fn shielded_path(&self) -> PathBuf {
        self.datadir.join("shielded_parcels.bin")
    }

    fn load_or_genesis(&mut self) -> Result<(), String> {
        if self.chain_path().exists() {
            let raw = std::fs::read_to_string(self.chain_path())
                .map_err(|e| format!("read chain: {e}"))?;
            for (index, line) in raw.lines().enumerate() {
                let block: Block = serde_json::from_str(line)
                    .map_err(|e| format!("read chain line {}: {e}", index + 1))?;
                if index == 0 {
                    if block.touches_pool() {
                        return Err("the genesis block cannot carry a pool operation".into());
                    }
                    // pool scope binds to the genesis block id (SPEC-v2)
                    self.pool =
                        vice_core::pool::PoolState::new(&block.block_id());
                }
                if block.touches_pool() && !self.pool_no_verify {
                    self.validate_and_apply(&block)
                        .map_err(|e| format!("saved pool block {} rejected: {e}", block.header.height))?;
                } else {
                    self.apply_unchecked(&block);
                }
            }
            if self.blocks.is_empty() {
                return Err("the saved chain is empty".into());
            }
            println!(
                "chain loaded: {} blocks, tip {}",
                self.blocks.len(),
                self.tip_hash()
            );
            return Ok(());
        }
        // Pinned genesis (gate K4): identical on every node — fixed
        // timestamp, unspendable coinbase commit (no vk maps to all-zero
        // digest). The miner's first reward arrives in block 1's coinbase.
        let subsidy = vice_core::params::subsidy_at(&self.params, 0);
        // A FRESH genesis already respects the reserve rule when activation
        // is 0 (existing datadirs keep their pinned genesis in chain.jsonl;
        // the default activation is dormant, so byte-compat holds there).
        let share = vice_core::params::reserve_share(&self.params, 0);
        let mut cb_outputs = vec![vice_core::tx::TxOut {
            commit: hex::encode([0u8; 32]),
            amount: subsidy - share,
            note_commit: None,
            pool_out: None,
        }];
        if share > 0 {
            cb_outputs.push(vice_core::tx::TxOut {
                commit: hex::encode(self.params.reserve_address),
                amount: share,
                note_commit: None,
                pool_out: None,
            });
        }
        let coinbase = Transaction {
            version: 1,
            inputs: vec![vice_core::tx::TxIn {
                prev_txid: vice_core::tx::coinbase_prev_txid(0),
                out_index: 0,
                vk: Vec::new(),
                sig: Vec::new(),
                note_spend: None,
                proof_spend: None,
            }],
            outputs: cb_outputs,
            offer: None,
            pool_payment: None,
            pool_receipt: None,
        };
        let txids: Vec<[u8; 32]> = vec![coinbase.txid()];
        let header = BlockHeader {
            version: 1,
            height: 0,
            prev_hash: hex::encode([0u8; 32]),
            merkle_root: hex::encode(merkle_root(&txids)),
            timestamp: 0, // pinned (gate K4) — genesis must be identical everywhere
            target: hex::encode(self.params.target),
            seed_block: hex::encode(block_seed(&[0u8; 32], 0)),
            note_root: hex::encode([0u8; 32]),
            nonce: 0,
            solution: hex::encode([0u8; 32]),
        };
        let genesis = Block { header, txs: vec![coinbase] };
        // pool scope binds to the genesis block id (SPEC-v2)
        self.pool = vice_core::pool::PoolState::new(&genesis.block_id());
        self.apply_unchecked(&genesis);
        self.persist(&genesis);
        println!(
            "genesis created: height 0, tip {}",
            self.tip_hash()
        );
        Ok(())
    }

    /// Tier 2 note updates: commits → tree, consumed nullifiers → pool.
    /// Used by BOTH accept_block and the chain replay (load_or_genesis).
    fn apply_note_updates(&mut self, block: &Block) {
        for tx in &block.txs {
            for out in &tx.outputs {
                if let Some(nc) = &out.note_commit {
                    if let Ok(raw) = hex::decode(nc) {
                        if raw.len() == 32 {
                            let mut c = [0u8; 32];
                            c.copy_from_slice(&raw);
                            self.note_tree.push(c);
                        }
                    }
                }
            }
            for input in &tx.inputs {
                if let Some(ns) = &input.note_spend {
                    self.spent_nullifiers
                        .insert(hex::encode(ns.opening.nullifier()));
                }
            }
        }
    }

    /// Tier 3 pool updates: journal-derived nullifier burns, tree pushes
    /// and budget deltas — re-derived from the block's txs (never from
    /// cached side state), so replay IS the source of truth (M1 reorg rule:
    /// the pool is rebuilt by the SAME replay as everything else).
    /// MUST run after the block's outputs are in `utxo` and before its
    /// inputs are spent (a deposit may consume an output of the same
    /// block; its conservation needs the pre-spend amounts).
    fn apply_pool_updates(&mut self, block: &Block) {
        let mut touched = false;
        for tx in block.txs.iter().skip(1) {
            let tin = self.transparent_in_total(tx);
            if let Some(plan) =
                vice_core::pool::check_pool_tx(tx, &self.pool,
                    &std::collections::HashSet::new(), tin)
                    .expect("canonical pool tx")
            {
                self.pool.apply(&plan).expect("canonical pool plan");
                touched = true;
            }
        }
        self.pool.after_block(touched);
    }

    fn apply_unchecked(&mut self, block: &Block) {
        for tx in &block.txs {
            let txid_hex = hex::encode(tx.txid());
            for (idx, out) in tx.outputs.iter().enumerate() {
                if out.note_commit.is_some() || out.pool_out.is_some() {
                    continue; // note/pool outputs live in their own trees
                }
                self.utxo.insert(
                    (txid_hex.clone(), idx as u32),
                    (out.commit.clone(), out.amount),
                );
            }
        }
        self.apply_pool_updates(block);
        for tx in &block.txs {
            for input in &tx.inputs {
                if input.note_spend.is_some() || input.proof_spend.is_some() {
                    continue;
                }
                if !tx.is_coinbase() {
                    self.utxo
                        .remove(&(input.prev_txid.clone(), input.out_index));
                }
            }
        }
        self.apply_note_updates(block);
        self.blocks.push(block.clone());
    }

    fn persist(&self, block: &Block) {
        use std::io::Write as IoWrite;
        let mut f = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.chain_path())
            .expect("open chain");
        writeln!(f, "{}", serde_json::to_string(block).expect("serialize"))
            .expect("append");
    }

    /// Load the shielded-parcel journal (fixed-size 2548-byte records).
    /// A trailing partial record (torn append) is ignored, never replayed.
    fn load_shielded_journal(&mut self) {
        let Ok(raw) = std::fs::read(self.shielded_path()) else { return };
        for chunk in raw.chunks(PARCEL_LEN) {
            if chunk.len() != PARCEL_LEN {
                eprintln!(
                    "shielded journal: ignoring trailing partial record \
                     ({} B)",
                    chunk.len()
                );
                break;
            }
            let rec = chunk.to_vec();
            let seq = self.shielded_parcels.len() as u32 + 1;
            self.shielded_index.entry(rec.clone()).or_insert(seq);
            self.shielded_parcels.push(rec);
        }
        if !self.shielded_parcels.is_empty() {
            println!(
                "shielded journal loaded: {} parcels",
                self.shielded_parcels.len()
            );
        }
    }

    /// Validate, deduplicate and append a parcel. Returns its 1-based sequence.
    pub fn accept_shielded_parcel(&mut self, raw: Vec<u8>)
                                  -> Result<u32, String> {
        validate_parcel(&raw)?;
        if let Some(&seq) = self.shielded_index.get(&raw) {
            return Ok(seq); // exact duplicate: return the original sequence
        }
        if self.shielded_parcels.len() >= PARCEL_MAX_RECORDS {
            return Err(format!(
                "shielded journal full ({PARCEL_MAX_RECORDS} records)"
            ));
        }
        use std::io::Write as IoWrite;
        let mut f = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(self.shielded_path())
            .map_err(|e| format!("cannot open parcel journal: {e}"))?;
        f.write_all(&raw).map_err(|e| format!("journal append: {e}"))?;
        let seq = self.shielded_parcels.len() as u32 + 1;
        self.shielded_index.insert(raw.clone(), seq);
        self.shielded_parcels.push(raw);
        Ok(seq)
    }

    #[allow(dead_code)]
    fn tip(&self) -> Option<&Block> {
        self.blocks.last()
    }

    // ---- checkpoint finality (VC/checkpoint/1) ------------------------------

    fn checkpoints_path(&self) -> PathBuf {
        self.datadir.join("checkpoints.json")
    }

    /// Load the stored checkpoint set and VALIDATE it against the
    /// configured signer keys (sigs verify, heights strictly increasing,
    /// hashes well-formed) — never load unvalidated. Partial entries (below
    /// threshold) are legal; they simply are not enforced yet.
    fn load_checkpoints(&mut self) -> Result<(), String> {
        let path = self.checkpoints_path();
        if !path.exists() {
            return Ok(());
        }
        if self.checkpoint_vks.is_empty() {
            return Err(
                "checkpoints.json exists but no signer keys are configured \
                 (start with --checkpoint-keys PATH or remove the file)"
                    .into(),
            );
        }
        let raw = std::fs::read_to_string(&path)
            .map_err(|e| format!("read checkpoints: {e}"))?;
        let cps: Vec<Checkpoint> = serde_json::from_str(&raw)
            .map_err(|e| format!("read checkpoints: {e}"))?;
        vice_core::checkpoint::validate_sigs(&cps, &self.checkpoint_vks)
            .map_err(|e| format!("stored checkpoint rejected: {e}"))?;
        let finalized = cps.iter().filter(|c| self.ck_finalized(c)).count();
        println!(
            "checkpoints loaded: {} entries, {finalized} finalized \
             (threshold {} of {})",
            cps.len(),
            self.checkpoint_threshold,
            self.checkpoint_vks.len()
        );
        self.checkpoints = cps;
        // the boot path is an enforcement point too: a chain that already
        // contradicts a finalized checkpoint must not boot (switch guard)
        self.enforce_checkpoints_on_canon()
    }

    /// Atomic rewrite of the checkpoint store (temp file + rename, the same
    /// pattern as the chain rewrite after a reorg).
    fn persist_checkpoints(&self) -> Result<(), String> {
        let suffix = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_nanos();
        let path = self.checkpoints_path();
        let temp = path.with_extension(format!("ck-{}-{suffix}.tmp", std::process::id()));
        let mut f = std::fs::File::create_new(&temp)
            .map_err(|e| format!("checkpoint write: {e}"))?;
        let write = (|| -> std::io::Result<()> {
            serde_json::to_writer(&mut f, &self.checkpoints)?;
            f.sync_all()?;
            drop(f);
            std::fs::rename(&temp, &path)
        })();
        if write.is_err() {
            let _ = std::fs::remove_file(&temp);
        }
        write.map_err(|e| format!("checkpoint write: {e}"))
    }

    /// A checkpoint is finalized when at least `checkpoint_threshold`
    /// DISTINCT configured signers have signatures verifying over its
    /// digest. Never finalized without configured keys (inert mode).
    fn ck_finalized(&self, cp: &Checkpoint) -> bool {
        !self.checkpoint_vks.is_empty()
            && vice_core::checkpoint::valid_sig_count(cp, &self.checkpoint_vks)
                >= self.checkpoint_threshold
    }

    fn ck_finalized_at(&self, height: u64) -> Option<&Checkpoint> {
        self.checkpoints
            .iter()
            .find(|c| c.height == height && self.ck_finalized(c))
    }

    /// The canonical chain (already loaded/switched) must not contradict a
    /// finalized checkpoint at any height it already covers.
    fn enforce_checkpoints_on_canon(&self) -> Result<(), String> {
        for cp in &self.checkpoints {
            if !self.ck_finalized(cp) {
                continue;
            }
            if let Some(block) = self.blocks.get(cp.height as usize) {
                if !block.block_id_hex().eq_ignore_ascii_case(&cp.hash) {
                    return Err(format!(
                        "chain contradicts checkpoint at height {}",
                        cp.height
                    ));
                }
            }
        }
        Ok(())
    }

    /// Fork-choice gate (consider_reorg). `fork_point` is the first
    /// candidate index (== number of retained canonical blocks), `chain`
    /// the candidate blocks. Rejects (1) any candidate whose block at a
    /// finalized checkpoint's height is not the checkpointed hash, when the
    /// candidate reaches beyond that height
    /// (fork_point <= cp.height < candidate_len), and (2) any reorg deeper
    /// than MAX_REORG_DEPTH that does not cross a validated checkpoint.
    fn checkpoint_gate(&self, fork_point: usize, chain: &[Block]) -> Result<(), String> {
        let candidate_len = fork_point + chain.len();
        let mut crosses_checkpoint = false;
        for cp in &self.checkpoints {
            if !self.ck_finalized(cp) {
                continue;
            }
            let h = cp.height as usize;
            if fork_point <= h && h < candidate_len {
                crosses_checkpoint = true;
                let candidate_block = &chain[h - fork_point];
                if !candidate_block.block_id_hex().eq_ignore_ascii_case(&cp.hash) {
                    return Err(format!(
                        "chain contradicts checkpoint at height {}",
                        cp.height
                    ));
                }
            }
        }
        // reorg depth = old tip height (blocks.len()-1) minus fork point
        let depth = self.blocks.len().saturating_sub(fork_point + 1);
        if !crosses_checkpoint && depth > MAX_REORG_DEPTH {
            return Err(format!(
                "reorg deeper than MAX_REORG_DEPTH ({MAX_REORG_DEPTH}) without checkpoint \
                 (depth {depth})"
            ));
        }
        Ok(())
    }

    /// Accept-block guard: a block EXTENDING the tip directly (RPC/P2P tip
    /// extension, reorg replay, mempool mining) at a finalized checkpoint's
    /// height must BE the checkpointed block.
    fn checkpoint_append_guard(&self, block: &Block) -> Result<(), String> {
        let height = self.blocks.len() as u64;
        if let Some(cp) = self.ck_finalized_at(height) {
            if !cp.hash.eq_ignore_ascii_case(&block.block_id_hex()) {
                return Err(format!(
                    "chain contradicts checkpoint at height {}",
                    cp.height
                ));
            }
        }
        Ok(())
    }

    /// POST /api/checkpoint path: validate ONE signature under the
    /// configured vk at `index`, merge idempotently into the stored set,
    /// finalize + persist once the quorum is reached.
    pub fn submit_checkpoint_sig(&mut self, height: u64, hash: &str,
                                 index: u8, sig_hex: &str)
                                 -> Result<serde_json::Value, String> {
        if self.checkpoint_vks.is_empty() {
            return Err(
                "checkpoint finality is not configured (no signer keys on \
                 this node — run with --checkpoint-keys)"
                    .into(),
            );
        }
        let hash = hash.trim().to_ascii_lowercase();
        if vice_core::checkpoint::parse_hash(&hash).is_none() {
            return Err("checkpoint hash must be a 64-hex block hash".into());
        }
        let vk_bytes = self.checkpoint_vks.get(index as usize).ok_or_else(|| {
            format!(
                "signer index {index} out of range ({} signers configured)",
                self.checkpoint_vks.len()
            )
        })?;
        let vk = vk_from_bytes(vk_bytes).expect("signer keys validated at open");
        let sig = hex::decode(sig_hex.trim())
            .map_err(|e| format!("checkpoint sig must be hex: {e}"))?;
        let digest = vice_core::checkpoint::checkpoint_digest(
            height,
            &vice_core::checkpoint::parse_hash(&hash).expect("checked above"),
        );
        if !vice_core::addr::verify(&vk, &digest, &sig) {
            return Err(format!("bad checkpoint signature for signer {index}"));
        }
        let sig_hex = sig_hex.trim().to_ascii_lowercase();
        // idempotent merge into the stored set
        let was_finalized = self
            .checkpoints
            .iter()
            .find(|c| c.height == height)
            .is_some_and(|c| self.ck_finalized(c));
        if let Some(cp) = self.checkpoints.iter_mut().find(|c| c.height == height) {
            if !cp.hash.eq_ignore_ascii_case(&hash) {
                return Err(format!(
                    "checkpoint at height {height} already pins a different hash \
                     ({})",
                    cp.hash
                ));
            }
            cp.sigs.insert(index, sig_hex);
        } else {
            if let Some(last) = self.checkpoints.last() {
                if height <= last.height {
                    return Err(format!(
                        "checkpoint height {height} must exceed the last \
                         stored checkpoint height {} (one checkpoint per \
                         height, strictly increasing)",
                        last.height
                    ));
                }
            }
            self.checkpoints.push(Checkpoint {
                height,
                hash: hash.clone(),
                sigs: [(index, sig_hex)].into_iter().collect(),
            });
        }
        let cp = self
            .checkpoints
            .iter()
            .find(|c| c.height == height)
            .expect("just stored");
        let finalized = self.ck_finalized(cp);
        let newly_finalized = finalized && !was_finalized;
        self.persist_checkpoints()?;
        if newly_finalized {
            if let Some(block) = self.blocks.get(height as usize) {
                if !block.block_id_hex().eq_ignore_ascii_case(&hash) {
                    eprintln!(
                        "warning: finalized checkpoint at height {height} does \
                         not match the canonical block — every competing fork \
                         or replacement at this height is now rejected"
                    );
                }
            }
            println!(
                "checkpoint FINALIZED: height {height} hash {} \
                 ({} valid sigs, threshold {})",
                hash,
                vice_core::checkpoint::valid_sig_count(cp, &self.checkpoint_vks),
                self.checkpoint_threshold
            );
        }
        Ok(serde_json::json!({
            "accepted": true,
            "height": height,
            "hash": hash,
            "sigs": cp.sigs.len(),
            "valid_sigs": vice_core::checkpoint::valid_sig_count(cp, &self.checkpoint_vks),
            "finalized": finalized,
        }))
    }

    /// Merge a peer-supplied checkpoint set (GET /api/checkpoints payload).
    /// NEVER trust unvalidated: every incoming entry must have a well-formed
    /// hash and ONLY signatures that verify under configured signers; sets
    /// that fail validation as a whole are dropped unchanged. Returns the
    /// number of entries adopted.
    pub fn ingest_checkpoints(&mut self, incoming: &[Checkpoint])
                              -> Result<usize, String> {
        if incoming.is_empty() {
            return Ok(0);
        }
        if self.checkpoint_vks.is_empty() {
            // inert: nothing on this node can validate a checkpoint
            return Err("checkpoint finality is not configured (no signer keys)".into());
        }
        let mut merged = self.checkpoints.clone();
        let mut adopted = 0usize;
        for cp in incoming {
            // structural + per-sig validation, rejecting the ENTRY on any
            // unverifiable signature
            vice_core::checkpoint::validate_shape(cp)
                .map_err(|e| format!("peer checkpoint rejected: {e}"))?;
            let hash = cp.hash.to_ascii_lowercase();
            let digest = vice_core::checkpoint::checkpoint_digest(
                cp.height,
                &vice_core::checkpoint::parse_hash(&hash).expect("shape checked"),
            );
            for (idx, sig) in &cp.sigs {
                let vk_bytes = self.checkpoint_vks.get(*idx as usize).ok_or_else(|| {
                    format!(
                        "peer checkpoint at height {} signed by unknown signer {idx}",
                        cp.height
                    )
                })?;
                let vk = vk_from_bytes(vk_bytes).expect("signer keys validated at open");
                let raw = hex::decode(sig).expect("shape checked");
                if !vice_core::addr::verify(&vk, &digest, &raw) {
                    return Err(format!(
                        "peer checkpoint at height {}: signature of signer {idx} does not verify",
                        cp.height
                    ));
                }
            }
            if let Some(existing) = merged.iter_mut().find(|c| c.height == cp.height) {
                if !existing.hash.eq_ignore_ascii_case(&hash) {
                    // conflicting claim at the same height: keep ours
                    continue;
                }
                let before = existing.sigs.len();
                for (idx, sig) in &cp.sigs {
                    existing.sigs.insert(*idx, sig.to_ascii_lowercase());
                }
                if existing.sigs.len() > before {
                    adopted += 1;
                }
            } else if merged.last().is_none_or(|last| cp.height > last.height) {
                merged.push(Checkpoint {
                    height: cp.height,
                    hash,
                    sigs: cp
                        .sigs
                        .iter()
                        .map(|(k, v)| (*k, v.to_ascii_lowercase()))
                        .collect(),
                });
                adopted += 1;
            }
        }
        if adopted == 0 {
            return Ok(0);
        }
        // final defense: the merged whole must still validate
        vice_core::checkpoint::validate_sigs(&merged, &self.checkpoint_vks)
            .map_err(|e| format!("merged checkpoint set rejected: {e}"))?;
        self.checkpoints = merged;
        self.persist_checkpoints()?;
        Ok(adopted)
    }

    /// GET /api/checkpoints payload (storage + per-item finalized flag).
    pub fn checkpoints_json(&self) -> serde_json::Value {
        serde_json::json!({
            "checkpoints": self.checkpoints.iter().map(|cp| serde_json::json!({
                "height": cp.height,
                "hash": cp.hash,
                "sigs": cp.sigs,
                "finalized": self.ck_finalized(cp),
                "valid_sigs": vice_core::checkpoint::valid_sig_count(
                    cp, &self.checkpoint_vks),
            })).collect::<Vec<_>>(),
            "threshold": self.checkpoint_threshold,
            "signers": self.checkpoint_signers.len(),
        })
    }

    /// Tip-side finality view: the height of the highest finalized
    /// checkpoint, if any.
    pub fn finality_height(&self) -> Option<u64> {
        self.checkpoints
            .iter()
            .filter(|c| self.ck_finalized(c))
            .map(|c| c.height)
            .max()
    }

    /// Periodic peer fetch: ask every peer for its checkpoint set (p2p
    /// request/response, the same message shape as GET /api/checkpoints)
    /// and merge through the validated ingest path.
    pub fn fetch_checkpoints_from_peers(&mut self) {
        let msg = serde_json::json!({"type": "checkpoints", "request": true});
        let payload = serde_json::to_vec(&msg).expect("serialize");
        let peers = self.peers.clone();
        for peer in &peers {
            let Ok(mut stream) = TcpStream::connect(peer) else { continue };
            if stream.write_all(&(payload.len() as u32).to_le_bytes()).is_err()
                || stream.write_all(&payload).is_err()
            {
                continue;
            }
            let mut reader = BufReader::new(stream);
            let mut len_buf = [0u8; 4];
            if reader.read_exact(&mut len_buf).is_err() {
                continue;
            }
            let len = u32::from_le_bytes(len_buf) as usize;
            if len > 16 * 1024 * 1024 {
                continue;
            }
            let mut buf = vec![0u8; len];
            if reader.read_exact(&mut buf).is_err() {
                continue;
            }
            if let Ok(reply) = serde_json::from_slice::<serde_json::Value>(&buf) {
                if let Ok(cps) =
                    serde_json::from_value::<Vec<Checkpoint>>(reply["checkpoints"].clone())
                {
                    if let Err(e) = self.ingest_checkpoints(&cps) {
                        eprintln!("p2p: peer {peer} checkpoint set rejected: {e}");
                    }
                }
            }
        }
    }

    fn tip_hash(&self) -> String {
        self.blocks.last().map(|b| b.block_id_hex()).unwrap_or_default()
    }

    fn tip_solution(&self) -> Vec<u8> {
        self.blocks
            .last()
            .map(|b| hex::decode(&b.header.solution).unwrap_or_default())
            .unwrap_or_default()
    }

    /// 2c: standalone tx validation for the mempool (no block context).
    pub fn accept_tx(&mut self, tx: Transaction) -> Result<String, String> {
        if tx.is_coinbase() || tx.outputs.is_empty() {
            return Err("coinbase/empty tx rejected".into());
        }
        // mempool admission: an unmineable oversize tx would jam the pool
        // forever (gate-review observation — BlockTooLarge jam found live)
        let tx_size = serde_json::to_vec(&tx).map(|v| v.len()).unwrap_or(usize::MAX);
        if tx_size > self.params.max_block_bytes / 3 {
            return Err(format!("tx too large: {tx_size} B (max {})",
                               self.params.max_block_bytes / 3));
        }
        let txid_hex = hex::encode(tx.txid());
        let mut in_total = 0u64;
        let mut spent = Vec::new();
        for input in &tx.inputs {
            // Tier 3 proof-bound pool spend: no transparent value at all —
            // ownership (pool-owner message signature) and the receipt are
            // verified with the pool rules below; the nullifier rides in
            // prev_txid so the mempool conflict guard covers it.
            if input.proof_spend.is_some() {
                if input.note_spend.is_some() {
                    return Err("proof spend cannot combine a note spend".into());
                }
                spent.push((input.prev_txid.clone(), input.out_index));
                continue;
            }
            // Tier 2 note spend: ownership by opening + fresh nullifier
            if let Some(ns) = &input.note_spend {
                let commit = ns.opening.commit();
                let nf = vice_core::notes::nullifier(&ns.opening.rho, &commit);
                if hex::encode(nf) != input.prev_txid {
                    return Err("bad note nullifier".into());
                }
                let Some(vk) = vice_core::addr::vk_from_bytes(&ns.opening.vk)
                else {
                    return Err("bad note vk".into());
                };
                if !vice_core::addr::verify(&vk, &tx.txid(), &input.sig) {
                    return Err("bad note signature".into());
                }
                if self.spent_nullifiers.contains(&hex::encode(nf)) {
                    return Err("nullifier already spent".into());
                }
                in_total += ns.opening.amount;
                spent.push((input.prev_txid.clone(), input.out_index));
                continue;
            }
            let key = (input.prev_txid.clone(), input.out_index);
            let Some((commit, amount)) = self.utxo.get(&key) else {
                return Err(format!("unknown outpoint {}", input.prev_txid));
            };
            let Some(vk) = vice_core::addr::vk_from_bytes(&input.vk) else {
                return Err("bad vk".into());
            };
            if hex::encode(vice_core::addr::commit_of_vk(&input.vk)) != *commit
                || !vice_core::addr::verify(&vk, &tx.txid(), &input.sig)
            {
                return Err(format!("bad signature for {}", input.prev_txid));
            }
            in_total += amount;
            spent.push(key);
        }
        // ---- Tier-3 pool rules (mempool mirror of validate_block) -------
        // cheap structure/journal/economics first, then the (expensive)
        // full receipt verification: ~100 ms CPU is acceptable here because
        // the tx-size cap already limits intake.
        let pool_check = vice_core::pool::check_pool_tx(
            &tx, &self.pool, &self.pending_pool_nullifiers(), in_total)?;
        let pool_tx = pool_check.is_some();
        if let Some(plan) = pool_check {
            if tx.inputs.first().is_some_and(|i| i.proof_spend.is_some()
                && !vice_core::tx::verify_proof_spend_signature(&tx, i)) {
                return Err("bad proof-spend owner signature".into());
            }
            tx.verify_pool_receipt(|payment, receipt| self.pool_verify(payment, receipt))?;
            // budget projection against the mempool: pending pool txs are
            // applied to a scratch copy first (nullifier/anchor conflicts
            // are covered by the pending set + the generic guard below)
            let mut projected = self.pool.clone();
            for other in self.mempool.values() {
                let tin = self.transparent_in_total(other);
                if let Ok(Some(p)) = vice_core::pool::check_pool_tx(
                    other, &projected, &std::collections::HashSet::new(), tin)
                {
                    let _ = projected.apply(&p);
                }
            }
            projected.total += plan.delta;
            if projected.total < 0 {
                return Err(format!(
                    "pool budget would go negative: total {}", projected.total));
            }
        }
        let out_total: u64 = tx.outputs.iter().map(|o| o.amount).sum();
        if !pool_tx && out_total > in_total {
            return Err(format!("overspend {in_total} -> {out_total}"));
        }
        // mempool double-spend guard (for pool spends this covers the
        // journal nullifier: proof spends carry it in prev_txid)
        for other in self.mempool.values() {
            for a in &other.inputs {
                if spent.contains(&(a.prev_txid.clone(), a.out_index)) {
                    return Err("conflicts with a mempool tx".into());
                }
            }
        }
        self.mempool.insert(txid_hex.clone(), tx);
        Ok(txid_hex)
    }

    /// Transparent input total of a transaction against the current utxo
    /// set — the amount the pool conservation rules use (note/proof
    /// inputs carry no transparent value).
    fn transparent_in_total(&self, tx: &Transaction) -> u64 {
        tx.inputs
            .iter()
            .filter_map(|i| {
                if i.note_spend.is_some() || i.proof_spend.is_some() {
                    None
                } else {
                    self.utxo
                        .get(&(i.prev_txid.clone(), i.out_index))
                        .map(|(_, amount)| *amount)
                }
            })
            .sum()
    }

    /// Pool nullifiers of transactions pending in the mempool.
    fn pending_pool_nullifiers(&self) -> std::collections::HashSet<String> {
        let mut out = std::collections::HashSet::new();
        for tx in self.mempool.values() {
            if let Some(ps) = tx.inputs.iter().find_map(|i| i.proof_spend.as_ref()) {
                if let Ok(raw) = hex::decode(&ps.payment) {
                    if raw.len() == 284 {
                        out.insert(hex::encode(&raw[68..100]));
                    }
                }
            }
        }
        out
    }

    /// Receipt verification entry point: real verification unless the
    /// dry-run switch is on (then the journal layer only).
    fn pool_verify(&self, payment_hex: &str, receipt_b64: &str)
                   -> Result<[u8; 284], String> {
        if self.pool_no_verify {
            let raw = vice_core::proof::decode_payment_hex(payment_hex)?;
            let mut out = [0u8; 284];
            out.copy_from_slice(&raw);
            return Ok(out);
        }
        vice_core::proof::verify_pool_payment(payment_hex, receipt_b64)
    }

    /// 2c: block template — coinbase (subsidy) + all mempool txs.
    /// Post-reserve-activation the coinbase carries the consensus-required
    /// reserve output (pow.md §7.2), so any miner building on this template
    /// produces a valid block automatically.
    pub fn template(&self, coinbase_commit: &str) -> Block {
        let height = self.blocks.len() as u64;
        let subsidy = vice_core::params::subsidy_at(&self.params, height);
        let reserve = vice_core::params::reserve_share(&self.params, height);
        let mut outputs = vec![vice_core::tx::TxOut {
            commit: coinbase_commit.to_string(),
            amount: subsidy - reserve,
            note_commit: None,
            pool_out: None,
        }];
        if reserve > 0 {
            outputs.push(vice_core::tx::TxOut {
                commit: hex::encode(self.params.reserve_address),
                amount: reserve,
                note_commit: None,
                pool_out: None,
            });
        }
        let mut txs = vec![Transaction {
            version: 1,
            inputs: vec![vice_core::tx::TxIn {
                prev_txid: vice_core::tx::coinbase_prev_txid(height),
                out_index: 0,
                vk: Vec::new(),
                sig: Vec::new(),
                note_spend: None,
                proof_spend: None,
            }],
            outputs,
            offer: None,
            pool_payment: None,
            pool_receipt: None,
        }];
        // greedy mempool packing under the block budget (skip oversize)
        let mut packed_bytes = serde_json::to_vec(&txs[0]).map(|v| v.len())
            .unwrap_or(0);
        // deterministic order: txid-sorted mempool packing (block assembly
        // must be reproducible across nodes)
        let mut mem: Vec<Transaction> = self.mempool.values().cloned().collect();
        mem.sort_by_key(|a| a.txid_hex());
        // receipts are ~298 KB base64 each — cap pool txs per block
        // (M0-b may revisit against measured receipt sizes)
        let mut pool_tx_count = 0usize;
        let mut pool_seq = self.pool.clone();
        for cand in mem {
            // the pool check must run against the state AFTER the already
            // packed pool txs (sequential in-block budgets/nullifiers)
            let tin = self.transparent_in_total(&cand);
            let plan = match vice_core::pool::check_pool_tx(
                &cand, &pool_seq, &std::collections::HashSet::new(), tin)
            {
                Ok(plan) => plan,
                Err(_) => continue, // stale since admission (aged anchor,
                                    // spent nullifier) — pack without it
            };
            if plan.is_some()
                && pool_tx_count >= vice_core::pool::MAX_POOL_TXS_PER_BLOCK {
                continue;
            }
            let sz = serde_json::to_vec(&cand).map(|v| v.len()).unwrap_or(usize::MAX);
            if packed_bytes + sz <= self.params.max_block_bytes - 2048 {
                packed_bytes += sz;
                if let Some(plan) = plan {
                    let _ = pool_seq.apply(&plan); // check above validated it
                    pool_tx_count += 1;
                }
                txs.push(cand);
            }
        }
        // proof txs need no template-side re-check: accept_tx admitted them
        // through exactly the pool_verify the eventual accept_block applies
        let txids: Vec<[u8; 32]> = txs.iter().map(|t| t.txid()).collect();
        let seed_block = block_seed(&self.tip_solution(), height);
        let mut timestamp = now();
        if timestamp <= self.mtp() {
            timestamp = self.mtp() + 1; // must be strictly above MTP
        }
        let mut note_tree = self.note_tree.clone();
        for txx in &txs {
            for out in &txx.outputs {
                if let Some(nc) = &out.note_commit {
                    if let Ok(raw) = hex::decode(nc) {
                        if raw.len() == 32 {
                            let mut c = [0u8; 32];
                            c.copy_from_slice(&raw);
                            note_tree.push(c);
                        }
                    }
                }
            }
        }
        let interval = self.params.retarget_interval.max(1);
        let target = if height.is_multiple_of(interval) && height > 0 {
            let tip = self.blocks.last().expect("tip");
            let tt: [u8; 32] = hex::decode(&tip.header.target)
                .expect("hex")
                .try_into()
                .expect("32 B");
            let window = timestamp.saturating_sub(self.window_start_ts());
            hex::encode(vice_core::params::next_target(
                &tt,
                window / interval,
                self.params.block_time_secs,
            ))
        } else {
            self.tip_target()
        };
        Block {
            header: BlockHeader {
                version: 1,
                height,
                prev_hash: self.tip_hash(),
                merkle_root: hex::encode(merkle_root(&txids)),
                timestamp,
                target,
                seed_block: hex::encode(&seed_block),
                note_root: hex::encode(note_tree.root()),
                nonce: 0,
                solution: hex::encode([0u8; 32]),
            },
            txs,
        }
    }

    /// 2d+: minejob — pin the current template behind a job id so the miner
    /// can submit a solution for exactly the block it worked on.
    /// Pool fee (optional): the coinbase splits the subsidy between the
    /// miner commit and the pool fee commit — the fee is taken from the
    /// MINER's post-reserve share only, so the consensus reserve output
    /// (pow.md §7.2) is never touched by pool accounting.
    pub fn minejob(&mut self, coinbase_commit: &str,
                   fee_commit: Option<&str>, fee_amount: u64) -> serde_json::Value {
        let mut block = self.template(coinbase_commit);
        // fee split FIRST — pow_header/merkle must reflect the final coinbase
        let height = block.header.height;
        let subsidy = vice_core::params::subsidy_at(&self.params, height);
        let reserve = vice_core::params::reserve_share(&self.params, height);
        let miner_share = subsidy - reserve;
        if let (Some(fc), true) = (fee_commit,
                                   fee_amount > 0 && fee_amount < miner_share) {
            if let Some(miner_out) = block.txs[0].outputs.first_mut() {
                miner_out.amount = miner_share - fee_amount;
            }
            block.txs[0].outputs.push(vice_core::tx::TxOut {
                commit: fc.to_string(),
                amount: fee_amount,
                note_commit: None,
                pool_out: None,
            });
            let txids: Vec<[u8; 32]> =
                block.txs.iter().map(|t| t.txid()).collect();
            block.header.merkle_root =
                hex::encode(vice_core::tx::merkle_root(&txids));
        }
        let pow_header_hex = hex::encode(block.pow_header());
        let job_digest = vice_core::addr::blake2b_256(
            &serde_json::to_vec(&block).expect("serialize"));
        let job_id = hex::encode(job_digest)[..16].to_string();
        let target = block.header.target.clone();
        let seed_block = block.header.seed_block.clone();
        self.jobs.retain(|_, b| b.header.height == block.header.height);
        if self.jobs.len() >= 64 {
            self.jobs.clear(); // memory-DoS guard (gate review N3)
        }
        self.jobs.insert(job_id.clone(), block);
        serde_json::json!({
            "job_id": job_id,
            "height": self.height() + 1,
            "pow_header": pow_header_hex,
            "seed_block": seed_block,
            "target": target,
            "subsidy": subsidy,
            // the reserve output the pinned block already contains (0 = old
            // shape); tools display it, the template guarantees validity
            "reserve_amount": reserve,
            "reserve_address": hex::encode(self.params.reserve_address),
        })
    }

    /// 2d+: submit a found solution against the pinned job.
    pub fn submit_solution(&mut self, job_id: &str, nonce: u64,
                           solution_hex: &str) -> Result<String, String> {
        let block = self.jobs.get(job_id).ok_or("unknown/stale job")?.clone();
        if block.header.height != self.blocks.len() as u64 {
            return Err("stale job height".into());
        }
        let mut block = block;
        block.header.nonce = nonce;
        block.header.solution = solution_hex.to_string();
        let accepted = self.accept_block(block)?;
        self.jobs.remove(job_id); // consume only on success
        Ok(accepted)
    }

    /// 2b: validate + accept a block (chain append, broadcast by caller).
    pub fn accept_block(&mut self, block: Block) -> Result<String, String> {
        self.validate_and_apply(&block)?;
        self.persist(&block);
        for tx in &block.txs {
            self.mempool.remove(&tx.txid_hex());
        }
        Ok(block.block_id_hex())
    }

    fn validate_and_apply(&mut self, block: &Block) -> Result<(), String> {
        // tip-extension path (RPC/P2P direct accept) is guarded too: a block
        // at a finalized checkpoint's height must be the checkpointed block
        self.checkpoint_append_guard(block)?;
        let height = self.blocks.len() as u64;
        let tip = self.blocks.last().expect("tip");
        let tip_target: [u8; 32] = hex::decode(&tip.header.target)
            .expect("hex target")
            .try_into()
            .expect("32 B");
        let mtp = self.mtp();
        let window_start_ts = self.window_start_ts();
        let validate_payment = |payment_hex: &str, receipt_b64: &str|
            -> Result<[u8; 284], String> {
            self.pool_verify(payment_hex, receipt_b64)
        };
        validate_block(
            block,
            &self.params,
            &vice_core::tx::TipContext {
                height,
                prev_hash: &self.tip_hash(),
                tip_solution: &self.tip_solution(),
                tip_target,
                mtp,
                node_now: now(),
                window_start_ts,
                note_root: self.note_tree.root(),
            },
            &self.utxo,
            &self.note_tree,
            &self.spent_nullifiers,
            &self.pool,
            &validate_payment,
            &self.cache,
            &self.seed_epoch,
        )
        .map_err(|e| format!("{e:?}"))?;
        // validate_block produced a fully-checked UTXO projection; the
        // canonical apply below recomputes the same state — apply_unchecked
        // is the ONE replay path for utxo, notes, nullifiers AND the pool
        self.apply_unchecked(block);
        Ok(())
    }

    /// Fork choice (M1): a block whose parent is a known block may extend
    /// a fork. If the resulting chain carries strictly more cumulative PoW
    /// work than our tip's chain, REINDEX: rebuild NodeState from genesis
    /// onto the fork point by replaying the kept blocks, then accept the
    /// candidate through the normal validated path. Pool state (tree, root
    /// window, nullifiers, budget) is rebuilt by the SAME replay — there
    /// is no separate pool persistence, so orphaned blocks leave nothing
    /// behind (nullifiers become spendable again, budget/tree/roots roll
    /// back with the canonical prefix).
    fn consider_reorg(&mut self, block: Block) -> Result<String, String> {
        if self.blocks.is_empty() {
            return Err("no chain".into());
        }
        // Resolve the candidate CHAIN: a fork can be delivered out of order
        // (child first), so walk back through the orphan stash until the
        // parent is part of the canonical chain. Unknown ancestors park the
        // whole candidate chain in the stash for a later delivery.
        let mut chain = vec![block];
        let mut parent = chain[0].header.prev_hash.clone();
        loop {
            if self.blocks.iter().any(|b| b.block_id_hex() == parent) {
                break;
            }
            match self.orphans.get(&parent) {
                Some(o) => {
                    let next_parent = o.header.prev_hash.clone();
                    let orphan = o.clone();
                    chain.insert(0, orphan);
                    parent = next_parent;
                }
                None => {
                    self.store_orphans(&chain);
                    return Err("unknown parent block".into());
                }
            }
        }
        let fork_point = self.blocks.iter()
            .position(|b| b.block_id_hex() == parent)
            .expect("parent known above") + 1;
        // VC/checkpoint/1: finalized checkpoints and the deep-reorg cap are
        // enforced BEFORE anything touches consensus state (and before the
        // work comparison, so a deep heavy fork is refused with the depth
        // reason, not a stale-work accident)
        self.checkpoint_gate(fork_point, &chain)?;
        if chain.len() == 1 && fork_point == self.blocks.len() {
            return self.accept_block(chain.pop().expect("one block"));
        }
        let my_work = Self::cumulative_work(&self.blocks);
        let mut their_work = Self::cumulative_work(&self.blocks[..fork_point]);
        for b in &chain {
            their_work = their_work.saturating_add(Self::block_work(b));
        }
        if their_work <= my_work {
            // losing fork — keep it around: a descendant can still make it win
            self.store_orphans(&chain);
            return Err("insufficient work for reorg".into());
        }
        println!(
            "reorg: rewinding to height {}, applying {} fork blocks",
            fork_point.saturating_sub(1),
            chain.len()
        );
        let saved = self.blocks.clone();
        let prefix = self.blocks[..fork_point].to_vec();
        self.rebuild_state(&prefix);
        for b in &chain {
            if let Err(e) = self.validate_and_apply(b) {
                self.rebuild_state(&saved);
                self.store_orphans(&chain);
                return Err(format!("reorg candidate rejected: {e}"));
            }
        }
        if let Err(e) = self.rewrite_chain_file() {
            self.rebuild_state(&saved);
            return Err(e);
        }
        for b in &chain {
            for tx in &b.txs {
                self.mempool.remove(&tx.txid_hex());
            }
            self.orphans.remove(&b.block_id_hex()); // adopted
        }
        Ok(self.tip_hash())
    }

    /// Park fork candidates by block id so an out-of-order or heavier-later
    /// delivery can resolve them (bounded — orphans are a gossip DoS vector).
    fn store_orphans(&mut self, chain: &[Block]) {
        if self.orphans.len() > 64 {
            self.orphans.clear();
        }
        for b in chain {
            self.orphans.insert(b.block_id_hex(), b.clone());
        }
    }

    /// Reset all replayed state and re-apply `chain` from genesis through
    /// the single apply_unchecked path (the same one the startup load uses).
    fn rebuild_state(&mut self, chain: &[Block]) {
        self.blocks = Vec::new();
        self.utxo = UtxoSet::new();
        self.note_tree = vice_core::notes::NoteMerkleTree::new();
        self.spent_nullifiers = std::collections::HashSet::new();
        self.pool = vice_core::pool::PoolState::new(&chain[0].block_id());
        for block in chain {
            self.apply_unchecked(block);
        }
    }

    /// Rewrite chain.jsonl to the in-memory canon after a reorg.
    fn rewrite_chain_file(&self) -> Result<(), String> {
        let suffix = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_nanos();
        let path = self.chain_path();
        let temp = path.with_extension(format!("reorg-{}-{suffix}.tmp", std::process::id()));
        let mut f = std::fs::File::create_new(&temp)
            .map_err(|e| format!("chain rewrite: {e}"))?;
        let write = (|| -> std::io::Result<()> {
            for block in &self.blocks {
                serde_json::to_writer(&mut f, block)?;
                f.write_all(b"\n")?;
            }
            f.sync_all()?;
            drop(f);
            std::fs::rename(&temp, &path)
        })();
        if write.is_err() {
            let _ = std::fs::remove_file(&temp);
        }
        write.map_err(|e| format!("chain rewrite: {e}"))
    }

    /// Per-block PoW weight: exact Bitcoin-style `floor(2^256 / target)`
    /// over the block's declared target (vice_core::work_for_target, u256
    /// arithmetic — docs/pow.md §7). Replaces the old quantization
    /// `work ∝ 2^(leading zero bits)`, which scored every target inside
    /// the same [2^k, 2^(k+1)) bucket identically (0x3fff.. vs 0x2000..
    /// weighed the same) and saturated hard targets at 128 bits. Under a
    /// flat testnet target (0xff..ff) every block weighs exactly 1, so
    /// cumulative work == block count there (the longest chain wins, as
    /// intended on a single-difficulty testnet); after a retarget every
    /// distinct target carries its true share of work — monotone and
    /// exact. Sum overflow saturates at U256::MAX, never wraps.
    fn block_work(block: &Block) -> vice_core::U256 {
        match hex::decode(&block.header.target)
            .ok()
            .and_then(|v| <[u8; 32]>::try_from(v).ok())
        {
            Some(t) => vice_core::work_for_target(&t),
            // malformed hex target (never in a validated chain): weigh
            // it like a zero-difficulty block — one unit, never a panic
            // (the fork-choice compare runs BEFORE block validation).
            None => vice_core::U256::ONE,
        }
    }

    fn cumulative_work(chain: &[Block]) -> vice_core::U256 {
        chain
            .iter()
            .map(Self::block_work)
            .fold(vice_core::U256::ZERO, |acc, w| acc.saturating_add(w))
    }

    // ---- test/API helpers ---------------------------------------------------
    pub fn height(&self) -> u64 {
        self.blocks.last().map(|b| b.header.height).unwrap_or(0)
    }

    pub fn balance(&self, commit: &str) -> u64 {
        self.utxo
            .values()
            .filter(|(c, _)| c == commit)
            .map(|(_, a)| a)
            .sum()
    }

    // ---- Tier-3 pool status (tests / embedded tooling; mirrors the
    // ---- GET /api/pool/info payload, which wallets poll) --------------------
    pub fn pool_total(&self) -> i128 { self.pool.total }
    pub fn pool_root_hex(&self) -> String { hex::encode(self.pool.root()) }
    pub fn pool_scope_hex(&self) -> String { hex::encode(self.pool.scope()) }
    pub fn pool_leaves(&self) -> usize { self.pool.tree.len() }
    pub fn pool_root_count(&self) -> usize { self.pool.roots.len() }
    pub fn pool_nullifier_spent(&self, nf_hex: &str) -> bool {
        self.pool.spent_nullifiers.contains(nf_hex)
    }

    /// Drive the RPC router directly (the exact code path the HTTP loop
    /// uses) — for tests and embedded tooling.
    pub fn rpc(&mut self, method: &str, url: &str, body: &str) -> (u16, String) {
        route(method, url, body, self)
    }

    /// Median of the last 11 block timestamps (inclusive of tip) —
    /// Bitcoin-style chain-derived time anchor for validation.
    fn mtp(&self) -> u64 {
        let n = self.blocks.len();
        let from = n.saturating_sub(11);
        let mut ts: Vec<u64> = self.blocks[from..]
            .iter()
            .map(|b| b.header.timestamp)
            .collect();
        ts.sort_unstable();
        ts[ts.len() / 2]
    }

    /// Timestamp of the retarget-window start block (chain data).
    fn window_start_ts(&self) -> u64 {
        let interval = self.params.retarget_interval.max(1);
        let n = self.blocks.len();
        let idx = n.saturating_sub(interval as usize);
        self.blocks[idx].header.timestamp
    }

    /// Merkle path + index for a note commit (by hex) — for spend building.
    pub fn note_path_for(&self, commit_hex: &str) -> Option<(usize, Vec<[u8; 32]>)> {
        let mut c = [0u8; 32];
        c.copy_from_slice(&hex::decode(commit_hex).ok()?);
        // walk leaves: the tree stores only commits; index = position
        // (the tree exposes leaves indirectly — recompute by scanning the chain)
        let mut idx = None;
        let mut counter = 0usize;
        for b in &self.blocks {
            for tx in &b.txs {
                for out in &tx.outputs {
                    if let Some(nc) = &out.note_commit {
                        if nc == commit_hex {
                            idx = Some(counter);
                        }
                        counter += 1;
                    }
                }
            }
        }
        let i = idx?;
        let path = self.note_tree.path(i)?;
        Some((i, path))
    }

    pub fn nullifier_spent(&self, nf_hex: &str) -> bool {
        self.spent_nullifiers.contains(nf_hex)
    }

    pub fn tip_target(&self) -> String {
        self.blocks.last().map(|b| b.header.target.clone()).unwrap_or_default()
    }

    pub fn mempool_len(&self) -> usize {
        self.mempool.len()
    }

    pub fn coinbase_txid(&self, height: u64) -> String {
        hex::encode(self.blocks[height as usize].txs[0].txid())
    }

    pub fn seed_epoch(&self) -> Vec<u8> {
        self.seed_epoch.clone()
    }

    pub fn cache(&self) -> Vec<Vec<u8>> {
        self.cache.clone()
    }

    pub fn add_peer(&mut self, peer: String) {
        self.peers.push(peer);
    }

    /// 2d: broadcast a message to all peers (fire-and-forget).
    pub fn broadcast(&self, msg: &serde_json::Value) {
        let payload = serde_json::to_vec(msg).expect("serialize");
        for peer in &self.peers {
            if let Ok(mut stream) = TcpStream::connect(peer) {
                let _ = stream.write_all(&(payload.len() as u32).to_le_bytes());
                let _ = stream.write_all(&payload);
            }
        }
    }

    pub fn handle_message(&mut self, msg: &serde_json::Value)
                   -> Option<serde_json::Value> {
        match msg.get("type").and_then(|t| t.as_str()) {
            Some("block") => {
                if let Ok(block) =
                    serde_json::from_value::<Block>(msg["block"].clone())
                {
                    // tip extension goes straight in; anything else (fork
                    // head, orphan, even a same-height sibling) goes
                    // through the fork-choice path
                    let accepted = if block.header.height == self.blocks.len() as u64
                        && block.header.prev_hash == self.tip_hash()
                    {
                        self.accept_block(block).ok()
                    } else {
                        self.consider_reorg(block).ok()
                    };
                    if let Some(id) = accepted {
                        println!("p2p: accepted block {id}");
                        let b = self.blocks.last().unwrap().clone();
                        let m = serde_json::json!({
                            "type": "block", "block": b
                        });
                        self.broadcast(&m);
                    }
                }
                None
            }
            Some("sync") => {
                let from = msg.get("from_height").and_then(|v| v.as_u64()).unwrap_or(0);
                let upto = self.blocks.len() as u64;
                if from < upto {
                    let blocks: Vec<Block> =
                        self.blocks[from as usize..].to_vec();
                    return Some(serde_json::json!({
                        "type": "chain",
                        "blocks": blocks,
                    }));
                }
                None
            }
            Some("chain") => {
                if let Ok(blocks) =
                    serde_json::from_value::<Vec<Block>>(msg["blocks"].clone())
                {
                    for block in blocks {
                        let extends_tip =
                            block.header.height == self.blocks.len() as u64
                                && block.header.prev_hash == self.tip_hash();
                        let res = if extends_tip {
                            self.accept_block(block)
                        } else {
                            self.consider_reorg(block)
                        };
                        if let Err(e) = res {
                            eprintln!("p2p: chain block rejected: {e}");
                        }
                    }
                }
                None
            }
            Some("checkpoints") => {
                // request: answer with our stored set (same payload shape as
                // GET /api/checkpoints); response (no request flag): ingest
                if msg.get("request").is_some() {
                    return Some(serde_json::json!({
                        "type": "checkpoints",
                        "checkpoints": self.checkpoints,
                    }));
                }
                if let Ok(cps) =
                    serde_json::from_value::<Vec<Checkpoint>>(msg["checkpoints"].clone())
                {
                    if let Err(e) = self.ingest_checkpoints(&cps) {
                        eprintln!("p2p: peer checkpoint set rejected: {e}");
                    }
                }
                None
            }
            _ => None
        }
    }

    /// 2d: p2p listener (length-prefixed JSON messages). Binds SYNCHRONOUSLY
    /// so the port is guaranteed open when this returns — callers can then
    /// connect immediately (CI-runner race found by the sync test).
    pub fn start_p2p(state: Arc<Mutex<Self>>, port: u16) {
        let listener = match TcpListener::bind(("0.0.0.0", port)) {
            Ok(l) => l,
            Err(_) => {
                eprintln!("p2p: cannot bind port {port}");
                return;
            }
        };
        println!("p2p listening on {port}");
        std::thread::spawn(move || {
            for conn in listener.incoming() {
                let Ok(stream) = conn else { continue };
                let state = Arc::clone(&state);
                std::thread::spawn(move || {
                    let mut reader = BufReader::new(stream);
                    let mut len_buf = [0u8; 4];
                    while reader.read_exact(&mut len_buf).is_ok() {
                        let len =
                            u32::from_le_bytes(len_buf) as usize;
                        // framing cap — attacker-controlled length prefix
                        // must not become an OOM (gate review N2)
                        if len > 64 * 1024 * 1024 {
                            break;
                        }
                        let mut payload = vec![0u8; len];
                        if reader.read_exact(&mut payload).is_err() {
                            break;
                        }
                        if let Ok(msg) =
                            serde_json::from_slice::<serde_json::Value>(&payload)
                        {
                            let reply = state
                                .lock()
                                .expect("lock")
                                .handle_message(&msg);
                            if let Some(reply) = reply {
                                let bytes =
                                    serde_json::to_vec(&reply).expect("serialize");
                                let stream = reader.get_mut();
                                let _ = stream
                                    .write_all(&(bytes.len() as u32).to_le_bytes());
                                let _ = stream.write_all(&bytes);
                                break; // close -> clean EOF for the requester
                            }
                        }
                    }
                });
            }
        });
    }

    /// 2d: one sync round against every peer.
    pub fn sync_once(&mut self) {
        let my_height = self.blocks.len() as u64;
        let msg = serde_json::json!({"type": "sync", "from_height": my_height});
        let payload = serde_json::to_vec(&msg).expect("serialize");
        let peers = self.peers.clone();
        for peer in &peers {
            let Ok(mut stream) = TcpStream::connect(peer) else { continue };
            if stream.write_all(&(payload.len() as u32).to_le_bytes()).is_err()
            {
                continue;
            }
            if stream.write_all(&payload).is_err() {
                continue;
            }
            let mut reader = BufReader::new(stream);
            let mut len_buf = [0u8; 4];
            while reader.read_exact(&mut len_buf).is_ok() {
                let len = u32::from_le_bytes(len_buf) as usize;
                let mut buf = vec![0u8; len];
                if reader.read_exact(&mut buf).is_err() {
                    break;
                }
                if let Ok(reply) =
                    serde_json::from_slice::<serde_json::Value>(&buf)
                {
                    self.handle_message(&reply);
                }
            }
        }
        // VC/checkpoint/1: the same poll cycle also pulls checkpoint sets
        // from peers (merge+enforce via the validated ingest path)
        self.fetch_checkpoints_from_peers();
    }
}

/// Replay one block's pool operations against a detached PoolState (the
/// stateless /api/pool/stream replay). Mirrors NodeState::apply_pool_updates
/// including the utxo bookkeeping the deposit conservation needs.
fn replay_pool_block(pool: &mut vice_core::pool::PoolState,
                     utxo: &mut vice_core::tx::UtxoSet, block: &Block) {
    for tx in &block.txs {
        let txid_hex = hex::encode(tx.txid());
        for (idx, out) in tx.outputs.iter().enumerate() {
            if out.note_commit.is_some() || out.pool_out.is_some() {
                continue;
            }
            utxo.insert((txid_hex.clone(), idx as u32),
                        (out.commit.clone(), out.amount));
        }
    }
    let mut touched = false;
    for tx in block.txs.iter().skip(1) {
        let tin: u64 = tx
            .inputs
            .iter()
            .filter_map(|i| {
                if i.note_spend.is_some() || i.proof_spend.is_some() {
                    None
                } else {
                    utxo.get(&(i.prev_txid.clone(), i.out_index))
                        .map(|(_, amount)| *amount)
                }
            })
            .sum();
        if let Some(plan) = vice_core::pool::check_pool_tx(
            tx, pool, &std::collections::HashSet::new(), tin
        )
        .ok()
        .flatten()
        {
            if pool.apply(&plan).is_ok() {
                touched = true;
            }
        }
    }
    for tx in &block.txs {
        for input in &tx.inputs {
            if input.note_spend.is_some() || input.proof_spend.is_some() {
                continue;
            }
            if !tx.is_coinbase() {
                utxo.remove(&(input.prev_txid.clone(), input.out_index));
            }
        }
    }
    pool.after_block(touched);
}

pub fn rpc_loop(state: Arc<Mutex<NodeState>>, port: u16) {
    let Ok(server) = tiny_http::Server::http(("127.0.0.1", port)) else {
        eprintln!("rpc: cannot bind port {port}");
        return;
    };
    println!("rpc listening on http://127.0.0.1:{port}");
    for mut request in server.incoming_requests() {
        let method = request.method().to_string();
        let url = request.url().to_string();
        let mut body = String::new();
        let _ = request.as_reader().read_to_string(&mut body);

        let mut st = state.lock().expect("lock");
        let (status, payload) = route(&method, &url, &body, &mut st);
        let response = tiny_http::Response::from_string(payload)
            .with_status_code(status)
            .with_header(
                tiny_http::Header::from_bytes("Content-Type", "application/json")
                    .expect("header"),
            );
        let _ = request.respond(response);
    }
}

fn route(method: &str, url: &str, body: &str, st: &mut NodeState)
         -> (u16, String) {
    let (path, query) = url.split_once('?').unwrap_or((url, ""));
    let q = |key: &str| -> Option<String> {
        query.split('&').find_map(|kv| {
            let (k, v) = kv.split_once('=')?;
            (k == key).then(|| v.to_string())
        })
    };
    match (method, path) {
        ("GET", "/api/info") => {
            let j = serde_json::json!({
                "coin": "Vice City (VC)",
                "height": st.blocks.len() as u64 - 1,
                "tip": st.tip_hash(),
                "mempool": st.mempool.len(),
                "peers": st.peers.len(),
                "network": if st.params.profile.cache_words == 2048 {
                    "testnet" } else { "mainnet" },
            });
            (200, j.to_string())
        }
        // consensus economics (docs/pow.md §7.2): the reserve split is shown
        // for the NEXT block the miner would build on this tip.
        ("GET", "/api/params/info") => {
            let next_height = st.blocks.len() as u64;
            let j = serde_json::json!({
                "network": if st.params.profile.cache_words == 2048 {
                    "testnet" } else { "mainnet" },
                "subsidy": vice_core::params::subsidy_at(
                    &st.params, next_height),
                "halving_interval": st.params.halving_interval,
                "block_time_secs": st.params.block_time_secs,
                "retarget_interval": st.params.retarget_interval,
                "max_block_bytes": st.params.max_block_bytes,
                "reserve": {
                    "bps": st.params.reserve_bps,
                    "address_hex": hex::encode(st.params.reserve_address),
                    "address_vc1": vice_core::addr::vc_address_from_commit(
                        &st.params.reserve_address),
                    "activation_height": st.params.reserve_activation_height,
                    "next_block_share": vice_core::params::reserve_share(
                        &st.params, next_height),
                },
            });
            (200, j.to_string())
        }
        ("GET", "/api/balance") => {
            let Some(commit) = q("commit") else {
                return (400, "{\"error\":\"commit=? required\"}".into());
            };
            let bal: u64 = st
                .utxo
                .values()
                .filter(|(c, _)| *c == commit)
                .map(|(_, a)| a)
                .sum();
            (200, serde_json::json!({"commit": commit, "balance": bal}).to_string())
        }
        ("GET", "/api/template") => {
            let commit = q("commit").unwrap_or_else(|| st.miner_commit.clone());
            if !commit.is_empty() {
                st.miner_commit = commit;
            }
            let miner = st.miner_commit.clone();
            (200, serde_json::to_string(&st.template(&miner)).expect("serialize"))
        }
        ("POST", "/api/tx") => match serde_json::from_str::<Transaction>(body) {
            Ok(tx) => match st.accept_tx(tx) {
                Ok(txid) => (200, serde_json::json!({"accepted": txid}).to_string()),
                Err(e) => (400, serde_json::json!({"error": e}).to_string()),
            },
            Err(e) => (400, serde_json::json!({"error": e.to_string()}).to_string()),
        },
        ("POST", "/api/block") => match serde_json::from_str::<Block>(body) {
            Ok(block) => {
                let extends_tip =
                    block.header.height == st.blocks.len() as u64
                        && block.header.prev_hash == st.tip_hash();
                let accept = if extends_tip {
                    st.accept_block(block)
                } else {
                    st.consider_reorg(block)
                };
                match accept {
                    Ok(id) => {
                        let m = serde_json::json!({
                            "type": "block",
                            "block": st.blocks.last().unwrap().clone(),
                        });
                        st.broadcast(&m);
                        (200, serde_json::json!({"accepted": id}).to_string())
                    }
                    Err(e) => (400, serde_json::json!({"error": e}).to_string()),
                }
            }
            Err(e) => (400, serde_json::json!({"error": e.to_string()}).to_string()),
        },
        ("GET", "/api/minejob") => {
            let commit = q("commit").unwrap_or_else(|| st.miner_commit.clone());
            let fee_commit = q("fee_commit");
            let fee_amount = q("fee_amount")
                .and_then(|v| v.parse::<u64>().ok())
                .unwrap_or(0);
            (200, st.minejob(&commit, fee_commit.as_deref(), fee_amount)
                .to_string())
        }
        ("POST", "/api/submit") => {
            match serde_json::from_str::<serde_json::Value>(body) {
                Ok(v) => {
                    let job = v["job_id"].as_str().unwrap_or("").to_string();
                    let nonce = v["nonce"].as_u64().unwrap_or(0);
                    let sol = v["solution"].as_str().unwrap_or("").to_string();
                    match st.submit_solution(&job, nonce, &sol) {
                        Ok(id) => {
                            let m = serde_json::json!({
                                "type": "block",
                                "block": st.blocks.last().unwrap().clone(),
                            });
                            st.broadcast(&m);
                            (200, serde_json::json!({"accepted": id}).to_string())
                        }
                        Err(e) => (400, serde_json::json!({"error": e}).to_string()),
                    }
                }
                Err(e) => (400, serde_json::json!({"error": e.to_string()}).to_string()),
            }
        }
        ("GET", "/api/utxos") => {
            let Some(commit) = q("commit") else {
                return (400, "{\"error\":\"commit=? required\"}".into());
            };
            let utxos: Vec<serde_json::Value> = st
                .utxo
                .iter()
                .filter(|(_, (c, _))| c == &commit)
                .map(|((txid, idx), (_, amount))| {
                    serde_json::json!({
                        "prev_txid": txid, "out_index": idx, "amount": amount
                    })
                })
                .collect();
            (200, serde_json::json!({"utxos": utxos}).to_string())
        }
        // Canonical tx construction: the NODE computes the txid (no JSON
        // canonicalization in wallets — gate-review lesson). The wallet
        // signs the returned txid and posts the completed tx to /api/tx.
        ("POST", "/api/tx_unsigned") => {
            let parsed: Result<serde_json::Value, _> =
                serde_json::from_str(body);
            match parsed {
                Ok(v) => {
                    // Tier 2 support: inputs may carry a note spend
                    // (opening + index + path) — the canonical builder
                    // folds it into the txid so the owner signature binds
                    // everything; outputs may be note commitments.
                    let mk_in = |i: &serde_json::Value| {
                        let note_spend = i.get("note_spend").and_then(|ns| {
                            let decode32 = |s: &serde_json::Value| -> Option<[u8; 32]> {
                                let raw = hex::decode(s.as_str()?).ok()?;
                                raw.try_into().ok()
                            };
                            let vk_raw = hex::decode(
                                ns["vk"].as_str().unwrap_or_default()).ok()?;
                            vk_from_bytes(&vk_raw)?;
                            let path: Vec<[u8; 32]> = ns["path"].as_array()?
                                .iter()
                                .map(&decode32)
                                .collect::<Option<Vec<_>>>()?;
                            Some(vice_core::tx::NoteSpend {
                                opening: vice_core::notes::NoteOpening {
                                    vk: vk_raw,
                                    amount: ns["amount"].as_u64()?,
                                    rho: decode32(&ns["rho"])?,
                                    r: decode32(&ns["r"])?,
                                },
                                index: ns["index"].as_u64()? as usize,
                                path,
                            })
                        });
                        vice_core::tx::TxIn {
                            prev_txid: i["prev_txid"].as_str()
                                .unwrap_or_default().to_string(),
                            out_index: i["out_index"].as_u64().unwrap_or(0)
                                as u32,
                            vk: Vec::new(),
                            sig: Vec::new(),
                            note_spend,
                            proof_spend: i.get("proof_spend").and_then(|p| {
                                Some(vice_core::tx::ProofSpend {
                                    payment: p["payment"].as_str()?.to_string(),
                                    receipt: p["receipt"].as_str()?.to_string(),
                                })
                            }),
                        }
                    };
                    let mk_out = |o: &serde_json::Value| vice_core::tx::TxOut {
                        commit: o["commit"].as_str().unwrap_or_default()
                            .to_string(),
                        amount: o["amount"].as_u64().unwrap_or(0),
                        note_commit: o.get("note_commit").and_then(|v| {
                            v.as_str().map(str::to_string)
                        }),
                        pool_out: o.get("pool_out").and_then(|p| {
                            Some(vice_core::tx::PoolOut {
                                commit: p["commit"].as_str()?.to_string(),
                                envhash: p["envhash"].as_str()?.to_string(),
                                envelope: p["envelope"].as_str()?.to_string(),
                            })
                        }),
                    };
                    let tx = vice_core::tx::Transaction {
                        version: 1,
                        inputs: v["inputs"].as_array().cloned()
                            .unwrap_or_default().iter().map(mk_in).collect(),
                        outputs: v["outputs"].as_array().cloned()
                            .unwrap_or_default().iter().map(mk_out).collect(),
                        offer: None,
                        pool_payment: v.get("pool_payment").and_then(|p| {
                            p.as_str().map(str::to_string)
                        }),
                        pool_receipt: v.get("pool_receipt").and_then(|r| r.as_str()).map(str::to_string),
                    };
                    if tx.outputs.is_empty() {
                        return (400, "{\"error\":\"empty outputs\"}".into());
                    }
                    let txid = hex::encode(tx.txid());
                    let tx_json =
                        serde_json::to_string(&tx).expect("serialize");
                    (200, serde_json::json!({"txid": txid, "tx": tx_json})
                        .to_string())
                }
                Err(e) => (400,
                    serde_json::json!({"error": e.to_string()}).to_string()),
            }
        }
        ("GET", "/api/nullifier_spent") => {
            let Some(nf) = q("nf") else {
                return (400, "{\"error\":\"nf=? required\"}".into());
            };
            (200, serde_json::json!({"spent": st.nullifier_spent(&nf)})
                .to_string())
        }
        ("GET", "/api/note_path") => {
            let Some(commit) = q("commit") else {
                return (400, "{\"error\":\"commit=? required\"}".into());
            };
            match st.note_path_for(&commit) {
                Some((index, path)) => (
                    200,
                    serde_json::json!({
                        "index": index,
                        "path": path.iter()
                            .map(hex::encode).collect::<Vec<_>>(),
                    }).to_string(),
                ),
                None => (404, "{\"error\":\"note not found\"}".into()),
            }
        }
        ("GET", "/api/mempool") => (
            200,
            serde_json::json!({
                "txs": st.mempool.values().map(|t| t.txid_hex()).collect::<Vec<_>>()
            })
            .to_string(),
        ),
        // Tier-3 pool status: the anchor wallets must pin (the node never
        // offers tree paths — wallets build their own; and there is
        // deliberately NO single-commit lookup endpoint, privacy rule).
        ("GET", "/api/pool/info") => {
            (200, serde_json::json!({
                "root": hex::encode(st.pool.root()),
                "scope": hex::encode(st.pool.scope()),
                "total": st.pool.total,
                "leaves": st.pool.tree.len(),
                "height": st.blocks.len() as u64 - 1,
                "roots": st.pool.roots.len(),
            })
                .to_string())
        }
        // Per-block pool feed: {height, block_hash, created (note records),
        // spent (nullifiers), deposit_totals, pool_root after the block}.
        // Privacy rule: there is deliberately NO single-commit lookup route.
        ("GET", "/api/pool/stream") => {
            let after = q("after")
                .and_then(|v| v.parse::<i64>().ok())
                .unwrap_or(-1)
                .clamp(-1, i64::MAX);
            let limit = q("limit")
                .and_then(|v| v.parse::<usize>().ok())
                .unwrap_or(10)
                .clamp(1, 20);
            let start = (after + 1).max(0) as usize;
            let end = (start + limit).min(st.blocks.len());
            // stateless replay of the pool (the node state itself is not
            // touched; the utxo mirror exists only for deposit conservation)
            let mut replay =
                vice_core::pool::PoolState::new(&st.blocks[0].block_id());
            let mut replay_utxo = vice_core::tx::UtxoSet::new();
            for b in st.blocks[..start].iter() {
                replay_pool_block(&mut replay, &mut replay_utxo, b);
            }
            let mut records = Vec::new();
            for b in st.blocks[start..end].iter() {
                let touched = b.touches_pool();
                replay_pool_block(&mut replay, &mut replay_utxo, b);
                if !touched {
                    continue; // blocks without pool activity are not streamed
                }
                let mut created = Vec::new();
                let mut spent = Vec::new();
                let mut deposit_totals = Vec::new();
                for tx in b.txs.iter().skip(1) {
                    for out in &tx.outputs {
                        if let Some(po) = &out.pool_out {
                            created.push(serde_json::json!({
                                "commit": po.commit,
                                "envhash": po.envhash,
                                "envelope_b64": po.envelope,
                            }));
                        }
                    }
                    if let Some(ps) =
                        tx.inputs.iter().find_map(|i| i.proof_spend.as_ref())
                    {
                        if let Ok(raw) = hex::decode(&ps.payment) {
                            if raw.len() == 284 {
                                spent.push(hex::encode(&raw[68..100]));
                            }
                        }
                    }
                    if let Some(pp) = &tx.pool_payment {
                        if let Ok(raw) = hex::decode(pp) {
                            if raw.len() == 284 {
                                deposit_totals.push(u64::from_le_bytes(
                                    raw[268..276].try_into().expect("slice")));
                            }
                        }
                    }
                }
                records.push(serde_json::json!({
                    "height": b.header.height,
                    "block_hash": b.block_id_hex(),
                    "created": created,
                    "spent": spent,
                    "deposit_totals": deposit_totals,
                    "pool_root": hex::encode(replay.root()),
                }));
            }
            let next = end.saturating_sub(1); // last height considered
            (200, serde_json::json!({
                "blocks": records,
                "next": next,
                "more": end < st.blocks.len(),
            })
                .to_string())
        }
        ("GET", p) if p.starts_with("/api/block/") => {
            let h: u64 = p.trim_start_matches("/api/block/").parse().unwrap_or(0);
            if let Some(block) = st.blocks.get(h as usize) {
                (200, serde_json::to_string(block).expect("serialize"))
            } else {
                (404, "{\"error\":\"not found\"}".into())
            }
        }
        // Shielded-parcel relay journal: relayers POST hex parcels; any
        // node can read the feed back. Validation is strict (see
        // validate_parcel); duplicates return the original sequence.
        ("POST", "/api/v1/shielded/parcels") => {
            match serde_json::from_str::<serde_json::Value>(body) {
                Ok(v) => {
                    let Some(parcel_hex) = v.get("parcel").and_then(|p| p.as_str())
                    else {
                        return (400, "{\"error\":\"parcel (hex) required\"}"
                            .into());
                    };
                    match hex::decode(parcel_hex) {
                        Ok(raw) => match st.accept_shielded_parcel(raw) {
                            Ok(sequence) => (
                                200,
                                serde_json::json!({"sequence": sequence})
                                    .to_string(),
                            ),
                            Err(e) => (400,
                                serde_json::json!({"error": e}).to_string()),
                        },
                        Err(e) => (400,
                            serde_json::json!({"error":
                                format!("bad parcel hex: {e}")}).to_string()),
                    }
                }
                Err(e) => (400,
                    serde_json::json!({"error": e.to_string()}).to_string()),
            }
        }
        ("GET", "/api/v1/shielded/parcels") => {
            let after = q("after")
                .and_then(|v| v.parse::<i64>().ok())
                .unwrap_or(0)
                .max(0) as usize;
            let limit = q("limit")
                .and_then(|v| v.parse::<usize>().ok())
                .unwrap_or(32)
                .clamp(1, 32);
            let total = st.shielded_parcels.len();
            let from = after.min(total);
            let to = (from + limit).min(total);
            let parcels: Vec<String> = st.shielded_parcels[from..to]
                .iter()
                .map(hex::encode)
                .collect();
            let next = from + parcels.len();
            (200, serde_json::json!({
                "parcels": parcels,
                "next": next,
                "more": next < total,
            })
                .to_string())
        }
        // ---- checkpoint finality (VC/checkpoint/1) --------------------------
        // POST {height, hash, sig, index}: one signer's signature; merged
        // idempotently, finalized once the configured threshold is reached.
        ("POST", "/api/checkpoint") => {
            match serde_json::from_str::<serde_json::Value>(body) {
                Ok(v) => {
                    let height = v["height"].as_u64();
                    let hash = v["hash"].as_str().map(str::to_string);
                    let sig = v["sig"].as_str().map(str::to_string);
                    let index = v["index"].as_u64().and_then(|i| u8::try_from(i).ok());
                    match (height, hash, sig, index) {
                        (Some(h), Some(ha), Some(s), Some(i)) => {
                            match st.submit_checkpoint_sig(h, &ha, i, &s) {
                                Ok(reply) => (200, reply.to_string()),
                                Err(e) => (400, serde_json::json!({"error": e}).to_string()),
                            }
                        }
                        _ => (400, "{\"error\":\"height (u64), hash (hex), \
                                    sig (hex) and index (signer slot) required\"}"
                            .into()),
                    }
                }
                Err(e) => (400,
                    serde_json::json!({"error": e.to_string()}).to_string()),
            }
        }
        // Stored checkpoint set with per-item finalized flags.
        ("GET", "/api/checkpoints") => (200, st.checkpoints_json().to_string()),
        // Tip-side finality view: highest finalized checkpoint height.
        ("GET", "/api/finality") => (
            200,
            serde_json::json!({"checkpoint_height": st.finality_height()}).to_string(),
        ),
        _ => (404, "{\"error\":\"unknown route\"}".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Deterministic pseudo-random envelope (xorshift64* — no rand dep).
    fn envelope(seed: u64) -> Vec<u8> {
        let mut s = seed | 1;
        (0..1156)
            .map(|_| {
                s ^= s << 13;
                s ^= s >> 7;
                s ^= s << 17;
                (s.wrapping_mul(0x2545F4914F6CDD1D) >> 24) as u8
            })
            .collect()
    }

    fn assemble(magic: &[u8; 4], env0: &[u8], env1: &[u8]) -> Vec<u8> {
        let mut payment = vec![0u8; 232];
        payment[128..160].copy_from_slice(&envelope_digest(env0));
        payment[192..224].copy_from_slice(&envelope_digest(env1));
        let mut p = magic.to_vec();
        p.extend_from_slice(&payment);
        p.extend_from_slice(env0);
        p.extend_from_slice(env1);
        assert_eq!(p.len(), PARCEL_LEN);
        p
    }

    #[test]
    fn parcel_validation_accepts_binds_and_rejects() {
        let env0 = envelope(0xDEADBEEF);
        let env1 = envelope(0x12345678);
        assert_eq!(env0.len(), 1156);
        assert_eq!(env1.len(), 1156);

        // valid parcel
        let good = assemble(b"VCP1", &env0, &env1);
        validate_parcel(&good).expect("valid parcel must be accepted");

        // (a) one flipped byte in env0 breaks the payment[128..160] binding
        let mut flip = good.clone();
        flip[236 + 500] ^= 0x01;
        assert!(validate_parcel(&flip).is_err(), "flipped env0 byte accepted");

        // (b) wrong prefix
        let mut bad_magic = good.clone();
        bad_magic[0..4].copy_from_slice(b"VCP2");
        assert!(validate_parcel(&bad_magic).is_err(), "bad magic accepted");

        // (c) truncated by one byte
        let mut short = good.clone();
        short.truncate(PARCEL_LEN - 1);
        assert!(validate_parcel(&short).is_err(), "length 2547 accepted");
    }
}
