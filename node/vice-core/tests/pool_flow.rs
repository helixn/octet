//! Tier-3 pool rules exercised with a receipt-verification hook. The real
//! succinct verifier is covered separately in pool_receipt.rs.
//!
//! Cheap-layer rules run through `check_pool_tx` (the single source of
//! truth shared by mempool, template and blocks); block-level rules
//! (owner-sig binding, hook wiring, per-block pool-tx cap, state threading
//! across txs) run through a sealed height-1 block on the fast profile.
use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, Ordering};

use vice_core::addr::{blake2b_256, commit_of_vk, keygen, vk_bytes, KeyPair};
use vice_core::pool::*;
use vice_core::proof::base64_encode;
use vice_core::tx::{coinbase_prev_txid, merkle_root, Block, BlockHeader,
                    PoolOut, ProofSpend, TipContext, Transaction, TxIn, TxOut,
                    UtxoSet, ValidationError, validate_block};
use vice_core::{block_seed, epoch_seed, gen_cache, solve, TEST_PROFILE, TESTNET};

/// Genesis id whose pool scope equals the frozen wallet fixture scope
/// (pool_scope([0;32]) == proof_fixture.SCOPE — pinned in pool.rs unit
/// tests); using it lets journals carry the fixture scope directly.
const GENESIS: [u8; 32] = [0u8; 32];
const FUND: &str = "abababababababababababababababababababababababababababababababab";
const PREV_HEX: &str =
    "1111111111111111111111111111111111111111111111111111111111111111";
const TIP_SOLUTION: [u8; 32] = [0x22u8; 32];

fn z32() -> [u8; 32] {
    [0u8; 32]
}

fn fresh_pool() -> PoolState {
    PoolState::new(&GENESIS)
}

/// A pool with `extra` VC of budget already deposited (its post-deposit
/// root is inside the anchor window).
fn funded_pool(extra: u64) -> PoolState {
    let mut p = fresh_pool();
    if extra > 0 {
        p.apply(&PoolPlan {
            kind: KIND_DEPOSIT, anchor: None, nullifier: None,
            commits: Vec::new(), delta: i128::from(extra),
        })
        .expect("fund");
        p.after_block(true);
    }
    p
}

fn env_bytes(tag: usize) -> Vec<u8> {
    (0..ENVELOPE_LEN).map(|i| (i as u8).wrapping_mul(7).wrapping_add(tag as u8)).collect()
}

fn pool_out_out(commit: &[u8; 32], env: &[u8]) -> TxOut {
    TxOut {
        commit: hex::encode(commit),
        amount: 0,
        note_commit: None,
        pool_out: Some(PoolOut {
            commit: hex::encode(commit),
            envhash: hex::encode(envelope_digest(env)),
            envelope: base64_encode(env),
        }),
    }
}

fn transparent(commit_hex: String, amount: u64) -> TxOut {
    TxOut { commit: commit_hex, amount, note_commit: None, pool_out: None }
}

fn deposit_journal(out0: &[u8; 32], eh0: &[u8; 32], deposit_total: u64, fee: u64) -> String {
    hex::encode(encode_journal(KIND_DEPOSIT, &fresh_pool().scope(), &z32(), &z32(),
                               out0, eh0, &z32(), &z32(), &z32(), 0, deposit_total, fee))
}

/// Transparent-input deposit tx spending `prev` (Σ input amounts =
/// `transparent_in`, already credited in the returned utxo set).
fn deposit_tx(journal_hex: &str, out0: &[u8; 32], env: &[u8],
              change: Option<u64>, transparent_in: u64, owner: &KeyPair,
              prev: &str) -> (Transaction, UtxoSet) {
    let mut outputs = vec![pool_out_out(out0, env)];
    if let Some(c) = change {
        outputs.push(transparent(hex::encode(commit_of_vk(&vk_bytes(&owner.vk))), c));
    }
    let mut tx = Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: prev.to_string(),
            out_index: 0,
            vk: Vec::new(),
            sig: Vec::new(),
            note_spend: None,
            proof_spend: None,
        }],
        outputs,
        offer: None,
        pool_payment: Some(journal_hex.to_string()),
        pool_receipt: Some(String::new()),
    };
    tx.sign_inputs(&owner.sk, &vk_bytes(&owner.vk));
    let mut utxo = UtxoSet::new();
    utxo.insert((prev.to_string(), 0),
                (hex::encode(commit_of_vk(&vk_bytes(&owner.vk))), transparent_in));
    (tx, utxo)
}

