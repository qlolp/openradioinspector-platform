//! Validation and canonical text of spectral mask documents.

use super::{MAX_FREQUENCY_HZ, MAX_MASK_BYTES, MAX_MASK_VERTICES, MAX_REFERENCE_NAME_LENGTH};
use crate::journal::hex_lower;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use unicode_general_category::{GeneralCategory, get_general_category};
use unicode_normalization::UnicodeNormalization;

const MASK_FORMAT: &str = "openradioinspector-spectral-mask";

const NOT_MASK: &str =
    "Нужна маска по таблице — артефакт openradioinspector-spectral-mask, разобранный ядром";

fn category_c(ch: char) -> bool {
    matches!(
        get_general_category(ch),
        GeneralCategory::Control
            | GeneralCategory::Format
            | GeneralCategory::Surrogate
            | GeneralCategory::PrivateUse
            | GeneralCategory::Unassigned
    )
}

fn normalize_mask_name(value: &Value) -> Result<String, String> {
    let Some(name) = value.as_str() else {
        return Err("Имя эталона должно быть строкой".to_owned());
    };
    let normalized: String = name.nfc().collect();
    if normalized.chars().any(category_c) {
        return Err("Имя эталона не должно содержать управляющие символы Unicode".to_owned());
    }
    let trimmed = normalized.trim().to_owned();
    let length = trimmed.chars().count();
    if !(1..=MAX_REFERENCE_NAME_LENGTH).contains(&length) {
        return Err(format!(
            "Имя эталона должно содержать 1–{MAX_REFERENCE_NAME_LENGTH} символов"
        ));
    }
    Ok(trimmed)
}

fn json_number(value: &Value) -> Option<f64> {
    if value.is_boolean() {
        return None;
    }
    value.as_f64().filter(|number| number.is_finite())
}

pub fn parse_spectral_mask(mask: &Value) -> Result<Value, String> {
    let Some(obj) = mask.as_object() else {
        return Err("Некорректные поля спектральной маски".to_owned());
    };
    let fields = [
        "format",
        "format_version",
        "name",
        "frequency_unit",
        "level_unit",
        "interpolation",
        "vertices",
    ];
    if obj.len() != fields.len() || fields.iter().any(|field| !obj.contains_key(*field)) {
        return Err("Некорректные поля спектральной маски".to_owned());
    }
    if obj["format"].as_str() != Some(MASK_FORMAT) || obj["format_version"].as_i64() != Some(1) {
        return Err("Неподдерживаемый формат или версия спектральной маски".to_owned());
    }
    if obj["frequency_unit"].as_str() != Some("Hz")
        || obj["level_unit"].as_str() != Some("dBm")
        || obj["interpolation"].as_str() != Some("linear_dbm")
    {
        return Err("Маска требует Hz, dBm и linear_dbm".to_owned());
    }
    let name = normalize_mask_name(&obj["name"])?;
    let Some(vertices) = obj["vertices"].as_array() else {
        return Err(format!(
            "Маска должна содержать от 2 до {MAX_MASK_VERTICES} вершин"
        ));
    };
    if !(2..=MAX_MASK_VERTICES).contains(&vertices.len()) {
        return Err(format!(
            "Маска должна содержать от 2 до {MAX_MASK_VERTICES} вершин"
        ));
    }
    let mut canonical = Vec::with_capacity(vertices.len());
    let mut previous = -1i64;
    for vertex in vertices {
        let Some(vertex) = vertex.as_object() else {
            return Err("Вершина требует только frequency_hz и limit_dbm".to_owned());
        };
        if vertex.len() != 2
            || !vertex.contains_key("frequency_hz")
            || !vertex.contains_key("limit_dbm")
        {
            return Err("Вершина требует только frequency_hz и limit_dbm".to_owned());
        }
        let Some(frequency) = vertex["frequency_hz"].as_i64() else {
            return Err(
                "Частоты вершин должны строго возрастать в диапазоне безопасных целых Hz"
                    .to_owned(),
            );
        };
        if !(previous < frequency && frequency <= MAX_FREQUENCY_HZ) || frequency < 0 {
            return Err(
                "Частоты вершин должны строго возрастать в диапазоне безопасных целых Hz"
                    .to_owned(),
            );
        }
        let Some(level) = json_number(&vertex["limit_dbm"]) else {
            return Err("limit_dbm должен быть конечным числом".to_owned());
        };
        canonical.push(json!({"frequency_hz": frequency, "limit_dbm": level}));
        previous = frequency;
    }
    let parsed = json!({
        "format": MASK_FORMAT,
        "format_version": 1,
        "name": name,
        "frequency_unit": "Hz",
        "level_unit": "dBm",
        "interpolation": "linear_dbm",
        "vertices": canonical,
    });
    if mask_text(&parsed)?.len() > MAX_MASK_BYTES {
        return Err(format!(
            "Маска должна занимать не более {MAX_MASK_BYTES} байт UTF-8"
        ));
    }
    Ok(parsed)
}

pub fn checked_mask(mask: &Value) -> Result<Value, String> {
    // Python checked_mask dumps the document, then parses it with the core.
    // A document the core refuses keeps the words of the core.
    let text = mask_text(mask).map_err(|_| NOT_MASK.to_owned())?;
    if text.len() > MAX_MASK_BYTES {
        return Err(format!(
            "Маска должна занимать не более {MAX_MASK_BYTES} байт UTF-8"
        ));
    }
    parse_spectral_mask(mask)
}

fn write_utf8_json_string(text: &str, out: &mut String) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn compact_json(value: &Value, out: &mut String) -> Result<(), String> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(flag) => out.push_str(if *flag { "true" } else { "false" }),
        Value::String(text) => write_utf8_json_string(text, out),
        Value::Number(_) => {
            let spelled = crate::python_canonical_json(value).map_err(|_| NOT_MASK.to_owned())?;
            out.push_str(&spelled);
        }
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                compact_json(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            out.push('{');
            for (index, key) in keys.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                out.push_str(&serde_json::to_string(key).map_err(|_| NOT_MASK.to_owned())?);
                out.push(':');
                compact_json(&map[*key], out)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

pub fn mask_text(mask: &Value) -> Result<String, String> {
    let mut out = String::new();
    compact_json(mask, &mut out)?;
    Ok(out)
}

pub fn mask_digest(mask: &Value) -> Result<String, String> {
    let checked = checked_mask(mask)?;
    let text = mask_text(&checked)?;
    Ok(hex_lower(&Sha256::digest(text.as_bytes())))
}

pub(super) fn mask_vertices(mask: &Value) -> Vec<(i64, f64)> {
    mask["vertices"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|vertex| {
            (
                vertex["frequency_hz"].as_i64().unwrap_or(0),
                vertex["limit_dbm"].as_f64().unwrap_or(0.0),
            )
        })
        .collect()
}
