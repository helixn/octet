"""Exercise the real local prover and an independent verifier on synthetic VC.

Run from the repository root with a built vc-payment-proof executable:
    python -m specs.shielded_pool.proof_demo PATH_TO_EXECUTABLE
"""
import argparse
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from time import monotonic

def expect_rejection(args, error=None):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 1 or (error and error not in result.stderr):
        raise RuntimeError(f"Unexpected verifier result for {args[1]} (exit {result.returncode})")


def prove_and_verify(executable, public_bytes, witness_bytes, save_to):
    with tempfile.TemporaryDirectory(prefix="vc-proof-demo-") as directory:
        root = Path(directory)
        public = root / "payment.bin"
        secret = root / "witness.bin"
        receipt = root / "receipt.bin"
        public.write_bytes(public_bytes)
        secret.write_bytes(witness_bytes)
        start = monotonic()
        subprocess.run([executable, "prove", public, secret, receipt], check=True)
        prove_seconds = monotonic() - start

        # This is a generated fixture; the separate verifier gets no witness.
        secret.unlink()
        start = monotonic()
        subprocess.run([executable, "verify", public, receipt], check=True)
        verify_seconds = monotonic() - start

        changed = bytearray(public.read_bytes())
        changed[96] ^= 1  # First byte of the recipient/change output commitment.
        replacement = root / "changed-payment.bin"
        replacement.write_bytes(changed)
        expect_rejection([executable, "verify", replacement, receipt], "payment journal mismatch")

        # RISC Zero 3.1.0 fixed-int bincode: enum tag, seal length, then u32 words.
        # Change only the seal; journal, claim and their encodings stay parseable.
        damaged = bytearray(receipt.read_bytes())
        kind, seal_words = struct.unpack_from("<IQ", damaged)
        if kind != 1 or not 0 < seal_words <= (len(damaged) - 12) // 4:
            raise RuntimeError("unexpected succinct receipt encoding")
        damaged[12 + 4 * (seal_words // 2)] ^= 1
        wrong_seal = root / "wrong-seal.bin"
        wrong_seal.write_bytes(damaged)
        expect_rejection([executable, "verify", public, wrong_seal], "invalid VC proof")
        incomplete = root / "truncated-receipt.bin"
        incomplete.write_bytes(receipt.read_bytes()[:-1])
        expect_rejection([executable, "verify", public, incomplete])

        if save_to is not None:
            save_to.mkdir(exist_ok=False)
            shutil.copyfile(public, save_to / public.name)
            shutil.copyfile(receipt, save_to / receipt.name)
            print(f"Verified payment and receipt: {save_to.resolve()}")
        print(f"VC 10 -> 6 + 4; proof {receipt.stat().st_size} bytes; "
              f"prove {prove_seconds:.2f}s; verify {verify_seconds:.2f}s")


def demo(executable: Path, save_to=None):
    from .payment_model import check_public_context, check_wallet_witness
    from .proof_fixture import SCOPE, encode_payment, encode_witness, example_payment

    tx, witness = example_payment()
    check_wallet_witness(tx, witness)
    check_public_context(tx, SCOPE, {tx.anchor}, set())
    prove_and_verify(executable, encode_payment(tx), encode_witness(witness), save_to)
    try:
        check_public_context(tx, SCOPE, {tx.anchor}, {tx.nullifier})
    except ValueError:
        return
    raise RuntimeError("test ledger accepted a repeated spend")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--fixture-dir", type=Path, help="pre-generated synthetic payment and witness")
    parser.add_argument("--save-to", type=Path, help="new directory for the public, verified result")
    args = parser.parse_args()
    binary = args.executable.resolve(strict=True)
    if args.fixture_dir:
        prove_and_verify(binary, (args.fixture_dir / "payment.bin").read_bytes(),
                         (args.fixture_dir / "witness.bin").read_bytes(), args.save_to)
    else:
        demo(binary, args.save_to)
