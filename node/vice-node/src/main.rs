//! vicd — Vice City node CLI. All logic lives in the `vice_node` lib crate.
//! Subcommand tree: `vicd [node flags…]` runs the node;
//! `vicd checkpoint …` is the signer/operator tool (message / sign / submit).
use std::io::Read;
use std::net::TcpStream;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

const DEFAULT_RPC: &str = "127.0.0.1:9332";

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    if argv.first().map(String::as_str) == Some("checkpoint") {
        let code = checkpoint_cli(&argv[1..]);
        std::process::exit(code);
    }
    let mut datadir =
        PathBuf::from(std::env::var("APPDATA").unwrap_or_else(|_| ".".into()))
            .join("ViceCity")
            .join("node");
    let mut rpc_port: u16 = 9332;
    let mut p2p_port: u16 = 9333;
    let mut peers: Vec<String> = Vec::new();
    let mut miner_commit = String::new();
    let mut mainnet = false;
    let mut dev_pool_no_verify = false;
    let mut reserve_address: Option<String> = None;
    let mut reserve_activation: Option<u64> = None;
    let mut checkpoint_keys: Option<PathBuf> = None;
    let mut args = argv.into_iter();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--datadir" => {
                datadir = PathBuf::from(args.next().unwrap_or_default())
            }
            "--rpc-port" => {
                rpc_port = args.next().and_then(|v| v.parse().ok()).unwrap_or(9332)
            }
            "--p2p-port" => {
                p2p_port = args.next().and_then(|v| v.parse().ok()).unwrap_or(9333)
            }
            "--peer" => peers.push(args.next().unwrap_or_default()),
            "--miner-commit" => miner_commit = args.next().unwrap_or_default(),
            "--mainnet" => mainnet = true,
            "--dev-pool-no-verify" => dev_pool_no_verify = true,
            // Network RESERVE overrides (docs/pow.md §7.2). The address
            // accepts a vc1… address or a 64-hex commit digest; ALL nodes
            // must agree on these values — they are consensus parameters.
            "--reserve-address" => {
                reserve_address = Some(args.next().unwrap_or_default())
            }
            "--reserve-activation-height" => {
                match args.next().and_then(|v| v.parse::<u64>().ok()) {
                    Some(h) => reserve_activation = Some(h),
                    None => {
                        eprintln!("--reserve-activation-height needs a \
                                   non-negative integer");
                        std::process::exit(2);
                    }
                }
            }
            "--checkpoint-keys" => {
                checkpoint_keys = Some(PathBuf::from(args.next().unwrap_or_default()))
            }
            _ => {}
        }
    }
    if mainnet && dev_pool_no_verify {
        eprintln!("--dev-pool-no-verify is limited to testnet");
        std::process::exit(2);
    }
    let mut params = if mainnet { vice_core::MAINNET } else { vice_core::TESTNET };
    if let Some(raw) = &reserve_address {
        // accept a vc1… address (decoded to its commit digest) or a raw
        // 64-hex commit — both are the same address encoding
        let digest = match vice_core::addr::vc_commit_from_address(raw) {
            Some(d) => Some(d),
            None if raw.len() == 64 => hex::decode(raw).ok()
                .and_then(|b| <[u8; 32]>::try_from(b).ok()),
            _ => None,
        };
        match digest {
            Some(d) => params.reserve_address = d,
            None => {
                eprintln!("--reserve-address: not a vc1… address or 64-hex commit");
                std::process::exit(2);
            }
        }
    }
    if let Some(h) = reserve_activation {
        params.reserve_activation_height = h;
    }
    if miner_commit.is_empty() {
        let kp = vice_core::addr::keygen();
        let vk = vice_core::addr::vk_bytes(&kp.vk);
        miner_commit = hex::encode(vice_core::addr::commit_of_vk(&vk));
        println!("node coinbase address: {}", vice_core::addr::vc_address(&vk));
    }
    let peers_path = datadir.join("peers.txt");
    if peers_path.exists() {
        for line in std::fs::read_to_string(&peers_path).expect("peers").lines() {
            if !line.trim().is_empty() {
                peers.push(line.trim().to_string());
            }
        }
    }
    // checkpoint finality config: a JSON file
    //   {"signers": ["<hex ML-DSA-65 vk>", …], "threshold": N}
    // If the path is absent the feature is inert (zero signers: every
    // checkpoint submission is rejected; deep-reorg cap still applies).
    let mut ck_signers: Vec<String> = Vec::new();
    let mut ck_threshold: usize = 0;
    if let Some(path) = &checkpoint_keys {
        if path.exists() {
            let raw = match std::fs::read_to_string(path) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("--checkpoint-keys: cannot read {}: {e}", path.display());
                    std::process::exit(2);
                }
            };
            match serde_json::from_str::<serde_json::Value>(&raw) {
                Ok(v) => {
                    ck_signers = v["signers"].as_array()
                        .map(|a| a.iter().filter_map(|s| s.as_str().map(str::to_string)).collect())
                        .unwrap_or_default();
                    ck_threshold = v["threshold"].as_u64().unwrap_or(0) as usize;
                }
                Err(e) => {
                    eprintln!("--checkpoint-keys: bad JSON in {}: {e}", path.display());
                    std::process::exit(2);
                }
            }
        } else {
            eprintln!(
                "--checkpoint-keys: {} not found — checkpoint finality is inert",
                path.display()
            );
        }
    }
    println!(
        "vicd: Vice City node | network: {} | datadir: {}",
        if mainnet { "mainnet" } else { "testnet" },
        datadir.display()
    );
    if params.reserve_bps > 0 {
        println!(
            "reserve: {} bps -> {} starting at height {}",
            params.reserve_bps,
            vice_core::addr::vc_address_from_commit(&params.reserve_address),
            params.reserve_activation_height,
        );
    }
    let node = vice_node::node::NodeState::open_cfg(
        params, datadir, miner_commit, peers, dev_pool_no_verify,
        ck_signers, ck_threshold,
    )
        .unwrap_or_else(|error| {
            eprintln!("cannot open node: {error}");
            std::process::exit(1);
        });
    if dev_pool_no_verify {
        eprintln!("Testnet dry run: pool receipt verification is disabled.");
    }
    let state = Arc::new(Mutex::new(node));
    vice_node::NodeState::start_p2p(Arc::clone(&state), p2p_port);
    let sync_state = Arc::clone(&state);
    std::thread::spawn(move || loop {
        std::thread::sleep(std::time::Duration::from_secs(15));
        let mut st = sync_state.lock().expect("lock");
        // sync_once also fetches peers' checkpoint sets (VC/checkpoint/1)
        st.sync_once();
    });
    vice_node::rpc_loop(state, rpc_port);
}

