//! Golden vectors for the RESERVE emission split (docs/pow.md §7.2).
//! Pins the EXACT wire shape of a post-activation coinbase output set so
//! Python-side tools (cuda miner, gpu_miner.py, the wallet) can pin the
//! same construction. Any change here is a consensus-visible change.
use vice_core::addr::blake2b_256;
use vice_core::params::{reserve_share, subsidy_at, Params};
use vice_core::tx::TxOut;

const RESERVE_DIGEST: &str = "13885e3b6b10efe6dc656f7041897e544898f8a17a4bc66e0d7bad47a333ccfa";
const MINER_DIGEST: &str = "5892742d0c386205ec304d5071b70177493c531eb7f1d2d15c82fb52e263264a";

fn pinned_params(subsidy: u64, bps: u16) -> Params {
    let mut p = Params {
        subsidy,
        reserve_bps: bps,
        reserve_activation_height: 0,
        ..vice_core::TESTNET
    };
    let raw = hex::decode(RESERVE_DIGEST).expect("hex");
    p.reserve_address.copy_from_slice(&raw);
    p
}

/// The digest literals themselves: BLAKE2b-256 of the pinned pre-images
/// (a Python tool reproduces them with hashlib.blake2b(digest_size=32)).
#[test]
fn pinned_digest_literals() {
    assert_eq!(
        hex::encode(blake2b_256(b"octet-reserve-v1")),
        RESERVE_DIGEST
    );
    assert_eq!(
        hex::encode(blake2b_256(b"octet-vector-miner")),
        MINER_DIGEST
    );
}

/// Share table: floor(subsidy * bps / 10000), dust implicitly to the miner.
#[test]
fn pinned_share_table() {
    let at = |subsidy: u64, bps: u16| reserve_share(&pinned_params(subsidy, bps), 1);
    assert_eq!(at(10, 0), 0); // bps 0 — disabled
    assert_eq!(at(10, 1000), 1); // 10% of 10
    assert_eq!(at(10, 2500), 2); // 25% of 10 = 2.5 -> floor 2
    assert_eq!(at(999, 1000), 99); // 99.9 -> 99 (0.9 dust to miner)
    assert_eq!(at(1, 1000), 0); // 0.1 -> 0: miner keeps everything
    assert_eq!(at(7, 2500), 1); // 1.75 -> 1
    assert_eq!(at(10, 10000), 10); // clamp: full subsidy to reserve
    assert_eq!(at(10, u16::MAX), 10); // misconfigured bps also clamps
                                      // pre-activation is always 0 (old rule)
    let late = Params {
        reserve_activation_height: 5,
        ..pinned_params(10, 1000)
    };
    assert_eq!(reserve_share(&late, 4), 0);
    assert_eq!(reserve_share(&late, 5), 1);
}

/// GOLDEN SHAPE: the post-activation coinbase outputs as serialized by the
/// node's template ([miner first, reserve second]). Byte-exact JSON —
/// `note_commit: null` is part of the historical wire shape, `pool_out`
/// is skipped when absent.
#[test]
fn golden_coinbase_outputs_post_activation() {
    let p = pinned_params(10, 1000);
    let subsidy = subsidy_at(&p, 1); // 10
    let share = reserve_share(&p, 1); // 1
    assert_eq!(share, 1);
    let outputs = vec![
        TxOut {
            commit: MINER_DIGEST.to_string(),
            amount: subsidy - share, // 9 — the dust rule keeps it at the miner
            note_commit: None,
            pool_out: None,
        },
        TxOut {
            commit: RESERVE_DIGEST.to_string(),
            amount: share,
            note_commit: None,
            pool_out: None,
        },
    ];
    assert_eq!(
        serde_json::to_string(&outputs).expect("serialize"),
        format!(
            "[{{\"commit\":\"{MINER_DIGEST}\",\"amount\":9,\"note_commit\":null}},\
             {{\"commit\":\"{RESERVE_DIGEST}\",\"amount\":1,\"note_commit\":null}}]"
        ),
        "the post-activation coinbase output shape drifted"
    );
}

/// GOLDEN SHAPE with odd subsidy (999) — pins the dust-to-miner rule:
/// floor(999*1000/10000) = 99 to the reserve, 900 (incl. dust 0.9 VC) to
/// the miner.
#[test]
fn golden_coinbase_outputs_odd_subsidy() {
    let p = pinned_params(999, 1000);
    let share = reserve_share(&p, 1);
    assert_eq!(share, 99);
    let outputs = vec![
        TxOut {
            commit: MINER_DIGEST.to_string(),
            amount: 999 - share,
            note_commit: None,
            pool_out: None,
        },
        TxOut {
            commit: RESERVE_DIGEST.to_string(),
            amount: share,
            note_commit: None,
            pool_out: None,
        },
    ];
    assert_eq!(
        serde_json::to_string(&outputs).expect("serialize"),
        format!(
            "[{{\"commit\":\"{MINER_DIGEST}\",\"amount\":900,\"note_commit\":null}},\
             {{\"commit\":\"{RESERVE_DIGEST}\",\"amount\":99,\"note_commit\":null}}]"
        )
    );
}
