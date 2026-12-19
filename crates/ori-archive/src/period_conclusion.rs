//! Atomic read-only period observation conclusion reader over SQLite.

use crate::{Archive, ArchiveError, Result};
use ori_monitoring::journal::{parse_python_utc, plural, shown, sweep_row_digest};
use ori_monitoring::period::{
    PeriodBuilder, PeriodConclusionEnvelope, PeriodRequest, PeriodSweepInput,
};
use rusqlite::{Connection, OptionalExtension, params_from_iter};
use serde_json::Value;
use std::collections::BTreeMap;

pub const MAX_PERIOD_SWEEPS: usize = 500_000;
const CHUNK: usize = 500;
const MAX_COMPARISON_POINTS: usize = 16_384;
const MAX_FREQUENCY_HZ: i64 = 9_007_199_254_740_991;

const NOT_ARCHIVE: &str = "Файл не является архивом сеансов OpenRadioInspector";
const NO_ORDER: &str = "В архиве нет порядка поступления свипов: откройте архив программой текущей версии один раз, чтобы схема обновилась, и повторите";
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

fn parse_grid(raw_grid: &str) -> Option<Vec<i64>> {
    let grid: Vec<i64> = serde_json::from_str(raw_grid).ok()?;
    if grid.is_empty() || grid.len() > MAX_COMPARISON_POINTS {
        return None;
    }
    let mut prev: i64 = -1;
    for &hz in &grid {
        if !(0..=MAX_FREQUENCY_HZ).contains(&hz) || (prev >= 0 && hz < prev) {
            return None;
        }
        prev = hz;
    }
    Some(grid)
}

fn parse_levels(raw_levels: &str, expected_len: usize) -> Option<Vec<f64>> {
    let levels: Vec<f64> = serde_json::from_str(raw_levels).ok()?;
    if levels.len() != expected_len {
        return None;
    }
    let mut sum = 0.0_f64;
    for &v in &levels {
        if !v.is_finite() {
            return None;
        }
        sum += v;
    }
    if !sum.is_finite() {
        return None;
    }
    Some(levels)
}

