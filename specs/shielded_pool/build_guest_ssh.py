"""Build the v2 guest + host on a Linux builder over SSH and fetch the
Tier-3 consensus artifacts. SOURCE CODE ONLY goes out; no witness, no keys,
no wallet data ever leaves this computer (building cannot de-anonymize).

Artifacts fetched to build/guest-v2/ (a new sibling on subsequent runs):
  image_id.txt        computed VC_PAY_GUEST_ID (hex) for the node verifier
  vc-pay-guest.bin    guest ELF (embedded by the local prover later)
  transfer_payment.bin / transfer_receipt.bin  real v2 proof pair for the
                      node verify tests and JSON-size measurements (--prove)

Run from repo root (first run without the SDK installed on the server):
    python specs/shielded_pool/build_guest_ssh.py HOST -i ~/.ssh/octet_hq_ed25519 [--upload-rzup]
"""
import argparse
import hashlib
import io
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from uuid import uuid4

SOURCE = Path(__file__).resolve().parent
REPO = SOURCE.parents[1]
FILES = (
    "run_proof.sh", "prepare_linux.sh", "payment_model.py", "proof_fixture.py",
    "relation/Cargo.toml", "relation/src/lib.rs", "relation/examples/check_fixture.rs",
    "zkvm/Cargo.toml", "zkvm/build.rs", "zkvm/src/main.rs",
    "zkvm/guest/Cargo.toml", "zkvm/guest/src/main.rs", "SPEC-v2.md",
)
BUILD_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
export PATH="$HOME/.risc0/bin:$HOME/.cargo/bin:$PATH"
export CARGO_TARGET_DIR="$PWD/target"
export VC_RZUP_SHA256="${3:-}"
if [[ $1 == install ]]; then
    source specs/shielded_pool/prepare_linux.sh
fi
if [[ $2 == prove ]]; then
    venv="${XDG_CACHE_HOME:-$HOME/.cache}/vc-payment-proof/venv/bin"
    if [[ -x "$venv/python" ]]; then export PATH="$venv:$PATH"; fi
    python3 -m specs.shielded_pool.proof_fixture v2out --v2
fi
zkvm=specs/shielded_pool/zkvm
for project in "$zkvm/guest" "$zkvm"; do
    if [[ ! -f "$project/Cargo.lock" ]]; then
        cargo generate-lockfile --manifest-path "$project/Cargo.toml"
    fi
done
RISC0_BUILD_LOCKED=1 cargo build --locked --release --manifest-path "$zkvm/Cargo.toml"
prover="$CARGO_TARGET_DIR/release/vc-payment-proof"
"$prover" export-guest artifacts
if [[ $2 == prove ]]; then
    case_dir=v2out/vc-payment-v2/transfer
    cp "$case_dir/payment.bin" artifacts/transfer_payment.bin
    "$prover" prove artifacts/transfer_payment.bin "$case_dir/witness.bin" artifacts/transfer_receipt.bin
    "$prover" verify artifacts/transfer_payment.bin artifacts/transfer_receipt.bin
