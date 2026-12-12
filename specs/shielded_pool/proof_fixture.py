"""Produce reproducible, public test inputs for the experimental VC payment proof.

All credentials derive from the literal fixture names Alice and Bob using the
domain tags below. The envelopes are opaque stand-ins for ciphertext. No keys,
notes, or other data are read from an installed wallet. Run from the repo root:

    python -m specs.shielded_pool.proof_fixture NEW_DIRECTORY
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import (
    DEPTH, KIND_DEPOSIT, KIND_EXIT, KIND_TRANSFER, Note, Payment, Witness,
    authorization_message_v2, authorization_message_v3, build_witness_v2_deposit,
    build_witness_v2_spend, build_witness_v3_deposit, build_witness_v3_exit,
    build_witness_v3_transfer, check_wallet_witness, check_wallet_witness_v2,
    check_wallet_witness_v3, digest, encode_payment_v2, encode_payment_v3,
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
    parser.add_argument("--v3", action="store_true",
                        help="emit the six Tier-3 v3 cases under vc-payment-v3/ and print SHA-256")
    parser.add_argument("--v3-vectors", action="store_true",
                        help="write the Rust/Python cross-lock file v3_vectors.json")
    args = parser.parse_args()
    if args.v2:
        print_v2_table(write_v2_fixtures(args.directory))
        return
    if args.v3:
        print_v3_table(write_v3_fixtures(args.directory))
        return
    if args.v3_vectors:
        print(write_v3_vectors(args.directory / "v3_vectors.json"))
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



# ---------------------------------------------------------------------------
# Tier-3 v3 fixtures: a closed 0.1 % fee travelling as a pool note owned by
# the fee wallet (SPEC-v3.md). FEE is the CI fee owner whose digest is pinned
# as payment_model.FEE_OWNER_DIGEST_V3.
# ---------------------------------------------------------------------------

V3_ENVELOPES = ENVELOPES + (digest(b"envelope", bytes([19])),)
FEE = fixture_wallet(b"Fee")


def _v3_tree(alice, funding_value, name):
    """A two-note tree with the funding note at index 1, mirroring v1/v2."""
    earlier = Note(fixture_wallet(b"Bob").owner, 1, digest(b"test-r", b"prior-v3", name))
    funding = Note(alice.owner, funding_value, digest(b"test-r", b"funding-v3", name))
    anchor, siblings = membership([earlier, funding], 1)
    nullifier = spend_tag(SCOPE, alice.nk, funding.commitment(SCOPE), 1)
    return funding, anchor, siblings, nullifier


def _v3_pair(note, envelope):
    """Journal words of one slot: a zero-value note zero-fills the pair."""
    if note.value == 0:
        return ZERO_WORD, ZERO_WORD
    return note.commitment(SCOPE), envelope


def build_transfer_v3(*, name=b"transfer-v3", funding_value, recipient_value,
                      change_value=0, fee_value=0, recipient_wallet=None,
                      change_owner_wallet=None, fee_owner_wallet=None):
    """Canonical v3 transfer, V == recipient + change + fee with fixed roles.
    The *_wallet overrides serve the hostile fixtures: the journal then
    commits a slot under a foreign owner while the witness keeps the honest
    value+rho, so only the role rule can reject."""
    alice = fixture_wallet(b"Alice")
    recipient = recipient_wallet or fixture_wallet(b"Bob")
    change_owner = change_owner_wallet or alice
    fee_owner = fee_owner_wallet or FEE
    funding, anchor, siblings, nullifier = _v3_tree(alice, funding_value, name)
    out0 = Note(recipient.owner, recipient_value, digest(b"test-r", b"received-v3", name))
    change = Note(change_owner.owner, change_value, digest(b"test-r", b"change-v3", name))
    fee_note = Note(fee_owner.owner, fee_value, digest(b"test-r", b"fee-v3", name))
    out0_words, out1_words, out2_words = (_v3_pair(out0, V3_ENVELOPES[0]),
                                          _v3_pair(change, V3_ENVELOPES[1]),
                                          _v3_pair(fee_note, V3_ENVELOPES[2]))
    public = encode_payment_v3(KIND_TRANSFER, SCOPE, anchor, nullifier,
                               out0_words[0], out0_words[1], out1_words[0],
                               out1_words[1], out2_words[0], out2_words[1])
    signature = ML_DSA_65.sign(alice.sk, authorization_message_v3(public),
                               deterministic=True)
    witness = build_witness_v3_transfer(funding, alice.vk, alice.nk,
                                        alice.delivery_hash, 1, siblings,
                                        out0, change, fee_note, signature)
    return public, witness


def build_exit_v3(*, name=b"exit-v3", funding_value, exit_amount, change_value=0,
                  fee_value=0, exit_dest=EXIT_DESTINATION, change_owner_wallet=None,
                  fee_owner_wallet=None):
    """Exit: transparent (exit_dest, exit_amount), change out1, fee note out2."""
    alice = fixture_wallet(b"Alice")
    change_owner = change_owner_wallet or alice
    fee_owner = fee_owner_wallet or FEE
    funding, anchor, siblings, nullifier = _v3_tree(alice, funding_value, name)
    change = Note(change_owner.owner, change_value, digest(b"test-r", b"change-v3", name))
    fee_note = Note(fee_owner.owner, fee_value, digest(b"test-r", b"fee-v3", name))
    out1_words, out2_words = (_v3_pair(change, V3_ENVELOPES[1]),
                              _v3_pair(fee_note, V3_ENVELOPES[2]))
    public = encode_payment_v3(KIND_EXIT, SCOPE, anchor, nullifier,
                               ZERO_WORD, ZERO_WORD, out1_words[0], out1_words[1],
                               out2_words[0], out2_words[1],
                               exit_dest=exit_dest, exit_amount=exit_amount)
    signature = ML_DSA_65.sign(alice.sk, authorization_message_v3(public),
                               deterministic=True)
    witness = build_witness_v3_exit(funding, alice.vk, alice.nk, alice.delivery_hash,
                                    1, siblings, change, fee_note, signature)
    return public, witness


def build_deposit_v3(*, name=b"deposit-v3", deposit_total, note0_value, note1_value,
                     fee_value=0, fee_owner_wallet=None):
    """Deposit: user notes out0/out1, fee note out2, notes+fee == deposit_total."""
    alice = fixture_wallet(b"Alice")
    fee_owner = fee_owner_wallet or FEE
    note0 = Note(alice.owner, note0_value, digest(b"test-r", b"deposit-v3-0", name))
    note1 = Note(alice.owner, note1_value, digest(b"test-r", b"deposit-v3-1", name))
    fee_note = Note(fee_owner.owner, fee_value, digest(b"test-r", b"fee-v3", name))
    out0_words, out1_words, out2_words = (_v3_pair(note0, V3_ENVELOPES[0]),
                                          _v3_pair(note1, V3_ENVELOPES[1]),
                                          _v3_pair(fee_note, V3_ENVELOPES[2]))
    public = encode_payment_v3(KIND_DEPOSIT, SCOPE, ZERO_WORD, ZERO_WORD,
                               out0_words[0], out0_words[1], out1_words[0],
                               out1_words[1], out2_words[0], out2_words[1],
                               deposit_total=deposit_total)
    signature = ML_DSA_65.sign(alice.sk, authorization_message_v3(public),
                               deterministic=True)
    witness = build_witness_v3_deposit(note0, note1, fee_note, alice.vk, alice.nk,
                                       alice.delivery_hash, signature)
    return public, witness


def example_deposit_v3():
    # 1000 VC credit: user notes 500 + 499 plus a 1 VC fee note inside the
    # deposit_total — the fee never rides on top as in v2.
    return build_deposit_v3(name=b"deposit", deposit_total=1000, note0_value=500,
                            note1_value=499, fee_value=1)


def example_deposit_fee0_v3():
    # 13 VC: floor(13/1000) == 0, so the fee slot is legitimately zeroed.
    return build_deposit_v3(name=b"deposit-fee0", deposit_total=13, note0_value=7,
                            note1_value=6)


def example_transfer_v3():
    # Gross 1500 VC from a 2000 VC note: recipient 1499, fee note 1, change 500.
    return build_transfer_v3(name=b"transfer", funding_value=2000,
                             recipient_value=1499, change_value=500, fee_value=1)


def example_transfer_fee0_v3():
    # A 4 VC gross pays floor(4/1000) == 0: out2 stays zeroed, change 6.
    return build_transfer_v3(name=b"transfer-fee0", funding_value=10,
                             recipient_value=4, change_value=6)


def example_exit_v3():
    # The 1000 VC transparent exit pays 1 VC on top into a fee note; change 499.
    return build_exit_v3(name=b"exit", funding_value=1500, exit_amount=1000,
                         change_value=499, fee_value=1)


def example_exit_full_v3():
    # Full-with-fee exit from a 1001 VC note: change 0 => out1/envhash1 zero.
    return build_exit_v3(name=b"exit-full", funding_value=1001, exit_amount=1000,
                         fee_value=1)


def v3_fixtures():
    """The six canonical v3 cases: fee > 0 and fee == 0 for every kind where
    the fee rule admits both."""
    return {"deposit": example_deposit_v3(), "deposit-fee0": example_deposit_fee0_v3(),
            "transfer": example_transfer_v3(), "transfer-fee0": example_transfer_fee0_v3(),
            "exit": example_exit_v3(), "exit-full": example_exit_full_v3()}


def write_v3_fixtures(directory: Path) -> Path:
    root = Path(directory) / "vc-payment-v3"
    for name, (public, witness) in v3_fixtures().items():
        check_wallet_witness_v3(public, witness)
        case = root / name
        case.mkdir(parents=True, exist_ok=True)
        (case / "payment.bin").write_bytes(public)
        (case / "witness.bin").write_bytes(witness)
    return root


def print_v3_table(root: Path) -> None:
    print("| File | Size, bytes | SHA-256 |")
    print("|---|---:|---|")
    for name in v3_fixtures():
        for part in ("payment.bin", "witness.bin"):
            blob = (Path(root) / name / part).read_bytes()
            print(f"| `vc-payment-v3/{name}/{part}` | {len(blob)} | "
                  f"`{hashlib.sha256(blob).hexdigest()}` |")


# ---------------------------------------------------------------------------
# Golden vectors: accept fixtures plus freshly authorized hostile journals, so
# relation::check_v3 (Rust) and check_wallet_witness_v3 (Python) must agree
# byte-for-byte on exactly the same inputs. specs/shielded_pool/v3_vectors.json
# is generated here and pinned by tests on both sides.
# ---------------------------------------------------------------------------

V3_SIGNATURE_AT = {"transfer": 3268, "exit": 3196, "deposit": 2200}


def _patch(blob: bytes, offset: int, value: bytes) -> bytes:
    edited = bytearray(blob)
    edited[offset:offset + len(value)] = value
    return bytes(edited)


def _patch_u64(blob: bytes, offset: int, value: int) -> bytes:
    return _patch(blob, offset, u64(value))


def _resign_v3(public: bytes, witness: bytes, kind: int) -> bytes:
    """Re-authorize a patched journal with Alice so only the intended v3 rule
    can reject; kind selects the signature offset in the witness layout."""
    alice = fixture_wallet(b"Alice")
    offset = {KIND_TRANSFER: 3268, KIND_EXIT: 3196, KIND_DEPOSIT: 2200}[kind]
    return (witness[:offset]
            + ML_DSA_65.sign(alice.sk, digest(b"payment-intent-v3", public),
                             deterministic=True)
            + witness[offset + 3309:])


def v3_reject_vectors():
    vectors = []

    def add(name, public, witness, why):
        vectors.append({"name": name, "kind": public[1], "expect": False, "why": why,
                        "public": public.hex(), "witness": witness.hex()})

    transfer_public, transfer_witness = example_transfer_v3()
    exit_public, exit_witness = example_exit_v3()
    exit_full_public, exit_full_witness = example_exit_full_v3()
    deposit_public, deposit_witness = example_deposit_v3()
    alice, bob = fixture_wallet(b"Alice"), fixture_wallet(b"Bob")

    bad, _ = build_transfer_v3(name=b"transfer-fee-up", funding_value=2000,
                               recipient_value=1498, change_value=500, fee_value=2)
    add("transfer-fee-up", bad, _resign_v3(bad, _, KIND_TRANSFER),
        "fee overcharge: floor(1500/1000) is 1")
    bad, _ = build_transfer_v3(name=b"transfer-fee-underpaid", funding_value=2000,
                               recipient_value=1500, change_value=500)
    add("transfer-fee-underpaid", bad, _resign_v3(bad, _, KIND_TRANSFER),
        "fee underpayment: gross 1500 pays 0")
    bad, _ = build_transfer_v3(name=b"transfer-out2-foreign-owner",
                               funding_value=2000, recipient_value=1499,
                               change_value=500, fee_value=1, fee_owner_wallet=alice)
    add("transfer-out2-foreign-owner", bad, _resign_v3(bad, _, KIND_TRANSFER),
        "fee note committed under a foreign owner")
    bad, _ = build_transfer_v3(name=b"transfer-out1-foreign-owner",
                               funding_value=2000, recipient_value=1499,
                               change_value=500, fee_value=1, change_owner_wallet=bob)
    add("transfer-out1-foreign-owner", bad, _resign_v3(bad, _, KIND_TRANSFER),
        "change committed under a foreign owner")
    bad = _patch_u64(transfer_public, 340, 1)
    add("transfer-fee-reserved", bad, _resign_v3(bad, transfer_witness, KIND_TRANSFER),
        "public fee byte must stay zero")
    bad = _patch_u64(transfer_public, 324, 1)
    add("transfer-transparent", bad, _resign_v3(bad, transfer_witness, KIND_TRANSFER),
        "transfer carries an exit amount")
    bad = _patch(transfer_public, 164, transfer_public[100:132])
    add("transfer-duplicate-outputs", bad,
        _resign_v3(bad, transfer_witness, KIND_TRANSFER),
        "duplicate non-zero output commitments")
    bad = _patch(transfer_public, 196, bytes(32))
    add("transfer-pair-violation", bad, _resign_v3(bad, transfer_witness, KIND_TRANSFER),
        "slot and envelope must be zeroed together")
    for name, offset, value, why in (
            ("version-4", 0, bytes([4]), "version byte must be 3"),
            ("kind-3", 1, bytes([3]), "unknown payment kind"),
            ("reserved-bytes", 2, bytes([1]), "reserved bytes must be zero")):
        bad = _patch(transfer_public, offset, value)
        add(name, bad, _resign_v3(bad, transfer_witness, KIND_TRANSFER), why)

    bad, _ = build_deposit_v3(name=b"deposit-fee-up", deposit_total=1000,
                              note0_value=499, note1_value=499, fee_value=2)
    add("deposit-fee-up", bad, _resign_v3(bad, _, KIND_DEPOSIT),
        "deposit fee overcharge: floor(1000/1000) is 1")
    bad, _ = build_deposit_v3(name=b"deposit-fee-underpaid", deposit_total=1000,
                              note0_value=500, note1_value=500)
    add("deposit-fee-underpaid", bad, _resign_v3(bad, _, KIND_DEPOSIT),
        "deposit fee underpayment: total 1000 pays 0")
    bad, _ = build_deposit_v3(name=b"deposit-notes-inflated", deposit_total=1000,
                              note0_value=500, note1_value=500, fee_value=1)
    add("deposit-notes-inflated", bad, _resign_v3(bad, _, KIND_DEPOSIT),
        "notes plus fee exceed deposit_total (v2 13 to 12 attack)")
    bad = _patch(deposit_public, 68, bytes([1]) * 32)
    add("deposit-spend-fields", bad, _resign_v3(bad, deposit_witness, KIND_DEPOSIT),
        "deposit carries a nullifier")
    bad = _patch_u64(deposit_public, 332, 0)
    add("deposit-empty", bad, _resign_v3(bad, deposit_witness, KIND_DEPOSIT),
        "empty deposit")

    bad, _ = build_exit_v3(name=b"exit-fee-up", funding_value=1500,
                           exit_amount=1000, change_value=498, fee_value=2)
    add("exit-fee-up", bad, _resign_v3(bad, _, KIND_EXIT),
        "exit fee overcharge: floor(1000/1000) is 1")
    bad, _ = build_exit_v3(name=b"exit-fee-underpaid", funding_value=1500,
                           exit_amount=1000, change_value=500)
    add("exit-fee-underpaid", bad, _resign_v3(bad, _, KIND_EXIT),
        "exit fee underpayment: exit 1000 pays 0")
    hidden = _patch_u64(exit_full_witness, 3116, 1)
    add("exit-zero-slot-value", exit_full_public, hidden,
        "zeroed change slot hides a value")
    bad = _patch(_patch(exit_public, 100, bytes([1]) * 32), 132, bytes([2]) * 32)
    add("exit-external-output", bad, _resign_v3(bad, exit_witness, KIND_EXIT),
        "exit has no external output")
    bad = _patch_u64(exit_public, 324, 0)
    add("exit-amount-zero", bad, _resign_v3(bad, exit_witness, KIND_EXIT),
        "exit amount is required")

    add("transfer-witness-truncated", transfer_public, transfer_witness[:-1],
        "wrong witness length")
    add("exit-witness-oversized", exit_public, exit_witness + b"\0",
        "wrong witness length")
    return vectors


def v3_vectors():
    vectors = []
    for name, (public, witness) in v3_fixtures().items():
        check_wallet_witness_v3(public, witness)
        vectors.append({"name": name, "kind": public[1], "expect": True, "why": "",
                        "public": public.hex(), "witness": witness.hex()})
    vectors.extend(v3_reject_vectors())
    return vectors


def write_v3_vectors(path: Path) -> Path:
    """One vector per line: relation/tests can scan for the public, witness
    and expect fields without a JSON dependency."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    records = ",\n    ".join(json.dumps(record, separators=(",", ":"))
                             for record in v3_vectors())
    path.write_text(
        '{\n'
        '  "generator": "specs/shielded_pool/proof_fixture.py::v3_vectors",\n'
        '  "note": "Rust check_v3 vs Python check_wallet_witness_v3 cross-lock, '
        'see SPEC-v3.md",\n'
        '  "vectors": [\n    ' + records + '\n  ]\n}\n',
        encoding="utf-8", newline="\n")
    return path


if __name__ == "__main__":
    main()
