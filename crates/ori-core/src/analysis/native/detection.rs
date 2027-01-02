//! Hook for native automatic detection (`automatic_detection_regions`).
//! `None` keeps the Python worker. The caller owns admission and revalidation.

use crate::Core;
use ori_automation::{DetectedRegion, DetectionRequest};
use ori_monitoring::analysis::Result;

pub(crate) type Detector = fn(&DetectionRequest) -> Result<Vec<DetectedRegion>>;

const DETECTOR: Option<Detector> = None;

pub(crate) fn detector(core: &Core) -> Option<Detector> {
    DETECTOR.filter(|_| super::enabled(core))
}
