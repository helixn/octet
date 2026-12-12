//! Consensus parameters. Testnet runs the fast TEST_PROFILE so CPU mining is
//! viable for proof-of-life; mainnet uses the v0.3 genesis (FULL_SCALE 4 GiB,
//! docs/pow.md §10.1). Economics are TESTNET-only values — mainnet emission
//! goes through pow-spec-review before genesis.
use crate::pow::{Profile, FULL_SCALE, TEST_PROFILE};

#[derive(Clone, Copy, Debug)]
pub struct Params {
    pub profile: Profile,
    /// Difficulty target: solution (32 B, big-endian) must be <= target.
    pub target: [u8; 32],
    pub subsidy: u64,
    pub halving_interval: u64,
    pub block_time_secs: u64,
    /// Retarget window: difficulty updates every N blocks (deterministic,
    /// chain-derived). MUST be >= 1 (1 = per-block retarget; 0 is invalid —
    /// template and validation disagree at 0).
    pub retarget_interval: u64,
    pub max_block_bytes: usize,
    /// Emission share diverted to the network RESERVE at/after
    /// `reserve_activation_height`, in basis points (10000 = 100%).
    /// Default 300 = 3%. Must be <= 10000; the reserve share is clamped
    /// to the block subsidy regardless (so the miner side never underflows).
    pub reserve_bps: u16,
    /// Reserve payout lock: the transparent commit digest (BLAKE2b-256(vk))
    /// — the exact same address encoding as any regular VC payout output
    /// (`TxOut.commit`); the vc1… form is bech32m over this same digest.
    /// The genesis default is the all-zero digest (no vk maps to it — an
    /// unspendable placeholder): operators MUST override it (vicd
    /// --reserve-address) before activating the split.
    pub reserve_address: [u8; 32],
    /// First height at which the reserve split is consensus-enforced.
    /// Below it every block validates by the old rule (100% to miner), so
    /// existing chains stay byte-compatible. Default u64::MAX = dormant:
    /// a running testnet flips it only when all nodes agree on the same
    /// value (docs/pow.md §7.2).
    pub reserve_activation_height: u64,
}

/// Mainnet v0.3 genesis: 4 GiB profile, subsidy 10 VC, halving ~1 year.
/// ⚠ KNOWN PHASE-2 GAP (gate review K5): the target below is zero-difficulty.
/// DO NOT LAUNCH MAINNET until the retarget (Phase 2d+) replaces it.
pub const MAINNET: Params = Params {
    profile: FULL_SCALE,
    target: [0xffu8; 32], // ⚠ zero difficulty — retarget required before launch
    subsidy: 10,
    halving_interval: 262_800,
    block_time_secs: 120,
    retarget_interval: 10,
    max_block_bytes: 1_048_576,
    reserve_bps: 300,
    reserve_address: [0u8; 32], // placeholder — override before activation
    reserve_activation_height: u64::MAX, // dormant until operators flip it
};

/// Testnet: fast profile, everything allowed — this is a playground.
pub const TESTNET: Params = Params {
    profile: TEST_PROFILE,
    target: [0xffu8; 32],
    subsidy: 10,
    halving_interval: 262_800,
    block_time_secs: 120,
    retarget_interval: 10,
    max_block_bytes: 1_048_576,
    reserve_bps: 300,
    reserve_address: [0u8; 32], // placeholder — override before activation
    reserve_activation_height: u64::MAX, // dormant until operators flip it
};

/// Subsidy at a given height (halving, pow.md §7 follow-up).
pub fn subsidy_at(p: &Params, height: u64) -> u64 {
    let halvings = height / p.halving_interval;
    p.subsidy.saturating_sub(halvings.min(63))
}

