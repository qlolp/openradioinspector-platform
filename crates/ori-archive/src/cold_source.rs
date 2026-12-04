//! Decode exactly one restored original after checking its cataloged field fingerprint.
use crate::{ArchiveError, Result, rows};
use rusqlite::{Connection, types::ValueRef};
use serde_json::Value;
use sha2::{Digest, Sha256};

pub const COLD_SOURCE_BYTE_LIMIT: usize = 2 * 1024 * 1024;

/// The caller owns a bounded read-only transaction on a recognized measurement-day file.
pub fn verified_cold_source(
    db: &Connection,
    kind: &str,
    session: &str,
    stream: &str,
    id: &str,
    fingerprint: &[u8],
) -> Result<Value> {
    // Field order is the v1 day-file fingerprint contract shared with history_segment.indexed_sources.
    let sql = match kind {
        "sweep" => "SELECT s.id,s.session_id,s.stream_id,s.started_at,s.ended_at,s.frequencies_json,
            s.levels_json,s.level_unit,s.settings_json,i.sequence FROM sweeps s
            CROSS JOIN sweep_ingestion i ON i.sweep_id=s.id AND i.session_id=s.session_id AND i.stream_id=s.stream_id
            WHERE s.id=? AND s.session_id=? AND s.stream_id=?",
        "observation" => "SELECT o.id,o.session_id,o.stream_id,o.started_at,o.ended_at,o.frequency_hz,
            o.mode,o.level,o.level_unit,o.squelch_open,o.decoded_mode,o.audio_uri,o.metadata_json,p.level_bits_le
            FROM observations o LEFT JOIN ori_observation_level_bits p ON p.observation_id=o.id
            WHERE o.id=? AND o.session_id=? AND o.stream_id=?",
        _ => return Err(ArchiveError::NotFound),
    };
    let mut stmt = db.prepare(sql)?;
    let columns = stmt.column_count();
    let mut cursor = stmt.query([id, session, stream])?;
    let row = cursor.next()?.ok_or(ArchiveError::NotFound)?;
    let mut digest = Sha256::new();
    let mut remaining = COLD_SOURCE_BYTE_LIMIT;
    for column in 0..columns {
        let number;
        let (tag, data): (u8, &[u8]) = match row.get_ref(column)? {
            ValueRef::Null => (b'n', &[]),
            ValueRef::Integer(n) => {
                number = n.to_be_bytes();
                (b'i', &number)
            }
            ValueRef::Real(n) => {
                number = n.to_be_bytes();
                (b'f', &number)
            }
            ValueRef::Text(bytes) => (b't', bytes),
            ValueRef::Blob(bytes) => (b'b', bytes),
        };
        remaining = remaining
            .checked_sub(data.len())
            .ok_or(ArchiveError::QueryBudget)?;
        digest.update([tag]);
        digest.update((data.len() as u64).to_be_bytes());
        digest.update(data);
    }
    if digest.finalize().as_slice() != fingerprint {
        return Err(ArchiveError::Corrupt(
            "restored source fingerprint mismatch".into(),
        ));
    }
    let original = if kind == "sweep" {
        rows::sweep(row)?
    } else {
        rows::observation(row)?
    };
    crate::actor::check_response_size(&original, COLD_SOURCE_BYTE_LIMIT)?;
    Ok(original)
}
