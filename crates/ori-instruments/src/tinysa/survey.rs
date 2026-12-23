//! Sequential RX windows for the explicitly selected ZS407 survey.
//! The current position is derived from the count of successful sweeps.
//! There is no independent cursor to advance on a failed exchange.
use super::*;

const MAX_POINTS: u64 = 200_000;
const WINDOW_POINTS: u64 = 290;
const MIN_HZ: u64 = 100_000;
const MAX_HZ: u64 = 6_000_000_000;
const OVERVIEW_STEP_HZ: u64 = (MAX_HZ - MIN_HZ) / 10_000;
const NARROW_RBW_HZ: u32 = 30_000;
const DETAIL_STEP_HZ: u64 = 30_000;
const FAST_RBW_HZ: u32 = 850_000;

#[derive(Clone, Copy)]
struct Priority {
    target_hz: u64,
    index: u64,
    after_pass: u64,
}

#[derive(Clone, Copy)]
pub(super) struct Survey {
    start_hz: u64,
    stop_hz: u64,
    step_hz: u64,
    rbw_hz: u32,
    points: u64,
    pub(super) windows: u64,
    priority: Option<Priority>,
}

impl Survey {
    fn new(start_hz: u64, stop_hz: u64, step_hz: u64, rbw_hz: u32, ultra: bool) -> Result<Self> {
        if start_hz < MIN_HZ
            || stop_hz > MAX_HZ
            || start_hz >= stop_hz
            || !matches!(
                (start_hz, stop_hz, step_hz, rbw_hz),
                (_, _, 30_000 | 100_000 | 1_000_000, NARROW_RBW_HZ)
                    | (_, _, 1_000_000, FAST_RBW_HZ)
                    | (MIN_HZ, MAX_HZ, OVERVIEW_STEP_HZ, FAST_RBW_HZ)
            )
            || !(stop_hz - start_hz).is_multiple_of(step_hz)
        {
            return Err(InstrumentError::InvalidRequest(
                "invalid ZS407 survey bounds, step or RBW".into(),
            ));
        }
        if ultra != (stop_hz > 800_000_000) {
            return Err(InstrumentError::InvalidRequest(
                "select Ultra explicitly and only for ZS407 surveys above 800 MHz".into(),
            ));
        }
        let points = (stop_hz - start_hz) / step_hz + 1;
        if points > MAX_POINTS {
            return Err(InstrumentError::InvalidRequest(
                "too many ZS407 survey points".into(),
            ));
        }
        Ok(Self {
            start_hz,
            stop_hz,
            step_hz,
            rbw_hz,
            points,
            windows: points.div_ceil(WINDOW_POINTS),
            priority: None,
        })
    }

    pub(super) fn ultra(self) -> bool {
        self.stop_hz > 800_000_000
    }

    /// Only a prompt-terminated, ordered subset of this exact window is
    /// eligible for one fresh scan. Never combine rows across attempts.
    pub(super) fn is_short_window(self, window: ReceiveConfig, hz: &[u64]) -> bool {
        // The one-shot detail measurement uses a different grid and never
        // enters the regular overview's short-window retry path.
        window.stop_hz - window.start_hz == u64::from(window.points - 1) * self.step_hz
            && !hz.is_empty()
            && hz.len() < window.points as usize
            && hz.windows(2).all(|pair| pair[0] < pair[1])
            && hz.iter().all(|&f| {
                (window.start_hz..=window.stop_hz).contains(&f)
                    && (f - window.start_hz).is_multiple_of(self.step_hz)
            })
    }

    fn window(self, index: u64) -> ReceiveConfig {
        // Give the first r windows one extra point. A pass with 291 points
        // therefore yields 146 + 145, never a duplicate or a one-point tail.
        let base = self.points / self.windows;
        let r = self.points % self.windows;
        let offset = index * base + index.min(r);
        let count = base + u64::from(index < r);
        let start_hz = self.start_hz + offset * self.step_hz;
        ReceiveConfig {
            start_hz,
            stop_hz: start_hz + (count - 1) * self.step_hz,
            points: count as u32,
            rbw_hz: self.rbw_hz,
        }
    }
}

/// Validate a ZS407 survey and return one zero-based receive window and
/// the number of windows per pass, without opening a transport. The standard
/// grids support 30 kHz RBW. 850 kHz is allowed on the 1 MHz grid and on
/// the exact 10,001-point overview from 100 kHz to 6 GHz (599,990 Hz steps).
pub fn zs407_survey_window(
    start_hz: u64,
    stop_hz: u64,
    step_hz: u64,
    rbw_hz: u32,
    ultra: bool,
    index: u64,
) -> Result<(ReceiveConfig, u64)> {
    let plan = Survey::new(start_hz, stop_hz, step_hz, rbw_hz, ultra)?;
    if index >= plan.windows {
        return Err(InstrumentError::InvalidRequest(
            "ZS407 survey window index out of range".into(),
        ));
    }
    Ok((plan.window(index), plan.windows))
}

