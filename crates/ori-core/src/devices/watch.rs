//! Core-owned multi-band spectrum watch. Detection runs only after the original
//! sweep is committed; unknown means new relative to the learned baseline.
use ori_contracts::{JSONObject, Sweep};
use ori_monitoring::{AllowedSignal, Detector, Parameters, Region, build_baseline, fingerprint};
use serde_json::{Value, json};
use std::collections::BTreeMap;

const RBW: [u64; 9] = [
    200, 1000, 3000, 10000, 30000, 100000, 300000, 600000, 850000,
];

#[derive(Clone, Debug)]
pub(super) struct WatchPlan {
    pub bands: Vec<WatchBand>,
    pub margin_db: f64,
    pub impulse_db: f64,
    pub confirmations: usize,
    pub window_sweeps: usize,
    pub baseline_sweeps: usize,
    pub baseline_seconds: f64,
    pub allowed: Vec<AllowedBand>,
}

#[derive(Clone, Debug)]
pub(super) struct WatchBand {
    pub name: String,
    pub start_hz: u64,
    pub stop_hz: u64,
    pub rbw_hz: u64,
    pub points: u32,
}

#[derive(Clone, Debug)]
pub(super) struct AllowedBand {
    pub start_hz: u64,
    pub end_hz: u64,
}

struct BandState {
    samples: Vec<Sweep>,
    detector: Option<Detector>,
    active: BTreeMap<String, Value>,
    count: u64,
    last_at: Option<String>,
    last_id: Option<String>,
}

pub(super) struct SpectrumWatch {
    pub id: String,
    pub plan: WatchPlan,
    bands: Vec<BandState>,
    events_opened: u64,
    completed: u64,
    recent: Vec<Value>,
}

pub(super) fn validate_plan(value: &Value, ultra: bool) -> Result<WatchPlan, String> {
    let object = value
        .as_object()
        .ok_or_else(|| "Неизвестное поле плана наблюдения".to_string())?;
    let allowed_keys = [
        "margin_db",
        "impulse_db",
        "confirmations",
        "window_sweeps",
        "baseline_sweeps",
        "baseline_seconds",
        "allowed",
        "bands",
    ];
    if object
        .keys()
        .any(|key| !allowed_keys.contains(&key.as_str()))
    {
        return Err("Неизвестное поле плана наблюдения".into());
    }
    let bands = object
        .get("bands")
        .and_then(Value::as_array)
        .ok_or_else(|| "Нужны 1–8 полос".to_string())?;
    if !(1..=8).contains(&bands.len()) {
        return Err("Нужны 1–8 полос".into());
    }
    let limit = if ultra { 6_000_000_000 } else { 800_000_000 };
    let mut parsed_bands = Vec::with_capacity(bands.len());
    for band in bands {
        let band = band
            .as_object()
            .ok_or_else(|| "Полоса: name/start_hz/stop_hz/rbw_hz/points".to_string())?;
        let keys = ["name", "start_hz", "stop_hz", "rbw_hz", "points"];
        if band.len() != 5 || keys.iter().any(|key| !band.contains_key(*key)) {
            return Err("Полоса: name/start_hz/stop_hz/rbw_hz/points".into());
        }
        let name = band["name"]
            .as_str()
            .ok_or_else(|| "Имя полосы: 1–80 символов".to_string())?;
        if !(1..=80).contains(&name.trim().chars().count()) {
            return Err("Имя полосы: 1–80 символов".into());
        }
        let start_hz = integer_hz(&band["start_hz"], 100_000, limit, "start_hz")?;
        let stop_hz = integer_hz(&band["stop_hz"], 100_000, limit, "stop_hz")?;
        if start_hz >= stop_hz {
            return Err("Начало полосы должно быть ниже конца".into());
        }
        let points = integer_hz(&band["points"], 2, 450, "points")? as u32;
        if stop_hz - start_hz < u64::from(points - 1) {
            return Err("Полоса уже, чем число точек развёртки".into());
        }
        let rbw_hz = band["rbw_hz"]
            .as_u64()
            .filter(|value| RBW.contains(value))
            .ok_or_else(|| "Для воспроизводимого фона нужен фиксированный RBW".to_string())?;
        parsed_bands.push(WatchBand {
            name: name.to_owned(),
            start_hz,
            stop_hz,
            rbw_hz,
            points,
        });
    }
    let margin_db = number(object.get("margin_db"), 6.0, 1.0, 60.0, "margin_db")?;
    let impulse_db = number(object.get("impulse_db"), 12.0, 1.0, 100.0, "impulse_db")?;
    let confirmations = integer(object.get("confirmations"), 3, 1, 20, "confirmations")? as usize;
    let window_sweeps = integer(object.get("window_sweeps"), 5, 1, 20, "window_sweeps")? as usize;
    let baseline_sweeps = integer(
        object.get("baseline_sweeps"),
        20,
        20,
        256,
        "baseline_sweeps",
    )? as usize;
    let baseline_seconds = number(
        object.get("baseline_seconds"),
        60.0,
        60.0,
        3600.0,
        "baseline_seconds",
    )?;
    if confirmations > window_sweeps || impulse_db < margin_db {
        return Err("Подтверждения превышают окно или импульсный порог ниже обычного".into());
    }
    let allowed_value = object.get("allowed").cloned().unwrap_or_else(|| json!([]));
    let allowed_list = allowed_value
        .as_array()
        .ok_or_else(|| "До 128 известных полос".to_string())?;
    if allowed_list.len() > 128 {
        return Err("До 128 известных полос".into());
    }
    let mut allowed = Vec::with_capacity(allowed_list.len());
    for rule in allowed_list {
        let rule = rule
            .as_object()
            .ok_or_else(|| "Известная полоса: start_hz/end_hz".to_string())?;
        if rule.len() != 2 || !rule.contains_key("start_hz") || !rule.contains_key("end_hz") {
            return Err("Известная полоса: start_hz/end_hz".into());
        }
        let start_hz = integer_hz(&rule["start_hz"], 100_000, 6_000_000_000, "known start")?;
        let end_hz = integer_hz(&rule["end_hz"], start_hz, 6_000_000_000, "known end")?;
        allowed.push(AllowedBand { start_hz, end_hz });
    }
    Ok(WatchPlan {
        bands: parsed_bands,
        margin_db,
        impulse_db,
        confirmations,
        window_sweeps,
        baseline_sweeps,
        baseline_seconds,
        allowed,
    })
}

