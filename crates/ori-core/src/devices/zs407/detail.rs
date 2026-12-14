//! A follow-up belongs to the triggering event, never to the reference
//! or visit history. The same actor completes it before the archive batch.
use super::{Guard, policy};
use crate::devices::Worker;
use ori_instruments::{SpectrumSample, TinySaActor, TinySaReply, TinySaRequest};
use serde_json::{Value, json};
use std::sync::Arc;

const STEP: u64 = 30_000;

#[derive(Debug, PartialEq)]
struct Target {
    event: usize,
    hz: u64,
}

fn candidate(smart: &Value) -> Option<Target> {
    let mut best = None;
    for (index, event) in smart["events"].as_array()?.iter().enumerate() {
        let lane = if event["priority_scan"] == true {
            &smart["priority"]
        } else {
            smart
        };
        if lane["window_unstable"] != false {
            continue;
        }
        let rank = match event["kind"].as_str() {
            Some("rule") => 4,
            Some("persistent" | "confirmed" | "changed") => 3,
            Some("repeat") => 2,
            Some("new") => 1,
            _ => continue,
        };
        let (Some(hz), Some(level), Some(limit)) = (
            event["hz"].as_u64(),
            event["level_dbm"].as_f64(),
            event["threshold_dbm"].as_f64(),
        ) else {
            continue;
        };
        if !(100_000..=6_000_000_000).contains(&hz) || level < limit {
            continue;
        }
        let score = (rank, level - limit);
        if best.as_ref().is_none_or(|(old, _)| score > *old) {
            best = Some((score, Target { event: index, hz }));
        }
    }
    best.map(|(_, target)| target)
}

impl Guard {
    // Budget by the position in the regular pass, including when an
    // interleaved priority visit supplied the triggering measurement.
    fn available_slot(&self) -> Option<(u64, u64)> {
        let total = self.windows.len() as u64;
        let slot = (
            self.committed / total,
            (self.committed % total) / total.div_ceil(3),
        );
        (self.plan.step_hz == 599_990
            && slot.0 >= self.required()
            && self.last_detail != Some(slot))
        .then_some(slot)
    }

    pub(in crate::devices) async fn follow_up(
        &mut self,
        worker: &Arc<Worker>,
        actor: &TinySaActor,
        parent: &SpectrumSample,
        settings: &mut Value,
    ) {
        let (Some(slot), Some(site)) = (self.available_slot(), self.site.as_ref()) else {
            return;
        };
        let Some(target) = candidate(&settings["smart_guard"]) else {
            return;
        };
        if worker.live().is_err() {
            return;
        }
        let owner = worker.clone();
        let request = actor.enqueue_guarded(
            TinySaRequest::PollZs407Detail {
                target_hz: target.hz,
            },
            move || {
                owner
                    .live()
                    .map_err(|_| ori_instruments::InstrumentError::PolicyDenied)
            },
        );
        let reply = match request {
            Ok(pending) => pending.result().await.ok(),
            Err(_) => None,
        };
        // Preserve the completed parent even when the supplemental exchange
        // fails. A tainted connection cannot start another ordinary scan.
        let observation = match reply {
            Some(TinySaReply::Spectrum(sample)) => evidence(&sample, parent, target.hz),
            _ => None,
        };
        attach(settings, target, observation, &site.config.rules);
        self.pending
            .as_mut()
            .expect("prepared overview")
            .detail_slot = Some(slot);
    }
}

fn evidence(
    sample: &SpectrumSample,
    parent: &SpectrumSample,
    target: u64,
) -> Option<(Value, Value)> {
    if sample.interval.started_at < parent.interval.ended_at {
        return None;
    }
    let mut raw = ori_instruments::zs407_detail_settings(sample, target)?;
    let mut detail =
        ori_monitoring::detail::analyze(target, &sample.frequencies_hz, &sample.levels);
    if detail["status"] == "unavailable" {
        return None;
    }
    detail["ended_at"] = raw["interval"]["ended_at"].clone();
    raw["version"] = json!(1);
    raw["target_hz"] = json!(target);
    raw["step_hz"] = json!(STEP);
    raw["measurement_qualification"] = ori_guard::measurement_qualification(
        Some("tinysa-serial"),
        *sample.frequencies_hz.first()?,
        *sample.frequencies_hz.last()?,
    );
    Some((raw, detail))
}

