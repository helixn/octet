"""Tests for the wallet-side Tier-3 pool module (M2a, pure crypto).

Golden vectors: the four proof_fixture v2 cases are rebuilt FROM pool_model
using the fixture's deterministic wallets and notes and compared byte-for-byte
with the fixture output (the SHAs are already pinned in
specs/shielded_pool/test_proof_fixture_v2.py). Everything hash-bearing is
cross-checked against payment_model directly — scope, keyed nullifier, the
depth-32 tree domain and path — plus zero-field rejections and a full local
deposit → transfer → exit scenario accepted by check_wallet_witness_v2.
Run from the repo root:

    python -m pytest -q app/vicecity/tests_pool_model.py
"""
import secrets
import sys
from pathlib import Path

import pytest
from dilithium_py.ml_dsa import ML_DSA_65

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app" / "vicecity"))

import note_delivery as nd  # noqa: E402
import pool_model as pool  # noqa: E402
from specs.shielded_pool import payment_model as pm  # noqa: E402
from specs.shielded_pool import proof_fixture as pf  # noqa: E402

SCOPE = pf.SCOPE
digest = pm.digest


def runtime_wallet(tag: bytes) -> dict:
    """A runtime wallet dict exactly as wallet_core + ensure_delivery_keys make it."""
    vk, sk = ML_DSA_65.key_derive(digest(b"pool-test-sign", tag))
    wallet = {"vk": vk, "sk": sk}
    assert nd.ensure_delivery_keys(wallet)
    return wallet


# ------------------------------------------------------------- pool scope

def test_pool_scope_is_the_payment_model_fixture_scope():
    assert pool.POOL_ID == bytes([1]) * 32
    assert pool.pool_scope(bytes(32)) == SCOPE == nd.EXPERIMENTAL_SCOPE
    assert pool.DEFAULT_SCOPE == SCOPE
    # The same pool on another genesis is a different scope, built the same way.
    genesis = digest(b"genesis", b"vc")
    assert pool.pool_scope(genesis) == digest(b"scope", genesis, pool.POOL_ID)
    assert pool.pool_scope(genesis) != SCOPE
    # Short/int pool ids are zero-padded little-endian to the 32-byte word.
    assert pool.pool_scope(bytes(32), pool_id=2) == digest(b"scope", bytes(32),
                                                           (2).to_bytes(32, "little"))


# ------------------------------------------------------------- keyed nullifier

@pytest.mark.parametrize("position", [0, 1, 5, 33, 63, 2 ** 32 - 1])
def test_keyed_nullifier_byte_equal_to_payment_model(position):
    nk = digest(b"pool-nk", b"x")
    commitment = digest(b"note-standin", bytes([position & 0xFF]))
    assert pool.keyed_nullifier(nk, SCOPE, commitment, position) \
        == pm.spend_tag(SCOPE, nk, commitment, position)


def test_keyed_nullifier_stable_across_roots():
    # Same note, two roots: the spend tag depends on (scope, commitment,
    # position) only — the basis of the double-spend marker.
    nk, cm = digest(b"pool-nk", b"s"), digest(b"c", b"note")
    tree = pool.PoolTreeLocal()
    tree.push(digest(b"c", b"a"))
    position = tree.push(cm)
    first = pool.keyed_nullifier(nk, SCOPE, cm, position)
    first_root = tree.root()
    for i in range(3):
        tree.push(digest(b"c", b"decoy", bytes([i])))
    assert tree.root() != first_root
    assert pool.keyed_nullifier(nk, SCOPE, cm, position) == first
    assert pm.path_root(SCOPE, cm, position, tree.path_of(position)) == tree.root()


# ------------------------------------------------------------- owner scheme

def test_owner_scheme_matches_the_fixture_owner():
    alice = pf.fixture_wallet(b"Alice")
    # The fixture owner is exactly the owner_id scheme pool_model drives:
    # digest(b"owner", scope, vk, digest(b"nk", nk), delivery_hash).
    assert pm.owner_id(SCOPE, alice.vk, digest(b"nk", alice.nk),
                       alice.delivery_hash) == alice.owner