impl WatchPlan {
    pub fn to_json(&self) -> Value {
        json!({
            "bands": self.bands.iter().map(|band| json!({
                "name": band.name,
                "start_hz": band.start_hz,
                "stop_hz": band.stop_hz,
                "rbw_hz": band.rbw_hz,
                "points": band.points,
            })).collect::<Vec<_>>(),
            "margin_db": self.margin_db,
            "impulse_db": self.impulse_db,
            "confirmations": self.confirmations,
            "window_sweeps": self.window_sweeps,
            "baseline_sweeps": self.baseline_sweeps,
            "baseline_seconds": self.baseline_seconds,
            "allowed": self.allowed.iter().map(|rule| json!({
                "start_hz": rule.start_hz,
                "end_hz": rule.end_hz,
            })).collect::<Vec<_>>(),
        })
    }
}

impl SpectrumWatch {
    pub fn new(plan: WatchPlan) -> Self {
        let bands = plan
            .bands
            .iter()
            .map(|_| BandState {
                samples: Vec::new(),
                detector: None,
                active: BTreeMap::new(),
                count: 0,
                last_at: None,
                last_id: None,
            })
            .collect();
        Self {
            id: crate::new_id(),
            plan,
            bands,
            events_opened: 0,
            completed: 0,
            recent: Vec::new(),
        }
    }
    pub fn next_band_index(&self) -> usize {
        (self.completed as usize) % self.plan.bands.len()
    }
    pub fn status(&self) -> Value {
        json!({
            "run_id": self.id,
            "events_opened": self.events_opened,
            "completed_sweeps": self.completed,
            "interpretation": "new_relative_to_baseline_not_identification",
            "bands": self.plan.bands.iter().zip(&self.bands).map(|(plan, band)| json!({
                "name": plan.name,
                "state": if band.detector.is_some() { "watching" } else { "learning" },
                "sweeps": band.count,
                "last_at": band.last_at,
                "active_events": band.active.len(),
                "baseline_samples": band.samples.len(),
                "minimum_sweeps": self.plan.baseline_sweeps,
                "minimum_seconds": self.plan.baseline_seconds,
            })).collect::<Vec<_>>(),
            "recent_events": self.recent,
        })
    }
    pub fn learning(&self, index: usize) -> bool {
        self.bands[index].detector.is_none()
    }
    pub fn baseline_json(&self, index: usize) -> Option<Value> {
        let detector = self.bands[index].detector.as_ref()?;
        Some(json!({
            "schema_version": 1,
            "run_id": self.id,
            "band_index": index,
            "plan": self.plan.to_json(),
            "baseline": detector.baseline(),
        }))
    }
    pub fn observe(&mut self, sweep: &Sweep, index: usize) -> Result<Vec<Value>, String> {
        if self.bands[index].last_id.as_deref() == Some(sweep.id.as_str()) {
            return Ok(Vec::new());
        }
        let current = fingerprint(sweep).map_err(|error| error.to_string())?;
        if let Some(first) = self.bands[index].samples.first() {
            let original = fingerprint(first).map_err(|error| error.to_string())?;
            if current != original {
                return Err(
                    "Настройки изменились: остановите наблюдение и соберите новый фон".into(),
                );
            }
        }
        let last_at = format_time(sweep.interval.ended_at.as_str());
        {
            let band = &mut self.bands[index];
            band.last_id = Some(sweep.id.clone());
            band.last_at = Some(last_at.clone());
            band.count += 1;
        }
        self.completed += 1;
        if self.bands[index].detector.is_none() {
            let band = &mut self.bands[index];
            band.samples.push(sweep.clone());
            if band.samples.len() > 256 {
                band.samples.remove(1);
            }
            let elapsed = seconds_between(
                band.samples[0].interval.started_at.as_str(),
                sweep.interval.ended_at.as_str(),
            )?;
            if band.samples.len() >= self.plan.baseline_sweeps
                && elapsed >= self.plan.baseline_seconds
            {
                let baseline = build_baseline(&band.samples).map_err(|error| error.to_string())?;
                let detector = Detector::new(
                    baseline.clone(),
                    Parameters {
                        margin_db: self.plan.margin_db,
                        impulse_db: self.plan.impulse_db,
                        hysteresis_db: 3.0,
                        confirmations: self.plan.confirmations,
                        window_sweeps: self.plan.window_sweeps,
                        extra: JSONObject::new(),
                    },
                    Some(json!({
                        "window": [],
                        "offsets": vec![0.0; baseline.frequencies_hz.len()],
                        "active": [],
                        "last_started_at": format_time(sweep.interval.started_at.as_str()),
                    })),
                )
                .map_err(|error| error.to_string())?;
                band.detector = Some(detector);
            }
            return Ok(Vec::new());
        }
        let rules: Vec<AllowedSignal> = self
            .plan
            .allowed
            .iter()
            .enumerate()
            .map(|(index, rule)| AllowedSignal {
                id: index.to_string(),
                start_hz: rule.start_hz,
                end_hz: rule.end_hz,
                watch_changes: false,
                extra: JSONObject::new(),
            })
            .collect();
        let detector_version = self.bands[index]
            .detector
            .as_ref()
            .expect("watching band")
            .baseline()
            .detector_version
            .clone();
        let step = self.bands[index]
            .detector
            .as_mut()
            .expect("watching band")
            .step(sweep, &rules)
            .map_err(|error| error.to_string())?;
        let quality = self.bands[index]
            .detector
            .as_ref()
            .and_then(|detector| detector.state().quality_issue.clone());
        let mut events = Vec::new();
        let emit = |events: &mut Vec<Value>, transition: &str, event: Value| {
            let mut row = event;
            row["transition"] = json!(transition);
            row["run_id"] = json!(self.id);
            row["band_index"] = json!(index);
            row["band_name"] = json!(self.plan.bands[index].name);
            row["occurred_at"] = json!(last_at);
            row["source"] = json!({
                "session_id": sweep.session_id,
                "stream_id": sweep.stream_id,
                "sweep_id": sweep.id,
            });
            row["detector_version"] = json!(detector_version);
            events.push(row);
        };
        if let Some(gap) = quality {
            let mut payload = serde_json::to_value(&gap).unwrap_or(json!({}));
            payload["event_id"] = json!(crate::new_id());
            emit(&mut events, "data_gap", payload);
            let interrupted: Vec<Value> = self.bands[index].active.values().cloned().collect();
            for event in interrupted {
                emit(&mut events, "interrupted", event);
            }
            self.bands[index].active.clear();
        }
        let mut matched = std::collections::BTreeSet::new();
        for region in &step.regions {
            let key = self.bands[index]
                .active
                .iter()
                .find(|(key, event)| {
                    !matched.contains(*key)
                        && region.first_bin as u64 <= event["last_bin"].as_u64().unwrap_or(0)
                        && region.last_bin as u64 >= event["first_bin"].as_u64().unwrap_or(u64::MAX)
                })
                .map(|(key, _)| key.clone());
            if let Some(key) = key {
                if let Some(event) = self.bands[index].active.get_mut(&key) {
                    merge_region(event, region);
                    event["last_seen"] = json!(last_at);
                    event["quiet_sweeps"] = json!(0);
                }
                matched.insert(key);
            } else {
                let key = crate::new_id();
                let mut event = region_json(region);
                event["event_id"] = json!(key);
                event["first_seen"] = json!(last_at);
                event["last_seen"] = json!(last_at);
                event["quiet_sweeps"] = json!(0);
                self.bands[index].active.insert(key.clone(), event.clone());
                self.events_opened += 1;
                emit(&mut events, "opened", event);
                matched.insert(key);
            }
        }
        let closing: Vec<String> = self.bands[index]
            .active
            .keys()
            .filter(|key| !matched.contains(*key))
            .cloned()
            .collect();
        for key in closing {
            let event = self.bands[index]
                .active
                .get_mut(&key)
                .expect("active event");
            let first = event["first_bin"].as_u64().unwrap_or(0) as usize;
            let last = event["last_bin"].as_u64().unwrap_or(0) as usize;
            let held = (first..=last).any(|bin| {
                step.excess_db
                    .get(bin)
                    .copied()
                    .unwrap_or(f64::NEG_INFINITY)
                    >= step
                        .thresholds_db
                        .get(bin)
                        .copied()
                        .unwrap_or(f64::INFINITY)
                        - 3.0
            });
            let quiet = event["quiet_sweeps"].as_u64().unwrap_or(0);
            event["quiet_sweeps"] = json!(if held { 0 } else { quiet + 1 });
            if event["quiet_sweeps"].as_u64().unwrap_or(0) >= 3 {
                let closed = event.clone();
                self.bands[index].active.remove(&key);
                emit(&mut events, "closed", closed);
            }
        }
        self.recent.extend(events.clone());
        if self.recent.len() > 32 {
            self.recent.drain(0..self.recent.len() - 32);
        }
        Ok(events)
    }
}

