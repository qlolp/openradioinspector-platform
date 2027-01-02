//! Replays `contracts/fixtures/native-analysis/<group>.json` against the registry.

use ori_contracts::parse_json_value;
use ori_monitoring::analysis::{Input, lookup};
use serde_json::Value;
use std::path::Path;

/// Sorted keys and exact float bits; `1` and `1.0` stay distinct.
fn canonical(value: &Value) -> String {
    ori_monitoring::python_canonical_json(value).unwrap()
}

pub fn check_group(group: &str) {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../contracts/fixtures/native-analysis")
        .join(format!("{group}.json"));
    let fixture = parse_json_value(&std::fs::read(path).unwrap(), 64 * 1024 * 1024).unwrap();
    let cases = fixture["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let method = case["method"].as_str().unwrap();
        let analysis = lookup(method).unwrap_or_else(|| panic!("{method} is not registered"));
        let outcome = analysis.execute(&Input {
            session_id: case["session_id"].as_str().unwrap(),
            session: &case["session"],
            sweeps: case["sweeps"].as_array().unwrap(),
            candidates: case["candidates"].as_array().unwrap(),
            payload: &case["payload"],
        });
        let expected = &case["expected"];
        match (outcome, expected.get("error")) {
            (Ok(result), None) => {
                assert_eq!(canonical(&result), canonical(&expected["result"]), "{name}")
            }
            (Err(error), Some(want)) => assert_eq!(
                (
                    Some(u64::from(error.status)),
                    Some(error.code),
                    Some(error.message.as_str())
                ),
                (
                    want["status"].as_u64(),
                    want["code"].as_str(),
                    want["message"].as_str()
                ),
                "{name}"
            ),
            (outcome, _) => panic!("{name}: unexpected outcome {outcome:?}, expected {expected}"),
        }
    }
}
