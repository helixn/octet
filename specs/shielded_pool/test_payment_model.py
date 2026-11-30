"""Synthetic local payments. The envelope bytes are fixtures, not ciphertext."""
from dataclasses import fields, replace

import pytest
from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import (
    MAX_U64, Note, check_public_context, check_wallet_witness, digest, path_root,
)
from specs.shielded_pool.proof_fixture import ENVELOPES, SCOPE, build_payment, fixture_wallet


@pytest.fixture(scope="module")
def wallets():
    return tuple(fixture_wallet(name) for name in (b"Alice", b"Bob", b"Claire"))


@pytest.fixture(scope="module")
def payment(wallets):
    alice, bob, _ = wallets
    funding = Note(alice.owner, 10, digest(b"test-r", b"funding"))
    received = Note(bob.owner, 6, digest(b"test-r", b"received"))
    change = Note(alice.owner, 4, digest(b"test-r", b"change"))
    return build_payment(alice, [funding], 0, (received, change), 0)


def test_receiver_can_spend_again_inside_same_pool(payment, wallets):
    tx, w = payment
    _, bob, claire = wallets
    check_public_context(tx, SCOPE, {tx.anchor}, set())
    check_wallet_witness(tx, w)
    notes = [w.input_note, *w.outputs]
    out = (Note(claire.owner, 4, digest(b"test-r", b"forward")),
           Note(bob.owner, 1, digest(b"test-r", b"second-change")))
    onward, onward_w = build_payment(bob, notes, 1, out, fee=1)
    check_public_context(onward, SCOPE, {onward.anchor}, {tx.nullifier})
    check_wallet_witness(onward, onward_w)
    assert onward_w.input_note.commitment(SCOPE) == tx.outputs[0]
    assert onward.nullifier != tx.nullifier


def test_spend_marker_stable_across_roots_and_blocked_when_used(payment, wallets):
    tx, w = payment
    alice, _, _ = wallets
    extended, ew = build_payment(alice, [w.input_note, w.outputs[0]], 0, w.outputs, 0)
    assert extended.anchor != tx.anchor and extended.nullifier == tx.nullifier
    check_wallet_witness(extended, ew)
    with pytest.raises(ValueError, match="consumed note"):
        check_public_context(extended, SCOPE, {tx.anchor, extended.anchor}, {tx.nullifier})


def test_public_preconditions_and_fields(payment):
    tx, _ = payment
    assert {f.name for f in fields(tx)} == {
        "scope", "anchor", "nullifier", "outputs", "encrypted_note_hashes", "fee"}
    with pytest.raises(ValueError, match="wrong pool"):
        check_public_context(tx, bytes(32), {tx.anchor}, set())
    with pytest.raises(ValueError, match="unrecognized root"):
        check_public_context(tx, SCOPE, set(), set())


def test_merkle_path_and_nullifier_bound_to_note(payment):
    tx, w = payment
    with pytest.raises(ValueError, match="membership"):
        check_wallet_witness(tx, replace(w, position=1))
    with pytest.raises(ValueError, match="path length"):
        path_root(SCOPE, w.input_note.commitment(SCOPE), 0, w.siblings[:-1])
    with pytest.raises(ValueError, match="incorrect nullifier"):
        check_wallet_witness(replace(tx, nullifier=bytes(32)), w)


def test_only_recipient_credentials_authorize_spend(payment, wallets):
    tx, w = payment
    _, bob, _ = wallets
    for altered in (replace(w, spending_vk=bob.vk), replace(w, nullifier_key=bob.nk),
                    replace(w, delivery_key_hash=bob.delivery_hash)):
        with pytest.raises(ValueError, match="input owner"):
            check_wallet_witness(tx, altered)
    with pytest.raises(ValueError, match="not authorized"):
        check_wallet_witness(tx, replace(w, signature=ML_DSA_65.sign(bob.sk, tx.authorization_message())))


def test_authorization_binds_ordered_envelopes_and_commitments(payment):
    tx, w = payment
    with pytest.raises(ValueError, match="not authorized"):
        check_wallet_witness(replace(tx, encrypted_note_hashes=ENVELOPES[::-1]), w)
    with pytest.raises(ValueError, match="ordered commitments"):
        check_wallet_witness(replace(tx, outputs=tx.outputs[::-1]), w)
    with pytest.raises(ValueError, match="identical output"):
        replace(tx, outputs=(tx.outputs[0], tx.outputs[0])).authorization_message()


