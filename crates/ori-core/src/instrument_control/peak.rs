//! One retained receive-only check. Each new port owner has its own archive session.
//! Client disconnection cannot interrupt the return to the saved receive profiles.
use super::{AuthReceipt, Core, Target, http};
use crate::{
    admission::MutationGuard,
    error::{ApiError, ApiResult},
};
use axum::{http::StatusCode, response::Response};
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::time::{Instant, sleep};

#[derive(Default)]
pub(crate) struct Checks(Mutex<VecDeque<Value>>);

impl Checks {
    fn admit(&self, session: &str, hz: u64, original: Value) -> ApiResult<Value> {
        let mut jobs = self.0.lock().expect("peak checks");
        if jobs.iter().any(|j| j["state"] == "running") {
            return Err(ApiError::new(
                StatusCode::CONFLICT,
                "peak_check_busy",
                "Идёт проверка частоты",
            ));
        }
        if jobs.len() == 16 {
            jobs.pop_front();
        }
        let job = json!({"id":crate::new_id(),"session_id":session,"frequency_hz":hz,"state":"running",
                          "original":original,"sources":[],"errors":[],"changed":[]});
        jobs.push_back(job.clone());
        Ok(job)
    }
    pub(crate) fn get(&self, session: &str, id: &str) -> ApiResult<Value> {
        self.0
            .lock()
            .expect("peak checks")
            .iter()
            .find(|j| j["id"] == id && j["session_id"] == session)
            .cloned()
            .ok_or_else(|| ApiError::missing("peak_check_not_found"))
    }
    pub(crate) fn cancel(&self, session: &str, id: &str) -> ApiResult<Value> {
        let mut jobs = self.0.lock().expect("peak checks");
        let slot = jobs
            .iter_mut()
            .find(|j| j["id"] == id && j["session_id"] == session)
            .ok_or_else(|| ApiError::missing("peak_check_not_found"))?;
        if slot["state"] == "running" {
            slot["cancel_requested"] = json!(true);
        }
        Ok(slot.clone())
    }
    fn is_cancelled(&self, job: &Value) -> bool {
        self.0
            .lock()
            .expect("peak checks")
            .iter()
            .any(|j| j["id"] == job["id"] && j["cancel_requested"] == true)
    }
    fn publish(&self, job: &Value) {
        if let Some(slot) = self
            .0
            .lock()
            .expect("peak checks")
            .iter_mut()
            .find(|j| j["id"] == job["id"])
        {
            let cancelled = slot["cancel_requested"] == true;
            *slot = job.clone();
            if cancelled {
                slot["cancel_requested"] = json!(true);
                if slot["state"] != "running" {
                    slot["state"] = json!("cancelled");
                }
            }
        }
    }
}

pub(crate) async fn begin(
    core: Arc<Core>,
    session: &str,
    payload: Value,
    auth: AuthReceipt,
    admission: MutationGuard,
) -> ApiResult<Response> {
    let hz = payload["frequency_hz"]
        .as_u64()
        .filter(|hz| (15_000_000..=800_000_000).contains(hz) && hz.is_multiple_of(10_000))
        .ok_or_else(|| ApiError::invalid("Требуется частота общей сетки 10 кГц"))?;
    let parent = core.session(session).await?;
    if parent["metadata"]["duty_plan"] != "crosscheck"
        || parent["metadata"]["replay"] == true
        || parent["metadata"]["receive_only"] != true
    {
        return Err(ApiError::invalid(
            "Требуется физический сеанс кросс-проверки",
        ));
    }
    let at = payload["at"]
        .as_str()
        .ok_or_else(|| ApiError::invalid("Требуется время исходного измерения"))?;
    let evidence = crate::duty_evidence::read(
        &core,
        session,
        &std::collections::BTreeMap::from([
            ("frequency_hz".into(), hz.to_string()),
            ("at".into(), at.into()),
        ]),
    )
    .await?;
    if !evidence["sources"].as_array().is_some_and(|rows| {
        rows.iter().any(|r| {
            r["coverage"] == "measured" && r["simulated"] == false && r["quality"] != "unqualified"
        })
    }) {
        return Err(ApiError::invalid(
            "На выбранной частоте нет подтверждённого физического исходника",
        ));
    }
    auth.revalidate()?;
    let mut job = core.peak_checks.admit(session, hz, evidence)?;
    let initial = job.clone();
    core.manual_runtime.clone().spawn(async move {
        let _admission = admission;
        let result = perform(&core, &parent, hz, &auth, &mut job).await;
        if let Err(error) = result {
            issue(&mut job, "check", error);
        }
        job["state"] = json!(if job["errors"].as_array().is_some_and(Vec::is_empty) {
            "complete"
        } else {
            "partial"
        });
        core.peak_checks.publish(&job);
    });
    Ok(crate::http::envelope(StatusCode::ACCEPTED, initial))
}

