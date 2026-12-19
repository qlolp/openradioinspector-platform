//! Atomic read-only session journal and stream continuity reader over SQLite.

use crate::{Archive, ArchiveError, Result};
use ori_monitoring::journal::{
    JournalEventEntry, JournalEventsInput, JournalRequest, JournalSweepInput, LIFECYCLE_EVENTS,
    SessionJournalEnvelope, build_journal_envelope, hex_lower, is_lifecycle_event,
    parse_python_utc, plural, shown, sweep_row_digest, update_event_digest,
};
use rusqlite::{Connection, OptionalExtension, params_from_iter};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub const MAX_PERIOD_SWEEPS: usize = 500_000;
pub const MAX_PERIOD_EVENTS: usize = 1_000_000;
pub const MAX_JOURNAL_EVENTS: usize = 20_000;
const CHUNK: usize = 500;
const MAX_COMPARISON_POINTS: usize = 16_384;
const MAX_FREQUENCY_HZ: i64 = 9_007_199_254_740_991;

const NOT_ARCHIVE: &str = "Файл не является архивом сеансов OpenRadioInspector";
const NO_ORDER: &str = "В архиве нет порядка поступления свипов: откройте архив программой текущей версии один раз, чтобы схема обновилась, и повторите";
const NO_JOURNAL: &str = "В архиве нет журнала событий сеанса: откройте архив программой текущей версии один раз, чтобы схема обновилась, и повторите";
const UNSCHEDULED: &str = "Архив не согласован: есть свипы сеанса без порядкового номера поступления; заключение не строится";

fn with_spaces(number: usize) -> String {
    let digits = number.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (idx, ch) in digits.chars().enumerate() {
        if idx > 0 && (digits.len() - idx).is_multiple_of(3) {
            out.push(' ');
        }
        out.push(ch);
    }
    out
}

fn in_period(start: Option<&str>, until: Option<&str>) -> String {
    match (start, until) {
        (Some(s), Some(u)) => format!(" за период с {s} по {u}"),
        (Some(s), None) => format!(" за период с {s}"),
        (None, Some(u)) => format!(" за период до {u}"),
        (None, None) => String::new(),
    }
}

fn damaged_sweep(sweep_id: &str) -> String {
    format!(
        "Свип {} в архиве некорректен: нужны время, частоты и конечные уровни dBm одной длины",
        shown(sweep_id)
    )
}

fn damaged_event(sequence: i64) -> String {
    format!(
        "Событие №{sequence} в архиве некорректно: нужно время, а событию состояния прибора — поток и состояние"
    )
}

fn validate_grid(raw_grid: &str) -> Option<usize> {
    struct GridVisitor;
    impl<'de> serde::de::Visitor<'de> for GridVisitor {
        type Value = usize;
        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("monotonic integer Hz frequency array")
        }
        fn visit_seq<A>(self, mut seq: A) -> std::result::Result<usize, A::Error>
        where
            A: serde::de::SeqAccess<'de>,
        {
            let mut count = 0_usize;
            let mut prev: i64 = -1;
            while let Some(hz) = seq.next_element::<i64>()? {
                count += 1;
                if count > MAX_COMPARISON_POINTS
                    || !(0..=MAX_FREQUENCY_HZ).contains(&hz)
                    || (prev >= 0 && hz < prev)
                {
                    return Err(serde::de::Error::custom("invalid frequency grid"));
                }
                prev = hz;
            }
            if count == 0 {
                return Err(serde::de::Error::custom("empty frequency grid"));
            }
            Ok(count)
        }
    }
    let mut de = serde_json::Deserializer::from_str(raw_grid);
    use serde::Deserializer as _;
    let len = de.deserialize_seq(GridVisitor).ok()?;
    de.end().ok()?;
    Some(len)
}

