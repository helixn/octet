//! A Linux-generated v2 transfer receipt exercised through the node verifier.
use vice_core::proof::{base64_encode, verify_pool_payment};

const PAYMENT: &[u8; 284] = include_bytes!("fixtures/tier3-transfer-v2/transfer_payment.bin");
const RECEIPT: &[u8] = include_bytes!("fixtures/tier3-transfer-v2/transfer_receipt.bin");

#[test]
fn genuine_transfer_requires_the_verifier() {
    let result = verify_pool_payment(&hex::encode(PAYMENT), &base64_encode(RECEIPT));
    #[cfg(feature = "zk")]
    assert_eq!(&result.expect("the pinned v2 guest must verify"), PAYMENT);
    #[cfg(not(feature = "zk"))]
    assert!(result.unwrap_err().contains("verification unavailable"));
}

#[cfg(feature = "zk")]
#[test]
fn genuine_receipt_is_bound_to_the_payment() {
    let encoded = base64_encode(RECEIPT);
    let mut payment = *PAYMENT;
    let fee_offset = payment.len() - size_of::<u64>();
    payment[fee_offset] ^= 1;
    assert!(verify_pool_payment(&hex::encode(payment), &encoded)
        .unwrap_err()
        .contains("journal"));
}

#[cfg(feature = "zk")]
#[test]
fn rejects_a_damaged_seal_and_a_truncated_receipt() {
    use bincode::Options;
    use risc0_zkvm::InnerReceipt;
    use vice_core::proof::decode_receipt_b64;

    let payment = hex::encode(PAYMENT);
    let mut receipt = decode_receipt_b64(&base64_encode(RECEIPT)).unwrap();
    let InnerReceipt::Succinct(succinct) = &mut receipt.inner else {
        panic!("expected the succinct transfer fixture");
    };
    let middle = succinct.seal.len() / 2;
    succinct.seal[middle] ^= 1;
    let damaged = bincode::DefaultOptions::new()
        .with_fixint_encoding()
        .serialize(&receipt)
        .unwrap();
    assert!(verify_pool_payment(&payment, &base64_encode(&damaged))
        .unwrap_err()
        .contains("invalid VC proof"));
    let truncated = &RECEIPT[..RECEIPT.len() - 1];
    assert!(verify_pool_payment(&payment, &base64_encode(truncated))
        .unwrap_err()
        .contains("malformed receipt"));
}