// ---- vicd checkpoint --------------------------------------------------------
// Operator/signer tooling for VC/checkpoint/1 finality. The secret key is
// only ever READ here — never echoed. All network traffic is plain
// JSON-RPC-style HTTP against a local vicd.

fn checkpoint_cli(args: &[String]) -> i32 {
    let sub = match args.first().map(String::as_str) {
        Some(s) => s,
        None => {
            eprintln!("usage: vicd checkpoint message|sign|submit [options]");
            return 2;
        }
    };
    let mut height: Option<u64> = None;
    let mut rpc = DEFAULT_RPC.to_string();
    let mut digest_file: Option<String> = None;
    let mut sk: Option<String> = None;
    let mut index: Option<u8> = None;
    let mut json_file: Option<String> = None;
    let mut args = args[1..].iter().cloned();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--height" => height = args.next().and_then(|v| v.parse().ok()),
            "--rpc" => rpc = args.next().unwrap_or_default(),
            "--digest-file" => digest_file = args.next(),
            "--sk" => sk = args.next(),
            "--index" => index = args.next().and_then(|v| v.parse().ok()),
            "--json" => json_file = args.next(),
            other => {
                eprintln!("unknown option: {other}");
                return 2;
            }
        }
    }
    let result: Result<String, String> = match sub {
        "message" => ck_message(height.unwrap_or(0), &rpc),
        "sign" => ck_sign(digest_file.as_deref(), sk.as_deref(), index),
        "submit" => ck_submit(&rpc, json_file.as_deref()),
        other => Err(format!("unknown subcommand: {other} (message|sign|submit)")),
    };
    match result {
        Ok(out) => {
            println!("{out}");
            0
        }
        Err(e) => {
            eprintln!("error: {e}");
            1
        }
    }
}

/// Minimal HTTP/1.1 client (GET without body / POST with one) — the node
/// speaks plain JSON over HTTP; no client crate in the workspace.
fn http_request(method: &str, url: &str, body: Option<&str>) -> Result<String, String> {
    let url = url.trim().trim_start_matches("http://").trim_end_matches('/');
    let (authority, path) = match url.split_once('/') {
        Some((a, p)) => (a.to_string(), format!("/{p}")),
        None => (url.to_string(), "/".to_string()),
    };
    let (host, port) = match authority.rsplit_once(':') {
        Some((h, p)) => (h.to_string(), p.parse::<u16>().map_err(|_| format!("bad port in {authority}"))?),
        None => (authority.clone(), 9332u16),
    };
    let mut stream = TcpStream::connect((host.as_str(), port))
        .map_err(|e| format!("cannot reach {authority}: {e}"))?;
    let request = match body {
        Some(b) => format!(
            "{method} {path} HTTP/1.1\r\nHost: {authority}\r\n\
             Content-Type: application/json\r\nContent-Length: {}\r\n\
             Connection: close\r\n\r\n{b}",
            b.len()
        ),
        None => format!(
            "{method} {path} HTTP/1.1\r\nHost: {authority}\r\n\
             Connection: close\r\n\r\n"
        ),
    };
    std::io::Write::write_all(&mut stream, request.as_bytes())
        .map_err(|e| format!("request send: {e}"))?;
    let mut response = String::new();
    stream.read_to_string(&mut response).map_err(|e| format!("response read: {e}"))?;
    let (_, body) = response
        .split_once("\r\n\r\n")
        .ok_or_else(|| "malformed HTTP response".to_string())?;
    Ok(body.to_string())
}

