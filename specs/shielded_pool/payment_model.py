"""Local wallet-side predicate for a proposed VC shielded payment.

This function receives the private witness in cleartext. It measures neither
zero knowledge nor proof-system soundness. Never expose it as a node RPC.
"""
from dataclasses import dataclass
import hashlib
import hmac
import os

from dilithium_py.ml_dsa import ML_DSA_65


DEPTH = 32
MAX_U64 = (1 << 64) - 1


def digest(tag: bytes, *fields: bytes) -> bytes:
    h = hashlib.blake2b(digest_size=32)
    h.update(b"VC/pool-research/1\0")
    for item in (tag, *fields):
        h.update(len(item).to_bytes(4, "little"))
        h.update(item)
    return h.digest()


def word(value: bytes) -> bytes:
    if not isinstance(value, bytes) or len(value) != 32:
        raise ValueError("expected a 32-byte field")
    return value


def u64(value: int) -> bytes:
    if type(value) is not int or not 0 <= value <= MAX_U64:
        raise ValueError("amount outside uint64")
    return value.to_bytes(8, "little")


def owner_id(scope: bytes, vk: bytes, nullifier_key_hash: bytes, delivery_key_hash: bytes) -> bytes:
    if len(vk) != 1952:  # ML-DSA-65 encoding in FIPS 204.
        raise ValueError("invalid spending verification key length")
    return digest(b"owner", word(scope), vk, word(nullifier_key_hash), word(delivery_key_hash))


@dataclass(frozen=True, repr=False)
class Note:
    owner: bytes
    value: int
    randomness: bytes

    def commitment(self, scope: bytes) -> bytes:
        return digest(b"note", word(scope), word(self.owner), u64(self.value), word(self.randomness))


def path_root(scope: bytes, commitment: bytes, position: int, siblings: tuple[bytes, ...]) -> bytes:
    if len(siblings) != DEPTH or type(position) is not int or not 0 <= position < 1 << DEPTH:
        raise ValueError("invalid tree position or path length")
    node = digest(b"leaf", word(scope), word(commitment))
    for level, sibling in enumerate(siblings):
        left, right = (word(sibling), node) if position & (1 << level) else (node, word(sibling))
        node = digest(b"branch", scope, left, right)
    return node


def spend_tag(scope: bytes, nk: bytes, commitment: bytes, position: int) -> bytes:
    # The note creator knows its opening, but only the owner holds nk.
    message = digest(b"spend-tag", word(scope), word(commitment), u64(position))
    return hashlib.blake2b(message, key=word(nk), digest_size=32).digest()


@dataclass(frozen=True)
class Payment:
    scope: bytes
    anchor: bytes
    nullifier: bytes
    outputs: tuple[bytes, bytes]
    encrypted_note_hashes: tuple[bytes, bytes]
    fee: int

    def authorization_message(self) -> bytes:
        if len(self.outputs) != 2 or len(self.encrypted_note_hashes) != 2:
            raise ValueError("payment requires two outputs and two encrypted envelopes")
        if self.outputs[0] == self.outputs[1]:
            raise ValueError("identical output commitments")
        return digest(b"payment-intent", word(self.scope), word(self.anchor), word(self.nullifier),
                      word(self.outputs[0]), word(self.encrypted_note_hashes[0]),
                      word(self.outputs[1]), word(self.encrypted_note_hashes[1]), u64(self.fee))


@dataclass(frozen=True, repr=False)
class Witness:
    input_note: Note
    spending_vk: bytes
    nullifier_key: bytes
    delivery_key_hash: bytes
    position: int
    siblings: tuple[bytes, ...]
    outputs: tuple[Note, Note]
    signature: bytes


def check_public_context(tx: Payment, expected_scope: bytes, anchors: set[bytes],
                         spent: set[bytes]) -> None:
    """Public preconditions only. Consensus would also require a verified ZK proof."""
    tx.authorization_message()
    if tx.scope != expected_scope or tx.anchor not in anchors or tx.nullifier in spent:
        raise ValueError("wrong pool, unrecognized root or consumed note")


