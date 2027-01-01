//! In-process execution of registered native analyses. Kernels run on the
//! blocking pool under the same admission and background registration as the
//! Python worker, and hold both until the computation actually returns.

mod detection;
mod tinysa;

use super::{CancelWaiter, execution_error};
use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use ori_archive::ArchiveError;
use ori_monitoring::analysis::{self, Analysis, Input, Sources};
use ori_runtime::{
    Error,
    qos::QosError,
    worker::{Cancellation, ResearchPermit},
};
use serde_json::Value;
use std::{collections::HashSet, time::Duration};

pub(crate) use detection::detector;
pub(crate) use tinysa::{measurement, measurements_available};

const DEADLINE: Duration = Duration::from_secs(30);

/// `(method, capability feature)` for every scientific route.
const FEATURES: [(&str, &str); 19] = [
    ("compare_sweeps", "sweep_comparison"),
    ("sweep_threshold", "adaptive_sweep_threshold"),
    ("sweep_three_thresholds", "three_sweep_thresholds"),
    ("sweep_context", "sweep_context"),
    ("sweep_occupancy", "sweep_occupancy"),
    ("sweep_intercept", "sweep_intercept"),
    ("observation_conclusion", "observation_conclusion"),
    ("sweep_mask_analysis", "spectral_mask_analysis"),
    ("sweep_average_comparison", "averaged_sweep_reference"),
    (
        "sweep_average_change_detection",
        "averaged_sweep_change_detection",
    ),
    ("frequency_rounding", "frequency_raster_rounding"),
    (
        "candidate_frequency_rounding",
        "candidate_frequency_rounding",
    ),
    ("sweep_quality", "sweep_quality"),
    ("frequency_counter", "frequency_counter"),
    ("field_strength_rms_v2", "field_strength_rms_v2"),
    ("rf_explorer_band_power", "rf_explorer_band_power"),
    ("sweep_tolerance_envelope", "sweep_tolerance_envelope"),
    ("dvb_evaluation", "dvb_t_evaluation"),
    ("measurement_map", "measurement_map"),
];

fn enabled(core: &Core) -> bool {
    // Acceptance runs in the no-research mode that also forbids the worker.
    !core.config.worker_only_analysis && core.config.acceptance.is_none()
}

pub(super) fn lookup(core: &Core, method: &str) -> Option<&'static Analysis> {
    if enabled(core) {
        analysis::lookup(method)
    } else {
        None
    }
}

/// Advertise every method that has a native kernel or a configured worker.
/// Returns whether all of them are available.
pub(crate) fn advertise(core: &Core, archived: bool, features: &mut Value) -> bool {
    let worker = core.config.analysis_worker.is_some();
    let mut complete = archived;
    for (method, feature) in FEATURES {
        let available = archived && (worker || lookup(core, method).is_some());
        features[feature] = Value::Bool(available);
        complete &= available;
    }
    complete
}

pub(crate) fn available(core: &Core, method: &str) -> bool {
    core.config.analysis_worker.is_some() || lookup(core, method).is_some()
}

pub(crate) fn api_error(error: analysis::Error) -> ApiError {
    ApiError::new(
        StatusCode::from_u16(error.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
        error.code,
        error.message,
    )
}

fn unique(mut ids: Vec<String>) -> Vec<String> {
    let mut seen = HashSet::new();
    ids.retain(|id| seen.insert(id.clone()));
    ids
}

pub(super) async fn sources(
    core: &Core,
    session: &str,
    method: &str,
    payload: &Value,
    selected: Sources,
) -> ApiResult<(Value, Vec<Value>, Vec<Value>)> {
    let archive = core.archive()?;
    let result = match selected {
        Sources::Default => return super::sources(core, session, method, payload).await,
        Sources::Ids { sweeps, candidates } => {
            archive
                .analysis_inputs(session, unique(sweeps), unique(candidates))
                .await
        }
        Sources::Context {
            sweep_id,
            before,
            after,
        } => match archive
            .analysis_context(session, &sweep_id, before, after)
            .await
        {
            Ok(Some((session, context))) => {
                let mut sweeps = context.before;
                sweeps.push(context.anchor);
                sweeps.extend(context.after);
                Ok((session, sweeps, Vec::new()))
            }
            Ok(None) => {
                archive
                    .analysis_inputs(session, Vec::new(), Vec::new())
                    .await
            }
            Err(error) => Err(error),
        },
    };
    match result {
        Err(ArchiveError::NotFound) => Ok((Value::Null, Vec::new(), Vec::new())),
        other => Ok(other?),
    }
}

/// Run `work` off the async runtime. The blocking task owns the permit and
/// registration, so a timed-out or abandoned waiter cannot admit a second job.
pub(crate) async fn compute<T: Send + 'static>(
    core: &Core,
    permit: ResearchPermit,
    cancel: Cancellation,
    work: impl FnOnce() -> T + Send + 'static,
) -> ori_runtime::Result<T> {
    if *core.shutdown.borrow() || cancel.is_cancelled() {
        return Err(Error::Cancelled);
    }
    let background = core
        .background
        .as_ref()
        .ok_or_else(|| Error::Unsafe("background owner unavailable".into()))?;
    let guard = background
        .qos
        .register(cancel.clone())
        .map_err(|error| match error {
            QosError::Busy => Error::Busy,
            QosError::Pressure | QosError::Cancelled => Error::Cancelled,
            QosError::InvalidCharge => Error::ResourceLimit,
        })?;
    let mut waiter = CancelWaiter(Some(cancel.clone()));
    let task = tokio::task::spawn_blocking(move || {
        let outcome = work();
        drop(guard);
        drop(permit);
        outcome
    });
    let joined = tokio::time::timeout(DEADLINE, task)
        .await
        .map_err(|_| Error::Deadline)?;
    waiter.0 = None;
    if *core.shutdown.borrow() || cancel.is_cancelled() {
        return Err(Error::Cancelled);
    }
    joined.map_err(|_| Error::Unsafe("native analysis failed".into()))
}

pub(super) async fn execute(
    core: &Core,
    kernel: &'static Analysis,
    session_id: &str,
    (session, sweeps, candidates): (Value, Vec<Value>, Vec<Value>),
    payload: Value,
    permit: ResearchPermit,
    cancel: Cancellation,
) -> ApiResult<Value> {
    let session_id = session_id.to_owned();
    compute(core, permit, cancel, move || {
        kernel.execute(&Input {
            session_id: &session_id,
            session: &session,
            sweeps: &sweeps,
            candidates: &candidates,
            payload: &payload,
        })
    })
    .await
    .map_err(|error| match error {
        Error::Unsafe(message) if message == "native analysis failed" => {
            api_error(analysis::Error::internal())
        }
        other => execution_error(other),
    })?
    .map_err(api_error)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_registered_kernel_has_a_route_and_capability() {
        for kernel in analysis::registered() {
            assert!(
                FEATURES.iter().any(|(method, _)| *method == kernel.method),
                "{} has no scientific route",
                kernel.method
            );
        }
        for (method, _) in FEATURES {
            let route = match method {
                "compare_sweeps" => "sweep-comparison".to_owned(),
                other => other.replace('_', "-"),
            };
            assert_eq!(super::super::method(&route), Some(method));
        }
    }
}
