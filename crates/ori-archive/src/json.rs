//! Reconstruct objects via `ori_contracts`'s single-pass parser, never `serde_json`'s private `ValueVisitor` keys.
use crate::{ArchiveError, Result, error::invalid};
use ori_contracts::CodecError;
use serde::de::Error as _;
use serde_json::Value;

pub fn parse_json_value(input: &[u8], max_bytes: usize) -> Result<Value> {
    let mut value = ori_contracts::parse_json_value(input, max_bytes).map_err(|err| match err {
        CodecError::TooLarge { .. } => invalid("JSON byte budget"),
        CodecError::Json(err) => ArchiveError::Json(err),
        CodecError::Invalid(message) => {
            if message == "JSON nesting exceeds 128" {
                invalid("JSON nesting depth")
            } else if message.contains("JSON float") {
                invalid("nonfinite JSON float")
            } else {
                ArchiveError::Json(serde_json::Error::custom(message))
            }
        }
    })?;
    sort_object_keys(&mut value);
    Ok(value)
}

fn sort_object_keys(value: &mut Value) {
    match value {
        Value::Object(object) => {
            let entries: std::collections::BTreeMap<String, Value> =
                std::mem::take(object).into_iter().collect();
            for (key, mut child) in entries {
                sort_object_keys(&mut child);
                object.insert(key, child);
            }
        }
        Value::Array(array) => {
            for child in array {
                sort_object_keys(child);
            }
        }
        _ => {}
    }
}