fn issue(job: &mut Value, role: &str, err: ApiError) {
    job["errors"]
        .as_array_mut()
        .unwrap()
        .push(json!({"role":role,"code":err.code,"message":err.message}));
}

/// Monitoring uses an inclusive 10 kHz raster; scanraw uses (stop-start)/points.
/// Live restore may prove the session window with scanraw — accept same start and count.
fn wide_grid_restored(before: Option<&Value>, row: &Value, definition: &Value) -> bool {
    let Some(after) = row.get("frequencies_hz") else {
        return false;
    };
    if before == Some(after) {
        return true;
    }
    let start = definition["start_hz"].as_u64();
    let points = definition["points"].as_u64();
    let Some(freqs) = after.as_array() else {
        return false;
    };
    start == freqs.first().and_then(Value::as_u64)
        && points == Some(freqs.len() as u64)
}

struct Stream<'a> {
    core: &'a Arc<Core>,
    auth: &'a AuthReceipt,
    target: Target,
    definition: Value,
    borrowed: Option<crate::devices::RetainedWorkerHandle>,
}

impl<'a> Stream<'a> {
    async fn create(
        core: &'a Arc<Core>,
        auth: &'a AuthReceipt,
        parent: &Value,
        job: &Value,
        definition: &Value,
        settings: Value,
    ) -> ApiResult<Self> {
        auth.revalidate()?;
        let sid = crate::new_id();
        let stream_id = crate::new_id();
        let mut stream = definition.clone();
        stream["id"] = json!(stream_id);
        stream["settings"] = settings;
        let draft = crate::http::new_session(
            json!({"id":sid, "name":format!("Проверка пика · {} Гц",job["frequency_hz"]),
            "metadata":{"receive_only":true,"peak_check_id":job["id"],"parent_session_id":parent["id"]},
            "streams":[stream]}),
        )?;
        core.archive()?.create_session(draft).await?;
        core.transition(&sid, true).await?;
        Ok(Self {
            core,
            auth,
            target: Target {
                session_id: sid,
                stream_id,
            },
            definition: stream,
            borrowed: None,
        })
    }
    fn connected(
        core: &'a Arc<Core>,
        auth: &'a AuthReceipt,
        parent: &Value,
        stream: &Value,
        workers: &[crate::devices::WorkerStatus],
    ) -> ApiResult<Option<Self>> {
        let Some(status) = workers
            .iter()
            .find(|w| w.alive && stream["id"] == w.stream_id)
        else {
            return Ok(None);
        };
        let target = Target {
            session_id: parent["id"].as_str().unwrap_or_default().into(),
            stream_id: status.stream_id.clone(),
        };
        let grant = core
            .domain()?
            .guard
            .capture_instrument_control(
                &ori_guard::ControlTarget {
                    session_id: target.session_id.clone(),
                    stream_id: target.stream_id.clone(),
                },
                None,
            )
            .map_err(|_| http::api(super::ControlError::Denied))?;
        let manager = core
            .devices
            .as_ref()
            .ok_or_else(|| ApiError::unavailable("instrument_owner"))?;
        let owner = manager.capture_worker(
            &crate::devices::Target::new(&target.session_id, &target.stream_id),
            super::gate(auth.clone(), grant, status.worker_instance.clone()),
        )?;
        Ok(Some(Self {
            core,
            auth,
            target,
            definition: stream.clone(),
            borrowed: Some(owner),
        }))
    }
    async fn command(&self, op: &str, args: Value) -> ApiResult<()> {
        if let Some(owner) = &self.borrowed {
            owner.check()?;
            if op == "start" {
                return Ok(());
            }
            if op == "tune" {
                self.core
                    .devices
                    .as_ref()
                    .ok_or_else(|| ApiError::unavailable("instrument_owner"))?
                    .tune(
                        owner.target().clone(),
                        args["frequency_hz"]
                            .as_u64()
                            .ok_or_else(|| ApiError::invalid("frequency_hz"))?,
                        args["mode"].as_str().map(str::to_owned),
                        owner.execution_gate(),
                    )
                    .await?;
                return Ok(());
            }
            return Err(ApiError::invalid(
                "Команда недоступна для действующего исполнителя",
            ));
        }
        http::connect(self.core, &self.target, op, self.auth.clone(), args).await?;
        Ok(())
    }
    async fn close(&self) -> ApiResult<()> {
        if self.borrowed.is_none() {
            self.core.transition(&self.target.session_id, false).await?;
        }
        Ok(())
    }
    async fn original(&self, after: &str, hz: Option<u64>) -> ApiResult<Value> {
        let until = Instant::now() + Duration::from_secs(16);
        let archive = self.core.archive()?;
        let ar = self.definition["role"] == "receiver";
        loop {
            if let Some(owner) = &self.borrowed {
                owner.check()?;
            }
            let rows = if ar {
                archive
                    .list_observations(&self.target.session_id, Some(&self.target.stream_id), 8)
                    .await?
            } else {
                archive
                    .list_sweeps(&self.target.session_id, Some(&self.target.stream_id), 4)
                    .await?
            };
            for row in rows.iter().rev() {
                if row["interval"]["started_at"]
                    .as_str()
                    .is_none_or(|t| t < after)
                {
                    continue;
                }
                let qualified = if ar {
                    ori_archive::verified_receiver_readback(row)
                        && hz.is_none_or(|hz| row["frequency_hz"] == hz)
                } else if self.definition["settings"]["adapter"] == "rf-explorer-3g-serial" {
                    row["settings"]["settings_readback"] == true
                        && row["settings"]["simulated"] == false
                        && row["settings"]["adapter"] == "rf-explorer-3g-serial"
                } else {
                    crate::duty_evidence::prepared(&self.definition, row, false).is_some()
                };
                if qualified {
                    if let Some(owner) = &self.borrowed {
                        owner.check()?;
                    }
                    let mut sample = row.clone();
                    if !ar {
                        let mut sweeps = 0;
                        let mut flat = 0;
                        for candidate in &rows {
                            if candidate["interval"]["started_at"]
                                .as_str()
                                .is_none_or(|t| t < after)
                                || candidate["settings"] != row["settings"]
                                || candidate["frequencies_hz"] != row["frequencies_hz"]
                            {
                                continue;
                            }
                            if let Some(levels) =
                                candidate["levels"].as_array().filter(|v| !v.is_empty())
                            {
                                sweeps += 1;
                                if levels.iter().all(|x| x == &levels[0]) {
                                    flat += 1;
                                }
                            }
                        }
                        sample["peak_sample_counts"] = json!({"sweeps":sweeps,"flat":flat});
                    }
                    return Ok(sample);
                }
            }
            if Instant::now() >= until {
                return Err(ApiError::unavailable("fresh_instrument_original_missing"));
            }
            sleep(Duration::from_millis(180)).await;
        }
    }
}

