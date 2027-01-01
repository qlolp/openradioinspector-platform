//! Native ports of `field-strength-rms-v2`, `rf-explorer-band-power` and
//! `sweep-tolerance-envelope` (`radioinspector.field_strength`,
//! `radioinspector.units`, `radioinspector.sweep_research`).

use super::common::{
    MAX_COMPARISON_POINTS, MAX_SAFE_FREQUENCY_HZ, SourceSweep, fields, finite, float, floats,
    integer, is_integer, python_strip, same_setting, text_id,
};
use super::{Analysis, Error, Input, Result, Sources};
use crate::journal::hex_lower;
use chrono::{Datelike, NaiveDate, TimeDelta};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::hint::black_box;

pub const ANALYSES: &[Analysis] = &[
    Analysis::with_sources("field_strength_rms_v2", field_strength, field_sources),
    Analysis::with_sources("rf_explorer_band_power", band_power, band_sources),
    Analysis::with_sources(
        "sweep_tolerance_envelope",
        tolerance_envelope,
        tolerance_sources,
    ),
];

const INT_OVERFLOW: &str = "int too large to convert to float";
const NOT_FINITE: &str = "Result is not finite UTF-8 JSON";

fn object<const N: usize>(items: [(&str, Value); N]) -> Value {
    Value::Object(
        items
            .into_iter()
            .map(|(key, value)| (key.to_owned(), value))
            .collect(),
    )
}

fn select(ids: Vec<&str>) -> Sources {
    Sources::Ids {
        sweeps: ids.into_iter().map(str::to_owned).collect(),
        candidates: Vec::new(),
    }
}

fn load(input: &Input<'_>, id: &str) -> Result<SourceSweep> {
    SourceSweep::parse(input.sweep(id)?)
}

/// `to_primitive(sweep)` in dataclass field order.
fn original(sweep: &SourceSweep) -> Value {
    object([
        ("session_id", sweep.session_id.as_str().into()),
        ("stream_id", sweep.stream_id.as_str().into()),
        ("interval", sweep.interval()),
        (
            "frequencies_hz",
            Value::Array(sweep.frequencies_hz.iter().map(|&hz| hz.into()).collect()),
        ),
        ("levels", floats(&sweep.levels)),
        ("level_unit", sweep.level_unit.as_str().into()),
        ("id", sweep.id.as_str().into()),
        ("settings", sweep.settings.clone()),
    ])
}

// ---------------------------------------------------------------- time

fn digits(bytes: &[u8], count: usize) -> Option<u32> {
    let part = bytes.get(..count)?;
    part.iter().try_fold(0u32, |sum, &byte| {
        byte.is_ascii_digit()
            .then(|| sum * 10 + u32::from(byte - b'0'))
    })
}

/// `HH[:MM[:SS]]` or the compact `HH[MM[SS]]`; returns components and the rest.
fn clock(bytes: &[u8]) -> Option<([u32; 3], &[u8])> {
    let mut parts = [digits(bytes, 2)?, 0, 0];
    let mut rest = &bytes[2..];
    let colon = rest.first() == Some(&b':');
    for part in &mut parts[1..] {
        let next = if colon {
            match rest.strip_prefix(b":") {
                Some(next) => next,
                None => break,
            }
        } else if rest.first().is_some_and(u8::is_ascii_digit) {
            rest
        } else {
            break;
        };
        *part = digits(next, 2)?;
        rest = &next[2..];
    }
    Some((parts, rest))
}

enum Stamp {
    Utc(i64),
    Naive,
    OutOfRange,
}

