//! replay-rust feeds every replayable exchange that conformance/replay_server.py serves to the
//! Rust client that progenitor generates from openapi-rust.json, and reports which operations'
//! recorded responses the client can't decode. It's the Rust counterpart of replay-go: each
//! response is decoded by the status-code `match` copied from the operation's generated method
//! (see gen_replay.py), so it decodes exactly as a progenitor caller would.
//!
//! Usage: replay-rust [--base http://127.0.0.1:8787] [--out replay_rust.json] [--expect N]
//!
//! It exits 1 if a response fails to decode (including a status the spec doesn't declare), a
//! request misses the recording, or (with --expect) the number of operations decoded isn't N.
//! Operations that Scripts/rust-spec.py leaves out of openapi-rust.json on purpose are reported as
//! `not in openapi-rust.json` and don't fail it; any other operation without a decoder does.

use std::collections::BTreeMap;
use std::process::exit;

use render_client::replay;
use serde::Deserialize;
use serde_json::Value;

/// One entry of the replay server's /__replay/exchanges index.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Exchange {
    index: usize,
    operation_id: Option<String>,
    method: String,
    template: Option<String>,
    path: String,
    query: Option<BTreeMap<String, Value>>, // null when the request had no query
    replayable: bool,
}

const SKIPPED: [&str; 2] = ["not replayable", "not in openapi-rust.json"];

/// A recorded query value as the strings a client sends, the way the replay server expects it:
/// a list as repeated parameters, a bool as true or false, null as an empty value.
fn query_values(v: &Value, out: &mut Vec<String>) {
    match v {
        Value::Array(items) => items.iter().for_each(|i| query_values(i, out)),
        Value::Null => out.push(String::new()),
        Value::Bool(b) => out.push(b.to_string()),
        Value::Number(n) => out.push(n.to_string()),
        Value::String(s) => out.push(s.clone()),
        Value::Object(_) => out.push(v.to_string()),
    }
}

/// Percent-encodes a recorded (unescaped) path, keeping the slashes.
fn escape_path(path: &str) -> String {
    let mut out = String::new();
    for b in path.bytes() {
        if b.is_ascii_alphanumeric() || b"/-._~".contains(&b) {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// Requests one exchange, pinned by index, and decodes the response with the operation's decoder.
async fn replay_one(client: &reqwest::Client, base: &str, ex: &Exchange, op: &str) -> Result<(), String> {
    let mut pairs = Vec::new();
    for (name, v) in ex.query.iter().flatten() {
        let mut vals = Vec::new();
        query_values(v, &mut vals);
        pairs.extend(vals.into_iter().map(|val| (name.clone(), val)));
    }
    let mut url = reqwest::Url::parse(&format!("{base}/v1{}", escape_path(&ex.path))).map_err(|e| e.to_string())?;
    if !pairs.is_empty() {
        url.query_pairs_mut().extend_pairs(&pairs);
    }
    let method = reqwest::Method::from_bytes(ex.method.to_uppercase().as_bytes()).map_err(|e| e.to_string())?;
    let resp = client
        .request(method, url)
        .header("X-Replay-Exchange", ex.index.to_string())
        .send()
        .await
        .map_err(|e| e.to_string())?;
    if resp.headers().contains_key("X-Replay-Miss") {
        let body = resp.text().await.unwrap_or_default();
        return Err(format!("the replay server had no match: {}", body.trim()));
    }
    match replay::decode(op, resp).await {
        Some(r) => r.map(|_| ()),
        None => Err("no decoder".into()),
    }
}

async fn get_json<T: for<'de> Deserialize<'de>>(client: &reqwest::Client, url: &str) -> Result<T, String> {
    let resp = client.get(url).send().await.map_err(|e| format!("GET {url}: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("GET {url}: {}", resp.status()));
    }
    resp.json().await.map_err(|e| format!("GET {url}: {e}"))
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    let mut base = "http://127.0.0.1:8787".to_string();
    let mut out = None;
    let mut expect = None;
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        match (a.as_str(), args.next()) {
            ("--base", Some(v)) => base = v.trim_end_matches('/').to_string(),
            ("--out", Some(v)) => out = Some(v),
            ("--expect", Some(v)) => expect = Some(v.parse::<usize>().expect("--expect takes a number")),
            _ => {
                eprintln!("usage: replay-rust [--base URL] [--out FILE] [--expect N]");
                exit(2);
            }
        }
    }
    let client = reqwest::Client::new();
    let index: Vec<Exchange> = get_json(&client, &format!("{base}/__replay/exchanges")).await.unwrap_or_else(|e| {
        eprintln!("{e}");
        exit(1)
    });

    // Keyed like replay_python.json and replay_go.json. The first failure per operation is
    // kept, but its later exchanges are still replayed, so their misses show up.
    let mut results: BTreeMap<String, String> = BTreeMap::new();
    let mut replayed = 0;
    for ex in &index {
        let Some(template) = &ex.template else { continue };
        let key = format!("{} {template}", ex.method.to_uppercase());
        let op = ex.operation_id.as_deref().unwrap_or("");
        let verdict = if !ex.replayable {
            "not replayable".to_string()
        } else if replay::EXCLUDED.contains(&op) {
            "not in openapi-rust.json".to_string()
        } else if !replay::OPERATIONS.contains(&op) {
            format!("exchange {}: no decoder for operationId {op:?}", ex.index)
        } else {
            replayed += 1;
            match replay_one(&client, &base, ex, op).await {
                Ok(()) => "ok".to_string(),
                Err(e) => format!("exchange {}: {e}", ex.index),
            }
        };
        // A failure is never overwritten, and a skip never overwrites a result.
        let skip = |r: &str| SKIPPED.contains(&r);
        let replace = match results.get(&key) {
            None => true,
            Some(old) => (old == "ok" || skip(old)) && !skip(&verdict),
        };
        if replace {
            results.insert(key, verdict);
        }
    }

    let misses: Vec<Value> = get_json(&client, &format!("{base}/__replay/misses")).await.unwrap_or_else(|e| {
        eprintln!("{e}");
        exit(1)
    });

    if let Some(path) = out {
        let body = serde_json::to_string_pretty(&results).unwrap() + "\n";
        if let Err(e) = std::fs::write(&path, body) {
            eprintln!("{path}: {e}");
            exit(1);
        }
    }

    let decoded = results.values().filter(|v| *v == "ok").count();
    let skipped = results.values().filter(|v| SKIPPED.contains(&v.as_str())).count();
    let failed: Vec<_> = results.iter().filter(|(_, v)| *v != "ok" && !SKIPPED.contains(&v.as_str())).collect();
    println!(
        "{replayed} exchanges replayed, {} operations: {decoded} decoded, {} failed, {skipped} skipped",
        results.len(),
        failed.len()
    );
    for (k, v) in &failed {
        println!("  {k}: {v}");
    }
    for (k, v) in results.iter().filter(|(_, v)| SKIPPED.contains(&v.as_str())) {
        println!("  {k}: {v}");
    }
    for m in &misses {
        println!("  miss: {m}");
    }
    let wrong_count = expect.is_some_and(|n| n != decoded);
    if wrong_count {
        println!("expected {} operations to decode, got {decoded}", expect.unwrap());
    }
    if !failed.is_empty() || !misses.is_empty() || wrong_count {
        exit(1);
    }
}
