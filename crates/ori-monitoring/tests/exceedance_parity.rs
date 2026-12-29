//! Golden-fixture parity for relative-period and mask-period ports.

use ori_contracts::{UtcTimestamp, parse_json_value};
use ori_monitoring::exceedance::{MaskBuilder, RelativeBuilder, render_mask, render_relative};
use ori_monitoring::period::PeriodSweepInput;
use ori_monitoring::python_canonical_json;
use serde_json::Value;

const FIXTURE: &[u8] = include_bytes!("../../../contracts/fixtures/monitoring-exceedance-v1.json");

fn fixture() -> Value {
    parse_json_value(FIXTURE, FIXTURE.len()).unwrap()
}

fn canonical(value: &Value) -> String {
    python_canonical_json(value).unwrap()
}

fn micros(text: &str) -> i64 {
    text.parse::<UtcTimestamp>().unwrap().unix_micros()
}

fn sha32(hex: &str) -> [u8; 32] {
    let mut out = [0u8; 32];
    for (slot, pair) in out.iter_mut().zip(hex.as_bytes().chunks(2)) {
        let high = (pair[0] as char).to_digit(16).unwrap() as u8;
        let low = (pair[1] as char).to_digit(16).unwrap() as u8;
        *slot = high * 16 + low;
    }
    out
}

#[test]
fn relative_and_mask_periods_match_python_oracle() {
    for case in fixture().as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let input = &case["input"];
        let items = input["items"].as_array().unwrap();
        let owned: Vec<(Vec<i64>, Vec<f64>, [u8; 32])> = items
            .iter()
            .map(|item| {
                (
                    item["frequencies_hz"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|value| value.as_i64().unwrap())
                        .collect(),
                    item["levels"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|value| value.as_f64().unwrap())
                        .collect(),
                    sha32(item["sha256"].as_str().unwrap()),
                )
            })
            .collect();
        let sweeps: Vec<PeriodSweepInput> = items
            .iter()
            .zip(&owned)
            .map(|(item, (freqs, levels, digest))| PeriodSweepInput {
                id: item["id"].as_str().unwrap(),
                session_id: item["session_id"].as_str().unwrap(),
                stream_id: item["stream_id"].as_str().unwrap(),
                started_us: micros(item["started_at"].as_str().unwrap()),
                started_at: item["started_at"].as_str().unwrap(),
                ended_us: micros(item["ended_at"].as_str().unwrap()),
                ended_at: item["ended_at"].as_str().unwrap(),
                frequencies_hz: freqs,
                levels,
                settings: &item["settings"],
                sha256: *digest,
            })
            .collect();
        let start = input["start"].as_str();
        let until = input["until"].as_str();
        let boundary = input["boundary"].as_u64().unwrap();
        if case["kind"] == "relative" {
            let window = input["window_points"].as_i64().unwrap();
            let margin = input["margin_db"].as_f64().unwrap();
            let mut builder = RelativeBuilder::new(window, margin);
            let mut refusal = None;
            for sweep in &sweeps {
                if let Err(message) = builder.add(sweep) {
                    refusal = Some(message);
                    break;
                }
            }
            if let Some(expected) = case.get("error").and_then(Value::as_str) {
                assert_eq!(refusal.as_deref(), Some(expected), "{name}");
                continue;
            }
            assert!(refusal.is_none(), "{name}: {}", refusal.unwrap());
            let envelope = builder
                .finish(start, until, boundary, window, margin)
                .unwrap();
            assert_eq!(
                canonical(&envelope.relative),
                canonical(&case["result"]),
                "{name}"
            );
            assert_eq!(
                render_relative(&envelope.relative).unwrap(),
                case["report"].as_str().unwrap(),
                "{name}"
            );
        } else {
            let mut builder = MaskBuilder::new(input["mask"].clone()).unwrap();
            let mut refusal = None;
            for sweep in &sweeps {
                if let Err(message) = builder.add(sweep) {
                    refusal = Some(message);
                    break;
                }
            }
            if let Some(expected) = case.get("error").and_then(Value::as_str) {
                assert_eq!(refusal.as_deref(), Some(expected), "{name}");
                continue;
            }
            assert!(refusal.is_none(), "{name}: {}", refusal.unwrap());
            let envelope = builder.finish(start, until, boundary).unwrap();
            assert_eq!(
                canonical(&envelope.period),
                canonical(&case["result"]),
                "{name}"
            );
            assert_eq!(
                render_mask(&envelope.period, &envelope.mask).unwrap(),
                case["report"].as_str().unwrap(),
                "{name}"
            );
        }
    }
}