/// The calendar forms of `datetime.fromisoformat` used for calibration bounds.
fn iso_stamp(text: &str) -> Option<Stamp> {
    let bytes = text.as_bytes();
    let (year, month, day, used) = if bytes.get(4) == Some(&b'-') {
        if bytes.get(7) != Some(&b'-') {
            return None;
        }
        (
            digits(bytes, 4)?,
            digits(&bytes[5..], 2)?,
            digits(&bytes[8..], 2)?,
            10,
        )
    } else {
        (
            digits(bytes, 4)?,
            digits(&bytes[4..], 2)?,
            digits(&bytes[6..], 2)?,
            8,
        )
    };
    if year == 0 {
        return None;
    }
    let date = NaiveDate::from_ymd_opt(year as i32, month, day)?;
    let Some(separator) = text[used..].chars().next() else {
        return Some(Stamp::Naive);
    };
    let rest = &bytes[used + separator.len_utf8()..];
    let ([hour, minute, second], mut rest) = clock(rest)?;
    let mut micros = 0;
    if let Some(fraction) = rest.strip_prefix(b".").or_else(|| rest.strip_prefix(b",")) {
        let count = fraction.iter().take_while(|b| b.is_ascii_digit()).count();
        let padded = fraction[..count].iter().chain(b"000000").take(6);
        for &digit in padded {
            micros = micros * 10 + u32::from(digit - b'0');
        }
        rest = &fraction[count..];
    }
    let local = date.and_hms_micro_opt(hour, minute, second, micros)?;
    let Some((&sign, zone)) = rest.split_first() else {
        return Some(Stamp::Naive);
    };
    if sign != b'+' && sign != b'-' {
        return None;
    }
    let ([hours, minutes, seconds], tail) = clock(zone)?;
    let offset = i64::from(hours * 3600 + minutes * 60 + seconds);
    if !tail.is_empty() || offset >= 86_400 {
        return None;
    }
    let offset = if sign == b'-' { -offset } else { offset };
    let utc = local - TimeDelta::seconds(offset);
    if !(1..=9999).contains(&utc.year()) {
        return Some(Stamp::OutOfRange);
    }
    Some(Stamp::Utc(utc.and_utc().timestamp_micros()))
}

fn parse_time(value: &Value, field: &str) -> Result<i64> {
    let text = value
        .as_str()
        .filter(|text| !python_strip(text).is_empty())
        .ok_or_else(|| Error::invalid(format!("{field} должно быть ISO-строкой")))?;
    let stamp = match text.strip_suffix('Z') {
        Some(prefix) => iso_stamp(&format!("{prefix}+00:00")),
        None => iso_stamp(text),
    };
    match stamp {
        Some(Stamp::Utc(micros)) => Ok(micros),
        Some(Stamp::Naive) => Err(Error::invalid(format!(
            "{field} должно содержать часовой пояс"
        ))),
        Some(Stamp::OutOfRange) => Err(Error::invalid("date value out of range")),
        None => Err(Error::invalid(format!("Некорректное {field}: {text}"))),
    }
}

// ---------------------------------------------------------------- units

fn normalize_unit(unit: &str) -> Option<&str> {
    let raw = python_strip(unit);
    if raw.is_empty() {
        return None;
    }
    let key = raw.to_lowercase().replace(' ', "");
    let known = match key.as_str() {
        "дбмкв" | "dbuv" => "dBuV",
        "дбмкв/м" | "dbuv/m" => "dBuV/m",
        "дбмв" | "dbmv" => "dBmV",
        "дбм" | "dbm" => "dBm",
        "дбвт" | "dbw" => "dBW",
        "дбв/м" | "dbv/m" => "dBV/m",
        _ => match key.replace(['µ', 'μ'], "u").as_str() {
            "uv" => "uV",
            "mv" => "mV",
            "uw" => "uW",
            _ => raw,
        },
    };
    Some(known)
}

/// `10.0 ** exponent`, which raises on overflow. The opaque base keeps LLVM
/// from substituting `exp10`, whose last bit can differ from libm `pow`.
fn pow10(exponent: f64) -> Option<f64> {
    checked(black_box(10.0f64).powf(exponent))
}

fn checked(value: f64) -> Option<f64> {
    value.is_finite().then_some(value)
}

fn log10(value: f64) -> Option<f64> {
    (value > 0.0).then(|| value.log10())
}

fn is_field_unit(unit: &str) -> bool {
    matches!(unit, "dBuV/m" | "dBV/m" | "V/m" | "mV/m" | "uV/m")
}

/// `convert(value, unit, 'dBuV/m')` for a field unit.
fn field_to_dbuv_per_m(value: f64, unit: &str) -> Option<f64> {
    let volts = match unit {
        "dBuV/m" => return Some(value),
        "dBV/m" => pow10(value / 20.0)?,
        "V/m" => value,
        "mV/m" => value / 1e3,
        _ => value / 1e6,
    };
    checked(20.0 * log10(volts / 1e-6)?)
}

/// `convert(value, unit, 'dBuV', impedance=...)` for a power or voltage unit.
fn input_to_dbuv(value: f64, unit: &str, impedance: f64) -> Option<f64> {
    let watts = match unit {
        "dBuV" => return Some(value),
        "dBW" => Some(pow10(value / 10.0)?),
        "dBm" => Some(pow10(value / 10.0)? / 1000.0),
        "W" => Some(value),
        "mW" => Some(value / 1e3),
        "uW" => Some(value / 1e6),
        _ => None,
    };
    let volts = match (watts, unit) {
        (Some(watts), _) => (watts * impedance).sqrt(),
        (None, "dBmV") => 1e-3 * pow10(value / 20.0)?,
        (None, "V") => value,
        (None, "mV") => value / 1e3,
        (None, "uV") => value / 1e6,
        _ => return None,
    };
    checked(20.0 * log10(volts * 1e6)?)
}

