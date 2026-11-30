"""Produce reproducible, public test inputs for the experimental VC payment proof.

All credentials derive from the literal fixture names Alice and Bob using the
domain tags below. The envelopes are opaque stand-ins for ciphertext. No keys,
notes, or other data are read from an installed wallet. Run from the repo root:

    python -m specs.shielded_pool.proof_fixture NEW_DIRECTORY
"""
import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path

from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import (
    DEPTH, KIND_DEPOSIT, KIND_EXIT, KIND_TRANSFER, Note, Payment, Witness,
    authorization_message_v2, build_witness_v2_deposit, build_witness_v2_spend,
    check_wallet_witness, check_wallet_witness_v2, digest, encode_payment_v2,
    owner_id, spend_tag, u64,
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
    parser.add_argument("--v2", action="store_true",
                        help="emit the four Tier-3 v2 cases under vc-payment-v2/ and print SHA-256")
    args = parser.parse_args()
    if args.v2:
        print_v2_table(write_v2_fixtures(args.directory))
        return
    tx, w = example_payment()
    check_wallet_witness(tx, w)
    args.directory.mkdir(parents=True, exist_ok=False)
    (args.directory / "payment.bin").write_bytes(encode_payment(tx))
    (args.directory / "witness.bin").write_bytes(encode_witness(w))


# ---------------------------------------------------------------------------
# Tier-3 v2 fixtures: deposit, transfer, exit and exit-full at fee 1 VC.
# Wallets and randomness follow the same deterministic derivation as v1.
# ---------------------------------------------------------------------------

EXIT_DESTINATION = digest(b"test-exit-dest", b"Bob-payout")
ZERO_WORD = bytes(32)


def example_deposit_v2():
    # Transparent side 13 VC total: deposit_total 12 VC into the pool plus a
    # 1 VC fee paid outside the pool; notes are 7 + 5, never 13.
    alice = fixture_wallet(b"Alice")
    note0 = Note(alice.owner, 7, digest(b"test-r", b"deposit-v2-0"))
    note1 = Note(alice.owner, 5, digest(b"test-r", b"deposit-v2-1"))
    public = encode_payment_v2(KIND_DEPOSIT, SCOPE, ZERO_WORD, ZERO_WORD,
                               note0.commitment(SCOPE), ENVELOPES[0],
                               note1.commitment(SCOPE), ENVELOPES[1],
                               deposit_total=12, fee=1)
    signature = ML_DSA_65.sign(alice.sk, authorization_message_v2(public), deterministic=True)
    witness = build_witness_v2_deposit(note0, note1, alice.vk, alice.nk,
                                       alice.delivery_hash, signature)
    return public, witness


def _v2_spend(kind, name, funding_value, out_notes, fee, exit_amount=0, exit_dest=ZERO_WORD):
    """One private input at index 1 of a two-note tree, mirroring v1 layout."""
    alice, bob = fixture_wallet(b"Alice"), fixture_wallet(b"Bob")
    earlier = Note(bob.owner, 1, digest(b"test-r", b"prior-v2", name))
    funding = Note(alice.owner, funding_value, digest(b"test-r", b"funding-v2", name))
    anchor, siblings = membership([earlier, funding], 1)
    nullifier = spend_tag(SCOPE, alice.nk, funding.commitment(SCOPE), 1)
    commitments = (out_notes[0].commitment(SCOPE),
                   out_notes[1].commitment(SCOPE) if kind == KIND_TRANSFER else ZERO_WORD)
    # Exit publishes no second output; both slots stay zeroed in the journal.
    envelopes = (ENVELOPES[0], ENVELOPES[1] if kind == KIND_TRANSFER else ZERO_WORD)
    public = encode_payment_v2(kind, SCOPE, anchor, nullifier, commitments[0],
                               envelopes[0], commitments[1], envelopes[1],
                               exit_dest=exit_dest, exit_amount=exit_amount, fee=fee)
    signature = ML_DSA_65.sign(alice.sk, authorization_message_v2(public), deterministic=True)
    witness = build_witness_v2_spend(funding, alice.vk, alice.nk, alice.delivery_hash,
                                     1, siblings, out_notes, signature)
    return public, witness


def example_transfer_v2():
    alice, bob = fixture_wallet(b"Alice"), fixture_wallet(b"Bob")
    outputs = (Note(bob.owner, 6, digest(b"test-r", b"received-v2")),
               Note(alice.owner, 4, digest(b"test-r", b"change-v2")))
    return _v2_spend(KIND_TRANSFER, b"transfer", 11, outputs, 1)


def example_exit_v2():
    alice = fixture_wallet(b"Alice")
    # The change note is out0 with a real envelope; the second slot is inert.
    slots = (Note(alice.owner, 3, digest(b"test-r", b"exit-change-v2")),
             Note(alice.owner, 0, digest(b"test-r", b"exit-unused-v2")))
    return _v2_spend(KIND_EXIT, b"exit", 10, slots, 1, exit_amount=6,
                     exit_dest=EXIT_DESTINATION)


def example_exit_full_v2():
    alice = fixture_wallet(b"Alice")
    # Full withdrawal: out0 is the padded zero-value change note.
    slots = (Note(alice.owner, 0, digest(b"test-r", b"exit-full-change-v2")),
             Note(alice.owner, 0, digest(b"test-r", b"exit-full-unused-v2")))
    return _v2_spend(KIND_EXIT, b"exit-full", 10, slots, 1, exit_amount=9,
                     exit_dest=EXIT_DESTINATION)


def v2_fixtures():
    """The four canonical v2 cases; the fee is 1 VC wherever it is allowed."""
    return {"deposit": example_deposit_v2(), "transfer": example_transfer_v2(),
            "exit": example_exit_v2(), "exit-full": example_exit_full_v2()}


def write_v2_fixtures(directory: Path) -> Path:
    root = Path(directory) / "vc-payment-v2"
    for name, (public, witness) in v2_fixtures().items():
        check_wallet_witness_v2(public, witness)
        case = root / name
        case.mkdir(parents=True, exist_ok=True)
        (case / "payment.bin").write_bytes(public)
        (case / "witness.bin").write_bytes(witness)
    return root


def print_v2_table(root: Path) -> None:
    print("| File | Size, bytes | SHA-256 |")
    print("|---|---:|---|")
    for name in v2_fixtures():
        for part in ("payment.bin", "witness.bin"):
            blob = (Path(root) / name / part).read_bytes()
            print(f"| `vc-payment-v2/{name}/{part}` | {len(blob)} | "
                  f"`{hashlib.sha256(blob).hexdigest()}` |")


if __name__ == "__main__":
    main()
