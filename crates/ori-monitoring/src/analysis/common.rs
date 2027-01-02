//! Request parsing and source decoding shared by native analyses.

use super::{Error, Result};
use ori_contracts::UtcTimestamp;
use serde::Serialize;
use serde_json::{Map, Number, Value};
use std::cmp::Ordering;

pub const MAX_COMPARISON_POINTS: usize = 16_384;
pub const MAX_SAFE_FREQUENCY_HZ: i64 = 9_007_199_254_740_991;
const SWEEP_METADATA_KEYS: [&str; 2] = ["sequence", "measurement_qualification"];
const UNKNOWN_SETTING: &str = "Настройки содержат неизвестное или неподдерживаемое значение";

/// Python `str.isspace`.
pub fn is_python_space(ch: char) -> bool {
    ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch)
}

/// Python `str.strip()`.
pub fn python_strip(text: &str) -> &str {
    text.trim_matches(is_python_space)
}

/// The object when it has every required key and nothing beyond the optional ones.
pub fn fields<'a>(
    payload: &'a Value,
    required: &[&str],
    optional: &[&str],
) -> Option<&'a Map<String, Value>> {
    let object = payload.as_object()?;
    let known = object
        .keys()
        .all(|key| required.contains(&key.as_str()) || optional.contains(&key.as_str()));
    (known && required.iter().all(|key| object.contains_key(*key))).then_some(object)
}

/// A non-blank string of at most `limit` code points, returned unchanged.
pub fn text_id(value: &Value, limit: usize) -> Option<&str> {
    value
        .as_str()
        .filter(|text| !python_strip(text).is_empty() && text.chars().count() <= limit)
}

fn is_integer_token(number: &Number) -> bool {
    !number.as_str().contains(['.', 'e', 'E'])
}

/// Whether Python `json.loads` reads the value as an `int` of any size.
pub fn is_integer(value: &Value) -> bool {
    matches!(value, Value::Number(number) if is_integer_token(number))
}

/// A JSON integer (never `1.0` or a boolean) that fits in `i64`.
pub fn integer(value: &Value) -> Option<i64> {
    match value {
        Value::Number(number) if is_integer_token(number) => number.as_str().parse().ok(),
        _ => None,
    }
}

/// A finite JSON number as `float`; booleans and overflowing integers fail.
pub fn finite(value: &Value) -> Option<f64> {
    match value {
        Value::Number(number) => number
            .as_str()
            .parse::<f64>()
            .ok()
            .filter(|number| number.is_finite()),
        _ => None,
    }
}

/// A float spelled the way Python serializes it (`1.0`, not `1`).
pub fn float(value: f64) -> Value {
    Number::from_f64(value).map_or(Value::Null, Value::Number)
}

pub fn floats(values: &[f64]) -> Value {
    Value::Array(values.iter().copied().map(float).collect())
}

/// Convert a typed result without passing opaque metadata through `Value`'s
/// own deserializer.
pub fn to_value<T: Serialize + ?Sized>(value: &T) -> Result<Value> {
    let bytes = ori_contracts::to_json_vec(value).map_err(|_| Error::internal())?;
    ori_contracts::parse_json_value(&bytes, usize::MAX).map_err(|_| Error::internal())
}

/// Python `format_time`: microseconds only when they are not zero.
pub fn format_time(stamp: &UtcTimestamp) -> String {
    match stamp.as_str().strip_suffix(".000000Z") {
        Some(prefix) => format!("{prefix}Z"),
        None => stamp.as_str().to_owned(),
    }
}

/// An archived sweep decoded like `radioinspector.contracts.Sweep`.
#[derive(Debug, Clone)]
pub struct SourceSweep {
    pub id: String,
    pub session_id: String,
    pub stream_id: String,
    pub started_at: String,
    pub ended_at: String,
    pub start_us: i64,
    pub end_us: i64,
    /// Frequencies above `i64::MAX` saturate; the gates reject them anyway.
    pub frequencies_hz: Vec<i64>,
    pub levels: Vec<f64>,
    pub level_unit: String,
    pub settings: Value,
}

impl SourceSweep {
    pub fn parse(raw: &Value) -> Result<Self> {
        Self::decode(raw).ok_or_else(|| Error::protocol("Invalid source DTO"))
    }

