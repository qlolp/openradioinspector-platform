//! Replay a single survey in acquisition order. One raw JSON sweep per input
//! line. Only complete passes contribute to the result. Embedded priority
//! checks do not count as independent visits. No sample or identity is logged.
//! Usage: site_guard_replay [learn [margin_db]] [--redacted-single-stream]
//!                         [--score-after N] < survey.ndjson
//! Sound counts denote eligible transitions/windows, not client playback.
//!
//! For an equal scoring interval, use --score-after 30 with both 12 and 30.
//! Each run learns from its first `learn` passes. Subsequent passes through
//! N are checked but their detector states and events are discarded. Both
//! detectors therefore enter pass N+1 with fresh confirmation histories.
//!
//! The redacted option accepts only the archive's model/firmware identity,
//! with no deviceid at all. It requires identical, nonempty session and
//! stream identifiers throughout. It cannot prove physical device continuity.
use ori_monitoring::{
    field_guard::{site_step, step},
    smart_guard::Tracker,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    ffi::OsString,
    io::{self, BufRead, Read, Write},
    process::ExitCode,
};

const USAGE: &str = "usage: site_guard_replay [learn=4..30|90|170 [margin_db=3..30]] [--score-after N] [--redacted-single-stream]";

#[derive(Clone, Copy)]
struct Options {
    learn: u32,
    margin: f64,
    score_after: u64,
    redacted: bool,
}

fn options(args: impl IntoIterator<Item = OsString>) -> Result<Options, String> {
    let mut args = args.into_iter();
    let (mut learn, mut margin, mut after) = (None, None, None);
    let mut redacted = false;
    while let Some(arg) = args.next() {
        match arg.to_str().ok_or(USAGE)? {
            "--redacted-single-stream" if !redacted => redacted = true,
            "--score-after" if after.is_none() => {
                after = Some(
                    args.next()
                        .and_then(|x| x.to_str()?.parse::<u64>().ok())
                        .ok_or(USAGE)?,
                );
            }
            word if learn.is_none() => learn = Some(word.parse::<u32>().map_err(|_| USAGE)?),
            word if margin.is_none() => margin = Some(word.parse::<f64>().map_err(|_| USAGE)?),
            _ => return Err(USAGE.into()),
        }
    }
    let learn = learn.unwrap_or(12);
    let margin = margin.unwrap_or(15.);
    let score_after = after.unwrap_or(u64::from(learn));
    if !matches!(learn, 4..=30 | 90 | 170)
        || !(3.0..=30.).contains(&margin)
        || score_after < u64::from(learn)
    {
        return Err(USAGE.into());
    }
    Ok(Options {
        learn,
        margin,
        score_after,
        redacted,
    })
}

#[derive(Deserialize, PartialEq)]
struct ArchiveSource {
    session_id: String,
    stream_id: String,
    settings: ArchiveSettings,
}

#[derive(Deserialize, PartialEq)]
struct ArchiveSettings {
    device_identity: RedactedIdentity,
    receive_profile: String,
    simulated: Option<bool>,
    adapter: Option<String>,
}

// Strictly match the archived shape. Reject present device IDs (even null
// or empty), mixed identities, duplicate ID keys and other representations.
#[derive(Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct RedactedIdentity {
    info: String,
    firmware: String,
}

fn for_offline_comparison(raw: &str, first: &mut Option<ArchiveSource>) -> Option<String> {
    let source = serde_json::from_str::<ArchiveSource>(raw).ok()?;
    let identity = &source.settings.device_identity;
    if [
        &source.session_id,
        &source.stream_id,
        &identity.info,
        &identity.firmware,
    ]
    .iter()
    .any(|v| v.trim().is_empty() || v.contains('\0'))
        || first.as_ref().is_some_and(|seen| *seen != source)
    {
        return None;
    }
    if first.is_none() {
        *first = Some(source);
    }
    let mut data: Value = serde_json::from_str(raw).ok()?;
    // A local, non-identifying marker used solely for the per-window signature.
    // The original input, measured samples and all production paths are untouched.
    data.get_mut("settings")?
        .get_mut("device_identity")?
        .as_object_mut()?
        .insert(
            "deviceid".into(),
            Value::from("offline-redacted-single-stream"),
        );
    Some(data.to_string())
}

