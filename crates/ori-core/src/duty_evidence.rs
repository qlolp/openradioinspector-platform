//! Read-only comparison of independently archived instruments at a UTC cursor.
use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use chrono::{DateTime, SecondsFormat, Utc};
use ori_contracts::encode_path_segment;
use ori_monitoring::{
    Baseline, DetectionStep, Detector, Parameters, Sweep, build_baseline, fingerprint,
};
use ori_runtime::{qos::QosError, worker::Cancellation};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashSet},
    sync::Arc,
};

const TINY: &str = "tinysa-serial";
const RF: &str = "rf-explorer-3g-serial";
const AR: &str = "ardv1-serial";
pub(crate) const FRESH_SECONDS: f64 = 10.;
const MAX_SKEW_US: i64 = 2_000_000;

pub(crate) fn validate_plan(metadata: &Value, streams: &[Value]) -> ApiResult<()> {
    let Some(plan) = metadata.get("duty_plan") else {
        return Ok(());
    };
    if !matches!(plan.as_str(), Some("crosscheck" | "coverage_split"))
        || metadata["receive_only"] != true
        || streams.len() != 3
    {
        return Err(ApiError::invalid(
            "A receive-only duty plan requires three independent instrument streams",
        ));
    }
    if metadata.get("replay").is_some_and(|v| !v.is_boolean()) {
        return Err(ApiError::invalid("replay must be boolean"));
    }
    let replay = metadata["replay"] == true;
    let mut ports = HashSet::new();
    let mut adapters = HashSet::new();
    let mut ranges = Vec::new();
    let mut receiver_hz = 0;
    for stream in streams {
        let s = &stream["settings"];
        let adapter = s["adapter"].as_str().unwrap_or("");
        let port = stream["port"].as_str().unwrap_or("");
        if replay {
            if !stream["port"].is_null() {
                return Err(ApiError::invalid("Recorded streams must omit serial ports"));
            }
        } else if port.trim().is_empty()
            || port.contains("://")
            || port.contains(char::is_control)
            || !ports.insert(if port.to_ascii_uppercase().starts_with("COM") {
                port.trim().to_ascii_uppercase()
            } else {
                port.trim().to_owned()
            })
        {
            return Err(ApiError::invalid(
                "Use distinct explicit physical serial ports",
            ));
        }
        if !replay {
            crate::devices::validate_duty_profile(stream)?;
        }
        if !adapters.insert(adapter) {
            return Err(ApiError::invalid(
                "Duty instrument profiles must be distinct",
            ));
        }
        match adapter {
            TINY | RF if stream["role"] == "spectrum_analyzer" && stream["level_unit"] == "dBm" => {
                let range = s["start_hz"]
                    .as_u64()
                    .zip(s["stop_hz"].as_u64())
                    .filter(|(lo, hi)| *lo > 0 && hi > lo && *hi <= 20_000_000_000)
                    .ok_or_else(|| {
                        ApiError::invalid("Both analyzers require increasing integer Hz endpoints")
                    })?;
                ranges.push(range);
            }
            AR if stream["role"] == "receiver" && stream["level_unit"] == "s_meter_count" => {
                receiver_hz = s["frequency_hz"]
                    .as_u64()
                    .filter(|hz| (100_000..=1_300_000_000).contains(hz) && hz.is_multiple_of(10))
                    .ok_or_else(|| {
                        ApiError::invalid("AR-DV1 requires a supported integer Hz tuning point")
                    })?;
            }
            _ => {
                return Err(ApiError::invalid(
                    "Expected the tinySA Ultra, RF Explorer 3G Combo and AR-DV1 profiles in their native units",
                ));
            }
        }
    }
    let overlaps = ranges[0].0.max(ranges[1].0) <= ranges[0].1.min(ranges[1].1);
    if overlaps != (plan == "crosscheck")
        || !ranges
            .iter()
            .any(|&(lo, hi)| (lo..=hi).contains(&receiver_hz))
    {
        return Err(ApiError::invalid(
            "Analyzer windows must match the duty plan and include the receiver tuning point",
        ));
    }
    Ok(())
}

