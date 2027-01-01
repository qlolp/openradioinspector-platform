//! Versioned additive storage for scalar readings of `sensor` streams.
//! The canonical `user_version` stays unchanged, so older writers keep
//! opening the archive and ignore these tables. The tables are created in the
//! transaction of the first scalar write, so archives without sensors stay as is.
use crate::{Archive, ArchiveError, CommittedBatch, Mutation, Result, error::invalid, validate};
use rusqlite::{Connection, OptionalExtension, Row, params, params_from_iter};
use serde_json::{Value, json};
use std::collections::HashSet;

pub const SCALAR_SCHEMA_VERSION: i64 = 1;
pub const SCALAR_BATCH_LIMIT: usize = 128;
pub const SCALAR_PAGE_LIMIT: usize = 1000;
/// Marks a `sensor` stream. The shared v1 role enum is closed for older
/// clients and cores, so such streams are stored and served with the legacy
/// `simulator` role and this capability.
pub const SENSOR_STREAM_CAPABILITY: &str = "ori.sensor.v1";
const QUALITIES: [&str; 3] = ["good", "degraded", "invalid"];
const FIELDS: [&str; 10] = [
    "id",
    "session_id",
    "stream_id",
    "channel",
    "value",
    "unit",
    "quality",
    "interval",
    "adapter",
    "simulated",
];

const DDL: &str = "CREATE TABLE IF NOT EXISTS ori_scalar_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL);
INSERT OR IGNORE INTO ori_scalar_schema VALUES(1,1);
CREATE TABLE IF NOT EXISTS ori_scalar_measurements(
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    value_bits_le BLOB NOT NULL CHECK(length(value_bits_le)=8),
    unit TEXT NOT NULL,
    quality TEXT NOT NULL CHECK(quality IN ('good','degraded','invalid')),
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    adapter TEXT NOT NULL,
    simulated INTEGER NOT NULL CHECK(simulated IN (0,1)),
    FOREIGN KEY(stream_id,session_id) REFERENCES streams(id,session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ori_scalar_stream ON ori_scalar_measurements(stream_id,sequence);
CREATE INDEX IF NOT EXISTS ori_scalar_channel ON ori_scalar_measurements(stream_id,channel,sequence);";

const COLUMNS: &str = "SELECT sequence,id,session_id,stream_id,channel,value_bits_le,unit,quality,started_at,ended_at,adapter,simulated FROM ori_scalar_measurements";

fn exists(db: &Connection, name: &str) -> Result<bool> {
    Ok(db
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            [name],
            |r| r.get::<_, i64>(0),
        )
        .optional()?
        .is_some())
}

pub(crate) fn check(db: &Connection) -> Result<()> {
    let metadata = exists(db, "ori_scalar_schema")?;
    if metadata != exists(db, "ori_scalar_measurements")? {
        return Err(ArchiveError::Corrupt(
            "incomplete scalar measurement extension".into(),
        ));
    }
    if !metadata {
        return Ok(());
    }
    let rows = db
        .prepare("SELECT singleton,version FROM ori_scalar_schema LIMIT 2")?
        .query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)))?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let [(1, version)] = rows[..] else {
        return Err(ArchiveError::Corrupt("scalar schema metadata".into()));
    };
    if version < 1 {
        return Err(ArchiveError::Corrupt("scalar schema metadata".into()));
    }
    if version > SCALAR_SCHEMA_VERSION {
        return Err(ArchiveError::UnsupportedSchema {
            domain: "scalar",
            version,
        });
    }
    Ok(())
}

pub(crate) fn install(db: &Connection) -> Result<()> {
    if !exists(db, "ori_scalar_measurements")? {
        db.execute_batch(DDL)?;
    }
    Ok(())
}

pub fn valid_scalar_channel(channel: &str) -> bool {
    !channel.is_empty()
        && channel.len() <= 64
        && channel
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_')
}

fn bounded<'a>(value: &'a Value, key: &str, max: usize) -> Result<&'a str> {
    let text = validate::text(value, key)?;
    if text.len() > max {
        return Err(invalid(key));
    }
    Ok(text)
}

fn field<'a>(value: &'a Value, key: &str) -> &'a str {
    value[key].as_str().expect("validated scalar field")
}

