"""Run the synthetic payment experiment on Linux via the user's OpenSSH client."""

import argparse
import hashlib
from pathlib import Path
import subprocess
import tarfile
import tempfile
from uuid import uuid4


SOURCE = Path(__file__).resolve().parent
# Production binary selected by the official rzup installer for Linux x86-64.
RZUP_URL = "https://artifacts.risczero.net/rzup/prod/Linux-X64/rzup"
FILES = (
    "run_proof.sh", "prepare_linux.sh", "payment_model.py", "proof_demo.py",
    "proof_fixture.py", "relation/Cargo.toml", "relation/src/lib.rs",
    "zkvm/Cargo.toml", "zkvm/build.rs", "zkvm/src/main.rs",
    "zkvm/guest/Cargo.toml", "zkvm/guest/src/main.rs",
)


def download_rzup(directory):
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / "rzup-linux-x64"
    if not binary.is_file():
        print("Downloading rzup for Linux x86-64 on this computer...", flush=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            partial = Path(tmp) / "rzup"
            subprocess.run([
                "curl", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
                "--retry", "4", "--retry-all-errors", "--connect-timeout", "15",
                "--speed-limit", "512", "--speed-time", "60", "--output", str(partial), RZUP_URL,
            ], check=True)
            check_linux_binary(partial)
            partial.replace(binary)
    else:
        check_linux_binary(binary)
    return binary


def check_linux_binary(path):
    with path.open("rb") as stream:
        header = stream.read(64)
    if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
            or header[18:20] != b"\x3e\x00"):
        raise ValueError(f"Expected a Linux x86-64 ELF executable at {path}")


def pack_sources(archive, rzup=None):
    # Include the uncommitted experiment, without copying wallet or build data.
    with tarfile.open(archive, "w:gz") as bundle:
        locks = ("zkvm/Cargo.lock", "zkvm/guest/Cargo.lock")
        for name in (*FILES, *(name for name in locks if (SOURCE / name).is_file())):
            bundle.add(SOURCE / name, arcname=f"specs/shielded_pool/{name}", recursive=False)
        if rzup is not None:
            bundle.add(rzup, arcname="bootstrap/rzup", recursive=False)


def run(host, identity, output, upload_rzup=False):
    if host.startswith("-") or ":" in host or any(c.isspace() for c in host) or not host:
        raise ValueError("expected an SSH alias or user@hostname")
    ssh_options = ["-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10"]
    if identity:
        ssh_options += ["-o", "IdentitiesOnly=yes", "-i", str(identity.expanduser())]
    job = f"vc-stark-{uuid4().hex}"
    result = output.resolve() / job
    result.parent.mkdir(parents=True, exist_ok=True)
    bootstrap = ""
    binary = None
    if upload_rzup:
        binary = download_rzup(SOURCE.parents[1] / "build" / "rzup")
        with binary.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        print(f"Local rzup: {binary} (SHA-256 {digest})", flush=True)
        bootstrap = f"VC_RZUP_SHA256={digest} "
    print(f"Remote working directory: ~/{job}", flush=True)
    with tempfile.TemporaryDirectory(prefix="vc-proof-upload-") as tmp:
        archive = Path(tmp) / f"{job}.tgz"
        pack_sources(archive, binary)
        subprocess.run(["scp", *ssh_options, str(archive), f"{host}:{job}.tgz"], check=True)

    command = (
        f"umask 077 && mkdir {job} && cd {job} && tar -xzf ../{job}.tgz "
        f"&& rm ../{job}.tgz && {bootstrap}bash specs/shielded_pool/run_proof.sh "
        "--install-sdk --save-to verified"
    )
    subprocess.run(["ssh", "-t", *ssh_options, host, command], check=True)
    # Publish a complete directory even if the download is interrupted.
    with tempfile.TemporaryDirectory(dir=result.parent) as tmp:
        staged = Path(tmp) / "verified"
        subprocess.run(["scp", "-r", *ssh_options, f"{host}:{job}/verified", str(staged)], check=True)
        for name in ("payment.bin", "receipt.bin"):
            if not (staged / name).is_file():
                raise RuntimeError(f"missing verified output: {name}")
        staged.rename(result)
    print(f"Verified payment and receipt downloaded to {result}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH alias or user@hostname")
    parser.add_argument("-i", "--identity", type=Path)
    parser.add_argument("--upload-rzup", action="store_true",
                        help="download the Linux rzup executable here and include it in the SSH upload")
    parser.add_argument("--output", type=Path, default=SOURCE.parents[1] / "build" / "proofs")
    args = parser.parse_args()
    try:
        run(args.host, args.identity, args.output, args.upload_rzup)
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
