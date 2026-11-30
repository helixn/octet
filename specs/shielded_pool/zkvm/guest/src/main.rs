#![no_main]

use risc0_zkvm::guest::env;
use vc_payment_relation::{check_v2, KIND_DEPOSIT, PUBLIC_LEN_V2, WITNESS_LEN, WITNESS_LEN_V2_DEPOSIT};

risc0_zkvm::guest::entry!(main);

fn main() {
    let mut public = [0u8; PUBLIC_LEN_V2];
    env::read_slice(&mut public);
    // The witness length depends on the journal kind; dispatch on public[1]
    // before reading, then run the shared v2 predicate.
    let decision = if public[1] == KIND_DEPOSIT {
        let mut witness = [0u8; WITNESS_LEN_V2_DEPOSIT];
        env::read_slice(&mut witness);
        check_v2(&public, &witness)
    } else {
        let mut witness = [0u8; WITNESS_LEN];
        env::read_slice(&mut witness);
        check_v2(&public, &witness)
    };
    // A verifier accepts only a successfully halted execution of this image.
    assert!(decision.is_ok(), "invalid VC payment");
    env::commit_slice(&public);
}
