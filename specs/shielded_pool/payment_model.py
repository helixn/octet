"""Local wallet-side predicate for a proposed VC shielded payment.

This function receives the private witness in cleartext. It measures neither
zero knowledge nor proof-system soundness. Never expose it as a node RPC.
"""
from dataclasses import dataclass
import hashlib
import hmac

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