/// Proof-spend tx for a transfer/exit journal: one proof input carrying the
/// journal + (dry-run) empty receipt, owner-signed over the pool-owner
/// message; outputs = journal pool slots + exit's transparent out.
fn proof_tx(journal: &[u8; 284], outs: Vec<TxOut>, owner: &KeyPair) -> Transaction {
    let mut tx = Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: hex::encode(&journal[68..100]),
            out_index: 0,
            vk: vk_bytes(&owner.vk),
            sig: Vec::new(),
            note_spend: None,
            proof_spend: Some(ProofSpend {
                payment: hex::encode(journal),
                receipt: String::new(), // dry-run switch accepts anything
            }),
        }],
        outputs: outs,
        offer: None,
        pool_payment: None,
        pool_receipt: None,
    };
    tx.sign_inputs(&owner.sk, &vk_bytes(&owner.vk));
    tx
}

fn with_coinbase(tx: Transaction) -> Vec<Transaction> {
    vec![coinbase(1), tx]
}

// ---------------------------------------------------------------------------
// cheap layer: check_pool_tx (mempool == block mirror)
// ---------------------------------------------------------------------------

#[test]
fn deposit_applies_and_pools_value() {
    let pool = fresh_pool();
    let (out0, env) = (blake2b_256(b"dep-note"), env_bytes(1));
    let eh0 = envelope_digest(&env);
    let j = deposit_journal(&out0, &eh0, 90, 1);
    let owner = keygen();
    let (tx, _) = deposit_tx(&j, &out0, &env, Some(9), 100, &owner, FUND);
    let plan = check_pool_tx(&tx, &pool, &HashSet::new(), 100)
        .expect("deposit ok").expect("plan");
    assert_eq!(plan.kind, KIND_DEPOSIT);
    assert_eq!(plan.delta, 90);
    assert_eq!(plan.commits, vec![out0]);
    let mut p = pool.clone();
    p.apply(&plan).expect("apply");
    assert_eq!(p.total, 90);
    assert_eq!(p.tree.len(), 1);
    p.after_block(true);
    assert_eq!(p.roots.len(), 2, "post-block root anchors the window");
}

#[test]
fn deposit_conservation_catches_inflation() {
    let pool = fresh_pool();
    let (out0, env) = (blake2b_256(b"dep-note"), env_bytes(2));
    let eh0 = envelope_digest(&env);
    let owner = keygen();
    // in 13, journal claims 12: value vanishes between chain and pool
    let j_low = deposit_journal(&out0, &eh0, 12, 0);
    let (tx, _) = deposit_tx(&j_low, &out0, &env, None, 13, &owner, FUND);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 13).is_err(),
            "13 in -> 12 claimed must not slip through");
    // in 13, journal claims 14: the pool mints value out of thin air
    let j_hi = deposit_journal(&out0, &eh0, 14, 0);
    let (tx, _) = deposit_tx(&j_hi, &out0, &env, None, 13, &owner, FUND);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 13).is_err(),
            "13 in -> 14 claimed must not inflate the pool");
    // in 13 = 12 deposit + 0 fee + 1 change closes exactly
    let j_ok = deposit_journal(&out0, &eh0, 12, 0);
    let (tx, _) = deposit_tx(&j_ok, &out0, &env, Some(1), 13, &owner, FUND);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 13)
            .expect("closes").is_some());
}