fn validate_levels(raw_levels: &str, expected_len: usize) -> bool {
    struct LevelsVisitor(usize);
    impl<'de> serde::de::Visitor<'de> for LevelsVisitor {
        type Value = bool;
        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("finite f64 level array")
        }
        fn visit_seq<A>(self, mut seq: A) -> std::result::Result<bool, A::Error>
        where
            A: serde::de::SeqAccess<'de>,
        {
            let mut count = 0_usize;
            let mut sum = 0.0_f64;
            while let Some(v) = seq.next_element::<f64>()? {
                count += 1;
                if count > self.0 || !v.is_finite() {
                    return Err(serde::de::Error::custom("invalid level"));
                }
                sum += v;
            }
            Ok(count == self.0 && sum.is_finite())
        }
    }
    let mut de = serde_json::Deserializer::from_str(raw_levels);
    use serde::Deserializer as _;
    matches!(de.deserialize_seq(LevelsVisitor(expected_len)), Ok(true)) && de.end().is_ok()
}

fn validate_settings(raw_settings: &str) -> bool {
    serde_json::from_str::<Value>(raw_settings)
        .ok()
        .is_some_and(|v| v.is_object())
}

fn decode_lifecycle_event(
    sequence: i64,
    kind: &str,
    happened_str: String,
    payload: Option<&str>,
) -> std::result::Result<JournalEventEntry, String> {
    let Some(raw) = payload else {
        return Err(damaged_event(sequence));
    };
    let Ok(body) = serde_json::from_str::<Value>(raw) else {
        return Err(damaged_event(sequence));
    };
    let Some(obj) = body.as_object() else {
        return Err(damaged_event(sequence));
    };
    if kind == "device.state" {
        let stream = obj
            .get("stream_id")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| damaged_event(sequence))?;
        let state = obj
            .get("state")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| damaged_event(sequence))?;
        Ok(JournalEventEntry {
            sequence: sequence as u64,
            event_type: kind.to_owned(),
            occurred_at: happened_str,
            stream_id: Some(stream.to_owned()),
            state: Some(state.to_owned()),
        })
    } else {
        if !obj.get("session").is_some_and(Value::is_object) {
            return Err(damaged_event(sequence));
        }
        Ok(JournalEventEntry {
            sequence: sequence as u64,
            event_type: kind.to_owned(),
            occurred_at: happened_str,
            stream_id: None,
            state: None,
        })
    }
}

fn table_exists(db: &Connection, name: &str) -> Result<bool> {
    Ok(db
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1",
            [name],
            |r| r.get::<_, i64>(0),
        )
        .optional()?
        .is_some())
}