def check_wallet_witness(tx: Payment, w: Witness) -> None:
    """Executable target relation for one private input and two private outputs."""
    message = tx.authorization_message()
    owner = owner_id(tx.scope, w.spending_vk, digest(b"nk", word(w.nullifier_key)),
                     w.delivery_key_hash)
    if not hmac.compare_digest(w.input_note.owner, owner):
        raise ValueError("spending credentials do not match the input owner")
    cm = w.input_note.commitment(tx.scope)
    if not hmac.compare_digest(path_root(tx.scope, cm, w.position, w.siblings), tx.anchor):
        raise ValueError("input membership mismatch")
    if not hmac.compare_digest(spend_tag(tx.scope, w.nullifier_key, cm, w.position), tx.nullifier):
        raise ValueError("incorrect nullifier")
    if len(w.outputs) != 2 or tuple(n.commitment(tx.scope) for n in w.outputs) != tx.outputs:
        raise ValueError("output openings do not match the ordered commitments")
    # Each value has been range-checked by its encoding. Python sums over the
    # integers. A circuit must constrain carries rather than use field equality alone.
    if w.input_note.value != sum(n.value for n in w.outputs) + tx.fee:
        raise ValueError("value conservation failed")
    if not ML_DSA_65.verify(w.spending_vk, message, w.signature):
        raise ValueError("payment was not authorized")


# ---------------------------------------------------------------------------
# Tier-3 v2 journal: one 284-byte public statement for three payment kinds.
# Mirrors relation::check_v2 exactly; see SPEC-v2.md for the byte table.
# ---------------------------------------------------------------------------

VERSION_V2 = 2
KIND_TRANSFER = 0
KIND_EXIT = 1
KIND_DEPOSIT = 2
PUBLIC_LEN_V2 = 4 + 8 * 32 + 3 * 8
WITNESS_LEN_V2_DEPOSIT = 2 * (32 + 8 + 32) + 1952 + 32 + 32 + 3309  # 5469
MAX_U32 = (1 << 32) - 1


def authorization_message_v2(public: bytes) -> bytes:
    if not isinstance(public, bytes) or len(public) != PUBLIC_LEN_V2:
        raise ValueError("expected a 284-byte v2 journal")
    return digest(b"payment-intent-v2", public)


def encode_payment_v2(kind: int, scope: bytes, anchor: bytes, nullifier: bytes,
                      output0: bytes, envelope0: bytes, output1: bytes, envelope1: bytes,
                      exit_dest: bytes = bytes(32), exit_amount: int = 0,
                      deposit_total: int = 0, fee: int = 0) -> bytes:
    if type(kind) is not int or not 0 <= kind <= KIND_DEPOSIT:
        raise ValueError("unknown payment kind")
    return b"".join((bytes([VERSION_V2, kind, 0, 0]), word(scope), word(anchor),
                     word(nullifier), word(output0), word(envelope0), word(output1),
                     word(envelope1), word(exit_dest), u64(exit_amount),
                     u64(deposit_total), u64(fee)))


@dataclass(frozen=True, repr=False)
class PaymentV2:
    kind: int
    scope: bytes
    anchor: bytes
    nullifier: bytes
    outputs: tuple[bytes, bytes]
    envelope_hashes: tuple[bytes, bytes]
    exit_dest: bytes
    exit_amount: int
    deposit_total: int
    fee: int

    def encode(self) -> bytes:
        return encode_payment_v2(self.kind, self.scope, self.anchor, self.nullifier,
                                 self.outputs[0], self.envelope_hashes[0],
                                 self.outputs[1], self.envelope_hashes[1],
                                 self.exit_dest, self.exit_amount,
                                 self.deposit_total, self.fee)

    def authorization_message(self) -> bytes:
        return authorization_message_v2(self.encode())


def decode_payment_v2(blob: bytes) -> PaymentV2:
    if not isinstance(blob, bytes) or len(blob) != PUBLIC_LEN_V2:
        raise ValueError("expected a 284-byte v2 journal")
    word_at = lambda i: blob[4 + 32 * i: 4 + 32 * (i + 1)]
    number_at = lambda i: int.from_bytes(blob[260 + 8 * i: 268 + 8 * i], "little")
    return PaymentV2(blob[1], word_at(0), word_at(1), word_at(2),
                     (word_at(3), word_at(5)), (word_at(4), word_at(6)),
                     word_at(7), number_at(0), number_at(1), number_at(2))


