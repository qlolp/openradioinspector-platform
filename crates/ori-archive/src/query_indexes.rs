//! Versioned derived indexes. Canonical v6/v4 and precision v1 stay readable by
//! the rollback server; no original row, ID, time or measurement is rewritten.
use crate::{ArchiveError, Result};
use rusqlite::Connection;

pub(crate) fn check(db: &Connection) -> Result<()> {
    let exists: bool = db.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='ori_archive_query_schema')",[],|row|row.get(0))?;
    if !exists {
        return Ok(());
    }
    let rows = db
        .prepare("SELECT singleton,version FROM ori_archive_query_schema LIMIT 2")?
        .query_map([], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?)))?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    if rows.len() != 1 || rows[0].0 != 1 || rows[0].1 < 1 {
        return Err(ArchiveError::Corrupt("query index schema metadata".into()));
    }
    if rows[0].1 != 1 {
        return Err(ArchiveError::UnsupportedSchema {
            domain: "query_indexes",
            version: rows[0].1,
        });
    }
    Ok(())
}

// SQLite versions disagree on rounding fractions like .999850. Truncate
// before conversion, retaining legacy offsets. See session_store._DUTY_MS.
pub(crate) const DUTY_MS: &str = "julianday(CASE
    WHEN substr(ended_at,20,4) GLOB '.[0-9][0-9][0-9]'
    THEN substr(ended_at,1,23)||ltrim(substr(ended_at,24),'0123456789')
    ELSE ended_at END)";

pub(crate) fn install(db: &Connection) -> Result<()> {
    db.execute_batch(&format!("CREATE TABLE IF NOT EXISTS ori_archive_query_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL);
        INSERT OR IGNORE INTO ori_archive_query_schema VALUES(1,1);
        DROP INDEX IF EXISTS ori_duty_sweep_time_v1;
        DROP INDEX IF EXISTS ori_duty_observation_time_v1;
        CREATE INDEX IF NOT EXISTS ori_duty_sweep_time_v2 ON sweeps(session_id,stream_id,{DUTY_MS} DESC);
        CREATE INDEX IF NOT EXISTS ori_duty_observation_time_v2 ON observations(session_id,stream_id,{DUTY_MS} DESC);
        CREATE INDEX IF NOT EXISTS ori_monitoring_event_cursor ON monitoring_records(kind,project_id,json_extract(payload,'$.event_id'),id);"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_duty_indexes_migrate_to_portable_milliseconds() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE monitoring_records(kind,project_id,payload,id);
             CREATE TABLE sweeps(session_id,stream_id,ended_at);
             CREATE TABLE observations(session_id,stream_id,ended_at);
             CREATE INDEX ori_duty_sweep_time_v1 ON sweeps(session_id,stream_id,julianday(ended_at) DESC);
             CREATE INDEX ori_duty_observation_time_v1 ON observations(session_id,stream_id,julianday(ended_at) DESC);
             INSERT INTO sweeps VALUES('s','a','2026-12-12T20:13:38.999850Z');
             INSERT INTO observations VALUES('s','r','2026-12-12T21:13:38.999850+01:00');",
        ).unwrap();
        install(&db).unwrap();
        install(&db).unwrap();
        for (table, kind) in [("sweeps", "sweep"), ("observations", "observation")] {
            let sql=format!("SELECT ended_at FROM {table} INDEXED BY ori_duty_{kind}_time_v2
                WHERE session_id='s' AND stream_id IN ('a','r') AND {DUTY_MS}=julianday('2026-12-12T20:13:38.999Z')");
            let original: String = db.query_row(&sql, [], |r| r.get(0)).unwrap();
            assert!(original.contains(".999850"));
        }
        let old: i64 = db
            .query_row(
                "SELECT count(*) FROM sqlite_master WHERE name GLOB 'ori_duty_*_time_v1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(old, 0);
    }
}