/// `vicd checkpoint message --height N [--rpc URL]` — fetch the canonical
/// block hash at N and print the digest that signers must sign.
fn ck_message(height: u64, rpc: &str) -> Result<String, String> {
    let url = format!("{}/api/block/{}", rpc.trim_end_matches('/'), height);
    let body = http_request("GET", &url, None)?;
    let block: vice_core::tx::Block = serde_json::from_str(&body)
        .map_err(|e| format!("cannot parse block at height {height}: {e}"))?;
    let hash = block.block_id_hex();
    let hash32: [u8; 32] = hex::decode(&hash)
        .map_err(|e| format!("bad block hash: {e}"))?
        .try_into()
        .map_err(|_| "block hash is not 32 bytes".to_string())?;
    let digest = vice_core::checkpoint::checkpoint_digest(height, &hash32);
    Ok(serde_json::json!({
        "height": height,
        "hash": hash,
        "digest_hex": hex::encode(digest),
    })
    .to_string())
}

/// `vicd checkpoint sign --digest-file F --sk HEX64|file:PATH [--index I]`
/// — ML-DSA-65 sign the 32-byte digest. The secret key is never printed.
fn ck_sign(digest_file: Option<&str>, sk: Option<&str>, index: Option<u8>) -> Result<String, String> {
    let digest_file = digest_file.ok_or("--digest-file F required")?;
    let sk = sk.ok_or("--sk HEX64|file:PATH required")?;
    let digest_raw = std::fs::read_to_string(digest_file)
        .map_err(|e| format!("cannot read digest file: {e}"))?;
    // accept either a bare hex digest or the JSON produced by `message`
    let digest_hex = {
        let t = digest_raw.trim();
        if t.starts_with('{') {
            serde_json::from_str::<serde_json::Value>(t)
                .ok()
                .and_then(|v| v["digest_hex"].as_str().map(str::to_string))
                .ok_or("digest file JSON has no digest_hex field")?
        } else {
            t.split_whitespace().next().unwrap_or("").to_string()
        }
    };
    let digest: [u8; 32] = hex::decode(digest_hex.trim())
        .map_err(|e| format!("digest must be 64-hex: {e}"))?
        .try_into()
        .map_err(|_| "digest must be exactly 32 bytes".to_string())?;
    let sk_hex = match sk.strip_prefix("file:") {
        Some(path) => std::fs::read_to_string(path)
            .map_err(|e| format!("cannot read sk file: {e}"))?
            .trim()
            .to_string(),
        None => sk.to_string(),
    };
    let sk_bytes = hex::decode(sk_hex.trim())
        .map_err(|_| "--sk must be a 64-hex seed (or file:PATH with one)".to_string())?;
    let signing = vice_core::addr::sk_from_bytes(&sk_bytes)
        .ok_or("--sk must be the 32-byte ML-DSA-65 seed")?;
    // scrub: drop the decoded secret immediately after key reconstruction
    let sig = vice_core::addr::sign(&signing, &digest);
    let mut out = serde_json::Map::new();
    if let Some(i) = index {
        out.insert("index".into(), serde_json::json!(i));
    }
    out.insert("sig".into(), serde_json::json!(hex::encode(sig)));
    Ok(serde_json::Value::Object(out).to_string())
}

/// `vicd checkpoint submit --rpc URL --json F` — POST the file
/// ({height, hash, sig, index}) to the node's /api/checkpoint.
fn ck_submit(rpc: &str, json_file: Option<&str>) -> Result<String, String> {
    let json_file = json_file.ok_or("--json F required")?;
    let body = std::fs::read_to_string(json_file)
        .map_err(|e| format!("cannot read json file: {e}"))?;
    // reject anything that smuggles a secret key into the submission
    if body.contains("\"sk\"") {
        return Err("submission json must not contain sk — only \
                    {height, hash, sig, index} are accepted".into());
    }
    let url = format!("{}/api/checkpoint", rpc.trim_end_matches('/'));
    http_request("POST", &url, Some(body.trim()))
}
