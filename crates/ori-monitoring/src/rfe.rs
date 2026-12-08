use crate::Sweep;
use ori_contracts::JSONObject;
use serde_json::Value;

/// Only Standard 01.34 hardware readback from a Normal raw frame can
/// participate in an automatic baseline. Preserve every frequency and dBm.
pub fn normal_sweep(sweep: &Sweep) -> bool {
    let Some(s) = sweep.settings.as_ref() else {
        return false;
    };
    let (low, high, input) = match s.get("active_board").and_then(Value::as_str) {
        Some("main") => (240_000_000, 960_000_000, "left"),
        Some("expansion") => (15_000_000, 2_700_000_000, "right"),
        _ => return false,
    };
    let (
        Some(start),
        Some(stop),
        Some(step),
        Some(board_low),
        Some(board_high),
        Some(span),
        Some(offset),
    ) = (
        s.get("start_hz").and_then(Value::as_u64),
        s.get("stop_hz").and_then(Value::as_u64),
        s.get("step_hz").and_then(Value::as_u64),
        s.get("board_min_hz").and_then(Value::as_u64),
        s.get("board_max_hz").and_then(Value::as_u64),
        s.get("board_max_span_hz").and_then(Value::as_u64),
        s.get("offset_db").and_then(Value::as_i64),
    )
    else {
        return false;
    };
    let Some(identity) = s.get("device_identity").and_then(Value::as_object) else {
        return false;
    };
    detector_readback_map(s, "normal", 0, "raw_spectrum")
        && identity.get("firmware").and_then(Value::as_str) == Some("01.34")
        && identity.get("main_model").and_then(Value::as_u64) == Some(3)
        && identity.get("expansion_model").and_then(Value::as_u64) == Some(5)
        && s.get("receive_profile").and_then(Value::as_str)
            == Some("rf-explorer-3g-combo-standard-1.34")
        && s.get("timing_source").and_then(Value::as_str) == Some("host_frame_read")
        && s.get("level_encoding").and_then(Value::as_str) == Some("dBm = offset_db - u8 / 2")
        && s.get("simulated").and_then(Value::as_bool) == Some(false)
        && s.get("active_input").and_then(Value::as_str) == Some(input)
        && s.get("rbw_hz")
            .and_then(Value::as_u64)
            .is_some_and(|v| (3000..=600000).contains(&v))
        && s.get("amplitude_top_dbm")
            .and_then(Value::as_i64)
            .zip(s.get("amplitude_bottom_dbm").and_then(Value::as_i64))
            .is_some_and(|(a, b)| a > b)
        && low <= board_low
        && board_low <= start
        && stop <= board_high
        && board_high <= high
        && stop > start
        && stop - start <= span
        && step > 0
        && step.checked_mul(111).and_then(|n| start.checked_add(n)) == Some(stop)
        && sweep.level_unit == "dBm"
        && s.get("points").is_some_and(|v| *v == 112)
        && sweep.frequencies_hz.len() == 112
        && sweep.levels.len() == 112
        && sweep
            .frequencies_hz
            .iter()
            .enumerate()
            .all(|(i, hz)| *hz == start + i as u64 * step)
        && sweep.levels.iter().all(|level| {
            let code = (offset as f64 - level) * 2.;
            (0.0..=255.).contains(&code) && code.fract() == 0.
        })
}

fn detector_readback_fields<'a>(
    get: impl Fn(&str) -> Option<&'a Value>,
    detector: &str,
    code: u8,
    kind: &str,
) -> bool {
    let Some(identity) = get("device_identity").and_then(Value::as_object) else {
        return false;
    };
    get("adapter").and_then(Value::as_str) == Some("rf-explorer-3g-serial")
        && get("device_mode").and_then(Value::as_str) == Some("spectrum_analyzer")
        && get("generator_output").is_none_or(|value| value == "off")
        && identity.get("main_model").is_some_and(|v| *v == 3)
        && identity.get("expansion_model").is_some_and(|v| *v == 5)
        && identity.get("firmware").and_then(Value::as_str) == Some("01.34")
        && get("receive_profile").and_then(Value::as_str)
            == Some("rf-explorer-3g-combo-standard-1.34")
        && get("simulated").and_then(Value::as_bool) == Some(false)
        && get("detector").and_then(Value::as_str) == Some(detector)
        && get("detector_code").is_some_and(|v| *v == code)
        && get("artifact_kind").and_then(Value::as_str) == Some(kind)
        && get("settings_source").and_then(Value::as_str) == Some("device_readback")
        && get("settings_readback").and_then(Value::as_bool) == Some(true)
}

fn detector_readback_map(s: &JSONObject, detector: &str, code: u8, kind: &str) -> bool {
    detector_readback_fields(|k| s.get(k), detector, code, kind)
}

fn detector_readback(s: &Value, detector: &str, code: u8, kind: &str) -> bool {
    let Some(obj) = s.as_object() else {
        return false;
    };
    detector_readback_fields(|k| obj.get(k), detector, code, kind)
}

pub fn normal_readback(s: &Value) -> bool {
    detector_readback(s, "normal", 0, "raw_spectrum")
}

pub fn max_hold_readback(s: &Value) -> bool {
    detector_readback(s, "max_hold", 4, "processed_trace")
}
