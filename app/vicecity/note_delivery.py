"""Closed-pool note delivery for VC — ML-KEM-768 + AES-256-GCM envelopes.

Implements specs/shielded_pool/delivery.md: every note output carries one
fixed-size encrypted envelope. The publication itself contains no recipient
address, public key, key hash or view marker — a wallet trial-opens both
envelopes locally with its decapsulation key. Only the note commitment (a
hash) appears in the public payment, and both envelopes have the same length,
so an observer cannot tell which output belongs to which participant.

Byte layouts (all fixed-size, no encoding ambiguity):
    envelope = ML-KEM-768 ciphertext(1088) || nonce(12) || AES-256-GCM(40+16)
             = 1156 bytes;  plaintext = value(u64 LE) || randomness(32)
    .vcparcel = "VCP1"(4) || payment(232) || envelope0(1156) || envelope1(1156)
              = 2548 bytes
    vcp1 address = "vcp1" + base64url(scope(32) || vk(1952)
                 || nullifier_key_hash(32) || delivery_pk(1184) || checksum(4))

The domain digest mirrors payment_model.digest (specs/shielded_pool); the
equivalence is pinned by specs/shielded_pool/test_note_delivery.py so the two
implementations cannot drift apart.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from typing import NamedTuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from mlkem import DecapsKey, EncapsKey, ML_KEM, ParameterSet

_KEM = ML_KEM(ParameterSet.ML_KEM_768)

MLKEM768_CT = 1088
MLKEM768_EC = 1184
MLKEM768_DK = 2400
GCM_NONCE = 12
GCM_TAG = 16
ENVELOPE_SIZE = MLKEM768_CT + GCM_NONCE + 8 + 32 + GCM_TAG  # 1156
PAYMENT_SIZE = 232
PARCEL_MAGIC = b"VCP1"
PARCEL_SIZE = len(PARCEL_MAGIC) + PAYMENT_SIZE + 2 * ENVELOPE_SIZE  # 2548
ADDRESS_PREFIX = "vcp1"
MAX_U64 = (1 << 64) - 1

# Offsets inside the 232-byte public payment record (README, RISC Zero layout):
# scope, anchor, nullifier, output0, envelope_hash0, output1, envelope_hash1,
# fee(u64 LE). Outputs sit at 96 and 160 — a 64-byte stride.
P_SCOPE, P_OUT0, P_ENVELOPE_HASH0 = 0, 96, 128
OUTPUT_STRIDE = 64
_ENVELOPE_OFFSET = len(PARCEL_MAGIC) + PAYMENT_SIZE


def digest(tag: bytes, *fields: bytes) -> bytes:
    """Tagged, length-prefixed BLAKE2b-256 with the VC pool domain prefix.

    Kept byte-identical to specs/shielded_pool/payment_model.digest.
    """
    h = hashlib.blake2b(digest_size=32)
    h.update(b"VC/pool-research/1\0")
    for item in (tag, *fields):
        h.update(len(item).to_bytes(4, "little"))
        h.update(item)
    return h.digest()


# The experimental pool: genesis id 0..., pool id 1... — same value the proof
# fixture commits to (proof_fixture.SCOPE). Relays reject anything else.
EXPERIMENTAL_SCOPE = digest(b"scope", bytes(32), bytes([1]) * 32)


def _word(value: bytes) -> bytes:
    if not isinstance(value, bytes) or len(value) != 32:
        raise ValueError("expected a 32-byte field")
    return value


def _u64(value: int) -> bytes:
    if type(value) is not int or not 0 <= value <= MAX_U64:
        raise ValueError("amount outside uint64")
    return value.to_bytes(8, "little")


def note_commitment(scope: bytes, owner: bytes, value: int, randomness: bytes) -> bytes:
    return digest(b"note", _word(scope), _word(owner), _u64(value), _word(randomness))


def nullifier_key_hash(nullifier_key: bytes) -> bytes:
    return digest(b"nk", _word(nullifier_key))


def delivery_key_hash(delivery_pk: bytes) -> bytes:
    return digest(b"dk", delivery_pk)


def owner_id_from_hashes(scope: bytes, vk: bytes, nk_hash: bytes, dk_hash: bytes) -> bytes:
    if len(vk) != 1952:  # ML-DSA-65 public key per FIPS 204.
        raise ValueError("invalid spending verification key length")
    return digest(b"owner", _word(scope), vk, _word(nk_hash), _word(dk_hash))


def owner_id(scope: bytes, vk: bytes, nullifier_key: bytes, delivery_pk: bytes) -> bytes:
    return owner_id_from_hashes(scope, vk, nullifier_key_hash(nullifier_key),
                                delivery_key_hash(delivery_pk))


# ---------------------------------------------------------------- keys

def derive_nullifier_key(signing_sk: bytes) -> bytes:
    """Purpose-separated nullifier secret derived from the ML-DSA-65 key."""
    return hkdf_sha256(signing_sk, salt=b"VC/delivery/1\0",
                       info=b"vc-nullifier-key", length=32)


def generate_delivery_keys() -> tuple[bytes, bytes]:
    """Fresh ML-KEM-768 pair for note delivery: (public 1184, private 2400)."""
    encapsulation, decapsulation = _KEM.key_gen()
    return encapsulation.to_bytes(), decapsulation.to_bytes()


def ensure_delivery_keys(wallet: dict) -> bool:
    """Add a delivery keypair to the wallet dict if absent; True when created.

    The caller persists the wallet (wallet_core.save_wallet). The keypair is
    random once and stored — the backup file then contains all three secrets
    (signing sk, derived nullifier key, delivery dk) needed to rescan.
    """
    if wallet.get("delivery_pk_hex") and wallet.get("delivery_sk_hex"):
        return False
    ek, dk = generate_delivery_keys()
    wallet["delivery_pk_hex"] = ek.hex()
    wallet["delivery_sk_hex"] = dk.hex()
    return True


# ---------------------------------------------------------------- address

def encode_shielded_address(scope: bytes, vk: bytes, nk_hash: bytes, delivery_pk: bytes) -> str:
    if len(vk) != 1952 or len(delivery_pk) != MLKEM768_EC:
        raise ValueError("wrong key length for a shielded address")
    payload = _word(scope) + vk + _word(nk_hash) + delivery_pk
    checksum = hashlib.blake2b(b"VC/address-check\0" + payload, digest_size=4).digest()
    body = base64.urlsafe_b64encode(payload + checksum).decode("ascii").rstrip("=")
    return ADDRESS_PREFIX + body


def decode_shielded_address(text: str, expected_scope: bytes | None = None):
    """Return (scope, vk, nk_hash, delivery_pk) or raise ValueError."""
    if not isinstance(text, str) or not text.startswith(ADDRESS_PREFIX):
        raise ValueError("адрес закрытого кошелька должен начинаться с vcp1")
    body = text[len(ADDRESS_PREFIX):]
    if "=" in body:
        raise ValueError("канонический base64url не содержит заполнения")
    try:
        raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars="-_", validate=True)
    except Exception as error:  # binascii and friends: one rejection type
        raise ValueError("адрес повреждён: некорректный base64url") from error
    if len(raw) != 32 + 1952 + 32 + MLKEM768_EC + 4:
        raise ValueError("неверная длина адреса")
    payload, checksum = raw[:-4], raw[-4:]
    if not hmac.compare_digest(
            hashlib.blake2b(b"VC/address-check\0" + payload, digest_size=4).digest(),
            checksum):
        raise ValueError("контрольная сумма адреса не совпадает")
    scope, vk = payload[:32], payload[32:32 + 1952]
    nk_hash, delivery_pk = payload[1984:2016], payload[2016:2016 + MLKEM768_EC]
    if expected_scope is not None and not hmac.compare_digest(scope, expected_scope):
        raise ValueError("адрес относится к другой сети")
    return scope, vk, nk_hash, delivery_pk


# ---------------------------------------------------------------- envelopes

def hkdf_sha256(secret: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt, secret, hashlib.sha256).digest()
    output, block, counter = b"", b"", 1
    while len(output) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        output += block
        counter += 1
    return output[:length]


def envelope_context(scope: bytes, index: int, commitment: bytes) -> bytes:
    """AAD binding: pool scope, output slot inside the payment, note record."""
    if index not in (0, 1):
        raise ValueError("payment carries exactly two output envelopes")
    return digest(b"envelope-aad", _word(scope), bytes([index]), _word(commitment))


def encrypt_envelope(delivery_pk: bytes, scope: bytes, index: int,
                     owner: bytes, value: int, randomness: bytes) -> tuple[bytes, bytes]:
    """Seal (value, randomness) to a delivery key. Returns (envelope, commitment)."""
    _word(scope)
    if len(delivery_pk) != MLKEM768_EC:
        raise ValueError("wrong delivery public key length")
    _u64(value)
    _word(randomness)
    commitment = note_commitment(scope, owner, value, randomness)
    shared_secret, encapsulated = _KEM.encaps(EncapsKey.from_bytes(delivery_pk))
    nonce = secrets.token_bytes(GCM_NONCE)
    context = envelope_context(scope, index, commitment)
    body = AESGCM(hkdf_sha256(shared_secret, nonce, context)).encrypt(
        nonce, _u64(value) + randomness, context)
    envelope = encapsulated + nonce + body
    if len(envelope) != ENVELOPE_SIZE:
        raise AssertionError("envelope size drifted")
    return envelope, commitment


def seal_note_for_address(address: str, scope: bytes, index: int,
                          value: int, randomness: bytes) -> tuple[bytes, bytes]:
    """Encrypt a note for a recipient's vcp1 address. Returns (envelope, commitment)."""
    recipient_scope, vk, nk_hash, delivery_pk = decode_shielded_address(address, scope)
    owner = owner_id_from_hashes(recipient_scope, vk, nk_hash, delivery_key_hash(delivery_pk))
    return encrypt_envelope(delivery_pk, scope, index, owner, value, randomness)


