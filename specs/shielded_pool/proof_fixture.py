"""Produce reproducible, public test inputs for the experimental VC payment proof.

All credentials derive from the literal fixture names Alice and Bob using the
domain tags below. The envelopes are opaque stand-ins for ciphertext. No keys,
notes, or other data are read from an installed wallet. Run from the repo root:

    python -m specs.shielded_pool.proof_fixture NEW_DIRECTORY
"""
import argparse
from dataclasses import dataclass
from pathlib import Path

from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import (
    DEPTH, Note, Payment, Witness, check_wallet_witness, digest, owner_id,
    spend_tag, u64,
)


SCOPE = digest(b"scope", bytes(32), bytes([1]) * 32)
ENVELOPES = tuple(digest(b"envelope", bytes([i])) for i in (17, 18))


@dataclass(repr=False)
class Wallet:
    vk: bytes
    sk: bytes
    nk: bytes
    delivery_hash: bytes
    owner: bytes


def fixture_wallet(name):
    vk, sk = ML_DSA_65.key_derive(digest(b"test-sign", name))
    nk = digest(b"test-nk", name)
    delivery_hash = digest(b"test-delivery", name)
    owner = owner_id(SCOPE, vk, digest(b"nk", nk), delivery_hash)
    return Wallet(vk, sk, nk, delivery_hash, owner)


def membership(notes, position):
    """Build an append-only prefix of the depth-32 tree, padded with empties."""
    nodes = [digest(b"leaf", SCOPE, n.commitment(SCOPE)) for n in notes]
    empty = digest(b"empty", SCOPE)
    siblings = []
    for _ in range(DEPTH):
        if len(nodes) % 2:
            nodes.append(empty)
        siblings.append(nodes[position ^ 1])
        nodes = [digest(b"branch", SCOPE, nodes[i], nodes[i + 1])
                 for i in range(0, len(nodes), 2)]
        empty = digest(b"branch", SCOPE, empty, empty)
        position //= 2
    return nodes[0], tuple(siblings)


def build_payment(wallet, notes, position, outputs, fee):
    anchor, siblings = membership(notes, position)
    note = notes[position]
    nf = spend_tag(SCOPE, wallet.nk, note.commitment(SCOPE), position)
    tx = Payment(SCOPE, anchor, nf, tuple(n.commitment(SCOPE) for n in outputs), ENVELOPES, fee)
    signature = ML_DSA_65.sign(wallet.sk, tx.authorization_message(), deterministic=True)
    witness = Witness(note, wallet.vk, wallet.nk, wallet.delivery_hash, position,
                      siblings, outputs, signature)
    return tx, witness


def example_payment(values=(6, 4), fee=0):
    alice = fixture_wallet(b"Alice")
    bob = fixture_wallet(b"Bob")
    funding = Note(alice.owner, 10, digest(b"test-r", b"funding"))
    earlier = Note(bob.owner, 1, digest(b"test-r", b"prior"))
    outputs = (Note(bob.owner, values[0], digest(b"test-r", b"received")),
               Note(alice.owner, values[1], digest(b"test-r", b"change")))
    # A non-zero index exercises both left and right child ordering.
    return build_payment(alice, [earlier, funding], 1, outputs, fee)


def encode_payment(tx: Payment) -> bytes:
    return b"".join((tx.scope, tx.anchor, tx.nullifier, tx.outputs[0],
                     tx.encrypted_note_hashes[0], tx.outputs[1],
                     tx.encrypted_note_hashes[1], u64(tx.fee)))


def encode_note(note: Note) -> bytes:
    return note.owner + u64(note.value) + note.randomness


def encode_witness(w: Witness) -> bytes:
    return b"".join((encode_note(w.input_note), w.spending_vk, w.nullifier_key,
                     w.delivery_key_hash, w.position.to_bytes(4, "little"),
                     *w.siblings, *(encode_note(n) for n in w.outputs), w.signature))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="new directory for synthetic test data")
    args = parser.parse_args()
    tx, w = example_payment()
    check_wallet_witness(tx, w)
    args.directory.mkdir(parents=True, exist_ok=False)
    (args.directory / "payment.bin").write_bytes(encode_payment(tx))
    (args.directory / "witness.bin").write_bytes(encode_witness(w))


if __name__ == "__main__":
    main()