pub(super) fn sweep_from_measurement(value: &Value) -> Result<Sweep, String> {
    let bytes = serde_json::to_vec(value).map_err(|error| error.to_string())?;
    ori_contracts::from_json_slice(&bytes, 16 * 1024 * 1024).map_err(|error| error.to_string())
}

fn region_json(region: &Region) -> Value {
    serde_json::to_value(region).unwrap_or(json!({}))
}

fn merge_region(event: &mut Value, region: &Region) {
    if let Ok(Value::Object(map)) = serde_json::to_value(region) {
        for (key, value) in map {
            event[key] = value;
        }
    }
}

pub(super) fn format_time(stamp: &str) -> String {
    stamp
        .strip_suffix(".000000Z")
        .map(|prefix| format!("{prefix}Z"))
        .unwrap_or_else(|| stamp.to_owned())
}

fn seconds_between(start: &str, end: &str) -> Result<f64, String> {
    let started = chrono::DateTime::parse_from_rfc3339(start).map_err(|error| error.to_string())?;
    let ended = chrono::DateTime::parse_from_rfc3339(end).map_err(|error| error.to_string())?;
    Ok((ended - started).num_microseconds().unwrap_or(0) as f64 / 1_000_000.0)
}

fn integer_hz(value: &Value, min: u64, max: u64, label: &str) -> Result<u64, String> {
    value
        .as_u64()
        .filter(|n| (min..=max).contains(n))
        .ok_or_else(|| format!("Некорректное значение: {label}"))
}