#[test]
fn journal_layer_rejects_bad_payments() {
    let pool = fresh_pool();
    let owner = keygen();
    // v1-shaped 232-byte payment hex rejected
    let tx_short = Transaction {
        version: 1, inputs: Vec::new(),
        outputs: vec![transparent("cc".repeat(32), 0)],
        offer: None, pool_payment: Some("00".repeat(232)),
        pool_receipt: Some(String::new()),
    };
    assert!(check_pool_tx(&tx_short, &pool, &HashSet::new(), 0)
            .expect_err("len 232 rejected").contains("284"));
    // kind != 2 in a top-level pool_payment (a "deposit" journal lying)
    let j_kind0 = encode_journal(KIND_TRANSFER, &pool.scope(), &z32(), &z32(),
                                 &blake2b_256(b"o"), &blake2b_256(b"e"),
                                 &z32(), &z32(), &z32(), 0, 0, 0);
    let tx = Transaction {
        version: 1, inputs: Vec::new(),
        outputs: vec![transparent("cc".repeat(32), 0)],
        offer: None, pool_payment: Some(hex::encode(j_kind0)),
        pool_receipt: Some(String::new()),
    };
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err(),
            "kind mismatch vs tx shape rejected");
    // wrong scope: the same statement under another pool is a foreign tx
    let (out0, env) = (blake2b_256(b"o"), env_bytes(3));
    let j_foreign = encode_journal(KIND_DEPOSIT, &[9u8; 32], &z32(), &z32(),
                                   &out0, &envelope_digest(&env),
                                   &z32(), &z32(), &z32(), 0, 5, 0);
    let (tx, _) = deposit_tx(&hex::encode(&j_foreign), &out0, &env, None, 5, &owner, FUND);
    let err = check_pool_tx(&tx, &pool, &HashSet::new(), 5)
        .expect_err("foreign scope rejected");
    assert!(err.contains("scope"), "got: {err}");
    // a proof spend whose journal claims kind 2 (a "deposit" with receipt)
    let j_dep = encode_journal(KIND_DEPOSIT, &pool.scope(), &z32(), &z32(),
                               &out0, &envelope_digest(&env),
                               &z32(), &z32(), &z32(), 0, 5, 0);
    let tx = proof_tx(&j_dep, vec![pool_out_out(&out0, &env)], &owner);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err(),
            "a deposit needs no proof spend");
}

