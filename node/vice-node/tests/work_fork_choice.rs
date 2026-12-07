//! Fork choice by EXACT work (docs/pow.md section 7, consensus change
//! 2026-12-07): a four-block light branch that the OLD leading-zeros
//! quantization scored identically to a one-block heavy branch must lose.
//!
//! The scenario, on a custom single-difficulty ladder:
//!   * genesis target T0 = 0x30..00 (= 3 * 2^252);
//!   * heights 1..9 stay on T0; the first retarget window sees the whole
//!     Unix epoch as elapsed (the pinned genesis timestamp is 0), so the
//!     target eases by the max step: T0 << 2 = 0xC0..00 = 3 * 2^254;
//!   * heights 11..19 stay on 0xC0..00;
//!   * the light branch keeps 0xC0..00 for four more blocks (heights 20..23);
//!   * the heavy branch forks at the height-20 window boundary with an
//!     explicit timestamp (+15 s -> window/interval = 1 s against the 120 s
//!     block time -> max tightening): 0xC0..00 >> 2 = 0x30..00.
//!
//! Old quantization (2^leading_zeros): 0xC0..00 weighs 1, 0x30..00 weighs
//! 4 — four light blocks (4) exactly TIE one heavy block (4), so the old
//! fork choice refused the heavy branch. Exact work: the light branch is
//! 4 * floor(2^256 / (3 * 2^254)) = 4, the heavy block is
//! floor(2^256 / (3 * 2^252)) = 85. The heavy branch must win and the
//! light branch must be refused as insufficient work.
use vice_core::addr::{commit_of_vk, keygen, vk_bytes, KeyPair};
use vice_core::tx::{merkle_root, Block, Transaction, TxIn, TxOut};
use vice_core::{block_seed, solve, Params, TESTNET};
use vice_node::NodeState;

fn commit_hex(kp: &KeyPair) -> String {
    hex::encode(commit_of_vk(&vk_bytes(&kp.vk)))
}

fn target(first_byte: u8) -> [u8; 32] {
    let mut t = [0u8; 32];
    t[0] = first_byte;
    t
}

/// Mine exactly the current template (coinbase only), accept it, return
/// the block so the caller can chain forks off its id/solution.
fn mine_template(st: &mut NodeState, miner_commit: &str) -> Block {
    let cache = st.cache();
    let seed_epoch = st.seed_epoch();
    let mut block = st.template(miner_commit);
    let pow = block.pow_header();
    let seed = hex::decode(&block.header.seed_block).expect("seed");
    let target: [u8; 32] = hex::decode(&block.header.target)
        .expect("target")
        .try_into()
        .expect("32 B");
    let mut nonce = 0u64;
    let solution = loop {
        let s = solve(
            &pow,
            nonce,
            &TESTNET.profile,
            &cache,
            &seed_epoch,
            &seed,
            None,
        );
        if s.as_slice() <= target.as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    st.accept_block(block.clone()).expect("mine template block");
    block
}

/// Fork block at an explicit (prev, height, timestamp, target) — the
/// continuity fields the validator recomputes (seed_block, subsidy,
/// note_root) are derived exactly as `validate_block` demands; the
/// timestamp/target are the lever that steers the window retarget.
fn build_fork(
    st: &mut NodeState,
    miner_commit: &str,
    prev: &Block,
    height: u64,
    timestamp: u64,
    target_bytes: [u8; 32],
) -> Block {
    let cache = st.cache();
    let seed_epoch = st.seed_epoch();
    let mut header = st.template(miner_commit).header;
    let cb = Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: vice_core::tx::coinbase_prev_txid(height),
            out_index: 0,
            vk: Vec::new(),
            sig: Vec::new(),
            note_spend: None,
            proof_spend: None,
        }],
        outputs: vec![TxOut {
            commit: miner_commit.to_string(),
            amount: vice_core::params::subsidy_at(&TESTNET, height),
            note_commit: None,
            pool_out: None,
        }],
        offer: None,
        pool_payment: None,
        pool_receipt: None,
    };
    header.height = height;
    header.prev_hash = prev.block_id_hex();
    header.timestamp = timestamp;
    header.target = hex::encode(target_bytes);
    header.seed_block = hex::encode(block_seed(
        &hex::decode(&prev.header.solution).expect("sol"),
        height,
    ));
    let txs = vec![cb];
    header.merkle_root = hex::encode(merkle_root(&[txs[0].txid()]));
    header.nonce = 0;
    header.solution = hex::encode([0u8; 32]);
    let mut block = Block { header, txs };
    let pow = block.pow_header();
    let seed = hex::decode(&block.header.seed_block).expect("seed");
    let mut nonce = 0u64;
    let solution = loop {
        let s = solve(
            &pow,
            nonce,
            &TESTNET.profile,
            &cache,
            &seed_epoch,
            &seed,
            None,
        );
        if s.as_slice() <= target_bytes.as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    block
}

