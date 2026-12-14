//! Explicit projection for a core live acquisition factory, never an archive
//! migration/normalizer. Original adapter evidence stays on SpectrumSample.
use crate::{
    CONTROL_PROFILE, ControlMode, DeviceMode, InstrumentError, RECEIVE_PROFILE, Result,
    SpectrumKind, SpectrumSample, TinySaState,
};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::fmt::Write;

/// Acknowledged input parameters for an owned 10 kHz scan. Keep the unit's
/// reported device ID private when comparing the original and a bench reference.
pub(crate) fn grid_rx_evidence(device_id: &str, settings: &Value) -> Value {
    let mut unit_hash = String::with_capacity(64);
    for byte in Sha256::digest(device_id.trim().as_bytes()) {
        write!(&mut unit_hash, "{byte:02x}").expect("write to String");
    }
    json!({
        "device_id_sha256": unit_hash,
        "source": "command_acknowledged",
        "device_mode": "input",
        "lna": settings["lna"],
        "attenuation_db": settings["attenuation_db"],
        "calculation": settings["calculation"],
        "ultra": settings["ultra"],
        "rbw_hz": settings["rbw_hz"]
    })
}

/// Supplied by the owning core, not a second lease/revision authority here.
#[derive(Clone, Debug)]
pub struct TinySaProvenanceContext {
    pub connection_id: String,
    pub revision: u64,
}

const OVERVIEW_START: u64 = 100_000;
const OVERVIEW_STOP: u64 = 6_000_000_000;
const OVERVIEW_STEP: u64 = (OVERVIEW_STOP - OVERVIEW_START) / 10_000;

fn overview_window(index: u64) -> Option<crate::ReceiveConfig> {
    crate::zs407_survey_window(
        OVERVIEW_START,
        OVERVIEW_STOP,
        OVERVIEW_STEP,
        850_000,
        true,
        index,
    )
    .ok()
    .map(|(window, _)| window)
}

/// The nearest real grid point owns the request, including inter-window gaps.
pub(crate) fn priority_index(target: u64) -> Option<u64> {
    if !(OVERVIEW_START..=OVERVIEW_STOP).contains(&target) {
        return None;
    }
    let bin = (target - OVERVIEW_START + OVERVIEW_STEP / 2) / OVERVIEW_STEP;
    let hz = OVERVIEW_START + bin * OVERVIEW_STEP;
    (0..35).find(|&i| overview_window(i).is_some_and(|w| (w.start_hz..=w.stop_hz).contains(&hz)))
}

pub(crate) fn priority_due(index: u64, target_index: u64) -> bool {
    matches!((index + 35 - target_index) % 35, 9 | 18 | 27)
}

fn checked_recovery(
    recovery: &Value,
    points: u32,
    before: chrono::DateTime<chrono::Utc>,
) -> Option<crate::OperationInterval> {
    let interval: crate::OperationInterval = serde_json::from_value(recovery.clone()).ok()?;
    if recovery.as_object()?.len() != 5
        || recovery["reason"] != "short_scan"
        || recovery["expected"].as_u64()? != u64::from(points)
        || !(1..u64::from(points)).contains(&recovery["received"].as_u64()?)
        || !recovery["started_at"].as_str()?.ends_with('Z')
        || !recovery["ended_at"].as_str()?.ends_with('Z')
        || interval.started_at > interval.ended_at
        || interval.ended_at > before
    {
        return None;
    }
    Some(interval)
}

fn checked_priority(
    scan: &Value,
    index: u64,
    pass: u64,
    before: chrono::DateTime<chrono::Utc>,
) -> Option<()> {
    let target = priority_index(scan["target_hz"].as_u64()?)?;
    let w = overview_window(target)?;
    let interval: crate::OperationInterval =
        serde_json::from_value(scan["interval"].clone()).ok()?;
    let freq = scan["frequencies_hz"].as_array()?;
    let levels = scan["levels"].as_array()?;
    let recovery = scan.get("scan_recovery");
    if scan.as_object()?.len() != 8 + usize::from(recovery.is_some())
        || scan["index"].as_u64()? != target
        || !priority_due(index, target)
        || !(1..pass).contains(&scan["after_pass"].as_u64()?)
        || scan["level_unit"] != "dBm"
        || scan["interval"].as_object()?.len() != 2
        || !scan["interval"]["started_at"].as_str()?.ends_with('Z')
        || !scan["interval"]["ended_at"].as_str()?.ends_with('Z')
        || interval.started_at > interval.ended_at
        || interval.ended_at > before
        || freq.len() != w.points as usize
        || levels.len() != freq.len()
        || freq
            .iter()
            .enumerate()
            .any(|(i, f)| f.as_u64() != Some(w.start_hz + i as u64 * OVERVIEW_STEP))
        || levels
            .iter()
            .any(|l| l.as_f64().is_none_or(|v| !(-400.0..=200.0).contains(&v)))
        || scan["instrument_settings"]
            != json!({
                "start_hz":w.start_hz,"stop_hz":w.stop_hz,"points":w.points,
                "rbw_hz":w.rbw_hz,"ultra":true,"lna":false,
                "attenuation_db":"auto","calculation":"off"
            })
    {
        return None;
    }
    if let Some(recovery) = recovery {
        checked_recovery(recovery, w.points, interval.started_at)?;
    }
    Some(())
}