#[test]
fn transfer_rules() {
    let pool = fresh_pool();
    let owner = keygen();
    let (nf, out0, out1) = (blake2b_256(b"nf-t"), blake2b_256(b"t0"), blake2b_256(b"t1"));
    let (e0, e1) = (env_bytes(10), env_bytes(11));
    let journal = encode_journal(KIND_TRANSFER, &pool.scope(), &pool.root(), &nf,
                                 &out0, &envelope_digest(&e0),
                                 &out1, &envelope_digest(&e1),
                                 &z32(), 0, 0, 0);
    let good = proof_tx(&journal, vec![pool_out_out(&out0, &e0),
                                       pool_out_out(&out1, &e1)], &owner);
    let plan = check_pool_tx(&good, &pool, &HashSet::new(), 0)
        .expect("transfer ok").expect("plan");
    assert_eq!(plan.delta, 0, "a transfer only pays its fee");
    assert_eq!(plan.commits, vec![out0, out1]);

    // a transfer must not carry transparent outputs
    let mut with_t = good.clone();
    with_t.outputs.push(transparent("dd".repeat(32), 1));
    assert!(check_pool_tx(&with_t, &pool, &HashSet::new(), 0).is_err());

    // prev_txid must be the journal nullifier (mempool guard anchor)
    let mut wrong_nf = proof_tx(&journal, vec![pool_out_out(&out0, &e0),
                                               pool_out_out(&out1, &e1)], &owner);
    wrong_nf.inputs[0].prev_txid = "ee".repeat(32);
    assert!(check_pool_tx(&wrong_nf, &pool, &HashSet::new(), 0).is_err());

    // proof inputs may not carry a note spend, and vk/sig are mandatory
    let mut no_keys = good.clone();
    no_keys.inputs[0].vk = Vec::new();
    no_keys.inputs[0].sig = Vec::new();
    assert!(check_pool_tx(&no_keys, &pool, &HashSet::new(), 0).is_err(),
            "owner key material required");
    let mut with_note = good.clone();
    with_note.inputs[0].note_spend = Some(vice_core::tx::NoteSpend::default());
    assert!(check_pool_tx(&with_note, &pool, &HashSet::new(), 0).is_err(),
            "note_spend cannot ride a proof spend");

    // duplicate output commitments rejected by the journal layer
    let dup = encode_journal(KIND_TRANSFER, &pool.scope(), &pool.root(), &nf,
                             &out0, &envelope_digest(&e0),
                             &out0, &envelope_digest(&e0), &z32(), 0, 0, 0);
    let tx = proof_tx(&dup, vec![pool_out_out(&out0, &e0)], &owner);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err());

    // anchor outside the window
    let bad_anchor = encode_journal(KIND_TRANSFER, &pool.scope(), &[7u8; 32], &nf,
                                    &out0, &envelope_digest(&e0),
                                    &out1, &envelope_digest(&e1), &z32(), 0, 0, 0);
    let tx = proof_tx(&bad_anchor, vec![pool_out_out(&out0, &e0),
                                        pool_out_out(&out1, &e1)], &owner);
    let err = check_pool_tx(&tx, &pool, &HashSet::new(), 0)
        .expect_err("anchor must be a recent root");
    assert!(err.contains("anchor"), "got: {err}");

    // duplicate nullifier: applied once, rejected twice
    let mut p = pool.clone();
    p.apply(&plan).expect("first spend applies");
    let err = check_pool_tx(&good, &p, &HashSet::new(), 0)
        .expect_err("nullifier already spent");
    assert!(err.contains("nullifier"), "got: {err}");
    // also blocked purely by the mempool pending set
    let mut pending = HashSet::new();
    pending.insert(hex::encode(nf));
    assert!(check_pool_tx(&good, &pool, &pending, 0).is_err());
}

#[test]
fn exit_rules() {
    let pool = funded_pool(10);
    let owner = keygen();
    let (nf, out0) = (blake2b_256(b"nf-x"), blake2b_256(b"exit-change"));
    let env = env_bytes(20);
    let dest = blake2b_256(b"exit-dest");
    let journal = encode_journal(KIND_EXIT, &pool.scope(), &pool.root(), &nf,
                                 &out0, &envelope_digest(&env),
                                 &z32(), &z32(), &dest, 5, 0, 1);
    let good = proof_tx(&journal,
                        vec![pool_out_out(&out0, &env),
                             transparent(hex::encode(dest), 5)], &owner);
    let plan = check_pool_tx(&good, &pool, &HashSet::new(), 0)
        .expect("exit ok").expect("plan");
    assert_eq!(plan.delta, -6, "exit + fee leave the pool");
    let mut p = pool.clone();
    p.apply(&plan).expect("apply");
    assert_eq!(p.total, 4);

    // missing transparent output
    let tx = proof_tx(&journal, vec![pool_out_out(&out0, &env)], &owner);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err());
    // amount mismatch
    let tx = proof_tx(&journal, vec![pool_out_out(&out0, &env),
                                     transparent(hex::encode(dest), 4)], &owner);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err());
    // destination mismatch
    let tx = proof_tx(&journal, vec![pool_out_out(&out0, &env),
        transparent(hex::encode(blake2b_256(b"other")), 5)], &owner);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err());
    // exit with a second pool output slot (out1 nonzero) — journal layer
    let with_out1 = encode_journal(KIND_EXIT, &pool.scope(), &pool.root(), &nf,
                                   &out0, &envelope_digest(&env),
                                   &blake2b_256(b"extra"), &envelope_digest(&env),
                                   &dest, 5, 0, 1);
    let tx = proof_tx(&with_out1,
                      vec![pool_out_out(&out0, &env),
                           transparent(hex::encode(dest), 5)], &owner);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 0).is_err(),
            "exit has exactly one pool output");
    // exit beyond the pool budget: rejected before anything is burned
    let big = encode_journal(KIND_EXIT, &pool.scope(), &pool.root(), &nf,
                             &out0, &envelope_digest(&env),
                             &z32(), &z32(), &dest, 10, 0, 1);
    let tx = proof_tx(&big, vec![pool_out_out(&out0, &env),
                                 transparent(hex::encode(dest), 10)], &owner);
    let err = check_pool_tx(&tx, &pool, &HashSet::new(), 0)
        .expect_err("exit 10 + fee 1 over budget 10");
    assert!(err.contains("budget"), "got: {err}");
    assert_eq!(p.total, 4, "failed projections move nothing");
}

