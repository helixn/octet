//! Private payment predicate shared by the native differential tests and the zkVM guest.
#![no_std]
#![forbid(unsafe_code)]

use blake2::digest::{consts::U32, Digest, Mac};
use blake2::{Blake2b, Blake2bMac};
use ml_dsa::{EncodedVerifyingKey, MlDsa65, Signature, Verifier, VerifyingKey};
use subtle::{Choice, ConditionallySelectable, ConstantTimeEq};

const DEPTH: usize = 32;
const KEY_LEN: usize = 1952;
const SIGNATURE_LEN: usize = 3309;
const NOTE_LEN: usize = 32 + 8 + 32;
pub const PUBLIC_LEN: usize = 7 * 32 + 8;
pub const WITNESS_LEN: usize = 3 * NOTE_LEN + KEY_LEN + 32 + 32 + 4 + 32 * DEPTH + SIGNATURE_LEN;

type Word = [u8; 32];

fn digest(tag: &[u8], fields: &[&[u8]]) -> Word {
    let mut hash = Blake2b::<U32>::new();
    Digest::update(&mut hash, b"VC/pool-research/1\0");
    for item in core::iter::once(&tag).chain(fields.iter()) {
        Digest::update(&mut hash, (item.len() as u32).to_le_bytes());
        Digest::update(&mut hash, item);
    }
    hash.finalize().into()
}

struct Reader<'a>(&'a [u8]);

impl<'a> Reader<'a> {
    fn take<const N: usize>(&mut self) -> Result<&'a [u8; N], &'static str> {
        let (field, rest) = self.0.split_first_chunk::<N>().ok_or("truncated field")?;
        self.0 = rest;
        Ok(field)
    }

    fn note(&mut self) -> Result<Note<'a>, &'static str> {
        Ok(Note {
            owner: self.take()?,
            value: u64::from_le_bytes(*self.take()?),
            randomness: self.take()?,
        })
    }
}

struct Note<'a> {
    owner: &'a Word,
    value: u64,
    randomness: &'a Word,
}

impl Note<'_> {
    fn commitment(&self, scope: &Word) -> Word {
        digest(b"note", &[scope, self.owner, &self.value.to_le_bytes(), self.randomness])
    }
}

/// Check exactly one private input and two ordered private outputs. The public
/// chain-state checks (scope, canonical anchor and unused nullifier) run separately.
pub fn check(public: &[u8], witness: &[u8]) -> Result<(), &'static str> {
    if public.len() != PUBLIC_LEN || witness.len() != WITNESS_LEN {
        return Err("wrong payment or witness length");
    }
    let mut tx = Reader(public);
    let scope: &Word = tx.take()?;
    let anchor: &Word = tx.take()?;
    let nullifier: &Word = tx.take()?;
    let output0: &Word = tx.take()?;
    let envelope0: &Word = tx.take()?;
    let output1: &Word = tx.take()?;
    let envelope1: &Word = tx.take()?;
    let fee = u64::from_le_bytes(*tx.take()?);
    if output0 == output1 {
        return Err("duplicate output commitments");
    }

    let mut private = Reader(witness);
    let input = private.note()?;
    let vk = private.take::<KEY_LEN>()?;
    let nk: &Word = private.take()?;
    let delivery_hash: &Word = private.take()?;
    let position = u32::from_le_bytes(*private.take()?);
    let owner = digest(b"owner", &[scope, vk, &digest(b"nk", &[nk]), delivery_hash]);
    if !bool::from(input.owner.ct_eq(&owner)) {
        return Err("incorrect owner");
    }

    let commitment = input.commitment(scope);
    let mut node = digest(b"leaf", &[scope, &commitment]);
    for level in 0..DEPTH {
        let mut sibling = *private.take::<32>()?;
        let direction = Choice::from(((position >> level) & 1) as u8);
        for (left, right) in node.iter_mut().zip(sibling.iter_mut()) {
            u8::conditional_swap(left, right, direction);
        }
        node = digest(b"branch", &[scope, &node, &sibling]);
    }
    if !bool::from(anchor.ct_eq(&node)) {
        return Err("incorrect membership path");
    }

    let tag_input = digest(b"spend-tag", &[scope, &commitment, &u64::from(position).to_le_bytes()]);
    let mut mac = <Blake2bMac<U32> as Mac>::new_from_slice(nk).map_err(|_| "invalid key length")?;
    mac.update(&tag_input);
    mac.verify_slice(nullifier).map_err(|_| "incorrect nullifier")?;

    let first = private.note()?;
    let second = private.note()?;
    if !bool::from(output0.ct_eq(&first.commitment(scope)) & output1.ct_eq(&second.commitment(scope))) {
        return Err("incorrect output openings");
    }
    if u128::from(input.value) != u128::from(first.value) + u128::from(second.value) + u128::from(fee) {
        return Err("incorrect payment balance");
    }
    let message = digest(b"payment-intent", &[scope, anchor, nullifier, output0, envelope0,
                                              output1, envelope1, &fee.to_le_bytes()]);
    let signature = Signature::<MlDsa65>::try_from(private.take::<SIGNATURE_LEN>()?.as_slice())
        .map_err(|_| "invalid signature encoding")?;
    let vk = EncodedVerifyingKey::<MlDsa65>::try_from(vk.as_slice()).map_err(|_| "invalid key encoding")?;
    VerifyingKey::decode(&vk).verify(&message, &signature).map_err(|_| "invalid signature")
}
