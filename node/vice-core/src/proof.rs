//! Tier-3 proof binding: strict BASE64 and the risc0 succinct-receipt
//! verifier for the 284-byte pool payment journal.
//!
//! The receipt codec is copied EXACTLY from specs/shielded_pool/zkvm/src/
//! main.rs (`bincode::DefaultOptions::new().with_fixint_encoding().
//! with_limit(16 MiB).reject_trailing_bytes()`), so a receipt produced by
//! the reference prover is accepted byte-for-byte. The final risc0
//! verification lives in `receipt_verify` — the ONLY place that touches
//! `risc0_zkvm` — so every earlier layer (hex, base64, bincode, journal
//! binding) is testable separately.
//!
//! The `zk` feature includes the portable receipt verifier. Without this
//! feature the node rejects pool payments that require verification.
#[cfg(feature = "zk")]
use bincode::Options;
#[cfg(feature = "zk")]
use risc0_zkvm::{InnerReceipt, Receipt, VerifierContext};

/// Image ID computed by RISC Zero from the v2 guest used for the transfer fixture.
pub const VC_POOL_GUEST_ID: [u8; 32] = [
    0xa6, 0x7c, 0xfd, 0x95, 0x06, 0x26, 0x44, 0xf2,
    0x5e, 0x5b, 0x7b, 0xee, 0xeb, 0x07, 0x9c, 0x5b,
    0x6a, 0x3b, 0x29, 0xa2, 0x12, 0x0e, 0xb7, 0x1c,
    0xd9, 0x95, 0x0d, 0x96, 0x85, 0x5c, 0xaa, 0xa6,
];

/// MAX_RECEIPT in the zkvm verifier CLI: the bincode allocation limit.
#[cfg(feature = "zk")]
const RECEIPT_LIMIT: u64 = 16 * 1024 * 1024;
/// Admission cap for a base64 receipt payload (~11 MiB decodes to ≤16 MiB).
pub const RECEIPT_B64_MAX: usize = 512 * 1024;

/// Decode + pin a hex-encoded 284-byte v2 journal (version/kind sanity;
/// the full field table is enforced by pool::Journal::decode downstream).
pub fn decode_payment_hex(payment_hex: &str) -> Result<Vec<u8>, String> {
    let raw = hex::decode(payment_hex).map_err(|_| "payment must be lowercase hex")?;
    if raw.len() != crate::pool::JOURNAL_LEN {
        return Err(format!(
            "payment must be {} bytes, got {}",
            crate::pool::JOURNAL_LEN,
            raw.len()
        ));
    }
    if raw[0] != 2 {
        return Err("not a v2 payment".into());
    }
    if raw[1] > crate::pool::KIND_DEPOSIT {
        return Err("unknown payment kind".into());
    }
    Ok(raw)
}

/// Decode a receipt from strict canonical base64 and bincode it exactly as
/// the zkvm verifier CLI would (fixint, 16 MiB limit, no trailing bytes).
#[cfg(feature = "zk")]
pub fn decode_receipt_b64(receipt_b64: &str) -> Result<Receipt, String> {
    if receipt_b64.len() > RECEIPT_B64_MAX {
        return Err(format!(
            "receipt too large: {} B (max {RECEIPT_B64_MAX})",
            receipt_b64.len()
        ));
    }
    let bytes = base64_decode(receipt_b64, RECEIPT_LIMIT as usize)
        .map_err(|e| format!("invalid receipt base64: {e}"))?;
    codec()
        .deserialize::<Receipt>(&bytes)
        .map_err(|_| "malformed receipt encoding".to_string())
}

/// Full consensus verification: journal binding + succinct receipt under
/// the pinned image id. Returns the 284-byte journal on success.
#[cfg(feature = "zk")]
pub fn verify_pool_payment(payment_hex: &str, receipt_b64: &str)
                           -> Result<[u8; 284], String> {
    let payment = decode_payment_hex(payment_hex)?;
    let receipt = decode_receipt_b64(receipt_b64)?;
    // consensus only accepts succinct STARK receipts (the zkvm verifier's
    // rule): a full executor receipt would re-run the guest unproven.
    if !matches!(&receipt.inner, InnerReceipt::Succinct(_)) {
        return Err("expected a succinct stark receipt".into());
    }
    if receipt.journal.bytes != payment {
        return Err("receipt journal does not match the payment".into());
    }
    receipt_verify(&receipt, &VC_POOL_GUEST_ID)
        .map_err(|e| format!("invalid VC proof: {e}"))?;
    let mut out = [0u8; 284];
    out.copy_from_slice(&payment);
    Ok(out)
}

/// Fail-closed fallback without the `zk` feature: the journal layer runs,
/// the statement is then rejected (no receipt can be verified on a build
/// that cannot verify receipts).
#[cfg(not(feature = "zk"))]
pub fn verify_pool_payment(payment_hex: &str, _receipt_b64: &str)
                           -> Result<[u8; 284], String> {
    let payment = decode_payment_hex(payment_hex)?;
    if payment.len() != crate::pool::JOURNAL_LEN {
        return Err("journal length".into()); // unreachable: decode checks
    }
    Err("receipt verification unavailable: node built without the zk feature".into())
}

