//! A single WAL snapshot of recent originals for a duty desk cursor.
use crate::query_indexes::DUTY_MS;
use crate::{Archive, ArchiveError, Result, rows, validate};
use chrono::{DateTime, SecondsFormat, TimeDelta};
use rusqlite::{Connection, params};
use serde::Serialize;
use serde_json::Value;

pub const DUTY_SWEEP_LIMIT: usize = 70;
const DETECTION_WINDOW: usize = 5;
const MAX_INPUT_BYTES: usize = 4 * 1024 * 1024;

#[derive(Serialize)]
pub struct DutySnapshot {
    pub session: Value,
    /// One bucket per stream in persisted stream order. Duty snapshots put the latest
    /// original first; room visits put the earliest original first.
    pub records: Vec<Vec<Value>>,
    pub input_bytes: usize,
}

struct Record {
    id: String,
    bytes: i64,
    start: String,
    end: String,
}

fn source_records(
    db: &Connection,
    session: &str,
    stream: &str,
    receiver: bool,
    through: &str,
    remaining: &mut usize,
) -> Result<Vec<Value>> {
    let (table, size, limit) = if receiver {
        (
            "observations",
            "length(CAST(metadata_json AS BLOB)) + length(CAST(mode AS BLOB)) + COALESCE(length(CAST(audio_uri AS BLOB)),0)",
            1,
        )
    } else {
        (
            "sweeps",
            "length(CAST(frequencies_json AS BLOB)) + length(CAST(levels_json AS BLOB)) + length(CAST(settings_json AS BLOB))",
            DUTY_SWEEP_LIMIT,
        )
    };
    // The portable SQLite index locates the millisecond. The canonical UTC
    // predicate and tie-break retain the original microseconds and source IDs.
    let sql = format!(
        "SELECT id,{size},context_utc(started_at),context_utc(ended_at) FROM {table}
        WHERE session_id=?1 AND stream_id=?2 AND {DUTY_MS}<=julianday(substr(?3,1,23)||'Z')
        AND context_utc(ended_at)<=?3
        ORDER BY {DUTY_MS} DESC,context_utc(ended_at) DESC,id DESC LIMIT ?4"
    );
    let mut statement = db.prepare(&sql)?;
    let mut select = |cutoff: &str, count: usize| -> Result<Vec<Record>> {
        let records =
            statement.query_map(params![session, stream, cutoff, count as i64], |row| {
                Ok(Record {
                    id: row.get(0)?,
                    bytes: row.get(1)?,
                    start: row.get(2)?,
                    end: row.get(3)?,
                })
            })?;
        Ok(records.collect::<std::result::Result<Vec<_>, _>>()?)
    };
    let mut selected = select(through, limit)?;
    if selected.len() == DUTY_SWEEP_LIMIT {
        let instant = |text: &str| {
            DateTime::parse_from_rfc3339(text).map_err(|_| crate::error::invalid("source UTC"))
        };
        let reference_end = instant(&selected[DETECTION_WINDOW].end)?;
        let reference_start = instant(&selected.last().expect("full sample").start)?;
        if reference_end - reference_start < TimeDelta::seconds(60) {
            // Fast USB capture would otherwise never span the baseline minimum.
            // Keep the five sequential decisions and seek prior originals on a
            // 1.25 s grid. A missing original adds no synthetic sample.
            selected.truncate(DETECTION_WINDOW);
            for n in 0..DUTY_SWEEP_LIMIT - DETECTION_WINDOW {
                let Some(at) =
                    reference_end.checked_sub_signed(TimeDelta::milliseconds(1250 * n as i64))
                else {
                    break;
                };
                let cutoff = at.to_rfc3339_opts(SecondsFormat::Micros, true);
                let Some(record) = select(&cutoff, 1)?.pop() else {
                    break;
                };
                if selected.last().is_none_or(|prior| prior.id != record.id) {
                    selected.push(record)
                }
            }
        }
    }
    let mut bucket = Vec::with_capacity(selected.len());
    for record in selected {
        let size = usize::try_from(record.bytes).map_err(|_| ArchiveError::QueryBudget)?;
        *remaining = remaining
            .checked_sub(size.saturating_add(record.id.len()).saturating_add(256))
            .ok_or(ArchiveError::QueryBudget)?;
        let raw = if receiver {
            rows::get_observation(db, &record.id)?
        } else {
            rows::get_sweep(db, &record.id)?
        };
        bucket.push(raw.ok_or(ArchiveError::NotFound)?);
    }
    Ok(bucket)
}

impl Archive {
    pub async fn duty_snapshot(&self, session_id: &str, through: &str) -> Result<DutySnapshot> {
        let session_id = session_id.to_owned();
        let through = validate::utc(through)?;
        let budget = MAX_INPUT_BYTES.min(self.inner.config.max_response_bytes);
        let mut remaining = budget;
        self.inner
            .read(move |db| {
                let session = rows::session(db, &session_id)?.ok_or(ArchiveError::NotFound)?;
                let streams = session["streams"]
                    .as_array()
                    .ok_or_else(|| crate::error::invalid("stream list"))?;
                if streams.len() > 3 {
                    return Err(crate::error::invalid(
                        "duty snapshot supports at most three streams",
                    ));
                }
                let mut records = Vec::new();
                for stream in streams {
                    records.push(source_records(
                        db,
                        &session_id,
                        stream["id"]
                            .as_str()
                            .ok_or_else(|| crate::error::invalid("stream ID"))?,
                        stream["role"] == "receiver",
                        &through,
                        &mut remaining,
                    )?);
                }
                Ok(DutySnapshot {
                    session,
                    records,
                    input_bytes: budget - remaining,
                })
            })
            .await
    }
}
