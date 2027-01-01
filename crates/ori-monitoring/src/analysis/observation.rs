//! `sweep-intercept` and `observation-conclusion` over the existing kernels.

use super::common::{fields, finite, float, floats, to_value};
use super::context::{Context, ContextRequest};
use super::{Analysis, Error, Input, Result, Sources};
use crate::conclusion::{WindowObservationInput, WindowSweepItem, build_conclusion};
use crate::intercept::{
    MAX_INTERCEPT_DURATIONS, summarize_intercept_micros, validate_durations_seconds,
};
use serde_json::{Map, Value};

pub const ANALYSES: &[Analysis] = &[
    Analysis::with_sources("sweep_intercept", sweep_intercept, sources),
    Analysis::with_sources("observation_conclusion", observation_conclusion, sources),
];

const FIELDS: [&str; 4] = ["sweep_id", "before", "after", "durations_seconds"];

fn sources(payload: &Value) -> Sources {
    payload
        .as_object()
        .and_then(|object| ContextRequest::parse(object).ok())
        .map_or(
            Sources::Ids {
                sweeps: Vec::new(),
                candidates: Vec::new(),
            },
            |request| request.sources(),
        )
}

fn durations(value: &Value) -> Result<Vec<f64>> {
    let items = value
        .as_array()
        .filter(|items| (1..=MAX_INTERCEPT_DURATIONS).contains(&items.len()))
        .ok_or_else(|| {
            Error::invalid("durations_seconds должен быть списком из 1–16 длительностей")
        })?;
    let values = items
        .iter()
        .map(finite)
        .collect::<Option<Vec<_>>>()
        .ok_or_else(|| {
            Error::invalid(
                "Каждая длительность должна быть конечным числом секунд больше 0 и не больше 86400",
            )
        })?;
    validate_durations_seconds(&values).map_err(Error::invalid)
}

struct Window {
    context: Context,
    durations: Vec<f64>,
    object: Map<String, Value>,
}

fn window(input: &Input<'_>, payload: &Map<String, Value>) -> Result<Window> {
    let request = ContextRequest::parse(payload)?;
    let durations = durations(&payload["durations_seconds"])?;
    let context = Context::load(input, &request)?;
    let (starts, ends) = context.relative_micros();
    let summary = summarize_intercept_micros(&starts, &ends, &durations).map_err(Error::invalid)?;
    let mut object = context.to_object();
    object.insert("durations_seconds".into(), floats(&durations));
    object.insert("intercept".into(), to_value(&summary)?);
    Ok(Window {
        context,
        durations,
        object,
    })
}

fn sweep_intercept(input: &Input<'_>) -> Result<Value> {
    let payload = fields(input.payload, &FIELDS, &[]).ok_or_else(|| {
        Error::invalid("Нужны только sweep_id, before, after и durations_seconds")
    })?;
    Ok(Value::Object(window(input, payload)?.object))
}

fn observation_conclusion(input: &Input<'_>) -> Result<Value> {
    let payload = fields(input.payload, &FIELDS, &["threshold_dbm"]).ok_or_else(|| {
        Error::invalid(
            "Запрос заключения принимает sweep_id, before, after, durations_seconds и необязательный threshold_dbm",
        )
    })?;
    let threshold = match payload.get("threshold_dbm") {
        None | Some(Value::Null) => None,
        Some(value) => Some(
            finite(value).ok_or_else(|| Error::invalid("Порог должен быть конечным числом dBm"))?,
        ),
    };
    let window = window(input, payload)?;
    let context = &window.context;
    let anchor = context.anchor();
    let observed = WindowObservationInput {
        session_id: context.session_id.clone(),
        stream_id: anchor.stream_id.clone(),
        anchor_id: anchor.id.clone(),
        level_unit: "dBm".into(),
        frequencies_hz: anchor.frequencies_hz.clone(),
        requested: context.requested,
        missing: context.missing(),
        complete: context.complete(),
        items: context
            .sweeps
            .iter()
            .map(|sweep| WindowSweepItem {
                id: sweep.id.clone(),
                started_at: sweep.started_at.clone(),
                ended_at: sweep.ended_at.clone(),
                levels: sweep.levels.clone(),
                settings: if sweep.id == anchor.id {
                    sweep.settings.clone()
                } else {
                    Value::Null
                },
            })
            .collect(),
    };
    let conclusion =
        build_conclusion(&observed, &window.durations, threshold).map_err(Error::invalid)?;
    let mut result = Map::new();
    result.insert("window".into(), Value::Object(window.object));
    result.insert("threshold_dbm".into(), threshold.map_or(Value::Null, float));
    result.insert("conclusion".into(), to_value(&conclusion)?);
    Ok(Value::Object(result))
}