#[test]
fn envelope_binding_rules() {
    let pool = fresh_pool();
    let owner = keygen();
    let (out0, env) = (blake2b_256(b"dep-note"), env_bytes(30));
    let eh0 = envelope_digest(&env);
    let j = deposit_journal(&out0, &eh0, 10, 0);
    // envhash does not match the envelope bytes
    let (mut tx, _) = deposit_tx(&j, &out0, &env, None, 10, &owner, FUND);
    tx.outputs[0].pool_out.as_mut().expect("po").envhash =
        hex::encode(blake2b_256(b"liar"));
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 10)
            .expect_err("envhash must open the envelope").contains("envhash"));
    // envelope not strict base64
    let (mut tx, _) = deposit_tx(&j, &out0, &env, None, 10, &owner, FUND);
    tx.outputs[0].pool_out.as_mut().expect("po").envelope = "Zm9vYg".into();
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 10).is_err(),
            "non-canonical base64 envelope rejected");
    // envelope length must be exactly ENVELOPE_LEN
    let (mut tx, _) = deposit_tx(&j, &out0, &env, None, 10, &owner, FUND);
    let po = tx.outputs[0].pool_out.as_mut().expect("po");
    po.envelope = base64_encode(&env[..ENVELOPE_LEN - 1]);
    po.envhash = hex::encode(envelope_digest(&env[..ENVELOPE_LEN - 1]));
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 10).is_err());
    // pool outputs must carry amount 0 (values are hidden in the pool)
    let (mut tx, _) = deposit_tx(&j, &out0, &env, None, 10, &owner, FUND);
    tx.outputs[0].amount = 1;
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 10).is_err());
    // pool_out records must form a PREFIX of the outputs
    let (mut tx, _) = deposit_tx(&j, &out0, &env, Some(0), 10, &owner, FUND);
    let po = tx.outputs[0].clone();
    let last = tx.outputs.len() - 1;
    tx.outputs.swap(0, last);
    tx.outputs.push(po);
    assert!(check_pool_tx(&tx, &pool, &HashSet::new(), 10).is_err(),
            "interleaved pool outputs rejected");
}

// ---------------------------------------------------------------------------
// block layer: validate_block with a sealed height-1 block on the fast
// profile (PoW trivially meets the all-ff testnet target)
// ---------------------------------------------------------------------------

fn cache_and_epoch() -> (Vec<Vec<u8>>, Vec<u8>) {
    let seed_epoch = epoch_seed(0, &[0x11u8; 32]);
    let cache = gen_cache(&seed_epoch, TEST_PROFILE.cache_words);
    (cache, seed_epoch)
}

fn coinbase(height: u64) -> Transaction {
    Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: coinbase_prev_txid(height),
            out_index: 0,
            vk: Vec::new(),
            sig: Vec::new(),
            note_spend: None,
            proof_spend: None,
        }],
        outputs: vec![transparent(hex::encode(blake2b_256(b"miner")),
                                  vice_core::params::subsidy_at(&TESTNET, height))],
        offer: None,
        pool_payment: None,
        pool_receipt: None,
    }
}

