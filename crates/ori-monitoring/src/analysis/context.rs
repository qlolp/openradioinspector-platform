//! Port of `radioinspector.sweep_context`: the bounded window around one sweep.

use super::common::{MAX_SAFE_FREQUENCY_HZ, SourceSweep, check_compatibility, integer, text_id};
use super::{Error, Input, Result, Sources};
use crate::conclusion::ContextCounts;
use serde_json::{Map, Value, json};

pub const MAX_CONTEXT_NEIGHBOURS: usize = 16;
pub const MAX_CONTEXT_TOTAL_POINTS: usize = 131_072;
pub const MAX_CONTEXT_ID_LENGTH: usize = 128;
const ID_TEXT: &str = "ID свипа должен быть непустой строкой не длиннее 128 символов";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ContextRequest {
    pub sweep_id: String,
    pub before: usize,
    pub after: usize,
}

impl ContextRequest {
    /// Validate `sweep_id`, `before` and `after`; the caller checks the key set.
    pub fn parse(payload: &Map<String, Value>) -> Result<Self> {
        let field = |key: &str| payload.get(key).unwrap_or(&Value::Null);
        let sweep_id = text_id(field("sweep_id"), MAX_CONTEXT_ID_LENGTH)
            .ok_or_else(|| Error::invalid(ID_TEXT))?
            .to_owned();
        let count = |key: &str| {
            integer(field(key))
                .and_then(|count| usize::try_from(count).ok())
                .filter(|count| *count <= MAX_CONTEXT_NEIGHBOURS)
                .ok_or_else(|| Error::invalid(format!("{key} должен быть целым числом от 0 до 16")))
        };
        Ok(Self {
            sweep_id,
            before: count("before")?,
            after: count("after")?,
        })
    }

    pub fn sources(&self) -> Sources {
        Sources::Context {
            sweep_id: self.sweep_id.clone(),
            before: self.before,
            after: self.after,
        }
    }
}

#[derive(Debug, Clone)]
pub struct Context {
    pub session_id: String,
    pub requested: ContextCounts,
    pub available: ContextCounts,
    /// Preceding neighbours, the anchor, then following neighbours.
    pub sweeps: Vec<SourceSweep>,
}

fn incompatible(message: impl Into<String>) -> Error {
    Error::incompatible("context_incompatible", message)
}

fn counts(value: ContextCounts) -> Value {
    json!({"before": value.before, "after": value.after})
}

impl Context {
    pub fn load(input: &Input<'_>, request: &ContextRequest) -> Result<Self> {
        input.session()?;
        let anchor = SourceSweep::parse(input.sweep(&request.sweep_id)?)?;
        let key = |sweep: &SourceSweep| (sweep.start_us, sweep.id.clone());
        let anchor_key = key(&anchor);
        let mut preceding = Vec::new();
        let mut following = Vec::new();
        for raw in input.sweeps {
            if raw["session_id"] != anchor.session_id.as_str()
                || raw["stream_id"] != anchor.stream_id.as_str()
            {
                continue;
            }
            let sweep = SourceSweep::parse(raw)?;
            let order = key(&sweep);
            if order < anchor_key {
                preceding.push(sweep);
            } else if order > anchor_key {
                following.push(sweep);
            }
        }
        preceding.sort_by_key(key);
        following.sort_by_key(key);
        let skip = preceding.len().saturating_sub(request.before);
        let mut sweeps = preceding.split_off(skip);
        following.truncate(request.after);
        let available = ContextCounts {
            before: sweeps.len(),
            after: following.len(),
        };
        sweeps.push(anchor.clone());
        sweeps.extend(following);

        if anchor.frequencies_hz.len() * sweeps.len() > MAX_CONTEXT_TOTAL_POINTS {
            return Err(incompatible(
                "Окно контекста превышает 131072 исходных точек",
            ));
        }
        for sweep in &sweeps {
            if sweep.id.chars().count() > MAX_CONTEXT_ID_LENGTH {
                return Err(incompatible(ID_TEXT));
            }
            check_compatibility(input.session_id, &anchor, sweep).map_err(incompatible)?;
            if sweep
                .frequencies_hz
                .iter()
                .any(|hz| !(0..=MAX_SAFE_FREQUENCY_HZ).contains(hz))
            {
                return Err(incompatible(
                    "Частоты свипа выходят за диапазон безопасных целых Hz",
                ));
            }
        }
        Ok(Self {
            session_id: input.session_id.to_owned(),
            requested: ContextCounts {
                before: request.before,
                after: request.after,
            },
            available,
            sweeps,
        })
    }

    pub fn anchor(&self) -> &SourceSweep {
        &self.sweeps[self.available.before]
    }

    pub fn missing(&self) -> ContextCounts {
        ContextCounts {
            before: self.requested.before - self.available.before,
            after: self.requested.after - self.available.after,
        }
    }

    pub fn complete(&self) -> bool {
        self.requested == self.available
    }

    /// `(starts, ends)` in microseconds from the first start.
    pub fn relative_micros(&self) -> (Vec<i64>, Vec<i64>) {
        let first = self.sweeps[0].start_us;
        self.sweeps
            .iter()
            .map(|sweep| (sweep.start_us - first, sweep.end_us - first))
            .unzip()
    }

    /// The public `sweep-context` result.
    pub fn to_object(&self) -> Map<String, Value> {
        let anchor = self.anchor();
        let items = self
            .sweeps
            .iter()
            .enumerate()
            .map(|(index, sweep)| {
                let mut item = sweep.measurement();
                let offset = index as i64 - self.available.before as i64;
                item.insert("offset".into(), offset.into());
                Value::Object(item)
            })
            .collect();
        let mut object = Map::new();
        object.insert("session_id".into(), self.session_id.clone().into());
        object.insert("stream_id".into(), anchor.stream_id.clone().into());
        object.insert("anchor_id".into(), anchor.id.clone().into());
        object.insert("order".into(), "started_at_then_id".into());
        object.insert("requested".into(), counts(self.requested));
        object.insert("available".into(), counts(self.available));
        object.insert("missing".into(), counts(self.missing()));
        object.insert("complete".into(), self.complete().into());
        object.insert("frequencies_hz".into(), json!(anchor.frequencies_hz));
        object.insert("level_unit".into(), "dBm".into());
        object.insert("points".into(), anchor.frequencies_hz.len().into());
        object.insert("items".into(), Value::Array(items));
        object
    }
}
