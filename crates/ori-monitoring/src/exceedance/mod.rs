//! Bit-exact ports of the period calculations that read every sweep against a
//! line of its own: `radioinspector.relative_period` and
//! `radioinspector.mask_period`, with the shared count of
//! `radioinspector.exceedance_period`.

mod builder;
mod kernel;
mod mask;
mod report;
mod request;

pub use mask::{checked_mask, mask_digest, mask_text, parse_spectral_mask};
pub use report::{render_mask, render_relative};
pub use request::{
    validate_mask_request, validate_relative_request, validate_threshold_parameters,
};

use crate::period::PeriodSweepInput;
use builder::Builder;
use builder::PeriodFinish;
use kernel::{KernelSweep, MaskLine};
use mask::mask_vertices;
use report::period_limits;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

pub const RELATIVE_METHOD: &str = "archive_relative_threshold_period";
pub const MASK_METHOD: &str = "archive_spectral_mask_period";
pub const DEFAULT_WINDOW_POINTS: i64 = 21;
pub const DEFAULT_MARGIN_DB: f64 = 6.0;
pub const MAX_KEPT_REGIONS: usize = 1000;
pub const MAX_SHOWN_RUNS: usize = 10;
pub const MAX_SHOWN_BINS: usize = 10;
pub const MAX_SHOWN_REGIONS: usize = 20;
pub const MAX_COMPARISON_POINTS: usize = 16_384;
pub const MAX_FREQUENCY_HZ: i64 = 9_007_199_254_740_991;
pub const MAX_MASK_BYTES: usize = 65_536;
pub const MAX_MASK_VERTICES: usize = 128;
pub const MAX_REFERENCE_NAME_LENGTH: usize = 80;

const TRACK_TEXT: &str = "От свипа к свипу сигнал не прослеживается: время на частоте и скачки частоты не моделировались, область превышения собирается внутри одного свипа.";
const RELATIVE_NO_SWEEPS: &str = "За период нет свипов: относительный порог не строится";
const MASK_NO_SWEEPS: &str = "За период нет свипов: маска не проверяется";
const RELATIVE_UNFIT: &str = "Свип {sweep} в архиве непригоден для относительного порога: {reason}";
const MASK_UNFIT: &str = "Свип {sweep} в архиве не проверяется по маске: {reason}";

