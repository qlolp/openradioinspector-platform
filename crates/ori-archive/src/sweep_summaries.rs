//! Disposable projections. A missing projection falls back to the source in the same WAL snapshot.
use crate::{ArchiveError, Result, rows, validate};
use rusqlite::{Connection, Row, params};
use serde_json::{Value, json};

struct Spectrum<'a> {
    count: usize,
    min: i64,
    max: i64,
    frequency: i64,
    level: &'a Value,
}

impl<'a> Spectrum<'a> {
    fn from_validated(sweep: &'a Value) -> Self {
        let frequencies = sweep["frequencies_hz"].as_array().expect("validated grid");
        let levels = sweep["levels"].as_array().expect("validated levels");
        let mut peak = 0;
        let mut highest = levels[0].as_f64().expect("validated number");
        for (index, level) in levels.iter().enumerate().skip(1) {
            let current = level.as_f64().expect("validated number");
            if current > highest {
                peak = index;
                highest = current;
            }
        }
        Self {
            count: levels.len(),
            min: frequencies[0].as_i64().expect("validated Hz"),
            max: frequencies[frequencies.len() - 1]
                .as_i64()
                .expect("validated Hz"),
            frequency: frequencies[peak].as_i64().expect("validated Hz"),
            level: &levels[peak],
        }
    }
}

pub(crate) fn insert(db: &Connection, sweep: &Value, sequence: i64) -> Result<()> {
    let peak = Spectrum::from_validated(sweep);
    db.prepare_cached(
        "INSERT INTO ori_sweep_summaries_v1
         (sweep_id,ingestion_sequence,point_count,min_hz,max_hz,peak_hz,peak_level_json) VALUES(?,?,?,?,?,?,?)",
    )?
    .execute(params![
        sweep["id"].as_str(),
        sequence,
        peak.count as i64,
        peak.min,
        peak.max,
        peak.frequency,
        serde_json::to_string(peak.level)?
    ])?;
    Ok(())
}

pub(crate) fn read(db: &Connection, row: &Row<'_>) -> Result<Value> {
    let id: String = row.get("sweep_id")?;
    if let Some(count) = row.get::<_, Option<i64>>("point_count")? {
        let raw: String = row.get("peak_level_json")?;
        let level = crate::parse_json_value(raw.as_bytes(), raw.len())?;
        if !level.as_f64().is_some_and(f64::is_finite) {
            return Err(ArchiveError::Corrupt("invalid summary peak level".into()));
        }
        return Ok(json!({
            "id":id, "session_id":row.get::<_,String>("session_id")?,
            "stream_id":row.get::<_,String>("stream_id")?, "level_unit":row.get::<_,String>("level_unit")?,
            "interval":{"started_at":validate::format_time(&row.get::<_,String>("started_at")?)?,
                        "ended_at":validate::format_time(&row.get::<_,String>("ended_at")?)?},
            "point_count":count, "min_frequency_hz":row.get::<_,i64>("min_hz")?,
            "max_frequency_hz":row.get::<_,i64>("max_hz")?, "peak_frequency_hz":row.get::<_,i64>("peak_hz")?,
            "peak_level":level
        }));
    }
    let mut sweep = rows::get_sweep(db, &id)?.ok_or(ArchiveError::NotFound)?;
    validate::sweep(&mut sweep)?;
    validate::format_original_times(&mut sweep);
    let peak = Spectrum::from_validated(&sweep);
    Ok(json!({
        "id":id, "session_id":sweep["session_id"], "stream_id":sweep["stream_id"],
        "interval":sweep["interval"], "level_unit":sweep["level_unit"], "point_count":peak.count,
        "min_frequency_hz":peak.min, "max_frequency_hz":peak.max,
        "peak_frequency_hz":peak.frequency, "peak_level":peak.level
    }))
}
