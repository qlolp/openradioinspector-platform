//! Sensor streams run in ordinary workers but live outside `session.streams`,
//! so the baseline session and worker routes never show them.
use super::*;
use ori_contracts::JSONObject;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SensorRequest {
    session_id: String,
    adapter: String,
    device: Option<String>,
    port: Option<String>,
    #[serde(default)]
    settings: JSONObject,
}

fn carrier(record: &Value) -> DeviceStream {
    let text = |key: &str| record[key].as_str().unwrap_or_default().to_owned();
    let mut settings: JSONObject = record["settings"]
        .as_object()
        .map(|map| map.clone().into_iter().collect())
        .unwrap_or_default();
    settings.insert("adapter".into(), record["adapter"].clone());
    DeviceStream {
        capabilities: None,
        device: text("device"),
        id: text("id"),
        level_unit: text("unit"),
        port: record["port"].as_str().map(str::to_owned),
        role: DeviceRole::Sensor,
        session_id: text("session_id"),
        settings: Some(settings),
        state: Some("disconnected".into()),
        extra: JSONObject::new(),
    }
}

impl DeviceManager {
    /// Validate a request and build the record the archive stores.
    pub(crate) fn sensor_record(&self, payload: Value) -> DeviceResult<Value> {
        let request: SensorRequest = serde_json::from_value(payload)
            .map_err(|e| DeviceError::Invalid(format!("Invalid sensor stream: {e}")))?;
        let driver = self
            .driver(&request.adapter)
            .filter(|d| d.descriptor().role == DriverRole::Sensor)
            .ok_or_else(|| {
                DeviceError::Unsupported(format!("Unknown sensor driver: {}", request.adapter))
            })?;
        let descriptor = driver.descriptor();
        if request.settings.contains_key("adapter") {
            return Err(DeviceError::Invalid("Pass adapter outside settings".into()));
        }
        simulator::period(&request.settings)?;
        simulator::integer(&request.settings, "max_consecutive_errors", 3, 1, 100)?;
        let mut record = json!({
            "id": crate::new_id(),
            "session_id": request.session_id,
            "role": "sensor",
            "device": request.device.unwrap_or_else(|| descriptor.title.clone()),
            "adapter": descriptor.id,
            "unit": descriptor.unit,
            "simulated": descriptor.simulated,
            "created_at": crate::utc_now(),
            "settings": request.settings,
        });
        if let Some(port) = request.port {
            record["port"] = json!(port);
        }
        driver.validate(&carrier(&record))?;
        Ok(record)
    }

    pub(in crate::devices) async fn sensor_carrier(
        &self,
        session: &str,
        id: &str,
    ) -> DeviceResult<Option<DeviceStream>> {
        Ok(self
            .archive
            .sensor_stream(id)
            .await?
            .filter(|record| record["session_id"] == session)
            .map(|record| carrier(&record)))
    }

    pub(in crate::devices) async fn sensor_carriers(
        &self,
        session: &str,
    ) -> DeviceResult<Vec<DeviceStream>> {
        let records = self
            .archive
            .sensor_streams(Some(session), ori_archive::SENSOR_STREAM_LIMIT)
            .await?;
        Ok(records.iter().map(carrier).collect())
    }

    pub(crate) fn sensor_worker(&self, record: &Value) -> DeviceResult<WorkerStatus> {
        let stream = carrier(record);
        let worker = self
            .registry
            .lock()
            .map_err(|_| DeviceError::Closed)?
            .workers
            .get(&Target::new(&stream.session_id, &stream.id))
            .cloned();
        Ok(worker.map_or_else(|| WorkerStatus::idle(&stream), |w| w.snapshot()))
    }
}
