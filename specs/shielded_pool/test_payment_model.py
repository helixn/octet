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
