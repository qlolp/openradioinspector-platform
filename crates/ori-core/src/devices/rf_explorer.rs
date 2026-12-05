use super::{DeviceError, DeviceResult, transport::OwnedTransport};
use ori_contracts::{DeviceRole, DeviceStream, JSONObject};
use ori_instruments::{
    CancellationHandle, ExecutionCheck, IoLimits, RfExplorer, RfExplorerDetectorPolicy,
};
use serde_json::{Value, json};
use std::sync::Mutex;

pub(super) const ADAPTER: &str = "rf-explorer-3g-serial";
pub(super) enum ReceivePlan {
    Restore(String, String),
    Window(Option<(u64, u64)>, RfExplorerDetectorPolicy),
    Survey(Option<(u64, u64)>, RfExplorerDetectorPolicy),
}

pub(super) fn receive_plan(
    stream: &DeviceStream,
    settings: &JSONObject,
) -> DeviceResult<ReceivePlan> {
    if stream.role != DeviceRole::SpectrumAnalyzer || stream.level_unit != "dBm" {
        return Err(DeviceError::Invalid(
            "RF Explorer requires a spectrum_analyzer stream in dBm".into(),
        ));
    }
    if stream
        .port
        .as_deref()
        .is_none_or(|port| port.trim().is_empty() || port.contains('\0') || port.contains("://"))
    {
        return Err(DeviceError::Invalid(
            "Explicit RF Explorer serial port required".into(),
        ));
    }
    for key in settings.keys() {
        if !matches!(
            key.as_str(),
            "adapter"
                | "expected_usb_identity"
                | "restore_profile"
                | "baud"
                | "detector"
                | "start_hz"
                | "stop_hz"
                | "survey_step_hz"
                | "period_s"
                | "max_consecutive_errors"
        ) {
            return Err(DeviceError::Invalid(format!(
                "Unsupported RF Explorer setting: {key}"
            )));
        }
    }
    if settings.get("period_s").is_some_and(|v| !v.is_number()) {
        return Err(DeviceError::Invalid(
            "RF Explorer period_s must be a number".into(),
        ));
    }
    if let Some(saved) = settings.get("restore_profile") {
        let fields = saved.get("configuration_readback").and_then(Value::as_str);
        let usb = saved.get("usb_identity").and_then(Value::as_str);
        if saved.as_object().map(|o| o.len()) != Some(2)
            || settings.keys().any(|k| {
                matches!(
                    k.as_str(),
                    "detector" | "start_hz" | "stop_hz" | "survey_step_hz"
                )
            })
            || fields.is_none_or(|s| s.len() > 100)
            || usb.is_none_or(|s| s.is_empty() || s.len() > 256)
        {
            return Err(DeviceError::Invalid(
                "Invalid exclusive RF Explorer restore profile".into(),
            ));
        }
        return Ok(ReceivePlan::Restore(
            fields.unwrap().into(),
            usb.unwrap().into(),
        ));
    }
    let detector = match settings.get("detector") {
        None => RfExplorerDetectorPolicy::FollowDevice,
        Some(value) if value == "normal" => RfExplorerDetectorPolicy::Normal,
        Some(_) => {
            return Err(DeviceError::Invalid(
                "RF Explorer detector selection supports normal".into(),
            ));
        }
    };
    let window = match (settings.get("start_hz"), settings.get("stop_hz")) {
        (None, None) => None,
        (Some(start), Some(stop)) => Some(start.as_u64().zip(stop.as_u64()).ok_or_else(|| {
            DeviceError::Invalid("RF Explorer window endpoints must be integer Hz".into())
        })?),
        _ => {
            return Err(DeviceError::Invalid(
                "Supply both RF Explorer window endpoints in integer Hz".into(),
            ));
        }
    };
    if let Some(step) = settings.get("survey_step_hz") {
        if step.as_u64() != Some(10_000) {
            return Err(DeviceError::Invalid(
                "RF Explorer survey_step_hz must be 10000".into(),
            ));
        }
        ori_instruments::validate_rf_explorer_survey_bounds(window)
            .map_err(|error| DeviceError::Invalid(error.to_string()))?;
        Ok(ReceivePlan::Survey(window, detector))
    } else {
        ori_instruments::validate_rf_explorer_window(window)
            .map_err(|error| DeviceError::Invalid(error.to_string()))?;
        Ok(ReceivePlan::Window(window, detector))
    }
}