pub(crate) async fn original(
    core: &Core,
    session: &str,
    stream: &str,
    kind: &str,
    id: &str,
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    if !query.is_empty() {
        return Err(ApiError::invalid("Original source lookup accepts no query"));
    }
    let archive = core.archive()?;
    let raw = match kind {
        "sweep" => archive.get_sweep(id).await?,
        "observation" => archive.get_observation(id).await?,
        _ => None,
    };
    raw.filter(|v| v["session_id"] == session && v["stream_id"] == stream)
        .ok_or_else(|| ApiError::missing("source_not_found"))
}

pub(super) struct CancelOnDrop(pub(super) Cancellation);
impl Drop for CancelOnDrop {
    fn drop(&mut self) {
        self.0.cancel();
    }
}

pub(crate) async fn read(
    core: &Arc<Core>,
    id: &str,
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    if query
        .keys()
        .any(|key| !matches!(key.as_str(), "at" | "frequency_hz"))
    {
        return Err(ApiError::invalid("Unknown duty evidence query parameter"));
    }
    let at = match query.get("at") {
        Some(v) => DateTime::parse_from_rfc3339(v)
            .map_err(|_| ApiError::invalid("at requires an ISO timestamp with timezone"))?
            .with_timezone(&Utc)
            .to_rfc3339_opts(SecondsFormat::Micros, true),
        None => crate::utc_now(),
    };
    let hz = query
        .get("frequency_hz")
        .map(|v| {
            v.parse::<u64>()
                .ok()
                .filter(|hz| (1..=20_000_000_000).contains(hz))
                .ok_or_else(|| ApiError::invalid("frequency_hz requires positive integer Hz"))
        })
        .transpose()?;
    let error = match archived_review(core, id, at, hz).await {
        Ok(view) => return Ok(view),
        Err(error) => error,
    };
    // An explicit time always refers to persisted history. Only a live
    // latest cursor may switch to the bounded originals held by its workers.
    if query.contains_key("at") {
        return Err(error);
    }
    let deferred = match error.code.as_str() {
        "acquisition_pressure" => "deferred_acquisition_pressure",
        "duty_evidence_busy" | "archive_queue_full" => "deferred_analysis_busy",
        _ => return Err(error),
    };
    let Some(snapshot) = core.devices.as_ref().and_then(|m| m.latest_duty_heads(id)) else {
        return Err(error);
    };
    // Stamp after collecting the heads. Archive and QoS permits have been
    // released even when contention arose after the initial registration.
    project(
        snapshot,
        &crate::utc_now(),
        hz,
        &Cancellation::default(),
        Some(deferred),
    )
}

async fn archived_review(
    core: &Arc<Core>,
    id: &str,
    at: String,
    hz: Option<u64>,
) -> ApiResult<Value> {
    let background = core
        .background
        .as_ref()
        .ok_or_else(|| ApiError::unavailable("duty_evidence_unavailable"))?
        .clone();
    let cancel = Cancellation::default();
    let _waiter = CancelOnDrop(cancel.clone());
    let guard = match background.qos.register(cancel.clone()) {
        Ok(guard) => guard,
        Err(QosError::Pressure) => return Err(ApiError::unavailable("acquisition_pressure")),
        Err(QosError::Busy) => return Err(ApiError::unavailable("duty_evidence_busy")),
        Err(_) => return Err(ApiError::unavailable("duty_evidence_unavailable")),
    };
    let permit = core
        .research_pool
        .try_reserve()
        .map_err(|_| ApiError::unavailable("duty_evidence_busy"))?;
    let archive = core.archive()?.clone();
    let session = id.to_owned();
    // The owned task retains admission through its reader and bounded CPU work,
    // including when a client closes the connection while the snapshot is open.
    tokio::spawn(async move {
        let snapshot = archive.duty_snapshot(&session, &at).await?;
        background
            .qos
            .account(snapshot.input_bytes as u64, &cancel)
            .await
            .map_err(|error| match error {
                QosError::Pressure | QosError::Cancelled => {
                    ApiError::unavailable("acquisition_pressure")
                }
                _ => ApiError::unavailable("duty_evidence_unavailable"),
            })?;
        tokio::task::spawn_blocking(move || {
            let _held = (permit, guard);
            project(snapshot, &at, hz, &cancel, None)
        })
        .await
        .map_err(|_| ApiError::unavailable("duty_evidence_unavailable"))?
    })
    .await
    .map_err(|_| ApiError::unavailable("duty_evidence_unavailable"))?
}

