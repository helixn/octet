"""Differential v3 tests: the Python oracle and the native Rust check_v3.

Mutations come from the committed v3_vectors.json (proof_fixture.v3_vectors),
so both predicates see exactly the same hostile bytes. The SHA-256 pins below
cover the six canonical v3 fixtures from proof_fixture.v3_fixtures().
"""
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from specs.shielded_pool.payment_model import (
    PUBLIC_LEN_V3, WITNESS_LEN_V3_DEPOSIT, WITNESS_LEN_V3_EXIT,
    WITNESS_LEN_V3_TRANSFER, check_public_context_v3, check_wallet_witness_v3,
    decode_payment_v3, KIND_DEPOSIT,
)
from specs.shielded_pool.proof_fixture import (
    SCOPE, v3_fixtures, v3_reject_vectors,
)

# Pinned after the first green run: SHA-256 of the emitted wire bytes.
V3_SHA256 = {
    "deposit/payment.bin": "a1ce8b4d7790296e23c936a8e8bcea60d2910791a3b981ea34f344980b064313",
    "deposit/witness.bin": "7615a72589eeaab1f13c4ed29fb974b6db4a5935494f730feedbc355c216da9c",
    "deposit-fee0/payment.bin": "4914b605fe3bdaf5be499bf12a47037459ba6fe5a3ba8206f58a9de2b91aa59a",
    "deposit-fee0/witness.bin": "2de673af60b1b9b79e45051595c34153eea0d4ac3ae5ed2e4972082fda40d5df",
    "transfer/payment.bin": "e62e16509d6bf558160066dad1b4f0d6b331bfc1cc4e100d405d7a27a75707fb",
    "transfer/witness.bin": "d6ae70e96f4f28ee9db2fbc810834d7a6b00c46209450448d6890a79cb420d83",
    "transfer-fee0/payment.bin": "56c1c74afe757e6dd6ce7e015566957dd5480f12784b180bf2cfb9c78d5583dc",
    "transfer-fee0/witness.bin": "dff1f3990d88a2356f39cf34c02baf036f7ce292690c2c068746eaff77bbb6ff",
    "exit/payment.bin": "71a76ac7b7d93a7a49a38480507a70f32944c60d7e7bc970926029604ab10cdf",
    "exit/witness.bin": "4fa9827a4fbdd47fd3f74f6ff52ab99cfcb34eab1799b94a7bcc91dac32dadae",
    "exit-full/payment.bin": "2fe1ea8e58365190da1376ecbf2b9dc567ee5a053a2888066b82025397e1df2c",
    "exit-full/witness.bin": "031caac9e76d02d45288c77a32007a3e207847b0436b3211005283356a4e7db8",
}
WITNESS_LEN_BY_KIND = {0: WITNESS_LEN_V3_TRANSFER, 1: WITNESS_LEN_V3_EXIT,
                       2: WITNESS_LEN_V3_DEPOSIT}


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
    code = subprocess.run([checker, "--v3", public_path, witness_path],
                          check=False).returncode
    assert code in (0, 1), "Native checker could not run or read its inputs"
    return code == 0


def test_wire_sizes_and_pinned_hashes():
    for name, (public, witness) in v3_fixtures().items():
        assert len(public) == PUBLIC_LEN_V3
        kind = decode_payment_v3(public).kind
        assert len(witness) == WITNESS_LEN_BY_KIND[kind]
        for part, blob in (("payment.bin", public), ("witness.bin", witness)):
            assert hashlib.sha256(blob).hexdigest() == V3_SHA256[f"{name}/{part}"]


CASES = ("deposit", "deposit-fee0", "transfer", "transfer-fee0", "exit", "exit-full")


@pytest.mark.parametrize("name", CASES)
def test_valid_cases_agree_and_pass_public_context(checker, tmp_path, name):
    public, witness = v3_fixtures()[name]
    check_wallet_witness_v3(public, witness)
    tx = decode_payment_v3(public)
    anchors = set() if tx.kind == KIND_DEPOSIT else {tx.anchor}
    check_public_context_v3(public, SCOPE, anchors, set())
    assert native_result(checker, tmp_path, public, witness)


def test_v3_fixtures_are_deterministic():
    first, second = v3_fixtures(), v3_fixtures()
    assert first == second


@pytest.mark.parametrize("vector", v3_reject_vectors(),
                         ids=lambda vector: vector["name"])
def test_hostile_vectors_agree_both_reject(checker, tmp_path, vector):
    public, witness = bytes.fromhex(vector["public"]), bytes.fromhex(vector["witness"])
    with pytest.raises(ValueError):
        check_wallet_witness_v3(public, witness)
    assert not native_result(checker, tmp_path, public, witness)


def test_truncated_public_files_rejected_natively(checker, tmp_path):
    public, witness = v3_fixtures()["transfer"]
    for mutated in (public[:-1], public + b"\0"):
        assert not native_result(checker, tmp_path, mutated, witness)


def test_accept_vectors_from_the_cross_lock_file_pass_natively(checker, tmp_path):
    document = json.loads((Path(__file__).parent / "v3_vectors.json").read_text("utf-8"))
    for vector in document["vectors"]:
        if not vector["expect"]:
            continue
        public = bytes.fromhex(vector["public"])
        witness = bytes.fromhex(vector["witness"])
        assert native_result(checker, tmp_path, public, witness)
        check_wallet_witness_v3(public, witness)
