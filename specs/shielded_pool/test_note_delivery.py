"""Acceptance tests for closed-pool note delivery (specs/shielded_pool/delivery.md).

Covers the acceptance list: two independently restored wallets receive their
own outputs, a stranger gets nothing, and damage, reordering, commitment
substitution, cross-scope and bad-address rejections all fail closed. Also
pins note_delivery's hash identities against payment_model and proof_fixture
so the app package and the spec package can never drift apart. Run from the
repo root:

    python -m pytest -q specs/shielded_pool/test_note_delivery.py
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
from specs.shielded_pool import payment_model as pm  # noqa: E402
from specs.shielded_pool import proof_fixture as pf  # noqa: E402

SCOPE = nd.EXPERIMENTAL_SCOPE


def make_wallet(tag: bytes) -> tuple[dict, "nd.DeliveryWallet"]:
    vk, sk = ML_DSA_65.key_derive(pm.digest(b"delivery-test-sign", tag))
    wallet = {"vk_hex": vk.hex(), "sk_hex": sk.hex()}
    assert nd.ensure_delivery_keys(wallet)
    assert not nd.ensure_delivery_keys(wallet)  # stable across calls
    return wallet, nd.DeliveryWallet.from_wallet(wallet)


@pytest.fixture(scope="module")
def wallets():
    return {name: make_wallet(name) for name in (b"Alice", b"Bob", b"Carol")}


def build_parcel(sender, recipient, recipient_value, change_value):
    """A payment funding two sealed outputs: slot 0 for the recipient,
    slot 1 as the sender's own change, mirroring the README layout."""
    r0, r1 = secrets.token_bytes(32), secrets.token_bytes(32)
    env0, cm0 = nd.seal_note_for_address(recipient.address(SCOPE), SCOPE, 0,
                                         recipient_value, r0)
    env1, cm1 = nd.encrypt_envelope(sender.delivery_pk, SCOPE, 1,
                                    sender.owner(SCOPE), change_value, r1)
    payment = bytearray(232)
    payment[0:32] = SCOPE
    payment[96:128] = cm0
    payment[128:160] = nd.envelope_hash(env0)
    payment[160:192] = cm1
    payment[192:224] = nd.envelope_hash(env1)
    return nd.build_parcel(bytes(payment), (env0, env1)), (r0, r1)


# ------------------------------------------------------------ hash identity

def test_digest_matches_payment_model():
    for i in range(5):
        tag = bytes([i]) * 3
        fields = tuple(bytes([i * 7 + j]) * (j * 5 + 1) for j in range(4))
        assert nd.digest(tag, *fields) == pm.digest(tag, *fields)


def test_owner_and_note_record_match_payment_model(wallets):
    _, alice = wallets[b"Alice"]
    owner = nd.owner_id(SCOPE, alice.vk, alice.nullifier_key, alice.delivery_pk)
    assert owner == pm.owner_id(SCOPE, alice.vk,
                                pm.digest(b"nk", alice.nullifier_key),
                                nd.delivery_key_hash(alice.delivery_pk))
    note = pm.Note(owner, 6, bytes(range(32)))
    assert note.commitment(SCOPE) == nd.note_commitment(SCOPE, owner, 6, bytes(range(32)))


def test_scope_is_the_experiment_fixture_scope():
    assert SCOPE == pf.SCOPE


# ------------------------------------------------------------ sizes and keys

def test_fixed_sizes():
    ek, dk = nd.generate_delivery_keys()
    assert len(ek) == 1184 and len(dk) == 2400
    assert nd.ENVELOPE_SIZE == 1156 and nd.PARCEL_SIZE == 2548


def test_nullifier_key_derivation_is_deterministic(wallets):
    wallet, derived = wallets[b"Alice"]
    again = nd.DeliveryWallet.from_wallet(wallet)
    assert again.owner(SCOPE) == derived.owner(SCOPE) == nd.DeliveryWallet(
        derived.vk, nd.derive_nullifier_key(bytes.fromhex(wallet["sk_hex"])),
        derived.delivery_pk, derived.delivery_sk).owner(SCOPE)


# ------------------------------------------------------------ address

