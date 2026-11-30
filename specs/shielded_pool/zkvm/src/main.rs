use std::fs::File;
use std::io::{Read, Write};
use std::path::Path;

use anyhow::{bail, ensure, Context, Result};
use bincode::Options;
use risc0_zkvm::{ExecutorEnv, InnerReceipt, LocalProver, Prover, ProverOpts, Receipt};
use vc_payment_relation::{PUBLIC_LEN, WITNESS_LEN};

// Both constants come from the guest built with this verifier.
include!(concat!(env!("OUT_DIR"), "/methods.rs"));

// Local experiment's input budget. The network has its own block limits.
const MAX_RECEIPT: u64 = 16 * 1024 * 1024;

fn read_limited(path: &Path, max: u64) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    File::open(path)?.take(max + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= max, "file exceeds size limit");
    Ok(bytes)
}

fn read_exact_file(path: &Path, size: usize) -> Result<Vec<u8>> {
    let bytes = read_limited(path, size as u64)?;
    ensure!(bytes.len() == size, "unexpected input size");
    Ok(bytes)
}

fn codec() -> impl Options {
    bincode::DefaultOptions::new()
        .with_fixint_encoding()
        .with_limit(MAX_RECEIPT)
        .reject_trailing_bytes()
}

fn verify(public: &[u8], receipt: &Receipt) -> Result<()> {
    ensure!(public.len() == PUBLIC_LEN, "invalid public statement length");
    ensure!(
        matches!(&receipt.inner, InnerReceipt::Succinct(_)),
        "expected a succinct STARK receipt"
    );
    ensure!(receipt.journal.bytes == public, "payment journal mismatch");
    receipt.verify(VC_PAY_GUEST_ID).context("invalid VC proof")
}

fn prove(public: &[u8], witness: &[u8]) -> Result<Receipt> {
    let env = ExecutorEnv::builder()
        .write_slice(public)
        .write_slice(witness)
        .build()?;
    let opts = ProverOpts::succinct().with_dev_mode(false);
    let result = LocalProver::new("vc-local").prove_with_opts(env, VC_PAY_GUEST_ELF, &opts)?;
    verify(public, &result.receipt)?;
    Ok(result.receipt)
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    match args.as_slice() {
        [cmd, tx, secret, target] if cmd == "prove" => {
            let public = read_exact_file(tx.as_ref(), PUBLIC_LEN)?;
            let witness = read_exact_file(secret.as_ref(), WITNESS_LEN)?;
            let receipt = prove(&public, &witness)?;
            let bytes = codec().serialize(&receipt)?;
            let path = Path::new(target);
            let directory = path.parent().filter(|p| !p.as_os_str().is_empty());
            let mut temp = tempfile::NamedTempFile::new_in(directory.unwrap_or(Path::new(".")))?;
            temp.write_all(&bytes)?;
            temp.persist_noclobber(path)?;
            println!("proof generated and verified ({} bytes)", bytes.len());
        }
        [cmd, tx, proof] if cmd == "verify" => {
            let public = read_exact_file(tx.as_ref(), PUBLIC_LEN)?;
            let receipt = codec().deserialize(&read_limited(proof.as_ref(), MAX_RECEIPT)?)?;
            verify(&public, &receipt)?;
            println!("valid proof for this payment");
        }
        _ => bail!("usage: vc-payment-proof prove PAYMENT WITNESS RECEIPT | verify PAYMENT RECEIPT"),
    }
    Ok(())
}
