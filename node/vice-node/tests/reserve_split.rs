//! RESERVE emission split — consensus validation matrix (docs/pow.md §7.2).
//! Runs a node with the split activated and checks:
//!   * the exact split from the template mines & credits {miner, reserve};
//!   * wrong share / wrong reserve address / missing or duplicated reserve
//!     output / pre-activation overflow of the miner side all REJECT;
//!   * pre-activation blocks (old shape) still validate — byte-compat;
//!   * the activation boundary flips the rule exactly at its height;
//!   * the minejob path (real miner flow) carries the reserve output and
//!     takes the pool fee from the MINER side only;
//!   * GET /api/params/info exposes the reserve for tools.
use std::path::PathBuf;

use vice_core::tx::{merkle_root, Block};
use vice_core::{keygen, Params, TESTNET};
use vice_node::NodeState;

fn commit_hex(kp: &vice_core::addr::KeyPair) -> String {
    hex::encode(vice_core::addr::commit_of_vk(&vice_core::addr::vk_bytes(
        &kp.vk,
    )))
}

fn open(dir: &str, params: Params) -> NodeState {
    let path = std::env::temp_dir().join(format!("vice_reserve_{}_{}", dir, std::process::id()));
    let _ = std::fs::remove_dir_all(&path);
    NodeState::open(params, PathBuf::from(&path), String::new(), vec![], false).expect("open node")
}

