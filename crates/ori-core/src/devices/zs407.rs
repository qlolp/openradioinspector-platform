//! Per-worker reference. Only complete, durably archived windows advance it.
//! The original instrument identity is used for matching only, never published.
use super::{
    DeviceError, DeviceResult, DeviceRole, DeviceStream, EventDraft, ReceiveConfig, Session,
    zs407_rx,
};
use ori_archive::{Archive, Mutation};
use serde::Deserialize;
use serde_json::{Value, json};
mod detail;
mod policy;
mod site;

#[derive(Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Plan {
    pub start_hz: u64,
    pub stop_hz: u64,
    pub step_hz: u64,
    pub rbw_hz: u32,
    pub ultra: bool,
    learn: u32,
    margin_db: u32,
}

impl Plan {
    pub(super) fn read(stream: &DeviceStream) -> DeviceResult<Option<Self>> {
        let Some(s) = stream.settings.as_ref() else {
            return Ok(None);
        };
        let Some(raw) = s.get("zs407_survey") else {
            if s.contains_key("zs407_monitor") {
                return Err(DeviceError::Invalid("Нужен план обзора ZS407".into()));
            }
            return Ok(None);
        };
        if !zs407_rx(stream)
            || stream.role != DeviceRole::SpectrumAnalyzer
            || stream.level_unit != "dBm"
            || s.keys().any(|key| {
                !matches!(
                    key.as_str(),
                    "adapter"
                        | "receive_profile"
                        | "zs407_survey"
                        | "zs407_monitor"
                        | "period_s"
                        | "baud"
                        | "max_consecutive_errors"
                )
            })
        {
            return Err(DeviceError::Invalid("ZS407 survey requires a dedicated raw tinysa-serial input and a single frequency plan".into()));
        }
        let plan: Self = serde_json::from_value(raw.clone())
            .map_err(|_| DeviceError::Invalid("Invalid zs407_survey fields".into()))?;
        let extended = s.contains_key("zs407_monitor") && matches!(plan.learn, 90 | 170);
        if (!(4..=30).contains(&plan.learn) && !extended) || !(3..=30).contains(&plan.margin_db) {
            return Err(DeviceError::Invalid(
                "ZS407 requires 4–30 learning passes and 3–30 dB margin".into(),
            ));
        }
        plan.first()?;
        site::Config::read(stream, plan)?;
        Ok(Some(plan))
    }

    pub(super) fn first(self) -> DeviceResult<(ReceiveConfig, u64)> {
        ori_instruments::zs407_survey_window(
            self.start_hz,
            self.stop_hz,
            self.step_hz,
            self.rbw_hz,
            self.ultra,
            0,
        )
        .map_err(|e| DeviceError::Invalid(e.to_string()))
    }

    pub(super) fn for_session(
        stream: &DeviceStream,
        session: &Session,
        live: bool,
    ) -> DeviceResult<Option<Self>> {
        let plan = Self::read(stream)?;
        if plan.is_some()
            && (!live
                || session.streams.len() != 1
                || session.metadata.as_ref().is_some_and(|s| {
                    s.contains_key("duty_plan") || s.get("replay") == Some(&Value::Bool(true))
                }))
        {
            return Err(DeviceError::Invalid(
                "A ZS407 survey requires a single live input outside a duty plan".into(),
            ));
        }
        Ok(plan)
    }
}

