use crate::canonical::{format_u64_stack, validate_canonical, write_canonical_to_sha256};
use crate::*;
use chrono::{DateTime, Datelike, SecondsFormat, Timelike, Utc};
use ori_contracts::{JSONObject, Sweep};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

fn instant(value: &str) -> Result<i64> {
    let time = DateTime::parse_from_rfc3339(value)
        .map_err(|_| MonitoringError::InvalidState("timezone-aware timestamp required"))?
        .with_timezone(&Utc);
    if !(1..=9999).contains(&time.year()) || time.nanosecond() >= 1_000_000_000 {
        return Err(MonitoringError::InvalidState(
            "timestamp outside Python UTC range",
        ));
    }
    Ok(time.timestamp_micros())
}
fn python_time(micros: i64, zulu: bool) -> Result<String> {
    let time = DateTime::<Utc>::from_timestamp_micros(micros)
        .ok_or(MonitoringError::InvalidState("timestamp outside UTC range"))?;
    Ok(time.to_rfc3339_opts(
        if micros.rem_euclid(1_000_000) == 0 {
            SecondsFormat::Secs
        } else {
            SecondsFormat::Micros
        },
        zulu,
    ))
}
fn seconds(delta: i64) -> f64 {
    delta as f64 / 1_000_000.0
}
fn hex_encode_32(bytes: &[u8; 32]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = [0u8; 64];
    for (i, &b) in bytes.iter().enumerate() {
        out[i * 2] = HEX[(b >> 4) as usize];
        out[i * 2 + 1] = HEX[(b & 0xf) as usize];
    }
    String::from_utf8(out.to_vec()).expect("ASCII hex")
}
fn hex_decode_32(hex: &str) -> Option<[u8; 32]> {
    if hex.len() != 64 {
        return None;
    }
    let mut out = [0u8; 32];
    let raw = hex.as_bytes();
    for i in 0..32 {
        let hi = (raw[i * 2] as char).to_digit(16)? as u8;
        let lo = (raw[i * 2 + 1] as char).to_digit(16)? as u8;
        out[i] = (hi << 4) | lo;
    }
    Some(out)
}
fn validate_sweep(sweep: &Sweep) -> Result<()> {
    let size = sweep.frequencies_hz.len();
    if size == 0 || size > MAX_BINS || size != sweep.levels.len() {
        return Err(MonitoringError::InvalidSweep(
            "nonempty equal bounded dimensions required",
        ));
    }
    if sweep.levels.iter().any(|v| !v.is_finite()) {
        return Err(MonitoringError::InvalidSweep("levels must be finite"));
    }
    if sweep.frequencies_hz.windows(2).any(|p| p[1] <= p[0]) {
        return Err(MonitoringError::InvalidSweep(
            "strictly increasing grid required",
        ));
    }
    if sweep.interval.ended_at.unix_micros() < sweep.interval.started_at.unix_micros() {
        return Err(MonitoringError::InvalidSweep("interval is reversed"));
    }
    Ok(())
}
fn eligible_settings(sweep: &Sweep) -> Result<Value> {
    validate_sweep(sweep)?;
    let settings = sweep
        .settings
        .as_ref()
        .filter(|m| m.keys().any(|key| key != "measurement_qualification"))
        .ok_or(MonitoringError::InvalidSweep("known settings required"))?;
    if sweep.level_unit != "dBm"
        || ["overload", "incomplete"]
            .iter()
            .any(|key| settings.get(*key) == Some(&Value::Bool(true)))
    {
        return Err(MonitoringError::InvalidSweep(
            "only complete non-overloaded raw dBm sweeps are eligible",
        ));
    }
    let settings = Value::Object(
        settings
            .iter()
            .filter(|(key, _)| key.as_str() != "measurement_qualification")
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect(),
    );
    let mut settings = stable(&settings)?;
    if settings["adapter"] == "rf-explorer-3g-serial" {
        if !crate::rfe::normal_sweep(sweep) {
            return Err(MonitoringError::InvalidSweep(
                "RF Explorer Normal readback required",
            ));
        }
        if let Some(survey) = settings.get_mut("survey").and_then(Value::as_object_mut) {
            survey.remove("pass");
            survey.remove("pass_id");
        }
    }
    Ok(settings)
}
fn grid_prefix_string(frequencies_hz: &[u64]) -> Result<String> {
    let mut out = String::with_capacity(frequencies_hz.len().saturating_mul(12).saturating_add(32));
    out.push_str("{\"grid\": [");
    let mut buf = [0u8; 20];
    for (index, &hz) in frequencies_hz.iter().enumerate() {
        if index > 0 {
            out.push_str(", ");
        }
        out.push_str(format_u64_stack(hz, &mut buf));
        if out.len() > MAX_JSON_BYTES {
            return Err(MonitoringError::LimitExceeded("JSON bytes"));
        }
    }
    out.push_str("], \"settings\": ");
    if out.len() > MAX_JSON_BYTES {
        return Err(MonitoringError::LimitExceeded("JSON bytes"));
    }
    Ok(out)
}
fn fingerprint_with_prefix(prefix: &[u8], settings: &Value) -> Result<[u8; 32]> {
    let mut sha = Sha256::new();
    sha.update(prefix);
    let total = write_canonical_to_sha256(settings, &mut sha, prefix.len())?;
    if total.saturating_add(1) > MAX_JSON_BYTES {
        return Err(MonitoringError::LimitExceeded("JSON bytes"));
    }
    sha.update(b"}");
    Ok(sha.finalize().into())
}
pub fn canonical_fingerprint_json(sweep: &Sweep) -> Result<String> {
    let settings = eligible_settings(sweep)?;
    let mut out = grid_prefix_string(&sweep.frequencies_hz)?;
    let settings_json = python_canonical_json(&settings)?;
    if out
        .len()
        .saturating_add(settings_json.len())
        .saturating_add(1)
        > MAX_JSON_BYTES
    {
        return Err(MonitoringError::LimitExceeded("JSON bytes"));
    }
    out.push_str(&settings_json);
    out.push('}');
    Ok(out)
}
pub fn fingerprint(sweep: &Sweep) -> Result<String> {
    let settings = eligible_settings(sweep)?;
    let prefix = grid_prefix_string(&sweep.frequencies_hz)?;
    let digest = fingerprint_with_prefix(prefix.as_bytes(), &settings)?;
    Ok(hex_encode_32(&digest))
}
fn median(ordered: &[f64]) -> f64 {
    let mid = ordered.len() / 2;
    if ordered.len().is_multiple_of(2) {
        (ordered[mid - 1] + ordered[mid]) / 2.0
    } else {
        ordered[mid]
    }
}
fn sorted(values: &mut [f64]) {
    values.sort_by(|a, b| a.partial_cmp(b).expect("finite validated samples"));
}
fn select_median_nonneg_or_distinct_zero(values: &mut [f64]) -> f64 {
    let m = values.len();
    let mid = m / 2;
    values.select_nth_unstable_by(mid, f64::total_cmp);
    let upper = values[mid];
    if m.is_multiple_of(2) {
        let lower = values[..mid]
            .iter()
            .copied()
            .max_by(f64::total_cmp)
            .expect("nonempty prefix");
        (lower + upper) / 2.0
    } else {
        upper
    }
}
pub fn build_baseline(sweeps: &[Sweep]) -> Result<Baseline> {
    if !(20..=MAX_BASELINE_SWEEPS).contains(&sweeps.len()) {
        return Err(MonitoringError::InvalidBaseline(
            "20..4096 full sweeps required",
        ));
    }
    let size = sweeps[0].frequencies_hz.len();
    if size.saturating_mul(sweeps.len()) > MAX_BASELINE_CELLS {
        return Err(MonitoringError::LimitExceeded("baseline cells"));
    }
    let mut start = i64::MAX;
    let mut end = i64::MIN;
    for sweep in sweeps {
        validate_sweep(sweep)?;
        start = start.min(sweep.interval.started_at.unix_micros());
        end = end.max(sweep.interval.ended_at.unix_micros());
    }
    if end - start < 60_000_000 {
        return Err(MonitoringError::InvalidBaseline(
            "at least sixty seconds required",
        ));
    }
    let first_settings = eligible_settings(&sweeps[0])?;
    let prefix = grid_prefix_string(&sweeps[0].frequencies_hz)?;
    let expected_bytes = fingerprint_with_prefix(prefix.as_bytes(), &first_settings)?;
    for sweep in sweeps.iter().skip(1) {
        let settings = eligible_settings(sweep)?;
        if sweep.frequencies_hz != sweeps[0].frequencies_hz {
            return Err(MonitoringError::Incompatible);
        }
        if settings != first_settings
            && fingerprint_with_prefix(prefix.as_bytes(), &settings)? != expected_bytes
        {
            return Err(MonitoringError::Incompatible);
        }
    }
    let expected = hex_encode_32(&expected_bytes);
    let m = sweeps.len();
    let p95_idx = ((0.95 * m as f64).ceil() as usize) - 1;
    let mid = m / 2;
    let (mut p50, mut p95, mut mad) = (
        Vec::with_capacity(size),
        Vec::with_capacity(size),
        Vec::with_capacity(size),
    );
    let mut column = vec![0.0_f64; m];
    for bin in 0..size {
        let mut has_pos_zero = false;
        let mut has_neg_zero = false;
        for (slot, s) in column.iter_mut().zip(sweeps.iter()) {
            let val = s.levels[bin];
            let bits = val.to_bits();
            has_pos_zero |= bits == 0;
            has_neg_zero |= bits == (-0.0_f64).to_bits();
            *slot = val;
        }
        let center = if has_pos_zero && has_neg_zero {
            sorted(&mut column);
            p95.push(column[p95_idx]);
            median(&column)
        } else {
            column.select_nth_unstable_by(p95_idx, f64::total_cmp);
            p95.push(column[p95_idx]);
            column[..p95_idx].select_nth_unstable_by(mid, f64::total_cmp);
            let upper = column[mid];
            if m.is_multiple_of(2) {
                let lower = column[..mid]
                    .iter()
                    .copied()
                    .max_by(f64::total_cmp)
                    .expect("m >= 20");
                (lower + upper) / 2.0
            } else {
                upper
            }
        };
        p50.push(center);
        for value in &mut column {
            *value = (*value - center).abs();
        }
        mad.push(select_median_nonneg_or_distinct_zero(&mut column));
    }
    let mut periods: Vec<f64> = sweeps
        .windows(2)
        .map(|pair| {
            seconds(
                pair[1].interval.started_at.unix_micros()
                    - pair[0].interval.started_at.unix_micros(),
            )
        })
        .collect();
    sorted(&mut periods);
    let mut extra = JSONObject::new();
    extra.insert("sweep_period_seconds".into(), json!(median(&periods)));
    let baseline = Baseline {
        fingerprint: expected,
        frequencies_hz: sweeps[0].frequencies_hz.clone(),
        p50_dbm: p50,
        p95_dbm: p95,
        mad_db: mad,
        source_refs: sweeps
            .iter()
            .map(|s| SourceRef {
                session_id: s.session_id.clone(),
                stream_id: s.stream_id.clone(),
                sweep_id: s.id.clone(),
                extra: JSONObject::new(),
            })
            .collect(),
        started_at: python_time(start, false)?,
        ended_at: python_time(end, false)?,
        detector_version: VERSION.into(),
        extra,
    };
    validate_baseline(&baseline)?;
    Ok(baseline)
}
fn validate_parameters(p: &Parameters) -> Result<()> {
    if !p.margin_db.is_finite()
        || !(1.0..=60.0).contains(&p.margin_db)
        || !p.impulse_db.is_finite()
        || !(1.0..=120.0).contains(&p.impulse_db)
        || !p.hysteresis_db.is_finite()
        || !(0.0..=20.0).contains(&p.hysteresis_db)
        || p.impulse_db < p.margin_db
        || p.hysteresis_db > p.margin_db
        || !(1..=MAX_WINDOW).contains(&p.window_sweeps)
        || p.confirmations == 0
        || p.confirmations > p.window_sweeps
    {
        return Err(MonitoringError::InvalidParameters(
            "finite application ranges and 1<=confirmations<=window<=15 required",
        ));
    }
    let _ = validate_canonical(
        &serde_json::to_value(p).map_err(|error| MonitoringError::Json(error.to_string()))?,
    )?;
    Ok(())
}
fn validate_baseline(b: &Baseline) -> Result<()> {
    let n = b.frequencies_hz.len();
    if n == 0
        || n > MAX_BINS
        || b.frequencies_hz.windows(2).any(|p| p[1] <= p[0])
        || [b.p50_dbm.len(), b.p95_dbm.len(), b.mad_db.len()]
            .iter()
            .any(|&len| len != n)
        || b.p50_dbm
            .iter()
            .chain(&b.p95_dbm)
            .chain(&b.mad_db)
            .any(|v| !v.is_finite())
        || b.mad_db.iter().any(|v| *v < 0.0)
        || b.source_refs.len() > MAX_BASELINE_SWEEPS
        || b.fingerprint.len() != 64
        || !b.fingerprint.bytes().all(|b| b.is_ascii_hexdigit())
        || b.detector_version != VERSION
    {
        return Err(MonitoringError::InvalidBaseline(
            "unsupported version, dimensions or nonfinite statistics",
        ));
    }
    if instant(&b.ended_at)? < instant(&b.started_at)? {
        return Err(MonitoringError::InvalidBaseline("interval is reversed"));
    }
    let _ = validate_canonical(
        &serde_json::to_value(b).map_err(|e| MonitoringError::Json(e.to_string()))?,
    )?;
    Ok(())
}
fn period(b: &Baseline) -> Result<Option<f64>> {
    if let Some(value) = b.extra.get("sweep_period_seconds") {
        if value.is_null() {
            return Ok(None);
        }
        return value.as_f64().filter(|p| p.is_finite()).map(Some).ok_or(
            MonitoringError::InvalidBaseline("cadence must be finite or explicitly null"),
        );
    }
    Ok(Some(
        (seconds(instant(&b.ended_at)? - instant(&b.started_at)?)
            / (b.source_refs.len().saturating_sub(1).max(1) as f64))
            .max(0.01),
    ))
}
fn validate_state_fields(state: &DetectorState, size: usize, p: &Parameters) -> Result<()> {
    if state.offsets.len() != size
        || state
            .offsets
            .iter()
            .any(|v| !v.is_finite() || v.abs() > 3.0)
        || state.window.len() > p.window_sweeps
        || state.window.iter().any(|row| row.len() != size)
        || state
            .recent_sources
            .as_ref()
            .is_some_and(|s| s.len() > p.window_sweeps)
    {
        return Err(MonitoringError::InvalidState(
            "bounded finite offsets and matching window dimensions required",
        ));
    }
    if let Some(previous) = &state.last_started_at {
        instant(previous)?;
    }
    if let Some(sources) = &state.recent_sources {
        for source in sources {
            instant(&source.started_at)?;
        }
    }
    if let Some(quality) = &state.quality_issue {
        if !quality.gap_seconds.is_finite() || quality.kind != "data_gap" {
            return Err(MonitoringError::InvalidState("invalid data-gap evidence"));
        }
        instant(&quality.previous_started_at)?;
    }
    Ok(())
}
fn validate_state(state: &DetectorState, size: usize, p: &Parameters) -> Result<()> {
    validate_state_fields(state, size, p)?;
    let _ = validate_canonical(
        &serde_json::to_value(state).map_err(|e| MonitoringError::Json(e.to_string()))?,
    )?;
    Ok(())
}
fn merge_intervals(mut ranges: Vec<(u64, u64)>) -> Vec<(u64, u64)> {
    if ranges.len() <= 1 {
        return ranges;
    }
    ranges.sort_unstable_by_key(|r| r.0);
    let mut merged: Vec<(u64, u64)> = Vec::with_capacity(ranges.len());
    for (start, end) in ranges {
        if let Some(last) = merged.last_mut()
            && start <= last.1.saturating_add(1)
        {
            if end > last.1 {
                last.1 = end;
            }
        } else {
            merged.push((start, end));
        }
    }
    merged
}
/// Stateful only in memory; the core atomically persists checkpoint + events +
/// cursor after handling this result. This type never creates event/archive IDs.
pub struct Detector {
    baseline: Baseline,
    parameters: Parameters,
    state: DetectorState,
    period: Option<f64>,
    null_last_started_at: bool,
    null_quality_issue: bool,
    thresholds_db: Vec<f64>,
    baseline_fingerprint_bytes: [u8; 32],
    grid_prefix_bytes: Vec<u8>,
    fixed_state_canonical_bytes: usize,
}
impl Detector {
    pub fn new(baseline: Baseline, parameters: Parameters, state: Option<Value>) -> Result<Self> {
        validate_baseline(&baseline)?;
        validate_parameters(&parameters)?;
        let cadence = period(&baseline)?;
        let null_last_started_at = state
            .as_ref()
            .is_some_and(|value| value.get("last_started_at") == Some(&Value::Null));
        let null_quality_issue = state
            .as_ref()
            .is_some_and(|value| value.get("quality_issue") == Some(&Value::Null));
        if state
            .as_ref()
            .is_some_and(|value| value.get("recent_sources") == Some(&Value::Null))
        {
            return Err(MonitoringError::InvalidState(
                "recent_sources must be an array when present",
            ));
        }
        let state = match state {
            None | Some(Value::Null) => None,
            Some(Value::Object(map)) if map.is_empty() => None,
            Some(value) => Some(value),
        };
        let state = if let Some(value) = state {
            let bytes = python_canonical_json(&value)?;
            ori_contracts::from_json_slice::<DetectorState>(bytes.as_bytes(), MAX_JSON_BYTES)
                .map_err(|e| MonitoringError::Json(e.to_string()))?
        } else {
            DetectorState {
                window: Vec::new(),
                offsets: vec![0.0; baseline.frequencies_hz.len()],
                active: Some(json!([])),
                recent_sources: None,
                last_started_at: None,
                quality_issue: None,
                extra: JSONObject::new(),
            }
        };
        validate_state(&state, baseline.frequencies_hz.len(), &parameters)?;
        let thresholds_db = baseline
            .mad_db
            .iter()
            .map(|mad| parameters.margin_db.max(3.0 * 1.4826 * mad))
            .collect();
        let baseline_fingerprint_bytes = hex_decode_32(&baseline.fingerprint)
            .ok_or(MonitoringError::InvalidBaseline("invalid fingerprint hex"))?;
        let grid_prefix_bytes = grid_prefix_string(&baseline.frequencies_hz)?.into_bytes();
        let mut fixed_state_canonical_bytes = validate_canonical(&Value::Object(
            state
                .extra
                .iter()
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect(),
        ))?;
        if let Some(active) = &state.active {
            fixed_state_canonical_bytes =
                fixed_state_canonical_bytes.saturating_add(validate_canonical(active)?);
        }
        Ok(Self {
            baseline,
            parameters,
            state,
            period: cadence,
            null_last_started_at,
            null_quality_issue,
            thresholds_db,
            baseline_fingerprint_bytes,
            grid_prefix_bytes,
            fixed_state_canonical_bytes,
        })
    }
    pub fn restore_json(baseline: Baseline, parameters: Parameters, bytes: &[u8]) -> Result<Self> {
        let state = ori_contracts::parse_json_value(bytes, MAX_JSON_BYTES)
            .map_err(|e| MonitoringError::Json(e.to_string()))?;
        Self::new(baseline, parameters, Some(state))
    }
    pub fn state(&self) -> &DetectorState {
        &self.state
    }
    pub fn baseline(&self) -> &Baseline {
        &self.baseline
    }
    pub fn parameters(&self) -> &Parameters {
        &self.parameters
    }
    pub fn period_seconds(&self) -> Option<f64> {
        self.period
    }
    pub fn checkpoint(&self) -> Result<Value> {
        let mut checkpoint =
            serde_json::to_value(&self.state).map_err(|e| MonitoringError::Json(e.to_string()))?;
        if self.null_last_started_at {
            checkpoint["last_started_at"] = Value::Null;
        }
        if self.null_quality_issue {
            checkpoint["quality_issue"] = Value::Null;
        }
        Ok(checkpoint)
    }
    pub fn checkpoint_json(&self) -> Result<Vec<u8>> {
        Ok(python_canonical_json(&self.checkpoint()?)?.into_bytes())
    }
    pub fn take_quality_issue(&mut self) -> Option<DataGap> {
        self.null_quality_issue = false;
        self.state.quality_issue.take()
    }
    pub fn step(&mut self, sweep: &Sweep, allowed: &[AllowedSignal]) -> Result<DetectionStep> {
        let sweep_settings = eligible_settings(sweep)?;
        if sweep.frequencies_hz != self.baseline.frequencies_hz {
            return Err(MonitoringError::Incompatible);
        }
        if fingerprint_with_prefix(&self.grid_prefix_bytes, &sweep_settings)?
            != self.baseline_fingerprint_bytes
        {
            return Err(MonitoringError::Incompatible);
        }
        if allowed.len() > MAX_ALLOWED {
            return Err(MonitoringError::LimitExceeded("allowed signals"));
        }
        if allowed
            .iter()
            .any(|a| a.start_hz > a.end_hz || a.end_hz > 20_000_000_000)
        {
            return Err(MonitoringError::InvalidParameters(
                "allowed range must use valid integer Hz",
            ));
        }
        let (b, p) = (&self.baseline, &self.parameters);
        let size = b.frequencies_hz.len();
        let started = sweep.interval.started_at.unix_micros();
        let gap_info = if let Some(previous) = &self.state.last_started_at {
            let gap = seconds(started - instant(previous)?);
            if gap < 0.0
                || self
                    .period
                    .is_some_and(|period| period != 0.0 && gap > 1.0_f64.max(3.0 * period))
            {
                if !gap.is_finite() {
                    return Err(MonitoringError::InvalidState("invalid data-gap evidence"));
                }
                Some((gap, previous.clone()))
            } else {
                None
            }
        } else {
            None
        };
        let started_zulu = python_time(started, true)?;
        let started_offset = python_time(started, false)?;
        let excess: Vec<f64> = sweep
            .levels
            .iter()
            .zip(&b.p95_dbm)
            .zip(&self.state.offsets)
            .map(|((&level, &reference), &offset)| level - (reference + offset))
            .collect();
        if excess
            .iter()
            .chain(&self.thresholds_db)
            .any(|v| !v.is_finite())
        {
            return Err(MonitoringError::InvalidSweep(
                "detection arithmetic is nonfinite",
            ));
        }

        // Pre-verify canonical JSON byte budget if invariant extra/active fields are large;
        // otherwise a conservative upper bound proves state fits well inside MAX_JSON_BYTES.
        let projected_window = if gap_info.is_some() {
            1
        } else {
            (self.state.window.len() + 1).min(p.window_sweeps)
        };
        let recent_source_upper = p.window_sweeps.saturating_mul(
            sweep
                .session_id
                .len()
                .saturating_add(sweep.stream_id.len())
                .saturating_add(sweep.id.len())
                .saturating_add(128)
                .saturating_mul(6),
        );
        let upper_bound = self
            .fixed_state_canonical_bytes
            .saturating_add(size.saturating_mul(32 + 7 * projected_window))
            .saturating_add(recent_source_upper)
            .saturating_add(4096);
        if upper_bound > MAX_JSON_BYTES {
            // Fall back to exact transactional check on a clone before mutating self.state.
            let mut candidate_state = self.state.clone();
            self.apply_step_to_state(
                &mut candidate_state,
                sweep,
                allowed,
                started,
                started_zulu,
                started_offset,
                gap_info,
                &excess,
            )?;
            validate_state(&candidate_state, size, p)?;
            let step_result = self.compute_regions_from_excess(sweep, allowed, &excess);
            self.state = candidate_state;
            self.null_last_started_at = false;
            self.null_quality_issue = false;
            return Ok(step_result);
        }

        let step_result = self.apply_and_detect_in_place(
            sweep,
            allowed,
            started,
            started_zulu,
            started_offset,
            gap_info,
            excess,
        )?;
        validate_state_fields(&self.state, size, &self.parameters)?;
        self.null_last_started_at = false;
        self.null_quality_issue = false;
        Ok(step_result)
    }

