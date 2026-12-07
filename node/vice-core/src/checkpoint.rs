//! Checkpoint finality ("VC/checkpoint/1") — quorum-signed block hashes.
//!
//! A checkpoint pins ONE canonical block hash at ONE height. A set of
//! pre-configured signer keys (ML-DSA-65 verification keys, the same key
//! system as every transaction signature — see docs/crypto.md §2) signs the
//! domain-separated digest
//!
//! ```text
//! digest = BLAKE2b-256( "VC/checkpoint/1" ‖ le64(height) ‖ hash32 )
//! ```
//!
//! identical in spirit to the tx-signature tag pattern (`pool_owner_message`
//! in tx.rs): the tag never appears on any other signed pre-image, so a
//! checkpoint signature can never be replayed as a tx signature or vice
//! versa. A checkpoint is FINALIZED when at least `threshold` distinct
//! configured signers have produced signatures that verify over its digest.
//!
//! This module is pure validation: no I/O, no network, no chain access.
//! The node owns storage and enforcement; the trust cost and the
//! availability dependency are documented in docs/crypto.md.
use crate::addr::{blake2b_256, vk_from_bytes, VK_LEN};
use std::collections::BTreeMap;

/// Domain-separation tag of the checkpoint digest. Frozen wire constant.
pub const CHECKPOINT_TAG: &[u8] = b"VC/checkpoint/1";

/// One finalized-or-partial checkpoint: a (height, hash) pair plus the
/// collected signer signatures (signer index -> hex ML-DSA-65 signature).
/// The BTreeMap deduplicates by signer index — one slot per signer.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Checkpoint {
    pub height: u64,
    /// 64-hex block hash the checkpoint pins at `height`.
    pub hash: String,
    /// signer index -> hex signature over `checkpoint_digest(height, hash)`
    #[serde(default)]
    pub sigs: BTreeMap<u8, String>,
}

/// The signed pre-image of a checkpoint.
pub fn checkpoint_digest(height: u64, hash32: &[u8; 32]) -> [u8; 32] {
    let mut buf = Vec::with_capacity(CHECKPOINT_TAG.len() + 8 + 32);
    buf.extend_from_slice(CHECKPOINT_TAG);
    buf.extend_from_slice(&height.to_le_bytes());
    buf.extend_from_slice(hash32);
    blake2b_256(&buf)
}

/// Parse the checkpoint's hex block hash. A hash is well-formed iff it is
/// exactly 32 bytes of (case-insensitive) hex.
pub fn parse_hash(hex_hash: &str) -> Option<[u8; 32]> {
    let raw = hex::decode(hex_hash).ok()?;
    raw.try_into().ok()
}

/// Structural shape check only (no signatures, no set context): the hash
/// must be a 64-hex block hash and every stored signature well-formed
/// binary (hex-decodable, right length).
pub fn validate_shape(cp: &Checkpoint) -> Result<(), String> {
    if parse_hash(&cp.hash).is_none() {
        return Err(format!(
            "checkpoint at height {}: hash is not a 64-hex block hash",
            cp.height
        ));
    }
    for (idx, sig) in &cp.sigs {
        let raw = hex::decode(sig).map_err(|e| {
            format!(
                "checkpoint at height {}: sig of signer {idx} is not hex: {e}",
                cp.height
            )
        })?;
        if raw.len() != crate::addr::SIG_LEN {
            return Err(format!(
                "checkpoint at height {}: sig of signer {idx} has wrong length {} (want {})",
                cp.height,
                raw.len(),
                crate::addr::SIG_LEN
            ));
        }
    }
    Ok(())
}