    fn decode(raw: &Value) -> Option<Self> {
        let text = |key: &str| {
            raw[key]
                .as_str()
                .filter(|text| !python_strip(text).is_empty())
                .map(str::to_owned)
        };
        let stamp = |key: &str| raw["interval"][key].as_str()?.parse::<UtcTimestamp>().ok();
        let (start, end) = (stamp("started_at")?, stamp("ended_at")?);
        let frequencies_hz = raw["frequencies_hz"]
            .as_array()?
            .iter()
            .map(|value| {
                let token = value.as_number().filter(|n| is_integer_token(n))?.as_str();
                if token.starts_with('-') {
                    return None;
                }
                Some(token.parse::<i64>().unwrap_or(i64::MAX))
            })
            .collect::<Option<Vec<_>>>()?;
        let levels = raw["levels"]
            .as_array()?
            .iter()
            .map(finite)
            .collect::<Option<Vec<_>>>()?;
        let settings = raw["settings"].clone();
        if frequencies_hz.is_empty()
            || frequencies_hz.len() != levels.len()
            || frequencies_hz.windows(2).any(|pair| pair[1] < pair[0])
            || end < start
            || !settings.is_object()
        {
            return None;
        }
        Some(Self {
            id: text("id")?,
            session_id: text("session_id")?,
            stream_id: text("stream_id")?,
            started_at: format_time(&start),
            ended_at: format_time(&end),
            start_us: start.unix_micros(),
            end_us: end.unix_micros(),
            frequencies_hz,
            levels,
            level_unit: text("level_unit")?,
            settings,
        })
    }

    pub fn interval(&self) -> Value {
        let mut interval = Map::new();
        interval.insert("started_at".into(), self.started_at.clone().into());
        interval.insert("ended_at".into(), self.ended_at.clone().into());
        Value::Object(interval)
    }

    /// `{id, interval, levels, level_unit, settings}` as comparison results carry it.
    pub fn measurement(&self) -> Map<String, Value> {
        let mut item = Map::new();
        item.insert("id".into(), self.id.clone().into());
        item.insert("interval".into(), self.interval());
        item.insert("levels".into(), floats(&self.levels));
        item.insert("level_unit".into(), self.level_unit.clone().into());
        item.insert("settings".into(), self.settings.clone());
        item
    }
}

fn check_setting(value: &Value, allow_null: bool) -> std::result::Result<(), &'static str> {
    match value {
        Value::Null if allow_null => Ok(()),
        Value::Null => Err(UNKNOWN_SETTING),
        Value::Bool(_) | Value::String(_) => Ok(()),
        Value::Number(number) => {
            if !is_integer_token(number) && finite(value).is_none() {
                Err("Настройки содержат неконечное число")
            } else {
                Ok(())
            }
        }
        Value::Array(items) => items
            .iter()
            .try_for_each(|item| check_setting(item, allow_null)),
        Value::Object(map) => {
            let mut keys: Vec<_> = map.keys().collect();
            keys.sort();
            keys.into_iter()
                .try_for_each(|key| check_setting(&map[key], allow_null))
        }
    }
}

/// Validate recorded acquisition settings like `sweep_comparison._settings_key`.
pub fn check_settings(settings: &Value) -> std::result::Result<&Map<String, Value>, &'static str> {
    let map = settings.as_object().ok_or(UNKNOWN_SETTING)?;
    let mut recorded = 0;
    for (key, value) in map {
        if SWEEP_METADATA_KEYS.contains(&key.as_str()) {
            check_setting(value, true)?;
        } else {
            recorded += 1;
        }
    }
    if recorded == 0 {
        return Err("В свипе не записаны настройки измерения");
    }
    let mut keys: Vec<_> = map
        .keys()
        .filter(|key| !SWEEP_METADATA_KEYS.contains(&key.as_str()))
        .collect();
    keys.sort();
    for key in keys {
        check_setting(&map[key], false)?;
    }
    Ok(map)
}

/// Decimal digits of an integral float, for exact comparison with big integers.
fn integral_digits(value: f64) -> Option<String> {
    (value.is_finite() && value.fract() == 0.0).then(|| {
        if value == 0.0 {
            "0".to_owned()
        } else {
            format!("{value:.0}")
        }
    })
}

