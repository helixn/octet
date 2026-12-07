//! VC/checkpoint/1 finality gate. Three synthetic signer keys, threshold 2.
//!
//! Scenarios (all through the RPC surface, like the live node):
//!   * a node WITHOUT keys still reorganizes on cumulative 256-bit work
//!     (existing behavior, unchanged);
//!   * a quorum checkpoint at height N makes any heavier fork that rewrites
//!     the block AT height N impossible ("chain contradicts checkpoint");
//!     a heavier fork that leaves height N intact is still accepted
//!     (finality does not freeze growth);
//!   * a PARTIAL checkpoint (quorum not reached) enforces nothing;
//!   * a reorg deeper than MAX_REORG_DEPTH is rejected without a checkpoint;
//!   * submissions from the wrong key are rejected; the checkpoint store
//!     survives a restart and keeps enforcing; without signer keys the
//!     feature is inert (submissions rejected, finality null).
use vice_core::addr::{commit_of_vk, keygen, vk_bytes, KeyPair};
use vice_core::checkpoint::checkpoint_digest;
use vice_core::tx::{merkle_root, Block, Transaction, TxIn, TxOut};
use vice_core::{solve, Params, TESTNET};
use vice_node::node::MAX_REORG_DEPTH;
use vice_node::NodeState;

fn commit_hex(kp: &KeyPair) -> String {
    hex::encode(commit_of_vk(&vk_bytes(&kp.vk)))
}

fn signer_hexes(kps: &[&KeyPair]) -> Vec<String> {
    kps.iter().map(|k| hex::encode(vk_bytes(&k.vk))).collect()
}

/// hex ML-DSA-65 signature over the checkpoint digest (height, hash).
fn ck_sig(kp: &KeyPair, height: u64, hash_hex: &str) -> String {
    let hash: [u8; 32] = hex::decode(hash_hex)
        .expect("hex")
        .try_into()
        .expect("32 B");
    hex::encode(vice_core::addr::sign(
        &kp.sk,
        &checkpoint_digest(height, &hash),
    ))
}

/// POST one signer's signature to the node.
fn submit(
    st: &mut NodeState,
    height: u64,
    hash: &str,
    signer: &KeyPair,
    index: u8,
) -> (u16, String) {
    let body = serde_json::json!({
        "height": height, "hash": hash, "index": index,
        "sig": ck_sig(signer, height, hash),
    });
    st.rpc("POST", "/api/checkpoint", &body.to_string())
}

