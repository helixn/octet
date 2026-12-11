//! Transactions, blocks, merkle root, chain state and validation (2b).
//! Tier 0 transparent model: outputs locked to `commit = BLAKE2b-256(vk)`.
//! Note pool (Tier 2) structures are reserved by the genesis design —
//! see docs/crypto.md §3; nothing ECC ever enters consensus.
//! Tier-3 shielded pool (SPEC-v2): proof-bound spends (`proof_spend`),
//! pool outputs carrying the VCP1 envelopes (`pool_out`) and the deposit
//! journal (`pool_payment`) — all bound into the txid.
use crate::addr::{blake2b_256, commit_of_vk, vk_from_bytes, verify as dsa_verify};
use crate::params::{subsidy_at, Params};
use serde::{Deserialize, Serialize};

/// BIP-34-style height commitment: the coinbase input references
/// "coinbase:<le64(height) hex>" so every block's coinbase txid is unique
/// (gate review K2 — prevents coinbase outpoint resurrection).
pub fn coinbase_prev_txid(height: u64) -> String {
    format!("coinbase:{}", hex::encode(height.to_le_bytes()))
}

pub fn parse_coinbase_height(prev_txid: &str) -> Option<u64> {
    let raw = hex::decode(prev_txid.strip_prefix("coinbase:")?).ok()?;
    if raw.len() != 8 {
        return None;
    }
    Some(u64::from_le_bytes(raw.try_into().ok()?))
}

/// Note spend: reveals the opening (ownership by recommit), carries the
/// merkle path proving the commit is in the note tree, and the index.
#[derive(Clone, Debug, Serialize, Deserialize, Default)]
pub struct NoteSpend {
    pub opening: crate::notes::NoteOpening,
    pub index: usize,
    pub path: Vec<[u8; 32]>,
}

/// Tier-3 proof-bound spend: the 284-byte v2 payment journal (hex) and the
/// succinct risc0 receipt over it (canonical base64, zkvm codec). The
/// journal's keyed nullifier rides in `TxIn.prev_txid` (pool analog of the
/// Tier-2 note rule); ownership is proven by the ZK statement, not a
/// per-input signature.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ProofSpend {
    pub payment: String, // hex, 284 B journal
    pub receipt: String, // base64, succinct receipt (zkvm bincode codec)
}

