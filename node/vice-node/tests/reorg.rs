//! M1 fork-choice / reorg gate: two forks at height 2 — fork A carries
//! pool operations (deposit + exit), fork B carries them one block later
//! and out-paces A on cumulative work. When B wins, the pool state must be
//! REBUILT by replay: orphaned nullifiers become spendable again, budget,
//! tree and the root window roll back to the B-only history, and the freed
//! nullifier can be spent once more. Receipt verification is bypassed via
//! the explicit testnet dry-run switch.
use vice_core::addr::{blake2b_256, commit_of_vk, keygen, vk_bytes, KeyPair};
use vice_core::pool::{encode_journal, envelope_digest, ENVELOPE_LEN,
                      KIND_DEPOSIT, KIND_EXIT};
use vice_core::proof::base64_encode;
use vice_core::tx::{merkle_root, Block, PoolOut, ProofSpend, Transaction,
                    TxIn, TxOut};
use vice_core::solve;
use vice_core::TESTNET;
use vice_node::NodeState;

fn commit_hex(kp: &KeyPair) -> String {
    hex::encode(commit_of_vk(&vk_bytes(&kp.vk)))
}

fn w32(hex_str: &str) -> [u8; 32] {
    hex::decode(hex_str).expect("hex").try_into().expect("32 B")
}

fn env_bytes(tag: usize) -> Vec<u8> {
    (0..ENVELOPE_LEN).map(|i| (i as u8).wrapping_mul(11).wrapping_add(tag as u8)).collect()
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

fn transparent_out(commit: String, amount: u64) -> TxOut {
    TxOut { commit, amount, note_commit: None, pool_out: None }
}

/// Transparent-input deposit tx (Σ in = deposit_total, no change, no fee).
fn deposit_tx(prev: &str, out0: &[u8; 32], env: &[u8], amount: u64,
              payer: &KeyPair, scope: &[u8; 32]) -> Transaction {
    let journal = encode_journal(KIND_DEPOSIT, scope, &[0u8; 32], &[0u8; 32],
                                 out0, &envelope_digest(env),
                                 &[0u8; 32], &[0u8; 32], &[0u8; 32],
                                 0, amount, 0);
    let mut tx = Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: prev.to_string(), out_index: 0,
            vk: Vec::new(), sig: Vec::new(),
            note_spend: None, proof_spend: None,
        }],
        outputs: vec![pool_out_out(out0, env)],
        offer: None,
        pool_payment: Some(hex::encode(journal)),
        pool_receipt: Some(String::new()),
    };
    tx.sign_inputs(&payer.sk, &vk_bytes(&payer.vk));
    tx
}

/// Proof-bound exit: journal + owner signature over the pool-owner message
/// (receipt left empty — the dry-run switch stands in for risc0).
fn exit_tx(anchor: &[u8; 32], nf: &[u8; 32], out0: &[u8; 32], env: &[u8],
           dest: &[u8; 32], amount: u64, fee: u64, owner: &KeyPair,
           scope: &[u8; 32]) -> Transaction {
    let journal = encode_journal(KIND_EXIT, scope, anchor, nf,
                                 out0, &envelope_digest(env),
                                 &[0u8; 32], &[0u8; 32], dest, amount, 0, fee);
    let mut tx = Transaction {
        version: 1,
        inputs: vec![TxIn {
            prev_txid: hex::encode(nf),
            out_index: 0,
            vk: vk_bytes(&owner.vk),
            sig: Vec::new(),
            note_spend: None,
            proof_spend: Some(ProofSpend {
                payment: hex::encode(journal),
                receipt: String::new(),
            }),
        }],
        outputs: vec![pool_out_out(out0, env),
                      transparent_out(hex::encode(dest), amount)],
        offer: None,
        pool_payment: None,
        pool_receipt: None,
    };
    tx.sign_inputs(&owner.sk, &vk_bytes(&owner.vk));
    tx
}

