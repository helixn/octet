"""Differential v2 tests: the Python oracle and the native Rust check_v2.

Mutations are byte-level edits of the fixture journals, so both predicates
see exactly the same hostile files. The historical-vector SHA pins below
cover the four synthetic v2 cases from proof_fixture.v2_fixtures().
"""
import hashlib
import json
from pathlib import Path
import subprocess

import pytest
from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import (
    KIND_DEPOSIT, Note, PUBLIC_LEN_V2, WITNESS_LEN_V2_DEPOSIT, check_public_context_v2,
    check_wallet_witness_v2, decode_payment_v2, digest, u64,
)
from specs.shielded_pool.proof_fixture import SCOPE, fixture_wallet, v2_fixtures

CASES = ("deposit", "transfer", "exit", "exit-full")
V2_WITNESS_LEN = {"deposit": WITNESS_LEN_V2_DEPOSIT}  # spends keep the v1 length.

# Pinned after the first green run: SHA-256 of the emitted wire bytes.
V2_SHA256 = {
    "deposit/payment.bin": "0fdbc77bf081e1a4cc0774b7fe888df260696b6d06f4f4f07dd6bf992e14d408",
    "deposit/witness.bin": "662aec1190b6d950cb962e862d355b98023146278cda76660174363d1d2089e9",
    "transfer/payment.bin": "d50afb17eb4f8626afedfe2b9c14a2f95e5cf1130f4af79c82d3f27aaccf290b",
    "transfer/witness.bin": "47f9c0f9d3e0b8cecb0ba62daae42f87c2406b275bc31a54287eb561b7861f98",
    "exit/payment.bin": "55c30edc2ecb429f1755b3e98b9b19984ce4292334c7f70c3ffffb58a66cd87f",
    "exit/witness.bin": "eb9af9fc8764eb83993ca2e64e22357eac4fa63c8f76c0b2c4ee44fd733a6ed3",
    "exit-full/payment.bin": "b6c3ae22aacbfbd5867fc8ef2e6e0384ad3114f5db3c69bbe26a7a53c8422a3c",
    "exit-full/witness.bin": "0c2c36386dcc83a5bb313a020c571d3c35875779ada80e3b1b222bdd43d909d0",
}


@pytest.fixture(scope="module")
def checker(tmp_path_factory):
    manifest = Path(__file__).parent / "relation" / "Cargo.toml"
    build = subprocess.run([
        "cargo", "build", "--release", "--manifest-path", str(manifest),
        "--example", "check_fixture", "--message-format=json-render-diagnostics",
        "--target-dir", str(tmp_path_factory.mktemp("vc-relation-target")),
    ], stdout=subprocess.PIPE, text=True, check=True)
    for line in build.stdout.splitlines():
        message = json.loads(line)
        if message.get("target", {}).get("name") == "check_fixture" and message.get("executable"):
            return message["executable"]
    pytest.fail("Cargo did not emit the native checker")


def native_result(checker, directory, public, witness):
    public_path, witness_path = directory / "payment.bin", directory / "witness.bin"
    public_path.write_bytes(public)
    witness_path.write_bytes(witness)
    code = subprocess.run([checker, "--v2", public_path, witness_path],
                          check=False).returncode
    assert code in (0, 1), "Native checker could not run or read its inputs"
    return code == 0


def patch(blob: bytes, offset: int, value: bytes) -> bytes:
    edited = bytearray(blob)
    edited[offset:offset + len(value)] = value
    return bytes(edited)


def patch_u64(blob: bytes, offset: int, value: int) -> bytes:
    return patch(blob, offset, u64(value))


def both_reject(checker, tmp_path, public, witness):
    with pytest.raises(ValueError):
        check_wallet_witness_v2(public, witness)
    assert not native_result(checker, tmp_path, public, witness)


def test_wire_sizes_and_pinned_hashes():
    for name, (public, witness) in v2_fixtures().items():
        assert len(public) == PUBLIC_LEN_V2
        assert len(witness) == V2_WITNESS_LEN.get(name, 6569)
        for part, blob in (("payment.bin", public), ("witness.bin", witness)):
            assert hashlib.sha256(blob).hexdigest() == V2_SHA256[f"{name}/{part}"]


@pytest.mark.parametrize("name", CASES)
def test_valid_cases_agree_and_pass_public_context(checker, tmp_path, name):
    public, witness = v2_fixtures()[name]
    check_wallet_witness_v2(public, witness)
    tx = decode_payment_v2(public)
    anchors = set() if tx.kind == KIND_DEPOSIT else {tx.anchor}
    check_public_context_v2(public, SCOPE, anchors, set())
    assert native_result(checker, tmp_path, public, witness)