@pytest.mark.parametrize(("values", "fee"), [((6, 5), 0), ((6, 4), 1), ((MAX_U64, 11), 0)])
def test_conservation_including_uint64_wraparound(payment, wallets, values, fee):
    _, w = payment
    outputs = tuple(replace(n, value=v) for n, v in zip(w.outputs, values))
    tx, altered = build_payment(wallets[0], [w.input_note], 0, outputs, fee)
    with pytest.raises(ValueError, match="conservation"):
        check_wallet_witness(tx, altered)


@pytest.mark.parametrize("invalid", [-1, MAX_U64 + 1, True])
def test_amount_and_fee_require_uint64(payment, invalid):
    tx, w = payment
    with pytest.raises(ValueError, match="uint64"):
        replace(w.input_note, value=invalid).commitment(SCOPE)
    with pytest.raises(ValueError, match="uint64"):
        replace(tx, fee=invalid).authorization_message()


def test_padded_output_and_full_value_payment(payment, wallets):
    _, w = payment
    outputs = (replace(w.outputs[0], value=10), replace(w.outputs[1], value=0))
    tx, altered = build_payment(wallets[0], [w.input_note], 0, outputs, 0)
    check_wallet_witness(tx, altered)


# ---------------------------------------------------------------------------
# Tier-3 v2 journals: one public statement, three kinds (SPEC-v2.md).
# ---------------------------------------------------------------------------

from specs.shielded_pool.payment_model import (  # noqa: E402  (v2 section)
    KIND_DEPOSIT, PUBLIC_LEN_V2, authorization_message_v2, check_public_context_v2,
    check_wallet_witness_v2, decode_payment_v2, encode_payment_v2,
)
from specs.shielded_pool.proof_fixture import v2_fixtures  # noqa: E402


V2_CASES = ("deposit", "transfer", "exit", "exit-full")


def patch(blob: bytes, offset: int, value: bytes) -> bytes:
    edited = bytearray(blob)
    edited[offset:offset + len(value)] = value
    return bytes(edited)


@pytest.fixture(scope="module")
def v2():
    return v2_fixtures()


@pytest.mark.parametrize("name", V2_CASES)
def test_v2_journal_roundtrip(v2, name):
    public, witness = v2[name]
    assert len(public) == PUBLIC_LEN_V2
    tx = decode_payment_v2(public)
    assert tx.encode() == public
    assert tx.authorization_message() == authorization_message_v2(public)
    assert tx.fee == 1


def test_v2_kinds_and_economics(v2):
    deposit = decode_payment_v2(v2["deposit"][0])
    assert deposit.kind == KIND_DEPOSIT and deposit.deposit_total == 12
    assert deposit.anchor == bytes(32) == deposit.nullifier == deposit.exit_dest
    transfer = decode_payment_v2(v2["transfer"][0])
    assert transfer.kind == 0 and transfer.exit_dest == bytes(32)
    assert transfer.exit_amount == transfer.deposit_total == 0
    exit_, exit_full = (decode_payment_v2(v2[n][0]) for n in ("exit", "exit-full"))
    assert exit_.kind == exit_full.kind == 1
    assert (exit_.exit_amount, exit_full.exit_amount) == (6, 9)
    assert exit_.outputs[1] == exit_.envelope_hashes[1] == bytes(32)
    assert exit_full.outputs[0] != bytes(32)  # padded change keeps a real slot


@pytest.mark.parametrize("name", V2_CASES)
def test_v2_wallet_and_public_checks_pass(v2, name):
    public, witness = v2[name]
    check_wallet_witness_v2(public, witness)
    tx = decode_payment_v2(public)
    anchors = set() if tx.kind == KIND_DEPOSIT else {tx.anchor}
    check_public_context_v2(public, SCOPE, anchors, set())


def test_v2_deposit_notes_must_equal_deposit_total(v2, wallets):
    # 13 VC transparent in: 12 VC as notes 7+5 plus a 1 VC fee outside the pool.
    # The real inflation attack opens the journal honestly but sums notes to 13.
    alice, _, _ = wallets
    public, witness = v2["deposit"]
    inflated = Note(alice.owner, 6, digest(b"test-r", b"deposit-v2-1"))
    attack = patch(public, 164, inflated.commitment(SCOPE))
    attack_w = patch(witness, 104, (6).to_bytes(8, "little"))
    with pytest.raises(ValueError, match="deposit total"):
        check_wallet_witness_v2(attack, attack_w)
    with pytest.raises(ValueError, match="deposit total"):
        check_wallet_witness_v2(patch(public, 268, (13).to_bytes(8, "little")), witness)
    with pytest.raises(ValueError, match="empty deposit"):
        check_wallet_witness_v2(patch(public, 268, bytes(8)), witness)


