//! Retrospective room surveys. All thresholds are review hints on archived
//! samples. No acquisition or Guard state is changed by a comparison.
use crate::{
    Core,
    duty_evidence::{CancelOnDrop, prepared},
    error::{ApiError, ApiResult},
};
use ori_archive::DutySnapshot;
use ori_monitoring::{Baseline, Detector, Parameters, Sweep, build_baseline, fingerprint};
use ori_runtime::worker::Cancellation;
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::Arc,
};

pub(super) fn validate_profile(metadata: &Value) -> ApiResult<()> {
    let Some(profile) = metadata.get("room_visit") else {
        return Ok(());
    };
    if metadata["duty_plan"].is_null()
        || !["site", "room", "receive_path"].iter().all(|k| {
            profile[k].as_str().is_some_and(|s| {
                !s.trim().is_empty()
                    && s == s.trim()
                    && s.len() <= 200
                    && !s.chars().any(char::is_control)
            })
        })
    {
        return Err(ApiError::invalid(
            "Room visits require a duty plan, site, room and receive path",
        ));
    }
    Ok(())
}

pub(super) async fn read(
    core: &Arc<Core>,
    id: &str,
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    let reference = query
        .get("reference")
        .filter(|v| query.len() == 1 && !v.is_empty() && v.as_str() != id)
        .ok_or_else(|| ApiError::invalid("Choose two distinct room visits"))?
        .clone();
    let background = core
        .background
        .as_ref()
        .ok_or_else(|| ApiError::unavailable("analysis_unavailable"))?
        .clone();
    let cancel = Cancellation::default();
    let _waiter = CancelOnDrop(cancel.clone());
    let guard = background
        .qos
        .register(cancel.clone())
        .map_err(|_| ApiError::unavailable("acquisition_pressure"))?;
    let permit = core
        .research_pool
        .try_reserve()
        .map_err(|_| ApiError::unavailable("analysis_busy"))?;
    let archive = core.archive()?.clone();
    let current = id.to_owned();
    tokio::spawn(async move {
        let visits = archive.room_visits(reference, current).await?;
        background
            .qos
            .account(visits.iter().map(|v| v.input_bytes as u64).sum(), &cancel)
            .await
            .map_err(|_| ApiError::unavailable("acquisition_pressure"))?;
        tokio::task::spawn_blocking(move || {
            let _held = (guard, permit);
            compare(visits, &cancel)
        })
        .await
        .map_err(|_| ApiError::unavailable("analysis_unavailable"))?
    })
    .await
    .map_err(|_| ApiError::unavailable("analysis_unavailable"))?
}

