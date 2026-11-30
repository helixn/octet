//! Private payment predicate shared by the native differential tests and the zkVM guest.
//! v1 (232-byte journal) stays frozen for historical vectors; v2 adds a fixed
//! 284-byte journal with a versioned header and a kind dispatch (SPEC-v2.md).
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

pub const VERSION_V2: u8 = 2;
pub const KIND_TRANSFER: u8 = 0;
pub const KIND_EXIT: u8 = 1;
pub const KIND_DEPOSIT: u8 = 2;
pub const PUBLIC_LEN_V2: usize = 4 + 8 * 32 + 3 * 8;
/// Deposit witness: note0, note1, spending_vk, nullifier_key, delivery_key_hash, signature.
pub const WITNESS_LEN_V2_DEPOSIT: usize = 2 * NOTE_LEN + KEY_LEN + 32 + 32 + SIGNATURE_LEN;

const ZERO_WORD: Word = [0u8; 32];

type Word = [u8; 32];

/// Kind-specific witness length of the v2 journal. Callers must dispatch on
/// the journal kind before reading a witness of this size.
pub const fn witness_len_v2(kind: u8) -> usize {
    match kind {
        KIND_DEPOSIT => WITNESS_LEN_V2_DEPOSIT,
        _ => WITNESS_LEN,
    }
}

/// Domain-separated digest: "VC/pool-research/1\0" ‖ (len32le ‖ field) per
/// (tag, fields). Public so the node's Tier-3 pool code can pin the exact
/// scope/leaf/branch/empty/envelope scheme without re-deriving it.
pub fn digest(tag: &[u8], fields: &[&[u8]]) -> Word {
    let mut hash = Blake2b::<U32>::new();
    Digest::update(&mut hash, b"VC/pool-research/1\0");
    for item in core::iter::once(&tag).chain(fields.iter()) {
        Digest::update(&mut hash, (item.len() as u32).to_le_bytes());
        Digest::update(&mut hash, item);
    }
    hash.finalize().into()
}

fn owner_id(scope: &Word, vk: &[u8], nk: &Word, delivery_hash: &Word) -> Word {
    digest(b"owner", &[scope, vk, &digest(b"nk", &[nk]), delivery_hash])
}

/// Constant-time Merkle path of a freshly read sibling sequence to a root.
fn merkle_root<'a>(scope: &Word, commitment: &Word, position: u32,
                   private: &mut Reader<'a>) -> Result<Word, &'static str> {
    let mut node = digest(b"leaf", &[scope, commitment]);
    for level in 0..DEPTH {
        let mut sibling = *private.take::<32>()?;
        let direction = Choice::from(((position >> level) & 1) as u8);
        for (left, right) in node.iter_mut().zip(sibling.iter_mut()) {
            u8::conditional_swap(left, right, direction);
        }
        node = digest(b"branch", &[scope, &node, &sibling]);
    }
    Ok(node)
}

/// Keyed spend tag: HMAC-BLAKE2b-256 over the spend-tag digest under nk.
fn check_nullifier(scope: &Word, nk: &Word, commitment: &Word, position: u32,
                   nullifier: &Word) -> Result<(), &'static str> {
    let tag_input = digest(b"spend-tag", &[scope, commitment, &u64::from(position).to_le_bytes()]);
    let mut mac = <Blake2bMac<U32> as Mac>::new_from_slice(nk).map_err(|_| "invalid key length")?;
    mac.update(&tag_input);
    mac.verify_slice(nullifier).map_err(|_| "incorrect nullifier")
}

fn check_signature(vk: &[u8], message: &Word, signature: &[u8]) -> Result<(), &'static str> {
    let signature = Signature::<MlDsa65>::try_from(signature).map_err(|_| "invalid signature encoding")?;
    let vk = EncodedVerifyingKey::<MlDsa65>::try_from(vk).map_err(|_| "invalid key encoding")?;
    VerifyingKey::decode(&vk).verify(message, &signature).map_err(|_| "invalid signature")
}

/// u64 values are range-checked by their encoding; sums use u128 so carries exist.
fn balanced(total: u64, parts: &[u64]) -> bool {
    let sum: u128 = parts.iter().map(|part| u128::from(*part)).sum();
    u128::from(total) == sum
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
    let owner = owner_id(scope, vk, nk, delivery_hash);
    if !bool::from(input.owner.ct_eq(&owner)) {
        return Err("incorrect owner");
    }

    let commitment = input.commitment(scope);
    let root = merkle_root(scope, &commitment, position, &mut private)?;
    if !bool::from(anchor.ct_eq(&root)) {
        return Err("incorrect membership path");
    }
    check_nullifier(scope, nk, &commitment, position, nullifier)?;

    let first = private.note()?;
    let second = private.note()?;
    if !bool::from(output0.ct_eq(&first.commitment(scope)) & output1.ct_eq(&second.commitment(scope))) {
        return Err("incorrect output openings");
    }
    if !balanced(input.value, &[first.value, second.value, fee]) {
        return Err("incorrect payment balance");
    }
    let message = digest(b"payment-intent", &[scope, anchor, nullifier, output0, envelope0,
                                              output1, envelope1, &fee.to_le_bytes()]);
    check_signature(vk, &message, private.take::<SIGNATURE_LEN>()?)
}