def check_public_context_v2(public: bytes, expected_scope: bytes, anchors: set[bytes],
                            spent: set[bytes]) -> None:
    """Public preconditions only. Consensus would also require a verified ZK proof."""
    tx = decode_payment_v2(public)
    if public[0] != VERSION_V2:
        raise ValueError("not a v2 payment")
    if public[2:4] != b"\0\0":
        raise ValueError("reserved bytes must be zero")
    _check_journal_fields_v2(tx)
    if tx.scope != expected_scope:
        raise ValueError("wrong pool")
    if tx.kind == KIND_DEPOSIT:
        return  # Zero anchor and nullifier were enforced with the journal fields.
    if tx.anchor not in anchors:
        raise ValueError("unrecognized root")
    if tx.nullifier in spent:
        raise ValueError("consumed note")


def _check_journal_fields_v2(tx: PaymentV2) -> None:
    if tx.outputs[0] == tx.outputs[1] and tx.outputs[0] != bytes(32):
        raise ValueError("duplicate output commitments")
    if tx.kind == KIND_TRANSFER:
        if tx.exit_dest != bytes(32) or tx.exit_amount != 0 or tx.deposit_total != 0:
            raise ValueError("transfer carries transparent fields")
    elif tx.kind == KIND_EXIT:
        if tx.exit_dest == bytes(32) or tx.exit_amount == 0:
            raise ValueError("exit destination and amount are required")
        if tx.outputs[1] != bytes(32) or tx.envelope_hashes[1] != bytes(32):
            raise ValueError("exit has no second output")
        # The change note is out0 with a real envelope, even when zero-valued.
        if tx.outputs[0] == bytes(32) or tx.envelope_hashes[0] == bytes(32):
            raise ValueError("exit change slot must open a real note")
        if tx.deposit_total != 0:
            raise ValueError("exit carries a deposit amount")
    elif tx.kind == KIND_DEPOSIT:
        if (tx.anchor != bytes(32) or tx.nullifier != bytes(32)
                or tx.exit_dest != bytes(32) or tx.exit_amount != 0):
            raise ValueError("deposit carries spend fields")
        if tx.deposit_total == 0:
            raise ValueError("empty deposit")
    else:
        raise ValueError("unknown payment kind")


def _decode_note(blob: bytes, offset: int) -> Note:
    return Note(word(blob[offset:offset + 32]),
                int.from_bytes(blob[offset + 32:offset + 40], "little"),
                word(blob[offset + 40:offset + 72]))


def _require_field(value: bytes, size: int, name: str) -> bytes:
    if not isinstance(value, bytes) or len(value) != size:
        raise ValueError(f"invalid {name} length")
    return value


def build_witness_v2_spend(input_note: Note, spending_vk: bytes, nullifier_key: bytes,
                           delivery_key_hash: bytes, position: int,
                           siblings: tuple[bytes, ...], outputs: tuple[Note, Note],
                           signature: bytes) -> bytes:
    if type(position) is not int or not 0 <= position <= MAX_U32:
        raise ValueError("invalid tree position")
    if len(siblings) != DEPTH:
        raise ValueError("invalid tree position or path length")
    _require_field(spending_vk, 1952, "verification key")
    _require_field(nullifier_key, 32, "nullifier key")
    _require_field(delivery_key_hash, 32, "delivery key hash")
    _require_field(signature, 3309, "signature")
    return b"".join((encode_note_v2(input_note), spending_vk, nullifier_key,
                     delivery_key_hash, position.to_bytes(4, "little"), *siblings,
                     encode_note_v2(outputs[0]), encode_note_v2(outputs[1]), signature))


def build_witness_v2_deposit(note0: Note, note1: Note, spending_vk: bytes,
                             nullifier_key: bytes, delivery_key_hash: bytes,
                             signature: bytes) -> bytes:
    _require_field(spending_vk, 1952, "verification key")
    _require_field(nullifier_key, 32, "nullifier key")
    _require_field(delivery_key_hash, 32, "delivery key hash")
    _require_field(signature, 3309, "signature")
    return b"".join((encode_note_v2(note0), encode_note_v2(note1), spending_vk,
                     nullifier_key, delivery_key_hash, signature))