@pytest.mark.parametrize("name", V2_CASES)
def test_v2_authorization_covers_the_whole_journal(v2, name):
    public, witness = v2[name]
    signature_offset = 2160 if name == "deposit" else 3260
    # Unsigned fee edits: deposit fails only on the signature (the predicate
    # leaves the fee free), spend kinds trip the balance before it.
    with pytest.raises(ValueError):
        check_wallet_witness_v2(patch(public, 276, (2).to_bytes(8, "little")), witness)
    with pytest.raises(ValueError, match="not authorized"):
        check_wallet_witness_v2(public, patch(witness, signature_offset,
                                              bytes([witness[signature_offset] ^ 1])))


def test_v2_deposit_signature_is_the_fee_guard(v2):
    public, witness = v2["deposit"]
    with pytest.raises(ValueError, match="not authorized"):
        check_wallet_witness_v2(patch(public, 276, (2).to_bytes(8, "little")), witness)


def test_v2_exit_rules(v2):
    public, witness = v2["exit"]
    with pytest.raises(ValueError, match="real note"):  # zeroed change envelope
        check_wallet_witness_v2(patch(public, 132, bytes(32)), witness)
    with pytest.raises(ValueError, match="no second output"):
        check_wallet_witness_v2(patch(public, 164, bytes([1]) * 32), witness)
    with pytest.raises(ValueError, match="balance"):
        check_wallet_witness_v2(patch(public, 260, (7).to_bytes(8, "little")), witness)
    with pytest.raises(ValueError, match="amount are required"):
        check_wallet_witness_v2(patch(public, 260, bytes(8)), witness)


def test_v2_transfer_and_membership_rules(v2, wallets):
    public, witness = v2["transfer"]
    with pytest.raises(ValueError, match="transparent fields"):
        check_wallet_witness_v2(patch(public, 268, (1).to_bytes(8, "little")), witness)
    with pytest.raises(ValueError, match="membership"):
        check_wallet_witness_v2(public, patch(witness, 2088, bytes(4)))
    with pytest.raises(ValueError, match="incorrect owner"):
        check_wallet_witness_v2(public, patch(witness, 72, wallets[1].vk))
    with pytest.raises(ValueError, match="duplicate output"):
        check_wallet_witness_v2(patch(public, 164, public[100:132]), witness)
    for bad_public, bad_witness in ((public[:-1], witness), (public + b"\0", witness),
                                    (public, witness[:-1]), (public, witness + b"\0")):
        with pytest.raises(ValueError):
            check_wallet_witness_v2(bad_public, bad_witness)


def test_v2_public_context_rules(v2):
    public, _ = v2["transfer"]
    tx = decode_payment_v2(public)
    check_public_context_v2(public, SCOPE, {tx.anchor}, set())
    with pytest.raises(ValueError, match="wrong pool"):
        check_public_context_v2(public, bytes(32), {tx.anchor}, set())
    with pytest.raises(ValueError, match="unrecognized root"):
        check_public_context_v2(public, SCOPE, set(), set())
    with pytest.raises(ValueError, match="consumed note"):
        check_public_context_v2(public, SCOPE, {tx.anchor}, {tx.nullifier})
    deposit, _ = v2["deposit"]
    check_public_context_v2(deposit, SCOPE, set(), set())
    with pytest.raises(ValueError, match="deposit carries spend fields"):
        check_public_context_v2(patch(deposit, 36, bytes([1]) * 32), SCOPE, set(), set())
    with pytest.raises(ValueError, match="not a v2 payment"):
        check_public_context_v2(patch(deposit, 0, bytes([1])), SCOPE, set(), set())


def test_v2_encode_payment_rejects_bad_kind():
    with pytest.raises(ValueError, match="payment kind"):
        encode_payment_v2(3, bytes(32), bytes(32), bytes(32), bytes(32), bytes(32),
                          bytes(32), bytes(32))
