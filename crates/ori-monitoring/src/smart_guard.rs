//! Episode tracking for a single calibrated measurement window. This is a
//! second, non-destructive view over the frozen Field reference. It never
//! consumes the Field transition stream as a substitute for measurements.
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
struct Bin {
    center: f64,
    rise: f64,
    fall: Option<f64>,
}

#[derive(Clone, Copy)]
struct Peak {
    start: usize,
    stop: usize,
    peak: usize,
}

// One contiguous region per observation. Anchor matching below prevents a
// long sequence of single-step shifts from walking across the entire band.
fn peaks(n: usize, active: impl Fn(usize) -> bool, score: impl Fn(usize) -> f64) -> Vec<Peak> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < n {
        if !active(i) {
            i += 1;
            continue;
        }
        let start = i;
        let mut peak = i;
        while i < n && active(i) {
            if score(i) > score(peak) {
                peak = i;
            }
            i += 1;
        }
        out.push(Peak {
            start,
            stop: i - 1,
            peak,
        });
    }
    out
}

#[derive(Clone)]
struct Episode {
    anchor: Peak,
    last: Peak,
    first: u64,
    mask: u8,
    stage: u8,
}

#[derive(Clone, Copy, Default)]
struct Watch {
    first: u64,
    absent: u8,
    gone: bool,
    restored: u8,
    masked: bool,
}

/// Use a separate instance for every survey window and live run. Clone prior
/// to evaluation, publishing the new state only after the sweep is committed.
#[derive(Clone, Default)]
pub struct Tracker {
    pass: u64,
    visits: u8,
    hz: Vec<u64>,
    rbw: u32,
    bins: Vec<Bin>,
    episodes: Vec<Episode>,
    controls: Vec<(Peak, Watch)>,
    reception: bool,
}

struct Frame<'a> {
    pass: u64,
    visits: u8,
    hz: &'a [u64],
    levels: &'a [f64],
    bins: &'a [Bin],
    rbw: u32,
}