def encode_note_v2(note: Note) -> bytes:
    return note.owner + u64(note.value) + note.randomness


def check_wallet_witness_v2(public: bytes, witness: bytes) -> None:
    """Executable v2 relation for one journal; dispatch precedes witness parsing."""
    if not isinstance(public, bytes) or len(public) != PUBLIC_LEN_V2:
        raise ValueError("expected a 284-byte v2 journal")
    if public[0] != VERSION_V2:
        raise ValueError("not a v2 payment")
    if public[2:4] != b"\0\0":
        raise ValueError("reserved bytes must be zero")
    tx = decode_payment_v2(public)
    _check_journal_fields_v2(tx)
    message = authorization_message_v2(public)
    if tx.kind == KIND_DEPOSIT:
        _check_deposit_witness(tx, witness, message)
        return
    if len(witness) != 6569:
        raise ValueError("wrong witness length")
    input_note = _decode_note(witness, 0)
    spending_vk, nullifier_key = witness[72:2024], witness[2024:2056]
    delivery_hash = witness[2056:2088]
    position = int.from_bytes(witness[2088:2092], "little")
    siblings = tuple(witness[2092 + 32 * i: 2124 + 32 * i] for i in range(DEPTH))
    owner = owner_id(tx.scope, spending_vk, digest(b"nk", word(nullifier_key)), delivery_hash)
    if not hmac.compare_digest(input_note.owner, owner):
        raise ValueError("incorrect owner")
    cm = input_note.commitment(tx.scope)
    if not hmac.compare_digest(path_root(tx.scope, cm, position, siblings), tx.anchor):
        raise ValueError("incorrect membership path")
    if not hmac.compare_digest(spend_tag(tx.scope, nullifier_key, cm, position), tx.nullifier):
        raise ValueError("incorrect nullifier")
    first = _decode_note(witness, 3116)
    second = _decode_note(witness, 3188)
    if not hmac.compare_digest(first.commitment(tx.scope), tx.outputs[0]):
        raise ValueError("incorrect output openings")
    if tx.kind == KIND_TRANSFER and not hmac.compare_digest(second.commitment(tx.scope),
                                                            tx.outputs[1]):
        raise ValueError("incorrect output openings")
    # The exit slot behind out1 == 0^32 stays in the layout but is unconstrained.
    if tx.kind == KIND_TRANSFER:
        paid = first.value + second.value + tx.fee
    else:
        paid = first.value + tx.exit_amount + tx.fee
    if input_note.value != paid:
        raise ValueError("incorrect payment balance")
    if not ML_DSA_65.verify(spending_vk, message, witness[3260:6569]):
        raise ValueError("payment was not authorized")


def _check_deposit_witness(tx: PaymentV2, witness: bytes, message: bytes) -> None:
    if len(witness) != WITNESS_LEN_V2_DEPOSIT:
        raise ValueError("wrong witness length")
    first, second = _decode_note(witness, 0), _decode_note(witness, 72)
    spending_vk, nullifier_key = witness[144:2096], witness[2096:2128]
    delivery_hash = witness[2128:2160]
    owner = owner_id(tx.scope, spending_vk, digest(b"nk", word(nullifier_key)), delivery_hash)
    if not (hmac.compare_digest(first.owner, owner)
            and hmac.compare_digest(second.owner, owner)):
        raise ValueError("incorrect owner")
    if not (hmac.compare_digest(first.commitment(tx.scope), tx.outputs[0])
            and hmac.compare_digest(second.commitment(tx.scope), tx.outputs[1])):
        raise ValueError("incorrect output openings")
    # The fee rides in the journal but is paid from transparent inputs outside
    # the pool; note values must equal deposit_total exactly.
    if first.value + second.value != tx.deposit_total:
        raise ValueError("incorrect deposit total")
    if not ML_DSA_65.verify(spending_vk, message, witness[2160:5469]):
        raise ValueError("payment was not authorized")


# ---------------------------------------------------------------------------
# Tier-3 v3 journal: 348 bytes, three closed outputs with fixed roles and a
# closed 0.1% fee that travels as a pool note owned by POOL_FEE_OWNER.
# Mirrors relation::check_v3 exactly; see SPEC-v3.md for the byte table.
# ---------------------------------------------------------------------------

