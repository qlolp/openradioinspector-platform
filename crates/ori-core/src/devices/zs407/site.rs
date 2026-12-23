//! Optional site policy on the live ZS407 stream. Neither the client nor a
//! second worker owns the radio. All state changes are staged until SQLite
//! commits the raw measurement, both journals and (once) the frozen reference.
use super::{
    Archive, DeviceError, DeviceResult, DeviceStream, Guard, Mutation, Plan,
    policy::{Policy, Rule, valid_rules},
};
use ori_monitoring::smart_guard::Tracker;
use serde::Deserialize;
use serde_json::{Value, json};

const KIND: &str = "zs407-reference-v1";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Config {
    version: u8,
    site: String,
    reference: String,
    pub(super) reuse: bool,
    pub(super) rules: Vec<Rule>,
    pub(super) priority_hz: Option<u64>,
}

impl Config {
    pub(super) fn read(stream: &DeviceStream, plan: Plan) -> DeviceResult<Option<Self>> {
        let Some(value) = stream
            .settings
            .as_ref()
            .and_then(|s| s.get("zs407_monitor"))
        else {
            return Ok(None);
        };
        let cfg: Self = serde_json::from_value(value.clone())
            .map_err(|_| DeviceError::Invalid("Некорректный профиль места ZS407".into()))?;
        cfg.validate(plan)?;
        Ok(Some(cfg))
    }
    fn validate(&self, p: Plan) -> DeviceResult<()> {
        let uuid = self.reference.len() == 36
            && self.reference.bytes().enumerate().all(|(i, b)| {
                if matches!(i, 8 | 13 | 18 | 23) {
                    b == b'-'
                } else {
                    b.is_ascii_hexdigit()
                }
            });
        let valid_grid = self.rules.iter().all(|r| {
            r.start_hz >= p.start_hz
                && r.stop_hz <= p.stop_hz
                && p.start_hz + (r.start_hz - p.start_hz).div_ceil(p.step_hz) * p.step_hz
                    <= r.stop_hz
        });
        if !uuid
            || self.version != 1
            || self.site.is_empty()
            || self.site.trim() != self.site
            || self.site.chars().count() > 64
            || self.site.chars().any(char::is_control)
            || !valid_rules(&self.rules)
            || !valid_grid
            || (p.stop_hz - p.start_hz) / p.step_hz > 10_000
            || self
                .priority_hz
                .is_some_and(|hz| p.step_hz != 599_990 || !(p.start_hz..=p.stop_hz).contains(&hz))
        {
            return Err(DeviceError::Invalid(
                "Проверьте место, эталон и попадание правил в сетку обзора (до 10 001 точки)"
                    .into(),
            ));
        }
        Ok(())
    }
}

fn key(plan: Plan) -> Value {
    json!([
        plan.start_hz,
        plan.stop_hz,
        plan.step_hz,
        plan.rbw_hz,
        plan.ultra,
        plan.learn,
        plan.margin_db
    ])
}

#[derive(Clone, Default)]
struct Lane {
    tracker: Tracker,
    policy: Policy,
    quality: Value,
    shifts: u8,
    unstable: bool,
    visits: u64,
}
pub(super) struct Next {
    main: Lane,
    extra: Option<(usize, Lane)>,
}

struct Sample<'a> {
    index: usize,
    hz: &'a [u64],
    levels: &'a [f64],
    bins: &'a Value,
    extra: bool,
}
pub(super) struct Site {
    pub(super) config: Config,
    lanes: Vec<Lane>,
}

fn bad_reference() -> DeviceError {
    DeviceError::Invalid("Эталон не найден, несовместим или неполон. Выберите другую версию или начните новое обучение.".into())
}