// ---------------------------------------------------------------- field strength

const PROFILE_FIELDS: [&str; 13] = [
    "id",
    "version",
    "instrument_profile",
    "measurement_chain_id",
    "reference_plane",
    "impedance_ohm",
    "detector",
    "rbw_hz",
    "waveform",
    "valid_from",
    "valid_until",
    "uncertainty_basis",
    "points",
];
const CONTEXT_FIELDS: [&str; 7] = [
    "instrument_profile",
    "measurement_chain_id",
    "reference_plane",
    "impedance_ohm",
    "detector",
    "rbw_hz",
    "waveform",
];
const POINT_FIELDS: [&str; 6] = [
    "frequency_hz",
    "antenna_factor_db_per_m",
    "cable_loss_db",
    "preamp_gain_db",
    "level_correction_db",
    "uncertainty_db",
];

fn unavailable(message: impl Into<String>) -> Error {
    Error::incompatible("field_strength_unavailable", message)
}

fn number(value: &Value, name: &str, minimum: Option<f64>) -> Result<f64> {
    match finite(value) {
        Some(number) if minimum.is_none_or(|minimum| number >= minimum) => Ok(number),
        None if is_integer(value) => Err(Error::invalid(INT_OVERFLOW)),
        _ => Err(Error::invalid(format!(
            "{name}: требуется конечное число в допустимом диапазоне"
        ))),
    }
}

fn text<'a>(value: &'a Value, name: &str) -> Result<&'a str> {
    text_id(value, 512)
        .ok_or_else(|| Error::invalid(format!("{name}: требуется непустая строка до 512 символов")))
}

fn frequency(value: &Value) -> Result<i64> {
    integer(value)
        .filter(|hz| (0..=MAX_SAFE_FREQUENCY_HZ).contains(hz))
        .ok_or_else(|| Error::invalid("frequency_hz: требуются целые неотрицательные Гц"))
}

fn get(value: &Value) -> f64 {
    finite(value).unwrap_or(f64::NAN)
}

struct FieldRequest<'a> {
    sweep_id: &'a str,
    frequency_hz: i64,
    profile: &'a Value,
    points: Vec<(i64, &'a Value)>,
    valid: (i64, i64),
}

impl<'a> FieldRequest<'a> {
    fn parse(payload: &'a Value) -> Result<Self> {
        let request = fields(payload, &["sweep_id", "frequency_hz", "calibration"], &[])
            .ok_or_else(|| {
                Error::invalid("Требуются только sweep_id, frequency_hz и calibration")
            })?;
        let sweep_id = text(&request["sweep_id"], "sweep_id")?;
        let frequency_hz = frequency(&request["frequency_hz"])?;
        let profile = &request["calibration"];
        let p = fields(profile, &PROFILE_FIELDS, &[]).ok_or_else(|| {
            Error::invalid("Неполный или неизвестный формат калибровочного профиля")
        })?;
        for name in [
            "id",
            "instrument_profile",
            "measurement_chain_id",
            "reference_plane",
            "uncertainty_basis",
        ] {
            text(&p[name], name)?;
        }
        if !integer(&p["version"]).is_some_and(|v| (1..=MAX_SAFE_FREQUENCY_HZ).contains(&v)) {
            return Err(Error::invalid(
                "version: требуется положительное целое число",
            ));
        }
        if p["detector"] != "RMS" || p["waveform"] != "CW" {
            return Err(Error::invalid(
                "Метод v2 поддерживает только подтверждённые RMS/CW условия",
            ));
        }
        number(&p["impedance_ohm"], "impedance_ohm", Some(1e-12))?;
        number(&p["rbw_hz"], "rbw_hz", Some(1e-12))?;
        let valid = (
            parse_time(&p["valid_from"], "started_at")?,
            parse_time(&p["valid_until"], "ended_at")?,
        );
        if valid.1 < valid.0 {
            return Err(Error::invalid(
                "ended_at не может предшествовать started_at",
            ));
        }
        let items = p["points"]
            .as_array()
            .filter(|items| (1..=128).contains(&items.len()))
            .ok_or_else(|| Error::invalid("Нужно от 1 до 128 калибровочных точек"))?;
        let mut points = Vec::with_capacity(items.len());
        let mut previous = -1;
        for item in items {
            let point = fields(item, &POINT_FIELDS, &[])
                .ok_or_else(|| Error::invalid("Неполная калибровочная точка"))?;
            let hz = frequency(&point["frequency_hz"])?;
            if hz <= previous {
                return Err(Error::invalid(
                    "Калибровочные частоты должны строго возрастать",
                ));
            }
            previous = hz;
            for name in &POINT_FIELDS[1..5] {
                number(&point[*name], name, None)?;
            }
            if !point["uncertainty_db"].is_null() {
                number(&point["uncertainty_db"], "uncertainty_db", Some(0.0))?;
            }
            points.push((hz, item));
        }
        Ok(Self {
            sweep_id,
            frequency_hz,
            profile,
            points,
            valid,
        })
    }