def test_address_roundtrip(wallets):
    _, bob = wallets[b"Bob"]
    address = bob.address(SCOPE)
    assert address.startswith("vcp1")
    scope, vk, nk_hash, ek = nd.decode_shielded_address(address, SCOPE)
    assert (scope, vk, ek) == (SCOPE, bob.vk, bob.delivery_pk)
    assert nk_hash == nd.nullifier_key_hash(bob.nullifier_key)
    assert bob.owner(SCOPE) == nd.owner_id_from_hashes(scope, vk, nk_hash,
                                                       nd.delivery_key_hash(ek))


def test_address_rejections(wallets):
    _, bob = wallets[b"Bob"]
    address = bob.address(SCOPE)
    with pytest.raises(ValueError):
        nd.decode_shielded_address("bc1" + address[4:], SCOPE)          # wrong prefix
    with pytest.raises(ValueError):
        nd.decode_shielded_address(address[:-2], SCOPE)                 # truncated
    body = address[len("vcp1"):]
    flipped = ("A" if body[100] != "A" else "B")
    with pytest.raises(ValueError):
        nd.decode_shielded_address("vcp1" + body[:100] + flipped + body[101:],
                                   SCOPE)                               # checksum
    with pytest.raises(ValueError):
        nd.decode_shielded_address(address, pm.digest(b"scope", bytes(32), bytes(32)))


# ------------------------------------------------------------ envelopes