def test_v2_journal_is_deterministic():
    first, second = v2_fixtures(), v2_fixtures()
    for name in CASES:
        assert first[name] == second[name]
        assert decode_payment_v2(first[name][0]).encode() == first[name][0]


@pytest.mark.parametrize("name", CASES)
def test_kind_flip_rejected(checker, tmp_path, name):
    public, witness = v2_fixtures()[name]
    flipped = patch(public, 1, bytes([(public[1] + 1) % 3]))
    both_reject(checker, tmp_path, flipped, witness)


@pytest.mark.parametrize("name", CASES)
def test_fee_byte_flips_rejected_and_authorization_binds_the_journal(checker, tmp_path, name):
    public, witness = v2_fixtures()[name]
    # The fee sits at journal offset 276. Unsigned edits must fail even where
    # the predicate ignores the fee (deposit): payment-intent-v2 covers every
    # journal byte, so the broken signature rejects the tampered fee.
    both_reject(checker, tmp_path, patch_u64(public, 276, 2), witness)


@pytest.mark.parametrize("name", CASES)
def test_signature_tampering_rejected(checker, tmp_path, name):
    public, witness = v2_fixtures()[name]
    offset = 2160 if name == "deposit" else 3260
    both_reject(checker, tmp_path, public,
                patch(witness, offset, bytes([witness[offset] ^ 1])))


def test_signature_over_v2_tag_verifies_manually():
    for _, (public, witness) in v2_fixtures().items():
        vk_offset = 144 if len(witness) == WITNESS_LEN_V2_DEPOSIT else 72
        vk = witness[vk_offset:vk_offset + 1952]
        message = digest(b"payment-intent-v2", public)
        assert ML_DSA_65.verify(vk, message, witness[-3309:])


def test_duplicate_nonzero_commitments_rejected(checker, tmp_path):
    public, witness = v2_fixtures()["transfer"]
    out0 = public[100:132]
    assert out0 != bytes(32)
    both_reject(checker, tmp_path, patch(public, 164, out0), witness)


def test_wrong_owner_rejected(checker, tmp_path):
    public, witness = v2_fixtures()["transfer"]
    bob = fixture_wallet(b"Bob")
    both_reject(checker, tmp_path, public, patch(witness, 72, bob.vk))


@pytest.mark.parametrize(("offset", "replacement"), [
    (100, bytes(32)),  # out0 zeroed: the change slot must open a real note
    (260, u64(0)),  # exit_amount zero
    (260, u64(7)),  # exit mismatch: the transparent amount no longer closes
    (228, bytes(32)),  # exit_dest zeroed
])
def test_exit_mutation_cases(checker, tmp_path, offset, replacement):
    public, witness = v2_fixtures()["exit"]
    both_reject(checker, tmp_path, patch(public, offset, replacement), witness)


def test_exit_zero_envelope_and_second_slot_rejected(checker, tmp_path):
    public, witness = v2_fixtures()["exit"]
    both_reject(checker, tmp_path, patch(public, 132, bytes(32)), witness)  # envhash0
    both_reject(checker, tmp_path, patch(public, 164, bytes([1]) * 32), witness)  # out1
    both_reject(checker, tmp_path, patch(public, 196, bytes([1]) * 32), witness)  # envhash1
    both_reject(checker, tmp_path, patch_u64(public, 268, 1), witness)  # exit + deposit_total


def test_deposit_inflation_attack_rejected(checker, tmp_path):
    # The blocking review fix: transparent side 13 VC = deposit_total 12 + fee 1.
    # Notes must sum to 12 exactly; inflating notes to 13 or the journal total
    # to 13 is rejected by the Python oracle and the native predicate alike.
    public, witness = v2_fixtures()["deposit"]
    inflated_note = patch(witness, 104, u64(6))  # note1: 5 -> 6, breaks openings
    both_reject(checker, tmp_path, public, inflated_note)
    # Honest-opening variant: the journal points at the 6-VC note, so the
    # commitment checks pass and only the exact notes == deposit_total rule
    # can stop the 13-VC inflation of a 12-VC pool credit.
    alice = fixture_wallet(b"Alice")
    six = Note(alice.owner, 6, digest(b"test-r", b"deposit-v2-1"))
    attack = patch(public, 164, six.commitment(SCOPE))
    both_reject(checker, tmp_path, attack, inflated_note)
    inflated_journal = patch_u64(public, 268, 13)  # deposit_total 13, notes 12
    both_reject(checker, tmp_path, inflated_journal, witness)
    zero_total = patch_u64(public, 268, 0)
    with pytest.raises(ValueError, match="empty deposit"):
        check_wallet_witness_v2(zero_total, witness)
    assert not native_result(checker, tmp_path, zero_total, witness)