fn parse_settings(raw_settings: &str) -> Option<Value> {
    let parsed: Value = serde_json::from_str(raw_settings).ok()?;
    parsed.is_object().then_some(parsed)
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

pub(crate) fn read_session_boundary_tx(
    db: &Connection,
    session_id: &str,
) -> Result<std::result::Result<u64, String>> {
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

    let boundary_i64: i64 = db.query_row(
        "SELECT COALESCE(MAX(sequence), 0) FROM sweep_ingestion WHERE session_id = ?1",
        [session_id],
        |r| r.get(0),
    )?;
    if boundary_i64 < 0 {
        return Ok(Err(
            "Граница поступления должна быть целым неотрицательным числом".to_owned(),
        ));
    }
    Ok(Ok(boundary_i64 as u64))
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn stream_period_sweeps_at_boundary_tx<F>(
    db: &Connection,
    session_id: &str,
    boundary: u64,
    stream_id: Option<&str>,
    from: Option<&str>,
    from_us: Option<i64>,
    until: Option<&str>,
    until_us: Option<i64>,
    unscheduled_message: &str,
    mut on_sweep: F,
) -> Result<std::result::Result<String, String>>
where
    F: FnMut(&PeriodSweepInput<'_>) -> std::result::Result<(), String>,
{
    let boundary_i64 = boundary as i64;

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
        return Ok(Err(unscheduled_message.to_owned()));
    }

    type SweepKey = (i64, String, i64, String);
    let mut groups: BTreeMap<String, Vec<SweepKey>> = BTreeMap::new();
    {
        let sql = if stream_id.is_some() {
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
            if from_us.is_none_or(|b| b <= moment_us) && until_us.is_none_or(|u| moment_us < u) {
                groups
                    .entry(owner)
                    .or_default()
                    .push((moment_us, sweep_id, rowid, started_str));
            }
            Ok(None)
        };
        if let Some(stream) = stream_id {
            let mut rows = stmt.query(rusqlite::params![session_id, boundary_i64, stream])?;
            while let Some(row) = rows.next()? {
                if let Some(err) = handle_row(row)? {
                    return Ok(Err(err));
                }
            }
        } else {
            let mut rows = stmt.query(rusqlite::params![session_id, boundary_i64])?;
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

    let chosen = if let Some(explicit) = stream_id {
        Some(explicit.to_owned())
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
            in_period(from, until)
        )));
    }
    keys.sort_by(|a, b| (a.0, a.1.as_bytes()).cmp(&(b.0, b.1.as_bytes())));

    let mut cached_freq_json = String::new();
    let mut cached_grid: Vec<i64> = Vec::new();
    let mut cached_settings_json = String::new();
    let mut cached_settings: Option<Value> = None;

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
                row_stream,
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
            if cached_grid.is_empty() || *freq_json != cached_freq_json {
                let Some(grid) = parse_grid(freq_json) else {
                    return Ok(Err(damaged_sweep(sweep_id)));
                };
                cached_freq_json.clone_from(freq_json);
                cached_grid = grid;
            }
            let Some(levels) = parse_levels(levels_json, cached_grid.len()) else {
                return Ok(Err(damaged_sweep(sweep_id)));
            };
            let settings_ref = if let Some(ref st) = cached_settings
                && *settings_json == cached_settings_json
            {
                st
            } else {
                let Some(parsed_st) = parse_settings(settings_json) else {
                    return Ok(Err(damaged_sweep(sweep_id)));
                };
                cached_settings_json.clone_from(settings_json);
                cached_settings = Some(parsed_st);
                cached_settings.as_ref().expect("just cached settings")
            };
            let digest = sweep_row_digest(&[
                sweep_id,
                row_session,
                row_stream,
                started_raw,
                ended_raw,
                freq_json,
                levels_json,
                level_unit,
                settings_json,
            ]);
            if let Err(err) = on_sweep(&PeriodSweepInput {
                id: sweep_id,
                session_id: row_session,
                stream_id: row_stream,
                started_us: *started_us,
                started_at: started_str,
                ended_us,
                ended_at: &ended_str,
                frequencies_hz: &cached_grid,
                levels: &levels,
                settings: settings_ref,
                sha256: digest,
            }) {
                return Ok(Err(err));
            }
        }
    }

    Ok(Ok(chosen.expect("non-empty keys require chosen stream")))
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn stream_period_sweeps_tx<F>(
    db: &Connection,
    session_id: &str,
    stream_id: Option<&str>,
    from: Option<&str>,
    from_us: Option<i64>,
    until: Option<&str>,
    until_us: Option<i64>,
    unscheduled_message: &str,
    on_sweep: F,
) -> Result<std::result::Result<u64, String>>
where
    F: FnMut(&PeriodSweepInput<'_>) -> std::result::Result<(), String>,
{
    let boundary = match read_session_boundary_tx(db, session_id)? {
        Ok(b) => b,
        Err(err) => return Ok(Err(err)),
    };
    match stream_period_sweeps_at_boundary_tx(
        db,
        session_id,
        boundary,
        stream_id,
        from,
        from_us,
        until,
        until_us,
        unscheduled_message,
        on_sweep,
    )? {
        Ok(_chosen) => Ok(Ok(boundary)),
        Err(err) => Ok(Err(err)),
    }
}

fn read_period_tx(
    db: &Connection,
    session_id: &str,
    request: &PeriodRequest,
) -> Result<std::result::Result<PeriodConclusionEnvelope, String>> {
    let mut builder = PeriodBuilder::new(request.threshold_dbm, request.durations_seconds.clone());
    match stream_period_sweeps_tx(
        db,
        session_id,
        request.stream_id.as_deref(),
        request.from.as_deref(),
        request.from_us,
        request.until.as_deref(),
        request.until_us,
        UNSCHEDULED,
        |sweep| builder.add(sweep),
    )? {
        Ok(boundary) => Ok(builder.finish(request, boundary)),
        Err(err) => Ok(Err(err)),
    }
}

impl Archive {
    pub async fn period_conclusion(
        &self,
        session_id: &str,
        request: PeriodRequest,
    ) -> Result<std::result::Result<PeriodConclusionEnvelope, String>> {
        let session_id = session_id.to_owned();
        self.inner
            .read(move |db| read_period_tx(db, &session_id, &request))
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ArchiveConfig;
    use ori_monitoring::period::validate_period_request;
    use serde_json::json;

    #[tokio::test(flavor = "current_thread")]
    async fn archive_period_conclusion_handles_out_of_order_runs_edges_and_errors() {
        let dir = tempfile::tempdir().unwrap();
        let archive = Archive::open(ArchiveConfig::new(dir.path().join("period.sqlite"))).unwrap();

        archive
            .create_session(json!({
                "id": "session",
                "name": "Смена",
                "created_at": "2026-12-07T08:00:00Z",
                "streams": [
                    {
                        "id": "stream",
                        "device": "tinySA Ultra",
                        "role": "spectrum_analyzer",
                        "level_unit": "dBm"
                    },
                    {
                        "id": "second",
                        "device": "Synthetic RFE",
                        "role": "spectrum_analyzer",
                        "level_unit": "dBm"
                    }
                ]
            }))
            .await
            .unwrap();

        let first_grid = json!([100_000_000, 100_100_000, 100_200_000]);
        let second_grid = json!([433_920_000, 433_930_000, 433_940_000]);
        let mut sweeps = Vec::new();
        for number in (0..12_usize).rev() {
            let start_sec = if number < 6 { number } else { number + 20 };
            let (grid, levels) = if number < 6 {
                let lvls = if number == 3 {
                    json!([-95.0, -70.0, -97.0])
                } else {
                    json!([-95.0, -96.0, -97.0])
                };
                (first_grid.clone(), lvls)
            } else {
                (second_grid.clone(), json!([-90.0, -91.0, -92.0]))
            };
            sweeps.push(json!({
                "id": format!("sweep-{number:03}"),
                "session_id": "session",
                "stream_id": "stream",
                "interval": {
                    "started_at": format!("2026-12-07T08:00:{start_sec:02}.000000Z"),
                    "ended_at": format!("2026-12-07T08:00:{start_sec:02}.500000Z")
                },
                "frequencies_hz": grid,
                "levels": levels,
                "level_unit": "dBm",
                "settings": {"adapter": "simulator", "rbw_hz": 10000, "sequence": number}
            }));
        }
        archive.append_sweeps(sweeps).await.unwrap();

        let req = validate_period_request(&json!({
            "threshold_dbm": -80,
            "durations_seconds": [1.0]
        }))
        .unwrap();

        assert!(matches!(
            archive.period_conclusion("missing", req.clone()).await,
            Err(ArchiveError::NotFound)
        ));

        let env = archive
            .period_conclusion("session", req)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(
            env.conclusion.method,
            "archive_period_observation_conclusion"
        );
        assert_eq!(env.source.sweeps, 12);
        assert_eq!(env.conclusion.runs.len(), 2);
        assert_eq!(env.conclusion.registered.exceeding_samples, 1);
        assert_eq!(env.conclusion.registered.samples, 36);
        assert_eq!(env.conclusion.between_sweeps.count, 11);
        assert_eq!(env.conclusion.between_sweeps.total_seconds, 25.5);
        assert_eq!(
            env.source.record_sha256,
            "b33e2e0df190fa6e10da8b94b25bb714c3ea53dae5e5bccf68b47f42b7530c7f"
        );

        let req_edges = validate_period_request(&json!({
            "stream_id": "stream",
            "from": "2026-12-07T08:00:00Z",
            "until": "2026-12-07T08:01:00Z",
            "threshold_dbm": -80,
            "durations_seconds": [1.0]
        }))
        .unwrap();
        let env_edges = archive
            .period_conclusion("session", req_edges)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(env_edges.conclusion.conditions.after_seconds, Some(28.5));
        assert!(
            env_edges
                .conclusion
                .not_established
                .iter()
                .any(|d| d.code == "period_edges")
        );

        archive.close().await.unwrap();
    }
}