def _decrypt_envelope(delivery_sk: bytes, scope: bytes, index: int,
                      commitment: bytes, envelope: bytes) -> tuple[int, bytes] | None:
    if len(envelope) != ENVELOPE_SIZE:
        return None
    try:
        shared_secret = _KEM.decaps(DecapsKey.from_bytes(delivery_sk),
                                    envelope[:MLKEM768_CT])
        nonce = envelope[MLKEM768_CT:MLKEM768_CT + GCM_NONCE]
        context = envelope_context(scope, index, commitment)
        plain = AESGCM(hkdf_sha256(shared_secret, nonce, context)).decrypt(
            nonce, envelope[MLKEM768_CT + GCM_NONCE:], context)
    except (InvalidTag, ValueError, TypeError):
        return None
    return int.from_bytes(plain[:8], "little"), plain[8:]


def open_envelope(delivery_sk: bytes, scope: bytes, index: int, commitment: bytes,
                  owner: bytes, envelope: bytes) -> tuple[int, bytes] | None:
    """Trial-decrypt one envelope for this wallet; None when it is not ours.

    A wrong decapsulation key yields an unrelated ML-KEM shared secret
    (implicit rejection), so the AEAD tag fails; the commitment recomputation
    guards against a tag collision on someone else's note.
    """
    opened = _decrypt_envelope(delivery_sk, scope, index, commitment, envelope)
    if opened is None:
        return None
    value, randomness = opened
    if not hmac.compare_digest(note_commitment(scope, owner, value, randomness),
                               commitment):
        return None
    return value, randomness


