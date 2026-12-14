//! Synthetic windows only. No Android device or serial port is required.
use ori_monitoring::field_guard::site_step;
use ori_monitoring::field_guard::step;

#[test]
fn longer_site_training_preserves_legacy_limits_and_marks_large_background_shifts() {
    for n in [12, 30, 90, 170] {
        let mut previous = None;
        for pass in 0..n {
            let mut values = vec![if pass < n / 2 { -100.25 } else { -88.25 }; 15];
            values[5] = if pass == 1 { -100.25 } else { -52.5 };
            let raw = frame(&values).to_string();
            if n > 30 {
                assert!(step(None, &raw, n, 15.).is_err());
            }
            let reply = site_step(previous.as_deref(), &raw, n, 15.).unwrap();
            let report: Value = serde_json::from_str(&reply).unwrap();
            assert_eq!(report["armed"], pass + 1 == n);
            if pass + 1 == n {
                assert_eq!(report["quality"]["unstable"], true);
                assert_eq!(report["quality"]["prominent"][5], n - 1);
                assert_eq!(report["state"]["bins"][5]["fall"], -67.5);
                assert!(report["state"]["training"].as_array().unwrap().is_empty());
            }
            previous = Some(report["state"].to_string());
        }
    }
}
use serde_json::{Value, json};

#[test]
fn stable_neighbors_share_one_control_and_intermittent_peaks_keep_visit_gaps() {
    let mut state = None;
    for pass in 1..=12 {
        let mut values = vec![-98.; 20];
        values[1] = -60.;
        values[2] = -55.;
        if matches!(pass, 1 | 5 | 7 | 11) {
            values[15] = -49.;
        }
        let raw = frame(&values).to_string();
        let reply = site_step(state.as_deref(), &raw, 12, 15.).unwrap();
        let report: Value = serde_json::from_str(&reply).unwrap();
        if pass == 12 {
            assert_eq!(
                report["quality"]["reference_peaks"],
                json!([{"index":2,"hits":12}])
            );
            assert_eq!(
                report["quality"]["recurrent"],
                json!([{"index":15,"first":1,"gaps":[4,2,4]}])
            );
            assert!(report["state"]["bins"][15]["fall"].is_null());
        }
        state = Some(report["state"].to_string());
    }
}

fn frame(levels: &[f64]) -> Value {
    let frequencies = (0..levels.len())
        .map(|i| 88_000_000 + 100_000 * i)
        .collect::<Vec<_>>();
    json!({
        "frequencies_hz":frequencies, "level_unit":"dBm", "levels":levels,
        "settings":{
            "adapter":"tinysa-serial", "receive_profile":"tinysa-ultra-plus-zs407-receive-v1",
            "device_identity":{"info":"tinySA ULTRA+ ZS407","deviceid":"fixture-device","firmware":"test"},
            "rbw_requested_hz":30_000, "simulated":true, "artifact_kind":"raw_spectrum",
            "instrument_settings":{"lna":false,"attenuation_db":"auto"},
            "sequence":1
        }
    })
}

#[derive(Default)]
struct Window(Option<String>);
impl Window {
    fn push(&mut self, levels: &[f64]) -> Value {
        let reply = step(self.0.as_deref(), &frame(levels).to_string(), 4, 10.).unwrap();
        let value: Value = serde_json::from_str(&reply).unwrap();
        self.0 = Some(value["state"].to_string());
        value
    }

    fn trained(levels: &[f64]) -> Self {
        let mut window = Self::default();
        for pass in 1..=4 {
            let out = window.push(levels);
            assert_eq!(out["events"], json!([]));
            assert_eq!(out["learned"], pass);
            assert_eq!(out["armed"], pass == 4);
            if pass < 4 {
                assert_eq!(out["thresholds_dbm"], json!([]));
            }
        }
        window
    }