VERSION_V3 = 3
PUBLIC_LEN_V3 = 4 + 10 * 32 + 3 * 8  # 348
FEE_DIVISOR_V3 = 1000  # 10 bps, floor rounding; base < 1000 VC pays 0
SLOT_LEN_V3 = 40  # value(u64 LE) || rho(32); the role owner never rides in the slot
WITNESS_LEN_V3_TRANSFER = 144 + 1952 + 32 + 32 + 4 + 32 * DEPTH + 2 * SLOT_LEN_V3 + 3309  # 6577
WITNESS_LEN_V3_EXIT = 72 + 1952 + 32 + 32 + 4 + 32 * DEPTH + 2 * SLOT_LEN_V3 + 3309  # 6505
WITNESS_LEN_V3_DEPOSIT = 144 + SLOT_LEN_V3 + 1952 + 32 + 32 + 3309  # 5509

# Journal offsets (SPEC-v3.md).
V3_EXIT_AMOUNT_AT = 324
V3_DEPOSIT_TOTAL_AT = 332
V3_FEE_RESERVED_AT = 340

# The fee-owner digest constant the predicate embeds. Production guest builds
# inject the operator digest via VC_FEE_OWNER_DIGEST (64 hex chars); the
# default is the pinned CI fixture wallet "Fee" of proof_fixture, and
# test_payment_model_v3 pins it — a forgotten injection fails loudly.
DEFAULT_FEE_OWNER_DIGEST_V3 = bytes.fromhex(
    "595d21c0867ecd58d1c5666685aa66b074ebb0dcf6e402107eddf601ba1714cf")
_injected = os.environ.get("VC_FEE_OWNER_DIGEST", "").strip()
FEE_OWNER_DIGEST_V3 = (bytes.fromhex(_injected) if _injected
                       else DEFAULT_FEE_OWNER_DIGEST_V3)
if len(FEE_OWNER_DIGEST_V3) != 32:
    raise ValueError("VC_FEE_OWNER_DIGEST must be 64 hex characters")


def witness_len_v3(kind: int) -> int:
    if kind == KIND_TRANSFER:
        return WITNESS_LEN_V3_TRANSFER
    if kind == KIND_EXIT:
        return WITNESS_LEN_V3_EXIT
    if kind == KIND_DEPOSIT:
        return WITNESS_LEN_V3_DEPOSIT
    raise ValueError("unknown payment kind")


def authorization_message_v3(public: bytes) -> bytes:
    if not isinstance(public, bytes) or len(public) != PUBLIC_LEN_V3:
        raise ValueError("expected a 348-byte v3 journal")
    return digest(b"payment-intent-v3", public)


def encode_payment_v3(kind: int, scope: bytes, anchor: bytes, nullifier: bytes,
                      out0: bytes, envhash0: bytes, out1: bytes, envhash1: bytes,
                      out2: bytes, envhash2: bytes, exit_dest: bytes = bytes(32),
                      exit_amount: int = 0, deposit_total: int = 0) -> bytes:
    """348-byte v3 journal. fee_reserved is always written zero: v3 has no
    public fee at all, hostile journals carry it via byte patches in tests."""
    if type(kind) is not int or not 0 <= kind <= KIND_DEPOSIT:
        raise ValueError("unknown payment kind")
    return b"".join((bytes([VERSION_V3, kind, 0, 0]), word(scope), word(anchor),
                     word(nullifier), word(out0), word(envhash0), word(out1),
                     word(envhash1), word(out2), word(envhash2), word(exit_dest),
                     u64(exit_amount), u64(deposit_total), u64(0)))


@dataclass(frozen=True, repr=False)
class PaymentV3:
    kind: int
    scope: bytes
    anchor: bytes
    nullifier: bytes
    outputs: tuple  # (out0, out1, out2)
    envelope_hashes: tuple  # (envhash0, envhash1, envhash2)
    exit_dest: bytes
    exit_amount: int
    deposit_total: int
    fee_reserved: int

    def encode(self) -> bytes:
        return encode_payment_v3(self.kind, self.scope, self.anchor, self.nullifier,
                                 self.outputs[0], self.envelope_hashes[0],
                                 self.outputs[1], self.envelope_hashes[1],
                                 self.outputs[2], self.envelope_hashes[2],
                                 self.exit_dest, self.exit_amount,
                                 self.deposit_total)

    def authorization_message(self) -> bytes:
        return authorization_message_v3(self.encode())