def test_deposit_zero_field_enforcement(checker, tmp_path):
    public, witness = v2_fixtures()["deposit"]
    both_reject(checker, tmp_path, patch(public, 68, bytes([1]) * 32), witness)  # nullifier
    both_reject(checker, tmp_path, patch(public, 228, bytes([1]) * 32), witness)  # exit_dest
    both_reject(checker, tmp_path, patch_u64(public, 260, 1), witness)  # exit_amount
    both_reject(checker, tmp_path, patch(public, 36, bytes([1]) * 32), witness)  # anchor
    wrong_owner = patch(witness, 0, bytes([2]) * 32)
    both_reject(checker, tmp_path, public, wrong_owner)


def test_deposit_wrong_witness_length_rejected(checker, tmp_path):
    public, witness = v2_fixtures()["deposit"]
    both_reject(checker, tmp_path, public, witness[:-1])
    both_reject(checker, tmp_path, public, witness + b"\0")


@pytest.mark.parametrize("name", CASES)
def test_truncated_and_oversized_witness_rejected(checker, tmp_path, name):
    public, witness = v2_fixtures()[name]
    for mutated in (witness[:-1], witness + b"\0"):
        both_reject(checker, tmp_path, public, mutated)


@pytest.mark.parametrize(("name", "offset"), [
    ("transfer", 268),  # transfer carries a deposit amount
    ("transfer", 260),  # transfer carries an exit amount
    ("transfer", 228),  # transfer carries an exit destination
    ("exit-full", 268),  # exit carries a deposit amount
])
def test_zero_field_enforcement_agrees(checker, tmp_path, name, offset):
    public, witness = v2_fixtures()[name]
    replacement = (bytes([1]) * 32 if offset == 228 else u64(1))
    both_reject(checker, tmp_path, patch(public, offset, replacement), witness)


def test_deposit_fee_is_outside_the_pool_balance(checker, tmp_path):
    # The predicate leaves the deposit fee free: any freshly authorized fee is
    # accepted while notes still sum to deposit_total. The node separately
    # checks Σtransparent_in == change + deposit_total + fee.
    public, witness = v2_fixtures()["deposit"]
    altered = patch_u64(public, 276, 13)
    alice = fixture_wallet(b"Alice")
    resigned = patch(witness, 2160, ML_DSA_65.sign(
        alice.sk, digest(b"payment-intent-v2", altered), deterministic=True))
    check_wallet_witness_v2(altered, resigned)
    assert native_result(checker, tmp_path, altered, resigned)
    # The same fee change without a fresh signature stays rejected.
    both_reject(checker, tmp_path, altered, witness)


@pytest.mark.parametrize(("offset", "value"), [
    (0, bytes([1])),  # version byte is 1 on a 284-byte journal
    (1, bytes([3])),  # unknown kind
    (2, bytes([1])),  # reserved pair violated
])
def test_header_enforcement_rejected(checker, tmp_path, offset, value):
    public, witness = v2_fixtures()["transfer"]
    both_reject(checker, tmp_path, patch(public, offset, value), witness)


def test_membership_path_attack_rejected(checker, tmp_path):
    public, witness = v2_fixtures()["transfer"]
    both_reject(checker, tmp_path, public, patch(witness, 2088, (0).to_bytes(4, "little")))


def test_wrong_journal_lengths_rejected(checker, tmp_path):
    public, witness = v2_fixtures()["transfer"]
    for mutated in (public[:-1], public + b"\0"):
        assert not native_result(checker, tmp_path, mutated, witness)
        with pytest.raises(ValueError):
            check_wallet_witness_v2(mutated, witness)


def test_public_context_rules():
    transfer, _ = v2_fixtures()["transfer"]
    tx = decode_payment_v2(transfer)
    check_public_context_v2(transfer, SCOPE, {tx.anchor}, set())
    with pytest.raises(ValueError, match="wrong pool"):
        check_public_context_v2(transfer, bytes(32), {tx.anchor}, set())
    with pytest.raises(ValueError, match="unrecognized root"):
        check_public_context_v2(transfer, SCOPE, set(), set())
    with pytest.raises(ValueError, match="consumed note"):
        check_public_context_v2(transfer, SCOPE, {tx.anchor}, {tx.nullifier})
    deposit, _ = v2_fixtures()["deposit"]
    check_public_context_v2(deposit, SCOPE, set(), set())
    with pytest.raises(ValueError, match="deposit carries spend fields"):
        check_public_context_v2(patch(deposit, 68, bytes([1]) * 32), SCOPE, set(), set())
    with pytest.raises(ValueError, match="not a v2 payment"):
        check_public_context_v2(patch(deposit, 0, bytes([1])), SCOPE, set(), set())