def test_owner_from_wallet_matches_note_delivery(wallet_runtime):
    wallet = wallet_runtime["alice"]
    vk, sk = wallet["vk"], wallet["sk"]
    ek = bytes.fromhex(wallet["delivery_pk_hex"])
    nk = nd.derive_nullifier_key(sk)
    expected = pm.owner_id(SCOPE, vk, digest(b"nk", nk),
                           nd.delivery_key_hash(ek))
    assert pool.owner_from_wallet(wallet) == expected
    assert pool.owner_from_wallet(wallet) == nd.DeliveryWallet.from_runtime(wallet)\
        .owner(SCOPE)


# ------------------------------------------------------------- golden vectors

def rebuilt_v2_fixtures():
    """All four canonical v2 cases reconstructed through pool_model only."""
    alice, bob = pf.fixture_wallet(b"Alice"), pf.fixture_wallet(b"Bob")
    rho = lambda *parts: digest(b"test-r", *parts)
    cases = {}

    note0 = pm.Note(alice.owner, 7, rho(b"deposit-v2-0"))
    note1 = pm.Note(alice.owner, 5, rho(b"deposit-v2-1"))
    public = pool.build_payment_v2(pool.KIND_DEPOSIT, scope=SCOPE,
                                   out0=note0.commitment(SCOPE),
                                   envhash0=pf.ENVELOPES[0],
                                   out1=note1.commitment(SCOPE),
                                   envhash1=pf.ENVELOPES[1],
                                   deposit_total=12, fee=1)
    witness = pool.build_witness_deposit((alice.owner, 7, rho(b"deposit-v2-0")),
                                         (alice.owner, 5, rho(b"deposit-v2-1")),
                                         alice, public)
    cases["deposit"] = (public, witness)

    def spend(kind, name, funding_value, out_notes, fee, exit_amount=0,
              exit_dest=None):
        earlier = pm.Note(bob.owner, 1, digest(b"test-r", b"prior-v2", name))
        funding = pm.Note(alice.owner, funding_value,
                          digest(b"test-r", b"funding-v2", name))
        tree = pool.PoolTreeLocal()
        tree.push(earlier.commitment(SCOPE))
        position = tree.push(funding.commitment(SCOPE))
        assert (position, tree.root()) == (1, pf.membership([earlier, funding], 1)[0])
        nullifier = pool.keyed_nullifier(alice.nk, SCOPE, funding.commitment(SCOPE),
                                         position)
        out1 = None if kind == pool.KIND_EXIT else out_notes[1].commitment(SCOPE)
        env1 = None if kind == pool.KIND_EXIT else pf.ENVELOPES[1]
        public = pool.build_payment_v2(
            kind, scope=SCOPE, anchor=tree.root(), nullifier=nullifier,
            out0=out_notes[0].commitment(SCOPE), envhash0=pf.ENVELOPES[0],
            out1=out1, envhash1=env1,
            exit_dest=exit_dest, exit_amount=exit_amount, fee=fee)
        witness = pool.build_witness_spend(
            (alice.owner, funding_value, digest(b"test-r", b"funding-v2", name)),
            alice, position, tree.path_of(position),
            (out_notes[0].owner, out_notes[0].value, out_notes[0].randomness),
            (out_notes[1].owner, out_notes[1].value, out_notes[1].randomness),
            public)
        return public, witness

    cases["transfer"] = spend(
        pool.KIND_TRANSFER, b"transfer", 11,
        (pm.Note(bob.owner, 6, rho(b"received-v2")),
         pm.Note(alice.owner, 4, rho(b"change-v2"))), 1)
    cases["exit"] = spend(
        pool.KIND_EXIT, b"exit", 10,
        (pm.Note(alice.owner, 3, rho(b"exit-change-v2")),
         pm.Note(alice.owner, 0, rho(b"exit-unused-v2"))), 1,
        exit_amount=6, exit_dest=pf.EXIT_DESTINATION)
    cases["exit-full"] = spend(
        pool.KIND_EXIT, b"exit-full", 10,
        (pm.Note(alice.owner, 0, rho(b"exit-full-change-v2")),
         pm.Note(alice.owner, 0, rho(b"exit-full-unused-v2"))), 1,
        exit_amount=9, exit_dest=pf.EXIT_DESTINATION)
    return cases