    #[allow(clippy::too_many_arguments)]
    fn apply_step_to_state(
        &self,
        state: &mut DetectorState,
        sweep: &Sweep,
        allowed: &[AllowedSignal],
        started: i64,
        started_zulu: String,
        started_offset: String,
        gap_info: Option<(f64, String)>,
        excess: &[f64],
    ) -> Result<()> {
        let (b, p) = (&self.baseline, &self.parameters);
        state.quality_issue = None;
        if let Some((gap, previous)) = gap_info {
            state.window.clear();
            state.recent_sources = Some(Vec::new());
            state.quality_issue = Some(DataGap {
                kind: "data_gap".into(),
                gap_seconds: gap,
                previous_started_at: previous,
                extra: JSONObject::new(),
            });
        }
        state.last_started_at = Some(started_zulu);
        let above: Vec<bool> = excess
            .iter()
            .zip(&self.thresholds_db)
            .map(|(value, threshold)| value >= threshold)
            .collect();
        let above_count = above.iter().filter(|&&flag| flag).count();
        if state.window.len() >= p.window_sweeps && !state.window.is_empty() {
            state.window.remove(0);
        }
        state.window.push(above);
        let recent = state.recent_sources.get_or_insert_with(Vec::new);
        if recent.len() >= p.window_sweeps && !recent.is_empty() {
            recent.remove(0);
        }
        recent.push(RecentSource {
            session_id: sweep.session_id.clone(),
            stream_id: sweep.stream_id.clone(),
            sweep_id: sweep.id.clone(),
            started_at: started_offset,
            extra: JSONObject::new(),
        });
        let broad_limit = 2.max(b.frequencies_hz.len().div_ceil(2));
        if above_count < broad_limit {
            let duration = seconds(sweep.interval.ended_at.unix_micros() - started).max(0.01);
            let alpha = -(-duration.min(30.0) / 30.0).exp_m1();
            let known_ranges =
                merge_intervals(allowed.iter().map(|a| (a.start_hz, a.end_hz)).collect());
            let mut cursor = 0usize;
            let current_above = state.window.last().expect("pushed row");
            for i in 0..current_above.len() {
                let hz = b.frequencies_hz[i];
                while cursor < known_ranges.len() && known_ranges[cursor].1 < hz {
                    cursor += 1;
                }
                let known = cursor < known_ranges.len() && known_ranges[cursor].0 <= hz;
                if !current_above[i] && excess[i] < p.impulse_db && !known {
                    let target = (sweep.levels[i] - b.p50_dbm[i]).clamp(-3.0, 3.0);
                    state.offsets[i] += alpha * (target - state.offsets[i]);
                }
            }
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn apply_and_detect_in_place(
        &mut self,
        sweep: &Sweep,
        allowed: &[AllowedSignal],
        started: i64,
        started_zulu: String,
        started_offset: String,
        gap_info: Option<(f64, String)>,
        excess: Vec<f64>,
    ) -> Result<DetectionStep> {
        let (b, p) = (&self.baseline, &self.parameters);
        let size = b.frequencies_hz.len();
        self.state.quality_issue = None;
        if let Some((gap, previous)) = gap_info {
            self.state.window.clear();
            self.state.recent_sources = Some(Vec::new());
            self.state.quality_issue = Some(DataGap {
                kind: "data_gap".into(),
                gap_seconds: gap,
                previous_started_at: previous,
                extra: JSONObject::new(),
            });
        }
        self.state.last_started_at = Some(started_zulu);

        let mut above =
            if self.state.window.len() >= p.window_sweeps && !self.state.window.is_empty() {
                let mut recycled = self.state.window.remove(0);
                recycled.clear();
                recycled
            } else {
                Vec::with_capacity(size)
            };
        let mut above_count = 0usize;
        for (&val, &thresh) in excess.iter().zip(&self.thresholds_db) {
            let flag = val >= thresh;
            above_count += usize::from(flag);
            above.push(flag);
        }
        self.state.window.push(above);

        let recent = self.state.recent_sources.get_or_insert_with(Vec::new);
        if recent.len() >= p.window_sweeps && !recent.is_empty() {
            recent.remove(0);
        }
        recent.push(RecentSource {
            session_id: sweep.session_id.clone(),
            stream_id: sweep.stream_id.clone(),
            sweep_id: sweep.id.clone(),
            started_at: started_offset,
            extra: JSONObject::new(),
        });

        let result = self.build_regions(sweep, allowed, &excess);

        let broad_limit = 2.max(size.div_ceil(2));
        if above_count < broad_limit {
            let duration = seconds(sweep.interval.ended_at.unix_micros() - started).max(0.01);
            let alpha = -(-duration.min(30.0) / 30.0).exp_m1();
            let current_above = self.state.window.last().expect("pushed row");
            if allowed.is_empty() {
                for i in 0..size {
                    if !current_above[i] && excess[i] < p.impulse_db {
                        let target = (sweep.levels[i] - b.p50_dbm[i]).clamp(-3.0, 3.0);
                        self.state.offsets[i] += alpha * (target - self.state.offsets[i]);
                    }
                }
            } else {
                let known_ranges =
                    merge_intervals(allowed.iter().map(|a| (a.start_hz, a.end_hz)).collect());
                let mut cursor = 0usize;
                for i in 0..size {
                    let hz = b.frequencies_hz[i];
                    while cursor < known_ranges.len() && known_ranges[cursor].1 < hz {
                        cursor += 1;
                    }
                    let known = cursor < known_ranges.len() && known_ranges[cursor].0 <= hz;
                    if !current_above[i] && excess[i] < p.impulse_db && !known {
                        let target = (sweep.levels[i] - b.p50_dbm[i]).clamp(-3.0, 3.0);
                        self.state.offsets[i] += alpha * (target - self.state.offsets[i]);
                    }
                }
            }
        }

        Ok(DetectionStep {
            regions: result,
            excess_db: excess,
            thresholds_db: self.thresholds_db.clone(),
        })
    }

    fn compute_regions_from_excess(
        &self,
        sweep: &Sweep,
        allowed: &[AllowedSignal],
        excess: &[f64],
    ) -> DetectionStep {
        DetectionStep {
            regions: self.build_regions_for_state(&self.state, sweep, allowed, excess),
            excess_db: excess.to_vec(),
            thresholds_db: self.thresholds_db.clone(),
        }
    }

    fn build_regions(
        &self,
        sweep: &Sweep,
        allowed: &[AllowedSignal],
        excess: &[f64],
    ) -> Vec<Region> {
        self.build_regions_for_state(&self.state, sweep, allowed, excess)
    }

    fn build_regions_for_state(
        &self,
        state: &DetectorState,
        sweep: &Sweep,
        allowed: &[AllowedSignal],
        excess: &[f64],
    ) -> Vec<Region> {
        let (b, p) = (&self.baseline, &self.parameters);
        let size = b.frequencies_hz.len();
        let current_above = state.window.last().expect("pushed row");
        let suppressed_ranges = if allowed.is_empty() {
            Vec::new()
        } else {
            merge_intervals(
                allowed
                    .iter()
                    .filter(|a| !a.watch_changes)
                    .map(|a| (a.start_hz, a.end_hz))
                    .collect(),
            )
        };
        let mut sup_cursor = 0usize;
        let mut eligible = Vec::new();
        let mut regions = Vec::new();
        let mut start: Option<(usize, bool)> = None;

        for i in 0..size {
            let hz = b.frequencies_hz[i];
            while sup_cursor < suppressed_ranges.len() && suppressed_ranges[sup_cursor].1 < hz {
                sup_cursor += 1;
            }
            let is_suppressed =
                sup_cursor < suppressed_ranges.len() && suppressed_ranges[sup_cursor].0 <= hz;
            let is_above = current_above[i];
            let is_impulse = excess[i] >= p.impulse_db;

            if is_above && !is_suppressed {
                eligible.push(i);
            }
            let is_active = !is_suppressed
                && (is_impulse
                    || (is_above
                        && state.window.iter().filter(|row| row[i]).count() >= p.confirmations));
            if is_active {
                if let Some((_, ref mut has_imp)) = start {
                    *has_imp |= is_impulse;
                } else {
                    start = Some((i, is_impulse));
                }
            } else if let Some((first, has_imp)) = start.take() {
                let peak = first_peak(first..i, excess);
                regions.push(region(
                    b,
                    sweep,
                    excess,
                    first,
                    i - 1,
                    peak,
                    if has_imp {
                        RegionKind::Impulse
                    } else {
                        RegionKind::Persistent
                    },
                ));
            }
        }
        if let Some((first, has_imp)) = start.take() {
            let peak = first_peak(first..size, excess);
            regions.push(region(
                b,
                sweep,
                excess,
                first,
                size - 1,
                peak,
                if has_imp {
                    RegionKind::Impulse
                } else {
                    RegionKind::Persistent
                },
            ));
        }

        let broad_limit = 2.max(size.div_ceil(2));
        if eligible.len() >= broad_limit {
            let peak = first_peak(eligible.iter().copied(), excess);
            regions = vec![region(
                b,
                sweep,
                excess,
                eligible[0],
                *eligible.last().expect("eligible bins checked non-empty"),
                peak,
                RegionKind::BroadbandChange,
            )];
        } else if regions.len() > 32 {
            let count = regions.len();
            let first = regions[0].first_bin;
            let last = regions.last().expect("regions checked non-empty").last_bin;
            let peak = first_peak(
                regions.iter().map(|r| {
                    b.frequencies_hz
                        .binary_search(&r.center_frequency_hz)
                        .expect("validated region center")
                }),
                excess,
            );
            let mut summary = region(b, sweep, excess, first, last, peak, RegionKind::DenseChange);
            summary.component_regions_count = Some(count);
            regions = vec![summary];
        }

        if allowed.is_empty() {
            return regions;
        }
        let mut result = Vec::with_capacity(regions.len());
        for mut region in regions {
            if let Some(rule) = allowed.iter().find(|a| {
                a.start_hz <= region.start_frequency_hz && a.end_hz >= region.end_frequency_hz
            }) {
                if !rule.watch_changes {
                    continue;
                }
                region.kind = RegionKind::AuthorizedChanged;
                region.allowed_id = Some(rule.id.clone());
            }
            result.push(region);
        }
        result
    }
}
fn first_peak(indices: impl IntoIterator<Item = usize>, values: &[f64]) -> usize {
    let mut indices = indices.into_iter();
    let mut peak = indices.next().expect("nonempty region");
    for index in indices {
        if values[index] > values[peak] {
            peak = index;
        }
    }
    peak
}
fn region(
    b: &Baseline,
    sweep: &Sweep,
    excess: &[f64],
    first: usize,
    last: usize,
    peak: usize,
    kind: RegionKind,
) -> Region {
    Region {
        first_bin: first,
        last_bin: last,
        start_frequency_hz: b.frequencies_hz[first],
        end_frequency_hz: b.frequencies_hz[last],
        center_frequency_hz: b.frequencies_hz[peak],
        peak_level: sweep.levels[peak],
        peak_excess_db: excess[peak],
        kind,
        component_regions_count: None,
        allowed_id: None,
    }
}
