//! Native differential-test driver. Input files must contain synthetic test data.
use std::env;
use std::fs::File;
use std::io::{self, Read};
use std::path::Path;
use std::process::ExitCode;
use vc_payment_relation::{check, PUBLIC_LEN, WITNESS_LEN};

fn read_input(path: &Path, limit: usize) -> io::Result<Vec<u8>> {
    let mut data = Vec::with_capacity(limit + 1);
    File::open(path)?
        .take((limit + 1) as u64)
        .read_to_end(&mut data)?;
    Ok(data)
}

fn main() -> ExitCode {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [public_path, witness_path] = args.as_slice() else {
        eprintln!("Usage: check_fixture PAYMENT_FILE WITNESS_FILE");
        return ExitCode::from(2);
    };
    let public = read_input(Path::new(public_path), PUBLIC_LEN);
    let witness = read_input(Path::new(witness_path), WITNESS_LEN);
    let (Ok(public), Ok(witness)) = (public, witness) else {
        eprintln!("Cannot read fixture files");
        return ExitCode::from(2);
    };
    if check(&public, &witness).is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