/// The stream worker owns acquisition. Other tasks can inspect its cached
/// readback or cancel an in-flight read without borrowing the serial handle.
pub(super) struct Connection {
    driver: tokio::sync::Mutex<Option<RfExplorer<OwnedTransport>>>,
    usb_identity: Option<String>,
    pub cancel: CancellationHandle,
    status: Mutex<Value>,
}
impl Connection {
    pub fn new(
        io: OwnedTransport,
        plan: ReceivePlan,
        limits: IoLimits,
        usb_identity: Option<String>,
    ) -> DeviceResult<Self> {
        let driver = match plan {
            ReceivePlan::Restore(fields, expected) => {
                if usb_identity.as_deref() != Some(expected.as_str()) {
                    return Err(DeviceError::Invalid(
                        "RF Explorer restore differs at usb_identity; same USB serial required"
                            .into(),
                    ));
                }
                RfExplorer::new_restore(io, &fields, limits)?
            }
            ReceivePlan::Window(bounds, policy) => {
                RfExplorer::new(io, bounds, limits)?.with_detector_policy(policy)
            }
            ReceivePlan::Survey(bounds, policy) => {
                RfExplorer::new_survey(io, bounds, limits)?.with_detector_policy(policy)
            }
        };
        Ok(Self {
            usb_identity,
            cancel: driver.cancellation_handle(),
            status: Mutex::new(driver.status()),
            driver: tokio::sync::Mutex::new(Some(driver)),
        })
    }
    pub fn current(&self) -> Value {
        self.status
            .lock()
            .expect("RF Explorer status poisoned")
            .clone()
    }
    fn cache(&self, driver: &RfExplorer<OwnedTransport>) {
        *self.status.lock().expect("RF Explorer status poisoned") = driver.status();
    }
    pub async fn prepare(&self, check: ExecutionCheck) -> DeviceResult<()> {
        let mut slot = self.driver.lock().await;
        let driver = slot.as_mut().ok_or(DeviceError::Closed)?;
        let result = driver.prepare_checked(check).await;
        self.cache(driver);
        if matches!(result, Err(ori_instruments::InstrumentError::Timeout))
            && driver.c0_timed_out_without_reply()
        {
            return Err(DeviceError::Worker(
                "После запроса конфигурации C0 ядро не получило ни одного байта от RF Explorer. Проверьте питание прибора, выбранный USB-порт и настройку скорости 500000 бод."
                    .into(),
            ));
        }
        Ok(result?)
    }
    pub async fn poll(
        &self,
        stream: &DeviceStream,
        instance: &str,
        period: std::time::Duration,
        check: ExecutionCheck,
    ) -> DeviceResult<Value> {
        let mut slot = self.driver.lock().await;
        let driver = slot.as_mut().ok_or(DeviceError::Closed)?;
        let result = if period.is_zero() {
            driver.poll_checked(check).await
        } else {
            driver.poll_latest_checked(check).await
        };
        self.cache(driver);
        let mut sample = result?;
        if let Some(id) = &self.usb_identity {
            sample.settings["usb_identity"] = json!(id);
        }
        if let Some(survey) = sample.settings.get_mut("survey") {
            let pass = survey["pass"].as_u64().ok_or_else(|| {
                DeviceError::Worker("Missing RF Explorer survey pass number".into())
            })?;
            survey["pass_id"] = json!(format!("{instance}-{pass}"));
        }
        Ok(
            json!({"id":crate::new_id(), "session_id":stream.session_id, "stream_id":stream.id,
            "frequencies_hz":sample.frequencies_hz, "levels":sample.levels, "level_unit":sample.level_unit,
            "settings":sample.settings, "interval":sample.interval}),
        )
    }
    pub async fn close(&self) -> DeviceResult<()> {
        if let Some(mut driver) = self.driver.lock().await.take() {
            let result = driver.close().await;
            self.cache(&driver);
            result?;
        }
        Ok(())
    }
}
