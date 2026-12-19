//! Pure Rust bit-exact port of `radioinspector.session_journal` (`archive_session_journal`)
//! and `radioinspector.journal_export` (`openradioinspector-session-journal` v1).
//!
//! Summarizes recorded session lifecycle events and sweep continuity breaks over a
//! bounded read-only archive period, without ever claiming what happened on the air.

use chrono::{DateTime, FixedOffset, SecondsFormat, Timelike, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub const METHOD: &str = "archive_session_journal";
pub const ARTIFACT_FORMAT: &str = "openradioinspector-session-journal";
pub const ARTIFACT_FORMAT_VERSION: u64 = 1;

pub const BREAK_FACTOR: i64 = 3;
pub const MAX_LARGEST_BREAKS: usize = 5;
pub const MAX_SHOWN_EVENTS: usize = 200;
pub const MAX_SHOWN_IN_BREAK: usize = 5;
pub const MAX_SHOWN_ID_CHARS: usize = 80;
pub const MAX_MESSAGE_CHARS: usize = 200;
pub const MAX_GAP_MICROSECONDS: i64 = 3_153_600_000_000_000; // 100 years in us

pub const SWEEP_EVENT: &str = "sweep.received";
pub const LIFECYCLE_EVENTS: [&str; 4] = [
    "session.created",
    "session.started",
    "session.stopped",
    "device.state",
];

pub const SELECTION_TEXT: &str =
    "Журнал относится к событиям и свипам, записанным в архив к моменту чтения.";
pub const ETHER_TEXT: &str = "Журнал описывает запись, а не эфир: что происходило в эфире во время разрыва, по нему не определяется.";
pub const CAUSE_TEXT: &str = "Разрыв — не обязательно потеря данных: поток могли остановить или перестроить; журнал показывает только то, что служба сеанса записала в архив.";
pub const RULE_TEXT: &str = "Порог разрыва посчитан по медианному циклу записи, а не по модели прибора: пропуски не длиннее порога разрывом не считаются.";
pub const OPTION_TEXT: &str =
    "Порог разрыва задан ключом --max-gap: пропуски не длиннее порога разрывом не считаются.";
pub const COUNTS_TEXT: &str = "События отобраны по времени события, свипы — по времени начала, поэтому число событий sweep.received с числом свипов периода может не совпадать.";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JournalRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub max_gap_seconds: Option<f64>,
    pub max_gap_us: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JournalSweepInput {
    pub id: String,
    pub session_id: String,
    pub stream_id: String,
    pub started_us: i64,
    pub started_at: String,
    pub ended_us: i64,
    pub ended_at: String,
    pub sha256: [u8; 32],
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JournalEventEntry {
    pub sequence: u64,
    pub event_type: String,
    pub occurred_at: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stream_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JournalEventsInput {
    pub events: Vec<JournalEventEntry>,
    pub counts: BTreeMap<String, usize>,
    pub total: usize,
    pub sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JournalSource {
    pub session_id: String,
    pub stream_id: String,
    pub from: Option<String>,
    pub until: Option<String>,
    pub boundary: u64,
    pub sweeps_boundary: u64,
    pub sweeps: usize,
    pub events: usize,
    pub record_sha256: String,
    pub journal_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JournalConditions {
    pub session_id: String,
    pub stream_id: String,
    pub from: Option<String>,
    pub until: Option<String>,
    pub started_at: String,
    pub ended_at: String,
    pub duration_seconds: f64,
    pub before_seconds: Option<f64>,
    pub after_seconds: Option<f64>,
    pub sweeps: usize,
    pub boundary: u64,
    pub sweeps_boundary: u64,
    pub median_cycle_seconds: Option<f64>,
    pub break_threshold_seconds: Option<f64>,
    pub threshold_from: String,
    pub events: usize,
    pub listed_events: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JournalBreakEntry {
    pub after_sweep_id: String,
    pub before_sweep_id: String,
    pub from: String,
    pub until: String,
    pub seconds: f64,
    pub events: Vec<JournalEventEntry>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct JournalBreaks {
    pub count: usize,
    pub total_seconds: f64,
    pub largest: Vec<JournalBreakEntry>,
    pub share: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JournalDisclaimer {
    pub code: String,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SessionJournal {
    pub method: String,
    pub source: JournalSource,
    pub conditions: JournalConditions,
    pub events: Vec<JournalEventEntry>,
    pub counts: BTreeMap<String, usize>,
    pub breaks: JournalBreaks,
    pub not_established: Vec<JournalDisclaimer>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SessionJournalEnvelope {
    pub source: JournalSource,
    pub max_gap_seconds: Option<f64>,
    pub journal: SessionJournal,
}

pub fn is_lifecycle_event(kind: &str) -> bool {
    LIFECYCLE_EVENTS.contains(&kind)
}

/// SHA-256 of the nine stored UTF-8 text columns of a sweep row: `"{byte_len}:{text}"`.
pub fn sweep_row_digest(fields: &[&str; 9]) -> [u8; 32] {
    let mut hasher = Sha256::new();
    for field in fields {
        let bytes = field.as_bytes();
        hasher.update(bytes.len().to_string().as_bytes());
        hasher.update(b":");
        hasher.update(bytes);
    }
    hasher.finalize().into()
}

/// Update the streaming journal event SHA-256 digest with one stored event row.
/// `lifecycle_payload` must be `Some(payload_json)` only for `LIFECYCLE_EVENTS`.
pub fn update_event_digest(
    hasher: &mut Sha256,
    sequence: u64,
    kind: &str,
    occurred_raw: &str,
    lifecycle_payload: Option<&str>,
) {
    let mut stored = format!("{sequence}|{kind}|{occurred_raw}").into_bytes();
    if let Some(payload) = lifecycle_payload {
        stored.push(b'|');
        stored.extend_from_slice(payload.as_bytes());
    }
    hasher.update((stored.len() as u64).to_be_bytes());
    hasher.update(&stored);
}

pub fn hex_lower(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

/// Parse an ISO-8601 timestamp requiring an explicit timezone, matching Python
/// `contracts.parse_time` and `contracts.format_time` (omitting `.000000` when zero).
pub fn parse_python_utc(value: &str, field_name: &str) -> Result<(i64, String), String> {
    if value.trim().is_empty() {
        return Err(format!("{field_name} должно быть ISO-строкой"));
    }
    let mut normalized = value.to_owned();
    if normalized.as_bytes().get(10) == Some(&b' ') {
        normalized.replace_range(10..11, "T");
    }
    if normalized.ends_with('z') {
        let len = normalized.len();
        normalized.replace_range(len - 1..len, "Z");
    }
    let parsed: DateTime<FixedOffset> = DateTime::parse_from_rfc3339(&normalized)
        .or_else(|_| DateTime::parse_from_str(&normalized, "%Y-%m-%dT%H:%M:%S%.f%:z"))
        .or_else(|_| DateTime::parse_from_str(&normalized, "%Y-%m-%dT%H:%M%:z"))
        .map_err(|_| format!("Некорректное {field_name}: {value}"))?;
    if parsed.nanosecond() >= 1_000_000_000 {
        return Err(format!("Некорректное {field_name}: {value}"));
    }
    // Truncate sub-microsecond digits if > 6 fractional digits were provided, matching Python datetime.
    let utc = parsed.with_timezone(&Utc);
    let total_nanos = utc.nanosecond();
    let micros_only_nanos = (total_nanos / 1_000) * 1_000;
    let truncated = utc
        .with_nanosecond(micros_only_nanos)
        .ok_or_else(|| format!("Некорректное {field_name}: {value}"))?;
    let micros = truncated.timestamp_micros();
    let canonical = if micros_only_nanos == 0 {
        truncated.to_rfc3339_opts(SecondsFormat::Secs, true)
    } else {
        truncated.to_rfc3339_opts(SecondsFormat::Micros, true)
    };
    Ok((micros, canonical))
}

pub type ParsedUtcBound = Option<(i64, String)>;

pub fn period_bounds(
    start: Option<&str>,
    until: Option<&str>,
) -> Result<(ParsedUtcBound, ParsedUtcBound), String> {
    let begin = start
        .map(|s| parse_python_utc(s, "время начала периода"))
        .transpose()?;
    let end = until
        .map(|u| parse_python_utc(u, "время конца периода"))
        .transpose()?;
    if let (Some((b_us, _)), Some((e_us, _))) = (&begin, &end)
        && e_us <= b_us
    {
        return Err("Конец периода должен быть позже начала".to_owned());
    }
    Ok((begin, end))
}

/// Convert a positive decimal seconds float into exact integer microseconds via its
/// shortest decimal representation (`int(Decimal(str(x)) * 1_000_000)` in Python).
pub fn gap_microseconds(max_gap_seconds: f64) -> Result<i64, String> {
    if !max_gap_seconds.is_finite() || max_gap_seconds <= 0.0 {
        return Err("Порог разрыва должен быть числом больше нуля".to_owned());
    }
    let shortest = serde_json::to_string(&max_gap_seconds)
        .map_err(|_| "Порог разрыва должен быть числом больше нуля".to_owned())?;
    let micros = decimal_str_times_power_of_ten_trunc(&shortest, 6)
        .ok_or_else(|| "Порог разрыва превышает допустимый предел".to_owned())?;
    if micros < 1 {
        return Err("Порог разрыва должен быть не меньше одной микросекунды".to_owned());
    }
    if micros > MAX_GAP_MICROSECONDS as i128 {
        return Err("Порог разрыва превышает допустимый предел".to_owned());
    }
    Ok(micros as i64)
}

fn decimal_str_times_power_of_ten_trunc(text: &str, shift: i32) -> Option<i128> {
    let text = text.trim();
    let (negative, rest) = if let Some(s) = text.strip_prefix('-') {
        (true, s)
    } else if let Some(s) = text.strip_prefix('+') {
        (false, s)
    } else {
        (false, text)
    };
    let (mantissa, exp_part) = match rest.find(['e', 'E']) {
        Some(idx) => (&rest[..idx], Some(&rest[idx + 1..])),
        None => (rest, None),
    };
    let exp: i32 = match exp_part {
        Some(e) => e.parse().ok()?,
        None => 0,
    };
    let mut digits = Vec::with_capacity(mantissa.len());
    let mut frac_len: i32 = 0;
    let mut seen_dot = false;
    for ch in mantissa.chars() {
        if ch == '.' {
            if seen_dot {
                return None;
            }
            seen_dot = true;
        } else if ch.is_ascii_digit() {
            digits.push(ch as u8 - b'0');
            if seen_dot {
                frac_len += 1;
            }
        } else {
            return None;
        }
    }
    if digits.is_empty() {
        return None;
    }
    let net_exp = exp.checked_add(shift)?.checked_sub(frac_len)?;
    let mut acc: i128 = 0;
    if net_exp >= 0 {
        for d in digits {
            acc = acc.checked_mul(10)?.checked_add(i128::from(d))?;
        }
        for _ in 0..net_exp {
            acc = acc.checked_mul(10)?;
        }
    } else {
        let drop_count = (-net_exp) as usize;
        if drop_count >= digits.len() {
            return Some(0);
        }
        for &d in &digits[..digits.len() - drop_count] {
            acc = acc.checked_mul(10)?.checked_add(i128::from(d))?;
        }
    }
    Some(if negative { -acc } else { acc })
}

pub fn validate_journal_request(payload: &Value) -> Result<JournalRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос журнала сеанса".to_owned());
    };
    for key in obj.keys() {
        if !matches!(
            key.as_str(),
            "stream_id" | "from" | "until" | "max_gap_seconds"
        ) {
            return Err(
                "Запрос журнала сеанса принимает необязательные stream_id, from, until и max_gap_seconds"
                    .to_owned(),
            );
        }
    }
    let stream_id = match obj.get("stream_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if !s.trim().is_empty() && s.chars().count() <= 128 => {
            Some(s.clone())
        }
        _ => {
            return Err(
                "stream_id должен быть непустой строкой не длиннее 128 символов или null"
                    .to_owned(),
            );
        }
    };
    let raw_from = match obj.get("from") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        _ => return Err("время начала периода должно быть ISO-строкой".to_owned()),
    };
    let raw_until = match obj.get("until") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        _ => return Err("время конца периода должно быть ISO-строкой".to_owned()),
    };
    let (begin, end) = period_bounds(raw_from, raw_until)?;
    let (max_gap_seconds, max_gap_us) = match obj.get("max_gap_seconds") {
        None | Some(Value::Null) => (None, None),
        Some(Value::Number(num)) => {
            let val = num
                .as_f64()
                .ok_or_else(|| "Порог разрыва должен быть числом больше нуля".to_owned())?;
            let us = gap_microseconds(val)?;
            let normalized = if val == 0.0 { 0.0 } else { val };
            (Some(normalized), Some(us))
        }
        _ => return Err("Порог разрыва задаётся одним числом в секундах".to_owned()),
    };
    Ok(JournalRequest {
        stream_id,
        from: begin.as_ref().map(|(_, s)| s.clone()),
        from_us: begin.map(|(u, _)| u),
        until: end.as_ref().map(|(_, s)| s.clone()),
        until_us: end.map(|(u, _)| u),
        max_gap_seconds,
        max_gap_us,
    })
}

/// Build the complete `openradioinspector-session-journal` v1 `data` payload over
/// validated ordered sweeps and session events.
pub fn build_journal_envelope(
    items: &[JournalSweepInput],
    journal_events: JournalEventsInput,
    request: &JournalRequest,
    boundary: u64,
    sweeps_boundary: u64,
) -> Result<SessionJournalEnvelope, String> {
    if items.is_empty() {
        return Err("За период нет свипов: журнал не строится".to_owned());
    }
    let first = &items[0];
    let mut max_ended_us = first.ended_us;
    let mut max_ended_at = first.ended_at.clone();
    let mut record_hasher = Sha256::new();
    record_hasher.update(first.sha256);

    for pair in items.windows(2) {
        let prev = &pair[0];
        let curr = &pair[1];
        if (curr.started_us, curr.id.as_bytes()) <= (prev.started_us, prev.id.as_bytes()) {
            return Err("Свипы периода должны идти в порядке времени начала".to_owned());
        }
        if curr.session_id != first.session_id || curr.stream_id != first.stream_id {
            return Err("Свипы периода принадлежат разным сеансам или потокам".to_owned());
        }
        if curr.ended_us >= max_ended_us {
            max_ended_us = curr.ended_us;
            max_ended_at.clone_from(&curr.ended_at);
        }
        record_hasher.update(curr.sha256);
    }

    let total_sweeps = items.len();
    let duration_us = max_ended_us - first.started_us;
    let duration_seconds = (duration_us as f64) / 1_000_000.0;
    let before_seconds = request
        .from_us
        .map(|b_us| ((first.started_us - b_us).max(0) as f64) / 1_000_000.0);
    let after_seconds = request
        .until_us
        .map(|e_us| ((e_us - max_ended_us).max(0) as f64) / 1_000_000.0);

    // Cycles in whole microseconds: start[i+1] - start[i].
    let mut cycles: Vec<i64> = items
        .windows(2)
        .map(|w| w[1].started_us - w[0].started_us)
        .collect();
    // Median cycle in half-microseconds (2 * middle) so even-length odd sums retain exact 0.5 us!
    let (middle_half_us, median_cycle_seconds) = if cycles.is_empty() {
        (None, None)
    } else {
        cycles.sort_unstable();
        let n = cycles.len();
        if n % 2 == 1 {
            let m = cycles[n / 2];
            (Some(i128::from(m) * 2), Some((m as f64) / 1_000_000.0))
        } else {
            let sum = i128::from(cycles[n / 2 - 1]) + i128::from(cycles[n / 2]);
            let middle_f64 = (sum as f64) / 2.0;
            (Some(sum), Some(middle_f64 / 1_000_000.0))
        }
    };

    let (limit_half_us, break_threshold_seconds, threshold_from) =
        if let Some(opt_us) = request.max_gap_us {
            (
                Some(i128::from(opt_us) * 2),
                Some((opt_us as f64) / 1_000_000.0),
                "option",
            )
        } else if let Some(mid_half) = middle_half_us {
            let lim_half = i128::from(BREAK_FACTOR) * mid_half;
            let middle_f64 = (mid_half as f64) / 2.0;
            let lim_f64 = (BREAK_FACTOR as f64) * middle_f64;
            (Some(lim_half), Some(lim_f64 / 1_000_000.0), "median_cycle")
        } else {
            (None, None, "none")
        };

    let mut break_count = 0usize;
    let mut total_break_us: i128 = 0;
    // (idle_us, neg_position, position)
    let mut largest_raw: Vec<(i64, isize, usize)> = Vec::new();
    if let Some(threshold_half) = limit_half_us {
        for (position, pair) in items.windows(2).enumerate() {
            let idle = pair[1].started_us - pair[0].ended_us;
            if i128::from(idle) * 2 <= threshold_half {
                continue;
            }
            break_count += 1;
            total_break_us += i128::from(idle);
            let neg_pos = -(position as isize);
            let key = (idle, neg_pos);
            if largest_raw.len() < MAX_LARGEST_BREAKS
                || largest_raw
                    .last()
                    .is_some_and(|last| key > (last.0, last.1))
            {
                largest_raw.push((idle, neg_pos, position));
                largest_raw.sort_by_key(|a| std::cmp::Reverse((a.0, a.1)));
                largest_raw.truncate(MAX_LARGEST_BREAKS);
            }
        }
    }

    // Place events inside each kept break: [earlier.ended_us, later.started_us] inclusive.
    let mut placed: Vec<(i64, u64, usize)> = Vec::with_capacity(journal_events.events.len());
    for (idx, ev) in journal_events.events.iter().enumerate() {
        let (ev_us, _) = parse_python_utc(&ev.occurred_at, "время события")?;
        placed.push((ev_us, ev.sequence, idx));
    }
    placed.sort_by_key(|&(us, seq, _)| (us, seq));

    let mut largest_breaks = Vec::with_capacity(largest_raw.len());
    for (idle_us, _, pos) in largest_raw {
        let earlier = &items[pos];
        let later = &items[pos + 1];
        let low = placed.partition_point(|&(us, _, _)| us < earlier.ended_us);
        let high = placed.partition_point(|&(us, _, _)| us <= later.started_us);
        let inside_events = placed[low..high]
            .iter()
            .map(|&(_, _, idx)| journal_events.events[idx].clone())
            .collect();
        largest_breaks.push(JournalBreakEntry {
            after_sweep_id: earlier.id.clone(),
            before_sweep_id: later.id.clone(),
            from: earlier.ended_at.clone(),
            until: later.started_at.clone(),
            seconds: (idle_us as f64) / 1_000_000.0,
            events: inside_events,
        });
    }

    let total_break_seconds = (total_break_us as f64) / 1_000_000.0;
    let share = if duration_seconds != 0.0 {
        total_break_seconds / duration_seconds
    } else {
        0.0
    };

    let breaks = JournalBreaks {
        count: break_count,
        total_seconds: total_break_seconds,
        largest: largest_breaks,
        share,
    };

    let mut not_established = vec![
        JournalDisclaimer {
            code: "selection".to_owned(),
            text: SELECTION_TEXT.to_owned(),
        },
        JournalDisclaimer {
            code: "ether".to_owned(),
            text: ETHER_TEXT.to_owned(),
        },
    ];
    if breaks.count > 0 {
        not_established.push(JournalDisclaimer {
            code: "cause".to_owned(),
            text: CAUSE_TEXT.to_owned(),
        });
    }
    if total_sweeps > 1 {
        not_established.push(JournalDisclaimer {
            code: "rule".to_owned(),
            text: if threshold_from == "option" {
                OPTION_TEXT.to_owned()
            } else {
                RULE_TEXT.to_owned()
            },
        });
    }
    let sweep_event_count = journal_events.counts.get(SWEEP_EVENT).copied().unwrap_or(0);
    if sweep_event_count != total_sweeps {
        not_established.push(JournalDisclaimer {
            code: "counts".to_owned(),
            text: COUNTS_TEXT.to_owned(),
        });
    }

    let record_sha256 = hex_lower(&record_hasher.finalize());
    let source = JournalSource {
        session_id: first.session_id.clone(),
        stream_id: first.stream_id.clone(),
        from: request.from.clone(),
        until: request.until.clone(),
        boundary,
        sweeps_boundary,
        sweeps: total_sweeps,
        events: journal_events.total,
        record_sha256,
        journal_sha256: journal_events.sha256,
    };

    let conditions = JournalConditions {
        session_id: first.session_id.clone(),
        stream_id: first.stream_id.clone(),
        from: request.from.clone(),
        until: request.until.clone(),
        started_at: first.started_at.clone(),
        ended_at: max_ended_at,
        duration_seconds,
        before_seconds,
        after_seconds,
        sweeps: total_sweeps,
        boundary,
        sweeps_boundary,
        median_cycle_seconds,
        break_threshold_seconds,
        threshold_from: threshold_from.to_owned(),
        events: journal_events.total,
        listed_events: journal_events.events.len(),
    };

    let journal = SessionJournal {
        method: METHOD.to_owned(),
        source: source.clone(),
        conditions,
        events: journal_events.events,
        counts: journal_events.counts,
        breaks,
        not_established,
    };

    Ok(SessionJournalEnvelope {
        source,
        max_gap_seconds: request.max_gap_seconds,
        journal,
    })
}

// --- Russian report text rendering (bit-exact parity with `session_journal.render_journal`) ---

pub fn is_one(count: usize) -> bool {
    count % 10 == 1 && count % 100 != 11
}

pub fn plural(count: usize, one: &str, few: &str, many: &str) -> String {
    let word = if is_one(count) {
        one
    } else if (2..=4).contains(&(count % 10)) && !(12..=14).contains(&(count % 100)) {
        few
    } else {
        many
    };
    format!("{count} {word}")
}

fn python_json_string(value: &str) -> String {
    let mut out = String::with_capacity(value.len() + 2);
    out.push('"');
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write;
                let _ = write!(&mut out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

pub fn shown(value: &str) -> String {
    let limit = MAX_SHOWN_ID_CHARS + 16;
    let dumped = python_json_string(value);
    if dumped.chars().count() <= limit {
        return dumped;
    }
    let chars: Vec<char> = value.chars().collect();
    let mut cut = chars.len().min(MAX_SHOWN_ID_CHARS);
    loop {
        let mut prefix: String = chars[..cut].iter().collect();
        prefix.push('…');
        let candidate = python_json_string(&prefix);
        if cut == 0 || candidate.chars().count() <= limit {
            return candidate;
        }
        cut -= 1;
    }
}

pub fn plain_text(value: &str) -> String {
    let mut escaped = String::with_capacity(value.len());
    for ch in value.chars() {
        let code = ch as u32;
        if code <= 0x1f || (0x7f..=0x9f).contains(&code) {
            use std::fmt::Write;
            let _ = write!(&mut escaped, "\\x{code:02x}");
        } else {
            escaped.push(ch);
        }
    }
    escaped.chars().take(MAX_MESSAGE_CHARS).collect()
}

pub fn decimal_text(value: f64) -> String {
    let value = if value == 0.0 { 0.0 } else { value };
    let fixed = format!("{value:.6}");
    if let Ok(parsed) = fixed.parse::<f64>()
        && parsed == value
    {
        let trimmed = fixed.trim_end_matches('0').trim_end_matches('.');
        return if trimmed.is_empty() || trimmed == "-0" {
            "0".to_owned()
        } else {
            trimmed.to_owned()
        };
    }
    python_float_repr(value)
}

fn python_float_repr(value: f64) -> String {
    let shortest = serde_json::to_string(&value).unwrap_or_else(|_| value.to_string());
    // Python uses `e-05` / `e+16` where digits < 1e-4 or >= 1e16.
    if let Some((digits, scale)) = parse_decimal_digits_and_scale(&shortest) {
        let exp10 = (digits.len() as i32 - 1) + scale;
        if !(-4..16).contains(&exp10) {
            let sign = if value.is_sign_negative() { "-" } else { "" };
            let head = digits[0];
            let tail: String = digits[1..].iter().map(|d| (b'0' + d) as char).collect();
            let tail = tail.trim_end_matches('0');
            let frac = if tail.is_empty() {
                String::new()
            } else {
                format!(".{tail}")
            };
            let exp_sign = if exp10 >= 0 { '+' } else { '-' };
            let exp_abs = exp10.unsigned_abs();
            return format!("{sign}{head}{frac}e{exp_sign}{exp_abs:02}");
        }
    }
    shortest
}

fn parse_decimal_digits_and_scale(text: &str) -> Option<(Vec<u8>, i32)> {
    let rest = text
        .trim()
        .strip_prefix('-')
        .or_else(|| text.trim().strip_prefix('+'))
        .unwrap_or(text.trim());
    let (mantissa, exp_part) = match rest.find(['e', 'E']) {
        Some(idx) => (&rest[..idx], Some(&rest[idx + 1..])),
        None => (rest, None),
    };
    let exp: i32 = match exp_part {
        Some(e) => e.parse().ok()?,
        None => 0,
    };
    let mut digits = Vec::new();
    let mut frac_len: i32 = 0;
    let mut seen_dot = false;
    for ch in mantissa.chars() {
        if ch == '.' {
            if seen_dot {
                return None;
            }
            seen_dot = true;
        } else if ch.is_ascii_digit() {
            digits.push(ch as u8 - b'0');
            if seen_dot {
                frac_len += 1;
            }
        } else {
            return None;
        }
    }
    while digits.first() == Some(&0) && digits.len() > 1 {
        digits.remove(0);
    }
    Some((digits, exp - frac_len))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PercentRounding {
    HalfEven,
    Floor,
    Ceiling,
}

/// Exact `ROUND_HALF_EVEN` percentage formatter matching `report_text.percent_text(share)`.
pub fn percent_text(share: f64) -> String {
    percent_text_rounded(share, PercentRounding::HalfEven)
}

/// Exact decimal percentage formatter supporting `ROUND_HALF_EVEN`, `ROUND_FLOOR`, and `ROUND_CEILING`.
pub fn percent_text_rounded(share: f64, rounding: PercentRounding) -> String {
    let share = if share == 0.0 { 0.0 } else { share };
    let shortest = serde_json::to_string(&share).unwrap_or_else(|_| "0".to_owned());
    let negative = share.is_sign_negative() && share != 0.0;
    let Some((digits, scale)) = parse_decimal_digits_and_scale(&shortest) else {
        return "0 %".to_owned();
    };
    if digits.iter().all(|&d| d == 0) {
        return "0 %".to_owned();
    }
    // value = share * 100 => scale_pct = scale + 2
    let scale_pct = scale + 2;
    // Check if abs(value) >= 0.01: msb exponent is (digits.len() - 1) + scale_pct >= -2
    let msb_exp = (digits.len() as i32 - 1) + scale_pct;
    let decimals: usize = if msb_exp >= -2 { 2 } else { 6 };
    let shift = scale_pct + (decimals as i32);
    let rounded = round_decimal_digits(&digits, shift, negative, rounding);
    let formatted = format_scaled_uint(&rounded, decimals, negative);
    format!("{formatted} %")
}

/// Exact whole-hertz frequency formatter matching `report_text.frequency_text(hz)`.
pub fn frequency_text(hz: i64) -> String {
    for (scale, decimals, unit) in [
        (1_000_000_000_i64, 9_usize, "ГГц"),
        (1_000_000_i64, 6_usize, "МГц"),
        (1_000_i64, 3_usize, "кГц"),
    ] {
        if hz >= scale {
            let whole = hz / scale;
            let rem = hz % scale;
            if rem == 0 {
                return format!("{whole} {unit}");
            }
            let frac = format!("{rem:0width$}", width = decimals);
            let frac = frac.trim_end_matches('0');
            return format!("{whole}.{frac} {unit}");
        }
    }
    format!("{hz} Гц")
}

fn round_decimal_digits(
    digits: &[u8],
    shift: i32,
    negative: bool,
    rounding: PercentRounding,
) -> Vec<u8> {
    if shift >= 0 {
        let mut out = digits.to_vec();
        out.extend(std::iter::repeat_n(0u8, shift as usize));
        return out;
    }
    let drop_count = (-shift) as usize;
    if drop_count > digits.len() {
        let any_nonzero = digits.iter().any(|&d| d != 0);
        let inc = match rounding {
            PercentRounding::HalfEven => false,
            PercentRounding::Floor => negative && any_nonzero,
            PercentRounding::Ceiling => !negative && any_nonzero,
        };
        return if inc { vec![1] } else { vec![0] };
    }
    let split = digits.len() - drop_count;
    let mut kept = if split == 0 {
        vec![0]
    } else {
        digits[..split].to_vec()
    };
    let first_dropped = digits[split];
    let tail_nonzero = digits[split + 1..].iter().any(|&d| d != 0);
    let dropped_nonzero = first_dropped > 0 || tail_nonzero;
    let round_up_magnitude = match rounding {
        PercentRounding::HalfEven => {
            if first_dropped > 5 {
                true
            } else if first_dropped < 5 {
                false
            } else if tail_nonzero {
                true
            } else {
                kept.last().copied().unwrap_or(0) % 2 == 1
            }
        }
        PercentRounding::Floor => negative && dropped_nonzero,
        PercentRounding::Ceiling => !negative && dropped_nonzero,
    };
    if round_up_magnitude {
        let mut carry = 1u8;
        for d in kept.iter_mut().rev() {
            let sum = *d + carry;
            *d = sum % 10;
            carry = sum / 10;
            if carry == 0 {
                break;
            }
        }
        if carry > 0 {
            kept.insert(0, carry);
        }
    }
    kept
}

fn format_scaled_uint(digits: &[u8], decimals: usize, negative: bool) -> String {
    let mut padded = Vec::new();
    if digits.len() <= decimals {
        padded.extend(std::iter::repeat_n(0u8, decimals + 1 - digits.len()));
    }
    padded.extend_from_slice(digits);
    let split = padded.len() - decimals;
    let int_part: String = padded[..split].iter().map(|d| (b'0' + d) as char).collect();
    let int_part = int_part.trim_start_matches('0');
    let int_part = if int_part.is_empty() { "0" } else { int_part };
    let frac_raw: String = padded[split..].iter().map(|d| (b'0' + d) as char).collect();
    let frac = frac_raw.trim_end_matches('0');
    let is_zero = int_part == "0" && frac.is_empty();
    let sign = if negative && !is_zero { "-" } else { "" };
    if frac.is_empty() {
        format!("{sign}{int_part}")
    } else {
        format!("{sign}{int_part}.{frac}")
    }
}

pub fn event_text(event: &JournalEventEntry) -> String {
    if event.event_type == "device.state" {
        let raw_state = event.state.as_deref().unwrap_or("");
        let state = match raw_state {
            "disconnected" => "отключён".to_owned(),
            "connecting" => "подключается".to_owned(),
            "ready" => "готов".to_owned(),
            "running" => "работает".to_owned(),
            "degraded" => "работает с ухудшением".to_owned(),
            "error" => "ошибка".to_owned(),
            other => shown(other),
        };
        let stream = shown(event.stream_id.as_deref().unwrap_or(""));
        return format!("поток {stream}: состояние прибора — {state}");
    }
    match event.event_type.as_str() {
        "session.created" => "сеанс создан".to_owned(),
        "session.started" => "сеанс запущен".to_owned(),
        "session.stopped" => "сеанс остановлен".to_owned(),
        other => plain_text(other),
    }
}

fn period_text(conditions: &JournalConditions) -> String {
    match (&conditions.from, &conditions.until) {
        (Some(start), Some(until)) => format!("Период задан с {start} по {until}."),
        (Some(start), None) => format!("Период задан с {start}, конец не ограничен."),
        (None, Some(until)) => format!("Период задан до {until}, начало не ограничено."),
        (None, None) => {
            "Период не ограничен: входят все свипы потока, записанные в архив.".to_owned()
        }
    }
}

fn rule_text(conditions: &JournalConditions) -> String {
    let Some(threshold) = conditions.break_threshold_seconds else {
        return "В периоде один свип: промежутков между свипами нет, разрывы не оцениваются."
            .to_owned();
    };
    if conditions.sweeps < 2 {
        return "В периоде один свип: промежутков между свипами нет, разрывы не оцениваются."
            .to_owned();
    }
    let length = decimal_text(threshold);
    if conditions.threshold_from == "option" {
        return format!("Разрыв — промежуток между свипами длиннее {length} с (ключ --max-gap).");
    }
    let median = decimal_text(conditions.median_cycle_seconds.unwrap_or(0.0));
    format!(
        "Медианный цикл записи {median} с; разрыв — промежуток между свипами длиннее {length} с ({BREAK_FACTOR} медианных цикла)."
    )
}

fn conditions_text(conditions: &JournalConditions) -> String {
    format!(
        "Условия. Сеанс {}, поток {}. {} Запись потока: с {} по {}, {} с: {}. {} Учитываются события сеанса с порядковым номером не больше {} и свипы, поступившие в архив с порядковым номером не больше {}.",
        shown(&conditions.session_id),
        shown(&conditions.stream_id),
        period_text(conditions),
        conditions.started_at,
        conditions.ended_at,
        decimal_text(conditions.duration_seconds),
        plural(conditions.sweeps, "свип", "свипа", "свипов"),
        rule_text(conditions),
        conditions.boundary,
        conditions.sweeps_boundary,
    )
}

fn events_text(journal: &SessionJournal) -> Vec<String> {
    let mut lines = Vec::new();
    if journal.events.is_empty() {
        lines.push("Событий сеанса за период нет.".to_owned());
    } else {
        lines.push(format!(
            "События сеанса за период ({}):",
            plural(journal.events.len(), "событие", "события", "событий")
        ));
    }
    for event in journal.events.iter().take(MAX_SHOWN_EVENTS) {
        lines.push(format!(
            "- {} (№{}): {}.",
            event.occurred_at,
            event.sequence,
            event_text(event)
        ));
    }
    if journal.events.len() > MAX_SHOWN_EVENTS {
        let hidden = journal.events.len() - MAX_SHOWN_EVENTS;
        lines.push(format!(
            "Ещё {} не показаны; их данные — в артефакте журнала (--json).",
            plural(hidden, "событие", "события", "событий")
        ));
    }
    let others: Vec<String> = journal
        .counts
        .iter()
        .filter(|(kind, _)| !is_lifecycle_event(kind))
        .map(|(kind, count)| format!("{} — {count}", plain_text(kind)))
        .collect();
    if !others.is_empty() {
        lines.push(format!(
            "События других типов за период: {}. Они не перечисляются: событие {SWEEP_EVENT} — это сам свип, остальные типы журнал только считает.",
            others.join(", ")
        ));
    }
    lines
}

fn break_text(entry: &JournalBreakEntry) -> String {
    let inside = if entry.events.is_empty() {
        "событий сеанса за это время в журнале нет".to_owned()
    } else {
        let shown_events: Vec<String> = entry
            .events
            .iter()
            .take(MAX_SHOWN_IN_BREAK)
            .map(|ev| format!("№{} — {}", ev.sequence, event_text(ev)))
            .collect();
        let mut s = format!("события сеанса за это время: {}", shown_events.join("; "));
        if entry.events.len() > MAX_SHOWN_IN_BREAK {
            let extra = entry.events.len() - MAX_SHOWN_IN_BREAK;
            s.push_str(&format!(
                "; и ещё {}",
                plural(extra, "событие", "события", "событий")
            ));
        }
        s
    };
    format!(
        "с {} по {} ({} с) между свипами {} и {}; {}.",
        entry.from,
        entry.until,
        decimal_text(entry.seconds),
        shown(&entry.after_sweep_id),
        shown(&entry.before_sweep_id),
        inside,
    )
}

fn continuity_text(journal: &SessionJournal) -> Vec<String> {
    let Some(threshold) = journal.conditions.break_threshold_seconds else {
        return vec![
            "Непрерывность записи. В периоде один свип: промежутков между свипами нет.".to_owned(),
        ];
    };
    if journal.conditions.sweeps < 2 {
        return vec![
            "Непрерывность записи. В периоде один свип: промежутков между свипами нет.".to_owned(),
        ];
    }
    let length = decimal_text(threshold);
    let count = journal.breaks.count;
    if count == 0 {
        return vec![format!(
            "Непрерывность записи. Разрывов нет: каждый следующий свип начался не позднее чем через {length} с после конца предыдущего."
        )];
    }
    let one = count == 1;
    let mut head = format!(
        "Непрерывность записи. {} длиннее {length} с: {count}; на {} приходится {} с из {} с записи ({}).",
        if one {
            "Разрыв"
        } else {
            "Разрывов"
        },
        if one { "него" } else { "них" },
        decimal_text(journal.breaks.total_seconds),
        decimal_text(journal.conditions.duration_seconds),
        percent_text(journal.breaks.share),
    );
    if count > journal.breaks.largest.len() {
        head.push_str(&format!(" Наибольшие ({}):", journal.breaks.largest.len()));
    }
    let mut lines = Vec::with_capacity(1 + journal.breaks.largest.len());
    lines.push(head);
    for entry in &journal.breaks.largest {
        lines.push(format!("- {}", break_text(entry)));
    }
    lines
}

pub fn render_journal(journal: &SessionJournal) -> String {
    let mut lines = vec![
        "Журнал сеанса по архиву".to_owned(),
        String::new(),
        "Описывает события сеанса и непрерывность записи потока по архиву сеанса. Это не заключение о том, что было в эфире.".to_owned(),
        String::new(),
        conditions_text(&journal.conditions),
        String::new(),
    ];
    lines.extend(events_text(journal));
    lines.push(String::new());
    lines.extend(continuity_text(journal));
    lines.push(String::new());
    lines.push("Что этим не доказано.".to_owned());
    for entry in &journal.not_established {
        lines.push(format!("- {}", entry.text));
    }
    lines.push(String::new());
    lines.join("\n")
}

pub fn render_journal_export_text(envelope: &SessionJournalEnvelope) -> String {
    format!(
        "{}Источник: архив сеанса, {} и {}, SHA-256 записи: {}, SHA-256 журнала: {}.\n",
        render_journal(&envelope.journal),
        plural(envelope.source.sweeps, "свип", "свипа", "свипов"),
        plural(envelope.source.events, "событие", "события", "событий"),
        envelope.source.record_sha256,
        envelope.source.journal_sha256,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn renders_documented_example_and_digests_bit_for_bit() {
        let starts: Vec<i64> = (0..12).map(|n| if n < 6 { n } else { n + 10 }).collect();
        let base_us = parse_python_utc("2026-12-07T08:00:00Z", "base").unwrap().0;
        let freq_json = "[100000000,100100000,100200000]";
        let levels_json = "[-95.0,-96.0,-97.0]";
        let settings_json = r#"{"adapter":"simulator","rbw_hz":10000}"#;

        let mut sweeps = Vec::new();
        for (idx, &sec) in starts.iter().enumerate() {
            let id = format!("sweep-{idx:03}");
            let s_us = base_us + sec * 1_000_000;
            let e_us = s_us + 500_000;
            let s_raw = format!("2026-12-07T08:00:{sec:02}.000000Z");
            let e_raw = format!("2026-12-07T08:00:{sec:02}.500000Z");
            let (_, s_can) = parse_python_utc(&s_raw, "start").unwrap();
            let (_, e_can) = parse_python_utc(&e_raw, "end").unwrap();
            let digest = sweep_row_digest(&[
                &id,
                "session",
                "stream",
                &s_raw,
                &e_raw,
                freq_json,
                levels_json,
                "dBm",
                settings_json,
            ]);
            sweeps.push(JournalSweepInput {
                id,
                session_id: "session".into(),
                stream_id: "stream".into(),
                started_us: s_us,
                started_at: s_can,
                ended_us: e_us,
                ended_at: e_can,
                sha256: digest,
            });
        }

        let session_body = r#"{"session":{"contract_version":1,"created_at":"2026-12-07T08:00:00Z","ended_at":null,"id":"session","metadata":{},"name":"Смена","started_at":null,"state":"draft","streams":[{"capabilities":[],"device":"tinySA Ultra","firmware":null,"id":"stream","label":"","level_unit":"dBm","model":null,"port":null,"role":"spectrum_analyzer","serial_number":null,"session_id":"session","settings":{},"state":"disconnected"}]}}"#;
        let mut ev_hasher = Sha256::new();
        let mut listed = Vec::new();
        let mut add_ev = |seq: u64,
                          kind: &str,
                          raw_t: &str,
                          payload: Option<&str>,
                          stream: Option<&str>,
                          state: Option<&str>| {
            update_event_digest(&mut ev_hasher, seq, kind, raw_t, payload);
            if is_lifecycle_event(kind) {
                let (_, can_t) = parse_python_utc(raw_t, "occurred_at").unwrap();
                listed.push(JournalEventEntry {
                    sequence: seq,
                    event_type: kind.into(),
                    occurred_at: can_t,
                    stream_id: stream.map(str::to_owned),
                    state: state.map(str::to_owned),
                });
            }
        };
        add_ev(
            1,
            "session.created",
            "2026-12-07T08:00:00Z",
            Some(session_body),
            None,
            None,
        );
        add_ev(
            2,
            "session.started",
            "2026-12-07T08:00:00Z",
            Some(session_body),
            None,
            None,
        );
        for (i, &sec) in starts[..6].iter().enumerate() {
            let t = if sec == 0 {
                "2026-12-07T08:00:00Z".to_owned()
            } else {
                format!("2026-12-07T08:00:{sec:02}Z")
            };
            add_ev(3 + i as u64, "sweep.received", &t, None, None, None);
        }
        add_ev(
            9,
            "device.state",
            "2026-12-07T08:00:05.500000Z",
            Some(r#"{"state":"error","stream_id":"stream"}"#),
            Some("stream"),
            Some("error"),
        );
        add_ev(
            10,
            "device.state",
            "2026-12-07T08:00:15.500000Z",
            Some(r#"{"state":"running","stream_id":"stream"}"#),
            Some("stream"),
            Some("running"),
        );
        for (i, &sec) in starts[6..].iter().enumerate() {
            let t = format!("2026-12-07T08:00:{sec:02}Z");
            add_ev(11 + i as u64, "sweep.received", &t, None, None, None);
        }
        add_ev(
            17,
            "session.stopped",
            "2026-12-07T08:00:21.500000Z",
            Some(session_body),
            None,
            None,
        );

        let mut counts = BTreeMap::new();
        counts.insert("device.state".into(), 2);
        counts.insert("session.created".into(), 1);
        counts.insert("session.started".into(), 1);
        counts.insert("session.stopped".into(), 1);
        counts.insert("sweep.received".into(), 12);

        let events_input = JournalEventsInput {
            events: listed,
            counts,
            total: 17,
            sha256: hex_lower(&ev_hasher.finalize()),
        };

        let req = validate_journal_request(&json!({})).unwrap();
        let env = build_journal_envelope(&sweeps, events_input, &req, 17, 12).unwrap();
        assert_eq!(
            env.source.record_sha256,
            "3350465eaff7d5665603eed286148a6fbf6534f772857028d329810fd668a67b"
        );
        let expected_text = concat!(
            "Журнал сеанса по архиву\n\n",
            "Описывает события сеанса и непрерывность записи потока по архиву сеанса. Это не заключение о том, что было в эфире.\n\n",
            "Условия. Сеанс \"session\", поток \"stream\". Период не ограничен: входят все свипы потока, записанные в архив. Запись потока: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:21.500000Z, 21.5 с: 12 свипов. Медианный цикл записи 1 с; разрыв — промежуток между свипами длиннее 3 с (3 медианных цикла). Учитываются события сеанса с порядковым номером не больше 17 и свипы, поступившие в архив с порядковым номером не больше 12.\n\n",
            "События сеанса за период (5 событий):\n",
            "- 2026-12-07T08:00:00Z (№1): сеанс создан.\n",
            "- 2026-12-07T08:00:00Z (№2): сеанс запущен.\n",
            "- 2026-12-07T08:00:05.500000Z (№9): поток \"stream\": состояние прибора — ошибка.\n",
            "- 2026-12-07T08:00:15.500000Z (№10): поток \"stream\": состояние прибора — работает.\n",
            "- 2026-12-07T08:00:21.500000Z (№17): сеанс остановлен.\n",
            "События других типов за период: sweep.received — 12. Они не перечисляются: событие sweep.received — это сам свип, остальные типы журнал только считает.\n\n",
            "Непрерывность записи. Разрыв длиннее 3 с: 1; на него приходится 10.5 с из 21.5 с записи (48.84 %).\n",
            "- с 2026-12-07T08:00:05.500000Z по 2026-12-07T08:00:16Z (10.5 с) между свипами \"sweep-005\" и \"sweep-006\"; события сеанса за это время: №9 — поток \"stream\": состояние прибора — ошибка; №10 — поток \"stream\": состояние прибора — работает.\n\n",
            "Что этим не доказано.\n",
            "- Журнал относится к событиям и свипам, записанным в архив к моменту чтения.\n",
            "- Журнал описывает запись, а не эфир: что происходило в эфире во время разрыва, по нему не определяется.\n",
            "- Разрыв — не обязательно потеря данных: поток могли остановить или перестроить; журнал показывает только то, что служба сеанса записала в архив.\n",
            "- Порог разрыва посчитан по медианному циклу записи, а не по модели прибора: пропуски не длиннее порога разрывом не считаются.\n",
        );
        assert_eq!(render_journal(&env.journal), expected_text);
    }

    #[test]
    fn validates_request_bounds_and_decimal_gap_microseconds() {
        assert_eq!(gap_microseconds(2.675).unwrap(), 2_675_000);
        assert_eq!(gap_microseconds(0.000_001).unwrap(), 1);
        assert!(gap_microseconds(0.000_000_4).is_err());
        assert!(gap_microseconds(-1.0).is_err());
        assert!(gap_microseconds(f64::NAN).is_err());

        assert!(validate_journal_request(&json!(["bad"])).is_err());
        assert!(validate_journal_request(&json!({"unknown": 1})).is_err());
        assert!(validate_journal_request(&json!({"stream_id": "   "})).is_err());
        assert!(validate_journal_request(&json!({"from": "2026-12-07T08:00:00"})).is_err()); // naive rejected
        assert!(
            validate_journal_request(&json!({
                "from": "2026-12-07T08:00:10Z",
                "until": "2026-12-07T08:00:10Z"
            }))
            .is_err()
        );
        let ok = validate_journal_request(&json!({
            "stream_id": "stream-1",
            "from": "2026-12-07T11:00:00+03:00",
            "until": "2026-12-07T08:05:00.500000Z",
            "max_gap_seconds": 2.675
        }))
        .unwrap();
        assert_eq!(ok.from.as_deref(), Some("2026-12-07T08:00:00Z"));
        assert_eq!(ok.until.as_deref(), Some("2026-12-07T08:05:00.500000Z"));
        assert_eq!(ok.max_gap_us, Some(2_675_000));
    }

    #[test]
    fn handles_single_sweep_and_even_cycle_half_microsecond_median() {
        let base_us = parse_python_utc("2026-12-07T08:00:00Z", "base").unwrap().0;
        let single = vec![JournalSweepInput {
            id: "s-1".into(),
            session_id: "sess".into(),
            stream_id: "strm".into(),
            started_us: base_us,
            started_at: "2026-12-07T08:00:00Z".into(),
            ended_us: base_us + 100_000,
            ended_at: "2026-12-07T08:00:00.100000Z".into(),
            sha256: [0u8; 32],
        }];
        let req = validate_journal_request(&json!({})).unwrap();
        let env = build_journal_envelope(
            &single,
            JournalEventsInput {
                events: vec![],
                counts: BTreeMap::new(),
                total: 0,
                sha256: "0".repeat(64),
            },
            &req,
            0,
            1,
        )
        .unwrap();
        assert_eq!(env.journal.conditions.threshold_from, "none");
        assert_eq!(env.journal.conditions.median_cycle_seconds, None);
        assert_eq!(env.journal.conditions.break_threshold_seconds, None);
        assert!(
            env.journal
                .not_established
                .iter()
                .any(|d| d.code == "counts")
        );

        // Three sweeps => 2 cycles of 1_000_000 us and 1_000_001 us => median = 1_000_000.5 us, 3x = 3_000_001.5 us.
        let three = vec![
            single[0].clone(),
            JournalSweepInput {
                id: "s-2".into(),
                started_us: base_us + 1_000_000,
                started_at: "2026-12-07T08:00:01Z".into(),
                ended_us: base_us + 1_000_000,
                ended_at: "2026-12-07T08:00:01Z".into(),
                ..single[0].clone()
            },
            JournalSweepInput {
                id: "s-3".into(),
                started_us: base_us + 2_000_001,
                started_at: "2026-12-07T08:00:02.000001Z".into(),
                ended_us: base_us + 2_000_001,
                ended_at: "2026-12-07T08:00:02.000001Z".into(),
                ..single[0].clone()
            },
        ];
        let env3 = build_journal_envelope(
            &three,
            JournalEventsInput {
                events: vec![],
                counts: BTreeMap::from([(SWEEP_EVENT.to_owned(), 3)]),
                total: 3,
                sha256: "0".repeat(64),
            },
            &req,
            3,
            3,
        )
        .unwrap();
        assert_eq!(
            env3.journal.conditions.median_cycle_seconds,
            Some(1_000_000.5 / 1_000_000.0)
        );
        assert_eq!(
            env3.journal.conditions.break_threshold_seconds,
            Some(3_000_001.5 / 1_000_000.0)
        );
    }
}
