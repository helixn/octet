//! U256 - a 256-bit unsigned integer, just large enough for exact chain
//! work accounting (docs/pow.md section 7): per-block PoW work
//! `floor(2^256 / target)` and its saturated sum across a chain.
//!
//! Little-endian limbs: `limbs[0]` holds bits 0..64. No external
//! dependencies - the node builds on a small, pinned crate tree.

use core::cmp::Ordering;
use core::ops::Not;

/// 256-bit unsigned integer, little-endian `[u64; 4]` limbs.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct U256([u64; 4]);

impl U256 {
    pub const ZERO: U256 = U256([0; 4]);
    pub const ONE: U256 = U256([1, 0, 0, 0]);
    pub const MAX: U256 = U256([u64::MAX; 4]);

    /// Decode a 32-byte big-endian value - a consensus target exactly as
    /// it appears in a block header.
    pub fn from_be_bytes(b: &[u8; 32]) -> U256 {
        let mut limbs = [0u64; 4];
        for i in 0..4 {
            let mut w = [0u8; 8];
            w.copy_from_slice(&b[8 * i..8 * i + 8]);
            limbs[3 - i] = u64::from_be_bytes(w);
        }
        U256(limbs)
    }

    pub fn is_zero(self) -> bool {
        self.0 == [0; 4]
    }

    /// `self + rhs` with the lost carry-out bit (the 2^256 weight).
    pub fn add_with_carry(self, rhs: U256) -> (U256, bool) {
        let mut out = [0u64; 4];
        let mut carry = 0u64;
        for i in 0..4 {
            let (s, c1) = self.0[i].overflowing_add(rhs.0[i]);
            let (s2, c2) = s.overflowing_add(carry);
            out[i] = s2;
            carry = (c1 as u64) + (c2 as u64);
        }
        (U256(out), carry != 0)
    }

    pub fn checked_add(self, rhs: U256) -> Option<U256> {
        let (s, c) = self.add_with_carry(rhs);
        (!c).then_some(s)
    }

    /// Saturating addition - cumulative chain work never wraps (the sums
    /// are compared, never fed back into consensus math).
    pub fn saturating_add(self, rhs: U256) -> U256 {
        self.checked_add(rhs).unwrap_or(U256::MAX)
    }

    /// Full 256/256 floor division: binary schoolbook long division,
    /// 256 shift-and-subtract steps over a (remainder, quotient) pair.
    /// The remainder stays below the divisor, so the shifted window may
    /// exceed 2^256 by one bit; the carry is folded into the compare and
    /// the modular subtraction below.
    ///
    /// Panics on a zero divisor: consensus never sees a zero target
    /// (`validate_block` enforces `solution <= target`, `next_target`
    /// floors at 1), but the invariant is asserted, not trusted.
    pub fn div_floor(self, rhs: U256) -> U256 {
        assert!(!rhs.is_zero(), "u256 division by zero");
        let mut q = U256::ZERO;
        let mut r = U256::ZERO;
        for i in (0..256).rev() {
            let bit = (self.0[i / 64] >> (i % 64)) & 1;
            let (r2, carry) = shl1_with(r, bit);
            q = shl1(q);
            // true window value is carry * 2^256 + r2; true >= rhs iff
            // the carry is set or the low word already wins the compare.
            if carry || r2.cmp_limbs(rhs) != Ordering::Less {
                // true - rhs < rhs < 2^256 always fits; modulo 2^256 that
                // is exactly `r2 - rhs` (the borrow-out carries into the
                // quotient bit set just below).
                r = r2.sub_limbs(rhs);
                q.0[0] |= 1;
            } else {
                r = r2;
            }
        }
        q
    }

    /// Modular `self - rhs` (borrow-out discarded - see `div_floor`).
    fn sub_limbs(self, rhs: U256) -> U256 {
        let mut out = [0u64; 4];
        let mut borrow = 0u64;
        for i in 0..4 {
            let (d, b1) = self.0[i].overflowing_sub(rhs.0[i]);
            let (d2, b2) = d.overflowing_sub(borrow);
            out[i] = d2;
            borrow = (b1 as u64) + (b2 as u64);
        }
        U256(out)
    }