# ---------------- opaque commitments (Tier 2 note openings, 1156-byte fit)

def seal_opaque(delivery_pk: bytes, scope: bytes, index: int, commitment: bytes,
                value: int, randomness: bytes) -> bytes:
    """Seal (value, randomness) bound to an arbitrary commitment.

    Used for live Tier 2 notes whose opening spans rho+r (64 bytes) while the
    envelope carries 32: the sender derives r from rho (see transfers.py), so
    the recipient reconstructs the full opening from one 32-byte secret. The
    commitment slot itself binds ciphertext to payment; ownership is proven
    on-chain by the spend signature, not recomputed here.
    """
    _word(scope)
    if len(delivery_pk) != MLKEM768_EC:
        raise ValueError("wrong delivery public key length")
    _u64(value)
    _word(randomness)
    _word(commitment)
    shared_secret, encapsulated = _KEM.encaps(EncapsKey.from_bytes(delivery_pk))
    nonce = secrets.token_bytes(GCM_NONCE)
    context = envelope_context(scope, index, commitment)
    body = AESGCM(hkdf_sha256(shared_secret, nonce, context)).encrypt(
        nonce, _u64(value) + randomness, context)
    envelope = encapsulated + nonce + body
    if len(envelope) != ENVELOPE_SIZE:
        raise AssertionError("envelope size drifted")
    return envelope