fn micros(value: &Value) -> Option<i64> {
    Some(
        DateTime::parse_from_rfc3339(value.as_str()?)
            .ok()?
            .timestamp_micros(),
    )
}
pub(super) fn prepared(stream: &Value, raw: &Value, replay: bool) -> Option<Sweep> {
    let settings = &raw["settings"];
    let adapter = stream["settings"]["adapter"].as_str()?;
    if settings["adapter"] != adapter
        || raw["level_unit"] != "dBm"
        || stream["role"] != "spectrum_analyzer"
        || ["overload", "incomplete", "stitched"]
            .iter()
            .any(|k| settings[*k] == true)
        || settings
            .get("artifact_kind")
            .is_some_and(|kind| kind != "raw_spectrum")
    {
        return None;
    }
    let synthetic = settings["simulated"] == true;
    if synthetic && !replay && adapter != "tinysa-sim" {
        return None;
    }
    let mut sweep: Sweep = serde_json::from_value(raw.clone()).ok()?;
    let first = *sweep.frequencies_hz.first()?;
    let last = *sweep.frequencies_hz.last()?;
    let planned = &stream["settings"];
    if planned["start_hz"].as_u64().is_some_and(|v| first < v)
        || planned["stop_hz"].as_u64().is_some_and(|v| last > v)
    {
        return None;
    }
    match adapter {
        RF if replay
            && synthetic
            && settings["settings_source"] == "synthetic_fixture"
            && settings["detector"] == "normal"
            && settings["artifact_kind"] == "raw_spectrum" =>
        {
            // A deliberately synthetic fixture has its own fingerprint namespace.
            sweep
                .settings
                .as_mut()?
                .insert("adapter".into(), json!("rf-explorer-synthetic"));
        }
        RF if ori_monitoring::rfe::normal_sweep(&sweep) => {}
        TINY if !synthetic => {
            let recorded = &settings["measurement_qualification"];
            let computed = ori_guard::measurement_qualification(Some(adapter), first, last);
            if !ori_instruments::acknowledged_tinysa_receive(settings, &sweep.frequencies_hz)
                || computed["status"] != "supported"
                || recorded["status"] != computed["status"]
                || !recorded["reason"].is_null()
                || recorded
                    .get("verified_through_hz")
                    .is_some_and(|hz| *hz != computed["verified_through_hz"])
            {
                return None;
            }
        }
        TINY | "tinysa-sim"
            if synthetic
                && ["supported", "synthetic"].contains(
                    &ori_guard::measurement_qualification(Some(adapter), first, last)["status"]
                        .as_str()?,
                ) => {}
        _ => return None,
    }
    Some(sweep)
}

struct Analysis {
    baseline: Baseline,
    step: DetectionStep,
    window_ids: Vec<String>,
}