/// Validate the survey metadata against the same window planner as the driver.
/// Only these explicitly checked fields may cross the archive boundary.
fn survey_settings(sample: &SpectrumSample) -> Option<Map<String, Value>> {
    let s = &sample.settings;
    if s["receive_profile"] != crate::ZS407_RECEIVE_PROFILE || s.get("scan_rx_evidence").is_some() {
        return None;
    }
    let index = s["scan_index"].as_u64()?;
    let step = s["scan_step_hz"].as_u64()?;
    let ultra = s["instrument_settings"]["ultra"].as_bool()?;
    let (window, total) = crate::zs407_survey_window(
        s["scan_start_hz"].as_u64()?,
        s["scan_stop_hz"].as_u64()?,
        step,
        u32::try_from(s["rbw_hz"].as_u64()?).ok()?,
        ultra,
        index,
    )
    .ok()?;
    let prior = s["sequence"].as_u64()?.checked_sub(1)?;
    if s["scan_total"].as_u64()? != total
        || index != prior % total
        || s["scan_pass"].as_u64()? != prior / total + 1
        || sample.frequencies_hz.len() != window.points as usize
        || sample
            .frequencies_hz
            .iter()
            .enumerate()
            .any(|(i, &hz)| hz != window.start_hz + i as u64 * step)
        || sample.levels.iter().any(|v| !(-400.0..=200.0).contains(v))
        || s["instrument_settings"]
            != json!({
                "start_hz": window.start_hz, "stop_hz": window.stop_hz,
                "points": window.points, "rbw_hz": window.rbw_hz,
                "ultra": ultra, "lna": false, "attenuation_db": "auto", "calculation": "off"
            })
    {
        return None;
    }

    let mut fields = Map::new();
    for key in [
        "scan_start_hz",
        "scan_stop_hz",
        "scan_step_hz",
        "scan_index",
        "scan_total",
        "scan_pass",
    ] {
        fields.insert(key.into(), s[key].clone());
    }
    let mut before = sample.interval.started_at;
    if let Some(recovery) = s.get("scan_recovery") {
        before = checked_recovery(recovery, window.points, before)?.started_at;
        fields.insert("scan_recovery".into(), recovery.clone());
    }
    if let Some(priority) = s.get("priority_scan") {
        if step != OVERVIEW_STEP || total != 35 {
            return None;
        }
        checked_priority(priority, index, s["scan_pass"].as_u64()?, before)?;
        fields.insert("priority_scan".into(), priority.clone());
    }
    Some(fields)
}