    /// Coefficients at the requested frequency, which the table must cover.
    /// A non-finite interpolated value is kept as `NaN` beside the JSON map.
    fn coefficients(&self) -> Result<(Map<String, Value>, bool)> {
        let hz = self.frequency_hz;
        let right = self.points.partition_point(|(f, _)| *f < hz);
        let (high, upper) = self.points[right];
        if high == hz {
            return Ok((upper.as_object().cloned().unwrap_or_default(), true));
        }
        let (low, lower) = self.points[right - 1];
        let share = (hz - low) as f64 / (high - low) as f64;
        let mut out = Map::new();
        let mut all_finite = true;
        out.insert("frequency_hz".into(), hz.into());
        for name in &POINT_FIELDS[1..] {
            let (a, b) = (&lower[*name], &upper[*name]);
            let value = if a.is_null() || b.is_null() {
                Value::Null
            } else {
                let span = get(b) - get(a);
                if !span.is_finite() && is_integer(a) && is_integer(b) {
                    return Err(Error::invalid(INT_OVERFLOW));
                }
                let value = get(a) + share * span;
                all_finite &= value.is_finite();
                float(value)
            };
            out.insert((*name).into(), value);
        }
        Ok((out, all_finite))
    }
}

fn field_sources(payload: &Value) -> Sources {
    select(
        FieldRequest::parse(payload)
            .map(|request| vec![request.sweep_id])
            .unwrap_or_default(),
    )
}

fn field_strength(input: &Input<'_>) -> Result<Value> {
    let request = FieldRequest::parse(input.payload)?;
    input.session()?;
    let sweep = load(input, request.sweep_id)?;
    let (profile, hz) = (request.profile, request.frequency_hz);
    if !(request.valid.0 <= sweep.start_us && sweep.end_us <= request.valid.1) {
        return Err(unavailable(
            "Калибровка не покрывает интервал исходного измерения",
        ));
    }
    let mut context = Map::new();
    for name in CONTEXT_FIELDS {
        let recorded = &sweep.settings[name];
        if !same_setting(recorded, &profile[name]) {
            return Err(unavailable(format!(
                "Нет подтверждённых совместимых настроек: {name}"
            )));
        }
        context.insert(name.into(), recorded.clone());
    }
    let mut bins = (0..sweep.frequencies_hz.len()).filter(|&i| sweep.frequencies_hz[i] == hz);
    let (Some(index), None) = (bins.next(), bins.next()) else {
        return Err(unavailable(
            "Нужна единственная исходная точка на выбранной частоте",
        ));
    };
    let (first, last) = (
        request.points[0].0,
        request.points[request.points.len() - 1].0,
    );
    if !(first..=last).contains(&hz) {
        return Err(unavailable("Экстраполяция калибровки запрещена"));
    }
    let (coefficients, all_finite) = request.coefficients()?;
    let level = sweep.levels[index];
    let estimate = || {
        let unit = normalize_unit(&sweep.level_unit)?;
        if level < 0.0 && !unit.starts_with("dB") {
            return None;
        }
        let field = if is_field_unit(unit) {
            field_to_dbuv_per_m(level, unit)?
        } else {
            let c = |name: &str| get(&coefficients[name]);
            input_to_dbuv(level, unit, get(&profile["impedance_ohm"]))?
                + c("antenna_factor_db_per_m")
                + c("cable_loss_db")
                - c("preamp_gain_db")
                + c("level_correction_db")
        };
        let field = checked(field)?;
        Some((field, checked(pow10(field / 20.0)? * 1e-6)?))
    };
    let (field, value) = estimate().ok_or_else(|| {
        unavailable("Исходная единица или значение не поддерживают RMS-оценку поля")
    })?;
    if !all_finite {
        return Err(Error::protocol(NOT_FINITE));
    }
    let uncertainty = coefficients["uncertainty_db"].clone();
    let warnings = if uncertainty.is_null() {
        vec![Value::from("Погрешность калибровки неизвестна")]
    } else {
        Vec::new()
    };
    let canonical = crate::exceedance::mask_text(profile).map_err(|_| Error::internal())?;
    Ok(object([
        ("methodology", "field_strength_rms_v2".into()),
        ("value", float(value)),
        ("unit", "V/m".into()),
        ("value_dbuv_per_m", float(field)),
        ("uncertainty_db", uncertainty),
        ("warnings", Value::Array(warnings)),
        (
            "source",
            object([
                ("id", sweep.id.as_str().into()),
                ("session_id", sweep.session_id.as_str().into()),
                ("stream_id", sweep.stream_id.as_str().into()),
                ("interval", sweep.interval()),
                ("frequency_hz", hz.into()),
                ("bin_index", index.into()),
                ("level", float(level)),
                ("level_unit", sweep.level_unit.as_str().into()),
                ("settings", Value::Object(context)),
            ]),
        ),
        (
            "calibration",
            object([
                ("profile", profile.clone()),
                (
                    "sha256",
                    hex_lower(&Sha256::digest(canonical.as_bytes())).into(),
                ),
                ("coefficients", Value::Object(coefficients)),
            ]),
        ),
        (
            "applicability",
            "narrowband CW RMS-equivalent; operator-supplied calibration".into(),
        ),
    ]))
}