fn analyze(
    stream: &Value,
    records: &[Value],
    replay: bool,
    cancel: &Cancellation,
) -> ApiResult<(bool, Option<Analysis>)> {
    let Some(head) = records.first().and_then(|v| prepared(stream, v, replay)) else {
        return Ok((false, None));
    };
    let Ok(signature) = fingerprint(&head) else {
        return Ok((false, None));
    };
    let mut compatible = vec![head];
    for raw in records.iter().skip(1) {
        if cancel.is_cancelled() {
            return Err(ApiError::unavailable("acquisition_pressure"));
        }
        let next_start = compatible
            .last()
            .expect("head exists")
            .interval
            .started_at
            .unix_micros();
        if let Some(sweep) = prepared(stream, raw, replay)
            && sweep.interval.ended_at.unix_micros() <= next_start
            && sweep.interval.started_at.unix_micros() < next_start
            && fingerprint(&sweep).is_ok_and(|v| v == signature)
        {
            compatible.push(sweep);
        }
    }
    compatible.reverse();
    let parameters = Parameters::default();
    let split = compatible.len().saturating_sub(parameters.window_sweeps);
    let Ok(baseline) = build_baseline(&compatible[..split]) else {
        return Ok((true, None));
    };
    let Ok(mut detector) = Detector::new(baseline.clone(), parameters, None) else {
        return Ok((true, None));
    };
    let mut latest = None;
    for sweep in &compatible[split..] {
        if cancel.is_cancelled() {
            return Err(ApiError::unavailable("acquisition_pressure"));
        }
        let Ok(step) = detector.step(sweep, &[]) else {
            return Ok((true, None));
        };
        latest = Some(step);
    }
    let window_ids = compatible[split..].iter().map(|s| s.id.clone()).collect();
    Ok((
        true,
        latest.map(|step| Analysis {
            baseline,
            step,
            window_ids,
        }),
    ))
}

// Neighbours exclude the selected bin and stay within the same instrument sweep.
pub(crate) fn local_contrast(levels: &[Value], bin: usize) -> Option<(f64, usize, bool)> {
    let center = levels.get(bin)?.as_f64()?;
    let lo = bin.saturating_sub(8);
    let hi = (bin + 9).min(levels.len());
    let mut neighbors: Vec<f64> = (lo..hi)
        .filter(|i| *i != bin)
        .map(|i| levels[i].as_f64())
        .collect::<Option<_>>()?;
    if neighbors.is_empty() {
        return None;
    }
    neighbors.sort_by(f64::total_cmp);
    let n = neighbors.len();
    let median = (neighbors[(n - 1) / 2] + neighbors[n / 2]) / 2.;
    Some((
        center - median,
        n,
        levels.iter().all(|v| v.as_f64() == Some(center)),
    ))
}

