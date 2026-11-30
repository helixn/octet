# Sourced by run_proof.sh only when --install-sdk is requested.
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
    echo 'The pinned prebuilt SDK requires x86-64 Linux for this launcher.' >&2
    exit 1
fi

if command -v apt-get >/dev/null && command -v dpkg-query >/dev/null; then
    missing=()
    for pkg in build-essential cmake curl ca-certificates git pkg-config libssl-dev protobuf-compiler python3-venv; do
        if [[ $(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null) != 'install ok installed' ]]; then
            missing+=("$pkg")
        fi
    done
    if (( ${#missing[@]} )); then
        as_root=()
        if (( EUID != 0 )); then as_root=(sudo); fi
        "${as_root[@]}" apt-get update
        "${as_root[@]}" apt-get install --no-install-recommends -y "${missing[@]}"
    fi
fi

if ! command -v rustup >/dev/null; then
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --no-modify-path
fi
rustup toolchain install stable --profile minimal
export RUSTUP_TOOLCHAIN=stable
if [[ -n ${VC_RZUP_SHA256:-} ]]; then
    printf '%s  bootstrap/rzup\n' "$VC_RZUP_SHA256" | sha256sum --check -
    chmod 700 bootstrap/rzup
    bootstrap/rzup --version
    mkdir -p "$HOME/.risc0/bin"
    rzup_tmp=$(mktemp "$HOME/.risc0/bin/.rzup.XXXXXXXX")
    if ! install -m 0755 bootstrap/rzup "$rzup_tmp" || ! mv -fT "$rzup_tmp" "$HOME/.risc0/bin/rzup"; then
        rm -f "$rzup_tmp"
        exit 1
    fi
elif ! command -v rzup >/dev/null; then
    curl -fsSL https://risczero.com/install | bash
fi
# rzup 0.6 selects the requested version even when it is already installed.
rzup install rust 1.97.0
rzup install cargo-risczero 3.1.0
rzup install r0vm 3.1.0
rzup show

if ! python3 -c 'from dilithium_py.ml_dsa import ML_DSA_65' 2>/dev/null; then
    proof_venv="${XDG_CACHE_HOME:-$HOME/.cache}/vc-payment-proof/venv"
    python3 -m venv "$proof_venv"
    "$proof_venv/bin/python" -m pip install 'dilithium-py==1.5.1'
    export PATH="$proof_venv/bin:$PATH"
fi
