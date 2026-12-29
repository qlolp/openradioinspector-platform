//! Read-only relative-period and mask-period endpoints.

use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::ArchiveError;
use ori_monitoring::exceedance::{validate_mask_request, validate_relative_request};
use serde_json::Value;

pub(crate) async fn relative(core: &Core, session_id: &str, payload: Value) -> ApiResult<Value> {
    let request = validate_relative_request(&payload).map_err(ApiError::invalid)?;
    let archive = core.archive()?;
    match archive.relative_period(session_id, request).await {
        Ok(Ok(envelope)) => serde_json::to_value(envelope)
            .map_err(|_| ApiError::unavailable("relative_period_serialization")),
        Ok(Err(message)) => Err(ApiError::invalid(message)),
        Err(ArchiveError::NotFound) => Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "session_not_found",
            format!("Сеанс не найден: {session_id}"),
        )),
        Err(error) => Err(error.into()),
    }
}

pub(crate) async fn mask(core: &Core, session_id: &str, payload: Value) -> ApiResult<Value> {
    let request = validate_mask_request(&payload).map_err(ApiError::invalid)?;
    let archive = core.archive()?;
    match archive.mask_period(session_id, request).await {
        Ok(Ok(envelope)) => serde_json::to_value(envelope)
            .map_err(|_| ApiError::unavailable("mask_period_serialization")),
        Ok(Err(message)) => Err(ApiError::invalid(message)),
        Err(ArchiveError::NotFound) => Err(ApiError::new(
            StatusCode::NOT_FOUND,
            "session_not_found",
            format!("Сеанс не найден: {session_id}"),
        )),
        Err(error) => Err(error.into()),
    }
}