fn seal(txs: Vec<Transaction>, height: u64, cache: &[Vec<u8>], seed_epoch: &[u8]) -> Block {
    let seed_block = block_seed(&TIP_SOLUTION, height);
    let mut block = Block {
        header: BlockHeader {
            version: 1,
            height,
            prev_hash: PREV_HEX.to_string(),
            merkle_root: hex::encode(merkle_root(
                &txs.iter().map(|t| t.txid()).collect::<Vec<_>>())),
            timestamp: 150,
            target: hex::encode([0xffu8; 32]),
            seed_block: hex::encode(&seed_block),
            note_root: hex::encode(z32()),
            nonce: 0,
            solution: hex::encode(z32()),
        },
        txs,
    };
    let pow_header = block.pow_header();
    let mut nonce = 0u64;
    let solution = loop {
        let s = solve(&pow_header, nonce, &TESTNET.profile, cache,
                      seed_epoch, &seed_block, None);
        if s.as_slice() <= [0xffu8; 32].as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    block
}

fn tip() -> TipContext<'static> {
    TipContext {
        height: 1,
        prev_hash: PREV_HEX,
        tip_solution: &TIP_SOLUTION,
        tip_target: [0xffu8; 32],
        mtp: 100,
        node_now: 1100,
        window_start_ts: 90,
        note_root: z32(),
    }
}

/// Hook stand-in for the risc0 verifier: accepts everything it is asked
/// about (or only `expect`, when set), and records that it ran.
fn hook(expect: Option<String>) -> (std::sync::Arc<AtomicBool>,
                                    impl Fn(&str, &str) -> Result<[u8; 284], String> + Sync) {
    let called = std::sync::Arc::new(AtomicBool::new(false));
    let flag = std::sync::Arc::clone(&called);
    (called, move |payment: &str, _receipt: &str| {
        flag.store(true, Ordering::SeqCst);
        if let Some(want) = &expect {
            if want != payment {
                return Err("receipt journal does not match the payment".into());
            }
        }
        let raw = hex::decode(payment).map_err(|_| "payment must be hex".to_string())?;
        let mut out = [0u8; 284];
        out.copy_from_slice(&raw);
        Ok(out)
    })
}

#[test]
fn block_accepts_deposit_and_credits_pool_only() {
    let (cache, seed_epoch) = cache_and_epoch();
    let owner = keygen();
    let (out0, env) = (blake2b_256(b"dep-note"), env_bytes(40));
    let j = deposit_journal(&out0, &envelope_digest(&env), 90, 1);
    let (tx, utxo) = deposit_tx(&j, &out0, &env, Some(9), 100, &owner, FUND);
    let block = seal(with_coinbase(tx.clone()), 1, &cache, &seed_epoch);
    let (flag, hook) = hook(None);
    let next = validate_block(&block, &TESTNET, &tip(), &utxo,
                              &vice_core::notes::NoteMerkleTree::new(),
                              &HashSet::new(), &fresh_pool(), &hook,
                              &cache, &seed_epoch)
        .expect("deposit block validates");
    // the change output lands in the utxo set…
    let change_key = (hex::encode(tx.txid()), 1u32);
    assert_eq!(next.get(&change_key).expect("change").1, 9);
    // …the pool output does NOT (pool value lives in the pool)
    assert!(!next.contains_key(&(hex::encode(tx.txid()), 0u32)));
    assert!(flag.load(Ordering::SeqCst), "deposits must verify their receipts");
    let mut missing = tx.clone();
    missing.pool_receipt = None;
    assert_ne!(tx.txid(), missing.txid());
    assert!(missing.verify_pool_receipt(|_, _| unreachable!())
        .unwrap_err().contains("missing"));
    let reject = |_: &str, _: &str| Err("deposit proof rejected".to_string());
    let error = validate_block(&block, &TESTNET, &tip(), &utxo,
                               &vice_core::notes::NoteMerkleTree::new(),
                               &HashSet::new(), &fresh_pool(), &reject, &cache, &seed_epoch)
        .unwrap_err();
    assert!(matches!(error, ValidationError::Pool(ref e) if e.contains("deposit proof rejected")));
}