def decode_payment_v3(blob: bytes) -> PaymentV3:
    if not isinstance(blob, bytes) or len(blob) != PUBLIC_LEN_V3:
        raise ValueError("expected a 348-byte v3 journal")
    word_at = lambda i: blob[4 + 32 * i: 4 + 32 * (i + 1)]
    number_at = lambda i: int.from_bytes(blob[324 + 8 * i: 332 + 8 * i], "little")
    return PaymentV3(blob[1], word_at(0), word_at(1), word_at(2),
                     (word_at(3), word_at(5), word_at(7)),
                     (word_at(4), word_at(6), word_at(8)),
                     word_at(9), number_at(0), number_at(1), number_at(2))


def _decode_slot(blob: bytes, offset: int) -> tuple:
    return int.from_bytes(blob[offset:offset + 8], "little"), word(blob[offset + 8:offset + 40])


def _check_journal_fields_v3(tx: PaymentV3) -> None:
    if tx.fee_reserved != 0:
        raise ValueError("public fee must stay zero in v3")
    zero = bytes(32)
    for out, envelope in zip(tx.outputs, tx.envelope_hashes):
        if (out == zero) != (envelope == zero):
            raise ValueError("output slot and envelope must be zeroed together")
    for i in range(3):
        for j in range(i + 1, 3):
            if tx.outputs[i] == tx.outputs[j] != zero:
                raise ValueError("duplicate output commitments")
    if tx.kind == KIND_TRANSFER:
        if tx.exit_dest != zero or tx.exit_amount != 0 or tx.deposit_total != 0:
            raise ValueError("transfer carries transparent fields")
        if tx.outputs[0] == zero or tx.envelope_hashes[0] == zero:
            raise ValueError("transfer requires a real recipient note")
    elif tx.kind == KIND_EXIT:
        if tx.exit_dest == zero or tx.exit_amount == 0:
            raise ValueError("exit destination and amount are required")
        if tx.outputs[0] != zero or tx.envelope_hashes[0] != zero:
            raise ValueError("exit has no external output")
        if tx.deposit_total != 0:
            raise ValueError("exit carries a deposit amount")
    elif tx.kind == KIND_DEPOSIT:
        if (tx.anchor != zero or tx.nullifier != zero or tx.exit_dest != zero
                or tx.exit_amount != 0):
            raise ValueError("deposit carries spend fields")
        if tx.deposit_total == 0:
            raise ValueError("empty deposit")
        if any(part == zero for part in tx.outputs[:2] + tx.envelope_hashes[:2]):
            raise ValueError("deposit requires two real user notes")
    else:
        raise ValueError("unknown payment kind")


def check_public_context_v3(public: bytes, expected_scope: bytes, anchors: set,
                            spent: set) -> None:
    """Public preconditions only. Consensus would also require a verified ZK proof."""
    if not isinstance(public, bytes) or len(public) != PUBLIC_LEN_V3:
        raise ValueError("expected a 348-byte v3 journal")
    if public[0] != VERSION_V3:
        raise ValueError("not a v3 payment")
    if public[2:4] != b"\0\0":
        raise ValueError("reserved bytes must be zero")
    tx = decode_payment_v3(public)
    _check_journal_fields_v3(tx)
    if tx.scope != expected_scope:
        raise ValueError("wrong pool")
    if tx.kind == KIND_DEPOSIT:
        return  # Zero anchor and nullifier were enforced with the journal fields.
    if tx.anchor not in anchors:
        raise ValueError("unrecognized root")
    if tx.nullifier in spent:
        raise ValueError("consumed note")


def _encode_slot(note: Note) -> bytes:
    return u64(note.value) + word(note.randomness)


