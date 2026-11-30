#![no_main]

use risc0_zkvm::guest::env;
use vc_payment_relation::{check, PUBLIC_LEN, WITNESS_LEN};

risc0_zkvm::guest::entry!(main);

fn main() {
    let mut public = [0u8; PUBLIC_LEN];
    let mut witness = [0u8; WITNESS_LEN];
    env::read_slice(&mut public);
    env::read_slice(&mut witness);
    // A verifier accepts only a successfully halted execution of this image.
    assert!(check(&public, &witness).is_ok(), "invalid VC payment");
    env::commit_slice(&public);
}
