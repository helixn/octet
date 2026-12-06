//! Tier-3 shielded pool (SPEC-v2): domain-separated depth-32 commitment
//! tree, pool state (root window, nullifiers, budget) and the node-side
//! rules that wrap the zkVM-verified 284-byte payment journal.
//!
//! The digest scheme is imported VERBATIM from `vc-payment-relation`
//! (the predicate's source of truth): BLAKE2b-256 under the domain prefix
//! `VC/pool-research/1\0` with 4-byte-LE length-prefixed fields. The tree
//! layout mirrors the predicate's membership math exactly:
//!   leaf   = digest(b"leaf",   scope, commitment)
//!   branch = digest(b"branch", scope, l, r)
//!   empty  = digest(b"empty",  scope)   (depth 0; depth d: branch(e,e))
//! so a wallet-built witness path verifies against the node's root, and a
//! note committed in one pool can never open in another (scope pinning).
use std::collections::{HashSet, VecDeque};

use crate::tx::{Transaction, TxOut};

/// Depth of the pool commitment tree (predicate: 32 levels).
pub const POOL_DEPTH: usize = 32;
/// Canonical pool id (SPEC-v2): 32-byte word with the id as bytes — the
/// wallet fixtures freeze it as b"\x01"*32 (proof_fixture.SCOPE,
/// note_delivery.EXPERIMENTAL_SCOPE); any other value diverges from every
/// wallet payment and proof journal.
pub const POOL_ID: [u8; 32] = [0x01; 32];
/// VCP1 envelope payload size (the envelope that travels in `PoolOut`).
pub const ENVELOPE_LEN: usize = 1156;
/// How many historical pool roots stay spendable anchors.
pub const ROOT_WINDOW: usize = 64;
/// Per-block cap on pool transactions (receipts are ~298 KB base64 each —
/// the 1 MiB block budget allows only a handful; M0-b may revisit).
pub const MAX_POOL_TXS_PER_BLOCK: usize = 2;
/// The v2 journal is a fixed 284-byte statement.
pub const JOURNAL_LEN: usize = 284;

pub const KIND_TRANSFER: u8 = 0;
pub const KIND_EXIT: u8 = 1;
pub const KIND_DEPOSIT: u8 = 2;

pub type MerklePath = Vec<[u8; 32]>;

/// Domain-separated digest (delegates to the relation crate so the node
/// cannot drift from the predicate's scheme).
pub fn pool_digest(tag: &[u8], fields: &[&[u8]]) -> [u8; 32] {
    vc_payment_relation::digest(tag, fields)
}

/// pool scope = digest(b"scope", genesis block id, POOL_ID).
pub fn pool_scope(genesis_id: &[u8; 32]) -> [u8; 32] {
    pool_digest(b"scope", &[genesis_id, &POOL_ID])
}

/// envelope hash binding an on-chain ciphertext to the journal word.
pub fn envelope_digest(env: &[u8]) -> [u8; 32] {
    pool_digest(b"envelope", &[env])
}

fn hex32(s: &str) -> Option<[u8; 32]> {
    if s.len() != 64 {
        return None;
    }
    let raw = hex::decode(s).ok()?;
    raw.try_into().ok()
}

fn zero_word() -> [u8; 32] {
    [0u8; 32]
}

/// Decode + pin the 284-byte v2 journal (offsets per SPEC-v2.md). The
/// header (version/kind/reserved) and the per-kind zero-field table are
/// enforced here so every caller sees the same statement.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Journal {
    pub kind: u8,
    pub scope: [u8; 32],
    pub anchor: [u8; 32],
    pub nullifier: [u8; 32],
    pub out0: [u8; 32],
    pub envhash0: [u8; 32],
    pub out1: [u8; 32],
    pub envhash1: [u8; 32],
    pub exit_dest: [u8; 32],
    pub exit_amount: u64,
    pub deposit_total: u64,
    pub fee: u64,
}

