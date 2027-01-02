//! Validation of relative-period and mask-period requests.

use super::mask::checked_mask;
use super::{DEFAULT_MARGIN_DB, DEFAULT_WINDOW_POINTS, MaskRequest, RelativeRequest};
use crate::journal::period_bounds;
use serde_json::{Value, json};

fn optional_stream(payload: &serde_json::Map<String, Value>) -> Result<Option<String>, String> {
    match payload.get("stream_id") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(stream))
            if !stream.trim().is_empty() && stream.chars().count() <= 128 =>
        {
            Ok(Some(stream.clone()))
        }
        _ => Err("stream_id должен быть непустой строкой до 128 символов или null".to_owned()),
    }
}

fn optional_bound<'a>(
    payload: &'a serde_json::Map<String, Value>,
    key: &str,
    message: &str,
) -> Result<Option<&'a str>, String> {
    match payload.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) => Ok(Some(text.as_str())),
        _ => Err(message.to_owned()),
    }
}

pub(super) const INVALID_WINDOW: &str = "window_points должен быть нечётным целым от 3 до 101";

pub(super) fn valid_window(window: i64) -> bool {
    (3..=101).contains(&window) && window % 2 == 1
}

pub fn validate_threshold_parameters(
    window_points: &Value,
    margin_db: &Value,
) -> Result<(i64, f64), String> {
    let window = match window_points {
        Value::Number(number)
            if number.as_i64().is_some()
                && number.as_f64() == number.as_i64().map(|v| v as f64) =>
        {
            number.as_i64().unwrap_or(0)
        }
        _ => return Err(INVALID_WINDOW.to_owned()),
    };
    if !valid_window(window) {
        return Err(INVALID_WINDOW.to_owned());
    }
    if margin_db.is_boolean() {
        return Err("margin_db должен быть конечным числом от 0 до 120 dB".to_owned());
    }
    let Some(margin) = margin_db
        .as_f64()
        .filter(|value| value.is_finite() && (0.0..=120.0).contains(value))
    else {
        return Err("margin_db должен быть конечным числом от 0 до 120 dB".to_owned());
    };
    Ok((window, margin))
}

pub fn validate_relative_request(payload: &Value) -> Result<RelativeRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос относительного порога за период".to_owned());
    };
    if obj.keys().any(|key| {
        !matches!(
            key.as_str(),
            "stream_id" | "from" | "until" | "window_points" | "margin_db"
        )
    }) {
        return Err(
            "Запрос относительного порога за период принимает необязательные stream_id, from, until, window_points, margin_db"
                .to_owned(),
        );
    }
    let window = obj
        .get("window_points")
        .cloned()
        .unwrap_or(json!(DEFAULT_WINDOW_POINTS));
    let margin = obj
        .get("margin_db")
        .cloned()
        .unwrap_or(json!(DEFAULT_MARGIN_DB));
    let (window_points, margin_db) = validate_threshold_parameters(&window, &margin)?;
    let stream_id = optional_stream(obj)?;
    let raw_from = optional_bound(obj, "from", "время начала периода должно быть ISO-строкой")?;
    let raw_until = optional_bound(obj, "until", "время конца периода должно быть ISO-строкой")?;
    let (begin, end) = period_bounds(raw_from, raw_until)?;
    Ok(RelativeRequest {
        stream_id,
        from: begin.as_ref().map(|(_, text)| text.clone()),
        from_us: begin.map(|(us, _)| us),
        until: end.as_ref().map(|(_, text)| text.clone()),
        until_us: end.map(|(us, _)| us),
        window_points,
        margin_db,
    })
}

pub fn validate_mask_request(payload: &Value) -> Result<MaskRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос маски за период".to_owned());
    };
    if !obj.contains_key("mask")
        || obj
            .keys()
            .any(|key| !matches!(key.as_str(), "stream_id" | "from" | "until" | "mask"))
    {
        return Err(
            "Запрос маски за период принимает mask и необязательные stream_id, from, until"
                .to_owned(),
        );
    }
    let mask = checked_mask(&obj["mask"])?;
    let stream_id = optional_stream(obj)?;
    let raw_from = optional_bound(obj, "from", "время начала периода должно быть ISO-строкой")?;
    let raw_until = optional_bound(obj, "until", "время конца периода должно быть ISO-строкой")?;
    let (begin, end) = period_bounds(raw_from, raw_until)?;
    Ok(MaskRequest {
        stream_id,
        from: begin.as_ref().map(|(_, text)| text.clone()),
        from_us: begin.map(|(us, _)| us),
        until: end.as_ref().map(|(_, text)| text.clone()),
        until_us: end.map(|(us, _)| us),
        mask,
    })
}