const RELATIVE_REFERENCE: &str = "с локальным порогом своего свипа";
const MASK_REFERENCE: &str = "с линией заданной маски";
const BROAD_TEXT: &str = "Локальная медиана следует фону, но не доказывает, что фон — шум: сигнал шириной в окно или больше поднимает её сам и может порога не превысить.";
const EDGE_TEXT: &str = "Окно задаётся в отсчётах, а не в герцах, и у краёв сетки короче: неравномерный шаг сетки не учитывается, а медиана у краёв считается по меньшему числу отсчётов.";
const RELATIVE_SETTINGS: &str = "Настройки свипа различаются внутри {where}: порог считался по уровням, записанным при разных условиях измерения.";
const MASK_SETTINGS: &str = "Настройки свипа различаются внутри {where}: уровни сравнивались с маской при разных условиях измерения.";
const RELATIVE_RUNS: &str = "Сетка частот в периоде менялась: каждый участок считается со своим порогом, отсчёты одной частоты из разных участков не складываются.";
const MASK_RUNS: &str = "Сетка частот в периоде менялась: каждый участок считается со своей линией маски, отсчёты одной частоты из разных участков не складываются.";
const OPERATOR_TEXT: &str = "Маска задана оператором и не является нормативом: превышение её линии — не нарушение и не доказательство помехи.";
const KNOWN_TEXT: &str = "Маска различает частоты, а не владельцев: высокий предел над известной полосой скрывает и сторонний сигнал под ним.";
const CALIBRATION_TEXT: &str = "Пределы маски — абсолютные уровни: они предполагают тот же тракт, антенну и калибровку, при которых маска составлялась.";
const GRID_TEXT: &str = "Линия маски между вершинами интерполируется в dBm и считается на записанных частотах свипа: границы области — координаты соседних отсчётов, а не измеренная полоса сигнала.";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RelativeRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub window_points: i64,
    pub margin_db: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MaskRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub mask: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RelativeEnvelope {
    pub source: Value,
    pub window_points: i64,
    pub margin_db: f64,
    pub relative: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MaskEnvelope {
    pub source: Value,
    pub mask: Value,
    pub period: Value,
}

pub struct RelativeBuilder {
    window_points: i64,
    margin_db: f64,
    kernel: KernelSweep,
    inner: Builder,
}

impl RelativeBuilder {
    /// `add` refuses every sweep when `window_points` is not an odd number in 3..=101.
    pub fn new(window_points: i64, margin_db: f64) -> Self {
        Self {
            window_points,
            margin_db,
            kernel: KernelSweep::default(),
            inner: Builder::new(),
        }
    }

    pub fn add(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        let kernel = self
            .kernel
            .relative(item, self.window_points, self.margin_db)
            .map(|()| &self.kernel);
        self.inner.add(item, kernel, RELATIVE_UNFIT)
    }

    pub fn finish(
        self,
        start: Option<&str>,
        until: Option<&str>,
        boundary: u64,
        window_points: i64,
        margin_db: f64,
    ) -> Result<RelativeEnvelope, String> {
        let PeriodFinish {
            conditions,
            runs,
            registered,
            regions,
            peak,
            record,
        } = self
            .inner
            .finish(start, until, boundary, RELATIVE_NO_SWEEPS)?;
        let limits = period_limits(
            &conditions,
            &runs,
            &registered,
            RELATIVE_REFERENCE,
            &[
                ("broad", BROAD_TEXT),
                ("edges", EDGE_TEXT),
                ("tracking", TRACK_TEXT),
            ],
            RELATIVE_SETTINGS,
            RELATIVE_RUNS,
        );
        let source = json!({
            "session_id": conditions.session_id,
            "stream_id": conditions.stream_id,
            "from": conditions.from,
            "until": conditions.until,
            "boundary": boundary,
            "sweeps": conditions.sweeps,
            "record_sha256": record,
        });
        let relative = json!({
            "method": RELATIVE_METHOD,
            "source": source,
            "parameters": {
                "method": "rolling_median",
                "window_points": window_points,
                "margin_db": margin_db,
                "edge_policy": "clip",
                "comparison": "strictly_greater",
            },
            "conditions": conditions,
            "runs": runs,
            "registered": registered,
            "regions": regions,
            "peak": peak,
            "not_established": limits,
        });
        Ok(RelativeEnvelope {
            source,
            window_points,
            margin_db,
            relative,
        })
    }
}

pub struct MaskBuilder {
    mask: Value,
    line: MaskLine,
    kernel: KernelSweep,
    inner: Builder,
}

impl MaskBuilder {
    pub fn new(mask: Value) -> Result<Self, String> {
        let checked = checked_mask(&mask)?;
        let line = MaskLine::new(mask_vertices(&checked));
        Ok(Self {
            mask: checked,
            line,
            kernel: KernelSweep::default(),
            inner: Builder::new(),
        })
    }

    pub fn add(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        let kernel = self
            .kernel
            .mask(item, &mut self.line)
            .map(|()| &self.kernel);
        self.inner.add(item, kernel, MASK_UNFIT)
    }

    pub fn finish(
        self,
        start: Option<&str>,
        until: Option<&str>,
        boundary: u64,
    ) -> Result<MaskEnvelope, String> {
        let PeriodFinish {
            conditions,
            runs,
            registered,
            regions,
            peak,
            record,
        } = self.inner.finish(start, until, boundary, MASK_NO_SWEEPS)?;
        let limits = period_limits(
            &conditions,
            &runs,
            &registered,
            MASK_REFERENCE,
            &[
                ("operator_mask", OPERATOR_TEXT),
                ("known_band", KNOWN_TEXT),
                ("calibration", CALIBRATION_TEXT),
                ("grid", GRID_TEXT),
                ("tracking", TRACK_TEXT),
            ],
            MASK_SETTINGS,
            MASK_RUNS,
        );
        let digest = mask_digest(&self.mask)?;
        let source = json!({
            "session_id": conditions.session_id,
            "stream_id": conditions.stream_id,
            "from": conditions.from,
            "until": conditions.until,
            "boundary": boundary,
            "sweeps": conditions.sweeps,
            "record_sha256": record,
            "mask_sha256": digest,
        });
        let period = json!({
            "method": MASK_METHOD,
            "source": source,
            "conditions": conditions,
            "runs": runs,
            "registered": registered,
            "regions": regions,
            "peak": peak,
            "not_established": limits,
        });
        Ok(MaskEnvelope {
            source,
            mask: self.mask,
            period,
        })
    }
}