// ---------------------------------------------------------------- RF Explorer

const RF_EXPLORER: &str = "rf-explorer-3g-serial";
const RF_EXPLORER_PROFILE: &str = "rf-explorer-3g-combo-standard-1.34";
const DETECTORS: [&str; 6] = [
    "normal",
    "max",
    "avg",
    "overwrite",
    "max_hold",
    "max_historical",
];
const SURVEY_KEYS: [&str; 7] = [
    "start_hz", "stop_hz", "step_hz", "pass", "pass_id", "tile", "tiles",
];
const METADATA_KEYS: [&str; 2] = ["sequence", "measurement_qualification"];

type Refusal<T> = std::result::Result<T, String>;

fn sweep_id(value: &Value) -> Result<&str> {
    text_id(value, 128)
        .ok_or_else(|| Error::invalid("ID свипа должен содержать от 1 до 128 символов"))
}

/// A Python `int` of any size. Values beyond `i128` keep their sign and
/// divisibility by 1000 and stay far outside every accepted range.
fn big_integer(value: &Value) -> Option<i128> {
    let token = value.as_number().filter(|_| is_integer(value))?.as_str();
    if let Ok(small) = token.parse::<i64>() {
        return Some(i128::from(small));
    }
    let (negative, digits) = match token.strip_prefix('-') {
        Some(digits) => (true, digits),
        None => (false, token),
    };
    let tail: i128 = digits[digits.len() - 3..].parse().ok()?;
    let magnitude = 10i128.pow(24) + tail;
    Some(if negative { -magnitude } else { magnitude })
}

fn readback(settings: &Value, key: &str) -> Refusal<i128> {
    big_integer(&settings[key])
        .ok_or_else(|| format!("Требуется целое значение {key} из ответа RF Explorer"))
}

fn rf_input_limits(settings: &Value, start: i128, stop: i128) -> Refusal<i128> {
    let (low, high) = match (
        settings["active_board"].as_str(),
        settings["active_input"].as_str(),
    ) {
        (Some("main"), Some("left")) => (240_000_000, 960_000_000),
        (Some("expansion"), Some("right")) => (15_000_000, 2_700_000_000),
        _ => return Err("Не подтверждены активная плата и вход RF Explorer".into()),
    };
    let board_min = readback(settings, "board_min_hz")?;
    let board_max = readback(settings, "board_max_hz")?;
    let max_span = readback(settings, "board_max_span_hz")?;
    let rbw = readback(settings, "rbw_hz")?;
    if [start, board_min, board_max, max_span, rbw]
        .iter()
        .any(|value| value % 1000 != 0)
    {
        return Err("Частоты из полей ответа RF Explorer должны соответствовать целым кГц".into());
    }
    let inside = low <= board_min
        && board_min <= start
        && start < stop
        && stop <= board_max
        && board_max <= high;
    if !inside || stop - start > max_span || max_span > 600_000_000.min(board_max - board_min) {
        return Err(
            "Исходное окно превышает пределы активной платы или допустимую ширину по данным прибора"
                .into(),
        );
    }
    if !(3_000..=600_000).contains(&rbw) {
        return Err("Требуется RBW из ответа RF Explorer от 3 до 600 кГц".into());
    }
    let bottom = readback(settings, "amplitude_bottom_dbm")?;
    let top = readback(settings, "amplitude_top_dbm")?;
    if !(-999 <= bottom && bottom < top && top <= 9999) {
        return Err("Некорректные пределы отображения амплитуды из ответа RF Explorer".into());
    }
    Ok(rbw)
}