pub(crate) fn validate_batch(items: &mut [Value]) -> Result<()> {
    if items.is_empty() || items.len() > SCALAR_BATCH_LIMIT {
        return Err(invalid("scalar batch count"));
    }
    let mut ids = HashSet::new();
    for item in items.iter_mut() {
        let object = item.as_object().ok_or_else(|| invalid("scalar"))?;
        if object.len() != FIELDS.len() || !FIELDS.iter().all(|f| object.contains_key(*f)) {
            return Err(invalid("scalar fields"));
        }
        for key in ["id", "session_id", "stream_id"] {
            validate::text(item, key)?;
        }
        if !ids.insert(field(item, "id").to_owned()) {
            return Err(invalid("duplicate source ID"));
        }
        if !valid_scalar_channel(validate::text(item, "channel")?) {
            return Err(invalid("channel"));
        }
        bounded(item, "unit", 64)?;
        bounded(item, "adapter", 64)?;
        if !QUALITIES.contains(&validate::text(item, "quality")?) {
            return Err(invalid("quality"));
        }
        if !item["simulated"].is_boolean() {
            return Err(invalid("simulated"));
        }
        let number = item["value"]
            .as_f64()
            .filter(|v| v.is_finite())
            .ok_or_else(|| invalid("value"))?;
        let interval = &item["interval"];
        let start = validate::utc(validate::text(interval, "started_at")?)?;
        let end = validate::utc(validate::text(interval, "ended_at")?)?;
        if end < start {
            return Err(invalid("ended_at precedes started_at"));
        }
        item["value"] = json!(number);
        item["interval"] = json!({"started_at": start, "ended_at": end});
    }
    Ok(())
}

pub fn is_sensor_stream(stream: &Value) -> bool {
    stream["role"] == "simulator"
        && stream["capabilities"]
            .as_array()
            .is_some_and(|c| c.iter().any(|c| c == SENSOR_STREAM_CAPABILITY))
}

/// Rewrite a stream declared with `role: "sensor"` into its compatible form.
pub fn mark_sensor_stream(stream: &mut Value) -> Result<()> {
    if stream.get("role").and_then(Value::as_str) != Some("sensor") {
        return Ok(());
    }
    stream["role"] = json!("simulator");
    if stream.get("capabilities").is_none() {
        stream["capabilities"] = json!([]);
    }
    validate::strings(stream, "capabilities")?;
    if !is_sensor_stream(stream) {
        stream["capabilities"]
            .as_array_mut()
            .expect("validated capabilities")
            .push(json!(SENSOR_STREAM_CAPABILITY));
    }
    Ok(())
}

pub(crate) fn insert(db: &Connection, mut item: Value) -> Result<Value> {
    let (session, stream) = (field(&item, "session_id"), field(&item, "stream_id"));
    let owner: Option<(String, String)> = db
        .prepare_cached("SELECT role,capabilities_json FROM streams WHERE id=? AND session_id=?")?
        .query_row([stream, session], |r| Ok((r.get(0)?, r.get(1)?)))
        .optional()?;
    let sensor = owner.is_some_and(|(role, capabilities)| {
        is_sensor_stream(&json!({"role": role,
            "capabilities": serde_json::from_str::<Value>(&capabilities).unwrap_or_default()}))
    });
    if !sensor {
        return Err(ArchiveError::Conflict);
    }
    let (channel, unit) = (field(&item, "channel"), field(&item, "unit"));
    let known: Option<String> = db
        .prepare_cached(
            "SELECT unit FROM ori_scalar_measurements WHERE stream_id=? AND channel=? ORDER BY sequence LIMIT 1",
        )?
        .query_row([stream, channel], |r| r.get(0))
        .optional()?;
    if known.is_some_and(|known| known != unit) {
        return Err(ArchiveError::Conflict);
    }
    let bits = item["value"]
        .as_f64()
        .expect("validated scalar value")
        .to_le_bytes();
    db.prepare_cached("INSERT INTO ori_scalar_measurements(id,session_id,stream_id,channel,value_bits_le,unit,quality,started_at,ended_at,adapter,simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?)")?
        .execute(params![
            field(&item, "id"),
            session,
            stream,
            channel,
            &bits[..],
            unit,
            field(&item, "quality"),
            field(&item["interval"], "started_at"),
            field(&item["interval"], "ended_at"),
            field(&item, "adapter"),
            item["simulated"].as_bool(),
        ])?;
    item["sequence"] = json!(db.last_insert_rowid());
    Ok(item)
}

fn decode(bits: Vec<u8>) -> Result<f64> {
    let bits: [u8; 8] = bits
        .try_into()
        .map_err(|_| ArchiveError::Corrupt("scalar value length".into()))?;
    let value = f64::from_le_bytes(bits);
    if !value.is_finite() {
        return Err(ArchiveError::Corrupt("nonfinite scalar value".into()));
    }
    Ok(value)
}

