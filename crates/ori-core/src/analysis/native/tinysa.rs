//! Hook for the five native tinySA laboratory measurements. Each kernel takes
//! the `raw_document` source and the applied RBW in Hz and returns an object.
//! `None` keeps the Python worker.

use crate::Core;
use ori_control::MeasurementMethod;
use ori_monitoring::analysis::Result;
use serde_json::Value;

pub(crate) type Measurement = fn(source: &Value, rbw_hz: f64) -> Result<Value>;

const METHODS: [MeasurementMethod; 5] = [
    MeasurementMethod::Peak,
    MeasurementMethod::OccupiedBandwidth,
    MeasurementMethod::Bandwidth3Db,
    MeasurementMethod::Centroid,
    MeasurementMethod::ChannelPower,
];

fn kernel(method: MeasurementMethod) -> Option<Measurement> {
    match method {
        MeasurementMethod::Peak
        | MeasurementMethod::OccupiedBandwidth
        | MeasurementMethod::Bandwidth3Db
        | MeasurementMethod::Centroid
        | MeasurementMethod::ChannelPower => None,
    }
}

pub(crate) fn measurement(core: &Core, method: MeasurementMethod) -> Option<Measurement> {
    kernel(method).filter(|_| super::enabled(core))
}

/// The controller has one availability flag, so partial sets stay on the worker.
pub(crate) fn measurements_available(core: &Core) -> bool {
    core.config.analysis_worker.is_some()
        || METHODS
            .into_iter()
            .all(|method| measurement(core, method).is_some())
}