struct RfWindow {
    step: i64,
    rbw: i64,
    normal: bool,
}

fn rf_window(sweep: &SourceSweep) -> Refusal<RfWindow> {
    let (s, hz) = (&sweep.settings, &sweep.frequencies_hz);
    if s["adapter"] != RF_EXPLORER
        || s["receive_profile"] != RF_EXPLORER_PROFILE
        || s["device_mode"] != "spectrum_analyzer"
        || s["settings_readback"] != true
        || s["settings_source"] != "device_readback"
        || s["timing_source"] != "host_frame_read"
        || !s["simulated"].is_boolean()
    {
        return Err(
            "Требуется сохранённое окно RF Explorer с подтверждёнными настройками прибора".into(),
        );
    }
    let identity = &s["device_identity"];
    if !same_setting(&identity["main_model"], &3.into())
        || !same_setting(&identity["expansion_model"], &5.into())
        || identity["firmware"] != "01.34"
    {
        return Err("Не подтверждена модель RF Explorer".into());
    }
    let start = readback(s, "start_hz")?;
    let stop = readback(s, "stop_hz")?;
    let step = readback(s, "step_hz")?;
    let points = readback(s, "points")?;
    let complete = (16..=255).contains(&hz.len())
        && hz.len() as i128 == points
        && step * points >= 112_000
        && start == i128::from(hz[0])
        && stop == i128::from(hz[hz.len() - 1])
        && hz
            .iter()
            .enumerate()
            .all(|(i, &f)| i128::from(f) == start + i as i128 * step);
    if !complete {
        return Err("Сетка исходного окна неполна или расходится с ответом прибора".into());
    }
    let rbw = rf_input_limits(s, start, stop)?;
    let code = integer(&s["detector_code"])
        .filter(|code| (0..DETECTORS.len() as i64).contains(code))
        .filter(|&code| {
            s["detector"] == DETECTORS[code as usize]
                && s["artifact_kind"]
                    == if code == 0 {
                        "raw_spectrum"
                    } else {
                        "processed_trace"
                    }
        })
        .ok_or("Отсутствуют согласованные режим детектора и тип исходной трассы")?;
    let encoded = integer(&s["offset_db"])
        .filter(|offset| (-999..=9999).contains(offset))
        .is_some_and(|offset| {
            s["level_encoding"] == "dBm = offset_db - u8 / 2"
                && sweep.levels.iter().all(|level| {
                    let drop = offset as f64 - level;
                    (0.0..=127.5).contains(&drop) && (drop * 2.0).fract() == 0.0
                })
        });
    if !encoded {
        return Err("Уровни не соответствуют записанному смещению и шагу RF Explorer".into());
    }
    // Both values are bounded by the checks above.
    Ok(RfWindow {
        step: step as i64,
        rbw: rbw as i64,
        normal: code == 0,
    })
}

// ---------------------------------------------------------------- tolerance

struct ToleranceRequest<'a> {
    reference_id: &'a str,
    target_id: &'a str,
    upper: f64,
    lower: f64,
}

impl<'a> ToleranceRequest<'a> {
    fn parse(payload: &'a Value) -> Result<Self> {
        let request = fields(
            payload,
            &[
                "reference_id",
                "target_id",
                "upper_deviation_db",
                "lower_deviation_db",
            ],
            &[],
        )
        .ok_or_else(|| {
            Error::invalid("Нужны reference_id, target_id, upper_deviation_db и lower_deviation_db")
        })?;
        let deviation = |name: &str| {
            finite(&request[name])
                .filter(|value| *value >= 0.0)
                .ok_or_else(|| {
                    Error::invalid(format!(
                        "{name} должен быть конечным неотрицательным числом dB"
                    ))
                })
        };
        let upper = deviation("upper_deviation_db")?;
        let lower = deviation("lower_deviation_db")?;
        Ok(Self {
            reference_id: sweep_id(&request["reference_id"])?,
            target_id: sweep_id(&request["target_id"])?,
            upper,
            lower,
        })
    }
}

fn tolerance_sources(payload: &Value) -> Sources {
    select(
        ToleranceRequest::parse(payload)
            .map(|request| vec![request.reference_id, request.target_id])
            .unwrap_or_default(),
    )
}