/// Mine the current template onto the tip and return the block.
fn mine(st: &mut NodeState, miner_commit: &str) -> Block {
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

/// Fork block at (prev, height) with a DIFFERENT miner commit than the
/// canonical chain — coinbase content alone makes it a distinct hash at
/// that height. Continuity fields (target, timestamp, note_root) come from
/// the live template; the PoW seed is re-derived from the PARENT solution
/// exactly as the validator demands. (Only legal while no window retarget
/// falls inside the fork: the tests use a flat target.)
fn build_fork(st: &mut NodeState, miner_commit: &str, prev: &Block, height: u64) -> Block {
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
    // strict monotonicity vs MTP is guaranteed by construction: the fork
    // advances the PARENT's timestamp (never the wall clock — sibling fork
    // blocks built in the same second would otherwise collide)
    header.timestamp = prev.header.timestamp + 1;
    header.seed_block = hex::encode(vice_core::block_seed(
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
    block
}

fn block_id_at(st: &mut NodeState, height: u64) -> String {
    let (code, body) = st.rpc("GET", &format!("/api/block/{height}"), "");
    assert_eq!(code, 200);
    serde_json::from_str::<Block>(&body)
        .expect("block")
        .block_id_hex()
}

fn post_block(st: &mut NodeState, block: &Block) -> (u16, String) {
    st.rpc(
        "POST",
        "/api/block",
        &serde_json::to_string(block).expect("json"),
    )
}

fn finality_height(st: &mut NodeState) -> Option<u64> {
    let (code, body) = st.rpc("GET", "/api/finality", "");
    assert_eq!(code, 200);
    serde_json::from_str::<serde_json::Value>(&body).expect("json")["checkpoint_height"].as_u64()
}

/// A node WITHOUT signer keys keeps the pure cumulative-work fork choice:
/// a heavier 7-block branch off height 1 replaces the canonical chain
/// (flat testnet target ⇒ work == block count).
#[test]
fn deep_heavier_fork_without_keys_is_accepted() {
    let dir = std::env::temp_dir().join(format!("vice_ck_plain_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    // flat target ladder (retarget windows disabled): work == block count,
    // and fork blocks never disagree with the validator about retargets
    let params = Params {
        retarget_interval: 1_000_000,
        ..TESTNET
    };
    let miner = keygen();
    let mc = commit_hex(&miner);
    let mut st =
        NodeState::open(params, dir.clone(), mc.clone(), vec![], false).expect("open plain node");
    let mut canon = Vec::new();
    for _ in 0..5 {
        canon.push(mine(&mut st, &mc));
    }
    assert_eq!(st.height(), 5);
    assert_eq!(
        finality_height(&mut st),
        None,
        "no checkpoints, no finality"
    );

    // branch at height 1, alternate miner -> different coinbases; deliver
    // the branch: intermediate blocks are stashed as orphans, the first
    // strictly-heavier delivery reorgs (flat target: work == block count)
    let alt = keygen();
    let amc = commit_hex(&alt);
    let mut accepted = false;
    let mut parent = canon[0].clone();
    for i in 0..7u64 {
        let b = build_fork(&mut st, &amc, &parent, 2 + i);
        let (code, body) = post_block(&mut st, &b);
        if code == 200 {
            accepted = true;
        } else if !body.contains("insufficient work") && !body.contains("unknown parent") {
            panic!("unexpected fork rejection: {code} {body}");
        }
        parent = b;
    }
    assert!(accepted, "heavier fork must win without any checkpoint");
    assert!(st.height() >= 7, "tip moved onto the fork: {}", st.height());
    // the canonical block at height 2 was rewritten by the winning fork
    let (code, _) = st.rpc("GET", "/api/block/2", "");
    assert_eq!(code, 200);
}

/// The core finality gate: quorum at height 3 ⇒ the heavier fork rewriting
/// height 3 dies on "contradicts checkpoint"; a heavier fork that leaves
/// height ≤ 3 untouched still wins; a partial (1-of-2) checkpoint enforces
/// nothing; wrong keys/indexes are rejected; finality reflects the tip view.
#[test]
fn checkpoint_quorum_pins_a_height_without_freezing_growth() {
    let dir = std::env::temp_dir().join(format!("vice_ck_finality_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    // flat target ladder: work == block count, no retarget disagreements on
    // long forks (see the depth test for the same technique)
    let params = Params {
        retarget_interval: 1_000_000,
        ..TESTNET
    };
    let miner = keygen();
    let mc = commit_hex(&miner);
    let (s0, s1, s2) = (keygen(), keygen(), keygen());
    let signers = signer_hexes(&[&s0, &s1, &s2]);
    let mut st = NodeState::open_cfg(params, dir.clone(), mc.clone(), vec![], false, signers, 2)
        .expect("open node with checkpoint keys");
    let mut canon = Vec::new();
    for _ in 0..5 {
        canon.push(mine(&mut st, &mc));
    }

    // ---- wrong signer / bad index are clean RPC errors -------------------
    let h3 = block_id_at(&mut st, 3);
    let stray = keygen();
    let (code, body) = submit(&mut st, 3, &h3, &stray, 0);
    assert_eq!(code, 400, "sig by an unconfigured key: {body}");
    assert!(body.contains("bad checkpoint signature"), "{body}");
    let (code, body) = submit(&mut st, 3, &h3, &s0, 9);
    assert_eq!(code, 400, "signer index out of range: {body}");
    assert!(body.contains("out of range"), "{body}");
    assert_eq!(finality_height(&mut st), None);

    // ---- 1-of-2: stored, not finalized, nothing enforced ------------------
    let (code, body) = submit(&mut st, 3, &h3, &s0, 0);
    assert_eq!(code, 200, "valid first sig: {body}");
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&body).expect("json")["finalized"],
        false
    );
    assert_eq!(
        finality_height(&mut st),
        None,
        "below threshold -> no finality"
    );
    // idempotent re-submit of the same signature changes nothing
    let (code, _) = submit(&mut st, 3, &h3, &s0, 0);
    assert_eq!(code, 200);
    let (code, body) = st.rpc("GET", "/api/checkpoints", "");
    assert_eq!(code, 200);
    let listed = serde_json::from_str::<serde_json::Value>(&body).expect("json");
    assert_eq!(listed["checkpoints"].as_array().expect("cps").len(), 1);
    assert_eq!(listed["checkpoints"][0]["finalized"], false);

    // ---- while partial, a heavier fork rewriting height 3 still wins -----
    let alt = keygen();
    let amc = commit_hex(&alt);
    let mut partial_fork_parent = canon[0].clone(); // parent: block at height 1
    let mut won = false;
    for i in 0..8u64 {
        let b = build_fork(&mut st, &amc, &partial_fork_parent, 2 + i);
        let (code, body) = post_block(&mut st, &b);
        if code == 200 {
            won = true;
        } else if !body.contains("insufficient work") && !body.contains("unknown parent") {
            panic!("partial fork must only lose on work, not {code} {body}");
        }
        partial_fork_parent = b;
    }
    assert!(won, "partial checkpoint must not freeze the chain");
    assert!(
        st.height() >= 9,
        "tip moved onto the heavier branch: {}",
        st.height()
    );

    // ---- finalize a checkpoint on the NEW canonical chain at height 4 ----
    // (heights strictly increase: the stale height-3 entry pins a block the
    // fork rewrote — with only one sig it was never enforced)
    let h4 = block_id_at(&mut st, 4);
    assert_eq!(submit(&mut st, 4, &h4, &s1, 1).0, 200);
    let (code, body) = submit(&mut st, 4, &h4, &s2, 2);
    assert_eq!(code, 200, "quorum completes: {body}");
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&body).expect("json")["finalized"],
        true
    );
    assert_eq!(
        finality_height(&mut st),
        Some(4),
        "finality reflects the tip"
    );

    // ---- heavier fork rewriting the finalized height 4 -> rejected -------
    // NOTE: build_fork is deterministic for (parent, height, miner commit) —
    // this branch uses a THIRD miner commit, otherwise it would rebuild the
    // canonical fork blocks byte-for-byte and contradict nothing.
    let rogue = keygen();
    let rmc = commit_hex(&rogue);
    let mut parent = {
        let (code, body) = st.rpc("GET", "/api/block/2", "");
        assert_eq!(code, 200);
        serde_json::from_str::<Block>(&body).expect("block")
    };
    let mut contradiction_seen = false;
    for i in 0..10u64 {
        let b = build_fork(&mut st, &rmc, &parent, 3 + i);
        let (code, body) = post_block(&mut st, &b);
        if body.contains("contradicts checkpoint at height 4") {
            assert_eq!(code, 400);
            contradiction_seen = true;
            break;
        }
        assert!(
            body.contains("insufficient work") || body.contains("unknown parent"),
            "unexpected reject before the checkpoint gate: {code} {body}"
        );
        parent = b;
    }
    assert!(
        contradiction_seen,
        "fork rewriting the checkpointed height must die"
    );
    assert_eq!(block_id_at(&mut st, 4), h4, "pinned block untouched");

    // ---- heavier fork that keeps height ≤ 4 wins (growth not frozen) -----
    // branch off the block AT the checkpoint height (fork_point = 5 >
    // checkpoint height ⇒ the checkpointed block is retained, the gate
    // stays silent); the rogue commit makes it a genuine rewrite of ≥ 5.
    let pinned = {
        let (code, body) = st.rpc("GET", "/api/block/4", "");
        assert_eq!(code, 200);
        serde_json::from_str::<Block>(&body).expect("block")
    };
    let mut tip = pinned.clone();
    let mut accepted = false;
    for i in 0..12u64 {
        let b = build_fork(&mut st, &rmc, &tip, 5 + i);
        let (code, body) = post_block(&mut st, &b);
        if code == 200 {
            accepted = true;
        } else if !body.contains("insufficient work") && !body.contains("unknown parent") {
            panic!("growth fork must only lose on work, not {code} {body}");
        }
        tip = b;
    }
    assert!(accepted, "finality pins one block, not the whole tip");
    assert_eq!(
        block_id_at(&mut st, 4),
        h4,
        "checkpointed block survived the reorg"
    );
    assert!(st.height() >= 14);
    assert_eq!(finality_height(&mut st), Some(4));
}

/// Without signer keys the feature is inert: submissions rejected, the
/// checkpoints endpoint still answers, finality is null.
#[test]
fn inert_node_without_keys_rejects_submissions() {
    let dir = std::env::temp_dir().join(format!("vice_ck_inert_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let miner = keygen();
    let mc = commit_hex(&miner);
    let mut st =
        NodeState::open(TESTNET, dir.clone(), mc.clone(), vec![], false).expect("open inert node");
    mine(&mut st, &mc);
    let h1 = block_id_at(&mut st, 1);
    let s0 = keygen();
    let (code, body) = submit(&mut st, 1, &h1, &s0, 0);
    assert_eq!(code, 400, "no keys -> submissions rejected: {body}");
    assert!(body.contains("not configured"), "{body}");
    let (code, body) = st.rpc("GET", "/api/checkpoints", "");
    assert_eq!(code, 200, "route works for future keys: {body}");
    assert_eq!(finality_height(&mut st), None);
}

/// The checkpoint store is persisted atomically and reloaded + revalidated
/// at boot: a restarted node keeps the finalized flag, keeps rejecting the
/// contradicting fork — and refuses to start with a stored set but no keys.
#[test]
fn checkpoints_survive_restart_and_keep_enforcing() {
    let dir = std::env::temp_dir().join(format!("vice_ck_persist_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let miner = keygen();
    let mc = commit_hex(&miner);
    let (s0, s1) = (keygen(), keygen());
    let signers = signer_hexes(&[&s0, &s1]);
    let pinned;
    {
        let mut st = NodeState::open_cfg(
            TESTNET,
            dir.clone(),
            mc.clone(),
            vec![],
            false,
            signers.clone(),
            2,
        )
        .expect("open node");
        for _ in 0..4 {
            mine(&mut st, &mc);
        }
        pinned = block_id_at(&mut st, 3);
        assert_eq!(submit(&mut st, 3, &pinned, &s0, 0).0, 200);
        assert_eq!(submit(&mut st, 3, &pinned, &s1, 1).0, 200);
        assert_eq!(finality_height(&mut st), Some(3));
        // partial second entry also survives
        let h4 = block_id_at(&mut st, 4);
        assert_eq!(submit(&mut st, 4, &h4, &s0, 0).0, 200);
    }
    // restart WITH keys: set reloaded, validated against the configured keys
    let mut st = NodeState::open_cfg(TESTNET, dir.clone(), mc.clone(), vec![], false, signers, 2)
        .expect("restart with keys");
    let (code, body) = st.rpc("GET", "/api/checkpoints", "");
    assert_eq!(code, 200);
    let listed = serde_json::from_str::<serde_json::Value>(&body).expect("json");
    let cps = listed["checkpoints"].as_array().expect("cps");
    assert_eq!(cps.len(), 2, "both entries reloaded");
    assert_eq!(cps[0]["finalized"], true);
    assert_eq!(cps[1]["finalized"], false);
    assert_eq!(finality_height(&mut st), Some(3));
    // the contradicting fork is still rejected after the restart
    let alt = keygen();
    let amc = commit_hex(&alt);
    let base = {
        let (_, body) = st.rpc("GET", "/api/block/2", "");
        serde_json::from_str::<Block>(&body).expect("block")
    };
    let mut seen = false;
    let mut parent = base;
    for i in 0..5u64 {
        let b = build_fork(&mut st, &amc, &parent, 3 + i);
        let (_, body) = post_block(&mut st, &b);
        if body.contains("contradicts checkpoint at height 3") {
            seen = true;
            break;
        }
        parent = b;
    }
    assert!(seen, "enforcement survives the restart");
    drop(st);
    // restart WITHOUT keys: the stored set cannot be validated -> refuse
    let err = match NodeState::open(TESTNET, dir.clone(), mc.clone(), vec![], false) {
        Ok(_) => panic!("stored checkpoints demand signer keys at open"),
        Err(e) => e,
    };
    assert!(err.contains("no signer keys"), "{err}");
    let _ = std::fs::remove_dir_all(&dir);
}

/// The periodic peer fetch merges checkpoint sets only after validating
/// every signature under the LOCAL configured keys: a peer set carrying a
/// foreign signature is dropped whole, a valid one is adopted and enforced.
#[test]
fn peer_checkpoint_sets_are_validated_before_enforcement() {
    let dir = std::env::temp_dir().join(format!("vice_ck_peer_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let params = Params {
        retarget_interval: 1_000_000,
        ..TESTNET
    };
    let miner = keygen();
    let mc = commit_hex(&miner);
    let (s0, s1) = (keygen(), keygen());
    let signers = signer_hexes(&[&s0, &s1]);

    // node A finalizes a checkpoint
    let mut a = NodeState::open_cfg(
        params,
        dir.join("a"),
        mc.clone(),
        vec![],
        false,
        signers.clone(),
        2,
    )
    .expect("open A");
    let mut canon = Vec::new();
    for _ in 0..4 {
        canon.push(mine(&mut a, &mc));
    }
    // B starts from the SAME canonical chain (its datadir is a copy of
    // A's chain file, made before the checkpoint store exists)
    std::fs::create_dir_all(dir.join("b")).expect("dir b");
    std::fs::copy(dir.join("a/chain.jsonl"), dir.join("b/chain.jsonl")).expect("copy chain");
    let pinned = block_id_at(&mut a, 3);
    assert_eq!(submit(&mut a, 3, &pinned, &s0, 0).0, 200);
    assert_eq!(submit(&mut a, 3, &pinned, &s1, 1).0, 200);
    // the p2p request answer (same shape as GET /api/checkpoints)
    let reply = a
        .handle_message(&serde_json::json!({"type": "checkpoints", "request": true}))
        .expect("A answers checkpoint requests");

    // node B ingests it over the p2p path and starts enforcing
    let mut b = NodeState::open_cfg(
        params,
        dir.join("b"),
        mc.clone(),
        vec![],
        false,
        signers.clone(),
        2,
    )
    .expect("open B");
    assert_eq!(finality_height(&mut b), None);
    b.handle_message(&reply);
    assert_eq!(
        finality_height(&mut b),
        Some(3),
        "validated peer set adopted"
    );
    // and the adopted checkpoint already holds: a rewrite of height 3 dies
    let rogue = keygen();
    let rmc = commit_hex(&rogue);
    let mut seen = false;
    let mut parent = canon[1].clone(); // parent: block at height 2
    for i in 0..5u64 {
        let blk = build_fork(&mut b, &rmc, &parent, 3 + i);
        let (_, body) = post_block(&mut b, &blk);
        if body.contains("contradicts checkpoint at height 3") {
            seen = true;
            break;
        }
        parent = blk;
    }
    assert!(seen, "peer-adopted checkpoints are enforced");

    // a foreign-key set is rejected without touching B's state
    let mut c = NodeState::open_cfg(
        params,
        dir.join("c"),
        mc.clone(),
        vec![],
        false,
        signer_hexes(&[&miner]),
        1,
    )
    .expect("open C");
    let forged = vec![vice_core::checkpoint::Checkpoint {
        height: 99,
        hash: pinned.clone(),
        sigs: [(0u8, ck_sig(&rogue, 99, &pinned))].into_iter().collect(),
    }];
    let err = c
        .ingest_checkpoints(&forged)
        .expect_err("foreign sig rejected");
    assert!(err.contains("does not verify"), "{err}");
    assert_eq!(finality_height(&mut c), None);
    let _ = std::fs::remove_dir_all(&dir);
}

/// does not cross a validated checkpoint. A chain of MAX_REORG_DEPTH+6
/// blocks, then a 507-block branch off height 3 — strictly heavier (on the
/// flat testnet target work == block count, 4+507 > 506) — is refused with
/// the depth error before the work comparison. (The accepted path of a
/// ~500-deep reorg cannot be exercised through delivery: the orphan stash
/// is bounded far below the fork length — unchanged existing behavior.)
#[test]
fn reorg_deeper_than_max_depth_is_rejected_without_checkpoint() {
    let dir = std::env::temp_dir().join(format!("vice_ck_depth_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    // flat target ladder: disable retarget windows so work stays exactly
    // one unit per block and the fork math is transparent
    let params = Params {
        retarget_interval: 1_000_000,
        ..TESTNET
    };
    let miner = keygen();
    let mc = commit_hex(&miner);
    let (s0, s1) = (keygen(), keygen());
    let signers = signer_hexes(&[&s0, &s1]);
    let mut st = NodeState::open_cfg(params, dir.clone(), mc.clone(), vec![], false, signers, 2)
        .expect("open node (no checkpoints yet)");

    // canonical chain: heights 1..MAX_REORG_DEPTH+5 (tip depth math:
    // tip height 505, branch at fork_point 4 -> depth 501 > 500)
    let mut canon = Vec::new();
    for _ in 0..(MAX_REORG_DEPTH as u64 + 5) {
        canon.push(mine(&mut st, &mc));
    }
    assert_eq!(st.height(), MAX_REORG_DEPTH as u64 + 5);

    // Heavy branch off height 3: fork_point = 4, the full branch would span
    // heights 4..510 (507 blocks) — cumulative 4 + 507 = 511 work against
    // our 506 (flat target: one work unit per block). The whole branch
    // cannot be delivered (the orphan stash is bounded far below the fork
    // length), but the gate fires on the FIRST branch block: parent =
    // canon[2] (height 3) -> fork_point 4 -> depth = 505 - 4 = 501 > 500,
    // refused before the work comparison.
    let alt = keygen();
    let amc = commit_hex(&alt);
    let head = build_fork(&mut st, &amc, &canon[2], 4);
    let (code, body) = post_block(&mut st, &head);
    assert_eq!(code, 400, "deep fork head must be refused: {body}");
    assert!(body.contains("reorg deeper than MAX_REORG_DEPTH"), "{body}");
    assert_eq!(st.height(), MAX_REORG_DEPTH as u64 + 5, "tip untouched");

    // Crossing a validated checkpoint lifts the depth cap: pin the
    // canonical block at height 4, then the SAME deep head
    // (fork_point 4 <= 4 < candidate_len 5 crosses it) is refused with the
    // checkpoint reason instead of the depth reason.
    let h4 = block_id_at(&mut st, 4);
    assert_eq!(submit(&mut st, 4, &h4, &s0, 0).0, 200);
    assert_eq!(submit(&mut st, 4, &h4, &s1, 1).0, 200);
    assert_eq!(finality_height(&mut st), Some(4));
    let head = build_fork(&mut st, &amc, &canon[2], 4);
    let (_, body) = post_block(&mut st, &head);
    assert!(
        body.contains("contradicts checkpoint at height 4"),
        "crossing a checkpoint bypasses the depth cap: {body}"
    );
    let _ = std::fs::remove_dir_all(&dir);
}