@pytest.mark.parametrize("name", ["deposit", "transfer", "exit", "exit-full"])
def test_golden_vectors_rebuilt_byte_identical(name):
    rebuilt = rebuilt_v2_fixtures()[name]
    fixture = pf.v2_fixtures()[name]
    assert len(rebuilt[0]) == pool.PUBLIC_LEN_V2 == 284
    assert len(rebuilt[1]) == (pool.WITNESS_LEN_DEPOSIT_V2 if name == "deposit"
                               else pool.WITNESS_LEN_SPEND_V2)
    assert rebuilt[0] == fixture[0]   # full payment bytes, not just a digest
    assert rebuilt[1] == fixture[1]   # full witness bytes


def test_witness_signature_covers_payment_intent_v2():
    public, witness = rebuilt_v2_fixtures()["transfer"]
    vk = witness[72:2024]
    assert ML_DSA_65.verify(vk, digest(b"payment-intent-v2", public),
                            witness[-3309:])
    assert not ML_DSA_65.verify(vk, digest(b"payment-intent", public),
                                witness[-3309:])


# ------------------------------------------------------------- tree parity

@pytest.mark.parametrize("count", [1, 2, 5, 33, 64])
def test_local_tree_matches_proof_fixture_membership(count):
    alice = pf.fixture_wallet(b"Alice")
    notes = [pm.Note(alice.owner, i, digest(b"test-r", b"tree", bytes([i])))
             for i in range(count)]
    tree = pool.PoolTreeLocal()
    for i, note in enumerate(notes):
        assert tree.push(note.commitment(SCOPE)) == i
        # The root after every append equals the fixture's prefix-tree anchor.
        assert tree.root() == pf.membership(notes[:i + 1], i)[0]
    for position, note in enumerate(notes):
        anchor, siblings = pf.membership(notes, position)
        assert tree.root() == anchor
        assert tree.path_of(position) == siblings
        assert pm.path_root(SCOPE, note.commitment(SCOPE), position,
                            tree.path_of(position)) == anchor
    with pytest.raises(ValueError):
        tree.path_of(count)


def test_tree_domain_helpers_match_digest_scheme():
    commitment = digest(b"c", b"leaf")
    assert pool.leaf(SCOPE, commitment) == digest(b"leaf", SCOPE, commitment)
    other = digest(b"c", b"sibling")
    assert pool.branch(SCOPE, commitment, other) \
        == digest(b"branch", SCOPE, commitment, other)
    node = digest(b"empty", SCOPE)
    for level in range(4):
        assert pool.empty_branch(SCOPE, level) == node
        node = digest(b"branch", SCOPE, node, node)


# ------------------------------------------------------------- zero fields

def bad_journal_case(kind):
    anchor = nullifier = digest(b"anchor", bytes([kind]))
    out0 = digest(b"c", b"o0")
    out1 = digest(b"c", b"o1")
    env0, env1 = digest(b"e", b"0"), digest(b"e", b"1")
    common = dict(scope=SCOPE, out0=out0, envhash0=env0, out1=out1, envhash1=env1)
    if kind == pool.KIND_TRANSFER:
        return dict(common, anchor=anchor, nullifier=nullifier)
    if kind == pool.KIND_EXIT:
        return dict(common, anchor=anchor, nullifier=nullifier, out1=None,
                    envhash1=None, exit_dest=digest(b"d", b"x"), exit_amount=4)
    return dict(common, deposit_total=10)