fn mask(message: impl Into<String>) -> Error {
    Error::incompatible("mask_incompatible", message)
}

/// `sweep_settings.json_value`.
fn json_value(value: &Value, nullable: bool) -> bool {
    match value {
        Value::Null => nullable,
        Value::Bool(_) | Value::String(_) => true,
        Value::Number(_) => finite(value).is_some(),
        Value::Array(items) => items.iter().all(|item| json_value(item, nullable)),
        Value::Object(map) => map.values().all(|item| json_value(item, nullable)),
    }
}

fn envelope_settings(sweep: &SourceSweep) -> Result<Value> {
    if sweep.level_unit != "dBm"
        || sweep.levels.len() > MAX_COMPARISON_POINTS
        || sweep
            .frequencies_hz
            .iter()
            .any(|hz| !(0..=MAX_SAFE_FREQUENCY_HZ).contains(hz))
    {
        return Err(mask("Нужен архивный dBm-свип с частотами в целых Hz"));
    }
    let mut settings = Map::new();
    let mut valid = true;
    for (key, value) in sweep.settings.as_object().into_iter().flatten() {
        if METADATA_KEYS.contains(&key.as_str()) {
            valid &= json_value(value, true);
        } else {
            valid &= json_value(value, false);
            settings.insert(key.clone(), value.clone());
        }
    }
    if !valid || settings.is_empty() {
        return Err(mask("Некорректные записанные настройки измерения"));
    }
    if sweep.settings["adapter"] == RF_EXPLORER
        || sweep.settings["receive_profile"] == RF_EXPLORER_PROFILE
    {
        rf_window(sweep).map_err(mask)?;
        // Axes and pass bookkeeping vary between tiles; extensions must match.
        settings.remove("start_hz");
        settings.remove("stop_hz");
        if let Some(survey) = settings.remove("survey") {
            let Value::Object(mut extra) = survey else {
                return Err(mask("Некорректные метаданные прохода"));
            };
            extra.retain(|key, _| !SURVEY_KEYS.contains(&key.as_str()));
            if !extra.is_empty() {
                settings.insert("survey".into(), Value::Object(extra));
            }
        }
    }
    Ok(Value::Object(settings))
}

fn tolerance_envelope(input: &Input<'_>) -> Result<Value> {
    let request = ToleranceRequest::parse(input.payload)?;
    input.session()?;
    let reference = load(input, request.reference_id)?;
    let target = load(input, request.target_id)?;
    if target.stream_id != reference.stream_id {
        return Err(mask(
            "Эталон и исходный свип должны принадлежать одному сеансу и потоку",
        ));
    }
    let left = envelope_settings(&reference)?;
    let right = envelope_settings(&target)?;
    if !same_setting(&left, &right) {
        return Err(mask(
            "Настройки измерения эталона и исходного свипа различаются",
        ));
    }
    const CLASSES: [&str; 4] = ["above", "below", "within", "uncovered"];
    let mut counts = [0u64; 4];
    let mut bins = Vec::with_capacity(target.levels.len());
    let mut next = 0;
    for (i, (&hz, &level)) in target.frequencies_hz.iter().zip(&target.levels).enumerate() {
        while next < reference.levels.len() && reference.frequencies_hz[next] < hz {
            next += 1;
        }
        let mut matched = [Value::Null, Value::Null, Value::Null, Value::Null];
        let mut class = 3;
        if reference.frequencies_hz.get(next) == Some(&hz) {
            let baseline = reference.levels[next];
            let (low, high, delta) = (
                baseline - request.lower,
                baseline + request.upper,
                level - baseline,
            );
            if ![low, high, delta].iter().all(|v| v.is_finite()) {
                return Err(mask("Уровень допуска выходит за конечный диапазон"));
            }
            class = if level < low {
                1
            } else if level > high {
                0
            } else {
                2
            };
            matched = [next.into(), float(low), float(high), float(delta)];
            next += 1;
        }
        counts[class] += 1;
        let [index, low, high, delta] = matched;
        bins.push(object([
            ("target_index", i.into()),
            ("reference_index", index),
            ("frequency_hz", hz.into()),
            ("lower_dbm", low),
            ("upper_dbm", high),
            ("delta_db", delta),
            ("classification", CLASSES[class].into()),
        ]));
    }
    Ok(object([
        ("session_id", input.session_id.into()),
        ("stream_id", target.stream_id.as_str().into()),
        ("level_unit", "dBm".into()),
        ("delta_unit", "dB".into()),
        ("upper_deviation_db", float(request.upper)),
        ("lower_deviation_db", float(request.lower)),
        ("reference", original(&reference)),
        ("target", original(&target)),
        ("bins", Value::Array(bins)),
        (
            "counts",
            Value::Object(
                CLASSES
                    .iter()
                    .zip(counts)
                    .map(|(name, count)| ((*name).to_owned(), count.into()))
                    .collect(),
            ),
        ),
    ]))
}

