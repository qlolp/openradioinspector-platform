//! Zoned ISO dates accepted by the Python frequency-history request.
//! Parsing is linear in the HTTP body's bounded input. Fractions are truncated
//! to microseconds before subtracting the signed UTC offset.
use chrono::{Datelike, NaiveDate, TimeDelta, Weekday};
use serde_json::Value;

use crate::error::{ApiError, ApiResult};

fn digits(s: &str) -> Option<u32> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse().ok()
}

// The weekday is optional on ISO week dates. Resolve an ambiguous digit or
// hyphen separator the same way as datetime.fromisoformat.
fn date_length(s: &str) -> usize {
    let b = s.as_bytes();
    if b.get(4) == Some(&b'-') {
        if b.get(5) != Some(&b'W') {
            return 10;
        }
        if b.get(8) == Some(&b'-') && !b.get(10).is_some_and(u8::is_ascii_digit) {
            return 10;
        }
        return 8;
    }
    if b.get(4) == Some(&b'W') {
        let run = b.iter().skip(7).take_while(|c| c.is_ascii_digit()).count();
        return if run == 0 || (run > 1 && run % 2 == 1) {
            7
        } else {
            8
        };
    }
    8
}

fn date(s: &str) -> Option<NaiveDate> {
    let year = digits(s.get(..4)?)? as i32;
    if year == 0 {
        return None;
    }
    let remainder = s.get(4..)?;
    let extended = remainder.starts_with('-');
    let rest = remainder.strip_prefix('-').unwrap_or(remainder);
    if let Some(week) = rest.strip_prefix('W') {
        let number = digits(week.get(..2)?)?;
        let day = match week.get(2..)? {
            "" => 1,
            tail => {
                let day = if extended {
                    tail.strip_prefix('-')?
                } else {
                    tail
                };
                if day.len() != 1 {
                    return None;
                }
                digits(day)?
            }
        };
        let weekday = Weekday::try_from(u8::try_from(day.checked_sub(1)?).ok()?).ok()?;
        return NaiveDate::from_isoywd_opt(year, number, weekday);
    }
    let month = digits(rest.get(..2)?)?;
    let tail = rest.get(2..)?;
    let day = if extended {
        tail.strip_prefix('-')?
    } else {
        tail
    };
    if day.len() != 2 {
        return None;
    }
    NaiveDate::from_ymd_opt(year, month, digits(day)?)
}

// Both local clock and zone allow HH, HHMM or HHMMSS, optional colons,
// and a decimal fraction of a second following the final component.
fn clock(s: &str) -> Option<(u32, u32, u32, u32)> {
    let (whole, fraction) = s
        .split_once(['.', ','])
        .map_or((s, None), |(a, b)| (a, Some(b)));
    let micros = if let Some(f) = fraction {
        if f.is_empty() || !f.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let used = f.len().min(6);
        digits(&f[..used])? * 10u32.pow(6 - used as u32)
    } else {
        0
    };
    let hour = digits(whole.get(..2)?)?;
    let (minute, second) = match whole.len() {
        2 => (0, 0),
        4 => (digits(whole.get(2..)?)?, 0),
        5 if whole.as_bytes()[2] == b':' => (digits(whole.get(3..)?)?, 0),
        6 => (digits(whole.get(2..4)?)?, digits(whole.get(4..)?)?),
        8 if whole.as_bytes()[2] == b':' && whole.as_bytes()[5] == b':' => {
            (digits(whole.get(3..5)?)?, digits(whole.get(6..)?)?)
        }
        _ => return None,
    };
    Some((hour, minute, second, micros))
}

pub(super) fn history_time(value: &Value) -> ApiResult<String> {
    let raw = value
        .as_str()
        .ok_or_else(|| ApiError::invalid("Требуется интервал UTC"))?;
    if raw.trim().is_empty() {
        return Err(ApiError::invalid("время должно быть ISO-строкой"));
    }
    let invalid = || ApiError::invalid(format!("Некорректное время: {raw}"));
    let zoned = || ApiError::invalid("время должно содержать часовой пояс");
    let iso = raw.replace('Z', "+00:00");
    let length = date_length(&iso);
    let day = iso
        .get(..length)
        .and_then(date)
        .filter(|d| (1..=9999).contains(&d.year()))
        .ok_or_else(invalid)?;
    let tail = &iso[length..];
    let separator = tail.chars().next().ok_or_else(zoned)?;
    let time = &tail[separator.len_utf8()..];
    let (local, zone) = time
        .find(['+', '-'])
        .map_or((time, None), |at| (&time[..at], Some(&time[at..])));
    let (h, m, s, us) = clock(local).ok_or_else(invalid)?;
    let local = day.and_hms_micro_opt(h, m, s, us).ok_or_else(invalid)?;
    let zone = zone.ok_or_else(zoned)?;
    let (h, m, s, us) = clock(&zone[1..]).ok_or_else(invalid)?;
    let seconds = i64::from(h * 3600 + m * 60 + s);
    if seconds >= 86400 {
        return Err(invalid());
    }
    // CPython returns timezone.utc when the offset's integer seconds are zero.
    let micros = if seconds == 0 {
        0
    } else {
        seconds * 1_000_000 + i64::from(us)
    };
    let signed = if zone.starts_with('-') {
        -micros
    } else {
        micros
    };
    let utc = local
        .checked_sub_signed(TimeDelta::microseconds(signed))
        .filter(|t| (1..=9999).contains(&t.year()))
        .ok_or_else(invalid)?;
    Ok(utc.format("%Y-%m-%dT%H:%M:%S%.6fZ").to_string())
}