struct Source {
    definition: Value,
    raw: Option<Value>,
    analysis: Option<Analysis>,
    eligible: bool,
    age: Option<f64>,
}
impl Source {
    fn preferred(&self) -> Option<(u64, f64)> {
        if self.age? > FRESH_SECONDS {
            return None;
        }
        let mut best = None;
        for region in &self.analysis.as_ref()?.step.regions {
            if best.is_none_or(|(_, score)| region.peak_excess_db > score) {
                best = Some((region.center_frequency_hz, region.peak_excess_db))
            }
        }
        best
    }
    fn fallback(&self) -> Option<u64> {
        let raw = self.raw.as_ref()?;
        if self.definition["role"] == "receiver" {
            return raw["frequency_hz"].as_u64();
        }
        let levels = raw["levels"].as_array()?;
        let mut peak = 0;
        for i in 1..levels.len() {
            if levels[i].as_f64()? > levels[peak].as_f64()? {
                peak = i
            }
        }
        raw["frequencies_hz"][peak].as_u64()
    }
    fn row(&self, frequency: Option<u64>, replay: bool) -> Value {
        let dev = &self.definition;
        let rx = dev["role"] == "receiver";
        let kind = if rx { "observation" } else { "sweep" };
        let mut out = json!({"stream_id":dev["id"],"device":dev["device"],"role":dev["role"],"level_unit":dev["level_unit"],
            "source_kind":kind,"source_id":null,"source_href":null,"interval":null,"frequency_hz":null,"level":null,
            "coverage":"missing","quality":"missing","baseline_p95_dbm":null,"mad_db":null,"excess_db":null,
            "rbw_hz":null,"step_hz":null,"bin_index":null,"candidate":false,"smaller_is_stronger":rx,"age_seconds":self.age,
            "physical_profile":null,"simulated":null,"baseline_source_ids":[],"window_source_ids":[],"threshold_db":null,"region_kind":null,
            "detector_version":null,"settings_source":null,"settings_readback":null,"rbw_applied_state":null});
        let Some(raw) = self.raw.as_ref() else {
            return out;
        };
        let src = if rx {
            &raw["metadata"]
        } else {
            &raw["settings"]
        };
        let id = |k: &str| encode_path_segment(raw[k].as_str().unwrap_or(""));
        out["source_id"] = raw["id"].clone();
        out["source_href"] = json!(format!(
            "/api/v1/sessions/{}/streams/{}/duty-source/{}/{}",
            id("session_id"),
            id("stream_id"),
            kind,
            id("id")
        ));
        out["interval"] = raw["interval"].clone();
        out["simulated"] = src["simulated"].as_bool().into();
        out["settings_source"] = json!(src["settings_source"].as_str());
        out["settings_readback"] = json!(src["settings_readback"].as_bool());
        out["rbw_applied_state"] = json!(src["rbw_applied_state"].as_str());
        out["level_unit"] = raw["level_unit"].clone();
        out["coverage"] = json!("unmeasured");
        out["quality"] = json!("unmeasured");
        let Some(hz) = frequency else { return out };
        let stale = self.age.is_none_or(|age| age > FRESH_SECONDS);
        if rx {
            if raw["frequency_hz"].as_u64() != Some(hz) {
                return out;
            }
            let verified = raw["level_unit"] == "s_meter_count"
                && raw["level"]
                    .as_f64()
                    .is_some_and(|v| v >= 0. && v.fract() == 0.)
                && ((replay && src["simulated"] == true && src["observed_frequency_hz"] == hz)
                    || ori_archive::verified_receiver_readback(raw));
            if !verified {
                out["quality"] = json!("unverified_readback");
                return out;
            }
            out["level"] = raw["level"].clone();
            out["quality"] = json!(if stale { "stale" } else { "measured" });
        } else {
            let Some(grid) = raw["frequencies_hz"].as_array() else {
                return out;
            };
            out["rbw_hz"] = json!(src["rbw_hz"].as_u64());
            let step = grid
                .first()
                .and_then(Value::as_u64)
                .zip(grid.get(1).and_then(Value::as_u64))
                .and_then(|(lo, hi)| hi.checked_sub(lo))
                .filter(|&step| {
                    grid.windows(2)
                        .all(|w| w[0].as_u64().and_then(|v| v.checked_add(step)) == w[1].as_u64())
                });
            out["step_hz"] = json!(step);
            let Ok(i) = grid.binary_search_by_key(&hz, |v| v.as_u64().unwrap_or(0)) else {
                return out;
            };
            out["bin_index"] = json!(i);
            out["level"] = raw["levels"][i].clone();
            if self.eligible
                && let Some(levels) = raw["levels"].as_array()
                && let Some((excess, neighbors, flat)) = local_contrast(levels, i)
            {
                out["local_excess_db"] = json!(excess);
                out["neighbor_bins"] = json!(neighbors);
                out["flat_sweep"] = json!(flat);
            }
            let mut candidate = false;
            if let Some(analysis) = &self.analysis {
                out["baseline_p95_dbm"] = json!(analysis.baseline.p95_dbm[i]);
                out["mad_db"] = json!(analysis.baseline.mad_db[i]);
                out["excess_db"] = json!(analysis.step.excess_db[i]);
                out["baseline_source_ids"] = json!(
                    analysis
                        .baseline
                        .source_refs
                        .iter()
                        .map(|r| &r.sweep_id)
                        .collect::<Vec<_>>()
                );
                let region = analysis
                    .step
                    .regions
                    .iter()
                    .find(|r| r.center_frequency_hz == hz);
                out["threshold_db"] = json!(analysis.step.thresholds_db[i]);
                out["detector_version"] = json!(analysis.baseline.detector_version);
                out["window_source_ids"] = json!(analysis.window_ids);
                out["region_kind"] = json!(region.map(|r| r.kind));
                candidate = !stale && region.is_some();
            }
            out["candidate"] = json!(candidate);
            out["quality"] = json!(if stale {
                "stale"
            } else if !self.eligible {
                "unqualified"
            } else if self.analysis.is_none() {
                "insufficient_baseline"
            } else if candidate {
                "candidate"
            } else {
                "measured"
            });
        }
        if src["simulated"] == false && (rx || self.eligible) {
            let identity = &src["device_identity"];
            out["physical_profile"] = if rx {
                json!({"profile": src["receiver_profile"], "firmware": src["receiver_firmware"], "mode": raw["mode"]})
            } else {
                json!({"profile": src["receive_profile"], "firmware": identity["firmware"].as_str().and_then(|v|v.lines().next()),
                       "input": src["active_input"], "detector": src["detector"]})
            };
        }
        out["frequency_hz"] = json!(hz);
        out["coverage"] = json!("measured");
        out
    }
}
fn fallback_frequency(sources: &[Source], live_heads: bool) -> Option<u64> {
    let mut ordered = sources
        .iter()
        .filter(|s| s.definition["role"] == "spectrum_analyzer")
        .chain(
            sources
                .iter()
                .filter(|s| s.definition["role"] != "spectrum_analyzer"),
        );
    if live_heads
        && let Some(hz) = ordered
            .clone()
            .filter(|s| s.eligible && s.age.is_some_and(|age| age <= FRESH_SECONDS))
            .find_map(Source::fallback)
    {
        return Some(hz);
    }
    ordered.find_map(Source::fallback)
}