fn source(job: &mut Value, role: &str, phase: &str, row: &Value) {
    let hz = job["frequency_hz"].as_u64().unwrap();
    let kind = if role == "ar" { "observation" } else { "sweep" };
    let mut record = json!({"role":role,"phase":phase,"session_id":row["session_id"],"stream_id":row["stream_id"],
        "source_id":row["id"],"kind":kind,"interval":row["interval"],"level_unit":row["level_unit"]});
    record["sample_counts"] = row["peak_sample_counts"].clone();
    if kind == "observation" {
        record["frequency_hz"] = row["frequency_hz"].clone();
        record["level"] = row["level"].clone();
    } else if let Some(i) = row["frequencies_hz"]
        .as_array()
        .and_then(|bins| bins.iter().position(|b| b == hz))
    {
        record["frequency_hz"] = json!(hz);
        record["level"] = row["levels"][i].clone();
        if let Some((delta, count, flat)) = row["levels"]
            .as_array()
            .and_then(|l| crate::duty_evidence::local_contrast(l, i))
        {
            record["local_excess_db"] = json!(delta);
            record["neighbor_bins"] = json!(count);
            record["flat_sweep"] = json!(flat);
        }
    }
    job["sources"].as_array_mut().unwrap().push(record);
}

async fn start_and_read(stream: &Stream<'_>, hz: Option<u64>) -> ApiResult<Value> {
    let start = crate::utc_now();
    stream.command("start", json!({})).await?;
    stream.original(&start, hz).await
}