impl Journal {
    pub fn decode(bytes: &[u8]) -> Result<Journal, String> {
        if bytes.len() != JOURNAL_LEN {
            return Err(format!("journal must be {JOURNAL_LEN} bytes, got {}", bytes.len()));
        }
        if bytes[0] != 2 {
            return Err("not a v2 payment".into());
        }
        let kind = bytes[1];
        if kind > KIND_DEPOSIT {
            return Err("unknown payment kind".into());
        }
        if bytes[2] != 0 || bytes[3] != 0 {
            return Err("reserved bytes must be zero".into());
        }
        let word = |i: usize| -> [u8; 32] {
            bytes[4 + 32 * i..4 + 32 * (i + 1)].try_into().expect("slice")
        };
        let num = |i: usize| -> u64 {
            u64::from_le_bytes(bytes[260 + 8 * i..268 + 8 * i].try_into().expect("slice"))
        };
        let j = Journal {
            kind,
            scope: word(0),
            anchor: word(1),
            nullifier: word(2),
            out0: word(3),
            envhash0: word(4),
            out1: word(5),
            envhash1: word(6),
            exit_dest: word(7),
            exit_amount: num(0),
            deposit_total: num(1),
            fee: num(2),
        };
        // per-kind field enforcement — mirrors SPEC-v2.md's zero-field table
        if j.out0 == j.out1 && j.out0 != zero_word() {
            return Err("duplicate output commitments".into());
        }
        match kind {
            KIND_TRANSFER => {
                if j.exit_dest != zero_word() || j.exit_amount != 0 || j.deposit_total != 0 {
                    return Err("transfer carries transparent fields".into());
                }
            }
            KIND_EXIT => {
                if j.exit_dest == zero_word() || j.exit_amount == 0 {
                    return Err("exit destination and amount are required".into());
                }
                if j.out1 != zero_word() || j.envhash1 != zero_word() {
                    return Err("exit has no second output".into());
                }
                if j.out0 == zero_word() || j.envhash0 == zero_word() {
                    return Err("exit change slot must open a real note".into());
                }
                if j.deposit_total != 0 {
                    return Err("exit carries a deposit amount".into());
                }
            }
            _ => {
                if j.anchor != zero_word()
                    || j.nullifier != zero_word()
                    || j.exit_dest != zero_word()
                    || j.exit_amount != 0
                {
                    return Err("deposit carries spend fields".into());
                }
                if j.deposit_total == 0 {
                    return Err("empty deposit".into());
                }
            }
        }
        Ok(j)
    }
}

/// Wallet-side journal builder — the exact inverse of `Journal::decode`,
/// byte-identical to payment_model.encode_payment_v2 (fixtures, tests).
#[allow(clippy::too_many_arguments)] // fixed 284-B v2 statement layout
pub fn encode_journal(kind: u8, scope: &[u8; 32], anchor: &[u8; 32],
                      nullifier: &[u8; 32], out0: &[u8; 32], envhash0: &[u8; 32],
                      out1: &[u8; 32], envhash1: &[u8; 32],
                      exit_dest: &[u8; 32], exit_amount: u64,
                      deposit_total: u64, fee: u64) -> [u8; JOURNAL_LEN] {
    let mut b = [0u8; JOURNAL_LEN];
    b[0] = 2;
    b[1] = kind;
    b[4..36].copy_from_slice(scope);
    b[36..68].copy_from_slice(anchor);
    b[68..100].copy_from_slice(nullifier);
    b[100..132].copy_from_slice(out0);
    b[132..164].copy_from_slice(envhash0);
    b[164..196].copy_from_slice(out1);
    b[196..228].copy_from_slice(envhash1);
    b[228..260].copy_from_slice(exit_dest);
    b[260..268].copy_from_slice(&exit_amount.to_le_bytes());
    b[268..276].copy_from_slice(&deposit_total.to_le_bytes());
    b[276..284].copy_from_slice(&fee.to_le_bytes());
    b
}

/// A VCP1 shielded parcel: fixed 2548 B = magic ‖ v1 232-B payment ‖ env0 ‖
/// env1, the relay format the journal's envelope hashes bind. The v2
/// journal is 284 B and travels in the tx itself — the parcel stays the
/// transport for the v1 envelope scheme (see docs/crypto.md §3-4).
pub const PARCEL_LEN: usize = 2548;

