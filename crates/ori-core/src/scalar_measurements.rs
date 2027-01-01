//! Read-only access to committed scalar measurements of `sensor` streams.
use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::{SCALAR_PAGE_LIMIT, ScalarQuery, is_sensor_stream, valid_scalar_channel};
use serde_json::Value;
use std::collections::BTreeMap;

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

pub(crate) async fn read(
    core: &Core,
    session: &str,
    stream: &str,
    path: &[&str],
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    let allowed: &[&str] = match path {
        [] => &["channel", "before", "limit"],
        ["latest"] => &[],
        _ => return Err(ApiError::missing("not_found")),
    };
    if query.keys().any(|key| !allowed.contains(&key.as_str())) {
        return Err(ApiError::invalid(
            "Unknown scalar measurements query parameter",
        ));
    }
    let channel = query.get("channel").cloned();
    if channel.as_deref().is_some_and(|c| !valid_scalar_channel(c)) {
        return Err(ApiError::invalid("Invalid scalar channel"));
    }
    let request = ScalarQuery {
        session_id: session.into(),
        stream_id: stream.into(),
        channel,
        before: positive(query, "before", MAX_SEQUENCE)?,
        limit: positive(query, "limit", SCALAR_PAGE_LIMIT as i64)?.unwrap_or(100) as usize,
    };
    let context = crate::http::stream_context(core, session, stream).await?;
    if !is_sensor_stream(&context) {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "not_a_sensor_stream",
            "Скалярные измерения доступны только потоку sensor",
        ));
    }
    let archive = core.archive()?;
    Ok(if path.is_empty() {
        archive.scalar_measurements(request).await?
    } else {
        archive.latest_scalars(session, stream).await?
    })
}
