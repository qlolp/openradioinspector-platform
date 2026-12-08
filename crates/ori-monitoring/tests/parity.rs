use ori_contracts::{Sweep, from_json_slice, parse_json_value};
use ori_monitoring::*;
use serde_json::Value;

const FIXTURE: &[u8] = include_bytes!("../../../contracts/fixtures/monitoring-detector-v1.json");
fn fixture() -> Value {
    parse_json_value(FIXTURE, FIXTURE.len()).unwrap()
}
fn decode<T: serde::de::DeserializeOwned + ori_contracts::RestoreKeys>(value: &Value) -> T {
    let encoded = serde_json::to_vec(value).unwrap();
    from_json_slice(&encoded, encoded.len()).unwrap()
}
#[test]
fn fingerprint_bytes_match_python_sort_spaces_ascii_escape_and_number_repr() {
    for case in fixture()["fingerprint_cases"].as_array().unwrap() {
        let sweep: Sweep = if let Some(raw) = case["raw_sweep_json"].as_str() {
            from_json_slice(raw.as_bytes(), raw.len()).unwrap()
        } else {
            decode(&case["sweep"])
        };
        assert_text(
            &canonical_fingerprint_json(&sweep).unwrap(),
            case["expected_json"].as_str().unwrap(),
            case["name"].as_str().unwrap(),
        );
        assert_eq!(
            fingerprint(&sweep).unwrap(),
            case["expected"],
            "{}",
            case["name"]
        );
    }
}
#[test]
fn informational_qualification_does_not_invalidate_an_archived_baseline() {
    let mut sweep: Sweep = decode(&fixture()["baseline_cases"][0]["sweeps"][0]);
    let expected = fingerprint(&sweep).unwrap();
    let settings = sweep.settings.as_mut().unwrap();
    settings.insert(
        "measurement_qualification".into(),
        serde_json::json!({"status":"supported","reason":null}),
    );
    assert_eq!(fingerprint(&sweep).unwrap(), expected);
    sweep
        .settings
        .as_mut()
        .unwrap()
        .insert("rbw_hz".into(), serde_json::json!(123));
    assert_ne!(fingerprint(&sweep).unwrap(), expected);
}