def test_envelope_roundtrip_and_stranger_rejection(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    _, carol = wallets[b"Carol"]
    randomness = secrets.token_bytes(32)
    envelope, cm = nd.seal_note_for_address(bob.address(SCOPE), SCOPE, 0, 6, randomness)
    assert len(envelope) == nd.ENVELOPE_SIZE
    assert nd.open_envelope(bob.delivery_sk, SCOPE, 0, cm, bob.owner(SCOPE),
                            envelope) == (6, randomness)
    assert nd.open_envelope(carol.delivery_sk, SCOPE, 0, cm, carol.owner(SCOPE),
                            envelope) is None
    assert nd.open_envelope(alice.delivery_sk, SCOPE, 0, cm, alice.owner(SCOPE),
                            envelope) is None
    # A sealed envelope must not open in the other output slot.
    assert nd.open_envelope(bob.delivery_sk, SCOPE, 1, cm, bob.owner(SCOPE),
                            envelope) is None


def test_envelope_binds_to_payment_identity(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    randomness = secrets.token_bytes(32)
    envelope, cm = nd.seal_note_for_address(bob.address(SCOPE), SCOPE, 0, 6, randomness)
    other_scope = pm.digest(b"scope", bytes(32), bytes([2]) * 32)
    assert nd.open_envelope(bob.delivery_sk, other_scope, 0, cm, bob.owner(other_scope),
                            envelope) is None
    forged = pm.Note(bob.owner(SCOPE), 7, randomness).commitment(SCOPE)
    assert nd.open_envelope(bob.delivery_sk, SCOPE, 0, forged, bob.owner(SCOPE),
                            envelope) is None


def test_envelope_is_randomized(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    randomness = secrets.token_bytes(32)
    first, cm = nd.seal_note_for_address(bob.address(SCOPE), SCOPE, 0, 6, randomness)
    second, cm_again = nd.seal_note_for_address(bob.address(SCOPE), SCOPE, 0, 6, randomness)
    assert cm == cm_again and first != second  # same note, indistinguishable ciphertexts


def test_opaque_envelopes_roundtrip():
    ek, dk = nd.generate_delivery_keys()
    other_ek, other_dk = nd.generate_delivery_keys()
    commitment = pm.digest(b"vice-note-standin", bytes(32))
    rho = secrets.token_bytes(32)
    envelope = nd.seal_opaque(ek, SCOPE, 0, commitment, 7, rho)
    assert len(envelope) == nd.ENVELOPE_SIZE
    assert nd.open_opaque(dk, SCOPE, 0, commitment, envelope) == (7, rho)
    assert nd.open_opaque(other_dk, SCOPE, 0, commitment, envelope) is None
    assert nd.open_opaque(dk, SCOPE, 0, pm.digest(b"other", bytes(32)),
                          envelope) is None


# ------------------------------------------------------------ parcels

def test_two_wallets_receive_their_own_notes(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    _, carol = wallets[b"Carol"]
    parcel, (r0, r1) = build_parcel(alice, bob, 6, 4)
    assert len(parcel) == nd.PARCEL_SIZE and parcel[:4] == b"VCP1"
    bob_notes = nd.receive_parcel(bob, parcel)
    alice_notes = nd.receive_parcel(alice, parcel)
    assert [(n.index, n.value, n.randomness) for n in bob_notes] == [(0, 6, r0)]
    assert [(n.index, n.value, n.randomness) for n in alice_notes] == [(1, 4, r1)]
    assert nd.receive_parcel(carol, parcel) == []


def test_parcel_parse_rejects_every_tampering(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    parcel, _ = build_parcel(alice, bob, 6, 4)

    damaged = bytearray(parcel)
    damaged[nd.PARCEL_SIZE - 1] ^= 0x01          # flip a ciphertext byte
    with pytest.raises(ValueError):
        nd.parse_parcel(bytes(damaged))
    with pytest.raises(ValueError):
        nd.parse_parcel(parcel[:-1])             # truncated
    with pytest.raises(ValueError):
        nd.parse_parcel(b"XXXX" + parcel[4:])    # foreign magic

    # Swap the envelope halves: each is well-formed but no longer matches its
    # hash slot inside the signed payment.
    swapped = parcel[:236] + parcel[236 + 1156:] + parcel[236:236 + 1156]
    with pytest.raises(ValueError):
        nd.parse_parcel(swapped)

    # A genuine parcel moved onto a different payment body fails the same way.
    other, _ = build_parcel(alice, bob, 5, 5)
    with pytest.raises(ValueError):
        nd.parse_parcel(parcel[:4] + other[4:236] + parcel[236:])


def test_parcels_are_scope_isolated(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    parcel, _ = build_parcel(alice, bob, 6, 4)
    foreign_scope = pm.digest(b"scope", bytes(32), bytes([9]) * 32)
    # A note sealed honestly for a foreign pool must not open in this one:
    # scope feeds owner_id and the AAD, so the commitment check fails.
    assert bob.owner(foreign_scope) != bob.owner(SCOPE)
    randomness = secrets.token_bytes(32)
    envelope, cm = nd.seal_note_for_address(bob.address(foreign_scope),
                                            foreign_scope, 0, 6, randomness)
    payment = bytearray(232)
    payment[0:32] = foreign_scope
    payment[96:128] = cm
    payment[128:160] = nd.envelope_hash(envelope)
    payment[160:192] = cm
    payment[192:224] = nd.envelope_hash(envelope)
    sealed_foreign = nd.build_parcel(bytes(payment), (envelope, envelope))
    assert nd.receive_parcel(bob, sealed_foreign) == [(0, 6, randomness, cm)]
    assert nd.receive_parcel(bob, parcel) != []
    # The same ciphertext reopened under the wrong scope opens nothing.
    assert nd.open_envelope(bob.delivery_sk, SCOPE, 0, cm, bob.owner(SCOPE),
                            envelope) is None


def test_relay_feed_rejects_foreign_scope_parcels(wallets):
    _, alice = wallets[b"Alice"]
    _, bob = wallets[b"Bob"]
    parcel, _ = build_parcel(alice, bob, 6, 4)
    foreign_scope = pm.digest(b"scope", bytes(32), bytes([9]) * 32)
    randomness = secrets.token_bytes(32)
    envelope, cm = nd.seal_note_for_address(bob.address(foreign_scope),
                                            foreign_scope, 0, 6, randomness)
    payment = bytearray(232)
    payment[0:32] = foreign_scope
    payment[96:128] = cm
    payment[128:160] = nd.envelope_hash(envelope)
    payment[160:192] = cm
    payment[192:224] = nd.envelope_hash(envelope)
    foreign_parcel = nd.build_parcel(bytes(payment), (envelope, envelope))
    sys.path.insert(0, str(ROOT / "app" / "vicecity"))
    import delivery_mailbox as mailbox
    mailbox._payment(parcel)  # accepted: experiment scope
    with pytest.raises(ValueError):
        mailbox._payment(foreign_parcel)  # rejected before trial decryption
