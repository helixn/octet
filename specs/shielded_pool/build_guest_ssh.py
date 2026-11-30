"""Build the v2 guest + host on a Linux builder over SSH and fetch the
Tier-3 consensus artifacts. SOURCE CODE ONLY goes out; no witness, no keys,
no wallet data ever leaves this computer (building cannot de-anonymize).

Artifacts fetched to build/guest-v2/:
  image_id.txt        pinned VC_PAY_GUEST_ID (hex) for the node verifier
  vc-pay-guest.bin    guest ELF (embedded by the local prover later)
  transfer_payment.bin / transfer_receipt.bin  real v2 proof pair for the
                      node verify tests and JSON-size measurements (--prove)

Run from repo root (first run without the SDK installed on the server):
    python specs/shielded_pool/build_guest_ssh.py HOST -i ~/.ssh/octet_hq_ed25519 [--upload-rzup]
"""
import argparse
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

SOURCE = Path(__file__).resolve().parent
REPO = SOURCE.parents[1]
FILES = (
    "run_proof.sh", "prepare_linux.sh", "payment_model.py", "proof_fixture.py",
    "relation/Cargo.toml", "relation/src/lib.rs", "relation/examples/check_fixture.rs",
    "zkvm/Cargo.toml", "zkvm/build.rs", "zkvm/src/main.rs",
    "zkvm/guest/Cargo.toml", "zkvm/guest/src/main.rs", "SPEC-v2.md",
)
ENV = ('export PATH="$HOME/.risc0/bin:$HOME/.cargo/bin:$PATH" '
       '&& export CARGO_TARGET_DIR="$HOME/vc-guest-build/target" '
       '&& cd "$HOME/vc-guest-build"')


def sh(cmd, check=True):
    print("+", " ".join(map(str, cmd))[:160], flush=True)
    return subprocess.run(list(map(str, cmd)), check=check)


def remote(ssh, host, body):
    print("+ ssh", host, body.replace("\n", " ")[:140], "…", flush=True)
    subprocess.run(["ssh", *ssh, host, "bash -s"],
                   input=body.encode(), check=True)


def pack(archive: Path, rzup=None) -> None:
    with tarfile.open(archive, "w:gz") as bundle:
        locks = ("zkvm/Cargo.lock", "zkvm/guest/Cargo.lock")
        for name in (*FILES, *(n for n in locks if (SOURCE / n).is_file())):
            bundle.add(SOURCE / n, arcname=f"specs/shielded_pool/{name}",
                       recursive=False)
        if rzup is not None:
            if not rzup.is_file():
                raise SystemExit(f"missing {rzup} for --upload-rzup")
            bundle.add(rzup, arcname="bootstrap/rzup", recursive=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH alias or user@hostname")
    parser.add_argument("-i", "--identity", type=Path)
    parser.add_argument("--upload-rzup", action="store_true",
                        help="ship the Linux rzup ELF from build/rzup with --install-sdk")
    parser.add_argument("--skip-sdk", action="store_true",
                        help="server already has the risc0 SDK installed")
    parser.add_argument("--prove", action="store_true",
                        help="generate + verify a real v2 transfer receipt (slow)")
    args = parser.parse_args()
    if args.host.startswith("-") or any(c.isspace() for c in args.host):
        raise SystemExit("bad host")
    ssh = ["-o", "ConnectTimeout=15"]
    if args.identity:
        ssh += ["-o", "IdentitiesOnly=yes", "-i", str(args.identity.expanduser())]

    # 1) Upload sources only.
    rzup_extra = ""
    rzup = REPO / "build" / "rzup" / "rzup-linux-x64"
    if args.upload_rzup and rzup.is_file():
        import hashlib
        digest = hashlib.file_digest(rzup.open("rb"), "sha256").hexdigest()
        rzup_extra = f"export VC_RZUP_SHA256={digest} && "
    with tempfile.TemporaryDirectory(prefix="vc-guest-") as tmp:
        archive = Path(tmp) / "guest.tgz"
        pack(archive, rzup if args.upload_rzup else None)
        sh(["scp", *ssh, str(archive), f"{args.host}:vc-guest-build.tgz"])
    remote(ssh, args.host,
           "rm -rf vc-guest-build && mkdir vc-guest-build "
           "&& tar -xzf vc-guest-build.tgz -C vc-guest-build")

    # 2) One-time SDK install (idempotent marker).
    if not args.skip_sdk:
        remote(ssh, args.host,
               f"{rzup_extra}cd vc-guest-build && "
               "if [ ! -f .sdk-ready ]; then "
               "source specs/shielded_pool/prepare_linux.sh "
               "&& touch .sdk-ready; fi")

    # 3) Build guest+host with locked versions.
    remote(ssh, args.host,
           f"{ENV} && for p in specs/shielded_pool/zkvm/guest specs/shielded_pool/zkvm;"
           " do [ -f $p/Cargo.lock ] || cargo generate-lockfile --manifest-path $p/Cargo.toml;"
           " done && RISC0_BUILD_LOCKED=1 cargo build --locked --release "
           "--manifest-path specs/shielded_pool/zkvm/Cargo.toml")

    # 4) Pin the image id; stage the guest ELF.
    remote(ssh, args.host,
           f"{ENV} && python3 - <<'EOF'\n"
           "import glob, pathlib, shutil\n"
           "methods = glob.glob('target/release/build/*/out/methods.rs')\n"
           "src = pathlib.Path(methods[0]).read_text()\n"
           "import re\n"
           "m = re.search(r'VC_PAY_GUEST_ID[^\\]]*\\[([^\\]]+)\\]', src)\n"
           "image = bytes(int(x) for x in m.group(1).replace(' ','').split(','))\n"
           "assert len(image) == 32\n"
           "pathlib.Path('image_id.txt').write_text(image.hex() + '\\n')\n"
           "elf = glob.glob('target/release/build/*/out/*.bin')\n"
           "shutil.copy(elf[0], 'vc-pay-guest.bin')\n"
           "EOF")

    out = REPO / "build" / "guest-v2"
    out.mkdir(parents=True, exist_ok=True)
    for name in ("image_id.txt", "vc-pay-guest.bin"):
        sh(["scp", *ssh, f"{args.host}:vc-guest-build/{name}", str(out / name)])
    print("pinned:", (out / "image_id.txt").read_text().strip())

    # 5) Optional: real v2 proof pair (times printed by the CLI itself).
    if args.prove:
        remote(ssh, args.host,
               f"{ENV} && . ~/.cargo/env 2>/dev/null;"
               " VENV=$HOME/.cache/vc-payment-proof/venv/bin;"
               " [ -x $VENV/python ] && export PATH=$VENV:$PATH;"
               " python3 -m specs.shielded_pool.proof_fixture v2out --v2 >/dev/null"
               " && target/release/vc-payment-proof prove v2out/transfer/payment.bin"
               " v2out/transfer/witness.bin v2out/transfer/receipt.bin"
               " && target/release/vc-payment-proof verify v2out/transfer/payment.bin"
               " v2out/transfer/receipt.bin")
        for name, remote_name in (("transfer_payment.bin", "v2out/transfer/payment.bin"),
                                  ("transfer_receipt.bin", "v2out/transfer/receipt.bin")):
            sh(["scp", *ssh, f"{args.host}:vc-guest-build/{remote_name}",
                str(out / name)])
    print("DONE — artifacts in", out)


if __name__ == "__main__":
    sys.exit(main())