pub(crate) fn zs407_detail_window(target_hz: u64) -> Result<ReceiveConfig> {
    const POINTS: u32 = 161;
    const SPAN_HZ: u64 = (POINTS - 1) as u64 * DETAIL_STEP_HZ;
    if !(MIN_HZ..=MAX_HZ).contains(&target_hz) {
        return Err(InstrumentError::InvalidRequest(
            "detail target outside the ZS407 overview".into(),
        ));
    }
    let start_hz = target_hz
        .saturating_sub(SPAN_HZ / 2)
        .clamp(MIN_HZ, MAX_HZ - SPAN_HZ);
    Ok(ReceiveConfig {
        start_hz,
        stop_hz: start_hz + SPAN_HZ,
        points: POINTS,
        rbw_hz: NARROW_RBW_HZ,
    })
}

fn valid_detail(sample: &SpectrumSample, target_hz: u64, config: ReceiveConfig) -> bool {
    sample.kind == SpectrumKind::RawSpectrum
        && sample.level_unit == "dBm"
        && sample.interval.started_at <= sample.interval.ended_at
        && sample.frequencies_hz.len() == config.points as usize
        && sample.levels.len() == sample.frequencies_hz.len()
        && sample.levels.iter().all(|v| (-400.0..=200.0).contains(v))
        && sample
            .frequencies_hz
            .iter()
            .enumerate()
            .all(|(i, &hz)| hz == config.start_hz + i as u64 * DETAIL_STEP_HZ)
        && sample.settings
            == json!({
                "target_hz":target_hz, "rbw_requested_hz":config.rbw_hz, "rbw_applied_state":"unknown",
                "instrument_settings":{
                    "start_hz":config.start_hz, "stop_hz":config.stop_hz,
                    "points":config.points, "rbw_hz":config.rbw_hz, "ultra":true,
                    "lna":false, "attenuation_db":"auto", "calculation":"off"
                }
            })
}

/// Validate and project a fresh detail scan for nesting in the overview record.
/// The parent supplies event association and checks the ordering of both intervals.
pub fn zs407_detail_settings(sample: &SpectrumSample, target_hz: u64) -> Option<Value> {
    let config = zs407_detail_window(target_hz).ok()?;
    valid_detail(sample, target_hz, config).then(|| {
        json!({
            "interval":sample.interval, "level_unit":sample.level_unit,
            "frequencies_hz":sample.frequencies_hz, "levels":sample.levels,
            "instrument_settings":sample.settings["instrument_settings"],
            "rbw_requested_hz":sample.settings["rbw_requested_hz"],
            "rbw_applied_state":sample.settings["rbw_applied_state"]
        })
    })
}

impl<T: AsyncRead + AsyncWrite + Unpin + Send> TinySa<T> {
    /// One acknowledged input path for the entire plan. Ultra requires the
    /// operator's explicit selection; no unlock or control mode is attempted.
    pub fn new_zs407_survey(
        transport: T,
        start_hz: u64,
        stop_hz: u64,
        step_hz: u64,
        rbw_hz: u32,
        ultra: bool,
        limits: IoLimits,
    ) -> Result<Self> {
        let plan = Survey::new(start_hz, stop_hz, step_hz, rbw_hz, ultra)?;
        let mut adapter = Self::from_validated_window(transport, plan.window(0), limits)?;
        adapter.receive_profile = ZS407_RECEIVE_PROFILE;
        adapter.survey = Some(plan);
        Ok(adapter)
    }

    /// Take three extra same-grid looks at one overview window per full pass.
    /// An extra look is always recorded alongside the following regular window.
    pub fn with_survey_priority(
        mut self,
        priority_hz: Option<u64>,
        after_pass: u64,
    ) -> Result<Self> {
        let Some(target_hz) = priority_hz else {
            return Ok(self);
        };
        let invalid = || InstrumentError::InvalidRequest("invalid ZS407 priority survey".into());
        let plan = self.survey.as_mut().ok_or_else(invalid)?;
        if self.ready || self.sequence != 0 || after_pass == 0 || plan.step_hz != OVERVIEW_STEP_HZ {
            return Err(invalid());
        }
        let index = crate::provenance::priority_index(target_hz).ok_or_else(invalid)?;
        plan.priority = Some(Priority {
            target_hz,
            index,
            after_pass,
        });
        Ok(self)
    }