impl Frame<'_> {
    fn close(&self, a: usize, b: usize) -> bool {
        a.abs_diff(b) <= 1 && self.hz[a].abs_diff(self.hz[b]) <= u64::from(self.rbw)
    }

    fn event(&self, kind: &str, peak: Peak, first: u64, anchor: usize, mask: u8) -> Value {
        let i = peak.peak;
        let (priority, sound) = match kind {
            "confirmed" | "persistent" | "gone" | "reception" => ("review", true),
            "repeat" | "masked" => ("review", false),
            _ => ("info", false),
        };
        let reference = match kind {
            "gone" | "returned" | "masked" | "reception" => "watch",
            _ => "rise",
        };
        let bin = self.bins[if reference == "watch" { anchor } else { i }];
        let threshold = if reference == "watch" {
            bin.fall.expect("known carrier") + if kind == "returned" { 3. } else { 0. }
        } else {
            bin.rise
        };
        json!({
            "id":format!("{reference}-{}-{first}",self.hz[anchor]),
            "kind":kind,"hz":self.hz[i],"start_hz":self.hz[peak.start],"stop_hz":self.hz[peak.stop],
            "level_dbm":self.levels[i],"reference_dbm":bin.center,"threshold_dbm":threshold,
            "hits":mask.count_ones(),"mask":mask,"visits":self.visits,"priority":priority,
            "sound":sound,"first_pass":first
        })
    }

    fn rises(&self, episodes: &mut Vec<Episode>, out: &mut Vec<Value>) {
        let found = peaks(
            self.hz.len(),
            |i| self.levels[i] >= self.bins[i].rise,
            |i| self.levels[i] - self.bins[i].center,
        );
        // Prefer direct overlap to a one-bin shift. Resolve collisions before
        // updating any history. A split peak cannot count twice for one track.
        let mut pairs = Vec::new();
        for (i, episode) in episodes.iter().enumerate() {
            let a = episode.anchor;
            for (j, &b) in found.iter().enumerate() {
                let overlap = a.start <= b.stop && b.start <= a.stop;
                let wa = a.stop - a.start + 1;
                let wb = b.stop - b.start + 1;
                if wa.max(wb) <= 2 * wa.min(wb) + 1 && (overlap || self.close(a.peak, b.peak)) {
                    pairs.push((
                        !overlap,
                        a.peak.abs_diff(b.peak),
                        episode.mask.trailing_zeros(),
                        i,
                        j,
                    ));
                }
            }
        }
        pairs.sort_unstable();
        let mut used = vec![false; found.len()];
        let mut taken = vec![false; episodes.len()];
        for (_, _, _, i, j) in pairs {
            if !taken[i] && !used[j] {
                used[j] = true;
                taken[i] = true;
                episodes[i].last = found[j];
            }
        }
        for (ep, hit) in episodes.iter_mut().zip(taken) {
            ep.mask = ((ep.mask << 1) | u8::from(hit)) & 15;
            let kind = if !hit {
                if ep.mask & 7 == 0 { "ended" } else { continue }
            } else if ep.stage < 3 && ep.mask.count_ones() >= 3 {
                ep.stage = 3;
                if ep.mask & 7 == 7 {
                    "persistent"
                } else {
                    "confirmed"
                }
            } else if ep.stage < 2 && (ep.mask & 7).count_ones() >= 2 {
                ep.stage = 2;
                "repeat"
            } else {
                continue;
            };
            out.push(self.event(kind, ep.last, ep.first, ep.anchor.peak, ep.mask));
        }
        episodes.retain(|ep| ep.mask & 7 != 0);
        for (region, matched) in found.into_iter().zip(used) {
            if !matched {
                episodes.push(Episode {
                    anchor: region,
                    last: region,
                    first: self.pass,
                    mask: 1,
                    stage: 1,
                });
                out.push(self.event("new", region, self.pass, region.peak, 1));
            }
        }
    }

    fn control(&self, peak: Peak) -> Condition {
        let i = peak.peak;
        let cut = self.bins[i].fall.expect("established control");
        let start = peak.start.saturating_sub(1);
        let stop = (peak.stop + 1).min(self.hz.len() - 1);
        let mut nearby: Vec<_> = (i.saturating_sub(8)..=(i + 8).min(self.hz.len() - 1))
            .filter(|&j| (j < peak.start || j > peak.stop) && self.bins[j].fall.is_none())
            .map(|j| self.levels[j])
            .collect();
        nearby.sort_unstable_by(f64::total_cmp);
        let floor = if nearby.len() >= 2 {
            (nearby[nearby.len() / 2] + nearby[(nearby.len() - 1) / 2]) / 2.
        } else {
            f64::NEG_INFINITY
        };
        let observed = (start..=stop)
            .filter(|&j| {
                (peak.start..=peak.stop).contains(&j)
                    || self.close(j, peak.start)
                    || self.close(j, peak.stop)
            })
            .max_by(|&a, &b| self.levels[a].total_cmp(&self.levels[b]))
            .expect("control contains its anchor");
        let best = self.levels[observed];
        if best > cut + 3. && best - floor >= 6. {
            Condition::Visible(observed)
        } else if floor >= cut - 3. && best - floor < 6. {
            Condition::Masked
        } else if best <= cut {
            Condition::Missing
        } else {
            Condition::Uncertain
        }
    }

    fn losses(&self, controls: &mut [(Peak, Watch)], reception: &mut bool, out: &mut Vec<Value>) {
        let states: Vec<_> = controls.iter().map(|(p, _)| self.control(*p)).collect();
        let down = states
            .iter()
            .filter(|s| matches!(s, Condition::Missing))
            .count();
        if down >= 3 && down * 4 >= controls.len() * 3 {
            if !*reception {
                let i = states
                    .iter()
                    .position(|s| matches!(s, Condition::Missing))
                    .expect("missing condition checked before index lookup");
                let p = controls[i].0;
                let mut event = self.event("reception", p, self.pass, p.peak, 1);
                event["affected"] = json!(down);
                out.push(event);
            }
            *reception = true;
            for (_, w) in controls {
                w.absent = 0;
                w.restored = 0;
            }
            return;
        }
        *reception = false;
        for ((peak, w), state) in controls.iter_mut().zip(states) {
            if !matches!(state, Condition::Visible(_)) {
                w.restored = 0;
            }
            if !matches!(state, Condition::Missing) {
                w.absent = 0;
            }
            if !matches!(state, Condition::Masked) {
                w.masked = false;
            }
            match state {
                Condition::Masked if !w.masked && !w.gone => {
                    w.masked = true;
                    out.push(self.event("masked", *peak, self.pass, peak.peak, 1));
                }
                Condition::Missing if !w.gone => {
                    if w.absent == 0 {
                        w.first = self.pass;
                    }
                    w.absent += 1;
                    if w.absent == 3 {
                        w.gone = true;
                        out.push(self.event("gone", *peak, w.first, peak.peak, 7));
                    }
                }
                Condition::Visible(observed) if w.gone => {
                    w.restored += 1;
                    if w.restored == 2 {
                        let restored = Peak {
                            start: peak.start.min(observed),
                            stop: peak.stop.max(observed),
                            peak: observed,
                        };
                        out.push(self.event("returned", restored, w.first, peak.peak, 3));
                        *w = Watch::default();
                    }
                }
                _ => {}
            }
        }
    }
}

enum Condition {
    Visible(usize),
    Missing,
    Masked,
    Uncertain,
}