pub(crate) fn validate_rows(db: &Connection) -> Result<()> {
    check(db)?;
    if !exists(db, "ori_scalar_measurements")? {
        return Ok(());
    }
    let mut statement = db.prepare("SELECT value_bits_le FROM ori_scalar_measurements")?;
    let mut rows = statement.query([])?;
    while let Some(row) = rows.next()? {
        decode(row.get(0)?)?;
    }
    Ok(())
}

fn row(r: &Row<'_>) -> Result<Value> {
    let text = |i: usize| r.get::<_, String>(i);
    Ok(json!({
        "sequence": r.get::<_, i64>(0)?,
        "id": text(1)?,
        "session_id": text(2)?,
        "stream_id": text(3)?,
        "channel": text(4)?,
        "value": decode(r.get(5)?)?,
        "unit": text(6)?,
        "quality": text(7)?,
        "interval": {"started_at": text(8)?, "ended_at": text(9)?},
        "adapter": text(10)?,
        "simulated": r.get::<_, bool>(11)?,
    }))
}

/// Newest-first page of one stream's readings.
#[derive(Clone, Debug)]
pub struct ScalarQuery {
    pub session_id: String,
    pub stream_id: String,
    pub channel: Option<String>,
    /// Return only readings with a smaller sequence.
    pub before: Option<i64>,
    pub limit: usize,
}

impl Archive {
    /// Commit readings atomically and publish one `scalar.received` event
    /// per stream in the batch.
    pub async fn append_scalars(&self, values: Vec<Value>) -> Result<CommittedBatch> {
        self.apply(vec![Mutation::Scalars(values)]).await
    }

    pub async fn scalar_measurements(&self, query: ScalarQuery) -> Result<Value> {
        crate::validate_limit(query.limit, SCALAR_PAGE_LIMIT)?;
        if query.before.is_some_and(|b| b < 1) {
            return Err(invalid("before"));
        }
        if query
            .channel
            .as_deref()
            .is_some_and(|c| !valid_scalar_channel(c))
        {
            return Err(invalid("channel"));
        }
        self.inner
            .read(move |db| {
                if !exists(db, "ori_scalar_measurements")? {
                    return Ok(json!({"items": []}));
                }
                let mut sql = format!("{COLUMNS} WHERE stream_id=? AND session_id=?");
                let mut args: Vec<rusqlite::types::Value> =
                    vec![query.stream_id.into(), query.session_id.into()];
                if let Some(channel) = query.channel {
                    sql.push_str(" AND channel=?");
                    args.push(channel.into());
                }
                if let Some(before) = query.before {
                    sql.push_str(" AND sequence<?");
                    args.push(before.into());
                }
                sql.push_str(" ORDER BY sequence DESC LIMIT ?");
                args.push((query.limit as i64 + 1).into());
                let mut statement = db.prepare_cached(&sql)?;
                let mut rows = statement.query(params_from_iter(args))?;
                let mut items = Vec::new();
                while let Some(r) = rows.next()? {
                    items.push(row(r)?);
                }
                let mut page = json!({});
                if items.len() > query.limit {
                    items.truncate(query.limit);
                    page["next_before"] = items[query.limit - 1]["sequence"].clone();
                }
                page["items"] = Value::Array(items);
                Ok(page)
            })
            .await
    }

    /// Latest reading of every channel, ordered by channel.
    pub async fn latest_scalars(&self, session: &str, stream: &str) -> Result<Value> {
        let (session, stream) = (session.to_owned(), stream.to_owned());
        self.inner
            .read(move |db| {
                if !exists(db, "ori_scalar_measurements")? {
                    return Ok(json!({"items": []}));
                }
                // Skip-scan the channel index so cost follows the channel count.
                let mut next = db.prepare_cached(
                    "SELECT channel FROM ori_scalar_measurements WHERE stream_id=? AND channel>? ORDER BY channel LIMIT 1",
                )?;
                let mut last = db.prepare_cached(&format!(
                    "{COLUMNS} WHERE stream_id=? AND channel=? AND session_id=? ORDER BY sequence DESC LIMIT 1"
                ))?;
                let mut items = Vec::new();
                let mut channel = String::new();
                while items.len() < SCALAR_PAGE_LIMIT {
                    let Some(found) = next
                        .query_row([&stream, &channel], |r| r.get::<_, String>(0))
                        .optional()?
                    else {
                        break;
                    };
                    channel = found;
                    let mut rows = last.query([&stream, &channel, &session])?;
                    if let Some(r) = rows.next()? {
                        items.push(row(r)?);
                    }
                }
                Ok(json!({"items": items}))
            })
            .await
    }
}