/// Number of signatures that verify under the configured signer keys.
/// A signature is counted only if its index addresses a configured signer
/// AND the ML-DSA-65 verify passes over the checkpoint digest. Duplicate
/// indices are impossible (BTreeMap), so this IS the distinct-signer count.
pub fn valid_sig_count(cp: &Checkpoint, signers: &[[u8; VK_LEN]]) -> usize {
    let Some(hash32) = parse_hash(&cp.hash) else {
        return 0;
    };
    let digest = checkpoint_digest(cp.height, &hash32);
    cp.sigs
        .iter()
        .filter(|(idx, sig)| match signers.get(**idx as usize) {
            Some(vk_bytes) => {
                let Some(vk) = vk_from_bytes(vk_bytes) else {
                    return false;
                };
                let Ok(raw) = hex::decode(sig) else {
                    return false;
                };
                crate::addr::verify(&vk, &digest, &raw)
            }
            None => false,
        })
        .count()
}

/// Validate the WHOLE stored set structurally + cryptographically, but
/// WITHOUT the quorum requirement: every sig must verify under
/// `signers[idx]` (sigs deduped by idx via BTreeMap), heights must be
/// strictly increasing, every hash well-formed hex. Used by the node when
/// (re)loading the checkpoint file against the configured key set — partial
/// (not-yet-finalized) checkpoints are legal there.
pub fn validate_sigs(cps: &[Checkpoint], signers: &[[u8; VK_LEN]]) -> Result<(), String> {
    let mut prev_height: Option<u64> = None;
    for (i, cp) in cps.iter().enumerate() {
        if let Some(p) = prev_height {
            if cp.height <= p {
                return Err(format!(
                    "checkpoint set: entry {i} height {} does not strictly exceed {}",
                    cp.height, p
                ));
            }
        }
        prev_height = Some(cp.height);
        validate_shape(cp)?;
        let hash32 = parse_hash(&cp.hash).expect("shape checked above");
        let digest = checkpoint_digest(cp.height, &hash32);
        for (idx, sig) in &cp.sigs {
            let vk_bytes = signers.get(*idx as usize).ok_or_else(|| {
                format!(
                    "checkpoint at height {}: signature by unknown signer index {idx} \
                     ({} signers configured)",
                    cp.height,
                    signers.len()
                )
            })?;
            let vk = vk_from_bytes(vk_bytes).ok_or_else(|| {
                format!(
                    "checkpoint at height {}: signer {idx} key is malformed",
                    cp.height
                )
            })?;
            let raw = hex::decode(sig).expect("shape checked above");
            if !crate::addr::verify(&vk, &digest, &raw) {
                return Err(format!(
                    "checkpoint at height {}: signature of signer {idx} does not verify",
                    cp.height
                ));
            }
        }
    }
    Ok(())
}