@pytest.mark.parametrize(("kind", "patch", "match"), [
    (0, dict(exit_amount=3), "прозрачные"),
    (0, dict(deposit_total=5), "прозрачные"),
    (0, dict(exit_dest=digest(b"d", b"x")), "прозрачные"),
    (0, dict(exit_dest=digest(b"d", b"x"), exit_amount=1, deposit_total=0,
             anchor=None), "корень"),
    (1, dict(exit_dest=None), "Для выхода обязательны"),
    (1, dict(exit_amount=0), "Для выхода обязательны"),
    (1, dict(out1=digest(b"c", b"o1"), envhash1=digest(b"e", b"1")), "вторую ноту"),
    (1, dict(out0=None), "Сдача выхода"),
    (1, dict(deposit_total=2), "сумму депозита"),
    (2, dict(anchor=digest(b"a", b"1")), "поля расхода"),
    (2, dict(nullifier=digest(b"n", b"1")), "поля расхода"),
    (2, dict(deposit_total=0), "Пустой депозит"),
    (0, dict(out1=digest(b"c", b"o0")), "повторяться"),
])
def test_zero_field_rules_rejected_and_agree_with_payment_model(kind, patch, match):
    arguments = {**bad_journal_case(kind), **patch}
    with pytest.raises(ValueError, match=match):
        pool.build_payment_v2(kind, **arguments)
    # Bypassing the wallet policy, payment_model's predicate must reject the
    # very same journal — the rule sets cannot drift apart.
    merged = dict(anchor=None, nullifier=None, exit_dest=None, exit_amount=0,
                  deposit_total=0, fee=1)
    merged.update(arguments)
    word_or_zero = lambda key: merged.pop(key) or bytes(32)
    journal = pm.encode_payment_v2(
        kind, merged.pop("scope"), word_or_zero("anchor"),
        word_or_zero("nullifier"), word_or_zero("out0"),
        word_or_zero("envhash0"), word_or_zero("out1"),
        word_or_zero("envhash1"), word_or_zero("exit_dest"),
        merged["exit_amount"], merged["deposit_total"], merged["fee"])
    with pytest.raises(ValueError):
        pm.check_wallet_witness_v2(journal, b"")


def test_unknown_kind_rejected():
    with pytest.raises(ValueError):
        pool.build_payment_v2(3, scope=SCOPE)
    with pytest.raises(ValueError):
        pool.build_payment_v2(True, scope=SCOPE)


# ------------------------------------------------------------- full scenario

@pytest.fixture(scope="module")
def wallet_runtime():
    return {name: runtime_wallet(name.encode()) for name in ("alice", "bob")}


def seal(wallet, index, owner, value, rho):
    """Seal a real note envelope with note_delivery; returns
    (envelope, commitment, envhash)."""
    ek = bytes.fromhex(wallet["delivery_pk_hex"])
    envelope, commitment = nd.encrypt_envelope(ek, SCOPE, index, owner, value, rho)
    return envelope, commitment, nd.envelope_hash(envelope)