def open_opaque(delivery_sk: bytes, scope: bytes, index: int, commitment: bytes,
                envelope: bytes) -> tuple[int, bytes] | None:
    return _decrypt_envelope(delivery_sk, scope, index, commitment, envelope)


# ---------------------------------------------------------------- parcels

def envelope_hash(envelope: bytes) -> bytes:
    return digest(b"envelope", envelope)


def build_parcel(payment: bytes, envelopes: tuple[bytes, bytes]) -> bytes:
    if len(payment) != PAYMENT_SIZE:
        raise ValueError("payment must be 232 bytes")
    if len(envelopes) != 2 or any(len(e) != ENVELOPE_SIZE for e in envelopes):
        raise ValueError("a parcel carries two full-size envelopes")
    return PARCEL_MAGIC + payment + envelopes[0] + envelopes[1]


def parse_parcel(raw: bytes) -> tuple[bytes, tuple[bytes, bytes]]:
    """Return (payment, (envelope0, envelope1)); enforce length, magic, hashes.

    The ciphertext hashes inside the signed payment must match the attached
    envelopes byte-for-byte, so a relay cannot swap or mangle a delivery.
    """
    if not isinstance(raw, bytes):
        raise ValueError("parcel must be raw bytes")
    if len(raw) != PARCEL_SIZE:
        raise ValueError("parcel must be exactly 2548 bytes")
    if raw[:4] != PARCEL_MAGIC:
        raise ValueError("unknown parcel format")
    payment = raw[4:4 + PAYMENT_SIZE]
    envelopes = (raw[_ENVELOPE_OFFSET:_ENVELOPE_OFFSET + ENVELOPE_SIZE],
                 raw[_ENVELOPE_OFFSET + ENVELOPE_SIZE:])
    for offset, envelope in ((P_ENVELOPE_HASH0, envelopes[0]),
                             (P_ENVELOPE_HASH0 + OUTPUT_STRIDE, envelopes[1])):
        if not hmac.compare_digest(payment[offset:offset + 32], envelope_hash(envelope)):
            raise ValueError("шифротекст не привязан к платежу")
    return payment, envelopes


# ---------------------------------------------------------------- receiving

class Opening(NamedTuple):
    index: int        # output slot inside the payment (0 or 1)
    value: int
    randomness: bytes
    commitment: bytes  # the note commitment this envelope opened to