#[derive(Deserialize)]
struct Sweep {
    frequencies_hz: Vec<u64>,
    levels: Vec<f64>,
    settings: Settings,
}

#[derive(Deserialize)]
struct Settings {
    scan_index: usize,
    scan_total: usize,
    scan_pass: u64,
    rbw_requested_hz: u32,
}

#[derive(Default)]
struct Window {
    legacy: Option<String>,
    site: Option<String>,
    tracker: Tracker,
}

#[derive(Default, Serialize)]
struct Counts {
    events: BTreeMap<String, u64>,
    sound_events: u64,
    sound_windows: u64,
}

impl Counts {
    fn record(&mut self, events: &[Value], legacy: bool) -> Result<(), String> {
        let mut audible = 0;
        for event in events {
            let kind = event["kind"].as_str().ok_or("invalid transition")?;
            *self.events.entry(kind.to_string()).or_default() += 1;
            let notify = if legacy {
                matches!(kind, "new" | "gone")
            } else {
                event["sound"].as_bool().ok_or("invalid sound flag")?
            };
            audible += u64::from(notify);
        }
        self.sound_events += audible;
        self.sound_windows += u64::from(audible > 0);
        Ok(())
    }

    fn merge(&mut self, other: &mut Self) {
        let temp = std::mem::take(other);
        for (key, count) in temp.events {
            *self.events.entry(key).or_default() += count;
        }
        self.sound_events += temp.sound_events;
        self.sound_windows += temp.sound_windows;
    }
}

#[derive(Default, Serialize)]
struct Summary {
    passes: u64,
    sweeps: u64,
    score_after: u64,
    scored_passes: u64,
    scored_sweeps: u64,
    redacted_single_stream: bool,
    ignored_tail: usize,
    legacy: Option<Counts>,
    smart: Counts,
}

fn replay(mut input: impl BufRead, config: Options) -> Result<Summary, String> {
    let Options {
        learn,
        margin,
        score_after,
        redacted,
    } = config;
    let mut source = None;
    let mut summary = Summary {
        legacy: (learn <= 30).then(Counts::default),
        score_after,
        redacted_single_stream: redacted,
        ..Summary::default()
    };
    let mut windows = Vec::new();
    let mut legacy = Counts::default();
    let mut smart = Counts::default();
    let mut line = String::new();
    let mut last_hz = 0;
    loop {
        let line_no = summary.sweeps + summary.ignored_tail as u64 + 1;
        let invalid = || format!("line {line_no}: invalid or incompatible sweep");
        line.clear();
        if input
            .by_ref()
            .take(512 * 1024 + 3)
            .read_line(&mut line)
            .map_err(|_| invalid())?
            == 0
        {
            break;
        }
        let raw = line
            .strip_suffix("\r\n")
            .or_else(|| line.strip_suffix('\n'))
            .unwrap_or(&line);
        if raw.len() > 512 * 1024 {
            return Err(invalid());
        }
        let frame: Sweep = serde_json::from_str(raw).map_err(|_| invalid())?;
        let patched;
        let raw = if redacted {
            patched = for_offline_comparison(raw, &mut source).ok_or_else(invalid)?;
            &patched
        } else {
            raw
        };
        let s = frame.settings;
        if windows.is_empty() && (1..=690).contains(&s.scan_total) {
            windows.resize_with(s.scan_total, Window::default);
        }
        if windows.is_empty()
            || s.scan_total != windows.len()
            || s.scan_index != summary.ignored_tail
            || s.scan_pass != summary.passes + 1
            || frame.frequencies_hz.first().is_none_or(|&hz| hz <= last_hz)
        {
            return Err(invalid());
        }
        let w = &mut windows[s.scan_index];
        let score = s.scan_pass > score_after;
        let advance = s.scan_pass <= u64::from(learn) || score;
        if summary.legacy.is_some() {
            let reply = step(w.legacy.as_deref(), raw, learn, margin).map_err(|_| invalid())?;
            let report: Value = serde_json::from_str(&reply).map_err(|_| invalid())?;
            if score {
                legacy.record(report["events"].as_array().ok_or_else(invalid)?, true)?;
            }
            if advance {
                w.legacy = Some(report["state"].to_string());
            }
        }
        let reply = site_step(w.site.as_deref(), raw, learn, margin).map_err(|_| invalid())?;
        let report: Value = serde_json::from_str(&reply).map_err(|_| invalid())?;
        if score {
            let events = w.tracker.update(
                s.scan_pass,
                &frame.frequencies_hz,
                &frame.levels,
                &report["state"]["bins"],
                s.rbw_requested_hz,
            );
            smart.record(&events, false)?;
        }
        if advance {
            w.site = Some(report["state"].to_string());
        }
        last_hz = *frame.frequencies_hz.last().ok_or_else(invalid)?;
        summary.ignored_tail += 1;
        if summary.ignored_tail == s.scan_total {
            summary.sweeps += s.scan_total as u64;
            summary.passes += 1;
            if score {
                summary.scored_sweeps += s.scan_total as u64;
                summary.scored_passes += 1;
            }
            summary.ignored_tail = 0;
            last_hz = 0;
            if let Some(counts) = &mut summary.legacy {
                counts.merge(&mut legacy);
            }
            summary.smart.merge(&mut smart);
        }
    }
    if summary.scored_passes == 0 {
        return Err("need training and at least one complete scoring pass".into());
    }
    Ok(summary)
}