fn same_number(left: &Number, right: &Number) -> bool {
    let as_float = |number: &Number| number.as_str().parse::<f64>().unwrap_or(f64::NAN);
    match (is_integer_token(left), is_integer_token(right)) {
        (true, true) => left.as_str() == right.as_str(),
        (false, false) => as_float(left).partial_cmp(&as_float(right)) == Some(Ordering::Equal),
        (true, false) => integral_digits(as_float(right)).as_deref() == Some(left.as_str()),
        (false, true) => integral_digits(as_float(left)).as_deref() == Some(right.as_str()),
    }
}

/// Type-aware equality: `1 == 1.0`, but `true != 1`.
pub fn same_setting(left: &Value, right: &Value) -> bool {
    match (left, right) {
        (Value::Number(a), Value::Number(b)) => same_number(a, b),
        (Value::Array(a), Value::Array(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(a, b)| same_setting(a, b))
        }
        (Value::Object(a), Value::Object(b)) => {
            a.len() == b.len()
                && a.iter()
                    .all(|(key, a)| b.get(key).is_some_and(|b| same_setting(a, b)))
        }
        _ => left == right,
    }
}

fn same_acquisition(left: &Map<String, Value>, right: &Map<String, Value>) -> bool {
    let recorded = |map: &Map<String, Value>| {
        map.keys()
            .filter(|key| !SWEEP_METADATA_KEYS.contains(&key.as_str()))
            .count()
    };
    recorded(left) == recorded(right)
        && left
            .iter()
            .filter(|(key, _)| !SWEEP_METADATA_KEYS.contains(&key.as_str()))
            .all(|(key, a)| right.get(key).is_some_and(|b| same_setting(a, b)))
}

/// Port of `sweep_comparison.validate_sweep_compatibility`. Callers choose the
/// 409 code that wraps the returned message.
pub fn check_compatibility(
    session_id: &str,
    reference: &SourceSweep,
    target: &SourceSweep,
) -> std::result::Result<(), String> {
    let refuse = |message: &str| Err(message.to_owned());
    if reference.session_id != session_id || target.session_id != session_id {
        return refuse("Оба свипа должны принадлежать выбранному сеансу");
    }
    if reference.stream_id != target.stream_id {
        return refuse("Свипы должны принадлежать одному потоку");
    }
    if reference.level_unit != "dBm" || target.level_unit != "dBm" {
        return refuse("Сравнение поддерживает только исходные уровни dBm");
    }
    if reference.frequencies_hz != target.frequencies_hz {
        return refuse("Частотные сетки свипов должны совпадать без интерполяции");
    }
    let points = reference.frequencies_hz.len();
    if !(1..=MAX_COMPARISON_POINTS).contains(&points) {
        return Err(format!(
            "Сравнение поддерживает не более {MAX_COMPARISON_POINTS} точек без усечения"
        ));
    }
    let left = check_settings(&reference.settings)?;
    let right = check_settings(&target.settings)?;
    if !same_acquisition(left, right) {
        return refuse("Записанные настройки измерения свипов различаются");
    }
    for sweep in [reference, target] {
        if sweep.levels.len() != points || sweep.levels.iter().any(|level| !level.is_finite()) {
            return refuse("Уровни должны быть конечными и соответствовать частотной сетке");
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn parse(text: &str) -> Value {
        ori_contracts::parse_json_value(text.as_bytes(), 4096).unwrap()
    }

    #[test]
    fn numbers_follow_python_types() {
        assert_eq!(integer(&parse("16")), Some(16));
        assert_eq!(integer(&parse("16.0")), None);
        assert_eq!(integer(&parse("1e1")), None);
        assert_eq!(integer(&json!(true)), None);
        assert!(is_integer(&parse("100000000000000000000")));
        assert_eq!(finite(&json!(true)), None);
        assert_eq!(finite(&parse(&format!("1{}", "0".repeat(400)))), None);
        assert!(same_setting(&parse("1"), &parse("1.0")));
        assert!(same_setting(&parse("-0.0"), &parse("0")));
        assert!(same_setting(
            &parse("100000000000000000000"),
            &parse("1e20")
        ));
        assert!(!same_setting(
            &parse("9007199254740993"),
            &parse("9007199254740992.0")
        ));
        assert!(!same_setting(&json!(true), &json!(1)));
        assert_eq!(text_id(&json!("\u{1c} "), 8), None);
    }
}