def build_witness_v3_transfer(input_note: Note, spending_vk: bytes, nullifier_key: bytes,
                              delivery_key_hash: bytes, position: int,
                              siblings: tuple, out_note0: Note, change_note: Note,
                              fee_note: Note, signature: bytes) -> bytes:
    """6577-byte transfer witness: full out0, 40-byte change and fee slots."""
    if type(position) is not int or not 0 <= position <= MAX_U32:
        raise ValueError("invalid tree position")
    if len(siblings) != DEPTH:
        raise ValueError("invalid tree position or path length")
    _require_field(spending_vk, 1952, "verification key")
    _require_field(nullifier_key, 32, "nullifier key")
    _require_field(delivery_key_hash, 32, "delivery key hash")
    _require_field(signature, 3309, "signature")
    witness = b"".join((encode_note_v2(input_note), spending_vk, nullifier_key,
                        delivery_key_hash, position.to_bytes(4, "little"), *siblings,
                        encode_note_v2(out_note0), _encode_slot(change_note),
                        _encode_slot(fee_note), signature))
    if len(witness) != WITNESS_LEN_V3_TRANSFER:
        raise AssertionError("transfer witness must be 6577 bytes")
    return witness


def build_witness_v3_exit(input_note: Note, spending_vk: bytes, nullifier_key: bytes,
                          delivery_key_hash: bytes, position: int, siblings: tuple,
                          change_note: Note, fee_note: Note, signature: bytes) -> bytes:
    """6505-byte exit witness: no out0 slot at all (the journal forces it zero)."""
    if type(position) is not int or not 0 <= position <= MAX_U32:
        raise ValueError("invalid tree position")
    if len(siblings) != DEPTH:
        raise ValueError("invalid tree position or path length")
    _require_field(spending_vk, 1952, "verification key")
    _require_field(nullifier_key, 32, "nullifier key")
    _require_field(delivery_key_hash, 32, "delivery key hash")
    _require_field(signature, 3309, "signature")
    witness = b"".join((encode_note_v2(input_note), spending_vk, nullifier_key,
                        delivery_key_hash, position.to_bytes(4, "little"), *siblings,
                        _encode_slot(change_note), _encode_slot(fee_note), signature))
    if len(witness) != WITNESS_LEN_V3_EXIT:
        raise AssertionError("exit witness must be 6505 bytes")
    return witness


def build_witness_v3_deposit(note0: Note, note1: Note, fee_note: Note,
                             spending_vk: bytes, nullifier_key: bytes,
                             delivery_key_hash: bytes, signature: bytes) -> bytes:
    """5509-byte deposit witness: two full user notes plus the 40-byte fee slot."""
    _require_field(spending_vk, 1952, "verification key")
    _require_field(nullifier_key, 32, "nullifier key")
    _require_field(delivery_key_hash, 32, "delivery key hash")
    _require_field(signature, 3309, "signature")
    witness = b"".join((encode_note_v2(note0), encode_note_v2(note1),
                        _encode_slot(fee_note), spending_vk, nullifier_key,
                        delivery_key_hash, signature))
    if len(witness) != WITNESS_LEN_V3_DEPOSIT:
        raise AssertionError("deposit witness must be 5509 bytes")
    return witness


def _check_role_slot(tx: PaymentV3, witness: bytes, offset: int, slot_index: int,
                     owner: bytes, zero_message: str, opening_message: str) -> int:
    """Check one 40-byte value+rho slot whose owner is fixed by the role."""
    value, rho = _decode_slot(witness, offset)
    if tx.outputs[slot_index] == bytes(32):
        if value != 0:
            raise ValueError(zero_message)
        return value
    expected = Note(word(owner), value, rho).commitment(tx.scope)
    if not hmac.compare_digest(expected, tx.outputs[slot_index]):
        raise ValueError(opening_message)
    return value


