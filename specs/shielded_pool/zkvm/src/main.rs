use std::fs::File;
use std::io::{Read, Write};
use std::path::Path;

use anyhow::{bail, ensure, Context, Result};
use bincode::Options;
use risc0_zkvm::{ExecutorEnv, InnerReceipt, LocalProver, Prover, ProverOpts, Receipt};
use vc_payment_relation::{check, check_v2, witness_len_v2, VERSION_V2, PUBLIC_LEN,
                          PUBLIC_LEN_V2, WITNESS_LEN};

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

/// Length is the format selector; v2 additionally pins its version byte.
fn read_payment(path: &Path) -> Result<(Vec<u8>, u8)> {
    let public = read_limited(path, PUBLIC_LEN_V2 as u64)?;
    match public.len() {
        PUBLIC_LEN => Ok((public, 1)),
        PUBLIC_LEN_V2 => {
            ensure!(public[0] == VERSION_V2, "expected v2 version byte");
            Ok((public, VERSION_V2))
        }
        _ => bail!("unexpected payment size"),
    }
}

fn read_witness(public: &[u8], version: u8, path: &Path) -> Result<Vec<u8>> {
    let size = if version == VERSION_V2 { witness_len_v2(public[1]) } else { WITNESS_LEN };
    read_exact_file(path, size)
}

/// The native predicate mirrors the guest program; running it before proving
/// fails fast on hostile fixture files.
fn check_statement(public: &[u8], witness: &[u8], version: u8) -> Result<()> {
    let decision = if version == VERSION_V2 {
        check_v2(public, witness)
    } else {
        check(public, witness)
    };
    decision.map_err(|reason| anyhow::anyhow!("payment rejected: {reason}"))
}

fn codec() -> impl Options {
    bincode::DefaultOptions::new()
        .with_fixint_encoding()
        .with_limit(MAX_RECEIPT)
        .reject_trailing_bytes()
}

fn verify(public: &[u8], receipt: &Receipt) -> Result<()> {
    ensure!(matches!(public.len(), PUBLIC_LEN | PUBLIC_LEN_V2), "invalid public statement length");
    ensure!(
        matches!(&receipt.inner, InnerReceipt::Succinct(_)),
        "expected a succinct STARK receipt"
    );
    ensure!(receipt.journal.bytes == public, "payment journal mismatch");
    receipt.verify(VC_PAY_GUEST_ID).context("invalid VC proof")
}

fn prove(public: &[u8], witness: &[u8], version: u8) -> Result<Receipt> {
    check_statement(public, witness, version)?;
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
        [cmd, directory] if cmd == "export-guest" => {
            let image = risc0_zkvm::compute_image_id(VC_PAY_GUEST_ELF)?;
            ensure!(image.as_words() == VC_PAY_GUEST_ID, "embedded guest image ID mismatch");
            let directory = Path::new(directory);
            std::fs::create_dir(directory)?;
            std::fs::write(directory.join("vc-pay-guest.bin"), VC_PAY_GUEST_ELF)?;
            std::fs::write(directory.join("image_id.txt"), format!("{image}\n"))?;
        }
        [cmd, tx, secret, target] if cmd == "prove" => {
            let (public, version) = read_payment(tx.as_ref())?;
            let witness = read_witness(&public, version, secret.as_ref())?;
            let receipt = prove(&public, &witness, version)?;
            let bytes = codec().serialize(&receipt)?;
            let path = Path::new(target);
            let directory = path.parent().filter(|p| !p.as_os_str().is_empty());
            let mut temp = tempfile::NamedTempFile::new_in(directory.unwrap_or(Path::new(".")))?;
            temp.write_all(&bytes)?;
            temp.persist_noclobber(path)?;
            println!("proof generated and verified ({} bytes)", bytes.len());
        }
        [cmd, tx, proof] if cmd == "verify" => {
            let (public, _) = read_payment(tx.as_ref())?;
            let receipt = codec().deserialize(&read_limited(proof.as_ref(), MAX_RECEIPT)?)?;
            verify(&public, &receipt)?;
            println!("valid proof for this payment");
        }
        _ => bail!("usage: vc-payment-proof export-guest DIRECTORY | prove PAYMENT WITNESS RECEIPT | verify PAYMENT RECEIPT"),
    }
    Ok(())
}