fn read_journal_tx(
    db: &Connection,
    session_id: &str,
    request: &JournalRequest,
) -> Result<std::result::Result<SessionJournalEnvelope, String>> {
    if !table_exists(db, "sessions")? || !table_exists(db, "sweeps")? {
        return Ok(Err(NOT_ARCHIVE.to_owned()));
    }
    if !table_exists(db, "sweep_ingestion")? {
        return Ok(Err(NO_ORDER.to_owned()));
    }
    let has_session = db
        .query_row("SELECT 1 FROM sessions WHERE id = ?1", [session_id], |r| {
            r.get::<_, i64>(0)
        })
        .optional()?
        .is_some();
    if !has_session {
        return Err(ArchiveError::NotFound);
    }
    if !table_exists(db, "events")? {
        return Ok(Err(NO_JOURNAL.to_owned()));
    }

    let boundary_i64: i64 = db.query_row(
        "SELECT COALESCE(MAX(sequence), 0) FROM events WHERE session_id = ?1",
        [session_id],
        |r| r.get(0),
    )?;
    let sweeps_boundary_i64: i64 = db.query_row(
        "SELECT COALESCE(MAX(sequence), 0) FROM sweep_ingestion WHERE session_id = ?1",
        [session_id],
        |r| r.get(0),
    )?;
    if boundary_i64 < 0 || sweeps_boundary_i64 < 0 {
        return Ok(Err(
            "Граница поступления должна быть целым неотрицательным числом".to_owned(),
        ));
    }
    let boundary = boundary_i64 as u64;
    let sweeps_boundary = sweeps_boundary_i64 as u64;

    // 1. Read session events up to `boundary`.
    let mut listed = Vec::new();
    let mut counts: BTreeMap<String, usize> = BTreeMap::new();
    let mut ev_hasher = Sha256::new();
    let mut total_events = 0usize;
    {
        let mut stmt = db.prepare(
            "SELECT sequence, event_type, occurred_at, \
             CASE WHEN event_type IN (?1, ?2, ?3, ?4) THEN payload_json END \
             FROM events WHERE session_id = ?5 AND sequence <= ?6 ORDER BY sequence",
        )?;
        let mut rows = stmt.query(rusqlite::params![
            LIFECYCLE_EVENTS[0],
            LIFECYCLE_EVENTS[1],
            LIFECYCLE_EVENTS[2],
            LIFECYCLE_EVENTS[3],
            session_id,
            boundary_i64,
        ])?;
        while let Some(row) = rows.next()? {
            let sequence: i64 = row.get(0)?;
            let kind: String = row.get(1)?;
            let moment_raw: String = row.get(2)?;
            let payload: Option<String> = row.get(3)?;
            if sequence < 1 || kind.trim().is_empty() {
                return Ok(Err(damaged_event(sequence)));
            }
            let Ok((happened_us, happened_str)) = parse_python_utc(&moment_raw, "время события")
            else {
                return Ok(Err(damaged_event(sequence)));
            };
            if request.from_us.is_some_and(|b| happened_us < b)
                || request.until_us.is_some_and(|u| happened_us >= u)
            {
                continue;
            }
            total_events += 1;
            if total_events > MAX_PERIOD_EVENTS {
                return Ok(Err(format!(
                    "За период записано {total_events} событий, это больше {}; сузьте период ключами --from и --until",
                    with_spaces(MAX_PERIOD_EVENTS)
                )));
            }
            *counts.entry(kind.clone()).or_insert(0) += 1;
            let lifecycle = is_lifecycle_event(&kind);
            if lifecycle && payload.is_none() {
                return Ok(Err(damaged_event(sequence)));
            }
            update_event_digest(
                &mut ev_hasher,
                sequence as u64,
                &kind,
                &moment_raw,
                payload.as_deref(),
            );
            if lifecycle {
                if listed.len() >= MAX_JOURNAL_EVENTS {
                    return Ok(Err(format!(
                        "За период записано {} событий сеанса, это больше {}; сузьте период ключами --from и --until",
                        listed.len() + 1,
                        with_spaces(MAX_JOURNAL_EVENTS)
                    )));
                }
                match decode_lifecycle_event(sequence, &kind, happened_str, payload.as_deref()) {
                    Ok(entry) => listed.push(entry),
                    Err(msg) => return Ok(Err(msg)),
                }
            }
        }
    }
    let events_input = JournalEventsInput {
        events: listed,
        counts,
        total: total_events,
        sha256: hex_lower(&ev_hasher.finalize()),
    };

    // 2. Check unscheduled sweeps and scan sweep keys up to `sweeps_boundary`.
    let unscheduled = db
        .query_row(
            "SELECT 1 FROM sweeps s WHERE s.session_id = ?1 AND NOT EXISTS \
             (SELECT 1 FROM sweep_ingestion i WHERE i.sweep_id = s.id \
              AND i.session_id = s.session_id AND i.stream_id = s.stream_id) LIMIT 1",
            [session_id],
            |r| r.get::<_, i64>(0),
        )
        .optional()?
        .is_some();
    if unscheduled {
        return Ok(Err(UNSCHEDULED.to_owned()));
    }

    type SweepKey = (i64, String, i64, String);
    let mut groups: BTreeMap<String, Vec<SweepKey>> = BTreeMap::new();
    {
        let sql = if request.stream_id.is_some() {
            "SELECT s.rowid, s.id, s.stream_id, s.session_id, s.started_at \
             FROM sweep_ingestion i JOIN sweeps s ON s.id = i.sweep_id \
             WHERE i.session_id = ?1 AND i.sequence <= ?2 AND i.stream_id = ?3"
        } else {
            "SELECT s.rowid, s.id, s.stream_id, s.session_id, s.started_at \
             FROM sweep_ingestion i JOIN sweeps s ON s.id = i.sweep_id \
             WHERE i.session_id = ?1 AND i.sequence <= ?2"
        };
        let mut stmt = db.prepare(sql)?;
        let mut handle_row = |row: &rusqlite::Row<'_>| -> Result<Option<String>> {
            let rowid: i64 = row.get(0)?;
            let sweep_id: String = row.get(1)?;
            let owner: String = row.get(2)?;
            let row_session: String = row.get(3)?;
            let started_raw: String = row.get(4)?;
            if row_session != session_id {
                return Ok(Some(damaged_sweep(&sweep_id)));
            }
            let Ok((moment_us, started_str)) = parse_python_utc(&started_raw, "started_at") else {
                return Ok(Some(damaged_sweep(&sweep_id)));
            };
            if request.from_us.is_none_or(|b| b <= moment_us)
                && request.until_us.is_none_or(|u| moment_us < u)
            {
                groups
                    .entry(owner)
                    .or_default()
                    .push((moment_us, sweep_id, rowid, started_str));
            }
            Ok(None)
        };
        if let Some(stream) = &request.stream_id {
            let mut rows =
                stmt.query(rusqlite::params![session_id, sweeps_boundary_i64, stream])?;
            while let Some(row) = rows.next()? {
                if let Some(err) = handle_row(row)? {
                    return Ok(Err(err));
                }
            }
        } else {
            let mut rows = stmt.query(rusqlite::params![session_id, sweeps_boundary_i64])?;
            while let Some(row) = rows.next()? {
                if let Some(err) = handle_row(row)? {
                    return Ok(Err(err));
                }
            }
        }
    }

    let total_sweeps: usize = groups.values().map(Vec::len).sum();
    if total_sweeps > MAX_PERIOD_SWEEPS {
        return Ok(Err(format!(
            "За период записано {total_sweeps} свипов, это больше {}; разделите период ключами --from и --until или укажите один поток ключом --stream",
            with_spaces(MAX_PERIOD_SWEEPS)
        )));
    }

    let chosen = if let Some(explicit) = &request.stream_id {
        Some(explicit.clone())
    } else if groups.len() > 1 {
        return Ok(Err(format!(
            "В сеансе за период {} записи; перечислите их ключом --list и укажите один ключом --stream",
            plural(groups.len(), "поток", "потока", "потоков")
        )));
    } else {
        groups.keys().next().cloned()
    };

    let mut keys = chosen
        .as_ref()
        .and_then(|s| groups.remove(s))
        .unwrap_or_default();
    if keys.is_empty() {
        let where_clause = match &chosen {
            Some(stream) => format!("потоке {}", shown(stream)),
            None => format!("сеансе {}", shown(session_id)),
        };
        return Ok(Err(format!(
            "В {where_clause}{} нет свипов",
            in_period(request.from.as_deref(), request.until.as_deref())
        )));
    }
    keys.sort_by(|a, b| (a.0, a.1.as_bytes()).cmp(&(b.0, b.1.as_bytes())));

    // 3. Fetch sweep rows in chunks, validate, and compute exact 9-field SHA-256 digests.
    let mut items = Vec::with_capacity(keys.len());
    let mut cached_freq_json = String::new();
    let mut cached_grid_len: Option<usize> = None;

    for chunk in keys.chunks(CHUNK) {
        let placeholders = std::iter::repeat_n("?", chunk.len())
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT rowid, id, session_id, stream_id, started_at, ended_at, \
             frequencies_json, levels_json, level_unit, settings_json \
             FROM sweeps WHERE rowid IN ({placeholders})"
        );
        let mut stmt = db.prepare(&sql)?;
        let mut rows = stmt.query(params_from_iter(chunk.iter().map(|entry| entry.2)))?;
        let mut found: BTreeMap<i64, [String; 9]> = BTreeMap::new();
        while let Some(row) = rows.next()? {
            let rowid: i64 = row.get(0)?;
            found.insert(
                rowid,
                [
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                    row.get(6)?,
                    row.get(7)?,
                    row.get(8)?,
                    row.get(9)?,
                ],
            );
        }
        for (started_us, key_id, rowid, started_str) in chunk {
            let Some(fields) = found.remove(rowid) else {
                return Ok(Err(damaged_sweep(key_id)));
            };
            let [
                sweep_id,
                row_session,
                stream_id,
                started_raw,
                ended_raw,
                freq_json,
                levels_json,
                level_unit,
                settings_json,
            ] = &fields;
            if sweep_id.trim().is_empty() || level_unit != "dBm" {
                return Ok(Err(damaged_sweep(sweep_id)));
            }
            let Ok((ended_us, ended_str)) = parse_python_utc(ended_raw, "ended_at") else {
                return Ok(Err(damaged_sweep(sweep_id)));
            };
            if ended_us < *started_us {
                return Ok(Err(damaged_sweep(sweep_id)));
            }
            let grid_len = if let Some(cached) = cached_grid_len
                && *freq_json == cached_freq_json
            {
                cached
            } else {
                let Some(len) = validate_grid(freq_json) else {
                    return Ok(Err(damaged_sweep(sweep_id)));
                };
                cached_freq_json.clone_from(freq_json);
                cached_grid_len = Some(len);
                len
            };
            if !validate_levels(levels_json, grid_len) || !validate_settings(settings_json) {
                return Ok(Err(damaged_sweep(sweep_id)));
            }
            let digest = sweep_row_digest(&[
                sweep_id,
                row_session,
                stream_id,
                started_raw,
                ended_raw,
                freq_json,
                levels_json,
                level_unit,
                settings_json,
            ]);
            items.push(JournalSweepInput {
                id: sweep_id.clone(),
                session_id: row_session.clone(),
                stream_id: stream_id.clone(),
                started_us: *started_us,
                started_at: started_str.clone(),
                ended_us,
                ended_at: ended_str,
                sha256: digest,
            });
        }
    }

    Ok(build_journal_envelope(
        &items,
        events_input,
        request,
        boundary,
        sweeps_boundary,
    ))
}