    /// One supplemental measurement on the already verified overview input.
    /// Keep the overview cursor and priority schedule unchanged. No additional
    /// visit is credited to the overview and no raw identity is returned.
    pub async fn poll_zs407_detail(&mut self, target_hz: u64) -> Result<SpectrumSample> {
        let config = zs407_detail_window(target_hz)?;
        if self.receive_profile != ZS407_RECEIVE_PROFILE
            || self
                .survey
                .is_none_or(|plan| plan.step_hz != OVERVIEW_STEP_HZ)
        {
            return Err(InstrumentError::InvalidRequest(
                "detail requires a full ZS407 overview".into(),
            ));
        }
        self.require_input()?;
        // Unexpected RBW replies may contain free-form text from the instrument.
        let safe_error = |error| match error {
            InstrumentError::Rejected(_) => {
                InstrumentError::Rejected("ZS407 detail RBW change rejected".into())
            }
            other => other,
        };
        let previous = self.receive;
        let settings = self.settings.clone();
        let cursor = self.sequence;
        let result = self.poll_window(config, false).await;
        self.sequence = cursor;
        let mut sample = match result {
            Ok(sample) => sample,
            Err(error) => return self.failed(safe_error(error)),
        };
        sample.settings = json!({
            "target_hz":target_hz,
            "instrument_settings":sample.settings["instrument_settings"],
            "rbw_requested_hz":sample.settings["rbw_requested_hz"],
            "rbw_applied_state":sample.settings["rbw_applied_state"]
        });
        if !valid_detail(&sample, target_hz, config) {
            return self.failed(InstrumentError::Protocol(
                "invalid ZS407 detail measurement".into(),
            ));
        }
        // Do not publish the new sample or restore the cached settings until
        // the device has acknowledged the return to the overview bandwidth.
        if let Err(error) = self.ack(&format!("rbw {}", previous.rbw_hz / 1000)).await {
            return self.failed(safe_error(error));
        }
        self.receive = previous;
        self.settings = settings;
        Ok(sample)
    }

    async fn checked_survey_window(&mut self, plan: Survey, index: u64) -> Result<SpectrumSample> {
        let config = plan.window(index);
        let sample = self.poll_window(config, false).await?;
        if sample
            .frequencies_hz
            .iter()
            .enumerate()
            .any(|(i, &hz)| hz != config.start_hz + i as u64 * plan.step_hz)
        {
            return self.failed(InstrumentError::Protocol(
                "scan frequencies differ from requested ZS407 survey window".into(),
            ));
        }
        Ok(sample)
    }

    pub(super) async fn poll_survey(&mut self, plan: Survey) -> Result<SpectrumSample> {
        self.prepare().await?;
        let index = self.sequence % plan.windows;
        let pass = self.sequence / plan.windows + 1;
        let mut extra = None;
        if let Some(priority) = plan.priority
            && pass > priority.after_pass
            && crate::provenance::priority_due(index, priority.index)
        {
            // poll_window counts successful polls. Restore the overview cursor
            // before the next await so a recheck never displaces a regular point.
            let cursor = self.sequence;
            let check = self.checked_survey_window(plan, priority.index).await?;
            self.sequence = cursor;
            if check.kind != SpectrumKind::RawSpectrum
                || check.level_unit != "dBm"
                || check.levels.iter().any(|v| !(-400.0..=200.0).contains(v))
            {
                return self.failed(InstrumentError::Protocol(
                    "invalid ZS407 priority measurement".into(),
                ));
            }
            // Select fields explicitly. In particular, raw identity may include
            // private device information and must not enter nested metadata.
            let mut evidence = json!({
                "index":priority.index, "target_hz":priority.target_hz,
                "after_pass":priority.after_pass,
                "interval":check.interval, "level_unit":check.level_unit,
                "frequencies_hz":check.frequencies_hz, "levels":check.levels,
                "instrument_settings":check.settings["instrument_settings"],
            });
            if let Some(recovery) = check.settings.get("scan_recovery") {
                evidence["scan_recovery"] = recovery.clone();
            }
            extra = Some(evidence);
        }
        let mut sample = self.checked_survey_window(plan, index).await?;
        if let Some(extra) = extra {
            sample.settings["priority_scan"] = extra;
        }
        sample.settings["scan_index"] = json!(index);
        sample.settings["scan_total"] = json!(plan.windows);
        sample.settings["scan_pass"] = json!(pass);
        sample.settings["scan_step_hz"] = json!(plan.step_hz);
        sample.settings["scan_start_hz"] = json!(plan.start_hz);
        sample.settings["scan_stop_hz"] = json!(plan.stop_hz);
        Ok(sample)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_windows_cover_both_edges_once_even_for_singleton_tails() {
        for (start, stop, step) in [
            (100_000, 130_000, 30_000),
            (100_000, 29_000_000, 100_000),
            (100_000, 29_100_000, 100_000),
            (100_000, 58_100_000, 100_000),
            (100_000, 800_000_000, 100_000),
            (800_000_000, 800_100_000, 100_000),
            (120_000, MAX_HZ, 30_000),
            (100_000, MAX_HZ, 100_000),
            (1_000_000, MAX_HZ, 1_000_000),
        ] {
            let plan = Survey::new(start, stop, step, NARROW_RBW_HZ, stop > 800_000_000).unwrap();
            let mut next = start;
            for i in 0..plan.windows {
                let config = plan.window(i);
                assert!((2..=290).contains(&config.points));
                assert_eq!(config.start_hz, next);
                next += u64::from(config.points) * step;
                assert_eq!(config.stop_hz, next - step);
            }
            assert_eq!(next - step, stop);
        }
    }
}