#[test]
fn baseline_quantiles_median_mad_source_order_and_cadence_match_python() {
    for case in fixture()["baseline_cases"].as_array().unwrap() {
        let sweeps: Vec<Sweep> = case["sweeps"]
            .as_array()
            .unwrap()
            .iter()
            .map(decode)
            .collect();
        let baseline = build_baseline(&sweeps).unwrap();
        assert_eq!(
            python_canonical_json(&serde_json::to_value(baseline).unwrap()).unwrap(),
            python_canonical_json(&case["expected"]).unwrap(),
            "{}",
            case["name"]
        );
    }
}
#[test]
fn golden_replays_match_decisions_numeric_bits_and_serialized_checkpoints() {
    for case in fixture()["replays"].as_array().unwrap() {
        let initial = if case["initial_state"].is_null() {
            None
        } else {
            Some(case["initial_state"].clone())
        };
        let mut detector = Detector::new(
            decode(&case["baseline"]),
            decode(&case["parameters"]),
            initial,
        )
        .unwrap();
        assert_text(
            &String::from_utf8(detector.checkpoint_json().unwrap()).unwrap(),
            case["expected_initial_checkpoint_json"].as_str().unwrap(),
            case["name"].as_str().unwrap(),
        );
        for (index, step) in case["steps"].as_array().unwrap().iter().enumerate() {
            let sweep: Sweep = decode(&step["sweep"]);
            let allowed: Vec<AllowedSignal> = step["allowed"]
                .as_array()
                .unwrap()
                .iter()
                .map(decode)
                .collect();
            if step.get("error").is_some() {
                let previous = detector.checkpoint_json().unwrap();
                assert!(matches!(
                    detector.step(&sweep, &allowed),
                    Err(MonitoringError::Incompatible)
                ));
                assert_eq!(detector.checkpoint_json().unwrap(), previous);
                continue;
            }
            let actual = detector.step(&sweep, &allowed).unwrap();
            for (field, value) in [
                ("regions", serde_json::to_value(&actual.regions).unwrap()),
                (
                    "excess_db",
                    serde_json::to_value(&actual.excess_db).unwrap(),
                ),
                (
                    "thresholds_db",
                    serde_json::to_value(&actual.thresholds_db).unwrap(),
                ),
            ] {
                assert_eq!(
                    python_canonical_json(&value).unwrap(),
                    python_canonical_json(&step["expected"][field]).unwrap(),
                    "{} step {index} {field}",
                    case["name"]
                );
            }
            assert_eq!(
                String::from_utf8(detector.checkpoint_json().unwrap()).unwrap(),
                step["expected"]["checkpoint_json"],
                "{} step {index}",
                case["name"]
            );
            // A persisted/reloaded checkpoint must produce the same next state.
            detector = Detector::new(
                decode(&case["baseline"]),
                decode(&case["parameters"]),
                Some(detector.checkpoint().unwrap()),
            )
            .unwrap();
        }
    }
}
#[test]
fn stable_removes_only_named_volatile_keys_at_every_nested_object() {
    let value=parse_json_value(br#"{"sequence":1,"nested":{"revision":3,"value":-0.0},"list":[{"connection_id":"gone","value":18446744073709551617}],"revision_name":"keep"}"#,1000).unwrap();
    let actual = stable(&value).unwrap();
    assert_eq!(
        python_canonical_json(&actual).unwrap(),
        r#"{"list": [{"value": 18446744073709551617}], "nested": {"value": -0.0}, "revision_name": "keep"}"#
    );
}
#[test]
fn restore_rejects_nonfinite_bad_dimensions_and_unbounded_history_without_partial_state() {
    let case = &fixture()["baseline_cases"][0];
    let baseline: Baseline = decode(&case["expected"]);
    let parameters: Parameters = decode(&fixture()["replays"][0]["parameters"]);
    for state in [
        serde_json::json!({"window":[],"offsets":[0.0],"active":[]}),
        serde_json::json!({"window":[[true]],"offsets":vec![0.0;9],"active":[]}),
        serde_json::json!({"window":[],"offsets":vec![4.0;9],"active":[]}),
        serde_json::json!({"window":vec![vec![false;9];16],"offsets":vec![0.0;9],"active":[]}),
    ] {
        assert!(Detector::new(baseline.clone(), parameters.clone(), Some(state)).is_err());
    }
    let invalid = b"{\"window\":[],\"offsets\":[NaN],\"active\":[]}";
    assert!(Detector::restore_json(baseline, parameters, invalid).is_err());
}
#[test]
fn incompatible_grid_or_units_and_invalid_baseline_inputs_fail_closed() {
    let case = &fixture()["baseline_cases"][0];
    let mut sweeps: Vec<Sweep> = case["sweeps"]
        .as_array()
        .unwrap()
        .iter()
        .map(decode)
        .collect();
    assert!(build_baseline(&sweeps[..19]).is_err());
    sweeps[1]
        .settings
        .as_mut()
        .unwrap()
        .insert("rbw_hz".into(), serde_json::json!(30000));
    assert!(build_baseline(&sweeps).is_err());
    for kind in 0..5 {
        let mut sweep: Sweep = decode(&case["sweeps"][0]);
        match kind {
            0 => sweep.level_unit = "s_meter_count".into(),
            1 => sweep.settings = None,
            2 => sweep.frequencies_hz[1] = sweep.frequencies_hz[0],
            3 => {
                sweep
                    .settings
                    .as_mut()
                    .unwrap()
                    .insert("overload".into(), Value::Bool(true));
            }
            _ => sweep.levels[0] = f64::INFINITY,
        }
        assert!(fingerprint(&sweep).is_err());
    }
}

fn assert_text(actual: &str, expected: &str, context: &str) {
    if actual != expected {
        let at = actual
            .bytes()
            .zip(expected.bytes())
            .position(|(a, b)| a != b)
            .unwrap_or(actual.len().min(expected.len()));
        let start = at.saturating_sub(40);
        panic!(
            "{context}: difference at byte {at}; actual {:?}; expected {:?}",
            &actual[start..actual.len().min(at + 100)],
            &expected[start..expected.len().min(at + 100)]
        );
    }
}

#[test]
fn window_and_sources_stay_bounded_across_long_lifecycle() {
    let data = fixture();
    let mut parameters: Parameters = decode(&data["replays"][0]["parameters"]);
    parameters.window_sweeps = 15;
    let mut detector = Detector::new(
        decode(&data["baseline_cases"][0]["expected"]),
        parameters,
        None,
    )
    .unwrap();
    for index in 0..500 {
        let mut sweep: Sweep = decode(&data["baseline_cases"][0]["sweeps"][0]);
        sweep.id = format!("bounded-{index}");
        let started = chrono::DateTime::from_timestamp(1_794_398_400 + 4 * index, 0).unwrap();
        sweep.interval.started_at = started.to_rfc3339().parse().unwrap();
        sweep.interval.ended_at = (started + chrono::Duration::seconds(1))
            .to_rfc3339()
            .parse()
            .unwrap();
        assert!(detector.step(&sweep, &[]).unwrap().regions.is_empty());
        assert!(detector.state().window.len() <= 15);
        assert!(detector.state().recent_sources.as_ref().unwrap().len() <= 15);
    }
    assert_eq!(detector.state().window.len(), 15);
    assert!(detector.checkpoint_json().unwrap().len() < 10000);
}
#[test]
fn invalid_baseline_parameters_allowed_or_sweep_cannot_mutate_state() {
    let data = fixture();
    let baseline: Baseline = decode(&data["baseline_cases"][0]["expected"]);
    let parameters: Parameters = decode(&data["replays"][0]["parameters"]);
    for kind in 0..4 {
        let mut bad = baseline.clone();
        match kind {
            0 => bad.p50_dbm[0] = f64::NAN,
            1 => {
                bad.mad_db.pop();
            }
            2 => bad.mad_db[0] = -1.,
            _ => bad.detector_version = "unverified-v2".into(),
        };
        assert!(Detector::new(bad, parameters.clone(), None).is_err());
    }
    for bad in [
        Parameters {
            margin_db: f64::INFINITY,
            ..parameters.clone()
        },
        Parameters {
            confirmations: 6,
            ..parameters.clone()
        },
        Parameters {
            window_sweeps: 16,
            ..parameters.clone()
        },
        Parameters {
            impulse_db: 2.,
            ..parameters.clone()
        },
    ] {
        assert!(Detector::new(baseline.clone(), bad, None).is_err());
    }
    let mut detector = Detector::new(baseline, parameters, None).unwrap();
    let sweep: Sweep = decode(&data["baseline_cases"][0]["sweeps"][0]);
    let before = detector.checkpoint_json().unwrap();
    let bad = AllowedSignal {
        id: "invalid".into(),
        start_hz: 2,
        end_hz: 1,
        watch_changes: false,
        extra: Default::default(),
    };
    assert!(detector.step(&sweep, &[bad]).is_err());
    assert_eq!(detector.checkpoint_json().unwrap(), before);
    let mut bad = sweep;
    bad.levels.pop();
    assert!(detector.step(&bad, &[]).is_err());
    assert_eq!(detector.checkpoint_json().unwrap(), before);
}
#[test]
fn checkpoint_input_bound_and_quality_extraction_preserve_remaining_state() {
    let data = fixture();
    let case = data["replays"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["name"] == "forward_backward_gaps_reset_window")
        .unwrap();
    let checkpoint = case["steps"][2]["expected"]["state"].clone();
    let mut detector = Detector::new(
        decode(&case["baseline"]),
        decode(&case["parameters"]),
        Some(checkpoint),
    )
    .unwrap();
    let gap = detector.take_quality_issue().unwrap();
    assert_eq!(gap.kind, "data_gap");
    assert!(gap.gap_seconds > 0.);
    assert!(detector.take_quality_issue().is_none());
    assert!(
        detector
            .checkpoint()
            .unwrap()
            .get("quality_issue")
            .is_none()
    );
    assert_eq!(detector.state().window.len(), 1);
    let oversized = vec![b' '; MAX_JSON_BYTES + 1];
    assert!(
        Detector::restore_json(
            decode(&case["baseline"]),
            decode(&case["parameters"]),
            &oversized
        )
        .is_err()
    );
}
#[test]
fn short_learning_span_and_strict_boolean_quality_flags_are_preserved() {
    let data = fixture();
    let mut sweeps: Vec<Sweep> = data["baseline_cases"][0]["sweeps"]
        .as_array()
        .unwrap()
        .iter()
        .map(decode)
        .collect();
    for sweep in &mut sweeps {
        sweep.interval = sweeps_interval();
    }
    assert!(build_baseline(&sweeps).is_err());
    let mut sweep: Sweep = decode(&data["baseline_cases"][0]["sweeps"][0]);
    sweep
        .settings
        .as_mut()
        .unwrap()
        .insert("overload".into(), serde_json::json!(1));
    assert!(fingerprint(&sweep).is_ok());
    sweep
        .settings
        .as_mut()
        .unwrap()
        .insert("incomplete".into(), Value::Bool(true));
    assert!(fingerprint(&sweep).is_err());
}
fn sweeps_interval() -> ori_contracts::TimeInterval {
    ori_contracts::TimeInterval {
        started_at: "2026-11-11T12:00:00Z".parse().unwrap(),
        ended_at: "2026-11-11T12:00:01Z".parse().unwrap(),
        extra: Default::default(),
    }
}

#[test]
fn python_float_spelling_matches_halfway_rounding_and_exponent_thresholds() {
    let values: serde_json::Value = serde_json::from_str(
        "[1000000000000000.25,-1000000000000000.25,1.0e-4,-0.00001234,1e-5,1e-6,1e15,1e16,5e-324,-0.0]"
    ).unwrap();
    assert_eq!(
        python_canonical_json(&values).unwrap(),
        "[1000000000000000.2, -1000000000000000.2, 0.0001, -1.234e-05, 1e-05, 1e-06, 1000000000000000.0, 1e+16, 5e-324, -0.0]"
    );
}

#[test]
fn signed_zero_baseline_quantiles_preserve_source_order_and_ieee754_bits() {
    let data = fixture();
    let template: Vec<Sweep> = data["baseline_cases"][0]["sweeps"]
        .as_array()
        .unwrap()
        .iter()
        .map(decode)
        .collect();
    for count in [20usize, 21usize] {
        let mut sweeps = Vec::with_capacity(count);
        for index in 0..count {
            let mut sweep = template[index % template.len()].clone();
            sweep.id = format!("zero-{count}-{index}");
            let started =
                chrono::DateTime::from_timestamp(1_794_398_400 + 4 * (index as i64), 0).unwrap();
            sweep.interval.started_at = started.to_rfc3339().parse().unwrap();
            sweep.interval.ended_at = (started + chrono::Duration::seconds(1))
                .to_rfc3339()
                .parse()
                .unwrap();
            sweep.frequencies_hz = vec![100, 200, 300, 400, 500, 600];
            sweep.levels = vec![
                -0.0,
                0.0,
                if index == count - 1 { 0.0 } else { -0.0 },
                if index == count - 1 { -0.0 } else { 0.0 },
                if index % 2 == 0 { -0.0 } else { 0.0 },
                if index < count / 2 { -1.0 } else { -0.0 },
            ];
            sweeps.push(sweep);
        }
        let actual = build_baseline(&sweeps).unwrap();
        let p95_idx = ((0.95 * count as f64).ceil() as usize) - 1;
        for bin in 0..6 {
            let mut col: Vec<f64> = sweeps.iter().map(|s| s.levels[bin]).collect();
            col.sort_by(|a, b| a.partial_cmp(b).unwrap());
            let expected_p95 = col[p95_idx];
            let expected_p50 = if count % 2 == 0 {
                (col[count / 2 - 1] + col[count / 2]) / 2.0
            } else {
                col[count / 2]
            };
            let mut devs: Vec<f64> = sweeps
                .iter()
                .map(|s| (s.levels[bin] - expected_p50).abs())
                .collect();
            devs.sort_by(|a, b| a.partial_cmp(b).unwrap());
            let expected_mad = if count % 2 == 0 {
                (devs[count / 2 - 1] + devs[count / 2]) / 2.0
            } else {
                devs[count / 2]
            };
            assert_eq!(
                actual.p50_dbm[bin].to_bits(),
                expected_p50.to_bits(),
                "count={count} bin={bin} p50"
            );
            assert_eq!(
                actual.p95_dbm[bin].to_bits(),
                expected_p95.to_bits(),
                "count={count} bin={bin} p95"
            );
            assert_eq!(
                actual.mad_db[bin].to_bits(),
                expected_mad.to_bits(),
                "count={count} bin={bin} mad"
            );
        }
    }
}

#[test]
fn overlapping_allowed_rules_preserve_suppression_watch_precedence_and_offset_freezing() {
    let data = fixture();
    let mut baseline: Baseline = decode(&data["baseline_cases"][0]["expected"]);
    baseline.frequencies_hz = (0..9).map(|i| 100_000_000 + i * 25_000).collect();
    baseline.p50_dbm = vec![-90.0; 9];
    baseline.p95_dbm = vec![-88.0; 9];
    baseline.mad_db = vec![0.5; 9];
    let mut sweep: Sweep = decode(&data["baseline_cases"][0]["sweeps"][0]);
    sweep.frequencies_hz = baseline.frequencies_hz.clone();
    sweep.levels = vec![-89.0; 9];
    baseline.fingerprint = fingerprint(&sweep).unwrap();

    let mut parameters: Parameters = decode(&data["replays"][0]["parameters"]);
    parameters.confirmations = 1;
    parameters.margin_db = 6.0;
    parameters.impulse_db = 18.0;
    parameters.hysteresis_db = 2.0;

    let allowed = vec![
        // Suppressed range covering bins 1..=2
        AllowedSignal {
            id: "suppress-left".into(),
            start_hz: baseline.frequencies_hz[1],
            end_hz: baseline.frequencies_hz[2],
            watch_changes: false,
            extra: Default::default(),
        },
        // Overlapping watched range covering bins 2..=4 (bin 2 remains suppressed, bins 3..=4 watched)
        AllowedSignal {
            id: "watch-mid".into(),
            start_hz: baseline.frequencies_hz[2],
            end_hz: baseline.frequencies_hz[4],
            watch_changes: true,
            extra: Default::default(),
        },
        // Duplicate watched range covering bins 3..=4 later in list (first matching rule must win)
        AllowedSignal {
            id: "watch-late-shadow".into(),
            start_hz: baseline.frequencies_hz[3],
            end_hz: baseline.frequencies_hz[4],
            watch_changes: true,
            extra: Default::default(),
        },
        // Unordered watched rule at bin 7
        AllowedSignal {
            id: "watch-right".into(),
            start_hz: baseline.frequencies_hz[7],
            end_hz: baseline.frequencies_hz[7],
            watch_changes: true,
            extra: Default::default(),
        },
    ];

    let mut detector = Detector::new(baseline.clone(), parameters, None).unwrap();
    // Bins 1..=4 are elevated above threshold (-82 dBm vs ~-82 dBm threshold -> use -78 dBm);
    // bins 0, 5, 6, 7, 8 are quiet (+1 dB drift at -89 dBm), where bin 7 is covered by watch-right.
    sweep.levels = vec![
        -89.0, -78.0, -78.0, -78.0, -78.0, -89.0, -89.0, -89.0, -89.0,
    ];
    let step = detector.step(&sweep, &allowed).unwrap();

    // Bins 1 and 2 are suppressed by suppress-left; bins 3..=4 form one region matched by watch-mid
    // (which precedes watch-late-shadow in `allowed`!).
    assert_eq!(step.regions.len(), 1);
    assert_eq!(
        step.regions[0].start_frequency_hz,
        baseline.frequencies_hz[3]
    );
    assert_eq!(step.regions[0].end_frequency_hz, baseline.frequencies_hz[4]);
    assert_eq!(step.regions[0].allowed_id.as_deref(), Some("watch-mid"));

    // Offsets must remain 0.0 on all bins covered by ANY allowed rule (bins 1,2,3,4,7)
    // and update (> 0.0) on quiet uncovered bins (0, 5, 6, 8).
    let offsets = &detector.state().offsets;
    for covered in [1usize, 2, 3, 4, 7] {
        assert_eq!(
            offsets[covered], 0.0,
            "covered bin {covered} offset drifted"
        );
    }
    for free in [0usize, 5, 6, 8] {
        assert!(offsets[free] > 0.0, "free bin {free} offset did not adapt");
    }
}