async fn rf_profile(
    core: &Arc<Core>,
    auth: &AuthReceipt,
    parent: &Value,
    job: &Value,
    rf: &Value,
    restore: Option<&Value>,
) -> ApiResult<Value> {
    let mut settings = json!({"adapter":"rf-explorer-3g-serial","baud":500000,"period_s":0.1});
    if let Some(profile) = restore {
        settings["restore_profile"] = profile.clone();
    }
    let stream = Stream::create(core, auth, parent, job, rf, settings).await?;
    let result = start_and_read(&stream, None).await;
    stream.close().await?;
    let row = result?;
    let s = &row["settings"];
    if s["usb_identity"].as_str().is_none()
        || s["configuration_readback"].as_str().is_none()
        || !matches!(s["detector"].as_str(), Some("normal" | "max_hold"))
    {
        return Err(ApiError::invalid(
            "Нужны подтверждённые USB-порт, профиль C0 и детектор Normal или Max Hold",
        ));
    }
    Ok(
        json!({"configuration_readback":s["configuration_readback"],"usb_identity":s["usb_identity"]}),
    )
}

async fn narrow(stream: &Stream<'_>, hz: u64, job: &Value) -> ApiResult<Value> {
    let lo = hz.saturating_sub(50_000).clamp(15_000_000, 799_900_000);
    let params = if hz == 800_000_000 {
        json!({"operation":"acquire.zero","parameters":{"start_hz":hz,"points":100}})
    } else {
        json!({"operation":"acquire.raw","parameters":{"start_hz":lo,"stop_hz":lo+100_000,"points":100}})
    };
    let result = operation(stream, params, Some(job), &crate::new_id()).await?;
    let artifact = result
        .get("artifact")
        .cloned()
        .ok_or_else(|| ApiError::unavailable("missing_detail_artifact"))?;
    let id = artifact["id"]
        .as_str()
        .ok_or_else(|| ApiError::unavailable("missing_detail_artifact"))?;
    let item = stream
        .core
        .archive()?
        .get_artifact(&stream.target.session_id, &stream.target.stream_id, id)
        .await?
        .ok_or_else(|| ApiError::missing("peak_detail_not_found"))?;
    use sha2::{Digest, Sha256};
    if artifact["sha256"] != item.sha256
        || Sha256::digest(&item.payload)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
            != item.sha256
    {
        return Err(ApiError::invalid(
            "Контрольная сумма узкого свипа отличается",
        ));
    }
    let raw = crate::http::instrument_artifact_json(&item)?;
    let bins = raw["frequencies_hz"]
        .as_array()
        .filter(|bins| bins.len() == 100)
        .ok_or_else(|| ApiError::invalid("Нет сетки узкого свипа"))?;
    let i = bins
        .iter()
        .enumerate()
        .filter_map(|(i, b)| Some((i, b.as_u64()?.abs_diff(hz))))
        .min_by_key(|(_, d)| *d)
        .ok_or_else(|| ApiError::invalid("Нет измеренной частоты"))?
        .0;
    if raw["level_unit"] != "dBm" || raw["levels"].as_array().map(Vec::len) != Some(bins.len()) {
        return Err(ApiError::invalid(
            "Неизвестная шкала или неполный узкий свип",
        ));
    }
    Ok(
        json!({"session_id":stream.target.session_id,"stream_id":stream.target.stream_id,"artifact":artifact,
        "closest_hz":bins[i],"level":raw["levels"][i],"interval":{"started_at":raw["started_at"],"ended_at":raw["ended_at"]}}),
    )
}