fn run() -> Result<(), String> {
    let summary = replay(io::stdin().lock(), options(std::env::args_os().skip(1))?)?;
    let json = serde_json::to_string(&summary).map_err(|_| "invalid summary")?;
    writeln!(io::stdout().lock(), "{json}").map_err(|_| "output error".into())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("{message}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn opts(args: &str) -> Options {
        options(args.split_whitespace().map(OsString::from)).unwrap()
    }

    fn sample(pass: u64, index: u64, hit: bool) -> String {
        let hz = 1000 + index * 3000;
        let level = if hit { -50 } else { -100 };
        json!({"frequencies_hz":[hz,hz+1000,hz+2000],"levels":[-100,level,-100],"level_unit":"dBm",
            "settings":{"scan_index":index,"scan_total":2,"scan_pass":pass,"receive_profile":"test",
                        "device_identity":{"deviceid":"fixture-only"},"rbw_requested_hz":1000,"simulated":true}})
            .to_string()
    }

    #[test]
    fn only_complete_passes_and_separate_window_histories() {
        let mut data = (1..=8)
            .flat_map(|p| [sample(p, 0, matches!(p, 5 | 7 | 8)), sample(p, 1, p == 6)])
            .collect::<Vec<_>>();
        data.push(sample(9, 0, false));
        let out = replay(data.join("\r\n").as_bytes(), opts("4 15")).unwrap();
        assert_eq!(out.passes, 8);
        assert_eq!(out.sweeps, 16);
        assert_eq!(out.ignored_tail, 1);
        assert_eq!(out.legacy.as_ref().unwrap().sound_events, 3);
        assert_eq!(out.smart.sound_windows, 1);
        assert_eq!(out.smart.events["confirmed"], 1);
        assert!(
            !serde_json::to_string(&out)
                .unwrap()
                .contains("fixture-only")
        );
    }

    #[test]
    fn gaps_duplicates_and_bad_records_do_not_expose_input() {
        for next in [
            sample(1, 0, false),
            sample(2, 1, false),
            "private".to_string(),
        ] {
            let data = sample(1, 0, false) + "\n" + &next;
            assert_eq!(
                replay(data.as_bytes(), opts("4 15")).err().as_deref(),
                Some("line 2: invalid or incompatible sweep")
            );
        }
    }

    fn redacted(p: u64, i: u64) -> Value {
        let mut row: Value = serde_json::from_str(&sample(p, i, p >= 5)).unwrap();
        row["session_id"] = json!("private-session");
        row["stream_id"] = json!("private-stream");
        row["settings"]["device_identity"] = json!({"info":"model","firmware":"test-version"});
        row
    }

    #[test]
    fn redacted_input_requires_explicit_flag_and_never_exposes_ids() {
        let data = (1..=7)
            .flat_map(|p| [redacted(p, 0), redacted(p, 1)])
            .map(|v| v.to_string())
            .collect::<Vec<_>>()
            .join("\n");
        assert!(replay(data.as_bytes(), opts("4")).is_err());
        let out = replay(data.as_bytes(), opts("--redacted-single-stream 4")).unwrap();
        assert!(out.redacted_single_stream);
        assert_eq!(out.smart.sound_events, 2);
        assert_eq!(out.scored_sweeps, 6);
        let summary = serde_json::to_string(&out).unwrap();
        for marker in [
            "private",
            "offline-redacted-single-stream",
            "test-version",
            "model",
        ] {
            assert!(!summary.contains(marker));
        }
    }

    #[test]
    fn public_and_redacted_identities_cannot_mix_even_across_windows() {
        for (path, replacement) in [
            ("/session_id", json!("foreign")),
            ("/stream_id", json!("foreign")),
            ("/session_id", json!(" ")),
            ("/stream_id", Value::Null),
            ("/settings/device_identity/info", json!("changed")),
            ("/settings/device_identity/firmware", json!("changed")),
            (
                "/settings/device_identity",
                json!(["model", "test-version"]),
            ),
            (
                "/settings/device_identity",
                json!({"info":"model","firmware":"test-version","deviceid":null}),
            ),
            (
                "/settings/device_identity",
                json!({"info":"model","firmware":"test-version","deviceid":"secret"}),
            ),
        ] {
            let mut next = redacted(1, 1);
            *next.pointer_mut(path).unwrap() = replacement;
            let data = format!("{}\n{}", redacted(1, 0), next);
            assert_eq!(
                replay(data.as_bytes(), opts("4 --redacted-single-stream"))
                    .err()
                    .as_deref(),
                Some("line 2: invalid or incompatible sweep")
            );
        }
    }

    #[test]
    fn equal_tail_starts_with_empty_confirmation_history_and_validates_skipped_rows() {
        let mut rows = (1..=31)
            .flat_map(|p| [sample(p, 0, p >= 29), sample(p, 1, false)])
            .collect::<Vec<_>>();
        let short = opts("12 15 --score-after 30");
        let out = replay(rows.join("\n").as_bytes(), short).unwrap();
        assert_eq!((out.scored_passes, out.scored_sweeps), (1, 2));
        assert_eq!(out.smart.events, BTreeMap::from([("new".into(), 1)]));
        assert_eq!(out.smart.sound_events, 0);
        assert_eq!(
            out.legacy.unwrap().events,
            BTreeMap::from([("new".into(), 1)])
        );
        let long = replay(rows.join("\n").as_bytes(), opts("--score-after 30 30 15")).unwrap();
        assert_eq!(long.scored_sweeps, out.scored_sweeps);
        assert!(long.smart.events.is_empty());
        rows[30] = rows[30].replace("fixture-only", "changed");
        assert_eq!(
            replay(rows.join("\n").as_bytes(), short).err().as_deref(),
            Some("line 31: invalid or incompatible sweep")
        );
    }

    #[test]
    fn refuse_bad_or_ambiguous_options() {
        for args in [
            "30 --score-after 12",
            "--score-after",
            "--score-after 30 --score-after 40",
            "--redacted-single-stream --redacted-single-stream",
            "--unknown",
            "12 15 30",
        ] {
            assert!(options(args.split_whitespace().map(OsString::from)).is_err());
        }
    }
}
