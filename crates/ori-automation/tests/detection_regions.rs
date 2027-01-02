//! Native detection against recorded Python outcomes.

use ori_automation::{DetectedRegion, DetectionRequest, detect_regions};
use serde_json::{Value, json};

fn cases(text: &str) -> Vec<Value> {
    let fixture: Value = serde_json::from_str(text).unwrap();
    let cases = fixture["cases"].as_array().unwrap().clone();
    assert!(!cases.is_empty());
    cases
}

fn request(case: &Value) -> DetectionRequest {
    DetectionRequest {
        sweep: case["sweep"].clone(),
        threshold_dbm: case["threshold_dbm"].as_f64().unwrap(),
        maximum: case["maximum"].as_u64().unwrap().try_into().unwrap(),
    }
}

/// Exact bits, so `-0.0` and `0.0` stay distinct.
fn bits(regions: &[DetectedRegion]) -> Vec<(u64, u64, u64, u64)> {
    regions
        .iter()
        .map(|r| {
            (
                r.center_frequency_hz,
                r.bandwidth_hz,
                r.peak_level.to_bits(),
                r.score.to_bits(),
            )
        })
        .collect()
}

fn assert_regions(name: &Value, actual: &[DetectedRegion], expected: &Value) {
    let expected: Vec<DetectedRegion> = serde_json::from_value(expected.clone()).unwrap();
    assert_eq!(bits(actual), bits(&expected), "{name}");
}

fn frozen() -> Vec<Value> {
    cases(include_str!(
        "../../../tests/fixtures/automatic-detection-science-v1.json"
    ))
}

#[test]
fn frozen_python_vectors_match_bit_for_bit() {
    for case in frozen() {
        let regions = detect_regions(&request(&case)).unwrap();
        assert_regions(&case["name"], &regions, &case["result"]);
    }
}

#[test]
fn recorded_research_outcomes_match() {
    let cases = cases(include_str!(
        "../../../contracts/fixtures/native-detection-regions-v1.json"
    ));
    for case in cases {
        let name = &case["name"];
        let expected = &case["expected"];
        match (detect_regions(&request(&case)), expected.get("error")) {
            (Ok(regions), None) => assert_regions(name, &regions, &expected["result"]),
            (Err(error), Some(want)) => assert_eq!(
                &json!({"status": error.status, "code": error.code, "message": error.message}),
                want,
                "{name}"
            ),
            (outcome, _) => panic!("{name}: unexpected {outcome:?}, expected {expected}"),
        }
    }
}

#[test]
fn unrecordable_inputs_and_limits_are_refused() {
    let base = request(&frozen()[0]);
    let refusal = |request: &DetectionRequest| {
        let error = detect_regions(request).unwrap_err();
        (error.status, error.code, error.message)
    };
    let mut input = base.clone();
    input.threshold_dbm = f64::NAN;
    assert_eq!(
        refusal(&input),
        (
            400,
            "protocol_error",
            "threshold_dbm must contain finite numbers".into()
        )
    );
    let mut input = base.clone();
    input.sweep["settings"]["overflow"] = serde_json::from_str("1e400").unwrap();
    assert_eq!(
        refusal(&input),
        (400, "protocol_error", "Non-finite JSON number".into())
    );
    let mut input = base;
    input.sweep["settings"]["padding"] = json!("x".repeat(16 * 1024 * 1024));
    assert_eq!(
        refusal(&input),
        (413, "resource_limit", "Request byte limit exceeded".into())
    );
}