def check_wallet_witness_v3(public: bytes, witness: bytes) -> None:
    """Executable v3 relation for one journal; dispatch precedes witness parsing."""
    if not isinstance(public, bytes) or len(public) != PUBLIC_LEN_V3:
        raise ValueError("expected a 348-byte v3 journal")
    if public[0] != VERSION_V3:
        raise ValueError("not a v3 payment")
    if public[2:4] != b"\0\0":
        raise ValueError("reserved bytes must be zero")
    tx = decode_payment_v3(public)
    _check_journal_fields_v3(tx)
    message = authorization_message_v3(public)
    if len(witness) != witness_len_v3(tx.kind):
        raise ValueError("wrong witness length")
    if tx.kind == KIND_DEPOSIT:
        _check_deposit_witness_v3(tx, witness, message)
        return
    input_note = _decode_note(witness, 0)
    spending_vk, nullifier_key = witness[72:2024], witness[2024:2056]
    delivery_hash = witness[2056:2088]
    position = int.from_bytes(witness[2088:2092], "little")
    siblings = tuple(witness[2092 + 32 * i: 2124 + 32 * i] for i in range(DEPTH))
    owner = owner_id(tx.scope, spending_vk, digest(b"nk", word(nullifier_key)),
                     delivery_hash)
    if not hmac.compare_digest(input_note.owner, owner):
        raise ValueError("incorrect owner")
    cm = input_note.commitment(tx.scope)
    if not hmac.compare_digest(path_root(tx.scope, cm, position, siblings), tx.anchor):
        raise ValueError("incorrect membership path")
    if not hmac.compare_digest(spend_tag(tx.scope, nullifier_key, cm, position),
                               tx.nullifier):
        raise ValueError("incorrect nullifier")
    if tx.kind == KIND_TRANSFER:
        first = _decode_note(witness, 3116)
        if not hmac.compare_digest(first.commitment(tx.scope), tx.outputs[0]):
            raise ValueError("incorrect output openings")
        paid0, change_at, fee_at, sig_at = first.value, 3188, 3228, 3268
        fee_base_is_gross = True  # transfer: gross G = out0.value + fee
    else:  # exit: no external note; the transparent amount pays instead
        paid0, change_at, fee_at, sig_at = tx.exit_amount, 3116, 3156, 3196
        fee_base_is_gross = False  # exit: the base is exit_amount alone
    change = _check_role_slot(tx, witness, change_at, 1, owner,
                              "zeroed change slot must open a zero value",
                              "incorrect change opening")
    fee = _check_role_slot(tx, witness, fee_at, 2, FEE_OWNER_DIGEST_V3,
                           "zeroed fee slot must open a zero value",
                           "incorrect fee owner")
    if input_note.value != paid0 + change + fee:
        raise ValueError("incorrect payment balance")
    fee_base = paid0 + fee if fee_base_is_gross else paid0
    if fee != fee_base // FEE_DIVISOR_V3:
        raise ValueError("incorrect fee")
    if not ML_DSA_65.verify(spending_vk, message, witness[sig_at:sig_at + 3309]):
        raise ValueError("payment was not authorized")


def _check_deposit_witness_v3(tx: PaymentV3, witness: bytes, message: bytes) -> None:
    first, second = _decode_note(witness, 0), _decode_note(witness, 72)
    spending_vk, nullifier_key = witness[184:2136], witness[2136:2168]
    delivery_hash = witness[2168:2200]
    owner = owner_id(tx.scope, spending_vk, digest(b"nk", word(nullifier_key)),
                     delivery_hash)
    if not (hmac.compare_digest(first.owner, owner)
            and hmac.compare_digest(second.owner, owner)):
        raise ValueError("incorrect owner")
    if not (hmac.compare_digest(first.commitment(tx.scope), tx.outputs[0])
            and hmac.compare_digest(second.commitment(tx.scope), tx.outputs[1])):
        raise ValueError("incorrect output openings")
    fee = _check_role_slot(tx, witness, 144, 2, FEE_OWNER_DIGEST_V3,
                           "zeroed fee slot must open a zero value",
                           "incorrect fee owner")
    # The fee is a pool note inside deposit_total: notes + fee must close it
    # exactly, so the v2 inflation attack (13 VC notes against 12 VC credit)
    # still fails, now against the three-term sum.
    if first.value + second.value + fee != tx.deposit_total:
        raise ValueError("incorrect deposit total")
    if fee != tx.deposit_total // FEE_DIVISOR_V3:
        raise ValueError("incorrect fee")
    if not ML_DSA_65.verify(spending_vk, message, witness[2200:2200 + 3309]):
        raise ValueError("payment was not authorized")