impl Tracker {
    /// Pass numbers start at one. Supply `report.state.bins` from the Field
    /// reference and the associated complete, post-training measurement.
    /// Invalid windows are ignored, so a missing pass breaks all streaks.
    pub fn update(
        &mut self,
        pass: u64,
        hz: &[u64],
        levels: &[f64],
        bins: &Value,
        rbw: u32,
    ) -> Vec<Value> {
        if pass <= self.pass
            || !(2..=290).contains(&hz.len())
            || hz.len() != levels.len()
            || hz[0] == 0
            || hz.windows(2).any(|w| w[0] >= w[1])
            || rbw == 0
            || levels.iter().any(|x| !(-400.0..=200.0).contains(x))
            || bins.as_array().is_none_or(|b| b.len() != hz.len())
        {
            return vec![];
        }
        let Ok(profile) = Vec::<Bin>::deserialize(bins) else {
            return vec![];
        };
        if profile.iter().any(|b| {
            !(-400.0..=200.0).contains(&b.center)
                || b.rise <= b.center
                || b.fall.is_some_and(|v| v >= b.center)
        }) {
            return vec![];
        }
        if self.hz != hz || self.rbw != rbw || self.bins != profile || pass - self.pass != 1 {
            let controls = peaks(
                hz.len(),
                |i| profile[i].fall.is_some(),
                |i| profile[i].center,
            )
            .into_iter()
            .map(|p| (p, Watch::default()))
            .collect();
            *self = Self {
                hz: hz.to_owned(),
                bins: profile,
                rbw,
                controls,
                ..Self::default()
            };
        }
        self.pass = pass;
        self.visits = (self.visits + 1).min(4);
        let frame = Frame {
            pass,
            visits: self.visits,
            hz,
            levels,
            bins: &self.bins,
            rbw,
        };
        let mut events = vec![];
        frame.losses(&mut self.controls, &mut self.reception, &mut events);
        frame.rises(&mut self.episodes, &mut events);
        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const HZ: [u64; 9] = [100, 200, 300, 400, 500, 600, 700, 800, 900];
    const EMPTY: [f64; 9] = [-100.; 9];

    fn bins(watched: &[usize]) -> Value {
        let mut bins = vec![json!({"rise":-85.,"center":-100.,"fall":null}); HZ.len()];
        for &i in watched {
            bins[i] = json!({"rise":-35.,"center":-50.,"fall":-65.});
        }
        json!(bins)
    }

    fn levels(active: &[usize]) -> [f64; 9] {
        let mut samples = EMPTY;
        for &i in active {
            samples[i] = -50.;
        }
        samples
    }

    fn visit(tracker: &mut Tracker, p: u64, active: &[usize]) -> Vec<Value> {
        tracker.update(p, &HZ, &levels(active), &bins(&[]), 100)
    }

    #[test]
    fn one_event_across_drift_and_interruption_with_a_single_alert() {
        let mut t = Tracker::default();
        let e = visit(&mut t, 13, &[4]);
        assert_eq!(e[0]["kind"], "new");
        assert_eq!(e[0]["sound"], false);
        let id = &e[0]["id"];
        assert!(visit(&mut t, 14, &[]).is_empty());
        let repeat = visit(&mut t, 15, &[5]);
        assert_eq!(repeat[0]["id"], *id);
        assert_eq!(repeat[0]["kind"], "repeat");
        assert_eq!(repeat[0]["mask"], 5);
        assert_eq!(repeat[0]["sound"], false);
        let confirmed = visit(&mut t, 16, &[4]);
        assert_eq!(confirmed[0]["id"], *id);
        assert_eq!(confirmed[0]["kind"], "confirmed");
        assert_eq!(confirmed[0]["hits"], 3);
        assert_eq!(confirmed[0]["visits"], 4);
        assert_eq!(confirmed[0]["mask"], 11);
        assert_eq!(confirmed[0]["sound"], true);
        assert!(visit(&mut t, 17, &[4]).is_empty());
        assert!(visit(&mut t, 18, &[]).is_empty());
        assert!(visit(&mut t, 19, &[]).is_empty());
        let end = visit(&mut t, 20, &[]);
        assert_eq!(end[0]["kind"], "ended");
        assert_eq!(end[0]["id"], *id);
        assert_ne!(visit(&mut t, 21, &[4])[0]["id"], *id);
    }

    #[test]
    fn split_and_merge_cannot_double_count_one_observation() {
        let mut t = Tracker::default();
        let id = visit(&mut t, 1, &[3, 4, 5])[0]["id"].clone();
        let split = visit(&mut t, 2, &[3, 5]);
        assert_eq!(split.len(), 2);
        assert_eq!(split[0]["id"], id);
        assert_eq!(split[0]["kind"], "repeat");
        assert_eq!(split[1]["kind"], "new");
        let merged = visit(&mut t, 3, &[3, 4, 5]);
        assert_eq!(merged.len(), 1);
        assert_eq!(merged[0]["kind"], "persistent");
        assert_eq!(merged[0]["id"], id);
        assert_eq!(merged[0]["hits"], 3);
        assert_eq!(merged[0]["sound"], true);
    }

    #[test]
    fn no_linkage_to_distant_bins_or_an_overlapping_broad_rise() {
        let mut t = Tracker::default();
        let _ = visit(&mut t, 1, &[3]);
        assert_eq!(visit(&mut t, 2, &[4])[0]["kind"], "repeat");
        assert_eq!(visit(&mut t, 3, &[5])[0]["kind"], "new");
        assert_eq!(visit(&mut t, 4, &[2, 3, 4, 5, 6])[0]["kind"], "new");
        let mut narrow = Tracker::default();
        narrow.update(1, &HZ, &levels(&[4]), &bins(&[]), 30);
        let e = narrow.update(2, &HZ, &levels(&[5]), &bins(&[]), 30);
        assert_eq!(e[0]["kind"], "new");
    }

    #[test]
    fn duplicate_invalid_and_missing_visits_are_not_observations() {
        let mut t = Tracker::default();
        let _ = visit(&mut t, 1, &[4]);
        assert!(visit(&mut t, 1, &[4]).is_empty());
        assert!(t.update(2, &HZ, &[f64::NAN; 9], &bins(&[]), 100).is_empty());
        assert!(t.update(2, &HZ, &EMPTY, &Value::Null, 100).is_empty());
        let e = visit(&mut t, 3, &[4]);
        assert_eq!(e[0]["kind"], "new");
        assert_eq!(e[0]["first_pass"], 3);
        assert_eq!(e[0]["visits"], 1);
    }

    #[test]
    fn loss_needs_three_clean_misses_and_return_needs_two_visits() {
        let mut t = Tracker::default();
        let b = bins(&[4]);
        for p in 1..=3 {
            let e = t.update(p, &HZ, &levels(&[5]), &b, 100);
            assert!(!e.iter().any(|v| v["kind"] == "gone"));
        }
        for p in [4, 5, 7, 8] {
            let e = t.update(p, &HZ, &EMPTY, &b, 100);
            assert!(!e.iter().any(|v| v["kind"] == "gone"));
        }
        let lost = t.update(9, &HZ, &EMPTY, &b, 100);
        assert_eq!(lost[0]["kind"], "gone");
        assert_eq!(lost[0]["first_pass"], 7);
        assert_eq!(lost[0]["mask"], 7);
        assert!(t.update(10, &HZ, &levels(&[4]), &b, 100).is_empty());
        assert!(t.update(11, &HZ, &EMPTY, &b, 100).is_empty());
        assert!(t.update(12, &HZ, &levels(&[4]), &b, 100).is_empty());
        let back = t.update(13, &HZ, &levels(&[4]), &b, 100);
        assert_eq!(back[0]["kind"], "returned");
        assert_eq!(back[0]["id"], lost[0]["id"]);
        assert_eq!(back[0]["sound"], false);
    }

    #[test]
    fn shifted_return_cites_measured_peak_and_original_limit() {
        let mut t = Tracker::default();
        let b = bins(&[4]);
        for p in 1..=3 {
            t.update(p, &HZ, &EMPTY, &b, 100);
        }
        t.update(4, &HZ, &levels(&[5]), &b, 100);
        let events = t.update(5, &HZ, &levels(&[5]), &b, 100);
        let restored = events.iter().find(|e| e["kind"] == "returned").unwrap();
        assert_eq!(restored["hz"], HZ[5]);
        assert_eq!(restored["level_dbm"], -50.);
        assert_eq!(restored["threshold_dbm"], -62.);
        assert_eq!(restored["id"], "watch-500-1");
    }

    #[test]
    fn raised_floor_and_common_drop_are_not_individual_disappearances() {
        let mut t = Tracker::default();
        let b = bins(&[4]);
        let events = (1..=5)
            .flat_map(|p| t.update(p, &HZ, &[-66.; 9], &b, 100))
            .collect::<Vec<_>>();
        assert_eq!(events.iter().filter(|v| v["kind"] == "masked").count(), 1);
        assert!(!events.iter().any(|v| v["kind"] == "gone"));
        let b = bins(&[1, 4, 7]);
        let events = (6..=10)
            .flat_map(|p| t.update(p, &HZ, &EMPTY, &b, 100))
            .collect::<Vec<_>>();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["kind"], "reception");
        assert_eq!(events[0]["affected"], 3);
    }
}