#[cfg(feature = "zk")]
fn codec() -> impl Options {
    bincode::DefaultOptions::new()
        .with_fixint_encoding()
        .with_limit(RECEIPT_LIMIT)
        .reject_trailing_bytes()
}

/// The one risc0 entry point (see module docs for why it stays alone).
#[cfg(feature = "zk")]
fn receipt_verify(receipt: &Receipt, image_id: &[u8; 32]) -> Result<(), String> {
    // Use the succinct verifier's standard parameters independently of RISC0_DEV_MODE.
    let context = VerifierContext::empty()
        .with_suites(VerifierContext::default_hash_suites())
        .with_succinct_verifier_parameters(Default::default());
    receipt
        .verify_with_context(&context, *image_id)
        .map_err(|e| e.to_string())
}

// ---------------------------------------------------------------------------
// strict canonical BASE64 (hand-rolled house style, like bech32m)
// ---------------------------------------------------------------------------

const B64_CHARS: &[u8; 64] =
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

fn b64_value(c: u8) -> Option<u8> {
    match c {
        b'A'..=b'Z' => Some(c - b'A'),
        b'a'..=b'z' => Some(c - b'a' + 26),
        b'0'..=b'9' => Some(c - b'0' + 52),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

/// Strict BASE64 (RFC 4648, canonical padding required). Rejects: bad
/// length (incl. missing/extra padding), invalid characters (incl.
/// embedded whitespace/newlines), leftover bits in the final quantum
/// (non-canonical tails) and overlong padding. `max_out` bounds the
/// decoded size before any allocation happens.
pub fn base64_decode(input: &str, max_out: usize) -> Result<Vec<u8>, String> {
    let bytes = input.as_bytes();
    if bytes.is_empty() {
        return Ok(Vec::new());
    }
    if !bytes.len().is_multiple_of(4) {
        return Err("base64 length must be a multiple of 4".into());
    }
    let decoded_len = bytes.len() / 4 * 3;
    if decoded_len > max_out {
        return Err(format!(
            "base64 decodes beyond limit: {decoded_len} B (max {max_out})"
        ));
    }
    let mut out = Vec::with_capacity(decoded_len);
    for (index, chunk) in bytes.chunks_exact(4).enumerate() {
        // canonical padding: '=' only as the final one or two characters
        let data_len = match (chunk[2], chunk[3]) {
            (b'=', b'=') => 2,
            (_, b'=') => 3,
            _ => {
                if chunk.contains(&b'=') {
                    return Err("bad base64 padding".into());
                }
                4
            }
        };
        if data_len < 4 && (index + 1) * 4 != bytes.len() {
            return Err("base64 padding before the final quartet".into());
        }
        let mut acc: u32 = 0;
        for &c in &chunk[..data_len] {
            let v = b64_value(c).ok_or("invalid base64 character")?;
            acc = (acc << 6) | u32::from(v);
        }
        let bits = (data_len * 6) as u32;
        let out_bytes = (bits / 8) as usize;
        let leftover = bits % 8;
        // canonical tails: the leftover low bits must be zero
        if leftover != 0 && acc & ((1u32 << leftover) - 1) != 0 {
            return Err("non-canonical base64 (leftover bits)".into());
        }
        for i in 0..out_bytes {
            out.push((acc >> (bits - (i as u32 + 1) * 8)) as u8);
        }
    }
    Ok(out)
}

/// Canonical BASE64 encode (counterpart of `base64_decode`).
pub fn base64_encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        let idx = [
            (n >> 18) & 63,
            (n >> 12) & 63,
            (n >> 6) & 63,
            n & 63,
        ];
        let pad = 3 - chunk.len();
        for k in 0..4 - pad {
            out.push(B64_CHARS[idx[k] as usize] as char);
        }
        for _ in 0..pad {
            out.push('=');
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pool::JOURNAL_LEN;

    #[cfg(feature = "zk")]
    #[test]
    fn genuine_receipt_is_bound_to_the_guest_image() {
        let bytes = include_bytes!("../tests/fixtures/tier3-transfer-v2/transfer_receipt.bin");
        let receipt = decode_receipt_b64(&base64_encode(bytes)).unwrap();
        receipt_verify(&receipt, &VC_POOL_GUEST_ID).unwrap();
        let mut other_image = VC_POOL_GUEST_ID;
        other_image[0] ^= 1;
        assert!(receipt_verify(&receipt, &other_image).is_err());
    }

    #[test]
    fn base64_accept_reject_vectors() {
        // canonical vectors (RFC 4648 family)
        assert_eq!(base64_decode("", 16).unwrap(), b"");
        assert_eq!(base64_decode("Zg==", 16).unwrap(), b"f");
        assert_eq!(base64_decode("Zm8=", 16).unwrap(), b"fo");
        assert_eq!(base64_decode("Zm9v", 16).unwrap(), b"foo");
        assert_eq!(base64_decode("Zm9vYg==", 16).unwrap(), b"foob");
        assert_eq!(base64_decode("Zm9vYmE=", 16).unwrap(), b"fooba");
        assert_eq!(base64_decode("Zm9vYmFy", 16).unwrap(), b"foobar");
        // reject: invalid chars
        assert!(base64_decode("Zm9vYmFy!", 16).is_err());
        // reject: embedded whitespace (PEM folding must NOT be tolerated)
        assert!(base64_decode("Zm9v\nYmFy", 16).is_err());
        assert!(base64_decode("Zm9v YmFy", 16).is_err());
        // reject: wrong length / missing padding
        assert!(base64_decode("Zm9", 16).is_err());
        assert!(base64_decode("Zm9vYg", 16).is_err());
        // reject: '=' in the first two slots / data after padding
        assert!(base64_decode("=m9v", 16).is_err());
        assert!(base64_decode("Zg==Yg==", 16).is_err());
        assert!(base64_decode("Z=9v", 16).is_err());
        assert!(base64_decode("Zm9v=YmFy", 16).is_err());
        assert!(base64_decode("Zm9vYmFy==", 16).is_err(), "overlong padding");
        // reject: non-canonical leftover bits
        assert!(base64_decode("Zm==", 16).is_err(), "'Zm==' != 'Zg=='");
        assert!(base64_decode("Zm9=", 16).is_err(), "'Zm9=' != 'Zm8='");
        // size limit (checked before allocation)
        assert!(base64_decode("AAAA", 2).is_err());
        // encode/decode roundtrip incl. all remainder classes
        for len in [0usize, 1, 2, 3, 4, 5, 6, 7, 8, 100] {
            let data: Vec<u8> = (0..len).map(|i| (i * 37 + 11) as u8).collect();
            assert_eq!(base64_decode(&base64_encode(&data), 4096).unwrap(), data);
        }
    }

    fn dummy_payment_hex() -> String {
        let mut j = vec![0u8; JOURNAL_LEN];
        j[0] = 2;
        j[1] = 0;
        hex::encode(j)
    }

    #[test]
    fn payment_hex_layer_rejects_bad_inputs() {
        assert_eq!(decode_payment_hex(&dummy_payment_hex()).unwrap().len(), 284);
        // v1 journal length (232) rejected
        assert!(decode_payment_hex(&"00".repeat(232)).is_err(), "len 232 rejected");
        // v1 version byte rejected
        let mut v1 = vec![0u8; JOURNAL_LEN];
        v1[1] = 0;
        assert!(decode_payment_hex(&hex::encode(&v1)).is_err(), "version 1 rejected");
        // unknown kind rejected
        let mut bad = vec![0u8; JOURNAL_LEN];
        bad[0] = 2;
        bad[1] = 3;
        assert!(decode_payment_hex(&hex::encode(&bad)).is_err(), "kind 3 rejected");
        // odd-length / non-hex rejected
        assert!(decode_payment_hex("abc").is_err());
        assert!(decode_payment_hex(&"zz".repeat(284)).is_err());
        // embedded whitespace in the hex rejected
        assert!(decode_payment_hex("a b").is_err());
    }

    #[cfg(feature = "zk")]
    #[test]
    fn receipt_layer_fails_clean_not_panic() {
        // garbage base64 rejected before bincode
        assert!(decode_receipt_b64("!!!!").is_err());
        // valid base64 of junk: bincode must reject, never panic
        assert!(decode_receipt_b64(&base64_encode(&[0u8; 64])).is_err());
        // truncated/corrupt input of many sizes must error, not panic
        for len in [0usize, 1, 8, 32, 64, 128, 1000, 4099, 16000] {
            let junk: Vec<u8> = (0..len).map(|i| (i % 251) as u8).collect();
            let _ = decode_receipt_b64(&base64_encode(&junk));
        }
        // the over-cap guard (base64 of >16 MiB)
        let huge = "A".repeat(512 * 1024 + 4);
        assert!(decode_receipt_b64(&huge).is_err(), "512 KiB admission cap");
        // end-to-end: a structurally perfect payment with a junk receipt
        let err = verify_pool_payment(&dummy_payment_hex(), &base64_encode(&[9u8; 300]))
            .expect_err("junk receipt must not verify");
        assert!(err.contains("receipt"), "expected a receipt error, got {err}");
    }

    #[test]
    fn verify_pool_payment_fails_closed_always() {
        // a structurally perfect journal with a junk receipt must reject
        // (zk build: journal/decode binding; no-zk build: fail-closed)
        let err = verify_pool_payment(&dummy_payment_hex(), "!!!!")
            .expect_err("no receipt verifies");
        assert!(err.contains("receipt"), "expected a receipt error, got {err}");
        // and a broken journal errors before the receipt layer
        assert!(verify_pool_payment("abcd", &base64_encode(&[9u8; 300])).is_err());
    }
}