fi
"""


def pack(archive: Path, rzup=None) -> None:
    with tarfile.open(archive, "w:gz") as bundle:
        script = BUILD_SCRIPT.encode("ascii")
        entry = tarfile.TarInfo("build-v2.sh")
        entry.size = len(script)
        bundle.addfile(entry, io.BytesIO(script))
        locks = ("zkvm/Cargo.lock", "zkvm/guest/Cargo.lock")
        for name in (*FILES, *(n for n in locks if (SOURCE / n).is_file())):
            bundle.add(SOURCE / name, arcname=f"specs/shielded_pool/{name}",
                       recursive=False)
        if rzup is not None:
            if not rzup.is_file():
                raise SystemExit(f"missing {rzup} for --upload-rzup")
            bundle.add(rzup, arcname="bootstrap/rzup", recursive=False)


def fetch_artifacts(host, ssh, job, require_proof):
    build = REPO / "build"
    build.mkdir(exist_ok=True)
    out = build / "guest-v2"
    with tempfile.TemporaryDirectory(dir=build) as tmp:
        staged = Path(tmp) / "artifacts"
        try:
            subprocess.run(["scp", "-r", *ssh, f"{host}:{job}/artifacts", str(staged)],
                           check=True)
        except subprocess.CalledProcessError as exc:
            retry = f"--fetch {job}" + (" --prove" if require_proof else "")
            raise SystemExit(f"Download failed (scp {exc.returncode}). "
                             f"Retry with the same host and identity plus {retry}.") from None
        image = (staged / "image_id.txt").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", image) or int(image, 16) == 0:
            raise ValueError("invalid guest image ID")
        if (staged / "vc-pay-guest.bin").stat().st_size == 0:
            raise ValueError("empty guest program")
        payment = staged / "transfer_payment.bin"
        receipt = staged / "transfer_receipt.bin"
        files = [staged / "image_id.txt", staged / "vc-pay-guest.bin"]
        if require_proof or payment.exists() or receipt.exists():
            if payment.stat().st_size != 284:
                raise ValueError("invalid v2 payment length")
            if receipt.stat().st_size == 0:
                raise ValueError("empty v2 receipt")
            files.extend([payment, receipt])
        if out.exists():
            out = build / job
        if out.exists():
            # A repeated fetch may only reuse a byte-identical result.
            if ({p.name for p in files} != {p.name for p in out.iterdir()}
                    or any(p.read_bytes() != (out / p.name).read_bytes() for p in files)):
                raise SystemExit(f"Different artifacts already present in {out}")
        else:
            # A renamed Windows directory retains its ACL. Create fresh public
            # files under build so they inherit the workspace permissions.
            publish = build / f".guest-v2-{uuid4().hex}.partial"
            publish.mkdir()
            try:
                for src in files:
                    shutil.copyfile(src, publish / src.name)
                publish.rename(out)
            finally:
                if publish.exists():
                    for src in files:
                        (publish / src.name).unlink(missing_ok=True)
                    publish.rmdir()
    print(f"Guest image ID: {image}\nArtifacts: {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH alias or user@hostname")
    parser.add_argument("-i", "--identity", type=Path)
    parser.add_argument("--upload-rzup", action="store_true",
                        help="ship the Linux rzup ELF from build/rzup with --install-sdk")
    parser.add_argument("--skip-sdk", action="store_true",
                        help="server already has the risc0 SDK installed")
    parser.add_argument("--prove", action="store_true",
                        help="generate and verify a v2 transfer receipt, or require it with --fetch")
    parser.add_argument("--fetch", metavar="JOB",
                        help="download only from an existing vc-guest-v2 job")
    args = parser.parse_args()
    if args.host.startswith("-") or not re.fullmatch(r"[a-zA-Z0-9_@.-]+", args.host):
        raise SystemExit("expected an SSH alias or user@hostname")
    ssh = ["-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=yes",
           "-o", "ClearAllForwardings=yes"]
    if args.identity:
        ssh += ["-o", "IdentitiesOnly=yes", "-i", str(args.identity.expanduser())]

    if args.fetch is not None:
        if not re.fullmatch(r"vc-guest-v2-[0-9a-f]{32}", args.fetch):
            parser.error("--fetch expects the vc-guest-v2 directory name printed by the builder")
        fetch_artifacts(args.host, ssh, args.fetch, args.prove)
        return

    job = f"vc-guest-v2-{uuid4().hex}"
    print(f"Remote build: ~/{job}", flush=True)
    rzup = REPO / "build" / "rzup" / "rzup-linux-x64" if args.upload_rzup else None
    digest = ""
    if rzup is not None:
        with rzup.open("rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
    with tempfile.TemporaryDirectory(prefix="vc-guest-") as tmp:
        archive = Path(tmp) / f"{job}.tgz"
        pack(archive, rzup)
        subprocess.run(["scp", *ssh, str(archive), f"{args.host}:{job}.tgz"], check=True)

    sdk = "skip" if args.skip_sdk else "install"
    proof = "prove" if args.prove else "build"
    command = (f"umask 077 && mkdir {job} && cd {job} && tar -xzf ../{job}.tgz "
               f"&& rm ../{job}.tgz && bash build-v2.sh {sdk} {proof} {digest}")
    tty = ["-t"] if sys.stdin.isatty() else []
    subprocess.run(["ssh", *tty, *ssh, args.host, command], check=True)

    fetch_artifacts(args.host, ssh, job, args.prove)


if __name__ == "__main__":
    main()