fn attach(
    settings: &mut Value,
    target: Target,
    observation: Option<(Value, Value)>,
    rules: &[policy::Rule],
) {
    let event = &mut settings["smart_guard"]["events"][target.event];
    let Some((mut raw, detail)) = observation else {
        event["detail"] = json!({"version":1,"step_hz":STEP,"status":"unavailable"});
        return;
    };
    raw["event_id"] = event["id"].clone();
    policy::refine(event, &detail, rules);
    event["detail"] = detail;
    settings["detail_scan"] = raw;
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::devices::zs407::Plan;

    #[test]
    fn schedule_limits_each_third_and_resets_after_a_complete_pass() {
        let mut guard = Guard::new(Plan {
            start_hz: 100_000,
            stop_hz: 6_000_000_000,
            step_hz: 599_990,
            rbw_hz: 850_000,
            ultra: true,
            learn: 4,
            margin_db: 15,
        });
        let mut visits = Vec::new();
        for sequence in 0..210 {
            guard.committed = sequence;
            if let Some(slot) = guard.available_slot() {
                visits.push(sequence);
                guard.last_detail = Some(slot);
            }
        }
        assert_eq!(visits, [140, 152, 164, 175, 187, 199]);
        guard.plan.step_hz = 100_000;
        assert!(guard.available_slot().is_none());
    }

    #[test]
    fn only_actual_rises_in_stable_lanes_compete_by_urgency_then_margin() {
        let mut smart = json!({"window_unstable":false,"priority":{"window_unstable":true},
        "events":[
            {"kind":"gone","hz":100000,"level_dbm":-60,"threshold_dbm":-80},
            {"kind":"new","hz":100000,"level_dbm":-49,"threshold_dbm":-80},
            {"kind":"new","hz":200000,"level_dbm":-50,"threshold_dbm":-90},
            {"kind":"rule","hz":300000,"level_dbm":-60,"threshold_dbm":-60,"priority_scan":true},
            {"kind":"confirmed","hz":400000,"level_dbm":-63,"threshold_dbm":-62}
        ]});
        assert_eq!(
            candidate(&smart),
            Some(Target {
                event: 2,
                hz: 200000
            })
        );
        smart["events"][4]["level_dbm"] = json!(-60);
        assert_eq!(candidate(&smart).unwrap().event, 4);
        smart["window_unstable"] = json!(true);
        assert_eq!(candidate(&smart), None);
        smart["priority"]["window_unstable"] = json!(false);
        assert_eq!(candidate(&smart).unwrap().event, 3);
        smart["events"][3]["kind"] = json!("resolved");
        assert_eq!(candidate(&smart), None);
    }

    #[test]
    fn a_failed_follow_up_keeps_the_original_alarm_and_has_no_raw_trace() {
        let original = json!({"id":"w7-a","kind":"rule","sound":true,"hits":1,
            "hz":101000000,"priority":"alarm","rule":"test"});
        let mut data = json!({"smart_guard":{"events":[original]}});
        attach(
            &mut data,
            Target {
                event: 0,
                hz: 101000000,
            },
            None,
            &[],
        );
        assert!(data.get("detail_scan").is_none());
        let event = &mut data["smart_guard"]["events"][0];
        let detail = event.as_object_mut().unwrap().remove("detail").unwrap();
        assert_eq!(
            detail,
            json!({"version":1,"step_hz":30000,"status":"unavailable"})
        );
        assert_eq!(*event, original);
    }
}
