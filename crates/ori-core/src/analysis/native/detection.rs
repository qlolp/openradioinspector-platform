//! Native automatic detection (`automatic_detection_regions`). The caller owns
//! admission and revalidation. `None` keeps the Python worker.

use crate::Core;
use ori_automation::{DetectedRegion, DetectionRequest};
use ori_monitoring::analysis::{Error, Result};

pub(crate) type Detector = fn(&DetectionRequest) -> Result<Vec<DetectedRegion>>;

const DETECTOR: Option<Detector> = Some(detect);

fn detect(request: &DetectionRequest) -> Result<Vec<DetectedRegion>> {
    ori_automation::detect_regions(request)
        .map_err(|error| Error::new(error.status, error.code, error.message))
}

pub(crate) fn detector(core: &Core) -> Option<Detector> {
    DETECTOR.filter(|_| super::enabled(core))
}