#[derive(Serialize)]
struct Episode {
    frequency_hz: u64,
    started_at: String,
    ended_at: String,
    first_source: String,
    peak_source: String,
    reference_source: String,
    peak_dbm: f64,
    reference_p95_dbm: f64,
    delta_db: f64,
    observations: usize,
    hits: Vec<(String, Vec<&'static str>)>,
    methods: BTreeSet<&'static str>,
}
struct Column {
    active: Option<usize>,
    consecutive: usize,
    last_hit: Option<(i64, usize)>,
}
const MAX_EPISODES: usize = 2048;
const GAP_US: i64 = 30_000_000;

fn analyze_grid(
    base: &Baseline,
    refs: &[Sweep],
    frames: &[Sweep],
    cancel: &Cancellation,
    hits_left: &mut usize,
    episodes_left: &mut usize,
) -> ApiResult<Vec<Episode>> {
    let mut detector = Detector::new(base.clone(), Parameters::default(), None)
        .map_err(|_| ApiError::invalid("Invalid baseline"))?;
    let mut columns: Vec<_> = base
        .frequencies_hz
        .iter()
        .map(|_| Column {
            active: None,
            consecutive: 0,
            last_hit: None,
        })
        .collect();
    let reference_ids: Vec<_> = base
        .p95_dbm
        .iter()
        .enumerate()
        .map(|(i, level)| {
            &refs
                .iter()
                .find(|s| s.levels[i] == *level)
                .expect("p95 selects an original")
                .id
        })
        .collect();
    let mut episodes = Vec::<Episode>::new();
    let mut previous = None;
    let mut standard = vec![false; columns.len()];
    const M_PERSIST: u8 = 1;
    const M_REPEAT: u8 = 2;
    const M_ROBUST: u8 = 4;
    for (index, frame) in frames.iter().enumerate() {
        if cancel.is_cancelled() {
            return Err(ApiError::unavailable("acquisition_pressure"));
        }
        let step = detector
            .step(frame, &[])
            .map_err(|_| ApiError::invalid("Incompatible recorded sweep"))?;
        standard.fill(false);
        for region in step.regions {
            standard[region.first_bin..=region.last_bin].fill(true);
        }
        let at = frame.interval.started_at.unix_micros();
        let reset_gap = previous.is_some_and(|end| at - end > GAP_US);
        let mut ended_text: Option<String> = None;
        for (bin, col) in columns.iter_mut().enumerate() {
            if reset_gap {
                col.active = None;
                col.consecutive = 0;
                col.last_hit = None;
            }
            let delta = frame.levels[bin] - base.p95_dbm[bin];
            let above = delta >= (3. * base.mad_db[bin]).max(3.);
            let repeat = above
                && col
                    .last_hit
                    .is_some_and(|(t, i)| i + 1 < index && at - t <= GAP_US);
            col.consecutive = if above { col.consecutive + 1 } else { 0 };
            let mut mask = 0u8;
            if col.consecutive >= 3 {
                mask |= M_PERSIST;
            }
            if repeat {
                mask |= M_REPEAT;
            }
            if standard[bin] {
                mask |= M_ROBUST;
            }
            if mask != 0 {
                *hits_left = hits_left
                    .checked_sub(1)
                    .ok_or_else(|| ApiError::invalid("Room visit exceeds evidence budget"))?;
                let fresh = col
                    .active
                    .filter(|_| col.last_hit.is_some_and(|(t, _)| at - t <= GAP_US));
                let pos = if let Some(pos) = fresh {
                    pos
                } else {
                    *episodes_left = episodes_left
                        .checked_sub(1)
                        .ok_or_else(|| ApiError::invalid("Room visit exceeds episode budget"))?;
                    episodes.push(Episode {
                        frequency_hz: base.frequencies_hz[bin],
                        started_at: frame.interval.started_at.to_string(),
                        ended_at: String::new(),
                        first_source: frame.id.clone(),
                        peak_source: frame.id.clone(),
                        reference_source: reference_ids[bin].clone(),
                        peak_dbm: frame.levels[bin],
                        reference_p95_dbm: base.p95_dbm[bin],
                        delta_db: delta,
                        observations: 0,
                        hits: Vec::new(),
                        methods: BTreeSet::new(),
                    });
                    episodes.len() - 1
                };
                let mut hit_methods = Vec::with_capacity(3);
                if mask & M_PERSIST != 0 {
                    hit_methods.push("persistent-shadow");
                }
                if mask & M_REPEAT != 0 {
                    hit_methods.push("repeated-shadow");
                }
                if mask & M_ROBUST != 0 {
                    hit_methods.push("robust-city-v1");
                }
                let episode = &mut episodes[pos];
                episode.methods.extend(hit_methods.iter().copied());
                episode.hits.push((frame.id.clone(), hit_methods));
                episode.ended_at = ended_text
                    .get_or_insert_with(|| frame.interval.ended_at.to_string())
                    .clone();
                episode.observations += 1;
                if delta > episode.delta_db {
                    episode.delta_db = delta;
                    episode.peak_dbm = frame.levels[bin];
                    episode.peak_source = frame.id.clone();
                }
                col.active = Some(pos);
            }
            if above || standard[bin] {
                col.last_hit = Some((at, index));
            }
        }
        previous = Some(frame.interval.ended_at.unix_micros());
    }
    Ok(episodes)
}

fn groups(stream: &Value, rows: &[Value], replay: bool) -> (BTreeMap<String, Vec<Sweep>>, usize) {
    let mut out = BTreeMap::<String, Vec<Sweep>>::new();
    let mut rejected = 0;
    for raw in rows {
        if let Some(s) = prepared(stream, raw, replay)
            && let Ok(key) = fingerprint(&s)
        {
            out.entry(key).or_default().push(s);
        } else {
            rejected += 1;
        }
    }
    (out, rejected)
}

fn overlapping(frames: &[Sweep]) -> bool {
    frames.windows(2).any(|pair| {
        pair[0].interval.ended_at > pair[1].interval.started_at
            || pair[0].interval.started_at == pair[1].interval.started_at
    })
}

fn stamp(row: &Value, key: &str) -> Option<i64> {
    chrono::DateTime::parse_from_rfc3339(row["interval"][key].as_str()?)
        .ok()
        .map(|t| t.timestamp_micros())
}

fn coverage(rows: &[Value]) -> Value {
    let mut gaps = Vec::new();
    let mut previous: Option<&Value> = None;
    for row in rows {
        if let Some(prev) = previous
            && let Some((end, start)) = stamp(prev, "ended_at").zip(stamp(row, "started_at"))
            && start - end > GAP_US
        {
            gaps.push(
                json!({"after":prev["id"],"before":row["id"],"seconds":(start-end) as f64/1e6}),
            );
        }
        if previous.is_none_or(|p| stamp(row, "ended_at") > stamp(p, "ended_at")) {
            previous = Some(row);
        }
    }
    json!({"first":rows.first().map(|r|&r["interval"]["started_at"]),"last":previous.map(|r|&r["interval"]["ended_at"]),"gaps_over_30s":gaps})
}

fn compare([reference, current]: [DutySnapshot; 2], cancel: &Cancellation) -> ApiResult<Value> {
    let profile = &current.session["metadata"]["room_visit"];
    for visit in [&reference, &current] {
        validate_profile(&visit.session["metadata"])?;
    }
    for key in ["site", "room"] {
        if reference.session["metadata"]["room_visit"][key] != profile[key] {
            return Err(ApiError::invalid("Choose visits to the same room and site"));
        }
    }
    let replay = current.session["metadata"]["replay"] == true;
    if replay != (reference.session["metadata"]["replay"] == true) {
        return Err(ApiError::invalid(
            "Replay and physical visits cannot be compared",
        ));
    }
    let mut results = Vec::new();
    let mut hits_left = 16_384;
    let mut episodes_left = MAX_EPISODES;
    let streams = |v: &DutySnapshot| {
        v.session["streams"]
            .as_array()
            .expect("archive validated streams")
            .clone()
    };
    let refs = streams(&reference);
    for (stream, current_rows) in streams(&current).iter().zip(&current.records) {
        let adapter = &stream["settings"]["adapter"];
        let Some((i, rstream)) = refs
            .iter()
            .enumerate()
            .find(|(_, r)| r["settings"]["adapter"] == *adapter)
        else {
            continue;
        };
        let ref_rows = &reference.records[i];
        let mut result = json!({"device":stream["device"],"level_unit":stream["level_unit"],"current_stream":stream["id"],
            "reference_stream":rstream["id"],"current_count":current_rows.len(),"reference_count":ref_rows.len(),"coverage":coverage(current_rows),"reference_coverage":coverage(ref_rows),"grids":[]});
        if profile["receive_path"] != reference.session["metadata"]["room_visit"]["receive_path"] {
            result["quality"] = json!("receive_path_changed");
        } else if current_rows.is_empty() || ref_rows.is_empty() {
            result["quality"] = json!("missing_observations");
        } else if stream["role"] == "receiver" {
            result["quality"] = json!("receiver_context");
        } else {
            let (reference_grids, ref_rejected) = groups(rstream, ref_rows, replay);
            let (current_grids, rejected) = groups(stream, current_rows, replay);
            result["excluded_current"] = json!(rejected);
            result["excluded_reference"] = json!(ref_rejected);
            let mut grids = Vec::new();
            for (signature, frames) in current_grids {
                let mut grid = json!({"fingerprint":signature,"current_count":frames.len(),"first_hz":frames[0].frequencies_hz.first(),"last_hz":frames[0].frequencies_hz.last(),"episodes":[]});
                grid["current_source_ids"] =
                    json!(frames.iter().map(|s| &s.id).collect::<Vec<_>>());
                if let Some(rs) = reference_grids.get(&signature) {
                    grid["reference_source_ids"] =
                        json!(rs.iter().map(|s| &s.id).collect::<Vec<_>>());
                    grid["reference_count"] = json!(rs.len());
                    if overlapping(rs) || overlapping(&frames) {
                        grid["quality"] = json!("overlapping_observations");
                    } else if rs.last().expect("nonempty").interval.ended_at.unix_micros()
                        >= frames[0].interval.started_at.unix_micros()
                    {
                        grid["quality"] = json!("reference_not_earlier");
                    } else if let Ok(base) = build_baseline(rs) {
                        grid["quality"] = json!("comparable");
                        grid["episodes"] = json!(analyze_grid(
                            &base,
                            rs,
                            &frames,
                            cancel,
                            &mut hits_left,
                            &mut episodes_left
                        )?);
                        let last = frames.last().expect("nonempty");
                        grid["trace"] = json!({"frequency_hz":base.frequencies_hz,"reference_p95_dbm":base.p95_dbm,"current_dbm":last.levels,"current_source":last.id});
                    } else {
                        grid["quality"] = json!("insufficient_baseline");
                    }
                } else {
                    grid["quality"] = json!("grid_or_settings_changed");
                }
                grids.push(grid);
            }
            for (signature, rs) in &reference_grids {
                if !grids.iter().any(|g| g["fingerprint"] == *signature) {
                    grids.push(json!({"fingerprint":signature,"quality":"missing_current_grid","first_hz":rs[0].frequencies_hz.first(),"last_hz":rs[0].frequencies_hz.last(),"reference_count":rs.len(),"current_count":0,"episodes":[]}));
                }
            }
            result["quality"] = json!(if grids.is_empty() {
                "no_qualified_sweeps"
            } else {
                "see_grids"
            });
            result["grids"] = json!(grids);
        }
        results.push(result);
    }
    // Corroborate only a measured bin near the episode peak. A single-source
    // finding remains visible even if the independent receiver missed it.
    let mut times = BTreeMap::new();
    let mut receiver = BTreeMap::new();
    for (stream, rows) in current.session["streams"]
        .as_array()
        .expect("streams")
        .iter()
        .zip(&current.records)
    {
        for raw in rows {
            let Some(end) = stamp(raw, "ended_at") else {
                continue;
            };
            if stream["role"] == "receiver" {
                if let Some(hz) = raw["frequency_hz"].as_u64()
                    && raw["level_unit"] == "s_meter_count"
                    && raw["level"]
                        .as_f64()
                        .is_some_and(|v| v >= 0. && v.fract() == 0.)
                    && (ori_archive::verified_receiver_readback(raw)
                        || (replay
                            && raw["metadata"]["simulated"] == true
                            && raw["metadata"]["observed_frequency_hz"] == hz))
                {
                    receiver.insert((hz, end), raw);
                }
            } else if let Some(id) = raw["id"].as_str() {
                times.insert(id, end);
            }
        }
    }
    // Index observed positive samples by independent stream and frequency.
    // Preserve method labels so reviewers can distinguish experimental matches.
    let mut by_stream = BTreeMap::<String, BTreeMap<(u64, i64), (&str, Value)>>::new();
    for result in &results {
        let index = by_stream
            .entry(
                result["current_stream"]
                    .as_str()
                    .expect("stream")
                    .to_owned(),
            )
            .or_default();
        for grid in result["grids"].as_array().expect("grids") {
            for episode in grid["episodes"].as_array().expect("episodes") {
                let hz = episode["frequency_hz"].as_u64().expect("frequency");
                for hit in episode["hits"].as_array().expect("hits") {
                    let id = hit[0].as_str().expect("source");
                    let (raw_id, at) = times.get_key_value(id).expect("original");
                    index.insert((hz, *at), (*raw_id, hit[1].clone()));
                }
            }
        }
    }
    for result in &mut results {
        let own = result["current_stream"]
            .as_str()
            .expect("stream")
            .to_owned();
        for grid in result["grids"].as_array_mut().expect("array") {
            for episode in grid["episodes"].as_array_mut().expect("array") {
                let at = times[episode["peak_source"].as_str().expect("peak source")];
                let hz = episode["frequency_hz"].as_u64().expect("frequency");
                let nearby = (hz, at - 2_000_000)..=(hz, at + 2_000_000);
                let second = by_stream
                    .iter()
                    .filter(|(id, _)| **id != own)
                    .flat_map(|(stream, index)| {
                        index
                            .range(nearby.clone())
                            .map(move |((_, end), (id, methods))| {
                                (end.abs_diff(at), stream, id, methods)
                            })
                    })
                    .min_by_key(|row| row.0);
                episode["second_analyzer"] = second.map(|(offset, stream, id, methods)|
                    json!({"id":id,"stream_id":stream,"methods":methods,"offset_us":offset})).unwrap_or(Value::Null);
                let rx = receiver
                    .range((hz, at - 2_000_000)..=(hz, at + 2_000_000))
                    .min_by_key(|((_, end), _)| end.abs_diff(at));
                episode["receiver_observation"]=rx.map(|(_,r)|json!({"id":r["id"],"stream_id":r["stream_id"],"level":r["level"],"unit":r["level_unit"]})).unwrap_or(Value::Null);
            }
        }
    }
    let pack = |v: DutySnapshot| json!({"id":v.session["id"],"name":v.session["name"],"profile":v.session["metadata"]["room_visit"],"streams":v.session["streams"],"originals":v.records});
    let report = json!({"schema_version":1,"method_version":"room-survey-v1","replay":replay,"reference":pack(reference),"current":pack(current),"streams":results,"rf_exposure_seconds":null});
    // Leave room for the response envelope in clients with an 8 MiB limit.
    ori_archive::check_response_size(&report, 8 * 1024 * 1024 - 1024)?;
    Ok(report)
}