class DeliveryWallet:
    """The three delivery credentials of one wallet (never shared publicly)."""

    def __init__(self, vk: bytes, nullifier_key: bytes, delivery_pk: bytes,
                 delivery_sk: bytes):
        if len(vk) != 1952 or len(nullifier_key) != 32:
            raise ValueError("invalid delivery wallet credentials")
        if len(delivery_pk) != MLKEM768_EC or len(delivery_sk) != MLKEM768_DK:
            raise ValueError("invalid ML-KEM key lengths")
        self.vk = vk
        self.nullifier_key = nullifier_key
        self.delivery_pk = delivery_pk
        self.delivery_sk = delivery_sk

    @classmethod
    def from_wallet(cls, wallet: dict) -> "DeliveryWallet":
        vk = bytes.fromhex(wallet["vk_hex"])
        delivery_pk = bytes.fromhex(wallet["delivery_pk_hex"])
        delivery_sk = bytes.fromhex(wallet["delivery_sk_hex"])
        nullifier_key = derive_nullifier_key(bytes.fromhex(wallet["sk_hex"]))
        return cls(vk, nullifier_key, delivery_pk, delivery_sk)

    @classmethod
    def from_runtime(cls, wallet: dict) -> "DeliveryWallet":
        """Runtime wallet dict (vk/sk as bytes, delivery keys as hex)."""
        delivery_pk = bytes.fromhex(wallet["delivery_pk_hex"])
        delivery_sk = bytes.fromhex(wallet["delivery_sk_hex"])
        nullifier_key = derive_nullifier_key(wallet["sk"])
        return cls(wallet["vk"], nullifier_key, delivery_pk, delivery_sk)

    def owner(self, scope: bytes) -> bytes:
        return owner_id(scope, self.vk, self.nullifier_key, self.delivery_pk)

    def address(self, scope: bytes = EXPERIMENTAL_SCOPE) -> str:
        return encode_shielded_address(scope, self.vk, nullifier_key_hash(self.nullifier_key),
                                       self.delivery_pk)


def receive_parcel(wallet_delivery: DeliveryWallet, raw: bytes) -> list[Opening]:
    """Trial-open both envelopes of a parcel for this wallet; [] when none match."""
    payment, envelopes = parse_parcel(raw)
    scope = payment[P_SCOPE:P_SCOPE + 32]
    owner = wallet_delivery.owner(scope)
    openings = []
    for index, envelope in enumerate(envelopes):
        commitment = payment[P_OUT0 + OUTPUT_STRIDE * index:
                             P_OUT0 + OUTPUT_STRIDE * index + 32]
        opened = open_envelope(wallet_delivery.delivery_sk, scope, index,
                               commitment, owner, envelope)
        if opened is not None:
            openings.append(Opening(index, opened[0], opened[1], commitment))
    return openings


class OpaqueOpening(NamedTuple):
    index: int
    value: int
    randomness: bytes
    commitment: bytes  # opaque slot value the envelope was bound to


def receive_opaque_parcel(wallet_delivery: DeliveryWallet,
                          raw: bytes) -> list[OpaqueOpening]:
    """Like receive_parcel but for opaque-commitment parcels (Tier 2 notes):
    authenticity comes from the AEAD tag; the caller validates the commitment
    format (a live vice-note commit must recompute from the opening)."""
    payment, envelopes = parse_parcel(raw)
    scope = payment[P_SCOPE:P_SCOPE + 32]
    openings = []
    for index, envelope in enumerate(envelopes):
        commitment = payment[P_OUT0 + OUTPUT_STRIDE * index:
                             P_OUT0 + OUTPUT_STRIDE * index + 32]
        opened = open_opaque(wallet_delivery.delivery_sk, scope, index,
                             commitment, envelope)
        if opened is not None:
            openings.append(OpaqueOpening(index, opened[0], opened[1], commitment))
    return openings
    """Trial-open both envelopes of a parcel for this wallet; [] when none match."""
    payment, envelopes = parse_parcel(raw)
    scope = payment[P_SCOPE:P_SCOPE + 32]
    owner = wallet_delivery.owner(scope)
    openings = []
    for index, envelope in enumerate(envelopes):
        commitment = payment[P_OUT0 + OUTPUT_STRIDE * index:
                             P_OUT0 + OUTPUT_STRIDE * index + 32]
        opened = open_envelope(wallet_delivery.delivery_sk, scope, index,
                               commitment, owner, envelope)
        if opened is not None:
            openings.append(Opening(index, opened[0], opened[1], commitment))
    return openings