async fn operation(
    stream: &Stream<'_>,
    params: Value,
    cancel_if: Option<&Value>,
    client: &str,
) -> ApiResult<Value> {
    let service = stream
        .core
        .instrument_control
        .get()
        .ok_or_else(|| ApiError::unavailable("instrument_unavailable"))?;
    let initial = service
        .submit_owned(
            &stream.target,
            &serde_json::to_vec(&params).expect("fixed raw parameters"),
            Some(client),
            stream.auth.clone(),
            None,
            stream
                .borrowed
                .as_ref()
                .map(|handle| handle.worker_instance()),
        )
        .await
        .map_err(http::api)?;
    let id = initial["operation_id"]
        .as_str()
        .ok_or_else(|| ApiError::unavailable("missing_operation_id"))?;
    let until = Instant::now() + Duration::from_secs(45);
    loop {
        let value = service
            .coordinator
            .get(&stream.target, id, Some(client))
            .map_err(http::api)?;
        match value["state"].as_str() {
            Some("succeeded") => return Ok(value["result"].clone()),
            Some("queued" | "running") => {}
            _ => return Err(ApiError::invalid(format!("tinySA: {}", value["error"]))),
        }
        if cancel_if.is_some_and(|job| stream.core.peak_checks.is_cancelled(job))
            || Instant::now() >= until
        {
            service
                .coordinator
                .cancel(&stream.target, id)
                .await
                .map_err(http::api)?;
            return Err(ApiError::unavailable("peak_detail_timeout"));
        }
        sleep(Duration::from_millis(150)).await;
    }
}

