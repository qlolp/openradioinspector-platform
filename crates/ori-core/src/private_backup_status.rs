//! Read only the small public receipt of the independently running private uploader.
use crate::error::{ApiError, ApiResult};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{fs, io::Read, path::Path};

const MAX_RECEIPT: u64 = 4096;

#[derive(Deserialize)]
struct Receipt {
    configured: bool,
    pending: u64,
    last_uploaded_utc: Option<String>,
    last_restored_utc: Option<String>,
    last_error: Option<String>,
}

fn unavailable() -> ApiError {
    ApiError::unavailable("private_backup_status_unavailable")
}

fn read(directory: Option<&Path>) -> ApiResult<Value> {
    let empty = || {
        json!({"configured":false,"pending":0,"last_uploaded_utc":null,
                          "last_restored_utc":null,"last_error":null})
    };
    let Some(directory) = directory else {
        return Ok(empty());
    };
    let path = directory.join("public-status.json");
    match fs::symlink_metadata(&path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(empty()),
        Ok(meta) if meta.is_file() && meta.len() <= MAX_RECEIPT => (),
        _ => return Err(unavailable()),
    }
    let mut bytes = Vec::new();
    fs::File::open(&path)
        .and_then(|file| file.take(MAX_RECEIPT + 1).read_to_end(&mut bytes))
        .map_err(|_| unavailable())?;
    if bytes.len() as u64 > MAX_RECEIPT {
        return Err(unavailable());
    }
    let raw: Value = serde_json::from_slice(&bytes).map_err(|_| unavailable())?;
    if !["last_uploaded_utc", "last_restored_utc", "last_error"]
        .iter()
        .all(|k| raw.get(*k).is_some())
    {
        return Err(unavailable());
    }
    let receipt: Receipt = serde_json::from_value(raw).map_err(|_| unavailable())?;
    if receipt.pending >= 1u64 << 53 {
        return Err(unavailable());
    }
    for stamp in [&receipt.last_uploaded_utc, &receipt.last_restored_utc]
        .into_iter()
        .flatten()
    {
        if !(20..=40).contains(&stamp.len())
            || !stamp.contains('T')
            || chrono::DateTime::parse_from_rfc3339(stamp).is_err()
        {
            return Err(unavailable());
        }
    }
    let error = receipt.last_error.as_deref().map(|code| match code {
        "authorization" | "quota" | "network" | "source" | "encryption" | "integrity"
        | "storage" => code,
        _ => "unavailable",
    });
    Ok(
        json!({"configured":receipt.configured,"pending":receipt.pending,
        "last_uploaded_utc":receipt.last_uploaded_utc,"last_restored_utc":receipt.last_restored_utc,"last_error":error}),
    )
}

pub(crate) async fn get(directory: Option<std::path::PathBuf>) -> ApiResult<Value> {
    tokio::task::spawn_blocking(move || read(directory.as_deref()))
        .await
        .map_err(|_| unavailable())?
}
