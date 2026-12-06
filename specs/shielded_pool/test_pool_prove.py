"""Wallet adapter contract for file-output and stdout-output local provers."""
import base64
import subprocess

import pytest

from app.vicecity import pool_prove


@pytest.mark.parametrize("native", [True, False], ids=["vc-payment-proof", "vc-pool-prove"])
def test_invokes_local_prover_and_returns_canonical_receipt(tmp_path, monkeypatch, native):
    exe = tmp_path / ("vc-payment-proof.exe" if native else "vc-pool-prove.exe")
    exe.touch()
    monkeypatch.setenv("VC_POOL_PROVER", str(exe))
    payment = bytes(284)
    witness = b"synthetic input"
    receipt = bytes(range(32))

    def run(args, **options):
        assert args[0] == exe
        assert options["check"] and options["timeout"] > 0
        if native:
            _, command, pay, wit, output = args
            assert command == "prove"
            output.write_bytes(receipt)
            stdout = b"proof generated"
        else:
            _, pay, wit = args
            stdout = base64.b64encode(receipt) + b"\n"
        assert pay.read_bytes() == payment
        assert wit.read_bytes() == witness
        return subprocess.CompletedProcess(args, 0, stdout=stdout)

    monkeypatch.setattr(subprocess, "run", run)
    assert pool_prove.prove(payment, witness) == base64.b64encode(receipt).decode()


def test_unavailable_configured_prover_fails_before_process_creation(tmp_path, monkeypatch):
    monkeypatch.setenv("VC_POOL_PROVER", str(tmp_path / "absent"))
    assert not pool_prove.available()
    with pytest.raises(ValueError) as error:
        pool_prove.prove(bytes(284), b"synthetic input")
    assert str(error.value) == pool_prove.UNAVAILABLE