    fn cmp_limbs(self, rhs: U256) -> Ordering {
        for i in (0..4).rev() {
            match self.0[i].cmp(&rhs.0[i]) {
                Ordering::Equal => continue,
                o => return o,
            }
        }
        Ordering::Equal
    }
}

fn shl1(v: U256) -> U256 {
    shl1_with(v, 0).0
}

fn shl1_with(v: U256, lsb: u64) -> (U256, bool) {
    (
        U256([
            (v.0[0] << 1) | lsb,
            (v.0[1] << 1) | (v.0[0] >> 63),
            (v.0[2] << 1) | (v.0[1] >> 63),
            (v.0[3] << 1) | (v.0[2] >> 63),
        ]),
        v.0[3] >> 63 == 1,
    )
}

impl Not for U256 {
    type Output = U256;
    fn not(self) -> U256 {
        U256([!self.0[0], !self.0[1], !self.0[2], !self.0[3]])
    }
}

impl Ord for U256 {
    fn cmp(&self, other: &U256) -> Ordering {
        self.cmp_limbs(*other)
    }
}

impl PartialOrd for U256 {
    fn partial_cmp(&self, other: &U256) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Exact per-block PoW work for a 32-byte big-endian consensus target:
/// `floor(2^256 / target)`.
///
/// Identity proof. Let N = 2^256 and let t >= 1. Bitwise NOT over 256
/// bits is the ones' complement, NOT(t) = (N - 1) - t, so
///
/// ```text
/// NOT(t) + 1 = (N - 1 - t) + 1 = N - t            (fits u256 since t >= 1)
/// floor((N - t) / t) = floor(N/t - 1)             (exact algebra: N/t - 1)
///                    = floor(N/t) - 1             (floor(x - 1) = floor(x) - 1, any real x)
/// ```
///
/// hence `floor(N / t) = (NOT(t) + 1) div t + 1`. QED - the right-hand
/// side uses only u256 ops and one 256/256 division.
///
/// Edge cases (no panics anywhere):
/// * `t = 0xff..ff` (all ones, the zero-difficulty genesis/testnet
///   target): NOT+1 = 1, 1 div t = 0, work = 1 exactly.
/// * `t = 0x00..01` (the retarget floor): work = 2^256, one step past
///   u256 - saturates to `U256::MAX` instead of wrapping.
/// * `t = 0x00..00`: unreachable in consensus (a zero target can never
///   be mined and `next_target` floors at 1) - returns `U256::MAX` so
///   the pre-validation fork-choice compare cannot panic on gossiped
///   garbage (the block itself is rejected by `validate_block` later).
pub fn work_for_target(target: &[u8; 32]) -> U256 {
    let t = U256::from_be_bytes(target);
    if t.is_zero() {
        return U256::MAX;
    }
    let numerator = (!t)
        .checked_add(U256::ONE)
        .expect("t >= 1 => NOT(t) + 1 = 2^256 - t fits u256");
    numerator.div_floor(t).saturating_add(U256::ONE)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t32(bytes: &[u8]) -> [u8; 32] {
        let mut t = [0u8; 32];
        t[..bytes.len()].copy_from_slice(bytes);
        t
    }

    fn t32_be_hex_prefix(hex_prefix: &str) -> [u8; 32] {
        // e.g. "3f" -> 0x3fff...ff (fill with 0xff), used for the ladder
        let mut t = [0xffu8; 32];
        t[0] = u8::from_str_radix(hex_prefix, 16).expect("hex");
        t
    }

    fn u256_from_u64(v: u64) -> U256 {
        U256([v, 0, 0, 0])
    }

    #[test]
    fn from_be_bytes_decodes_big_endian() {
        let one = U256::from_be_bytes(&t32(&[]));
        assert_eq!(one.0[3], 0);
        let mut b = [0u8; 32];
        b[31] = 7;
        assert_eq!(U256::from_be_bytes(&b), u256_from_u64(7));
        b[31] = 0;
        b[0] = 1; // 2^248 lives in the top limb, shifted up by 56
        let v = U256::from_be_bytes(&b);
        assert_eq!(v.0[3], 1u64 << 56);
        assert_eq!(v.0[0], 0);
        assert_eq!(U256::from_be_bytes(&[0xffu8; 32]), U256::MAX);
    }

    #[test]
    fn adds_compare_and_saturate() {
        assert_eq!(U256::MAX.checked_add(U256::ONE), None);
        assert_eq!(U256::MAX.saturating_add(U256::ONE), U256::MAX);
        assert_eq!(U256::MAX.saturating_add(U256::MAX), U256::MAX);
        assert_eq!(U256::MAX.checked_add(U256::ZERO), Some(U256::MAX));
        assert!(U256::ONE < U256([0, 0, 0, 1]));
        // the top limb decides first, low limbs are worth less than it
        assert!(U256([0, 0, 1, 0]) < U256([u64::MAX, u64::MAX, 0, u64::MAX]));
        assert!(U256([0, 1, 0, 0]) > U256([u64::MAX, 0, 0, 0]));
        let (s, c) = U256::MAX.add_with_carry(U256::ONE);
        assert_eq!((s, c), (U256::ZERO, true));
    }

    #[test]
    fn div_floor_matches_exact_quotients() {
        assert_eq!(U256::MAX.div_floor(U256::ONE), U256::MAX);
        assert_eq!(U256::MAX.div_floor(U256::MAX), U256::ONE);
        assert_eq!(U256::ONE.div_floor(U256::MAX), U256::ZERO);
        // floor((2^256-1) / 4) = 2^254 - 1
        assert_eq!(
            U256::MAX.div_floor(u256_from_u64(4)),
            U256([u64::MAX, u64::MAX, u64::MAX, (1u64 << 62) - 1])
        );
        // floor((2^256-1) / 2^128) = 2^128 - 1 — a divisor with an empty
        // low half exercises the shift-window carry path of the division
        let mut big = U256::ZERO;
        big.0[2] = 1;
        assert_eq!(U256::MAX.div_floor(big), U256([u64::MAX, u64::MAX, 0, 0]));
        // (2^256 - 1) / 3 = 0x5555...5555 exactly
        let three = u256_from_u64(3);
        let q = U256::MAX.div_floor(three);
        let mut expect = [0u64; 4];
        expect.fill(0x5555_5555_5555_5555);
        assert_eq!(q, U256(expect));
        // small integers: 14 / 3 = 4
        assert_eq!(u256_from_u64(14).div_floor(three), u256_from_u64(4));
        // division by zero is unreachable in consensus, asserted here
        assert!(std::panic::catch_unwind(|| U256::ONE.div_floor(U256::ZERO)).is_err());
    }

    #[test]
    fn work_all_ones_target_is_one() {
        // (a) zero-difficulty target 0xff..ff -> exactly 1
        assert_eq!(work_for_target(&[0xffu8; 32]), U256::ONE);
    }

    #[test]
    fn work_top_bit_target_is_two() {
        // (b) 0x7fff...ff = 2^255 - 1 -> floor(2^256 / (2^255 - 1)) = 2
        let mut t = [0xffu8; 32];
        t[0] = 0x7f;
        assert_eq!(work_for_target(&t), u256_from_u64(2));
    }

    #[test]
    fn work_distinguishes_targets_in_one_bucket() {
        // (c) the regression that motivated the fix: 0x3fff.. and 0x2000..
        // share two leading zero bits, so the old 2^lz quantization weighed
        // them identically. Exact work: 4 vs 8.
        let mut a = [0xffu8; 32];
        a[0] = 0x3f; // 2^254 - 1 -> floor(2^256 / (2^254 - 1)) = 4
        let mut b = [0u8; 32];
        b[0] = 0x20; // 2^253 -> exactly 8
        assert_eq!(work_for_target(&a), u256_from_u64(4));
        assert_eq!(work_for_target(&b), u256_from_u64(8));
        assert_ne!(work_for_target(&a), work_for_target(&b));
        // and the bucket tie really existed: equal leading zero bits
        assert_eq!(a[0].leading_zeros(), b[0].leading_zeros());
    }

    #[test]
    fn work_is_monotone_across_a_ladder() {
        // (d) t1 < t2 => work(t1) >= work(t2) across a 130-rung ladder,
        // strict at least once per bucket (floor(2^256/t) is a step
        // function, so monotonicity is non-strict by nature).
        fn shr1_be(t: &mut [u8; 32]) {
            let mut carry = 0u8;
            for byte in t.iter_mut() {
                let nc = *byte & 1;
                *byte = (*byte >> 1) | (carry << 7);
                carry = nc;
            }
        }
        let mut ladder: Vec<[u8; 32]> = Vec::new();
        let mut v = [0xffu8; 32];
        for k in 0..64u32 {
            ladder.push(v); // v = 2^(256-k) - 1 (bucket lz = k)
                            // bucket floor of the next rung: 2^(255-k), same bucket as
                            // v >> 1 but a different exact work value
            let mut b = [0u8; 32];
            b[(k / 8) as usize] |= 0x80 >> (k % 8);
            ladder.push(b);
            shr1_be(&mut v);
        }
        // the deep end: t = 2 (work 2^255) and t = 1 (saturating rung)
        let mut two = [0u8; 32];
        two[31] = 2;
        let mut one = [0u8; 32];
        one[31] = 1;
        ladder.push(two);
        ladder.push(one);
        ladder.push([0u8; 32]); // t = 0: sentinel MAX, unreachable in consensus
        let mut prev_t = Option::<U256>::None;
        let mut prev_w = Option::<U256>::None;
        let mut strict = 0usize;
        for t in &ladder {
            let tv = U256::from_be_bytes(t);
            let w = work_for_target(t);
            if let (Some(pt), Some(pw)) = (prev_t, prev_w) {
                assert!(tv < pt, "ladder must be strictly descending");
                assert!(w >= pw, "work must not decrease as target shrinks");
                if w > pw {
                    strict += 1;
                }
            }
            prev_t = Some(tv);
            prev_w = Some(w);
        }
        assert!(strict >= 64, "expected many strict steps, got {strict}");
        // exact rungs: floor(2^256 / (2^k - 1)) = 2^(256-k) for Mersenne t
        assert_eq!(work_for_target(&t32_be_hex_prefix("3f")), u256_from_u64(4));
        assert_eq!(work_for_target(&t32_be_hex_prefix("1f")), u256_from_u64(8));
    }

    #[test]
    fn work_saturates_at_the_extremes() {
        // (e) t = 1 has true work 2^256 - saturates, never wraps
        let mut one = [0u8; 32];
        one[31] = 1;
        assert_eq!(work_for_target(&one), U256::MAX);
        // t = 0 is unreachable in consensus; saturate, do not panic
        assert_eq!(work_for_target(&[0u8; 32]), U256::MAX);
        // tiny non-floor target: t = 2 -> exactly 2^255
        let mut two = [0u8; 32];
        two[31] = 2;
        let w = work_for_target(&two);
        assert_eq!(w.0, [0, 0, 0, 1u64 << 63]);
        // sums of saturated work stay at MAX (the chain fold uses
        // saturating_add, so a pathological chain cannot wrap work)
        let sum = (0..64).fold(U256::ZERO, |acc, _| acc.saturating_add(w));
        assert_eq!(sum.saturating_add(U256::MAX), U256::MAX);
        // floor(2^256 / 3) = 0x5555...5555 (exact, checks the division)
        let mut three = [0u8; 32];
        three[31] = 3;
        let mut expect = [0u64; 4];
        expect.fill(0x5555_5555_5555_5555);
        assert_eq!(work_for_target(&three), U256(expect));
    }
}
