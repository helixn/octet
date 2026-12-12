//! Injects the POOL_FEE_OWNER digest constant (SPEC-v3.md). Production guest
//! builds pass the operator's wallet digest via VC_FEE_OWNER_DIGEST (64 hex
//! chars, the vcp1 owner digest of the fee wallet). The default is the pinned
//! CI test fee wallet ("Fee" of proof_fixture) — a forgotten injection stays
//! pinned and fails the loud test in the crate's test module.

use std::env;
use std::fs;
use std::path::Path;

const DEFAULT_FEE_OWNER_DIGEST: &str =
    "595d21c0867ecd58d1c5666685aa66b074ebb0dcf6e402107eddf601ba1714cf";

fn decode(hex: &str) -> Option<[u8; 32]> {
    if hex.len() != 64 || !hex.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return None;
    }
    let mut out = [0u8; 32];
    for (i, byte) in out.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).ok()?;
    }
    Some(out)
}

fn main() {
    println!("cargo:rerun-if-env-changed=VC_FEE_OWNER_DIGEST");
    println!("cargo:rerun-if-changed=build.rs");
    let injected = env::var("VC_FEE_OWNER_DIGEST").unwrap_or_default();
    let injected = injected.trim();
    let hex = if injected.is_empty() { DEFAULT_FEE_OWNER_DIGEST } else { injected };
    let Some(bytes) = decode(hex) else {
        panic!("VC_FEE_OWNER_DIGEST must be 64 hex characters (a 32-byte owner digest)");
    };
    let body: String = bytes.iter().map(|byte| format!("{byte:#04x}, ")).collect();
    let out_dir = Path::new(&env::var("OUT_DIR").expect("OUT_DIR")).join("fee_owner.rs");
    fs::write(&out_dir, format!("pub const FEE_OWNER_DIGEST_V3: Word = [{body}];\n"))
        .expect("cannot write fee_owner.rs");
}