#[test]
fn exact_work_breaks_the_leading_zeros_bucket_tie() {
    let dir = std::env::temp_dir().join(format!("vice_exact_work_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let t_mid = target(0x30); // 3 * 2^252
    let t_light = target(0xc0); // 3 * 2^254 = T0 << 2
    let params = Params {
        target: t_mid,
        ..TESTNET
    };
    let miner = keygen();
    let mc = commit_hex(&miner);
    let mut st =
        NodeState::open(params, dir.clone(), mc.clone(), vec![], false).expect("open node");

    // ---- heights 1..19: flat T0 until the first window retargets at
    // ---- height 10 (huge genesis window -> max ease -> 0xC0..00)
    let mut canon: Vec<Block> = Vec::new();
    for _ in 0..19 {
        canon.push(mine_template(&mut st, &mc));
    }
    assert_eq!(st.height(), 19);
    // canon[i] has height i+1
    assert_eq!(
        canon[9].header.target,
        hex::encode(t_light),
        "the first window must ease the target to T0 << 2"
    );
    assert_eq!(canon[18].header.target, hex::encode(t_light));
    let window_start = canon[9].header.timestamp; // height-10 block

    // ---- light branch: heights 20..23 stay on 0xC0..00. Explicit
    // ---- timestamps (+3..+6 s past the window start) keep the retarget
    // ---- input deterministic: window/interval = 0 -> target unchanged,
    // ---- regardless of how long this machine takes to mine.
    let mut light: Vec<Block> = Vec::new();
    let mut parent = canon[18].clone();
    for i in 0..4u64 {
        let a = build_fork(&mut st, &mc, &parent, 20 + i, window_start + 3 + i, t_light);
        st.accept_block(a.clone()).expect("light block accepted");
        light.push(a.clone());
        parent = a;
    }
    assert_eq!(st.height(), 23);

    // ---- heavy branch: ONE block at the boundary-retargeted 0x30..00
    // ---- (ts = window start + 15 s -> elapsed/interval = 1 s vs 120 s
    // ---- block time -> max tightening 0xC0..00 >> 2 = 0x30..00).
    let heavy = build_fork(&mut st, &mc, &canon[18], 20, window_start + 15, t_mid);

    // ---- the heavy branch must win the reorg (the OLD bucket arithmetic
    // ---- saw 4 == 4 and refused it — this assertion fails there)
    let (code, body) = st.rpc(
        "POST",
        "/api/block",
        &serde_json::to_string(&heavy).expect("json"),
    );
    assert_eq!(code, 200, "heavier fork must win: {body}");
    assert_eq!(st.height(), 20);
    assert_eq!(
        st.tip_target(),
        hex::encode(t_mid),
        "tip must sit on the heavy target"
    );

    // ---- the whole light branch (4 blocks, bucket-tied to the heavy
    // ---- single block) is now refused as insufficient work
    for a in &light {
        let (code, body) = st.rpc(
            "POST",
            "/api/block",
            &serde_json::to_string(a).expect("json"),
        );
        assert_eq!(code, 400, "light fork must lose: {body}");
        assert!(body.contains("insufficient work"), "got: {body}");
    }
    assert_eq!(st.height(), 20, "tip untouched by the losing branch");
    assert_eq!(st.tip_target(), hex::encode(t_mid));

    // ---- persistence follows the heavy branch: a fresh node replays it
    drop(st);
    let st2 = NodeState::open(params, dir, mc, vec![], false).expect("replay the heavy canon");
    assert_eq!(st2.height(), 20);
    assert_eq!(st2.tip_target(), hex::encode(t_mid));
}