impl Archive {
    pub async fn session_journal(
        &self,
        session_id: &str,
        request: JournalRequest,
    ) -> Result<std::result::Result<SessionJournalEnvelope, String>> {
        let session_id = session_id.to_owned();
        self.inner
            .read(move |db| read_journal_tx(db, &session_id, &request))
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{ArchiveConfig, EventDraft};
    use ori_monitoring::journal::validate_journal_request;
    use serde_json::json;

    #[tokio::test(flavor = "current_thread")]
    async fn archive_session_journal_tracks_breaks_events_digests_and_errors() {
        let dir = tempfile::tempdir().unwrap();
        let archive = Archive::open(ArchiveConfig::new(dir.path().join("journal.sqlite"))).unwrap();

        let session_val = json!({
            "id": "session-j",
            "contract_version": 1,
            "name": "Смена 1",
            "state": "draft",
            "created_at": "2026-12-07T08:00:00Z",
            "started_at": null,
            "ended_at": null,
            "metadata": {},
            "streams": [
                {
                    "id": "spectrum-j",
                    "device": "Synthetic tinySA",
                    "role": "spectrum_analyzer",
                    "level_unit": "dBm",
                    "label": "spectrum-j",
                    "port": null,
                    "model": null,
                    "serial_number": null,
                    "firmware": null,
                    "state": "disconnected",
                    "capabilities": [],
                    "settings": {}
                },
                {
                    "id": "second-j",
                    "device": "Synthetic RFE",
                    "role": "spectrum_analyzer",
                    "level_unit": "dBm",
                    "label": "second-j",
                    "port": null,
                    "model": null,
                    "serial_number": null,
                    "firmware": null,
                    "state": "disconnected",
                    "capabilities": [],
                    "settings": {}
                }
            ]
        });
        archive.create_session(session_val.clone()).await.unwrap();

        let mut running = session_val.clone();
        running["state"] = json!("running");
        running["started_at"] = json!("2026-12-07T08:00:00Z");
        archive
            .save_session(
                running,
                Some(EventDraft {
                    event_type: "session.started".into(),
                    occurred_at: "2026-12-07T08:00:00Z".into(),
                    session_id: Some("session-j".into()),
                    payload: json!({"session": {"id": "session-j", "name": "Смена 1"}}),
                }),
            )
            .await
            .unwrap();

        let starts = [0_u64, 1, 2, 3, 14, 15, 16, 17];
        let mut sweeps = Vec::new();
        for (idx, sec) in starts.iter().enumerate() {
            sweeps.push(json!({
                "id": format!("sweep-{idx:03}"),
                "session_id": "session-j",
                "stream_id": "spectrum-j",
                "interval": {
                    "started_at": format!("2026-12-07T08:00:{sec:02}.000000Z"),
                    "ended_at": format!("2026-12-07T08:00:{sec:02}.500000Z")
                },
                "frequencies_hz": [100_000_000, 100_100_000, 100_200_000],
                "levels": [-95.0, -90.0, -92.0],
                "level_unit": "dBm",
                "settings": {"adapter": "simulator", "rbw_hz": 10000}
            }));
        }
        archive.append_sweeps(sweeps).await.unwrap();

        // Missing session returns NotFound.
        let req_default = validate_journal_request(&json!({})).unwrap();
        assert!(matches!(
            archive
                .session_journal("missing", req_default.clone())
                .await,
            Err(ArchiveError::NotFound)
        ));

        // Default median_cycle break detection finds the 10.5s break between sweep-003 and sweep-004.
        let env = archive
            .session_journal("session-j", req_default)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(env.journal.method, "archive_session_journal");
        assert_eq!(env.source.session_id, "session-j");
        assert_eq!(env.source.stream_id, "spectrum-j");
        assert_eq!(env.source.sweeps, 8);
        assert_eq!(env.journal.conditions.threshold_from, "median_cycle");
        assert_eq!(env.journal.breaks.count, 1);
        assert_eq!(env.journal.breaks.total_seconds, 10.5);
        assert_eq!(env.source.record_sha256.len(), 64);
        assert_eq!(env.source.journal_sha256.len(), 64);

        // Explicit max_gap_seconds = 12.0 suppresses the 10.5s break.
        let req_gap = validate_journal_request(&json!({
            "stream_id": "spectrum-j",
            "max_gap_seconds": 12.0
        }))
        .unwrap();
        let env_gap = archive
            .session_journal("session-j", req_gap)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(env_gap.max_gap_seconds, Some(12.0));
        assert_eq!(env_gap.journal.conditions.threshold_from, "option");
        assert_eq!(env_gap.journal.breaks.count, 0);

        // Second stream sweep triggers ambiguity when stream_id is omitted.
        archive
            .append_sweeps(vec![json!({
                "id": "second-001",
                "session_id": "session-j",
                "stream_id": "second-j",
                "interval": {
                    "started_at": "2026-12-07T08:00:01.000000Z",
                    "ended_at": "2026-12-07T08:00:01.500000Z"
                },
                "frequencies_hz": [100_000_000, 100_100_000],
                "levels": [-91.0, -92.0],
                "level_unit": "dBm",
                "settings": {"adapter": "simulator"}
            })])
            .await
            .unwrap();
        let ambiguous = archive
            .session_journal("session-j", validate_journal_request(&json!({})).unwrap())
            .await
            .unwrap();
        assert!(ambiguous.unwrap_err().contains("2 потока записи"));

        let single = archive
            .session_journal(
                "session-j",
                validate_journal_request(&json!({"stream_id": "second-j"})).unwrap(),
            )
            .await
            .unwrap()
            .unwrap();
        assert_eq!(single.source.sweeps, 1);
        assert_eq!(single.journal.conditions.threshold_from, "none");

        archive.close().await.unwrap();
    }
}