/// Header for height len(blocks) built from the template at the current
/// tip, txs replaced, PoW solved against the (flat testnet) target.
fn build_block(st: &mut NodeState, miner_commit: &str,
               extra: Vec<Transaction>) -> Block {
    let cache = st.cache();
    let seed_epoch = st.seed_epoch();
    let mut block = st.template(miner_commit);
    let coinbase = block.txs[0].clone();
    block.txs = std::iter::once(coinbase).chain(extra).collect();
    block.header.merkle_root = hex::encode(merkle_root(
        &block.txs.iter().map(|t| t.txid()).collect::<Vec<_>>()));
    let pow = block.pow_header();
    let seed = hex::decode(&block.header.seed_block).expect("seed");
    let target: [u8; 32] = hex::decode(&block.header.target)
        .expect("target").try_into().expect("32 B");
    let mut nonce = 0u64;
    let solution = loop {
        let s = solve(&pow, nonce, &TESTNET.profile, &cache, &seed_epoch,
                      &seed, None);
        if s.as_slice() <= target.as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    block
}

fn mine_empty(st: &mut NodeState, miner_commit: &str) -> String {
    let block = build_block(st, miner_commit, Vec::new());
    st.accept_block(block).expect("mine plain block")
}

/// Mine exactly what the template packs (coinbase + mempool txs).
fn mine_mempool(st: &mut NodeState, miner_commit: &str) -> String {
    let cache = st.cache();
    let seed_epoch = st.seed_epoch();
    let mut block = st.template(miner_commit);
    let pow = block.pow_header();
    let seed = hex::decode(&block.header.seed_block).expect("seed");
    let target: [u8; 32] = hex::decode(&block.header.target)
        .expect("target").try_into().expect("32 B");
    let mut nonce = 0u64;
    let solution = loop {
        let s = solve(&pow, nonce, &TESTNET.profile, &cache, &seed_epoch,
                      &seed, None);
        if s.as_slice() <= target.as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    st.accept_block(block).expect("mine template block")
}

/// A fork block at an explicit (prev, height) — the template's continuity
/// fields (target, timestamp, note_root) are reused, the coinbase is rebuilt
/// for the fork height and the PoW seed is re-derived from the PARENT's
/// solution exactly as the validator would demand.
fn build_fork(st: &mut NodeState, miner_commit: &str, prev_id: &str,
              height: u64, prev_solution: &[u8], extra: Vec<Transaction>)
              -> Block {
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
        outputs: vec![transparent_out(miner_commit.to_string(),
            vice_core::params::subsidy_at(&TESTNET, height))],
        offer: None,
        pool_payment: None,
        pool_receipt: None,
    };
    header.height = height;
    header.prev_hash = prev_id.to_string();
    header.seed_block = hex::encode(vice_core::block_seed(prev_solution, height));
    let txs: Vec<Transaction> =
        std::iter::once(cb).chain(extra).collect();
    header.merkle_root = hex::encode(merkle_root(
        &txs.iter().map(|t| t.txid()).collect::<Vec<_>>()));
    header.nonce = 0;
    header.solution = hex::encode([0u8; 32]);
    let mut block = Block { header, txs };
    let pow = block.pow_header();
    let seed = hex::decode(&block.header.seed_block).expect("seed");
    let target: [u8; 32] = hex::decode(&block.header.target)
        .expect("target").try_into().expect("32 B");
    let mut nonce = 0u64;
    let solution = loop {
        let s = solve(&pow, nonce, &TESTNET.profile, &cache, &seed_epoch,
                      &seed, None);
        if s.as_slice() <= target.as_slice() {
            break s;
        }
        nonce += 1;
    };
    block.header.nonce = nonce;
    block.header.solution = hex::encode(solution);
    block
}

#[test]
fn orphaned_pool_ops_rollback_when_a_heavier_fork_wins() {
    let dir = std::env::temp_dir().join(format!("vice_pool_reorg_{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let miner = keygen();
    let miner_commit = commit_hex(&miner);
    let mut st = NodeState::open(TESTNET, dir.clone(), miner_commit.clone(), vec![], true)
        .expect("open dry-run node");

    // ---- shared prefix: block 1 pays the first subsidy -------------------
    mine_empty(&mut st, &miner_commit);
    assert_eq!(st.height(), 1);
    let cb1 = st.coinbase_txid(1);
    let scope = w32(&st.pool_scope_hex());
    let anchor = w32(&st.pool_root_hex()); // empty root (pool untouched)
    let subsidy = TESTNET.subsidy;

    // ---- build BOTH forks while the tip is still block 1 -----------------
    // fork A: pool ops at height 2 (deposit subsidy, exit 4)
    let owner_a = keygen();
    let (nf_a, out_a) = (blake2b_256(b"nf-fork-a"), blake2b_256(b"a-change"));
    let (env_da, env_ea) = (env_bytes(1), env_bytes(2));
    let dest_a = blake2b_256(b"exit-dest-a");
    let a2 = build_block(&mut st, &miner_commit, vec![
        deposit_tx(&cb1, &out_a, &env_da, subsidy, &miner, &scope),
        exit_tx(&anchor, &nf_a, &out_a, &env_ea, &dest_a, 4, 0, &owner_a,
                &scope),
    ]);
    // fork B: plain at height 2, pool ops one block later (exit 5 + fee 1)
    let b2 = build_block(&mut st, &miner_commit, Vec::new());
    let owner_b = keygen();
    let (nf_b, out_b) = (blake2b_256(b"nf-fork-b"), blake2b_256(b"b-change"));
    let (env_db, env_eb) = (env_bytes(3), env_bytes(4));
    let dest_b = blake2b_256(b"exit-dest-b");
    let b3 = build_fork(&mut st, &miner_commit, &b2.block_id_hex(), 3,
                        &hex::decode(&b2.header.solution).expect("sol"),
                        vec![
        deposit_tx(&cb1, &out_b, &env_db, subsidy, &miner, &scope),
        exit_tx(&anchor, &nf_b, &out_b, &env_eb, &dest_b, 5, 1, &owner_b,
                &scope),
    ]);

    // ---- fork A goes canonical -------------------------------------------
    st.accept_block(a2).expect("A2 accepted");
    assert_eq!(st.height(), 2);
    assert_eq!(st.pool_total(), (subsidy - 4) as i128);
    assert!(st.pool_nullifier_spent(&hex::encode(nf_a)));
    assert_eq!(st.balance(&hex::encode(dest_a)), 4, "A exit paid");
    assert_eq!(st.balance(&hex::encode(dest_b)), 0);
    assert_eq!(st.pool_leaves(), 2, "deposit + exit-change leaves");
    assert_eq!(st.pool_root_count(), 2, "empty root + A2 root in window");
    // the stream shows exactly the pool activity of the canonical chain
    let (code, body) = st.rpc("GET", "/api/pool/stream", "");
    assert_eq!(code, 200);
    let v: serde_json::Value = serde_json::from_str(&body).expect("json");
    let blocks = v["blocks"].as_array().expect("blocks");
    assert_eq!(blocks.len(), 1, "only height 2 touched the pool");
    assert_eq!(blocks[0]["height"], 2);
    assert_eq!(blocks[0]["spent"][0], hex::encode(nf_a));
    assert_eq!(blocks[0]["deposit_totals"][0], subsidy);
    assert_eq!(blocks[0]["created"].as_array().expect("created").len(), 2);

    // ---- B2: same-height sibling, equal work -> rejected, but STASHED ----
    let (code, body) = st.rpc("POST", "/api/block",
                              &serde_json::to_string(&b2).expect("json"));
    assert_eq!(code, 400, "equal-work fork must not replace the tip: {body}");
    assert!(body.contains("insufficient work"), "got: {body}");
    assert_eq!(st.height(), 2);
    assert!(st.pool_nullifier_spent(&hex::encode(nf_a)), "canon untouched");

    // An invalid second block must leave both the tip and its on-disk history intact.
    let archive = dir.join("chain.jsonl");
    let before = std::fs::read(&archive).unwrap();
    let previous_state = st.rpc("GET", "/api/pool/info", "");
    let mut invalid = b3.clone();
    invalid.header.merkle_root = "00".repeat(32);
    let (code, _) = st.rpc("POST", "/api/block", &serde_json::to_string(&invalid).unwrap());
    assert_eq!(code, 400);
    assert_eq!(st.rpc("GET", "/api/pool/info", ""), previous_state);
    assert_eq!(std::fs::read(archive).unwrap(), before);

    // ---- B3 makes B heavier: consider_reorg resolves the orphan chain ----
    let (code, body) = st.rpc("POST", "/api/block",
                              &serde_json::to_string(&b3).expect("json"));
    assert_eq!(code, 200, "heavier fork must win: {body}");
    assert_eq!(st.height(), 3);

    // ---- the orphaned pool ops left NOTHING behind ------------------------
    assert_eq!(st.pool_total(), (subsidy - 6) as i128,
               "budget is the B-only replay");
    assert!(!st.pool_nullifier_spent(&hex::encode(nf_a)),
            "A's nullifier was orphaned: spendable again");
    assert!(st.pool_nullifier_spent(&hex::encode(nf_b)));
    assert_eq!(st.balance(&hex::encode(dest_a)), 0, "A's exit output is gone");
    assert_eq!(st.balance(&hex::encode(dest_b)), 5, "B's exit output exists");
    assert_eq!(st.pool_leaves(), 2, "tree = B's deposit + B's change only");
    // the stream replay follows the new canon (A2 no longer streamed)
    let (_, body) = st.rpc("GET", "/api/pool/stream", "");
    let v: serde_json::Value = serde_json::from_str(&body).expect("json");
    let blocks = v["blocks"].as_array().expect("blocks");
    assert_eq!(blocks.len(), 1);
    assert_eq!(blocks[0]["height"], 3);
    assert_eq!(blocks[0]["spent"][0], hex::encode(nf_b));

    // ---- the freed nullifier really is reusable: exit A's nf once more ----
    let anchor2 = w32(&st.pool_root_hex());
    let out_a2 = blake2b_256(b"a2-change");
    let reuse = exit_tx(&anchor2, &nf_a, &out_a2, &env_bytes(5), &dest_a,
                        1, 0, &owner_a, &scope);
    st.accept_tx(reuse).expect("reused nullifier enters the mempool");
    mine_mempool(&mut st, &miner_commit);
    assert_eq!(st.height(), 4);
    assert!(st.pool_nullifier_spent(&hex::encode(nf_a)), "re-spent");
    assert_eq!(st.pool_total(), (subsidy - 7) as i128);
    assert_eq!(st.balance(&hex::encode(dest_a)), 1);

    // ---- persistence follows the reorg: a fresh node replays the B canon --
    let info: serde_json::Value = {
        let (code, body) = st.rpc("GET", "/api/pool/info", "");
        assert_eq!(code, 200);
        serde_json::from_str(&body).expect("json")
    };
    drop(st);
    let chain_path = dir.join("chain.jsonl");
    let saved = std::fs::read(&chain_path).unwrap();
    let error = NodeState::open(TESTNET, dir.clone(), miner_commit.clone(), vec![], false)
        .err().expect("strict replay must reject a synthetic pool proof");
    assert!(error.contains("saved pool block 3 rejected"), "{error}");
    assert_eq!(std::fs::read(chain_path).unwrap(), saved);
    let st2 = NodeState::open(TESTNET, dir, miner_commit, vec![], true).unwrap();
    assert_eq!(st2.height(), 4, "chain file was rewritten on reorg");
    assert_eq!(st2.pool_total(), (subsidy - 7) as i128);
    assert!(st2.pool_nullifier_spent(&hex::encode(nf_a)));
    assert!(st2.pool_nullifier_spent(&hex::encode(nf_b)));
    assert_eq!(st2.pool_root_hex(), info["root"].as_str().expect("root"),
               "info matches replayed root");
}

#[test]
fn strict_node_requires_a_deposit_receipt_in_mempool_and_blocks() {
    let dir = std::env::temp_dir().join(format!("vice_deposit_receipt_{}", std::process::id()));
    let miner = keygen();
    let commit = commit_hex(&miner);
    let mut node = NodeState::new(TESTNET, dir, commit.clone(), vec![]);
    mine_empty(&mut node, &commit);
    let mut deposit = deposit_tx(&node.coinbase_txid(1), &blake2b_256(b"deposit"),
                                 &env_bytes(7), TESTNET.subsidy, &miner,
                                 &w32(&node.pool_scope_hex()));
    deposit.pool_receipt = Some("AAAA".into());
    deposit.sign_inputs(&miner.sk, &vk_bytes(&miner.vk));
    let (code, body) = node.rpc("POST", "/api/tx_unsigned",
                                &serde_json::to_string(&deposit).unwrap());
    assert_eq!(code, 200);
    let reply: serde_json::Value = serde_json::from_str(&body).unwrap();
    let unsigned: Transaction = serde_json::from_str(reply["tx"].as_str().unwrap()).unwrap();
    assert_eq!(unsigned.pool_receipt, deposit.pool_receipt);
    assert_eq!(reply["txid"], deposit.txid_hex());

    for receipt in [deposit.pool_receipt.clone(), None] {
        deposit.pool_receipt = receipt;
        deposit.sign_inputs(&miner.sk, &vk_bytes(&miner.vk));
        let error = node.accept_tx(deposit.clone()).unwrap_err();
        assert!(error.contains("receipt"), "{error}");
        let block = build_block(&mut node, &commit, vec![deposit.clone()]);
        let error = node.accept_block(block).unwrap_err();
        assert!(error.contains("receipt"), "{error}");
        assert_eq!(node.height(), 1);
        assert_eq!(node.pool_total(), 0);
    }
}