    fn expect(&mut self, levels: &[f64], expected: &[&str]) -> Value {
        let events = self.push(levels)["events"].take();
        let kinds = events
            .as_array()
            .unwrap()
            .iter()
            .map(|e| e["kind"].as_str().unwrap())
            .collect::<Vec<_>>();
        assert_eq!(kinds, expected);
        events
    }
}

#[test]
fn impulse_alerts_on_first_crossing_and_ends_once_without_retraining() {
    let mut w = Window::default();
    w.push(&[-100., -42., -100.]);
    for _ in 0..2 {
        w.push(&[-100.; 3]);
    }
    let armed = w.push(&[-100.; 3]);
    assert_eq!(armed["thresholds_dbm"][1], -90.);
    let impulse = w.expect(&[-100., -70., -100.], &["new"]);
    assert_eq!(impulse[0]["hz"], 88_100_000);
    assert_eq!(impulse[0]["reference_dbm"], -100.);
    assert_eq!(impulse[0]["threshold_dbm"], -90.);
    w.expect(&[-100.; 3], &["ended"]);
    w.expect(&[-100.; 3], &[]);
    assert_eq!(
        w.push(&[-100.; 3])["thresholds_dbm"],
        armed["thresholds_dbm"]
    );
    w.expect(&[-100., -70., -100.], &["new"]);
}

#[test]
fn adjacent_bins_share_one_event_and_confirmation_with_hysteresis() {
    let mut w = Window::trained(&[-100.; 5]);
    let found = w.expect(&[-100., -75., -60., -100., -100.], &["new"]);
    assert_eq!(found[0]["start_hz"], 88_100_000);
    assert_eq!(found[0]["stop_hz"], 88_200_000);
    assert_eq!(found[0]["hz"], 88_200_000);
    assert_eq!(found[0]["level_dbm"], -60.);
    w.expect(&[-100., -75., -60., -75., -100.], &[]);
    w.expect(&[-100., -100., -60., -75., -100.], &["persistent"]);
    w.expect(&[-100., -100., -92., -92., -100.], &[]);
    w.expect(&[-100., -100., -94., -94., -100.], &["ended"]);
    w.expect(&[-80., -100., -100., -100., -80.], &["new", "new"]);
}

#[test]
fn steady_carrier_requires_three_consecutive_losses_and_one_recovery() {
    let normal = [-100., -100., -50., -100., -100.];
    let lost = [-100.; 5];
    let mut w = Window::trained(&normal);
    w.expect(&lost, &[]);
    w.expect(&lost, &[]);
    w.expect(&normal, &[]); // a momentary dip is not a disappearance
    w.expect(&lost, &[]);
    w.expect(&lost, &[]);
    let absent = w.expect(&lost, &["gone"]);
    assert_eq!(absent[0]["hz"], 88_200_000);
    assert_eq!(absent[0]["threshold_dbm"], -60.);
    w.expect(&lost, &[]);
    w.expect(&[-100., -100., -59., -100., -100.], &[]);
    let back = w.expect(&normal, &["returned"]);
    assert_eq!(back[0]["threshold_dbm"], -57.);
    w.expect(&normal, &[]);
}

#[test]
fn flat_floor_and_unstable_peaks_do_not_become_watched_carriers() {
    let mut w = Window::default();
    for v in [-70., -85., -70., -85.] {
        w.push(&[-100., -100., v, -100., -100.]);
    }
    for _ in 0..7 {
        w.expect(&[-120.; 5], &[]);
    }
}