fn integer(
    value: Option<&Value>,
    default: u64,
    min: u64,
    max: u64,
    label: &str,
) -> Result<u64, String> {
    match value {
        None => Ok(default),
        Some(value) => integer_hz(value, min, max, label),
    }
}

fn number(
    value: Option<&Value>,
    default: f64,
    min: f64,
    max: f64,
    label: &str,
) -> Result<f64, String> {
    match value {
        None => Ok(default),
        Some(Value::Number(number)) => number
            .as_f64()
            .filter(|n| n.is_finite() && (min..=max).contains(n))
            .ok_or_else(|| format!("Некорректное значение: {label}")),
        Some(_) => Err(format!("Некорректное значение: {label}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ori_contracts::{TimeInterval, UtcTimestamp};

    fn sweep(index: i64, levels: Option<Vec<f64>>) -> Sweep {
        let start = chrono::DateTime::parse_from_rfc3339("2026-11-04T20:00:00Z")
            .unwrap()
            .with_timezone(&chrono::Utc)
            + chrono::Duration::seconds(4 * index);
        let ended = start + chrono::Duration::seconds(1);
        let mut settings = JSONObject::new();
        settings.insert("adapter".into(), json!("synthetic"));
        settings.insert("rbw_hz".into(), json!(10000));
        settings.insert("sequence".into(), json!(index));
        Sweep {
            frequencies_hz: (0..9).map(|i| 100_000_000 + i * 10_000).collect(),
            id: format!("sweep-{index}"),
            interval: TimeInterval {
                started_at: start
                    .to_rfc3339_opts(chrono::SecondsFormat::Micros, true)
                    .parse::<UtcTimestamp>()
                    .unwrap(),
                ended_at: ended
                    .to_rfc3339_opts(chrono::SecondsFormat::Micros, true)
                    .parse::<UtcTimestamp>()
                    .unwrap(),
                extra: JSONObject::new(),
            },
            level_unit: "dBm".into(),
            levels: levels.unwrap_or_else(|| vec![-100.0; 9]),
            session_id: "s".into(),
            settings: Some(settings),
            stream_id: "a".into(),
            extra: JSONObject::new(),
        }
    }

    fn plan() -> WatchPlan {
        validate_plan(
            &json!({
                "bands":[{"name":"Synthetic","start_hz":100000000,"stop_hz":100080000,"rbw_hz":10000,"points":9}],
                "margin_db":6,"impulse_db":12,"confirmations":3,"window_sweeps":5,
                "baseline_sweeps":20,"baseline_seconds":60,"allowed":[]
            }),
            false,
        )
        .unwrap()
    }

    #[test]
    fn shared_contract_fixture_opens_one_persistent_event() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../../contracts/fixtures/tinysa-watch-v1.json"
        ))
        .unwrap();
        let mut watch =
            SpectrumWatch::new(validate_plan(&fixture["request"]["plan"], false).unwrap());
        for i in 0..fixture["baseline"]["count"].as_u64().unwrap() as i64 {
            watch
                .observe(
                    &sweep(
                        i,
                        Some(
                            fixture["baseline"]["levels"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .map(|v| v.as_f64().unwrap())
                                .collect(),
                        ),
                    ),
                    0,
                )
                .unwrap();
        }
        let mut events = Vec::new();
        for i in 20..23 {
            events.extend(
                watch
                    .observe(
                        &sweep(
                            i,
                            Some(
                                fixture["changed"]["levels"]
                                    .as_array()
                                    .unwrap()
                                    .iter()
                                    .map(|v| v.as_f64().unwrap())
                                    .collect(),
                            ),
                        ),
                        0,
                    )
                    .unwrap(),
            );
        }
        assert_eq!(events.len(), 1);
        for (key, expected) in fixture["expected_event"].as_object().unwrap() {
            let actual = &events[0][key];
            if let (Some(left), Some(right)) = (actual.as_f64(), expected.as_f64()) {
                assert_eq!(left, right, "{key}");
            } else {
                assert_eq!(actual, expected, "{key}");
            }
        }
    }

    #[test]
    fn invalid_plans_are_rejected_without_clamping() {
        assert!(validate_plan(&json!({"bands":[]}), false).is_err());
        assert!(validate_plan(&json!({"bands":[{"name":"x","start_hz":1,"stop_hz":2,"rbw_hz":10000,"points":9}], "output_enabled": true}), false).is_err());
        let mut plan = plan().to_json();
        plan["bands"][0]["stop_hz"] = json!(7_000_000_000u64);
        assert!(validate_plan(&plan, false).is_err());
        plan["bands"][0]["stop_hz"] = json!(100_000_007u64);
        assert!(validate_plan(&plan, false).is_err());
    }
}