#[test]
fn block_applies_exit_and_binds_the_owner_signature() {
    let (cache, seed_epoch) = cache_and_epoch();
    let pool = funded_pool(10);
    let owner = keygen();
    let (nf, out0) = (blake2b_256(b"nf-xb"), blake2b_256(b"exit-change"));
    let env = env_bytes(50);
    let dest = blake2b_256(b"exit-dest");
    let journal = encode_journal(KIND_EXIT, &pool.scope(), &pool.root(), &nf,
                                 &out0, &envelope_digest(&env),
                                 &z32(), &z32(), &dest, 5, 0, 1);
    let tx = proof_tx(&journal, vec![pool_out_out(&out0, &env),
                                     transparent(hex::encode(dest), 5)], &owner);
    let block = seal(with_coinbase(tx.clone()), 1, &cache, &seed_epoch);
    let utxo = UtxoSet::new();

    let (flag, hook_ok) = hook(Some(hex::encode(&journal)));
    let next = validate_block(&block, &TESTNET, &tip(), &utxo,
                              &vice_core::notes::NoteMerkleTree::new(),
                              &HashSet::new(), &pool, &hook_ok,
                              &cache, &seed_epoch)
        .expect("exit block validates");
    assert!(flag.load(Ordering::SeqCst), "the receipt hook must run");
    // the exit pays (exit_dest, exit_amount) transparently, exactly
    assert_eq!(next.get(&(hex::encode(tx.txid()), 1)).expect("exit out").1, 5);

    // a signature over the PLAIN txid (not the pool-owner message) fails
    let mut wrong_msg = tx.clone();
    wrong_msg.inputs[0].sig = vice_core::addr::sign(&owner.sk, &tx.txid());
    let wrong_block = seal(with_coinbase(wrong_msg), 1, &cache, &seed_epoch);
    let (flag2, hook2) = hook(Some(hex::encode(&journal)));
    let res = validate_block(&wrong_block, &TESTNET, &tip(), &utxo,
                             &vice_core::notes::NoteMerkleTree::new(),
                             &HashSet::new(), &pool, &hook2,
                             &cache, &seed_epoch);
    match res {
        Err(ValidationError::Pool(e)) => assert!(e.contains("owner"), "got: {e}"),
        other => panic!("expected a pool owner-sig rejection, got {other:?}"),
    }
    assert!(!flag2.load(Ordering::SeqCst), "receipt check must not run");

    // the hook's verdict is consensus: a rejecting verifier rejects the block
    let rejecting = |_p: &str, _r: &str| -> Result<[u8; 284], String> {
        Err("invalid VC proof".into())
    };
    let res = validate_block(&block, &TESTNET, &tip(), &utxo,
                             &vice_core::notes::NoteMerkleTree::new(),
                             &HashSet::new(), &pool, &rejecting,
                             &cache, &seed_epoch);
    assert!(matches!(res, Err(ValidationError::Pool(_))), "got: {res:?}");
}