/// Reserve share of a block's subsidy at a given height (docs/pow.md §7.2).
/// Returns 0 below `reserve_activation_height` (old rule: 100% to the miner)
/// and `floor(subsidy * reserve_bps / 10000)` at/after it, clamped to the
/// subsidy. The integer remainder (dust) therefore belongs to the MINER by
/// construction: `miner_share = subsidy − reserve_share`.
pub fn reserve_share(p: &Params, height: u64) -> u64 {
    if height < p.reserve_activation_height {
        return 0;
    }
    let subsidy = subsidy_at(p, height);
    let share = (subsidy as u128 * p.reserve_bps as u128 / 10_000) as u64;
    share.min(subsidy)
}

/// Difficulty retarget (Phase 2d, §9): per-block adjustment clamped to ±4x.
/// Target is a 32-byte big-endian integer; "harder" = numerically smaller.
/// The ratio actual/expected is quantized to {4x, 2x, 1x} via exact bit
/// shifts on the 256-bit value — no big-num dependency, no rounding drift.
pub fn next_target(prev_target: &[u8; 32], actual_secs: u64,
                   expected_secs: u64) -> [u8; 32] {
    let mut out = *prev_target;
    if expected_secs == 0 || actual_secs == 0 {
        return out;
    }
    let levels: u32 = if actual_secs > expected_secs {
        match actual_secs / expected_secs {
            1 => 0,
            2..=3 => 1,
            _ => 2, // 4x+ — clamp at 2 levels (=4x)
        }
    } else if expected_secs > actual_secs {
        match expected_secs / actual_secs {
            1 => 0,
            2..=3 => 1,
            _ => 2,
        }
    } else {
        0
    };
    if levels == 0 {
        return out;
    }
    let bits = levels; // 1 level = 1 bit = 2x; 2 levels = 2 bits = 4x
    // bit array, MSB first: bit[i] has weight 2^(255-i)
    let bit = |v: &[u8; 32], i: usize| (v[i / 8] >> (7 - i % 8)) & 1 == 1;
    let mut next = [0u8; 32];
    if actual_secs > expected_secs {
        // easier = multiply by 2^bits: bit moves toward MSB, top bits drop
        // (natural saturation: an already-max target stays ~max)
        for i in 0..256 - bits as usize {
            if bit(prev_target, i + bits as usize) {
                next[i / 8] |= 1 << (7 - i % 8);
            }
        }
    } else {
        // harder = divide by 2^bits: zeros enter from the MSB side
        for i in bits as usize..256 {
            if bit(prev_target, i - bits as usize) {
                next[i / 8] |= 1 << (7 - i % 8);
            }
        }
        // difficulty floor: never divide the target to zero — the smallest
        // valid target is 0x0000…0001 (a chain at target 0 can never mine)
        if next == [0u8; 32] {
            let mut floor = [0u8; 32];
            floor[31] = 1;
            return floor;
        }
    }
    out = next;
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Split math: floor division, dust to the miner, bps 0/1000/2500,
    /// odd subsidies from the halving schedule, and the MAX/0 activation
    /// edges. The clamp only matters for a misconfigured bps > 10000.
    #[test]
    fn reserve_split_rounding_and_edges() {
        let base = Params {
            // The matrix pins the MECHANISM at 10%: chain defaults are
            // policy (see default_reserve_share_is_three_percent below).
            reserve_bps: 1000,
            reserve_activation_height: 0,
            ..TESTNET
        };
        // 10% of the standard 10 VC subsidy: exactly 1 VC to the reserve
        let share = reserve_share(&base, 1);
        assert_eq!(share, 1, "10% of 10 = 1");
        assert_eq!(subsidy_at(&base, 1) - share, 9, "miner keeps 9");
        // bps 0 disables the diversion at any height
        let off = Params { reserve_bps: 0, ..base };
        assert_eq!(reserve_share(&off, 100), 0);
        // 25% of 10 = 2.5 -> floor 2; the 0.5 dust stays with the miner
        let q25 = Params { reserve_bps: 2500, ..base };
        assert_eq!(reserve_share(&q25, 1), 2);
        assert_eq!(subsidy_at(&q25, 1) - reserve_share(&q25, 1), 8);
        // odd subsidy (post-halving): 7 VC at 25% = 1.75 -> 1, miner 6
        let odd_h = TESTNET.halving_interval * 3; // subsidy 7
        assert_eq!(subsidy_at(&q25, odd_h), 7);
        assert_eq!(reserve_share(&q25, odd_h), 1);
        // tiny subsidy: 1 VC at 10% = 0.1 -> 0 (miner keeps everything)
        let tiny_h = TESTNET.halving_interval * 9; // subsidy 1
        assert_eq!(reserve_share(&base, tiny_h), 0);
        // generic rounding: floor(1048576*1000/10000) checked via u128 math
        let big = Params { subsidy: 1_048_576, ..base };
        assert_eq!(reserve_share(&big, 1), 104_857); // .6 truncated
        // clamp: a misconfigured bps can never exceed the subsidy
        let over = Params { reserve_bps: u16::MAX, ..base };
        assert_eq!(reserve_share(&over, 1), 10);
        // activation boundary: below -> 0 (old rule), at/after -> split
        let late = Params { reserve_activation_height: 10, ..base };
        assert_eq!(reserve_share(&late, 9), 0, "pre-activation: old rule");
        assert_eq!(reserve_share(&late, 10), 1, "activation block splits");
        assert_eq!(reserve_share(&late, 11), 1);
    }

    /// Chain policy: both network constants divert 3% of the subsidy, and
    /// the share rounds down (dust to the miner): 10 -> {10, 0}, 100 -> {97, 3}.
    #[test]
    fn default_reserve_share_is_three_percent() {
        assert_eq!(MAINNET.reserve_bps, 300);
        assert_eq!(TESTNET.reserve_bps, 300);
        let p = Params {
            reserve_activation_height: 0,
            ..TESTNET
        };
        assert_eq!(reserve_share(&p, 1), 0, "3% of 10 = 0.3 -> dust to miner");
        let hundred = Params {
            subsidy: 100,
            reserve_activation_height: 0,
            ..TESTNET
        };
        assert_eq!(reserve_share(&hundred, 1), 3, "3% of 100 = 3");
        assert_eq!(subsidy_at(&hundred, 1) - reserve_share(&hundred, 1), 97);
    }

    #[test]
    fn fast_blocks_tighten_target() {
        let mut start = [0xffu8; 32];
        start[0] = 0xff;
        start[1] = 0xff; // ~max target
        let next = next_target(&start, 30, 120); // 4x too fast -> harder (>>2)
        assert!(next < start, "target must shrink (harder)");
        assert_eq!(next[0], 0x3f, "4x = top byte >>2");
        assert_eq!(next[1], 0xff, "carry fills the second byte");
    }

    #[test]
    fn slow_blocks_loosen_target() {
        let mut start = [0xffu8; 32];
        start[0] = 0x3f; // far below max
        let next = next_target(&start, 480, 120); // 4x too slow -> easier
        assert!(next > start, "target must grow (easier)");
        assert_eq!(next[0], 0xff, "<<2 saturates the top byte toward max");
    }

    #[test]
    fn on_time_blocks_keep_target() {
        let start = [0xaau8; 32];
        assert_eq!(next_target(&start, 120, 120), start);
        assert_eq!(next_target(&start, 121, 120), start);
        assert_eq!(next_target(&start, 119, 120), start);
    }

    #[test]
    fn difficulty_floor_never_zero_target() {
        let mut start = [0u8; 32];
        start[31] = 1; // smallest valid target
        let next = next_target(&start, 1, 120); // way too fast -> harder
        assert_eq!(next, start, "floor: smallest target must not divide to 0");
    }

    #[test]
    fn clamp_at_max_difficulty_floor() {
        // target already tiny: harder request must not underflow
        let mut start = [0xffu8; 32];
        start[0] = 0x00;
        start[1] = 0x01;
        let next = next_target(&start, 1, 120);
        assert!(next <= start);
    }
}