impl Site {
    pub(super) async fn load(
        config: Config,
        plan: Plan,
        archive: &Archive,
        windows: &mut [Option<String>],
    ) -> DeviceResult<Self> {
        let known = archive.monitoring(KIND, &config.reference).await?;
        if !config.reuse && known.is_some() {
            return Err(DeviceError::Invalid(
                "Фон уже сохранён. Используйте повторный визит или создайте новую версию.".into(),
            ));
        }
        let mut lanes = vec![Lane::default(); windows.len()];
        if config.reuse {
            let saved = known.ok_or_else(bad_reference)?;
            let frozen = saved["windows"].as_array().ok_or_else(bad_reference)?;
            if saved["site"] != config.site
                || saved["plan"] != key(plan)
                || frozen.len() != windows.len()
            {
                return Err(bad_reference());
            }
            for (i, record) in frozen.iter().enumerate() {
                let state = &record["state"];
                let bins = state["bins"].as_array().ok_or_else(bad_reference)?;
                let (cfg, _) = ori_instruments::zs407_survey_window(
                    plan.start_hz,
                    plan.stop_hz,
                    plan.step_hz,
                    plan.rbw_hz,
                    plan.ultra,
                    i as u64,
                )
                .map_err(|_| bad_reference())?;
                if bins.len() != cfg.points as usize
                    || bins.iter().any(|b| b["high"] != 0 || b["low"] != 0)
                    || record["quality"]["visits"] != plan.learn
                {
                    return Err(bad_reference());
                }
                lanes[i].quality = record["quality"].clone();
                lanes[i].unstable = record["quality"]["unstable"]
                    .as_bool()
                    .ok_or_else(bad_reference)?;
                // field_guard checks the full device/settings/grid digest for
                // each window before a single sample can enter the tracker.
                windows[i] = Some(state.to_string());
            }
        }
        Ok(Self { config, lanes })
    }

    pub(super) fn reference(&self, g: &Guard, sweep: &Value) -> Option<Mutation> {
        let pending = g.pending.as_ref()?;
        if self.config.reuse || g.committed + 1 != g.required() * self.lanes.len() as u64 {
            return None;
        }
        let mut rows = Vec::with_capacity(self.lanes.len());
        for (i, lane) in self.lanes.iter().enumerate() {
            let (state, quality) = if i == pending.index {
                (&pending.state, &pending.site.as_ref()?.main.quality)
            } else {
                (g.windows[i].as_ref()?, &lane.quality)
            };
            let frozen: Value =
                serde_json::from_str(state).expect("validated internal Field state");
            rows.push(json!({"state":frozen,"quality":quality}));
        }
        Some(Mutation::Monitoring {
            kind: KIND.into(),
            value: json!({
                "id":self.config.reference,"created_at":sweep["interval"]["ended_at"],
                "site":self.config.site,"plan":key(g.plan),"windows":rows,
                "session_id":sweep["session_id"],"stream_id":sweep["stream_id"]
            }),
        })
    }

    /// Every visit to this particular window advances its own rule and
    /// tracking history exactly once. Supplemental scans start after learning
    /// and never count toward the 35 regular windows in an overview pass.
    fn observe(&self, g: &Guard, lane: &mut Lane, sample: Sample<'_>) -> DeviceResult<Vec<Value>> {
        let Sample {
            index,
            hz,
            levels,
            bins,
            extra,
        } = sample;
        lane.visits += 1;
        let required = g.required();
        let mut events = Vec::new();
        if (self.config.reuse || lane.visits > required) && !lane.unstable {
            events = lane
                .tracker
                .update(lane.visits, hz, levels, bins, g.plan.rbw_hz);
        }
        lane.policy.apply(
            &self.config.rules,
            lane.visits,
            hz,
            levels,
            g.plan.rbw_hz,
            &mut events,
        );
        let accelerated = self.config.priority_hz.is_some_and(|target| {
            let bin = (target - g.plan.start_hz + g.plan.step_hz / 2) / g.plan.step_hz;
            let point = g.plan.start_hz + bin * g.plan.step_hz;
            hz.contains(&point)
        });
        for e in &mut events {
            let id = e["id"].as_str().ok_or_else(bad_reference)?;
            e["id"] = json!(format!("w{index}-{id}"));
            let first = e["first_pass"].as_u64().ok_or_else(bad_reference)?;
            if accelerated && first > required {
                e["first_pass"] = json!(required + (first - required).div_ceil(4));
            }
            if extra {
                e["priority_scan"] = json!(true);
            }
        }
        Ok(events)
    }