/// Strict parcel validation (journal side effects: none).
pub fn validate_parcel(bytes: &[u8]) -> Result<(), String> {
    if bytes.len() != PARCEL_LEN {
        return Err(format!(
            "parcel must be exactly {PARCEL_LEN} bytes, got {}",
            bytes.len()
        ));
    }
    if &bytes[0..4] != b"VCP1" {
        return Err("bad parcel magic (expected VCP1)".into());
    }
    let payment = &bytes[4..236];
    let env0 = &bytes[236..1392];
    let env1 = &bytes[1392..2548];
    if payment[128..160] != envelope_digest(env0) {
        return Err("payment does not bind envelope 0".into());
    }
    if payment[192..224] != envelope_digest(env1) {
        return Err("payment does not bind envelope 1".into());
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// depth-32 domain-separated commitment tree (append-only, empty-padded)
// ---------------------------------------------------------------------------

#[derive(Clone)]
pub struct PoolTree {
    scope: [u8; 32],
    leaves: Vec<[u8; 32]>,
}

impl PoolTree {
    pub fn new(scope: [u8; 32]) -> Self {
        PoolTree { scope, leaves: Vec::new() }
    }

    pub fn scope(&self) -> [u8; 32] {
        self.scope
    }

    pub fn push(&mut self, commit: [u8; 32]) -> usize {
        self.leaves.push(commit);
        self.leaves.len() - 1
    }

    pub fn leaves(&self) -> &[[u8; 32]] {
        &self.leaves
    }

    pub fn len(&self) -> usize {
        self.leaves.len()
    }

    pub fn is_empty(&self) -> bool {
        self.leaves.is_empty()
    }

    pub fn leaf_index_of(&self, commit: &[u8; 32]) -> Option<usize> {
        self.leaves.iter().position(|c| c == commit)
    }

    fn leaf(&self, commit: &[u8; 32]) -> [u8; 32] {
        pool_digest(b"leaf", &[&self.scope, commit])
    }

    fn branch(&self, l: &[u8; 32], r: &[u8; 32]) -> [u8; 32] {
        pool_digest(b"branch", &[&self.scope, l, r])
    }

    fn empty_at(&self, depth: usize) -> [u8; 32] {
        let mut e = pool_digest(b"empty", &[&self.scope]);
        for _ in 0..depth {
            e = self.branch(&e, &e);
        }
        e
    }

    /// Root of the depth-32 tree over the current leaves (missing slots
    /// empty-padded — identical fold to proof_fixture.membership()).
    pub fn root(&self) -> [u8; 32] {
        if self.leaves.is_empty() {
            return self.empty_at(POOL_DEPTH);
        }
        let mut nodes: Vec<[u8; 32]> = self.leaves.iter().map(|l| self.leaf(l)).collect();
        let mut empty = self.empty_at(0);
        for _ in 0..POOL_DEPTH {
            if nodes.len() % 2 == 1 {
                nodes.push(empty);
            }
            nodes = nodes.chunks(2).map(|p| self.branch(&p[0], &p[1])).collect();
            empty = self.branch(&empty, &empty);
        }
        nodes[0]
    }

    /// 32 sibling words for `commit`'s first occurrence (bottom-up). The
    /// node offers no path endpoint (privacy); this exists for tests and
    /// local wallet tooling.
    pub fn path(&self, commit: &[u8; 32]) -> Option<MerklePath> {
        let mut idx = self.leaf_index_of(commit)?;
        let mut nodes: Vec<[u8; 32]> = self.leaves.iter().map(|l| self.leaf(l)).collect();
        let mut empty = self.empty_at(0);
        let mut out = MerklePath::new();
        for _ in 0..POOL_DEPTH {
            if nodes.len() % 2 == 1 {
                nodes.push(empty);
            }
            out.push(nodes[idx ^ 1]);
            nodes = nodes.chunks(2).map(|p| self.branch(&p[0], &p[1])).collect();
            empty = self.branch(&empty, &empty);
            idx /= 2;
        }
        Some(out)
    }

    /// Verify a wallet-built path against a claimed root.
    pub fn verify_path(&self, commit: &[u8; 32], position: u32,
                       path: &MerklePath, root: &[u8; 32]) -> bool {
        if path.len() != POOL_DEPTH {
            return false;
        }
        let mut node = self.leaf(commit);
        for (level, sibling) in path.iter().enumerate() {
            let (l, r) = if (position >> level) & 1 == 1 {
                (sibling, &node)
            } else {
                (&node, sibling)
            };
            node = self.branch(l, r);
        }
        node == *root
    }
}

// ---------------------------------------------------------------------------
// pool state: root window, spent nullifiers, budget
// ---------------------------------------------------------------------------

#[derive(Debug)]
pub enum PoolError {
    UnknownAnchor { anchor: String },
    DoubleSpend { nullifier: String },
    Budget { total: i128 },
}

/// What one pool transaction does to the state (derived from its journal
/// and the strict tx-shape checks — see `check_pool_tx`).
#[derive(Clone, Debug)]
pub struct PoolPlan {
    pub kind: u8,
    /// Spend kinds: the anchor root that must sit inside the window.
    pub anchor: Option<[u8; 32]>,
    /// Spend kinds: the keyed nullifier to burn.
    pub nullifier: Option<[u8; 32]>,
    /// Non-zero output commitments in journal order (tree pushes).
    pub commits: Vec<[u8; 32]>,
    /// Budget delta: -fee (transfer), -(exit_amount+fee) (exit),
    /// +deposit_total (deposit). The journal counts the fee exactly once.
    pub delta: i128,
}

#[derive(Clone)]
pub struct PoolState {
    pub tree: PoolTree,
    /// Anchors spendable: the genesis (empty) root plus the root after
    /// every block that touched the pool, capped at the last ROOT_WINDOW.
    pub roots: VecDeque<[u8; 32]>,
    pub spent_nullifiers: HashSet<String>,
    /// Σ deposits − Σ exits − Σ fees; pool value can never go negative.
    pub total: i128,
}

impl PoolState {
    pub fn new(genesis_id: &[u8; 32]) -> Self {
        let tree = PoolTree::new(pool_scope(genesis_id));
        let root = tree.root();
        PoolState {
            tree,
            roots: VecDeque::from([root]),
            spent_nullifiers: HashSet::new(),
            total: 0,
        }
    }

    pub fn scope(&self) -> [u8; 32] {
        self.tree.scope()
    }

    pub fn root(&self) -> [u8; 32] {
        self.tree.root()
    }

    /// Apply one pool transaction's effect. Consensus-critical ordering:
    /// anchor ∈ window → nullifier fresh → budget ≥ 0 → commit changes.
    /// The operation is ATOMIC: a rejected plan leaves the state untouched
    /// (a failed block must never burn nullifiers or move the budget —
    /// replay and reorg rebuilds depend on this).
    pub fn apply(&mut self, plan: &PoolPlan) -> Result<(), PoolError> {
        if let Some(a) = &plan.anchor {
            if !self.roots.iter().any(|r| r == a) {
                return Err(PoolError::UnknownAnchor { anchor: hex::encode(a) });
            }
        }
        if let Some(nf) = &plan.nullifier {
            if self.spent_nullifiers.contains(&hex::encode(nf)) {
                return Err(PoolError::DoubleSpend { nullifier: hex::encode(nf) });
            }
        }
        let new_total = self.total + plan.delta;
        if new_total < 0 {
            return Err(PoolError::Budget { total: new_total });
        }
        if let Some(nf) = &plan.nullifier {
            self.spent_nullifiers.insert(hex::encode(nf));
        }
        for c in &plan.commits {
            self.tree.push(*c);
        }
        self.total = new_total;
        Ok(())
    }

    /// Record the post-block root if the block touched the pool.
    pub fn after_block(&mut self, touched: bool) {
        if touched {
            self.roots.push_back(self.tree.root());
            while self.roots.len() > ROOT_WINDOW {
                self.roots.pop_front();
            }
        }
    }
}

// ---------------------------------------------------------------------------
// tx-level pool rules (SPEC-v2 "Economics (node-side)")
// ---------------------------------------------------------------------------

/// A pool_out record decoded from the chain.
pub struct DecodedPoolOut {
    pub commit: [u8; 32],
    pub envhash: [u8; 32],
    pub envelope: Vec<u8>,
}

impl DecodedPoolOut {
    pub fn decode(out: &TxOut) -> Result<DecodedPoolOut, String> {
        let po = out.pool_out.as_ref().expect("pool_out checked by caller");
        if out.amount != 0 {
            return Err("pool output must carry amount 0 (values are hidden)".into());
        }
        let commit = hex32(&po.commit).ok_or("pool out commit must be 64 hex chars")?;
        let envhash = hex32(&po.envhash).ok_or("pool out envhash must be 64 hex chars")?;
        let envelope = crate::proof::base64_decode(&po.envelope, 16384)
            .map_err(|_| "pool out envelope must be strict base64".to_string())?;
        if envelope.len() != ENVELOPE_LEN {
            return Err(format!(
                "pool out envelope must be {ENVELOPE_LEN} bytes, got {}",
                envelope.len()
            ));
        }
        if envelope_digest(&envelope) != envhash {
            return Err("pool out envelope does not match its envhash".into());
        }
        Ok(DecodedPoolOut { commit, envhash, envelope })
    }
}

/// Split outputs into the pool_out prefix (in order) and the transparent
/// remainder (pool_out records, if any, must precede transparent outputs).
pub fn split_pool_outputs(outputs: &[TxOut])
                          -> Result<(Vec<&TxOut>, Vec<&TxOut>), String> {
    let split = outputs.iter().position(|o| o.pool_out.is_none()).unwrap_or(outputs.len());
    let (pool_part, transparent) = outputs.split_at(split);
    if transparent.iter().any(|o| o.pool_out.is_some()) {
        return Err("pool_out outputs must form a prefix of the outputs".into());
    }
    Ok((pool_part.iter().collect(), transparent.iter().collect()))
}

/// Classify + check one transaction's pool rules WITHOUT the (expensive)
/// receipt verification. Shared by `validate_block`, the node's
/// `accept_tx`, the pre-template mempool re-check and the pool-stream
/// replay, so the cheap layer can never diverge between the mempool and
/// the block. Returns None for non-pool transactions. `extra_spent` carries
/// pool nullifiers pending in the mempool (mempool admission only);
/// `transparent_in` is the sum the caller has already verified for the
/// tx's transparent inputs (used by the deposit conservation only — a
/// deposit with note/proof inputs is rejected outright).
pub fn check_pool_tx(tx: &Transaction, pool: &PoolState,
                     extra_spent: &HashSet<String>, transparent_in: u64)
                     -> Result<Option<PoolPlan>, String> {
    let n_proof = tx.inputs.iter().filter(|i| i.proof_spend.is_some()).count();
    let has_payment = tx.pool_payment.is_some();
    if tx.pool_receipt.is_some() && !has_payment {
        return Err("a deposit receipt requires its deposit journal".into());
    }
    let has_pool_out = tx.outputs.iter().any(|o| o.pool_out.is_some());
    if n_proof == 0 && !has_payment && !has_pool_out {
        return Ok(None);
    }
    let j = if let Some(payment_hex) = &tx.pool_payment {
        if n_proof != 0 {
            return Err("a deposit carries a proof spend".into());
        }
        let raw = hex::decode(payment_hex).map_err(|_| "pool_payment must be hex".to_string())?;
        let j = Journal::decode(&raw)?;
        if j.kind != KIND_DEPOSIT {
            return Err("a deposit journal must have kind 2".into());
        }
        j
    } else {
        if n_proof != 1 || tx.inputs.len() != 1 {
            return Err("a proof-bound pool tx needs exactly one proof-spend input".into());
        }
        let input = &tx.inputs[0];
        if input.note_spend.is_some() {
            return Err("proof spend cannot combine a note spend".into());
        }
        if input.vk.is_empty() || input.sig.is_empty() {
            return Err("a proof-bound pool tx needs its owner signature".into());
        }
        let proof = input.proof_spend.as_ref().expect("checked above");
        let raw = hex::decode(&proof.payment).map_err(|_| "payment must be hex".to_string())?;
        let j = Journal::decode(&raw)?;
        if j.kind == KIND_DEPOSIT {
            return Err("a deposit needs no proof spend".into());
        }
        // the input's prev_txid is the public keyed nullifier (pool analog
        // of the Tier-2 note rule) — this also makes the mempool
        // double-spend guard work on (prev_txid, out_index) pairs
        if input.prev_txid != hex::encode(j.nullifier) {
            return Err("proof spend prev_txid must be the journal nullifier".into());
        }
        j
    };
    if j.scope != pool.scope() {
        return Err("wrong pool scope".into());
    }
    let (pool_part, transparent) = split_pool_outputs(&tx.outputs)?;
    let outs: Vec<DecodedPoolOut> = pool_part
        .iter()
        .map(|o| DecodedPoolOut::decode(o))
        .collect::<Result<_, _>>()?;

    // journal outputs → required pool_out prefix (non-zero slots, in order)
    let mut expected: Vec<([u8; 32], [u8; 32])> = Vec::new();
    if j.out0 != zero_word() {
        expected.push((j.out0, j.envhash0));
    }
    if j.out1 != zero_word() {
        expected.push((j.out1, j.envhash1));
    }
    if outs.len() != expected.len() ||
        outs.iter().zip(expected.iter()).any(|(o, (c, h))| o.commit != *c || o.envhash != *h)
    {
        return Err("pool outputs do not match the journal".into());
    }

    let plan = match j.kind {
        KIND_TRANSFER => {
            if !transparent.is_empty() {
                return Err("a transfer must have no transparent outputs".into());
            }
            PoolPlan {
                kind: KIND_TRANSFER,
                anchor: Some(j.anchor),
                nullifier: Some(j.nullifier),
                commits: expected.iter().map(|(c, _)| *c).collect(),
                delta: -(i128::from(j.fee)),
            }
        }
        KIND_EXIT => {
            if transparent.len() != 1 {
                return Err("an exit must have exactly one transparent output".into());
            }
            let t = transparent[0];
            if t.note_commit.is_some() {
                return Err("the exit output must be a plain transparent output".into());
            }
            if t.commit != hex::encode(j.exit_dest) || t.amount != j.exit_amount {
                return Err("the exit output must pay (exit_dest, exit_amount) exactly".into());
            }
            PoolPlan {
                kind: KIND_EXIT,
                anchor: Some(j.anchor),
                nullifier: Some(j.nullifier),
                commits: vec![j.out0],
                delta: -(i128::from(j.exit_amount) + i128::from(j.fee)),
            }
        }
        _ => {
            // deposit: transparent conservation — Σin == Σchange +
            // deposit_total + fee (the fee never enters a note: the
            // 13→12 inflation case is rejected by this equation)
            if tx.inputs.iter().any(|i| i.note_spend.is_some() || i.proof_spend.is_some()) {
                return Err("a deposit can only spend transparent inputs".into());
            }
            let transparent_in = u128::from(transparent_in);
            let change: u128 = transparent.iter().map(|o| u128::from(o.amount)).sum();
            if transparent_in != change + u128::from(j.deposit_total) + u128::from(j.fee) {
                return Err(format!(
                    "deposit balance does not close: in {} change {} deposit_total {} fee {}",
                    transparent_in, change, j.deposit_total, j.fee
                ));
            }
            PoolPlan {
                kind: KIND_DEPOSIT,
                anchor: None,
                nullifier: None,
                commits: expected.iter().map(|(c, _)| *c).collect(),
                delta: i128::from(j.deposit_total),
            }
        }
    };
    // public preconditions against the pool state
    if let Some(a) = &plan.anchor {
        if !pool.roots.iter().any(|r| r == a) {
            return Err("anchor is not a recent pool root".into());
        }
    }
    if let Some(nf) = &plan.nullifier {
        let nf_hex = hex::encode(nf);
        if pool.spent_nullifiers.contains(&nf_hex) || extra_spent.contains(&nf_hex) {
            return Err("pool nullifier already spent".into());
        }
    }
    let mut projected = pool.clone();
    projected.apply(&plan).map_err(|e| match e {
        PoolError::Budget { total } => format!("pool budget would go negative: total {total}"),
        PoolError::UnknownAnchor { anchor } => format!("anchor {anchor} is not a recent pool root"),
        PoolError::DoubleSpend { nullifier } => format!("nullifier {nullifier} already spent"),
    })?;
    Ok(Some(plan))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::addr::blake2b_256;

    /// Scope with the all-zero genesis id — the fixture scope
    /// (proof_fixture.SCOPE == note_delivery.EXPERIMENTAL_SCOPE ==
    /// digest(b"scope", bytes(32), bytes([1]) * 32), pasted verbatim from
    /// a run against the current payment_model.py).
    const FIXTURE_SCOPE: &str =
        "b568ff7c8f041aa61b006153e76162c23d73af4af43da59d97f346ccb639b5f7";

    fn genesis() -> [u8; 32] {
        blake2b_256(b"m1-genesis")
    }

    /// GOLDEN (payment_model.py digest/membership, c_i = blake2b-256(f"m1-note-{i}")):
    ///   leaf0 = b34874cc4e544e2f88fc2c0820adacf212ff925614f85fa198d1c2b2be8bed7c
    ///   root1 = f0cd209dfe2884e912139d6f3dc452d60097aa7019bc6162c9e834b4b2639fc2
    ///   root2 = 90d4f914b2c58417f0ec9b31dfc2fdd9dc4dae635eefd58fe2dddc0e54927de7
    ///   root3 = e822c07d3a8fe7e0b8f15dae8de189711a155f7077d5af389fa5502fc90599ec
    ///   empty = 5197918b208211f563a4dbaa52c4c47342c7c3640b716fac0cffd23337129eac
    ///   scope(0^32) = b568ff7c... (FIXTURE_SCOPE)
    fn python_fixtures() -> Vec<[u8; 32]> {
        [
            "b34874cc4e544e2f88fc2c0820adacf212ff925614f85fa198d1c2b2be8bed7c",
            "f0cd209dfe2884e912139d6f3dc452d60097aa7019bc6162c9e834b4b2639fc2",
            "90d4f914b2c58417f0ec9b31dfc2fdd9dc4dae635eefd58fe2dddc0e54927de7",
            "e822c07d3a8fe7e0b8f15dae8de189711a155f7077d5af389fa5502fc90599ec",
            "5197918b208211f563a4dbaa52c4c47342c7c3640b716fac0cffd23337129eac",
        ]
        .iter()
        .map(|h| hex32(h).expect("golden"))
        .collect()
    }

    fn test_commits() -> Vec<[u8; 32]> {
        (0..3u8)
            .map(|i| blake2b_256(format!("m1-note-{i}").as_bytes()))
            .collect()
    }

    #[test]
    fn digest_matches_payment_model_goldens() {
        let f = python_fixtures();
        let fixture_scope = hex32(FIXTURE_SCOPE).expect("fixture scope");
        // the fixture scope must come out of our own pool_scope at genesis 0
        assert_eq!(pool_scope(&[0u8; 32]), fixture_scope,
                   "pool id/scheme diverged from the wallet fixtures");
        let tree = PoolTree::new(fixture_scope);
        assert_eq!(tree.leaves.len(), 0);
        // GOLDEN leaf0: digest(b"leaf", SCOPE, blake2b(b"m1-note-0"))
        let c0 = blake2b_256(b"m1-note-0");
        assert_eq!(tree.leaf(&c0), f[0]);
        // GOLDEN roots after 1/2/3 pushes of c0..c2
        let mut tree = PoolTree::new(fixture_scope);
        for (i, commit) in test_commits().iter().enumerate() {
            let _ = i;
            tree.push(*commit);
        }
        let c = test_commits();
        assert_eq!(PoolTree::new(fixture_scope).root(), f[4], "GOLDEN empty");
        let mut t1 = PoolTree::new(fixture_scope);
        t1.push(c[0]);
        assert_eq!(t1.root(), f[1], "GOLDEN root1");
        let mut t2 = PoolTree::new(fixture_scope);
        t2.push(c[0]);
        t2.push(c[1]);
        assert_eq!(t2.root(), f[2], "GOLDEN root2");
        assert_eq!(tree.root(), f[3], "GOLDEN root3");
        // envelope digest scheme (b"envelope", env)
        assert_eq!(
            hex::encode(envelope_digest(&[7u8; ENVELOPE_LEN])),
            "bdf6c97a677b5b4ba26b36c84f2d8ea72c28212ba2e8bbfe6fdb0f4378b804a1",
            "GOLDEN env (python: digest(b'envelope', bytes([7])*1156))"
        );
    }

    #[test]
    fn pool_scope_is_deterministic_and_distinct() {
        let s1 = pool_scope(&genesis());
        let s2 = pool_scope(&genesis());
        let other = pool_scope(&blake2b_256(b"other-genesis"));
        assert_eq!(s1, s2);
        assert_ne!(s1, other);
        assert_ne!(s1, pool_scope(&[0u8; 32]), "non-zero genesis diverges");
    }

    #[test]
    fn tree_growth_and_paths() {
        let mut tree = PoolTree::new(genesis());
        assert_eq!(tree.root(), tree.empty_at(POOL_DEPTH));
        assert!(tree.is_empty());
        let commits = test_commits();
        for (i, c) in commits.iter().enumerate() {
            assert_eq!(tree.push(*c), i);
        }
        assert_eq!(tree.len(), 3);
        assert_eq!(tree.leaf_index_of(&commits[1]), Some(1));
        assert_eq!(tree.leaf_index_of(&blake2b_256(b"missing")), None);
        let root = tree.root();
        // path + verify for every leaf (odd 3-leaf tree exercises padding)
        for (i, c) in commits.iter().enumerate() {
            let path = tree.path(c).expect("path exists");
            assert_eq!(path.len(), POOL_DEPTH);
            assert!(tree.verify_path(c, i as u32, &path, &root),
                    "wallet-built path must open at index {i}");
            assert!(!tree.verify_path(c, (i as u32 + 1) % 3, &path, &root),
                    "wrong position must fail");
        }
        // a commitment from another pool (scope) never opens here
        let foreign = PoolTree::new(blake2b_256(b"other-pool"));
        assert!(!foreign.verify_path(&commits[0], 0, &tree.path(&commits[0]).unwrap(), &root));
    }

    #[test]
    fn root_window_is_capped_and_anchors_follow() {
        let mut pool = PoolState::new(&genesis());
        assert_eq!(pool.roots.len(), 1, "genesis root seeded once");
        let empty_root = pool.root();
        for i in 0..(ROOT_WINDOW + 10) {
            let plan = PoolPlan {
                kind: KIND_DEPOSIT,
                anchor: None,
                nullifier: None,
                commits: vec![blake2b_256(&[i as u8])],
                delta: 1,
            };
            pool.apply(&plan).expect("deposit applies");
            pool.after_block(true);
        }
        assert_eq!(pool.roots.len(), ROOT_WINDOW, "window capped");
        assert!(!pool.roots.contains(&empty_root),
                "the empty genesis root aged out of the window");
        assert_eq!(pool.total, (ROOT_WINDOW + 10) as i128);
        // an anchor that never existed is unknown
        let bad = PoolPlan {
            kind: KIND_TRANSFER,
            anchor: Some(blake2b_256(b"not-a-root")),
            nullifier: Some(blake2b_256(b"nf")),
            commits: Vec::new(),
            delta: 0,
        };
        assert!(matches!(pool.apply(&bad),
                         Err(PoolError::UnknownAnchor { .. })));
    }

    fn spend_plan(anchor: [u8; 32], nf: [u8; 32], delta: i128) -> PoolPlan {
        PoolPlan {
            kind: KIND_EXIT,
            anchor: Some(anchor),
            nullifier: Some(nf),
            commits: vec![blake2b_256(b"exit-change")],
            delta,
        }
    }

    #[test]
    fn budget_and_nullifier_rules() {
        let mut pool = PoolState::new(&genesis());
        let nf = blake2b_256(b"nf");
        // exit beyond the (empty) balance: rejected ATOMICALLY — budget,
        // nullifier set and tree all stay untouched
        assert!(matches!(pool.apply(&spend_plan(pool.root(), nf, -1)),
                         Err(PoolError::Budget { total: -1 })));
        assert_eq!(pool.total, 0);
        assert!(pool.tree.is_empty(), "a rejected plan must not touch the tree");
        // deposit 5, then exit 5 + fee 1 → exactly -1 → rejected again
        pool.apply(&PoolPlan {
            kind: KIND_DEPOSIT, anchor: None, nullifier: None,
            commits: Vec::new(), delta: 5,
        }).expect("deposit");
        let root = pool.root();
        assert!(matches!(pool.apply(&spend_plan(root, nf, -6)),
                         Err(PoolError::Budget { total: -1 })));
        assert_eq!(pool.total, 5, "the budget must not move below 0");
        // a failed apply burned NOTHING: the same nullifier is still fresh,
        // so a well-formed spend with it succeeds afterwards (a rejected
        // tx never reaches the chain; replay stays deterministic)
        let root = pool.root();
        pool.apply(&spend_plan(root, nf, 0)).expect("nullifier not burned by failed apply");
        // burned nullifier: duplicate spend rejected (same still-in-window
        // anchor — the window only moves in after_block)
        assert!(matches!(pool.apply(&spend_plan(root, nf, 0)),
                         Err(PoolError::DoubleSpend { .. })));
        // unknown anchor rejected before any other effect
        let bad = PoolPlan {
            kind: KIND_TRANSFER, anchor: Some(blake2b_256(b"not-a-root")),
            nullifier: Some(blake2b_256(b"nf9")), commits: Vec::new(), delta: 0,
        };
        assert!(matches!(pool.apply(&bad), Err(PoolError::UnknownAnchor { .. })));
        assert!(!pool.spent_nullifiers.contains(&hex::encode(blake2b_256(b"nf9"))));
    }

    #[test]
    fn journal_decode_goldens_and_field_rules() {
        // encode/decode roundtrip == payment_model.encode_payment_v2 bytes
        let scope = hex32(FIXTURE_SCOPE).unwrap();
        let anchor = blake2b_256(b"anchor");
        let nf = blake2b_256(b"nf");
        let out0 = blake2b_256(b"o0");
        let env0 = blake2b_256(b"e0");
        let dest = blake2b_256(b"dest");
        let j = encode_journal(KIND_EXIT, &scope, &anchor, &nf, &out0, &env0,
                               &zero_word(), &zero_word(), &dest, 9, 0, 1);
        // GOLDEN journal (python encode_payment_v2(..., exit_amount=9, fee=1))
        assert_eq!(
            hex::encode(j),
            "02010000b568ff7c8f041aa61b006153e76162c23d73af4af43da59d97f346ccb639b5\
             f7c0564c5e0de0942589df4343ad1956da66797240e2a2f2d6f8116b50477689862789\
             77f6ad19a0205cd5bff6f4cc595cc1c0b28c9261ffb2fcf0a6c969af7d6bffbe264639\
             591e059cc8949a60edac638497b591fcea9ecc3c11c56c592bec33c5ce82dedbbbbd86\
             e9b15f3a10eaadd25ad4c87e2afd82d3467bf2d39985eea00000000000000000000000\
             0000000000000000000000000000000000000000000000000000000000000000000000\
             000000000000000000000000000000000000372c18423769adf54faeddfca687fdac8e\
             f2a6001af3c035d1b40f30af6a54e50900000000000000000000000000000001000000\
             00000000",
            "journal bytes must match the python encoder"
        );
        let d = Journal::decode(&j).expect("decode");
        assert_eq!(d.kind, KIND_EXIT);
        assert_eq!(d.exit_amount, 9);
        assert_eq!(d.fee, 1);
        // v1-shaped 232-byte journal rejected
        assert!(Journal::decode(&[0u8; 232]).is_err());
        // version 1 rejected
        let mut bad = j;
        bad[0] = 1;
        assert!(Journal::decode(&bad).is_err(), "v1 journal rejected");
        // reserved bytes rejected
        let mut bad = j;
        bad[2] = 1;
        assert!(Journal::decode(&bad).is_err());
        // exit with a second output slot rejected (out1 nonzero)
        let mut bad = j;
        bad[164] = 1;
        assert!(Journal::decode(&bad).is_err(), "exit with out1 rejected");
        // exit with zero exit_amount rejected
        let mut bad = j;
        bad[260] = 0;
        assert!(Journal::decode(&bad).is_err());
        // duplicate non-zero output commitments rejected (transfer)
        let dup = encode_journal(KIND_TRANSFER, &scope, &anchor, &nf,
                                 &out0, &env0, &out0, &env0, &zero_word(), 0, 0, 0);
        assert!(Journal::decode(&dup).is_err(), "duplicate outputs rejected");
        // deposit carrying a spend anchor rejected
        let dep_bad = encode_journal(KIND_DEPOSIT, &scope, &anchor, &zero_word(),
                                     &out0, &env0, &zero_word(), &zero_word(),
                                     &zero_word(), 0, 7, 0);
        assert!(Journal::decode(&dep_bad).is_err(), "deposit with anchor rejected");
        // empty deposit rejected
        let dep_empty = encode_journal(KIND_DEPOSIT, &scope, &zero_word(), &zero_word(),
                                       &out0, &env0, &zero_word(), &zero_word(),
                                       &zero_word(), 0, 0, 0);
        assert!(Journal::decode(&dep_empty).is_err(), "deposit_total 0 rejected");
    }

    #[test]
    fn split_pool_outputs_rules() {
        let po = TxOut {
            commit: "00".repeat(32),
            amount: 0,
            note_commit: None,
            pool_out: Some(crate::tx::PoolOut {
                commit: "00".repeat(32),
                envhash: "00".repeat(32),
                envelope: String::new(),
            }),
        };
        let plain = TxOut {
            commit: "00".repeat(32),
            amount: 5,
            note_commit: None,
            pool_out: None,
        };
        // prefix ok
        let outs = [po.clone(), plain.clone()];
        let (p, t) = split_pool_outputs(&outs).expect("prefix");
        assert_eq!(p.len(), 1);
        assert_eq!(t.len(), 1);
        // interleaved pool_out after a transparent output rejected
        assert!(split_pool_outputs(&[plain.clone(), po.clone(), plain.clone()]).is_err());
    }
}