def test_local_deposit_transfer_exit_scenario(wallet_runtime):
    alice, bob = wallet_runtime["alice"], wallet_runtime["bob"]
    owner_a, owner_b = pool.owner_from_wallet(alice), pool.owner_from_wallet(bob)
    nk_a = nd.derive_nullifier_key(alice["sk"])
    dk_a = bytes.fromhex(alice["delivery_sk_hex"])
    rho = lambda *parts: digest(b"pool-rho", *parts)

    # --- deposit: transparent 13 VC = 12 into the pool (notes 7+5) + fee 1 ---
    rho0, rho1 = rho(b"deposit", b"0"), rho(b"deposit", b"1")
    env0, cm0, eh0 = seal(alice, 0, owner_a, 7, rho0)
    env1, cm1, eh1 = seal(alice, 1, owner_a, 5, rho1)
    deposit = pool.build_payment_v2(pool.KIND_DEPOSIT, scope=SCOPE, out0=cm0,
                                    envhash0=eh0, out1=cm1, envhash1=eh1,
                                    deposit_total=12, fee=1)
    deposit_w = pool.build_witness_deposit((owner_a, 7, rho0), (owner_a, 5, rho1),
                                           alice, deposit)
    assert len(deposit_w) == 5469
    pm.check_wallet_witness_v2(deposit, deposit_w)
    pm.check_public_context_v2(deposit, SCOPE, set(), set())

    # Pool values come straight from the envelope openings (open_opaque).
    opened = nd.open_opaque(dk_a, SCOPE, 0, cm0, env0)
    assert opened == (7, rho0)
    record = pool.note_record_from_envelope(opened, owner_a)
    assert record == pm.Note(owner_a, 7, rho0)
    assert pool.note_record_from_envelope(pm.u64(7) + rho0, owner_a) == record
    assert pool.note_record_from_envelope(
        nd.OpaqueOpening(0, opened[0], opened[1], cm0), owner_a) == record
    assert record.commitment(SCOPE) == cm0
    assert pool.note_commit(owner_a, 7, rho0) == cm0

    # --- local tree from the public stream: the two deposited notes ---
    tree = pool.PoolTreeLocal()
    assert tree.push(cm0) == 0 and tree.push(cm1) == 1
    anchor = tree.root()

    # --- transfer: spend 7 → 4 (Bob) + 2 (change) + fee 1 ---
    rho2, rho3 = rho(b"transfer", b"out"), rho(b"transfer", b"change")
    _, cm_out0, eh_out0 = seal(bob, 0, owner_b, 4, rho2)
    _, cm_out1, eh_out1 = seal(alice, 1, owner_a, 2, rho3)
    nullifier = pool.keyed_nullifier(nk_a, SCOPE, cm0, 0)
    transfer = pool.build_payment_v2(pool.KIND_TRANSFER, scope=SCOPE,
                                     anchor=anchor, nullifier=nullifier,
                                     out0=cm_out0, envhash0=eh_out0,
                                     out1=cm_out1, envhash1=eh_out1, fee=1)
    transfer_w = pool.build_witness_spend((owner_a, 7, rho0), alice, 0,
                                          tree.path_of(0),
                                          (owner_b, 4, rho2), (owner_a, 2, rho3),
                                          transfer)
    assert len(transfer_w) == 6569
    pm.check_wallet_witness_v2(transfer, transfer_w)
    pm.check_public_context_v2(transfer, SCOPE, {anchor}, set())

    # --- exit: spend 5 → 4 transparent + 0 change + fee 1, second slot None ---
    rho4 = rho(b"exit", b"change")
    _, cm_change, eh_change = seal(alice, 0, owner_a, 0, rho4)
    exit_dest = digest(b"test-exit-dest", b"local-payout")
    exit_payment = pool.build_payment_v2(pool.KIND_EXIT, scope=SCOPE,
                                         anchor=anchor,
                                         nullifier=pool.keyed_nullifier(
                                             nk_a, SCOPE, cm1, 1),
                                         out0=cm_change, envhash0=eh_change,
                                         exit_dest=exit_dest, exit_amount=4,
                                         fee=1)
    exit_w = pool.build_witness_spend((owner_a, 5, rho1), alice, 1,
                                      tree.path_of(1), (owner_a, 0, rho4), None,
                                      exit_payment)
    assert len(exit_w) == 6569
    pm.check_wallet_witness_v2(exit_payment, exit_w)
    pm.check_public_context_v2(exit_payment, SCOPE, {anchor}, set())
    # The None slot is zero-padded in the fixed layout.
    assert exit_w[3188:3260] == bytes(72)

    # --- double spend marker: same note, grown tree, same nullifier ---
    for i in range(4):
        _, grown_cm, _ = seal(bob, 0, owner_b, 1, rho(b"decoy", bytes([i])))
        tree.push(grown_cm)
    grown_anchor = tree.root()
    assert grown_anchor != anchor
    assert pool.keyed_nullifier(nk_a, SCOPE, cm0, 0) == nullifier
    assert pm.path_root(SCOPE, cm0, 0, tree.path_of(0)) == grown_anchor
    # The same note re-anchored to the grown root: identical nullifier, and
    # the fresh journal passes the wallet predicate and public preconditions.
    reanchored = pool.build_payment_v2(pool.KIND_TRANSFER, scope=SCOPE,
                                       anchor=grown_anchor, nullifier=nullifier,
                                       out0=cm_out0, envhash0=eh_out0,
                                       out1=cm_out1, envhash1=eh_out1, fee=1)
    reanchored_w = pool.build_witness_spend((owner_a, 7, rho0), alice, 0,
                                            tree.path_of(0),
                                            (owner_b, 4, rho2), (owner_a, 2, rho3),
                                            reanchored)
    pm.check_wallet_witness_v2(reanchored, reanchored_w)
    pm.check_public_context_v2(reanchored, SCOPE, {grown_anchor}, set())
