//! Native differential-test driver. Input files must contain synthetic test data.
use std::env;
use std::ffi::OsStr;
use std::fs::File;
use std::io::{self, Read};
use std::path::Path;
use std::process::ExitCode;
use vc_payment_relation::{check, check_v2, PUBLIC_LEN, PUBLIC_LEN_V2, WITNESS_LEN};

fn read_input(path: &Path, limit: usize) -> io::Result<Vec<u8>> {
    let mut data = Vec::with_capacity(limit + 1);
    File::open(path)?
        .take((limit + 1) as u64)
        .read_to_end(&mut data)?;
    Ok(data)
}

fn main() -> ExitCode {
    let mut v2 = false;
    let mut files = Vec::new();
    for arg in env::args_os().skip(1) {
        if arg == OsStr::new("--v2") {
            v2 = true;
        } else {
            files.push(arg);
        }
    }
    let [public_path, witness_path] = files.as_slice() else {
        eprintln!("Usage: check_fixture [--v2] PAYMENT_FILE WITNESS_FILE");
        return ExitCode::from(2);
    };
    // The v1 journal has no header; length alone separates the two formats.
    // WITNESS_LEN bounds both, since the v2 deposit witness is shorter.
    let public = read_input(Path::new(public_path), if v2 { PUBLIC_LEN_V2 } else { PUBLIC_LEN });
    let witness = read_input(Path::new(witness_path), WITNESS_LEN);
    let (Ok(public), Ok(witness)) = (public, witness) else {
        eprintln!("Cannot read fixture files");
        return ExitCode::from(2);
    };
    let decision = if v2 { check_v2(&public, &witness) } else { check(&public, &witness) };
    if decision.is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
