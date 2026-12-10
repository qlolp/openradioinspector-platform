//! Read-only archive baseline difference endpoint (`POST /api/v1/sessions/{id}/archive-baseline`).

use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::ArchiveError;
use ori_monitoring::archive_baseline::validate_baseline_request;
use serde_json::Value;

pub(crate) async fn read(core: &Core, session_id: &str, payload: Value) -> ApiResult<Value> {
    let request = validate_baseline_request(&payload).map_err(ApiError::invalid)?;
    let archive = core.archive()?;
    match archive.archive_baseline(session_id, request).await {
        Ok(Ok(envelope)) => serde_json::to_value(envelope)
            .map_err(|_| ApiError::unavailable("archive_baseline_serialization")),
        Ok(Err(message)) => Err(ApiError::invalid(message)),
        Err(ArchiveError::NotFound) => Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "session_not_found",
            format!("Сеанс не найден: {session_id}"),
        )),
        Err(error) => Err(error.into()),
    }
}