/// Reproduce Python's recorded receive/control settings for a freshly acquired
/// raw sample. No arrays, units, IDs or timing are changed. Unknown provenance
/// is refused rather than discarded to make a baseline appear compatible.
pub fn legacy_monitoring_settings(
    sample: &SpectrumSample,
    state: &TinySaState,
    context: Option<&TinySaProvenanceContext>,
) -> Result<Value> {
    let refuse = || {
        InstrumentError::UnsafeState(
            "fresh acknowledged raw input provenance is required; no historical normalization"
                .into(),
        )
    };
    if sample.kind != SpectrumKind::RawSpectrum
        || sample.level_unit != "dBm"
        || sample.frequencies_hz.is_empty()
        || sample.frequencies_hz.len() != sample.levels.len()
        || sample.levels.iter().any(|value| !value.is_finite())
        || sample
            .frequencies_hz
            .windows(2)
            .any(|pair| pair[0] > pair[1])
        || sample.interval.started_at > sample.interval.ended_at
        || state.restart_required
        || state.closed
        || !state.profile_verified
        || state.control_mode != ControlMode::Monitoring
        || state.device_mode != DeviceMode::Input
        || state.settings_source != "command_acknowledged"
        || state.settings_readback
        || state.device_mode_readback
        || state.generator_output_readback
        || state.hardware_validation != "not_run"
    {
        return Err(refuse());
    }
    let source = sample.settings.as_object().ok_or_else(refuse)?;
    let fields = [
        "adapter",
        "receive_profile",
        "device_identity",
        "rbw_hz",
        "rbw_requested_hz",
        "rbw_applied_state",
        "settings_source",
        "settings_readback",
        "sequence",
        "simulated",
        "generator_output",
        "generator_output_source",
        "generator_output_readback",
        "device_mode",
        "device_mode_readback",
        "hardware_validation",
        "instrument_settings",
        "artifact_kind",
    ];
    let grid = source.get("scan_rx_evidence");
    let survey = source.contains_key("scan_index");
    let mut result = if survey {
        survey_settings(sample).ok_or_else(refuse)?
    } else {
        Map::new()
    };
    if source.len() != fields.len() + usize::from(grid.is_some()) + result.len()
        || source.keys().any(|key| {
            !fields.contains(&key.as_str())
                && key != "scan_rx_evidence"
                && !result.contains_key(key)
        })
        || source["adapter"] != "tinysa-serial"
        || source["device_mode"] != "input"
        || source["settings_source"] != "command_acknowledged"
        || source["rbw_applied_state"] != "unknown"
        || source["settings_readback"] != false
        || source["generator_output_readback"] != false
        || source["device_mode_readback"] != false
        || source["simulated"] != false
        || source["hardware_validation"] != "not_run"
        || source["artifact_kind"] != "raw_spectrum"
        || source["generator_output"] != "unknown"
        || source["generator_output_source"] != "command_acknowledged_no_physical_readback"
        || source["instrument_settings"] != state.settings
        || source["rbw_hz"] != source["rbw_requested_hz"]
        || source["rbw_hz"] != state.settings["rbw_hz"]
        || source["sequence"].as_u64().is_none_or(|value| value == 0)
    {
        return Err(refuse());
    }
    let control = match source["receive_profile"].as_str() {
        Some(RECEIVE_PROFILE) => false,
        Some(crate::ZS407_RECEIVE_PROFILE)
            if grid.is_none()
                && (survey || matches!(source["rbw_hz"].as_u64(), Some(10_000 | 30_000))) =>
        {
            false
        }
        Some(CONTROL_PROFILE) => true,
        _ => return Err(refuse()),
    };
    if control != context.is_some() || control != state.control_profile_verified {
        return Err(refuse());
    }
    let identity = source["device_identity"].as_object().ok_or_else(refuse)?;
    if identity.len() != 3
        || identity
            .keys()
            .any(|key| !["info", "firmware", "deviceid"].contains(&key.as_str()))
    {
        return Err(refuse());
    }
    let info = identity["info"].as_str().ok_or_else(refuse)?;
    let firmware = identity["firmware"].as_str().ok_or_else(refuse)?;
    if !crate::tinysa::matches_profile(
        source["receive_profile"].as_str().ok_or_else(refuse)?,
        info,
        firmware,
    ) || identity["deviceid"]
        .as_str()
        .is_none_or(|value| value.trim().is_empty())
    {
        return Err(refuse());
    }
    // A multi-line info reply may contain private unit details alongside
    // the verified model. Retain only the model and known firmware lines.
    let info = if survey {
        result.insert("instrument_settings".into(), state.settings.clone());
        crate::tinysa::ZS407_MODEL
    } else {
        info
    };
    for name in [
        "adapter",
        "rbw_hz",
        "receive_profile",
        "rbw_requested_hz",
        "rbw_applied_state",
        "settings_source",
        "settings_readback",
        "sequence",
        "simulated",
        "generator_output_readback",
        "hardware_validation",
    ] {
        result.insert(name.into(), source[name].clone());
    }
    result.insert(
        "device_identity".into(),
        json!({"info":info,"firmware":firmware}),
    );
    if let Some(grid) = grid {
        let id = identity["deviceid"].as_str().ok_or_else(refuse)?;
        if *grid != grid_rx_evidence(id, &state.settings) {
            return Err(refuse());
        }
        result.insert("scan_rx_evidence".into(), grid.clone());
    }
    if let Some(context) = context {
        if context.connection_id.is_empty()
            || context.connection_id.len() > 256
            || context.connection_id.contains('\0')
        {
            return Err(InstrumentError::InvalidRequest(
                "bounded nonempty core connection identity required".into(),
            ));
        }
        result.insert("generator_output".into(), json!("unknown"));
        result.insert(
            "generator_output_source".into(),
            json!("no_physical_readback"),
        );
        result.insert("instrument".into(),json!({"profile":CONTROL_PROFILE,"revision":context.revision,
            "settings":state.settings,"connection_id":context.connection_id,
            "segment_id":format!("{}:{}",context.connection_id,context.revision),
            "device_mode":state.device_mode,"device_mode_readback":false,"settings_source":state.settings_source,
            "settings_readback":false,"settings_complete":false,"hardware_validation":"not_run"}));
    } else {
        // This records the explicit successful safe-prepare ACKs, not a physical
        // RF measurement. Typed state independently retains input/unknown mode.
        result.insert("generator_output".into(), json!("off"));
        result.insert(
            "generator_output_source".into(),
            json!("command_acknowledged"),
        );
    }
    Ok(Value::Object(result))
}
