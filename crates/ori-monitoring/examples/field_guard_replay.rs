//! Replay ordered raw sweeps of one frequency window, one JSON object per line.
//! Usage: field_guard_replay [learn [margin_db]] < sweeps.jsonl
//! Only a final aggregate is printed. Even errors must not echo measurements.
use ori_monitoring::field_guard::step;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::io::{self, BufRead, Read};
use std::process::ExitCode;

#[derive(Deserialize)]
struct Report {
    state: Value,
    armed: bool,
    events: Vec<Event>,
}

#[derive(Deserialize)]
struct Event {
    kind: String,
}

#[derive(Serialize)]
struct Summary {
    sweeps: u64,
    armed: bool,
    events: BTreeMap<&'static str, u64>,
}

fn replay(mut input: impl BufRead, learn: u32, margin_db: f64) -> Result<Summary, String> {
    let mut summary = Summary {
        sweeps: 0,
        armed: false,
        events: BTreeMap::from([
            ("new", 0),
            ("persistent", 0),
            ("ended", 0),
            ("gone", 0),
            ("returned", 0),
        ]),
    };
    let mut state = None;
    let mut line = String::new();
    loop {
        line.clear();
        let number = summary.sweeps + 1;
        // One byte beyond step's limit + CRLF. A longer line must fail in
        // step before its remainder can be mistaken for another sweep.
        let read = input
            .by_ref()
            .take(512 * 1024 + 3)
            .read_line(&mut line)
            .map_err(|_| format!("line {number}: input error"))?;
        if read == 0 {
            break;
        }
        let sweep = line
            .strip_suffix("\r\n")
            .or_else(|| line.strip_suffix('\n'))
            .unwrap_or(&line);
        let result = step(state.as_deref(), sweep, learn, margin_db)
            .map_err(|_| format!("line {number}: invalid or incompatible sweep"))?;
        let report: Report = serde_json::from_str(&result).map_err(|_| "invalid guard report")?;
        state = Some(report.state.to_string());
        summary.sweeps += 1;
        summary.armed = report.armed;
        for event in report.events {
            *summary
                .events
                .get_mut(event.kind.as_str())
                .ok_or("unknown guard event")? += 1;
        }
    }
    if summary.sweeps == 0 {
        return Err("empty input".into());
    }
    Ok(summary)
}

fn run() -> Result<(), String> {
    let mut args = std::env::args_os().skip(1);
    let usage = "usage: field_guard_replay [learn=4..30 [margin_db=3..30]]";
    let learn = args
        .next()
        .map(|arg| {
            arg.to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .ok_or(usage)
        })
        .transpose()?
        .unwrap_or(12);
    let margin = args
        .next()
        .map(|arg| {
            arg.to_str()
                .and_then(|s| s.parse::<f64>().ok())
                .ok_or(usage)
        })
        .transpose()?
        .unwrap_or(15.);
    if args.next().is_some() || !(4..=30).contains(&learn) || !(3.0..=30.0).contains(&margin) {
        return Err(usage.into());
    }
    let summary = replay(io::stdin().lock(), learn, margin)?;
    let json = serde_json::to_string(&summary).map_err(|_| "invalid summary")?;
    use std::io::Write;
    writeln!(io::stdout().lock(), "{json}").map_err(|_| "output error".into())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(reason) => {
            eprintln!("{reason}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn sample(level: i32) -> String {
        json!({
            "level_unit":"dBm", "levels":[-100,level,-100], "frequencies_hz":[1000,2000,3000],
            "settings":{"receive_profile":"test", "device_identity":{"deviceid":"fixture-only"},
                        "rbw_requested_hz":1000, "simulated":true}
        })
        .to_string()
    }

    #[test]
    fn only_counts_are_exposed_even_with_crlf_and_no_final_newline() {
        let data = vec![sample(-100); 6].join("\r\n") + "\r\n" + &sample(-70);
        let out = replay(data.as_bytes(), 6, 10.).unwrap();
        assert_eq!(
            serde_json::to_value(out).unwrap(),
            json!({
                "sweeps":7,"armed":true,
                "events":{"new":1,"persistent":0,"ended":0,"gone":0,"returned":0}
            })
        );
    }

    #[test]
    fn empty_blank_malformed_and_mixed_windows_fail_closed() {
        assert!(replay(&b""[..], 6, 10.).is_err());
        for next in [
            "\n".to_owned(),
            "private".to_owned(),
            sample(-100).replace("3000", "4000"),
        ] {
            let data = sample(-100) + "\n" + &next;
            assert_eq!(
                replay(data.as_bytes(), 6, 10.).err().as_deref(),
                Some("line 2: invalid or incompatible sweep")
            );
        }
    }
}