    pub(super) fn next(
        &self,
        g: &Guard,
        raw: &Value,
        settings: &mut Value,
        report: &Value,
        index: usize,
    ) -> DeviceResult<Next> {
        let total = self.lanes.len() as u64;
        let pass = g.committed / total + 1;
        let required = g.required();
        let completed = ((g.committed + 1) / total).min(required);
        let mut lane = self.lanes[index].clone();
        let hz = Vec::<u64>::deserialize(&raw["frequencies_hz"]).map_err(|_| bad_reference())?;
        let levels = Vec::<f64>::deserialize(&raw["levels"]).map_err(|_| bad_reference())?;
        let bins = &report["state"]["bins"];
        let centers: Vec<f64> = bins
            .as_array()
            .ok_or_else(bad_reference)?
            .iter()
            .map(|b| b["center"].as_f64().ok_or_else(bad_reference))
            .collect::<DeviceResult<_>>()?;
        if let Some(quality) = report.get("quality") {
            lane.quality = quality.clone();
            lane.unstable = quality["unstable"] == true;
        }
        if self.config.reuse && pass <= required {
            let changed = levels
                .iter()
                .zip(&centers)
                .filter(|(v, c)| (*v - *c).abs() > 6.)
                .count();
            lane.shifts += u8::from(changed * 4 >= hz.len());
            lane.unstable |= lane.shifts >= 2;
        }
        let unstable = self
            .lanes
            .iter()
            .enumerate()
            .filter(|(j, w)| {
                if *j == index {
                    lane.unstable
                } else {
                    w.unstable
                }
            })
            .count();
        let phase = if completed < required {
            if self.config.reuse {
                "checking"
            } else {
                "learning"
            }
        } else if unstable > 0 {
            "partial"
        } else {
            "armed"
        };
        let mut extra = None;
        let mut events = Vec::new();
        let mut smart = json!({"version":1,"site":self.config.site,"reuse":self.config.reuse,
            "required":required,"completed":completed,"phase":phase,"unstable":unstable,
            "window_unstable":lane.unstable,"reference_dbm":centers});
        if let Some(peaks) = lane.quality.get("reference_peaks") {
            smart["reference_peaks"] = peaks.clone();
        }
        if let Some(scan) = settings.get("priority_scan") {
            let target = self.config.priority_hz.ok_or_else(bad_reference)?;
            let idx = scan["index"].as_u64().ok_or_else(bad_reference)? as usize;
            let freq =
                Vec::<u64>::deserialize(&scan["frequencies_hz"]).map_err(|_| bad_reference())?;
            let extra_levels =
                Vec::<f64>::deserialize(&scan["levels"]).map_err(|_| bad_reference())?;
            if idx == index || pass <= required || freq.len() != extra_levels.len() {
                return Err(bad_reference());
            }
            let (k, &measured) = freq
                .iter()
                .enumerate()
                .min_by_key(|(_, f)| (f.abs_diff(target), std::cmp::Reverse(**f)))
                .ok_or_else(bad_reference)?;
            let state = g
                .windows
                .get(idx)
                .and_then(Option::as_ref)
                .ok_or_else(bad_reference)?;
            let reference: Value = serde_json::from_str(state).map_err(|_| bad_reference())?;
            let threshold = reference["bins"][k]["rise"]
                .as_f64()
                .ok_or_else(bad_reference)?;
            let level = scan["levels"][k].as_f64().ok_or_else(bad_reference)?;
            let mut second = self.lanes[idx].clone();
            let extra_bins = &reference["bins"];
            let reference_dbm: Vec<f64> = extra_bins
                .as_array()
                .ok_or_else(bad_reference)?
                .iter()
                .map(|b| b["center"].as_f64().ok_or_else(bad_reference))
                .collect::<DeviceResult<_>>()?;
            events = self.observe(
                g,
                &mut second,
                Sample {
                    index: idx,
                    hz: &freq,
                    levels: &extra_levels,
                    bins: extra_bins,
                    extra: true,
                },
            )?;
            smart["priority"] = json!({"hz":measured,"level_dbm":level,"threshold_dbm":threshold,
                "exceeded":!second.unstable && level>=threshold,"ended_at":scan["interval"]["ended_at"],
                "window_unstable":second.unstable, "reference_dbm":reference_dbm});
            extra = Some((idx, second));
        }
        events.extend(self.observe(
            g,
            &mut lane,
            Sample {
                index,
                hz: &hz,
                levels: &levels,
                bins,
                extra: false,
            },
        )?);
        smart["events"] = Value::Array(events);
        settings["smart_guard"] = smart;
        Ok(Next { main: lane, extra })
    }
    pub(super) fn commit(&mut self, index: usize, next: Next) {
        self.lanes[index] = next.main;
        if let Some((i, lane)) = next.extra {
            self.lanes[i] = lane;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn priority_hits_have_their_own_source_and_share_a_single_visit_history() {
        let plan = Plan {
            start_hz: 100_000,
            stop_hz: 6_000_000_000,
            step_hz: 599_990,
            rbw_hz: 850_000,
            ultra: true,
            learn: 4,
            margin_db: 15,
        };
        let config:Config=serde_json::from_value(json!({
            "version":1,"site":"Test","reference":"aaaa1111-2222-3333-4444-555555555555","reuse":false,
            "priority_hz":100_000,
            "rules":[{"kind":"immediate","name":"test ceiling","start_hz":100_000,"stop_hz":100_000,"limit_dbm":-60.}]
        })).unwrap();
        config.validate(plan).unwrap();
        let (cfg, total) = plan.first().unwrap();
        let grid: Vec<u64> = (0..cfg.points as u64)
            .map(|i| cfg.start_hz + i * plan.step_hz)
            .collect();
        let baseline = vec![-100.; grid.len()];
        let bins = Value::Array(vec![
            json!({"rise":-85.,"center":-100.,"fall":null});
            grid.len()
        ]);
        let report = json!({"state":{"bins":bins}});
        let mut g = Guard::new(plan);
        g.windows[0] = Some(report["state"].to_string());
        let mut site = Site {
            config,
            lanes: vec![Lane::default(); total as usize],
        };
        for lane in &mut site.lanes {
            lane.visits = 4;
        }
        let raw = json!({"frequencies_hz":grid,"levels":baseline});
        g.committed = 4 * total;
        let ordinary = site.next(&g, &raw, &mut json!({}), &report, 0).unwrap();
        site.commit(0, ordinary);
        let mut levels = baseline.clone();
        levels[0] = -51.;
        let mut episode = Value::Null;
        for i in [9, 18, 27] {
            g.committed = 4 * total + i;
            let window = ori_instruments::zs407_survey_window(
                plan.start_hz,
                plan.stop_hz,
                plan.step_hz,
                plan.rbw_hz,
                true,
                i,
            )
            .unwrap()
            .0;
            let regular: Vec<_> = (0..window.points as u64)
                .map(|j| window.start_hz + j * plan.step_hz)
                .collect();
            let ordinary =
                json!({"frequencies_hz":regular,"levels":vec![-100.;window.points as usize]});
            let mut data = json!({"priority_scan":{"index":0,"levels":levels,"frequencies_hz":grid,
                "interval":{"ended_at":"2026-12-14T00:00:00Z"}}});
            let next = site
                .next(&g, &ordinary, &mut data, &report, i as usize)
                .unwrap();
            let smart = &data["smart_guard"];
            assert_eq!(smart["priority"]["exceeded"], true);
            assert_eq!(smart["priority"]["reference_dbm"][0], -100.);
            let events = smart["events"].as_array().unwrap();
            assert!(
                events
                    .iter()
                    .all(|e| e["priority_scan"] == true && e["first_pass"] == 5)
            );
            if i == 9 {
                assert!(
                    events
                        .iter()
                        .any(|e| e["kind"] == "rule" && e["sound"] == true)
                );
                episode = events.iter().find(|e| e["kind"] == "new").unwrap()["id"].clone();
            } else {
                assert!(events.iter().all(|e| e["sound"] == false));
                assert!(events.iter().any(|e| e["id"] == episode
                    && e["kind"] == if i == 18 { "repeat" } else { "persistent" }));
            }
            assert_eq!(site.lanes[0].visits, 4 + i / 9);
            site.commit(i as usize, next);
        }
        assert_eq!(site.lanes[0].visits, 8);
    }
}
