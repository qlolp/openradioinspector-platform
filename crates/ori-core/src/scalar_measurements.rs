//! Separate collection of `sensor` streams and their committed readings.
//! Baseline `/api/v1/sessions` routes keep their closed set of roles.
use crate::{
    Core,
    devices::{DeviceManager, Target, WorkerStatus},
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::{ArchiveError, SCALAR_PAGE_LIMIT, ScalarQuery, valid_scalar_channel};
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::Arc};

const MAX_SEQUENCE: i64 = 9_007_199_254_740_991;

fn positive(query: &BTreeMap<String, String>, key: &str, max: i64) -> ApiResult<Option<i64>> {
    query
        .get(key)
        .map(|raw| {
            raw.bytes()
                .all(|b| b.is_ascii_digit())
                .then(|| raw.parse::<i64>().ok())
                .flatten()
                .filter(|n| (1..=max).contains(n))
                .ok_or_else(|| ApiError::invalid(format!("{key} must be an integer in 1..{max}")))
        })
        .transpose()
}

fn conflict(code: &str, message: &str) -> ApiError {
    ApiError::new(StatusCode::CONFLICT, code, message)
}

async fn find(core: &Core, id: &str) -> ApiResult<Value> {
    core.archive()?
        .sensor_stream(id)
        .await?
        .ok_or_else(|| ApiError::missing("sensor_stream_not_found"))
}

fn session_of(record: &Value) -> String {
    record["session_id"].as_str().unwrap_or_default().to_owned()
}

fn view(core: &Core, mut record: Value, status: Option<WorkerStatus>) -> ApiResult<Value> {
    let status = match (status, &core.devices) {
        (Some(status), _) => Some(status),
        (None, Some(devices)) => Some(devices.sensor_worker(&record)?),
        (None, None) => None,
    };
    record["worker"] = match status {
        Some(status) => {
            let mut worker = json!({"state": status.state, "alive": status.alive,
                "measurements": status.measurements});
            if let Some(error) = status.last_error {
                worker["last_error"] = json!(error);
            }
            worker
        }
        None => json!({"state": "disconnected", "alive": false, "measurements": 0}),
    };
    Ok(record)
}

pub(crate) async fn read(
    core: &Core,
    path: &[&str],
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    let allowed: &[&str] = match path {
        [] => &["session_id", "limit"],
        [_, "measurements"] => &["channel", "before", "limit"],
        [_] | [_, "measurements", "latest"] => &[],
        _ => return Err(ApiError::missing("not_found")),
    };
    if query.keys().any(|key| !allowed.contains(&key.as_str())) {
        return Err(ApiError::invalid("Unknown sensor streams query parameter"));
    }
    let limit = positive(query, "limit", SCALAR_PAGE_LIMIT as i64)?.unwrap_or(100) as usize;
    let archive = core.archive()?;
    let Some(id) = path.first() else {
        let session = query.get("session_id").map(String::as_str);
        if let Some(session) = session {
            core.session(session).await?;
        }
        let items = archive
            .sensor_streams(session, limit)
            .await?
            .into_iter()
            .map(|record| view(core, record, None))
            .collect::<ApiResult<Vec<_>>>()?;
        return Ok(json!({"schema_version": 1, "items": items}));
    };
    match path {
        [_] => view(core, find(core, id).await?, None),
        [_, _, "latest"] => {
            let session = session_of(&find(core, id).await?);
            Ok(archive.latest_scalars(&session, id).await?)
        }
        _ => {
            let channel = query.get("channel").cloned();
            if channel.as_deref().is_some_and(|c| !valid_scalar_channel(c)) {
                return Err(ApiError::invalid("Invalid scalar channel"));
            }
            let before = positive(query, "before", MAX_SEQUENCE)?;
            let request = ScalarQuery {
                session_id: session_of(&find(core, id).await?),
                stream_id: (*id).into(),
                channel,
                before,
                limit,
            };
            Ok(archive.scalar_measurements(request).await?)
        }
    }
}

fn devices(core: &Core) -> ApiResult<&Arc<DeviceManager>> {
    core.devices
        .as_ref()
        .ok_or_else(|| ApiError::unavailable("sensor_driver_registry"))
}

pub(crate) async fn write(
    core: &Core,
    path: &[&str],
    payload: Value,
) -> ApiResult<(StatusCode, Value)> {
    match path {
        [] => {
            let record = devices(core)?.sensor_record(payload)?;
            let _order = core.mutation_order.lock().await;
            core.session(&session_of(&record)).await?;
            let saved =
                core.archive()?.create_sensor_stream(record).await.map_err(
                    |error| match error {
                        ArchiveError::Conflict => conflict(
                            "sensor_stream_conflict",
                            "Сеанс остановлен, порт занят или достигнут предел числа датчиков",
                        ),
                        other => other.into(),
                    },
                )?;
            Ok((StatusCode::CREATED, view(core, saved, None)?))
        }
        [id, operation @ ("start" | "stop")] => {
            let record = find(core, id).await?;
            let session = session_of(&record);
            let devices = devices(core)?;
            let gate = devices.public_gate(Target::new(&session, id));
            let status = if *operation == "start" {
                devices.start_stream(&session, id, gate).await?
            } else {
                gate.authorize()?;
                devices.stop_stream(&session, id).await?
            };
            Ok((StatusCode::OK, view(core, record, Some(status))?))
        }
        _ => Err(ApiError::missing("not_found")),
    }
}