/// Mine the given template/tampered block against the current tip.
/// MUST be called after any coinbase tampering — recomputes the merkle
/// root so the ONLY violation left is the intended one, then CPU-solves
/// the fast test profile.
fn seal_and_submit(st: &mut NodeState, mut block: Block) -> Result<String, String> {
    let txids: Vec<[u8; 32]> = block.txs.iter().map(|t| t.txid()).collect();
    block.header.merkle_root = hex::encode(merkle_root(&txids));
    let pow_header = block.pow_header();
    let seed_block = hex::decode(&block.header.seed_block).expect("seed");
    let cache = st.cache();
    let seed_epoch = st.seed_epoch();
    let target: [u8; 32] = hex::decode(&block.header.target)
        .expect("hex target")
        .try_into()
        .expect("32 B");
    let mut nonce = 0u64;
    let solution = loop {
        let s = vice_core::solve(
            &pow_header,
            nonce,
            &TESTNET.profile,
            &cache,
            &seed_epoch,
            &seed_block,
            None,
        );
        if s.as_slice() <= target.as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    st.accept_block(block)
}

#[test]
fn reserve_activation_matrix() {
    let reserve_kp = keygen();
    let reserve_commit = commit_hex(&reserve_kp);
    let params = Params {
        reserve_address: vice_core::addr::commit_of_vk(&vice_core::addr::vk_bytes(&reserve_kp.vk)),
        reserve_activation_height: 1,
        reserve_bps: 1000, // pins the mechanism at 10%; chain default is 5%
        ..TESTNET
    };
    let mut st = open("matrix", params);
    let miner = keygen();
    let mc = commit_hex(&miner);

    // ---- exact split mines and credits {miner: 9, reserve: 1}
    let block = st.template(&mc);
    assert_eq!(block.txs[0].outputs.len(), 2, "reserve output in template");
    assert_eq!(block.txs[0].outputs[1].amount, 1);
    assert_eq!(block.txs[0].outputs[1].commit, reserve_commit);
    seal_and_submit(&mut st, block).expect("exact split must be accepted");
    assert_eq!(st.balance(&mc), 9, "miner gets subsidy - reserve");
    assert_eq!(st.balance(&reserve_commit), 1, "reserve accumulates 10%");

    // ---- wrong share: reserve gets 2 (miner 8) — total is still the
    // subsidy, so only the reserve rule can catch this
    let mut b = st.template(&mc);
    b.txs[0].outputs[0].amount = 8;
    b.txs[0].outputs[1].amount = 2;
    let err = seal_and_submit(&mut st, b).expect_err("wrong share rejected");
    assert!(err.contains("CoinbaseReserveWrongAmount"), "{err}");

    // ---- wrong reserve address (the classic steal: pay the 1 VC elsewhere)
    let thief = keygen();
    let mut b = st.template(&mc);
    b.txs[0].outputs[1].commit = commit_hex(&thief);
    let err = seal_and_submit(&mut st, b).expect_err("wrong address rejected");
    assert!(err.contains("CoinbaseReserveMissing"), "{err}");
    assert_eq!(st.balance(&commit_hex(&thief)), 0, "thief credited nothing");

    // ---- reserve output omitted entirely (100% to the miner post-activation)
    let mut b = st.template(&mc);
    b.txs[0].outputs.pop();
    b.txs[0].outputs[0].amount = 10;
    let err = seal_and_submit(&mut st, b).expect_err("missing reserve rejected");
    assert!(err.contains("CoinbaseReserveMissing"), "{err}");

    // ---- duplicate reserve outputs (a sneaky 2-output reserve: 1+1)
    let mut b = st.template(&mc);
    b.txs[0].outputs[0].amount = 8;
    let dup = b.txs[0].outputs[1].clone();
    b.txs[0].outputs.push(dup);
    let err = seal_and_submit(&mut st, b).expect_err("duplicated reserve rejected");
    assert!(err.contains("CoinbaseReserveOutputs"), "{err}");

    // ---- total != subsidy still fails on the old conservation rule
    let mut b = st.template(&mc);
    b.txs[0].outputs[0].amount = 11; // miner 11 + reserve 1 = 12 > 10
    let err = seal_and_submit(&mut st, b).expect_err("overshooting subsidy rejected");
    assert!(err.contains("CoinbaseWrongSubsidy"), "{err}");

    // nothing on the chain changed by the rejected blocks
    assert_eq!(st.height(), 1);
}

/// Pre-activation blocks keep the OLD coinbase shape and validate; the
/// boundary height is the first height where the old shape is rejected.
#[test]
fn activation_boundary_and_pre_activation_compat() {
    let reserve_kp = keygen();
    let params = Params {
        reserve_address: vice_core::addr::commit_of_vk(&vice_core::addr::vk_bytes(&reserve_kp.vk)),
        reserve_activation_height: 3,
        reserve_bps: 1000, // pins the mechanism at 10%; chain default is 5%
        ..TESTNET
    };
    let mut st = open("boundary", params);
    let mc = commit_hex(&keygen());

    // heights 1..2: templates carry ONE output with the FULL subsidy
    for h in 1..=2u64 {
        let b = st.template(&mc);
        assert_eq!(b.txs[0].outputs.len(), 1, "pre-activation old shape");
        assert_eq!(b.txs[0].outputs[0].amount, TESTNET.subsidy);
        seal_and_submit(&mut st, b).unwrap_or_else(|e| panic!("block {h}: {e}"));
    }
    // a manually old-shaped block at height 2 would also validate (old
    // rule = the template's own shape) — covered by the loop above.

    // height 3 = activation: the old shape must now FAIL
    let mut b = st.template(&mc);
    b.txs[0].outputs.pop();
    b.txs[0].outputs[0].amount = TESTNET.subsidy;
    let err = seal_and_submit(&mut st, b).expect_err("old shape at activation");
    assert!(err.contains("CoinbaseReserveMissing"), "{err}");

    // the template-built split block at the boundary height is accepted
    let b = st.template(&mc);
    assert_eq!(b.txs[0].outputs.len(), 2);
    seal_and_submit(&mut st, b).expect("activation boundary split accepted");
    assert_eq!(st.height(), 3);
}

/// The REAL miner flow: /api/minejob pins a block whose coinbase already
/// contains the reserve output; the pool fee is taken from the MINER's
/// post-reserve share only. Submitting a solution for the pinned job must
/// be accepted and credited exactly {miner, reserve, fee}.
#[test]
fn minejob_carries_reserve_and_fee_from_miner_only() {
    let reserve_kp = keygen();
    let reserve_commit = commit_hex(&reserve_kp);
    let params = Params {
        reserve_address: vice_core::addr::commit_of_vk(&vice_core::addr::vk_bytes(&reserve_kp.vk)),
        reserve_activation_height: 1,
        reserve_bps: 1000, // pins the mechanism at 10%; chain default is 5%
        ..TESTNET
    };
    let mut st = open("minejob", params);
    let mc = commit_hex(&keygen());
    let fee_kp = keygen();
    let fee_commit = commit_hex(&fee_kp);

    let job = st.minejob(&mc, Some(&fee_commit), 2);
    assert_eq!(job["subsidy"], 10);
    assert_eq!(job["reserve_amount"], 1, "job advertises the reserve share");
    assert_eq!(job["reserve_address"], hex::encode(params.reserve_address));
    let pow_header: [u8; 32] = hex::decode(job["pow_header"].as_str().unwrap())
        .expect("hex")
        .try_into()
        .expect("32 B");
    let seed_block = hex::decode(job["seed_block"].as_str().unwrap()).expect("seed");
    let cache = st.cache();
    let seed_epoch = st.seed_epoch();
    let target: [u8; 32] = hex::decode(job["target"].as_str().unwrap())
        .expect("hex target")
        .try_into()
        .expect("32 B");
    let mut nonce = 0u64;
    let solution = loop {
        let s = vice_core::solve(
            &pow_header,
            nonce,
            &TESTNET.profile,
            &cache,
            &seed_epoch,
            &seed_block,
            None,
        );
        if s.as_slice() <= target.as_slice() {
            break s;
        }
        nonce += 1;
    };
    let id = st
        .submit_solution(
            job["job_id"].as_str().unwrap(),
            nonce,
            &hex::encode(solution),
        )
        .expect("pinned job accepted");
    assert_eq!(id.len(), 64);
    // subsidy 10 = miner (10-1-2) + reserve 1 + pool fee 2
    assert_eq!(st.balance(&mc), 7, "miner: subsidy - reserve - fee");
    assert_eq!(st.balance(&reserve_commit), 1, "reserve untouched by fee");
    assert_eq!(st.balance(&fee_commit), 2, "pool fee intact");
}

/// GET /api/params/info exposes the reserve for tooling (address in both
/// encodings + the next-block share).
#[test]
fn params_info_endpoint() {
    let reserve_kp = keygen();
    let reserve_digest = vice_core::addr::commit_of_vk(&vice_core::addr::vk_bytes(&reserve_kp.vk));
    let params = Params {
        reserve_address: reserve_digest,
        reserve_activation_height: 1,
        reserve_bps: 1000, // pins the mechanism at 10%; chain default is 5%
        ..TESTNET
    };
    let mut st = open("paramsinfo", params);
    let (code, body) = st.rpc("GET", "/api/params/info", "");
    assert_eq!(code, 200);
    let v: serde_json::Value = serde_json::from_str(&body).expect("json");
    assert_eq!(v["reserve"]["bps"], 1000);
    assert_eq!(v["reserve"]["address_hex"], hex::encode(reserve_digest));
    assert_eq!(
        v["reserve"]["address_vc1"],
        vice_core::addr::vc_address_from_commit(&reserve_digest)
    );
    assert_eq!(v["reserve"]["activation_height"], 1);
    assert_eq!(v["reserve"]["next_block_share"], 1, "height 1 next");
    // the vc1 form decodes back to the digest (round-trip for wallets)
    let vc1 = v["reserve"]["address_vc1"].as_str().unwrap();
    assert_eq!(
        vice_core::addr::vc_commit_from_address(vc1),
        Some(reserve_digest)
    );
}