fn project(
    snapshot: ori_archive::DutySnapshot,
    at: &str,
    hz: Option<u64>,
    cancel: &Cancellation,
    deferred: Option<&str>,
) -> ApiResult<Value> {
    let live_heads = deferred.is_some();
    let current = at
        .parse::<DateTime<Utc>>()
        .map_err(|_| ApiError::invalid("Invalid as-of time"))?
        .timestamp_micros();
    let session = snapshot.session;
    let replay = session["metadata"]["replay"] == true;
    let streams = session["streams"]
        .as_array()
        .ok_or_else(|| ApiError::invalid("Invalid stream list"))?;
    let mut sources = vec![];
    for (stream, mut raws) in streams.iter().zip(snapshot.records) {
        if live_heads {
            raws.retain(|raw| {
                micros(&raw["interval"]["ended_at"]).is_some_and(|end| end <= current)
            });
        }
        let (eligible, analysis) = if live_heads {
            (
                raws.first().is_some_and(|raw| {
                    if stream["role"] == "receiver" {
                        ori_archive::verified_receiver_readback(raw)
                    } else {
                        prepared(stream, raw, replay).is_some()
                    }
                }),
                None,
            )
        } else if stream["role"] == "spectrum_analyzer" {
            analyze(stream, &raws, replay, cancel)?
        } else {
            (false, None)
        };
        let raw = raws.into_iter().next();
        let age = raw
            .as_ref()
            .and_then(|r| micros(&r["interval"]["ended_at"]))
            .map(|end| (current - end) as f64 / 1_000_000.);
        sources.push(Source {
            definition: stream.clone(),
            raw,
            analysis,
            eligible,
            age,
        });
    }
    let mut preferred = None;
    for source in &sources {
        if let Some((hz, score)) = source.preferred()
            && preferred.is_none_or(|(_, old)| score > old)
        {
            preferred = Some((hz, score))
        }
    }
    let hz = hz
        .or(preferred.map(|(hz, _)| hz))
        .or_else(|| fallback_frequency(&sources, live_heads));
    let rows: Vec<_> = sources
        .iter()
        .map(|s| {
            let mut row = s.row(hz, replay);
            if live_heads && row["quality"] == "insufficient_baseline" {
                // The baseline was deliberately deferred. Only the original was evaluated.
                row["quality"] = json!("measured");
            }
            row
        })
        .collect();
    let candidates: Vec<_> = rows.iter().filter(|r| r["candidate"] == true).collect();
    let corroborated = session["metadata"]["duty_plan"] == "crosscheck"
        && candidates.len() == 2
        && intervals_match(&candidates[0]["interval"], &candidates[1]["interval"])
        && candidates[0]["simulated"] == candidates[1]["simulated"];
    let classification = if corroborated {
        "corroborated_candidate"
    } else if !candidates.is_empty() {
        "candidate"
    } else if rows.iter().any(|v| {
        matches!(
            v["quality"].as_str(),
            Some("measured" | "insufficient_baseline")
        )
    }) {
        "observed"
    } else {
        "insufficient_evidence"
    };
    let mut view = json!({"schema_version":1,"session_id":session["id"],"plan":session["metadata"]["duty_plan"],"as_of":at,
        "frequency_hz":hz,"classification":classification,"alert":false,"sources":rows});
    view["acquisition_timing"] = acquisition_timing(&rows);
    if let Some(reason) = deferred {
        view["evidence_source"] = json!("live_committed_heads");
        view["analysis_state"] = json!(reason);
    }
    Ok(view)
}
// Host intervals bound acquisition of a whole sweep. A zero gap does not
// establish a common sampling clock or the timestamp of an individual bin.
pub(super) fn acquisition_timing(rows: &[Value]) -> Value {
    if rows.len() != 3 || rows.iter().any(|r| r["coverage"] != "measured") {
        return Value::Null;
    }
    let bounds: Option<Vec<_>> = rows
        .iter()
        .map(|r| {
            let interval = &r["interval"];
            let start = micros(&interval["started_at"])?;
            let end = micros(&interval["ended_at"])?;
            (start <= end).then_some((start, end))
        })
        .collect();
    let Some(bounds) = bounds else {
        return Value::Null;
    };
    let start = bounds.iter().map(|r| r.0).max().unwrap();
    let end = bounds.iter().map(|r| r.1).min().unwrap();
    let mid = |(s, e): &(i64, i64)| s + (e - s) / 2;
    let spread = bounds.iter().map(mid).max().unwrap() - bounds.iter().map(mid).min().unwrap();
    json!({"gap_us": (start-end).max(0), "midpoint_spread_us": spread})
}