#[test]
fn references_are_bound_to_the_grid_instrument_settings_and_guard_parameters() {
    let w = Window::trained(&[-100.; 5]);
    let prior = w.0.as_deref();
    assert!(!prior.unwrap().contains("fixture-device"));
    let mut current = frame(&[-100.; 5]);
    current["settings"]["sequence"] = json!(42);
    current["settings"]["pass_id"] = json!("later");
    assert!(step(prior, &current.to_string(), 4, 10.).is_ok());
    assert!(step(prior, &current.to_string(), 5, 10.).is_err());
    assert!(step(prior, &current.to_string(), 4, 11.).is_err());
    for (field, value) in [
        (
            "/settings/receive_profile",
            json!("tinysa-ultra-zs405-receive-v1"),
        ),
        ("/settings/device_identity/deviceid", json!("other")),
        ("/settings/device_identity/firmware", json!("other")),
        ("/settings/rbw_requested_hz", json!(10_000)),
        ("/settings/instrument_settings/lna", json!(true)),
        ("/settings/simulated", json!(false)),
        ("/frequencies_hz/1", json!(88_100_001)),
    ] {
        let mut next = current.clone();
        *next.pointer_mut(field).unwrap() = value;
        assert!(step(prior, &next.to_string(), 4, 10.).is_err(), "{field}");
    }
}

#[test]
fn partial_or_malformed_sweeps_never_count_as_evidence_of_loss() {
    for (key, value) in [
        ("level_unit", json!("s_meter_count")),
        ("levels", json!([-100.])),
        ("levels", json!([-100., null, -100.])),
        ("frequencies_hz", json!([4, 4, 5])),
        ("frequencies_hz", json!([3, 2, 1])),
        ("settings", json!({})),
    ] {
        let mut sample = frame(&[-100.; 3]);
        sample[key] = value;
        assert!(step(None, &sample.to_string(), 4, 10.).is_err());
    }
    for (k, v) in [
        ("overload", json!(true)),
        ("incomplete", json!(true)),
        ("artifact_kind", json!("processed_trace")),
    ] {
        let mut sample = frame(&[-100.; 3]);
        sample["settings"][k] = v;
        assert!(step(None, &sample.to_string(), 4, 10.).is_err());
    }
    let sample = frame(&[-100.; 3]).to_string();
    for (n, d) in [(3, 10.), (31, 10.), (5, 2.), (6, 31.), (6, f64::NAN)] {
        assert!(step(None, &sample, n, d).is_err());
    }
    assert!(step(None, &frame(&[-100.; 291]).to_string(), 4, 10.).is_err());
    assert!(step(None, &" ".repeat(512 * 1024 + 1), 4, 10.).is_err());
    assert!(step(Some("{}"), &sample, 4, 10.).is_err());
    let w = Window::trained(&[-100.; 3]);
    let mut previous: Value = serde_json::from_str(w.0.as_ref().unwrap()).unwrap();
    previous["bins"][0]["high"] = json!(255);
    assert!(step(Some(&previous.to_string()), &sample, 4, 10.).is_err());
}

#[test]
fn compact_android_numbers_and_a_64_bit_hz_grid_round_trip() {
    let mut sample = frame(&[-100., -0., -100.]);
    sample["frequencies_hz"] = json!([5_999_800_000u64, 5_999_900_000u64, 6_000_000_000u64]);
    let mut state = None;
    for _ in 0..4 {
        let raw = step(state.as_deref(), &sample.to_string(), 4, 10.).unwrap();
        let mut value: Value = serde_json::from_str(&raw).unwrap();
        // JSONObject writes e.g. -100 rather than -100.0 for whole dBm values.
        fn compact(n: &mut Value) {
            match n {
                Value::Array(rows) => rows.iter_mut().for_each(compact),
                Value::Object(map) => map.values_mut().for_each(compact),
                Value::Number(v) if v.is_f64() && v.as_f64().unwrap().fract() == 0.0 => {
                    *n = json!(v.as_f64().unwrap() as i64)
                }
                _ => (),
            }
        }
        compact(&mut value["state"]);
        state = Some(value["state"].to_string());
    }
    sample["levels"][2] = json!(-58);
    let raised = step(state.as_deref(), &sample.to_string(), 4, 10.).unwrap();
    assert_eq!(
        serde_json::from_str::<Value>(&raised).unwrap()["events"][0]["hz"],
        6_000_000_000u64
    );
}