#[test]
fn block_budget_and_limit_rules() {
    let (cache, seed_epoch) = cache_and_epoch();
    let pool = funded_pool(10);
    let owner = keygen();
    let (_flag, hook_any) = hook(None);

    // exit 10 + fee 1 over a 10-VC budget → rejected as a budget failure
    let (nf, out0) = (blake2b_256(b"nf-b"), blake2b_256(b"chg"));
    let env = env_bytes(60);
    let dest = blake2b_256(b"dest-b");
    let big = encode_journal(KIND_EXIT, &pool.scope(), &pool.root(), &nf,
                             &out0, &envelope_digest(&env),
                             &z32(), &z32(), &dest, 10, 0, 1);
    let tx = proof_tx(&big, vec![pool_out_out(&out0, &env),
                                 transparent(hex::encode(dest), 10)], &owner);
    let block = seal(with_coinbase(tx), 1, &cache, &seed_epoch);
    let res = validate_block(&block, &TESTNET, &tip(), &UtxoSet::new(),
                             &vice_core::notes::NoteMerkleTree::new(),
                             &HashSet::new(), &pool, &hook_any,
                             &cache, &seed_epoch);
    match res {
        Err(ValidationError::PoolBudget { total }) => assert_eq!(total, -1),
        Err(ValidationError::Pool(e)) => {
            assert!(e.contains("budget"), "got: {e}");
            assert!(e.contains("-1"), "got: {e}");
        }
        other => panic!("budget-negative block must fail: {other:?}"),
    }

    // three pool txs in one block → PoolTxLimit (receipts are huge; M1 caps
    // pool density per block)
    let mut txs = vec![coinbase(1)];
    let mut dep_utxo = UtxoSet::new();
    for i in 0..3u8 {
        let o = [i + 1u8; 32];
        let e = env_bytes(70 + i as usize);
        let j = deposit_journal(&o, &envelope_digest(&e), 10, 0);
        let prev = format!("{:02x}", i).repeat(32);
        let (dtx, u) = deposit_tx(&j, &o, &e, None, 10, &owner, &prev);
        dep_utxo.extend(u);
        txs.push(dtx);
    }
    let block = seal(txs, 1, &cache, &seed_epoch);
    let res = validate_block(&block, &TESTNET, &tip(), &dep_utxo,
                             &vice_core::notes::NoteMerkleTree::new(),
                             &HashSet::new(), &fresh_pool(), &hook_any,
                             &cache, &seed_epoch);
    assert!(matches!(res, Err(ValidationError::PoolTxLimit { count: 3 })),
            "got: {res:?}");
}

#[test]
fn nullifier_threads_through_a_block_and_legacy_txs_are_untouched() {
    let (cache, seed_epoch) = cache_and_epoch();
    let owner = keygen();
    let (nf, out0) = (blake2b_256(b"nf-thread"), blake2b_256(b"chg"));
    let env = env_bytes(80);
    let dest = blake2b_256(b"dest");
    let journal = encode_journal(KIND_EXIT, &fresh_pool().scope(),
                                 &fresh_pool().root(), &nf,
                                 &out0, &envelope_digest(&env),
                                 &z32(), &z32(), &dest, 5, 0, 0);
    let exit = proof_tx(&journal, vec![pool_out_out(&out0, &env),
                                       transparent(hex::encode(dest), 5)], &owner);
    // two exits spending the SAME nullifier inside one block
    let block = seal(vec![coinbase(1), exit.clone(), exit.clone()], 1,
                     &cache, &seed_epoch);
    let pool = funded_pool(10);
    let (_flag, hook_any) = hook(None);
    let res = validate_block(&block, &TESTNET, &tip(), &UtxoSet::new(),
                             &vice_core::notes::NoteMerkleTree::new(),
                             &HashSet::new(), &pool, &hook_any,
                             &cache, &seed_epoch);
    match res {
        Err(ValidationError::Pool(e)) => assert!(e.contains("nullifier"), "got: {e}"),
        other => panic!("duplicate nullifier inside a block must fail: {other:?}"),
    }

    // a pool-free block validates exactly as before (legacy path untouched)
    let payer = keygen();
    let mut utxo = UtxoSet::new();
    utxo.insert((FUND.to_string(), 0),
                (hex::encode(commit_of_vk(&vk_bytes(&payer.vk))), 7));
    let mut legacy = Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: FUND.to_string(), out_index: 0,
            vk: Vec::new(), sig: Vec::new(),
            note_spend: None, proof_spend: None,
        }],
        outputs: vec![transparent(hex::encode(blake2b_256(b"someone")), 7)],
        offer: None,
        pool_payment: None,
        pool_receipt: None,
    };
    legacy.sign_inputs(&payer.sk, &vk_bytes(&payer.vk));
    let block = seal(with_coinbase(legacy), 1, &cache, &seed_epoch);
    let rejects_all = |_p: &str, _r: &str| -> Result<[u8; 284], String> {
        Err("no proofs allowed".into())
    };
    validate_block(&block, &TESTNET, &tip(), &utxo,
                   &vice_core::notes::NoteMerkleTree::new(),
                   &HashSet::new(), &fresh_pool(), &rejects_all,
                   &cache, &seed_epoch)
        .expect("legacy block unaffected by the pool rules");
}