fn intervals_match(a: &Value, b: &Value) -> bool {
    let Some((a0, a1)) = micros(&a["started_at"]).zip(micros(&a["ended_at"])) else {
        return false;
    };
    let Some((b0, b1)) = micros(&b["started_at"]).zip(micros(&b["ended_at"])) else {
        return false;
    };
    a0.max(b0) - a1.min(b1) <= MAX_SKEW_US
}

#[test]
fn deferred_default_uses_verified_receiver_before_an_unqualified_head() {
    let at = "2026-12-01T12:04:00Z";
    let interval = json!({"started_at": at,"ended_at":at});
    let snapshot = ori_archive::DutySnapshot {
        session: json!({"id":"one","metadata":{"duty_plan":"coverage_split"},"streams":[
            {"id":"a","device":"tinySA Ultra","role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"tinysa-serial"}},
            {"id":"b","device":"RF Explorer","role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"rf-explorer-3g-serial"}},
            {"id":"r","device":"AR-DV1","role":"receiver","level_unit":"s_meter_count","settings":{"adapter":"ardv1-serial"}}]}),
        records: vec![
            vec![
                json!({"id":"unqualified","stream_id":"a","session_id":"one","interval":interval,
                "frequencies_hz":[100000000,100010000],"levels":[-55,-65],"level_unit":"dBm",
                "settings":{"adapter":"tinysa-serial","simulated":false,"generator_output":"on"}}),
            ],
            vec![],
            vec![
                json!({"id":"receiver","stream_id":"r","session_id":"one","interval":interval,
                "frequency_hz":145500000,"mode":"FM","level_unit":"s_meter_count","level":123,
                "metadata":{"adapter":"ardv1-serial","simulated":false,"frequency_readback":true,
                    "receiver_profile":"ardv1-monitor-v1","receiver_firmware":"2504A","observed_mode":"FM",
                    "mode_source":"receiver_RX","observed_frequency_hz":145500000,"frequency_source":"receiver_RX",
                    "raw_receiver_status":"RX VFA RF0145.50000 ST010.00 MD0F0 LM1231"}}),
            ],
        ],
        input_bytes: 0,
    };
    let view = project(
        snapshot,
        at,
        None,
        &Cancellation::default(),
        Some("deferred_acquisition_pressure"),
    )
    .unwrap();
    assert_eq!(view["frequency_hz"], 145500000);
    assert_eq!(view["sources"][2]["quality"], "measured");
    assert_eq!(view["classification"], "observed");
}
