//! Read-only candidate frequency dossier endpoint (`POST /api/v1/sessions/{id}/candidate-dossier`).

use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::ArchiveError;
use ori_monitoring::dossier::validate_dossier_request;
use serde_json::Value;

pub(crate) async fn read(core: &Core, session_id: &str, payload: Value) -> ApiResult<Value> {
    let request = validate_dossier_request(&payload).map_err(ApiError::invalid)?;
    let archive = core.archive()?;
    match archive.candidate_dossier(session_id, request).await {
        Ok(Ok(envelope)) => serde_json::to_value(envelope)
            .map_err(|_| ApiError::unavailable("candidate_dossier_serialization")),
        Ok(Err(message)) => Err(ApiError::invalid(message)),
        Err(ArchiveError::NotFound) => Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "session_not_found",
            format!("Сеанс не найден: {session_id}"),
        )),
        Err(error) => Err(error.into()),
    }
}