/// Check one v2 (version 2, 284-byte) journal against its kind-specific witness.
/// Kind dispatch happens before the witness is interpreted; the shared spend
/// machinery is identical to v1 apart from the payment-intent-v2 message tag.
pub fn check_v2(public: &[u8], witness: &[u8]) -> Result<(), &'static str> {
    if public.len() != PUBLIC_LEN_V2 {
        return Err("wrong payment length");
    }
    let mut tx = Reader(public);
    let version = tx.take::<1>()?[0];
    let kind = tx.take::<1>()?[0];
    let reserved = tx.take::<2>()?;
    let scope: &Word = tx.take()?;
    let anchor: &Word = tx.take()?;
    let nullifier: &Word = tx.take()?;
    let output0: &Word = tx.take()?;
    let envelope0: &Word = tx.take()?; // transfer binds it through the signed journal
    let output1: &Word = tx.take()?;
    let envelope1: &Word = tx.take()?;
    let exit_dest: &Word = tx.take()?;
    let exit_amount = u64::from_le_bytes(*tx.take()?);
    let deposit_total = u64::from_le_bytes(*tx.take()?);
    let fee = u64::from_le_bytes(*tx.take()?);
    if version != VERSION_V2 {
        return Err("not a v2 payment");
    }
    if kind > KIND_DEPOSIT {
        return Err("unknown payment kind");
    }
    if *reserved != [0, 0] {
        return Err("reserved bytes must be zero");
    }
    if output0 == output1 && *output0 != ZERO_WORD {
        return Err("duplicate output commitments");
    }
    // Spend kinds keep the v1 witness; the deposit witness carries two openings only.
    if witness.len() != witness_len_v2(kind) {
        return Err("wrong witness length");
    }
    match kind {
        KIND_TRANSFER => {
            if *exit_dest != ZERO_WORD || exit_amount != 0 || deposit_total != 0 {
                return Err("transfer carries transparent fields");
            }
            check_spend(public, scope, anchor, nullifier, output0, output1, None, fee, witness)
        }
        KIND_EXIT => {
            if *exit_dest == ZERO_WORD || exit_amount == 0 {
                return Err("exit destination and amount are required");
            }
            if *output1 != ZERO_WORD || *envelope1 != ZERO_WORD {
                return Err("exit has no second output");
            }
            if *output0 == ZERO_WORD || *envelope0 == ZERO_WORD {
                return Err("exit change slot must open a real note");
            }
            if deposit_total != 0 {
                return Err("exit carries a deposit amount");
            }
            // The change note is out0; out0.value + exit_amount + fee closes the input.
            check_spend(public, scope, anchor, nullifier, output0, output1, Some(exit_amount), fee, witness)
        }
        _ => {
            if *anchor != ZERO_WORD || *nullifier != ZERO_WORD || *exit_dest != ZERO_WORD || exit_amount != 0 {
                return Err("deposit carries spend fields");
            }
            if deposit_total == 0 {
                return Err("empty deposit");
            }
            check_deposit(public, scope, output0, output1, deposit_total, fee, witness)
        }
    }
}

/// Transfer and exit share one input, one Merkle path and one keyed nullifier.
/// The exit balance replaces the absent second output with the transparent
/// amount; its padded second note slot is read for layout but stays free,
/// since no note opens to 0^32.
fn check_spend(public: &[u8], scope: &Word, anchor: &Word, nullifier: &Word,
               output0: &Word, output1: &Word, exit_amount: Option<u64>,
               fee: u64, witness: &[u8]) -> Result<(), &'static str> {
    let mut private = Reader(witness);
    let input = private.note()?;
    let vk = private.take::<KEY_LEN>()?;
    let nk: &Word = private.take()?;
    let delivery_hash: &Word = private.take()?;
    let position = u32::from_le_bytes(*private.take()?);
    let owner = owner_id(scope, vk, nk, delivery_hash);
    if !bool::from(input.owner.ct_eq(&owner)) {
        return Err("incorrect owner");
    }

    let commitment = input.commitment(scope);
    let root = merkle_root(scope, &commitment, position, &mut private)?;
    if !bool::from(anchor.ct_eq(&root)) {
        return Err("incorrect membership path");
    }
    check_nullifier(scope, nk, &commitment, position, nullifier)?;

    let first = private.note()?;
    let second = private.note()?;
    let mut openings = output0.ct_eq(&first.commitment(scope));
    if exit_amount.is_none() {
        openings &= output1.ct_eq(&second.commitment(scope));
    }
    if !bool::from(openings) {
        return Err("incorrect output openings");
    }
    let parts = match exit_amount {
        None => [first.value, second.value, fee],
        Some(amount) => [first.value, amount, fee],
    };
    if !balanced(input.value, &parts) {
        return Err("incorrect payment balance");
    }
    let message = digest(b"payment-intent-v2", &[public]);
    check_signature(vk, &message, private.take::<SIGNATURE_LEN>()?)
}

/// Deposit pays the fee from transparent inputs outside the pool, so the two
/// note values must equal deposit_total exactly. The predicate leaves `fee`
/// free; the node's transparent balance rules tie it to the public inputs.
/// The caller has already enforced the zero fields and deposit_total > 0.
fn check_deposit(public: &[u8], scope: &Word, output0: &Word, output1: &Word,
                 deposit_total: u64, _fee: u64, witness: &[u8]) -> Result<(), &'static str> {
    let mut private = Reader(witness);
    let first = private.note()?;
    let second = private.note()?;
    let vk = private.take::<KEY_LEN>()?;
    let nk: &Word = private.take()?;
    let delivery_hash: &Word = private.take()?;
    let owner = owner_id(scope, vk, nk, delivery_hash);
    if !bool::from(first.owner.ct_eq(&owner) & second.owner.ct_eq(&owner)) {
        return Err("incorrect owner");
    }
    if !bool::from(output0.ct_eq(&first.commitment(scope)) & output1.ct_eq(&second.commitment(scope))) {
        return Err("incorrect output openings");
    }
    if !balanced(deposit_total, &[first.value, second.value]) {
        return Err("incorrect deposit total");
    }
    let message = digest(b"payment-intent-v2", &[public]);
    check_signature(vk, &message, private.take::<SIGNATURE_LEN>()?)
}