struct Pending {
    index: usize,
    state: String,
    count: u64,
    site: Option<site::Next>,
    detail_slot: Option<(u64, u64)>,
}
pub(super) struct Guard {
    plan: Plan,
    windows: Vec<Option<String>>,
    committed: u64,
    count: u64,
    pending: Option<Pending>,
    site: Option<site::Site>,
    last_detail: Option<(u64, u64)>,
}
impl Guard {
    pub(super) fn new(plan: Plan) -> Self {
        let (_, total) = plan.first().expect("validated ZS407 plan");
        Self {
            plan,
            windows: vec![None; total as usize],
            committed: 0,
            count: 0,
            pending: None,
            site: None,
            last_detail: None,
        }
    }
    pub(super) async fn load(
        plan: Plan,
        stream: &DeviceStream,
        archive: &Archive,
    ) -> DeviceResult<Self> {
        let mut guard = Self::new(plan);
        if let Some(config) = site::Config::read(stream, plan)? {
            guard.site = Some(site::Site::load(config, plan, archive, &mut guard.windows).await?);
        }
        Ok(guard)
    }
    pub(super) fn priority(&self) -> Option<u64> {
        self.site.as_ref()?.config.priority_hz
    }
    pub(super) fn required(&self) -> u64 {
        if self.site.as_ref().is_some_and(|s| s.config.reuse) {
            3
        } else {
            self.plan.learn as u64
        }
    }
    pub(super) fn prepare(&mut self, raw: &Value, settings: &mut Value) -> DeviceResult<()> {
        let total = self.windows.len() as u64;
        let index = self.committed % total;
        let pass = self.committed / total + 1;
        if self.pending.is_some()
            || settings["sequence"] != self.committed + 1
            || settings["scan_index"] != index
            || settings["scan_total"] != total
            || settings["scan_pass"] != pass
        {
            return Err(DeviceError::Worker(
                "Unexpected ZS407 survey sequence".into(),
            ));
        }
        let index = index as usize;
        let learn = self.plan.learn;
        let margin = self.plan.margin_db;
        let step = if self.site.is_some() {
            ori_monitoring::field_guard::site_step
        } else {
            ori_monitoring::field_guard::step
        };
        let result = step(
            self.windows[index].as_deref(),
            &raw.to_string(),
            learn,
            f64::from(margin),
        )
        .map_err(DeviceError::Worker)?;
        let mut report: Value = serde_json::from_str(&result)
            .map_err(|_| DeviceError::Worker("Invalid ZS407 guard report".into()))?;
        let required = self.required();
        let completed = ((self.committed + 1) / total).min(required);
        let armed = completed >= required;
        let site = self
            .site
            .as_ref()
            .map(|s| s.next(self, raw, settings, &report, index))
            .transpose()?;
        let events = if armed {
            report["events"].take()
        } else {
            json!([])
        };
        let thresholds = if armed {
            report["thresholds_dbm"].take()
        } else {
            json!([])
        };
        let count = self.count + events.as_array().expect("guard event list").len() as u64;
        settings["field_guard"] = json!({
            "version":1,"learn":learn,"margin_db":margin,"completed":completed,"armed":armed,
            "thresholds_dbm":thresholds,"events":events,"count":count
        });
        self.pending = Some(Pending {
            index,
            state: report["state"].to_string(),
            count,
            site,
            detail_slot: None,
        });
        Ok(())
    }
    pub(super) fn mutations(&self, stream: &DeviceStream, sweep: &Value) -> Vec<Mutation> {
        let mut changes = Vec::new();
        for (key, kind) in [
            ("field_guard", "zs407.guard"),
            ("smart_guard", "zs407.smart"),
        ] {
            if let Some(event) = Self::event(stream, sweep, key, kind) {
                changes.push(Mutation::Event(event));
            }
        }
        if let Some(site) = self.site.as_ref()
            && let Some(record) = site.reference(self, sweep)
        {
            changes.push(record);
        }
        changes
    }
    fn event(stream: &DeviceStream, sweep: &Value, key: &str, kind: &str) -> Option<EventDraft> {
        let settings = &sweep["settings"];
        let events = settings[key]["events"].as_array()?;
        if events.is_empty() {
            return None;
        }
        let mut payload = json!({
            "stream_id":stream.id,"sweep_id":sweep["id"],"ended_at":sweep["interval"]["ended_at"],
            "pass":settings["scan_pass"],"window":settings["scan_index"].as_u64()?+1,"events":events
        });
        if key == "smart_guard" {
            payload["site"] = settings[key]["site"].clone();
            payload["phase"] = settings[key]["phase"].clone();
            if events.iter().any(|event| event["priority_scan"] == true) {
                payload["priority_window"] =
                    json!(settings["priority_scan"]["index"].as_u64()? + 1);
                payload["priority_ended_at"] =
                    settings["priority_scan"]["interval"]["ended_at"].clone();
            }
        }
        Some(EventDraft::now(
            kind,
            Some(stream.session_id.clone()),
            payload,
        ))
    }
    pub(super) fn commit(&mut self) {
        let pending = self.pending.take().expect("prepared ZS407 window");
        if let (Some(s), Some(next)) = (&mut self.site, pending.site) {
            s.commit(pending.index, next);
        }
        self.windows[pending.index] = Some(pending.state);
        self.last_detail = pending.detail_slot.or(self.last_detail);
        self.count = pending.count;
        self.committed += 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn plan() -> Plan {
        Plan {
            start_hz: 88_000_000,
            stop_hz: 118_000_000,
            step_hz: 100_000,
            rbw_hz: 30_000,
            ultra: false,
            learn: 4,
            margin_db: 15,
        }
    }
    fn window(sequence: u64, peak: bool) -> (Value, Value) {
        let plan = plan();
        let index = (sequence - 1) % 2;
        let (cfg, _) = ori_instruments::zs407_survey_window(
            plan.start_hz,
            plan.stop_hz,
            plan.step_hz,
            plan.rbw_hz,
            false,
            index,
        )
        .unwrap();
        let grid: Vec<_> = (0..u64::from(cfg.points))
            .map(|j| cfg.start_hz + j * plan.step_hz)
            .collect();
        let mut levels = vec![if index == 0 { -100. } else { -80. }; grid.len()];
        if peak {
            levels[4] = -50.;
        }
        let settings = json!({"scan_index":index,"scan_total":2,"scan_pass":(sequence-1)/2+1,"sequence":sequence});
        let raw = json!({"frequencies_hz":grid,"level_unit":"dBm","levels":levels,
            "settings":{"device_identity":{"deviceid":"synthetic"},"receive_profile":ori_instruments::ZS407_RECEIVE_PROFILE,
            "rbw_requested_hz":plan.rbw_hz,"instrument_settings":cfg}});
        (raw, settings)
    }
    #[test]
    fn only_the_last_committed_window_arms_the_whole_survey() {
        let mut guard = Guard::new(plan());
        for sequence in 1..=10 {
            let (raw, mut settings) = window(sequence, sequence == 9);
            guard.prepare(&raw, &mut settings).unwrap();
            let g = &settings["field_guard"];
            assert_eq!(guard.committed, sequence - 1);
            assert_eq!(g["completed"], (sequence / 2).min(4));
            assert_eq!(g["armed"], sequence >= 8);
            if sequence < 8 {
                assert_eq!(g["thresholds_dbm"], json!([]));
            } else {
                assert_eq!(
                    g["thresholds_dbm"][4],
                    if sequence % 2 == 0 { -65. } else { -85. }
                );
            }
            if sequence == 9 {
                assert_eq!(g["events"][0]["kind"], "new");
            } else {
                assert_eq!(g["events"], json!([]));
            }
            assert_eq!(g["count"], u64::from(sequence >= 9));
            guard.commit();
        }
    }
    #[test]
    fn missing_or_uncommitted_window_never_advances_the_reference() {
        let mut guard = Guard::new(plan());
        let (raw, mut skipped) = window(2, false);
        assert!(guard.prepare(&raw, &mut skipped).is_err());
        let (first, mut settings) = window(1, false);
        guard.prepare(&first, &mut settings).unwrap();
        assert!(guard.prepare(&raw, &mut skipped).is_err());
        assert_eq!(guard.committed, 0);
        assert!(guard.windows.iter().all(Option::is_none));
        guard.commit();
        guard.prepare(&raw, &mut skipped).unwrap();
        assert_eq!(skipped["field_guard"]["count"], 0);
        guard.commit();
        let (mut changed, mut settings) = window(3, true);
        changed["settings"]["device_identity"]["deviceid"] = json!("another");
        assert!(guard.prepare(&changed, &mut settings).is_err());
        assert_eq!(guard.committed, 2);
        assert!(guard.pending.is_none());
    }
}
