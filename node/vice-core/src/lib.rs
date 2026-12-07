//! Vice City consensus core — OctetHash light-path verification, addresses,
//! transactions, blocks and chain validation.
//!
//! The reference oracle is `reference/octet_ref.py`; this crate must match it
//! bit-for-bit. The committed vector snapshots (`tests/vectors/`,
//! `tests/fullscale/`) are the acceptance gate — see the tests directory.
pub mod addr;
pub mod checkpoint;
pub mod notes;
pub mod offers;
pub mod params;
pub mod pool;
pub mod pow;
pub mod proof;
pub mod tx;
pub mod u256;

pub use addr::{keygen, vc_address};
pub use checkpoint::{checkpoint_digest, validate_sigs, verify_set, Checkpoint};
pub use notes::{NoteMerkleTree, NoteOpening, nullifier as note_nullifier,
                note_commit as note_commit_pub, verify_merkle_path};
pub use params::{Params, MAINNET, TESTNET};
pub use pool::{PoolPlan, PoolState, PoolTree, pool_scope,
               validate_parcel, PARCEL_LEN};
pub use pow::{block_seed, epoch_seed, gen_cache, solve, verify, Profile,
              FULL_SCALE, TEST_PROFILE};
pub use proof::verify_pool_payment;
pub use tx::{coinbase_prev_txid, parse_coinbase_height, validate_block,
             Block, BlockHeader, Transaction, TxIn, TxOut, UtxoSet};
pub use u256::{work_for_target, U256};