/// Tier-3 pool output: the note commitment, the envelope hash and the
/// ciphertext that backs it. The two ciphertexts live in block data; the
/// journal binds `envhash` = digest(b"envelope", envelope bytes).
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PoolOut {
    pub commit: String,   // hex 32 B — note commitment (journal out slot)
    pub envhash: String,  // hex 32 B — envelope digest (journal slot)
    pub envelope: String, // base64 of the 1156-byte VCP1 envelope
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TxIn {
    pub prev_txid: String, // hex; COINBASE_INPUT for coinbase; nullifier for spends
    pub out_index: u32,
    /// ML-DSA-65 verification key of the spender (revealed at spend — crypto.md §2)
    pub vk: Vec<u8>,
    /// ML-DSA-65 signature over the txid of this transaction
    pub sig: Vec<u8>,
    /// Note spend (Tier 2): opening + merkle path. prev_txid holds the
    /// hex nullifier for pool checks; out_index is unused for notes.
    #[serde(default)]
    pub note_spend: Option<NoteSpend>,
    /// Proof-bound pool spend (Tier 3): journal + receipt. prev_txid holds
    /// the journal's keyed nullifier. Absent ⇒ transparent spend.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub proof_spend: Option<ProofSpend>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TxOut {
    pub commit: String, // hex of BLAKE2b-256(vk) — transparent lock
    pub amount: u64,
    /// Tier 2 note output: Some(hex note_commit) — the commit field MUST be
    /// the note_commit (not a transparent commit) to avoid linking the note
    /// to a sender. Amount is public at creation (no-zk limit), hidden in
    /// the commit hash. The opening reveals it at spend.
    #[serde(default)]
    pub note_commit: Option<String>,
    /// Tier-3 pool output (SPEC-v2): the amount field is 0 — the value is
    /// hidden inside the commitment, conserved inside the verified journal.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pool_out: Option<PoolOut>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Transaction {
    pub version: u32,
    pub inputs: Vec<TxIn>,
    pub outputs: Vec<TxOut>,
    /// OfferCompletion attachment (docs/crypto.md §4.2): embedded in the
    /// txid so the taker's signature binds the maker shoulder too.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub offer: Option<crate::offers::OfferAttachment>,
    /// Public deposit journal (hex, 284 B, kind=2).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pool_payment: Option<String>,
    /// Succinct proof of the note openings and values in the deposit journal.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pool_receipt: Option<String>,
}

impl Transaction {
    /// Canonical unsigned payload — what the signature commits to.
    /// Historical compatibility: inputs WITHOUT a proof spend keep their
    /// exact pre-Tier-3 3-tuple, and a tx WITHOUT a pool payment keeps the
    /// exact pre-Tier-3 4-tuple, so every pre-Tier-3 txid is unchanged.
    /// Tier-3 fields ride inside the same tuples when present, so the txid
    /// binds them exactly like `note_spend` does.
    fn unsigned_payload(&self) -> Vec<u8> {
        use serde_json::{json, Value};
        let shadow: Vec<Value> = self
            .inputs
            .iter()
            .map(|i| {
                let mut row = vec![
                    json!(i.prev_txid),
                    json!(i.out_index),
                    json!(&i.note_spend),
                ];
                if let Some(ps) = &i.proof_spend {
                    row.push(json!(ps));
                }
                Value::Array(row)
            })
            .collect();
        // offer field included in the txid (offers §4.2 rule 3): the taker
        // signature binds the embedded maker shoulder as well
        let offer_part: (u8, Option<&Vec<u8>>) = match &self.offer {
            Some(o) => (1u8, Some(&o.maker_part)),
            None => (0u8, None),
        };
        match (&self.pool_payment, &self.pool_receipt) {
            (pp, Some(receipt)) => serde_json::to_vec(&(
                &self.version, &shadow, &self.outputs, &offer_part, pp, receipt,
            )).expect("serialize"),
            (Some(pp), None) => serde_json::to_vec(&(
                &self.version, &shadow, &self.outputs, &offer_part, pp,
            )).expect("serialize"),
            (None, None) => serde_json::to_vec(&(&self.version, &shadow, &self.outputs,
                                         &offer_part)).expect("serialize"),
        }
    }

    pub fn txid(&self) -> [u8; 32] {
        blake2b_256(&self.unsigned_payload())
    }

    pub fn txid_hex(&self) -> String {
        hex::encode(self.txid())
    }

    pub fn is_coinbase(&self) -> bool {
        self.inputs.len() == 1 && self.inputs[0].prev_txid.starts_with("coinbase:")
    }

    pub fn has_pool_fields(&self) -> bool {
        self.pool_payment.is_some() || self.pool_receipt.is_some()
            || self.inputs.iter().any(|i| i.proof_spend.is_some())
            || self.outputs.iter().any(|o| o.pool_out.is_some())
    }

    /// Called once per pool operation, after its public shape has been checked.
    pub fn verify_pool_receipt(
        &self, verify: impl FnOnce(&str, &str) -> Result<[u8; crate::pool::JOURNAL_LEN], String>,
    ) -> Result<(), String> {
        let (payment, receipt) = if let Some(payment) = &self.pool_payment {
            let receipt = self.pool_receipt.as_ref().ok_or("deposit receipt missing")?;
            (payment, receipt)
        } else {
            let ps = self.inputs.first().and_then(|i| i.proof_spend.as_ref())
                .ok_or("pool spend proof missing")?;
            (&ps.payment, &ps.receipt)
        };
        verify(payment, receipt).map(|_| ())
    }

    pub fn sign_inputs(&mut self, sk: &ml_dsa::SigningKey<ml_dsa::MlDsa65>,
                       vk_bytes: &[u8]) {
        let txid = self.txid();
        for input in &mut self.inputs {
            input.vk = vk_bytes.to_vec();
            let msg = if input.proof_spend.is_some() {
                pool_owner_message(&txid)
            } else {
                txid
            };
            input.sig = crate::addr::sign(sk, &msg);
        }
    }

    /// Sign only the given input indices (offers: taker signs their own
    /// inputs; maker shoulder inputs stay sig-less — replaced by maker_sig).
    pub fn sign_indices(&mut self,
                        sk: &ml_dsa::SigningKey<ml_dsa::MlDsa65>,
                        vk_bytes: &[u8], indices: &[usize]) {
        let txid = self.txid();
        for &i in indices {
            if let Some(input) = self.inputs.get_mut(i) {
                input.vk = vk_bytes.to_vec();
                input.sig = crate::addr::sign(sk, &txid);
            }
        }
    }
}

/// ⚠ M1 placeholder for the owner binding of a proof-bound pool spend.
/// The circuit itself binds the payment-intent (nullifier key) inside the
/// proof; until the guest publishes the owner commitment as a public
/// input (M0-b), the chain binds the spend to an owner key with an ML-DSA
/// signature over this DOMAIN-SEPARATED message — the pool analog of the
/// Tier-2 note-spend ownership rule, but scoped so a plain transfer
/// signature can never be replayed onto a pool spend.
pub fn pool_owner_message(txid: &[u8; 32]) -> [u8; 32] {
    let mut msg = Vec::with_capacity(44);
    msg.extend_from_slice(b"pool-owner");
    msg.extend_from_slice(txid);
    blake2b_256(&msg)
}

pub fn verify_proof_spend_signature(tx: &Transaction, input: &TxIn) -> bool {
    let Some(ps) = &input.proof_spend else {
        return false;
    };
    let _ = ps;
    let Some(vk) = vk_from_bytes(&input.vk) else {
        return false;
    };
    dsa_verify(&vk, &pool_owner_message(&tx.txid()), &input.sig)
}

pub fn merkle_root(txids: &[[u8; 32]]) -> [u8; 32] {
    if txids.is_empty() {
        return [0u8; 32];
    }
    let mut level: Vec<[u8; 32]> = txids.to_vec();
    while level.len() > 1 {
        if !level.len().is_multiple_of(2) {
            level.push(level[level.len() - 1]); // duplicate-last (BIP-141 style)
        }
        let mut next = Vec::with_capacity(level.len() / 2);
        for pair in level.chunks(2) {
            let mut buf = Vec::with_capacity(64);
            buf.extend_from_slice(&pair[0]);
            buf.extend_from_slice(&pair[1]);
            next.push(blake2b_256(&buf));
        }
        level = next;
    }
    level[0]
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct BlockHeader {
    pub version: u32,
    pub height: u64,
    pub prev_hash: String,      // hex blake2b-256 of the parent header payload
    pub merkle_root: String,
    pub timestamp: u64,
    pub target: String,         // hex, big-endian compare against `solution`
    pub seed_block: String,     // hex, 64 B — binds the PoW dataset re-key
    pub note_root: String,      // hex 32 B — note-merkle root after this block
    pub nonce: u64,
    pub solution: String,       // hex 32 B — final hash of the OctetHash attempt
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Block {
    pub header: BlockHeader,
    pub txs: Vec<Transaction>,
}

impl Block {
    /// The bytes fed to OctetHash: header payload without nonce/solution.
    pub fn pow_header(&self) -> [u8; 32] {
        let shadow = (
            self.header.version,
            self.header.height,
            &self.header.prev_hash,
            &self.header.merkle_root,
            self.header.timestamp,
            &self.header.target,
            &self.header.seed_block,
            &self.header.note_root,
        );
        blake2b_256(&serde_json::to_vec(&shadow).expect("serialize"))
    }

    /// Header identity (includes nonce + solution).
    pub fn block_id(&self) -> [u8; 32] {
        blake2b_256(&serde_json::to_vec(&self.header).expect("serialize"))
    }

    pub fn block_id_hex(&self) -> String {
        hex::encode(self.block_id())
    }

    /// Does this block carry any tier-3 pool operation? (drives the pool
    /// root-window push and the /api/pool/stream records.)
    pub fn touches_pool(&self) -> bool {
        self.txs.iter().any(Transaction::has_pool_fields)
    }
}

/// UTXO set: (txid, out_index) -> (commit_hex, amount).
pub type UtxoSet = std::collections::HashMap<(String, u32), (String, u64)>;

#[derive(Debug)]
pub enum ValidationError {
    PrevHashMismatch { expected: String, got: String },
    HeightMismatch { expected: u64, got: u64 },
    MerkleMismatch,
    PowMismatch,
    TargetNotMet,
    CoinbaseMissing,
    CoinbaseWrongSubsidy { expected: u64, got: u64 },
    /// Post-activation reserve split violations (docs/pow.md §7.2): the
    /// coinbase must carry EXACTLY one output locked to params.reserve_address
    /// paying exactly reserve_share; everything else (miner, pool fee)
    /// receives the remainder including the rounding dust.
    CoinbaseReserveMissing { expected: u64 },
    CoinbaseReserveOutputs { count: usize },
    CoinbaseReserveWrongAmount { expected: u64, got: u64 },
    CoinbaseHeightMismatch { expected: u64 },
    SeedBlockMismatch { expected: String, got: String },
    TargetMismatch { expected: String, got: String },
    NoteRootMismatch { expected: String, got: String },
    NoteSpendInvalid { index: usize },
    NoteDoubleSpend { index: usize },
    TimestampNotMonotonic { mtp: u64, got: u64 },
    TimestampTooFarFuture { max: u64, got: u64 },
    DoubleSpend,
    UnknownOutpoint,
    BadSignature { input_index: usize },
    Overspend { in_total: u64, out_total: u64 },
    EmptyOutputs,
    BlockTooLarge,
    Pool(String),
    PoolBudget { total: i128 },
    PoolTxLimit { count: usize },
}

/// Validate a block against the current tip (p.chain is the tip header hash).
/// Recomputes balances implied by the block's txs.
/// Everything the validator needs about the current tip — all on-chain data,
/// so every node computes identical expectations for the same block.
pub struct TipContext<'a> {
    pub height: u64,
    pub prev_hash: &'a str,
    pub tip_solution: &'a [u8],
    pub tip_target: [u8; 32],
    /// Median of the last 11 block timestamps (chain data, Bitcoin-style):
    /// the base for the declared timestamp (lower bound + retarget input).
    pub mtp: u64,
    /// Node-local clock (Bitcoin-style MAX_FUTURE check): the upper bound is
    /// node-local because a purely chain-derived bound would make mining
    /// impossible after any chain idle longer than the bound. Nondeterminism
    /// is bounded by clock drift (seconds); future-timestamp attacks beyond
    /// the bound are rejected by every honest node (documented trade-off).
    pub node_now: u64,
    /// Timestamp of the retarget-window start block (height−interval) —
    /// the elapsed time of the window is measured from it.
    pub window_start_ts: u64,
    /// Note-merkle root as of the tip (before this block's note outputs).
    pub note_root: [u8; 32],
}

#[allow(clippy::too_many_arguments)] // TipContext absorbed 5; tree+pool remain
#[allow(clippy::type_complexity)] // the receipt-verification hook signature
pub fn validate_block(
    block: &Block,
    params: &Params,
    tip: &TipContext,
    utxo: &UtxoSet,
    note_tree: &crate::notes::NoteMerkleTree,
    nullifier_pool: &std::collections::HashSet<String>,
    pool: &crate::pool::PoolState,
    // verification hook: (payment_hex, receipt_b64) -> Ok(journal bytes);
    // production: crate::proof::verify_pool_payment (risc0 verify)
    verify_payment: &(dyn Fn(&str, &str) -> Result<[u8; 284], String> + Sync),
    cache: &[Vec<u8>],
    seed_epoch: &[u8],
) -> Result<UtxoSet, ValidationError> {
    let height = tip.height;
    let prev_hash = tip.prev_hash;
    let size = serde_json::to_vec(block).map(|v| v.len()).unwrap_or(usize::MAX);
    if size > params.max_block_bytes {
        return Err(ValidationError::BlockTooLarge);
    }
    if block.header.height != height {
        return Err(ValidationError::HeightMismatch {
            expected: height,
            got: block.header.height,
        });
    }
    if block.header.prev_hash != prev_hash {
        return Err(ValidationError::PrevHashMismatch {
            expected: prev_hash.to_string(),
            got: block.header.prev_hash.clone(),
        });
    }
    // merkle
    let txids: Vec<[u8; 32]> = block.txs.iter().map(|t| t.txid()).collect();
    let root = merkle_root(&txids);
    if hex::encode(root) != block.header.merkle_root {
        return Err(ValidationError::MerkleMismatch);
    }
    // coinbase
    let coinbase = block.txs.first().ok_or(ValidationError::CoinbaseMissing)?;
    if !coinbase.is_coinbase() {
        return Err(ValidationError::CoinbaseMissing);
    }
    if coinbase.has_pool_fields() {
        return Err(ValidationError::Pool("coinbase cannot carry a pool operation".into()));
    }
    // BIP-34 analog: coinbase commits to its own height (gate K2)
    if parse_coinbase_height(&coinbase.inputs[0].prev_txid) != Some(height) {
        return Err(ValidationError::CoinbaseHeightMismatch { expected: height });
    }
    // timestamp rules (gate C1/C2):
    // lower bound (chain data, deterministic): ts > MTP(11)
    // upper bound (Bitcoin-style, node-local): ts <= now + 12 * block_time —
    // stops future-timestamp difficulty attacks; a purely chain-derived
    // upper bound would brick mining after any chain idle > bound
    if block.header.timestamp <= tip.mtp {
        return Err(ValidationError::TimestampNotMonotonic {
            mtp: tip.mtp,
            got: block.header.timestamp,
        });
    }
    let max_ts = tip.node_now + 12 * params.block_time_secs;
    if block.header.timestamp > max_ts {
        return Err(ValidationError::TimestampTooFarFuture {
            max: max_ts,
            got: block.header.timestamp,
        });
    }
    // header-only retarget continuity BEFORE the expensive light-path solve:
    // windowed (every retarget_interval blocks), input derived ONLY from
    // chain data: window elapsed = block ts − window-start ts
    let expected_target: [u8; 32] = if params.retarget_interval > 0
        && height.is_multiple_of(params.retarget_interval)
    {
        let window = block.header.timestamp.saturating_sub(tip.window_start_ts);
        crate::params::next_target(&tip.tip_target,
                                   window / params.retarget_interval.max(1),
                                   params.block_time_secs)
    } else {
        tip.tip_target
    };
    if hex::encode(expected_target) != block.header.target {
        return Err(ValidationError::TargetMismatch {
            expected: hex::encode(expected_target),
            got: block.header.target.clone(),
        });
    }
    // per-block re-key binding (gate K1): the dataset keystream seed is
    // derived from the parent solution and the new height — a miner cannot
    // pin one dataset across blocks (pow.md §4.3)
    let expected_seed = crate::pow::block_seed(tip.tip_solution, height);
    if hex::encode(&expected_seed) != block.header.seed_block {
        return Err(ValidationError::SeedBlockMismatch {
            expected: hex::encode(&expected_seed),
            got: block.header.seed_block.clone(),
        });
    }
    let expected_subsidy = subsidy_at(params, height);
    let cb_out: u64 = coinbase.outputs.iter().map(|o| o.amount).sum();
    if cb_out != expected_subsidy {
        return Err(ValidationError::CoinbaseWrongSubsidy {
            expected: expected_subsidy,
            got: cb_out,
        });
    }
    // Reserve split (docs/pow.md §7.2), enforced ONLY at/after activation —
    // pre-activation blocks validate by the old rule above (byte-compat).
    // Shape: exactly ONE output locked to params.reserve_address paying
    // exactly reserve_share = floor(subsidy * reserve_bps / 10000); less,
    // more, a second reserve output, or a different reserve address all
    // fail. The miner side (and optional pool-fee outputs) absorbs the
    // remainder — the rounding dust deterministically belongs to the miner.
    let reserve_share = crate::params::reserve_share(params, height);
    if reserve_share > 0 {
        let reserve_commit = hex::encode(params.reserve_address);
        let mut reserve_outs =
            coinbase.outputs.iter().filter(|o| o.commit == reserve_commit);
        let Some(reserve_out) = reserve_outs.next() else {
            return Err(ValidationError::CoinbaseReserveMissing {
                expected: reserve_share,
            });
        };
        if reserve_outs.next().is_some() {
            return Err(ValidationError::CoinbaseReserveOutputs {
                count: coinbase.outputs.iter()
                    .filter(|o| o.commit == reserve_commit).count(),
            });
        }
        if reserve_out.amount != reserve_share {
            return Err(ValidationError::CoinbaseReserveWrongAmount {
                expected: reserve_share,
                got: reserve_out.amount,
            });
        }
    }
    let cb_txid_hex = hex::encode(coinbase.txid());
    let mut next: UtxoSet = utxo.clone();
    for (out_idx, out) in coinbase.outputs.iter().enumerate() {
        next.insert((cb_txid_hex.clone(), out_idx as u32),
                    (out.commit.clone(), out.amount));
    }
    // Tier 2: note outputs of this block — appended to the tip tree; the
    // resulting root must match the header claim
    let mut tree = note_tree.clone();

    let mut spent: std::collections::HashSet<String> = nullifier_pool.clone();
    // Tier 3: pool state clone — budget/nullifiers thread through the
    // block's txs exactly like the note tree clone above
    let mut pool = pool.clone();
    let mut pool_txs = 0usize;
    // PoW: light-path recompute from cache (the oracle-consistent check)
    let pow_header = block.pow_header();
    let nonce = block.header.nonce;
    // the enforced seed (== header.seed_block, checked above) drives the PoW
    let solution = crate::pow::solve(&pow_header, nonce, &params.profile,
                                     cache, seed_epoch, &expected_seed, None);
    if hex::encode(&solution) != block.header.solution {
        return Err(ValidationError::PowMismatch);
    }
    // PoW must meet the (already validated) target
    if solution.as_slice() > expected_target.as_slice() {
        return Err(ValidationError::TargetNotMet);
    }
    // transactions
    for (idx, tx) in block.txs.iter().enumerate().skip(1) {
        if tx.outputs.is_empty() {
            return Err(ValidationError::EmptyOutputs);
        }
        let txid = tx.txid();
        let mut in_total = 0u64;
        for (in_idx, input) in tx.inputs.iter().enumerate() {
            // Tier 3 proof-bound pool spend: ownership is the ZK statement
            if input.proof_spend.is_some() {
                if input.note_spend.is_some() {
                    return Err(ValidationError::Pool("proof spend cannot \
                                                      combine a note spend".into()));
                }
                if !verify_proof_spend_signature(tx, input) {
                    return Err(ValidationError::Pool("bad proof-spend owner \
                                                      signature".into()));
                }
                continue; // no transparent value; economics = the journal
            }
            // Tier 2 note spend: opening + merkle membership + nullifier
            if let Some(ns) = &input.note_spend {
                let commit = ns.opening.commit();
                let nf = crate::notes::nullifier(&ns.opening.rho, &commit);
                if hex::encode(nf) != input.prev_txid {
                    return Err(ValidationError::NoteSpendInvalid {
                        index: in_idx,
                    });
                }
                if !crate::notes::verify_merkle_path(
                    commit, ns.index, &ns.path, &tip.note_root,
                ) {
                    return Err(ValidationError::NoteSpendInvalid {
                        index: in_idx,
                    });
                }
                // ownership: the note owner's key signs the txid
                let Some(vk) = vk_from_bytes(&ns.opening.vk) else {
                    return Err(ValidationError::NoteSpendInvalid {
                        index: in_idx,
                    });
                };
                if !dsa_verify(&vk, &txid, &input.sig) {
                    return Err(ValidationError::NoteSpendInvalid {
                        index: in_idx,
                    });
                }
                if spent.contains(&hex::encode(nf)) {
                    return Err(ValidationError::NoteDoubleSpend {
                        index: in_idx,
                    });
                }
                spent.insert(hex::encode(nf));
                in_total += ns.opening.amount;
                continue;
            }
            let key = (input.prev_txid.clone(), input.out_index);
            let Some((commit, amount)) = next.get(&key) else {
                return Err(ValidationError::UnknownOutpoint);
            };
            // signature over this tx's txid, by the key that owns the outpoint
            if hex::encode(commit_of_vk(&input.vk)) != *commit
                || !dsa_verify(
                    &crate::addr::vk_from_bytes(&input.vk)
                        .ok_or(ValidationError::BadSignature { input_index: idx })?,
                    &txid,
                    &input.sig,
                )
            {
                return Err(ValidationError::BadSignature { input_index: idx });
            }
            in_total += amount;
            next.remove(&key);
        }
        // Tier 3: strict journal/tx-shape rules + pool state transition
        // (shared with the node mempool path — see pool::check_pool_tx).
        // For a deposit `in_total` is exactly the transparent input total
        // (note/proof inputs are rejected by the pool check itself).
        let plan = crate::pool::check_pool_tx(tx, &pool, &std::collections::HashSet::new(), in_total)
            .map_err(ValidationError::Pool)?;
        let is_pool_tx = plan.is_some();
        if let Some(plan) = plan {
            pool_txs += 1;
            if pool_txs > crate::pool::MAX_POOL_TXS_PER_BLOCK {
                return Err(ValidationError::PoolTxLimit { count: pool_txs });
            }
            tx.verify_pool_receipt(verify_payment).map_err(ValidationError::Pool)?;
            pool.apply(&plan).map_err(|e| match e {
                crate::pool::PoolError::Budget { total } => {
                    ValidationError::PoolBudget { total }
                }
                other => ValidationError::Pool(format!("{other:?}")),
            })?;
        }
        // the generic conservation rule: a proof-bound pool tx conserves
        // value inside the verified journal, not across the transparent
        // side (an exit legitimately pays out (exit_dest, exit_amount)
        // from pool value); a deposit closes by the exact SPEC-v2 equation
        // enforced by check_pool_tx above
        let out_total: u64 = tx.outputs.iter().map(|o| o.amount).sum();
        if !is_pool_tx && out_total > in_total {
            return Err(ValidationError::Overspend { in_total, out_total });
        }
        for (out_idx, out) in tx.outputs.iter().enumerate() {
            if out.pool_out.is_some() {
                continue; // pool value lives in the pool, not the utxo set
            }
            if let Some(nc) = &out.note_commit {
                let Ok(commit32) = hex::decode(nc) else {
                    return Err(ValidationError::NoteSpendInvalid {
                        index: out_idx,
                    });
                };
                if commit32.len() == 32 {
                    let mut c = [0u8; 32];
                    c.copy_from_slice(&commit32);
                    tree.push(c);
                }
                // note output: the commit field carries the NOTE commit,
                // not a transparent commit — no sender leak
                continue;
            }
            next.insert((hex::encode(txid), out_idx as u32),
                        (out.commit.clone(), out.amount));
        }
    }
    // the node mirrors pool state through the same replay as note updates
    // (apply_pool_updates) — the cloned state here only sequences the
    // block's pool txs (nullifiers, budgets, roots) for validation
    Ok(next)
}

/// Insert outputs with proper indices (called inside apply above — kept as a
/// helper for tests that build custom flows).
pub fn insert_outputs(utxo: &mut UtxoSet, txid_hex: &str, tx: &Transaction) {
    for (idx, out) in tx.outputs.iter().enumerate() {
        utxo.insert((txid_hex.to_string(), idx as u32),
                    (out.commit.clone(), out.amount));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The historical wire form of a plain transparent tx (pre-Tier-3):
    /// new fields must be skipped and the payload shape unchanged, so the
    /// old txid survives byte-identical re-serialization.
    #[test]
    fn old_tx_json_and_txid_unchanged() {
        // captured pre-change wire JSON (chain files): note_spend/note_commit
        // are always present; `offer` was skip_serializing_if="none", so it
        // never appeared when absent — the new optional fields must not
        // appear either.
        const OLD_JSON: &str = r#"{"version":1,"inputs":[{"prev_txid":"aa55","out_index":0,"vk":[1,2,3],"sig":[4,5,6],"note_spend":null}],"outputs":[{"commit":"bb66","amount":42,"note_commit":null}]}"#;
        let tx: Transaction = serde_json::from_str(OLD_JSON).expect("old json parses");
        // re-serialization is byte-identical (pool fields skip if none)
        assert_eq!(serde_json::to_string(&tx).unwrap(), OLD_JSON,
                   "new fields changed the historical JSON bytes");
        // the txid equals the value pre-Tier-3 code produces (golden:
        // blake2b-256 of the captured pre-change payload tuple, verified
        // independently against tests/pool_compat.rs old_unsigned_payload)
        assert_eq!(
            tx.txid_hex(),
            "17c9a20e1d8f05e23c0ec1e7baea154d0c2a4edca799a3f2ee105e00631d5a94",
            "txid drifted from the historical payload shape"
        );
        // a proof spend and a deposit journal bind into the txid
        let mut tx2 = tx.clone();
        tx2.inputs[0].proof_spend = Some(ProofSpend {
            payment: "00".repeat(284),
            receipt: "AAA=".into(),
        });
        assert_ne!(tx2.txid(), tx.txid(), "proof_spend must bind into the txid");
        let mut tx3 = tx.clone();
        tx3.pool_payment = Some("02000000".repeat(71));
        assert_ne!(tx3.txid(), tx.txid(), "pool_payment must bind into the txid");
        let journal_only_id = tx3.txid();
        tx3.pool_receipt = Some("AQ==".into());
        assert_ne!(tx3.txid(), journal_only_id);
        let original = tx3.txid();
        tx3.pool_receipt = Some("Ag==".into());
        assert_ne!(original, tx3.txid(), "the payer signs the exact deposit receipt");
        let tx4: Transaction = serde_json::from_str(
            &serde_json::to_string(&tx2).unwrap(),
        ).expect("pool tx roundtrips");
        assert_eq!(tx4.txid(), tx2.txid());
    }
}
