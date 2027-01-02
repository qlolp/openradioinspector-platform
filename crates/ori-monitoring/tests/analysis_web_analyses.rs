#[path = "analysis_support/tolerant.rs"]
mod tolerant;

use ori_contracts::parse_json_value;
use ori_monitoring::analysis::{Input, lookup};

#[test]
fn web_analyses_match_python_oracle() {
    let fixture = parse_json_value(
        include_bytes!("../../../contracts/fixtures/native-analysis/web-analyses.json"),
        16 * 1024 * 1024,
    )
    .unwrap();
    let cases = fixture["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let analysis = lookup(case["method"].as_str().unwrap()).unwrap();
        let outcome = analysis.execute(&Input {
            session_id: case["session_id"].as_str().unwrap(),
            session: &case["session"],
            sweeps: case["sweeps"].as_array().unwrap(),
            candidates: &[],
            payload: &case["payload"],
        });
        let expected = &case["expected"];
        match (outcome, expected.get("error")) {
            (Ok(result), None) => tolerant::assert_close(&result, &expected["result"], name),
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