// ---------------------------------------------------------------- band power

fn band_request(payload: &Value) -> Result<(&str, i64, i64)> {
    let request = fields(payload, &["sweep_id", "start_hz", "stop_hz"], &[])
        .ok_or_else(|| Error::invalid("Нужны sweep_id, start_hz и stop_hz"))?;
    let (start, stop) = integer(&request["start_hz"])
        .zip(integer(&request["stop_hz"]))
        .filter(|&(start, stop)| 0 <= start && start < stop && stop <= MAX_SAFE_FREQUENCY_HZ)
        .ok_or_else(|| Error::invalid("Границы полосы должны быть возрастающими целыми Hz"))?;
    Ok((sweep_id(&request["sweep_id"])?, start, stop))
}

fn band_sources(payload: &Value) -> Sources {
    select(
        band_request(payload)
            .map(|(id, _, _)| vec![id])
            .unwrap_or_default(),
    )
}

/// NumPy's pairwise summation order.
fn pairwise_sum(values: &[f64]) -> f64 {
    let n = values.len();
    if n < 8 {
        return values.iter().fold(-0.0, |sum, v| sum + v);
    }
    if n <= 128 {
        let mut lanes = [0.0; 8];
        lanes.copy_from_slice(&values[..8]);
        let whole = n - n % 8;
        for chunk in values[8..whole].as_chunks::<8>().0 {
            for (lane, v) in lanes.iter_mut().zip(chunk) {
                *lane += v;
            }
        }
        let sum = ((lanes[0] + lanes[1]) + (lanes[2] + lanes[3]))
            + ((lanes[4] + lanes[5]) + (lanes[6] + lanes[7]));
        return values[whole..].iter().fold(sum, |sum, v| sum + v);
    }
    let half = n / 2;
    let half = half - half % 8;
    pairwise_sum(&values[..half]) + pairwise_sum(&values[half..])
}

/// `measurements.channel_power_dbm`.
fn channel_power_dbm(hz: &[i64], levels: &[f64], rbw: i64) -> f64 {
    let reference = levels.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let relative: Vec<f64> = levels
        .iter()
        .map(|level| black_box(10.0f64).powf((level - reference) / 10.0))
        .collect();
    let cells: Vec<f64> = (1..hz.len())
        .map(|i| (relative[i - 1] + relative[i]) * 0.5 * (hz[i] - hz[i - 1]) as f64)
        .collect();
    let total = (0.0 + pairwise_sum(&cells)) / rbw as f64;
    reference + 10.0 * total.log10()
}

fn band_power(input: &Input<'_>) -> Result<Value> {
    let (id, start, stop) = band_request(input.payload)?;
    input.session()?;
    let sweep = load(input, id)?;
    let refuse = |message: String| Error::incompatible("band_power_unavailable", message);
    let window = rf_window(&sweep).map_err(refuse)?;
    if sweep.level_unit != "dBm" || !window.normal {
        return Err(refuse(
            "Нужен один исходный dBm-свип RF Explorer в режиме Normal".into(),
        ));
    }
    if window.step > window.rbw {
        return Err(refuse(
            "Шаг превышает RBW, в выбранной полосе остаются промежутки".into(),
        ));
    }
    let find = |hz: i64| {
        sweep
            .frequencies_hz
            .iter()
            .position(|&f| f == hz)
            .ok_or_else(|| {
                refuse("Обе границы полосы должны совпадать с отсчётами одного окна".into())
            })
    };
    let (first, last) = (find(start)?, find(stop)?);
    let value = channel_power_dbm(
        &sweep.frequencies_hz[first..=last],
        &sweep.levels[first..=last],
        window.rbw,
    );
    Ok(object([
        ("source", original(&sweep)),
        ("start_index", first.into()),
        ("stop_index", last.into()),
        ("start_hz", start.into()),
        ("stop_hz", stop.into()),
        ("rbw_hz", window.rbw.into()),
        ("value", float(value)),
        ("unit", "dBm".into()),
        ("integration", "trapezoid_over_actual_grid".into()),
        ("enbw_correction", "not_calibrated".into()),
        ("uncertainty_db", Value::Null),
        ("hardware_validation", "not_run".into()),
    ]))
}
