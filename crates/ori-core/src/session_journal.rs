//! Read-only session journal and stream continuity endpoint (`POST /api/v1/sessions/{id}/session-journal`).

use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::ArchiveError;
use ori_monitoring::journal::validate_journal_request;
use serde_json::Value;

pub(crate) async fn read(core: &Core, session_id: &str, payload: Value) -> ApiResult<Value> {
    let request = validate_journal_request(&payload).map_err(ApiError::invalid)?;
    let archive = core.archive()?;
    match archive.session_journal(session_id, request).await {
        Ok(Ok(envelope)) => serde_json::to_value(envelope)
            .map_err(|_| ApiError::unavailable("session_journal_serialization")),
        Ok(Err(message)) => Err(ApiError::invalid(message)),
        Err(ArchiveError::NotFound) => Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "session_not_found",
            format!("Сеанс не найден: {session_id}"),
        )),
        Err(error) => Err(error.into()),
    }
}