/// Full per-checkpoint quorum validation of a checkpoint set:
/// [`validate_sigs`] plus every checkpoint must carry at least `threshold`
/// verifying signatures from DISTINCT configured signers.
pub fn verify_set(
    cps: &[Checkpoint],
    signers: &[[u8; VK_LEN]],
    threshold: usize,
) -> Result<(), String> {
    validate_sigs(cps, signers)?;
    for cp in cps {
        let n = valid_sig_count(cp, signers);
        if n < threshold {
            return Err(format!(
                "checkpoint at height {} is not finalized: {n} valid signature(s), threshold {threshold}",
                cp.height
            ));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::addr::{keygen, vk_bytes, KeyPair};

    fn sign_cp(kp: &KeyPair, height: u64, hash: &str) -> String {
        let h = parse_hash(hash).expect("hash");
        hex::encode(crate::addr::sign(&kp.sk, &checkpoint_digest(height, &h)))
    }

    fn signer_bytes(kps: &[&KeyPair]) -> Vec<[u8; VK_LEN]> {
        kps.iter()
            .map(|k| vk_bytes(&k.vk).try_into().expect("VK_LEN"))
            .collect()
    }

    #[test]
    fn digest_matches_the_pinned_vector() {
        // Fixed vectors computed independently with Python hashlib:
        //   blake2b(b"VC/checkpoint/1" + struct.pack("<Q", h) + data, 32)
        let data42: [u8; 32] = (0u8..32).collect::<Vec<u8>>().try_into().expect("32 B");
        assert_eq!(
            hex::encode(checkpoint_digest(42, &data42)),
            "a2902420f7ebde8814195e1098a9902d4e887986ff97421780dceef33884eb74",
            "checkpoint digest drifted from the pinned vector"
        );
        assert_eq!(
            hex::encode(checkpoint_digest(0, &[0u8; 32])),
            "0258d3258a065ac0fe432c0c95c304e1e90f32284bd88e1fb4e42c379cd31081",
            "checkpoint digest drifted from the pinned vector (height 0)"
        );
        // determinism: same inputs -> same digest; any change flips it
        assert_eq!(
            checkpoint_digest(42, &data42),
            checkpoint_digest(42, &data42)
        );
        assert_ne!(
            checkpoint_digest(43, &data42),
            checkpoint_digest(42, &data42)
        );
        let mut flipped = data42;
        flipped[31] ^= 1;
        assert_ne!(
            checkpoint_digest(42, &flipped),
            checkpoint_digest(42, &data42)
        );
    }

    #[test]
    fn signature_verifies_only_under_the_right_key_height_and_hash() {
        let a = keygen();
        let b = keygen();
        let hash = hex::encode([0x11u8; 32]);
        let cp = Checkpoint {
            height: 7,
            hash: hash.clone(),
            sigs: [(0u8, sign_cp(&a, 7, &hash))].into_iter().collect(),
        };
        let signers = signer_bytes(&[&a, &b]);
        validate_sigs(std::slice::from_ref(&cp), &signers)
            .expect("sig under the right vk verifies");
        assert_eq!(valid_sig_count(&cp, &signers), 1);

        // wrong vk: the same signature under a swapped key slot must not verify
        let wrong_signers = signer_bytes(&[&b, &a]);
        assert!(validate_sigs(std::slice::from_ref(&cp), &wrong_signers).is_err());

        // wrong height pinned in the checkpoint: digest mismatch
        let bad_height = Checkpoint {
            height: 8,
            ..cp.clone()
        };
        assert!(validate_sigs(&[bad_height], &signers).is_err());

        // wrong hash pinned: digest mismatch
        let bad_hash = Checkpoint {
            hash: hex::encode([0x22u8; 32]),
            ..cp.clone()
        };
        assert!(validate_sigs(&[bad_hash], &signers).is_err());

        // malformed hex hash rejected structurally
        let bad_hex = Checkpoint {
            hash: "nothex".into(),
            ..cp.clone()
        };
        assert!(validate_sigs(&[bad_hex], &signers).is_err());
    }

    #[test]
    fn quorum_2_of_3_finalizes_1_of_3_does_not() {
        let a = keygen();
        let b = keygen();
        let c = keygen();
        let signers = signer_bytes(&[&a, &b, &c]);
        let hash = hex::encode([0xabu8; 32]);
        let full = Checkpoint {
            height: 5,
            hash: hash.clone(),
            sigs: [(0u8, sign_cp(&a, 5, &hash)), (1u8, sign_cp(&b, 5, &hash))]
                .into_iter()
                .collect(),
        };
        verify_set(std::slice::from_ref(&full), &signers, 2).expect("2-of-3 is a quorum");
        assert_eq!(valid_sig_count(&full, &signers), 2);

        let single = Checkpoint {
            height: 5,
            hash: hash.clone(),
            sigs: [(0u8, sign_cp(&a, 5, &hash))].into_iter().collect(),
        };
        let err = verify_set(&[single.clone()], &signers, 2).unwrap_err();
        assert!(err.contains("not finalized"), "{err}");
        // structurally the single sig is still valid — the finalized flag is
        // a threshold question, not a validity one
        validate_sigs(&[single], &signers).expect("sig still valid");
        // a sig produced over another checkpoint's digest never counts
        let other = Checkpoint {
            height: 6,
            hash,
            sigs: [(
                0u8,
                sign_cp(
                    &c,
                    5,
                    "0000000000000000000000000000000000000000000000000000000000000000",
                ),
            )]
            .into_iter()
            .collect(),
        };
        assert_eq!(
            valid_sig_count(&other, &signers),
            0,
            "wrong digest invalidates the sig"
        );
    }

    #[test]
    fn duplicate_signer_index_counts_once() {
        let a = keygen();
        let b = keygen();
        let signers = signer_bytes(&[&a, &b]);
        let hash = hex::encode([0x33u8; 32]);
        let mut cp = Checkpoint {
            height: 9,
            hash: hash.clone(),
            sigs: Default::default(),
        };
        cp.sigs.insert(0u8, sign_cp(&a, 9, &hash));
        // a second "signature" from the SAME signer index cannot inflate the
        // quorum: the BTreeMap keeps exactly one slot per signer
        cp.sigs.insert(0u8, sign_cp(&a, 9, &hash));
        assert_eq!(cp.sigs.len(), 1);
        assert_eq!(valid_sig_count(&cp, &signers), 1);
        assert!(
            verify_set(std::slice::from_ref(&cp), &signers, 2).is_err(),
            "one signer never reaches 2-of-2"
        );
        cp.sigs.insert(1u8, sign_cp(&b, 9, &hash));
        verify_set(std::slice::from_ref(&cp), &signers, 2)
            .expect("now both distinct signers signed");
    }

    #[test]
    fn heights_must_strictly_increase_across_the_set() {
        let a = keygen();
        let signers = signer_bytes(&[&a]);
        let h1 = hex::encode([0x01u8; 32]);
        let h2 = hex::encode([0x02u8; 32]);
        let cp1 = Checkpoint {
            height: 5,
            hash: h1.clone(),
            sigs: [(0u8, sign_cp(&a, 5, &h1))].into_iter().collect(),
        };
        let cp2 = Checkpoint {
            height: 9,
            hash: h2.clone(),
            sigs: [(0u8, sign_cp(&a, 5, &h2))].into_iter().collect(),
        };
        verify_set(&[cp1.clone(), cp2], &signers, 1)
            .expect_err("cp2 sig is over the wrong digest height");
        // rebuild cp2 honestly over its own digest
        let cp2 = Checkpoint {
            height: 9,
            hash: h2.clone(),
            sigs: [(0u8, sign_cp(&a, 9, &h2))].into_iter().collect(),
        };
        verify_set(&[cp1.clone(), cp2.clone()], &signers, 1).expect("increasing heights ok");
        assert!(
            verify_set(&[cp2, cp1.clone()], &signers, 1).is_err(),
            "decreasing order rejected"
        );
        assert!(
            verify_set(&[cp1.clone(), cp1], &signers, 1).is_err(),
            "equal heights rejected"
        );
    }

    #[test]
    fn unknown_signer_index_and_bad_sig_are_rejected() {
        let a = keygen();
        let stray = keygen();
        let signers = signer_bytes(&[&a]);
        let hash = hex::encode([0x44u8; 32]);
        // signature attributed to signer 5, but only signer 0 is configured
        let cp = Checkpoint {
            height: 1,
            hash: hash.clone(),
            sigs: [(5u8, sign_cp(&stray, 1, &hash))].into_iter().collect(),
        };
        assert!(
            validate_sigs(&[cp], &signers).is_err(),
            "unknown signer index rejected"
        );
        // a real ML-DSA signature over the wrong message under a valid index
        let cp2 = Checkpoint {
            height: 1,
            hash,
            sigs: [(
                0u8,
                hex::encode(crate::addr::sign(&stray.sk, b"not the checkpoint digest")),
            )]
            .into_iter()
            .collect(),
        };
        assert!(
            validate_sigs(&[cp2], &signers).is_err(),
            "sig that fails verify rejected"
        );
    }
}