async fn perform(
    core: &Arc<Core>,
    parent: &Value,
    hz: u64,
    auth: &AuthReceipt,
    job: &mut Value,
) -> ApiResult<()> {
    let streams = parent["streams"]
        .as_array()
        .ok_or_else(|| ApiError::invalid("Нет списка приборов"))?;
    let device = |adapter: &str| {
        streams
            .iter()
            .find(|s| s["settings"]["adapter"] == adapter)
            .ok_or_else(|| ApiError::invalid("Нет профиля прибора"))
    };
    let rf = device("rf-explorer-3g-serial")?;
    let tiny = device("tinysa-serial")?;
    let ar = device("ardv1-serial")?;
    // Keep the archived tile when it already has the common 112-point geometry.
    let orig = tiny["settings"]["start_hz"]
        .as_u64()
        .zip(tiny["settings"]["stop_hz"].as_u64());
    let lo = orig
        .filter(|(l, h)| {
            h.checked_sub(*l) == Some(1_110_000)
                && (*l..=*h).contains(&hz)
                && (hz - l).is_multiple_of(10_000)
        })
        .map(|(l, _)| l)
        .unwrap_or_else(|| hz.saturating_sub(550_000).clamp(15_000_000, 798_890_000));
    let hi = lo + 1_110_000;
    let anchor = ar["settings"]["frequency_hz"]
        .as_u64()
        .ok_or_else(|| ApiError::invalid("Нет исходной частоты AR-DV1"))?;
    job["window_hz"] = json!([lo, hi]);
    if orig != Some((lo, hi)) {
        job["changed"] = json!(["window_position"]);
    }
    let mut ts = tiny["settings"].clone();
    for (k, v) in [("start_hz", lo), ("stop_hz", hi), ("points", 112)] {
        ts[k] = json!(v);
    }
    let mut ars = ar["settings"].clone();
    let a = ars
        .as_object_mut()
        .ok_or_else(|| ApiError::invalid("Неверный профиль AR-DV1"))?;
    a.remove("fast_scan");
    a.insert("period_s".into(), json!(0.15));
    a.insert("monitoring_rx_readback".into(), json!(true));
    if core.peak_checks.is_cancelled(job) {
        return Ok(());
    }
    let manager = core
        .devices
        .as_ref()
        .ok_or_else(|| ApiError::unavailable("instrument_owner"))?;
    let workers = manager
        .list(Some(parent["id"].as_str().unwrap_or_default()))
        .await?;
    // Capture all existing owners before creating temporary sessions. Never adopt a replacement.
    let active_tiny = Stream::connected(core, auth, parent, tiny, &workers)?;
    let active_ar = Stream::connected(core, auth, parent, ar, &workers)?;
    let active_rf = Stream::connected(core, auth, parent, rf, &workers)?;
    let t = match active_tiny {
        Some(t) => t,
        None => Stream::create(core, auth, parent, job, tiny, ts).await?,
    };
    let a = match if let Some(a) = active_ar {
        Ok(a)
    } else {
        Stream::create(core, auth, parent, job, ar, ars).await
    } {
        Ok(a) => a,
        Err(e) => {
            t.close().await?;
            return Err(e);
        }
    };
    let mut survey = None;
    let mut profile = None;
    if let Some(r) = active_rf {
        match start_and_read(&r, None).await {
            Ok(row) => source(job, "rf", "before", &row),
            Err(e) => issue(job, "rf", e),
        }
        survey = Some(r);
    } else {
        let saved = rf_profile(core, auth, parent, job, rf, None).await;
        match saved {
            Err(error) => issue(job, "rf", error),
            Ok(saved) => {
                let settings = json!({"adapter":"rf-explorer-3g-serial","baud":500000,"detector":"normal","period_s":0.1,
                "survey_step_hz":10000,"start_hz":lo,"stop_hz":hi,"expected_usb_identity":saved["usb_identity"]});
                match Stream::create(core, auth, parent, job, rf, settings).await {
                    Err(error) => issue(job, "rf", error),
                    Ok(r) => {
                        profile = Some(saved);
                        match start_and_read(&r, None).await {
                            Ok(row) => source(job, "rf", "before", &row),
                            Err(e) => issue(job, "rf", e),
                        }
                        survey = Some(r);
                    }
                }
            }
        }
    }
    let (tiny_before, ar_before) = tokio::join!(
        start_and_read(&t, None),
        start_and_read(&a, a.borrowed.is_none().then_some(anchor))
    );
    let grid_before = tiny_before
        .as_ref()
        .ok()
        .map(|row| row["frequencies_hz"].clone());
    let tready = match tiny_before {
        Ok(row) => {
            source(job, "tiny", "before", &row);
            true
        }
        Err(e) => {
            issue(job, "tiny", e);
            false
        }
    };
    let anchor = ar_before
        .as_ref()
        .ok()
        .and_then(|row| row["frequency_hz"].as_u64())
        .unwrap_or(anchor);
    let mode = ar_before
        .as_ref()
        .ok()
        .and_then(|row| row["mode"].as_str())
        .unwrap_or("FM")
        .to_owned();
    let mut return_receiver = false;
    match ar_before {
        Ok(row) if a.borrowed.is_some() && !ar["settings"]["fast_scan"].is_null() => {
            source(job, "ar", "before", &row);
            issue(
                job,
                "ar",
                ApiError::invalid(
                    "AR-DV1 выполняет активное сканирование. Удержание доступно после его завершения.",
                ),
            );
        }
        Ok(row) if core.peak_checks.is_cancelled(job) => source(job, "ar", "before", &row),
        Ok(row) => {
            source(job, "ar", "before", &row);
            let start = crate::utc_now();
            return_receiver = true;
            let held = async {
                a.command("tune", json!({"frequency_hz":hz,"mode":row["mode"]}))
                    .await?;
                a.original(&start, Some(hz)).await
            }
            .await;
            match held {
                Ok(row) => source(job, "ar", "held", &row),
                Err(e) => issue(job, "ar", e),
            }
        }
        Err(e) => issue(job, "ar", e),
    }
    core.peak_checks.publish(job);
    let during = crate::utc_now();
    if tready && !core.peak_checks.is_cancelled(job) {
        match narrow(&t, hz, job).await {
            Ok(artifact) => job["detail"] = artifact,
            Err(e) => issue(job, "tiny", e),
        }
    }
    if let Some(r) = &survey
        && !core.peak_checks.is_cancelled(job)
    {
        match r.original(&during, None).await {
            Ok(row) => {
                source(job, "rf", "during", &row);
                if r.borrowed.is_some() {
                    job["rf_continued"] = json!(true);
                }
            }
            Err(e) => issue(job, "rf", e),
        }
    }
    if return_receiver {
        match a.original(&during, Some(hz)).await {
            Ok(row) => source(job, "ar", "during", &row),
            Err(e) => issue(job, "ar", e),
        }
        let start = crate::utc_now();
        let result = async {
            a.command("tune", json!({"frequency_hz":anchor,"mode":mode}))
                .await?;
            a.original(&start, Some(anchor)).await
        }
        .await;
        match result {
            Ok(row) => {
                source(job, "ar", "returned", &row);
                job["receiver_restored"] = json!(true)
            }
            Err(e) => issue(job, "ar", e),
        }
    }
    if tready {
        let result = async {
            if t.borrowed.is_some() {
                // Re-assert the monitoring window, then prefer a fresh prepared
                // sweep. If the live poll is still recovering from narrow
                // scanraw, prove the session window with another scanraw
                // (axis differs from the 10 kHz monitoring raster).
                let s = &t.definition["settings"];
                let client = crate::new_id();
                operation(
                    &t,
                    json!({
                        "operation":"receive.configure",
                        "parameters":{
                            "start_hz":s["start_hz"],
                            "stop_hz":s["stop_hz"],
                            "points":s["points"],
                            "rbw_hz":s["rbw_hz"]
                        }
                    }),
                    None,
                    &client,
                )
                .await?;
                let after = crate::utc_now();
                match t.original(&after, None).await {
                    Ok(row) => Ok(row),
                    Err(_) => {
                        let restored = operation(
                            &t,
                            json!({
                                "operation":"acquire.raw",
                                "parameters":{
                                    "start_hz":s["start_hz"],
                                    "stop_hz":s["stop_hz"],
                                    "points":s["points"]
                                }
                            }),
                            None,
                            &client,
                        )
                        .await?;
                        let artifact = restored
                            .get("artifact")
                            .cloned()
                            .ok_or_else(|| ApiError::unavailable("missing_restore_artifact"))?;
                        let id = artifact["id"]
                            .as_str()
                            .ok_or_else(|| ApiError::unavailable("missing_restore_artifact"))?;
                        let item = t
                            .core
                            .archive()?
                            .get_artifact(&t.target.session_id, &t.target.stream_id, id)
                            .await?
                            .ok_or_else(|| ApiError::missing("peak_restore_not_found"))?;
                        let raw = crate::http::instrument_artifact_json(&item)?;
                        Ok(json!({
                            "session_id": t.target.session_id,
                            "stream_id": t.target.stream_id,
                            "id": id,
                            "frequencies_hz": raw["frequencies_hz"],
                            "levels": raw["levels"],
                            "level_unit": raw["level_unit"],
                            "interval": {
                                "started_at": raw["started_at"],
                                "ended_at": raw["ended_at"]
                            },
                            "settings": raw.get("settings").cloned().unwrap_or(Value::Null),
                            "peak_restore": "scanraw_window"
                        }))
                    }
                }
            } else {
                t.command("stop", json!({"mode":"graceful"})).await?;
                start_and_read(&t, None).await
            }
        }
        .await;
        match result {
            Ok(row)
                if !wide_grid_restored(grid_before.as_ref(), &row, &t.definition["settings"]) =>
            {
                issue(
                    job,
                    "tiny",
                    ApiError::invalid("После возврата изменилась сетка tinySA"),
                )
            }
            Ok(row) => {
                source(job, "tiny", "returned", &row);
                job["wide_restored"] = json!(true)
            }
            Err(e) => issue(job, "tiny", e),
        }
    }
    for stream in [Some(&a), Some(&t), survey.as_ref()].into_iter().flatten() {
        if let Err(e) = stream.close().await {
            issue(job, "cleanup", e);
        }
    }
    let mut timing = Vec::new();
    if job["detail"]["closest_hz"] == hz {
        timing.push(json!({"coverage":"measured","interval":job["detail"]["interval"]}));
    }
    if let Some(rows) = job["sources"].as_array() {
        for row in rows
            .iter()
            .filter(|r| r["phase"] == "during" && r["frequency_hz"] == hz)
        {
            timing.push(json!({"coverage":"measured","interval":row["interval"]}));
        }
    }
    job["acquisition_timing"] = crate::duty_evidence::acquisition_timing(&timing);
    if let Some(saved) = profile {
        match rf_profile(core, auth, parent, job, rf, Some(&saved)).await {
            Ok(actual) if actual == saved => job["rf_restored"] = json!(true),
            Ok(_) => issue(
                job,
                "rf",
                ApiError::invalid("Профиль RF Explorer отличается после возврата"),
            ),
            Err(e) => issue(job, "rf", e),
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn checks_are_bounded_and_bound_to_the_original_session() {
        let history = Checks::default();
        let original = json!({"frequency_hz": 32_170_000, "sources": []});
        let mut first = history.admit("a", 32_170_000, original.clone()).unwrap();
        assert!(history.admit("a", 102_000_000, json!({})).is_err());
        let id = first["id"].as_str().unwrap().to_owned();
        assert_eq!(history.get("a", &id).unwrap()["original"], original);
        assert!(history.get("other", &id).is_err());
        assert!(history.cancel("other", &id).is_err());
        history.cancel("a", &id).unwrap();
        history.publish(&first);
        assert!(history.is_cancelled(&first));
        first["state"] = json!("partial");
        history.publish(&first);
        assert_eq!(history.get("a", &id).unwrap()["state"], "cancelled");
        for _ in 0..16 {
            let mut job = history.admit("a", 102_000_000, json!({})).unwrap();
            job["state"] = json!("complete");
            history.publish(&job);
        }
        assert!(history.get("a", &id).is_err());
    }
    #[test]
    fn local_contrast_excludes_the_target_and_marks_flat_and_missing_sweeps() {
        let values = json!([-80, -70, -40, -75, -65]);
        let values = values.as_array().unwrap();
        assert_eq!(
            crate::duty_evidence::local_contrast(values, 2),
            Some((32.5, 4, false))
        );
        assert_eq!(
            crate::duty_evidence::local_contrast(&[json!(-80), json!(-80)], 0),
            Some((0., 1, true))
        );
        assert_eq!(crate::duty_evidence::local_contrast(&[json!(-80)], 0), None);
    }
}
