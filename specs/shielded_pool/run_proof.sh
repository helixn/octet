#!/usr/bin/env bash
# Generate and independently verify the synthetic VC payment with a local SDK.
set -euo pipefail
cd "$(dirname "$0")/../.."
export PATH="$HOME/.risc0/bin:$HOME/.cargo/bin:$PATH"
if [[ ${1:-} == --install-sdk ]]; then
    shift
    source specs/shielded_pool/prepare_linux.sh
fi
for tool in cargo rzup cmake c++ python3; do
    if ! command -v "$tool" >/dev/null; then
        echo "Missing $tool. See specs/shielded_pool/README.md (Linux/WSL2)." >&2
        exit 1
    fi
done
if ! python3 -c 'from dilithium_py.ml_dsa import ML_DSA_65'; then
    echo 'Activate a Python environment containing dilithium-py before running this demo.' >&2
    exit 1
fi

export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/vc-payment-proof/target}"
zkvm=specs/shielded_pool/zkvm
for project in "$zkvm/guest" "$zkvm"; do
    if [[ ! -f "$project/Cargo.lock" ]]; then
        cargo generate-lockfile --manifest-path "$project/Cargo.toml"
    fi
done
RISC0_BUILD_LOCKED=1 cargo build --locked --release --manifest-path "$zkvm/Cargo.toml"
python3 -m specs.shielded_pool.proof_demo "$CARGO_TARGET_DIR/release/vc-payment-proof" "$@"
