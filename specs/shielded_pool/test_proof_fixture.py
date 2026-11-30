"""Compare decisions of the Python oracle and the native Rust guest predicate."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess

import pytest
from dilithium_py.ml_dsa import ML_DSA_65

from specs.shielded_pool.payment_model import MAX_U64, check_wallet_witness
from specs.shielded_pool.proof_fixture import encode_payment, encode_witness, example_payment


@pytest.fixture(scope="module")
def checker(tmp_path_factory):
    manifest = Path(__file__).parent / "relation" / "Cargo.toml"
    build = subprocess.run([
        "cargo", "build", "--manifest-path", str(manifest),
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
    code = subprocess.run([checker, public_path, witness_path], check=False).returncode
    assert code in (0, 1), "Native checker could not run or read its inputs"
    return code == 0


def test_synthetic_inputs_are_reproducible():
    # Hashes are SHA-256 of this mnemonic-free, deterministic specimen's wire bytes.
    tx, w = example_payment()
    for blob, size, fingerprint in (
        (encode_payment(tx), 232, "32dd1ed4770fec0c71fd71e38ef4511e8a3d5ba1f510778e9aae0476ceca4bf5"),
        (encode_witness(w), 6569, "59c6a8ee3ed6bec8cfdc9e31262ff3459254103571f1166f9d563aa9f846325c"),
    ):
        assert len(blob) == size
        assert hashlib.sha256(blob).hexdigest() == fingerprint


@pytest.mark.parametrize(("values", "fee", "valid"), [
    ((6, 4), 0, True), ((6, 3), 1, True), ((10, 0), 0, True),
    ((6, 5), 0, False), ((6, 4), 1, False),
    ((MAX_U64, 11), 0, False), ((MAX_U64, 0), 11, False),
])
def test_signed_amount_cases(checker, tmp_path, values, fee, valid):
    tx, w = example_payment(values, fee)
    # Invalid cases carry a fresh, correct authorization for their actual outputs.
    assert ML_DSA_65.verify(w.spending_vk, tx.authorization_message(), w.signature)
    if valid:
        check_wallet_witness(tx, w)
    else:
        with pytest.raises(ValueError, match="conservation"):
            check_wallet_witness(tx, w)
    assert native_result(checker, tmp_path, encode_payment(tx), encode_witness(w)) == valid


def test_bound_fields_agree_on_rejection(checker, tmp_path):
    tx, w = example_payment()
    altered = [
        (replace(tx, scope=bytes(32)), w),
        (replace(tx, anchor=bytes(32)), w),
        (replace(tx, nullifier=bytes(32)), w),
        (replace(tx, outputs=tx.outputs[::-1]), w),
        (replace(tx, outputs=(tx.outputs[0], tx.outputs[0])), w),
        (replace(tx, encrypted_note_hashes=tx.encrypted_note_hashes[::-1]), w),
        (tx, replace(w, spending_vk=bytes(len(w.spending_vk)))),
        (tx, replace(w, nullifier_key=bytes(32))),
        (tx, replace(w, delivery_key_hash=bytes(32))),
        (tx, replace(w, position=w.position ^ 1)),
        (tx, replace(w, siblings=(bytes(32), *w.siblings[1:]))),
        (tx, replace(w, signature=bytes([w.signature[0] ^ 1]) + w.signature[1:])),
    ]
    for mutated_tx, mutated_w in altered:
        with pytest.raises(ValueError):
            check_wallet_witness(mutated_tx, mutated_w)
        assert not native_result(checker, tmp_path, encode_payment(mutated_tx), encode_witness(mutated_w))


def test_exact_wire_lengths(checker, tmp_path):
    tx, w = example_payment()
    public, witness = encode_payment(tx), encode_witness(w)
    for bad_public, bad_witness in (
        (public[:-1], witness), (public + b"\0", witness),
        (public, witness[:-1]), (public, witness + b"\0"),
    ):
        assert not native_result(checker, tmp_path, bad_public, bad_witness)
