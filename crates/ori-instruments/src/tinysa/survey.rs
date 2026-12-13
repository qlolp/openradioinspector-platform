//! Sequential RX windows for the explicitly selected ZS407 survey.
//! The current position is derived from the count of successful sweeps.
//! There is no independent cursor to advance on a failed exchange.
use super::*;

const MAX_POINTS: u64 = 200_000;
const WINDOW_POINTS: u64 = 290;
const MAX_HZ: u64 = 6_000_000_000;
const RBW_HZ: u32 = 30_000;

#[derive(Clone, Copy)]
pub(super) struct Survey {
    start_hz: u64,
    stop_hz: u64,
    step_hz: u64,
    points: u64,
    pub(super) windows: u64,
}

impl Survey {
    fn new(start_hz: u64, stop_hz: u64, step_hz: u64, rbw_hz: u32, ultra: bool) -> Result<Self> {
        if start_hz < 100_000
            || stop_hz > MAX_HZ
            || start_hz >= stop_hz
            || !matches!(step_hz, 30_000 | 100_000 | 1_000_000)
            || !(stop_hz - start_hz).is_multiple_of(step_hz)
            || rbw_hz != RBW_HZ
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
            points,
            windows: points.div_ceil(WINDOW_POINTS),
        })
    }

    pub(super) fn ultra(self) -> bool {
        self.stop_hz > 800_000_000
    }

    /// Only a prompt-terminated, ordered subset of this exact window is
    /// eligible for one fresh scan. Never combine rows across attempts.
    pub(super) fn is_short_window(self, window: ReceiveConfig, hz: &[u64]) -> bool {
        !hz.is_empty()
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
            rbw_hz: RBW_HZ,
        }
    }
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

    pub(super) async fn poll_survey(&mut self, plan: Survey) -> Result<SpectrumSample> {
        self.prepare().await?;
        let index = self.sequence % plan.windows;
        let pass = self.sequence / plan.windows + 1;
        let config = plan.window(index);
        let mut sample = self.poll_window(config, false).await?;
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
            let plan = Survey::new(start, stop, step, RBW_HZ, stop > 800_000_000).unwrap();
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
