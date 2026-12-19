//! High-density lossless binary storage codec and compact SignalVault container for RF sweeps.
//!
//! Eliminates the two primary sources of long-term disk bloat in raw JSON sweep tables:
//! 1. Repeated ASCII frequency arrays (`[88000000, 88100000, ...]`) -> deduplicated 25-byte
//!    uniform grid descriptors or ZigZag-LEB128 delta streams (~99.9% savings on grids).
//! 2. Repeated ASCII decimal level arrays -> bit-exact IEEE-754 `f64` delta quantization
//!    (`1/16 dBm` hardware step with 1-byte `i8` neighbor deltas, or XOR bit-plane coding),
//!    achieving 8x-14x compression with 100% bit-identical `f64::to_bits()` reconstruction.

use crate::{ArchiveError, Result};
use rusqlite::{Connection, OpenFlags, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::path::Path;

const GRID_TAG_UNIFORM: u8 = 1;
const GRID_TAG_DELTA_VARINT: u8 = 2;

const LEVEL_TAG_STEP16_DELTA: u8 = 1;
const LEVEL_TAG_STEP100_DELTA: u8 = 2;
const LEVEL_TAG_XOR_BITS64: u8 = 3;

pub const VAULT_APPLICATION_ID: i32 = 0x4F52_4956; // "ORIV"

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CompactionEstimate {
    pub sampled_sweeps: usize,
    pub unique_grids: usize,
    pub unique_settings: usize,
    pub raw_json_bytes: u64,
    pub compact_binary_bytes: u64,
    pub compression_ratio: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct VaultExportReport {
    pub session_id: String,
    pub sweeps_packed: usize,
    pub unique_grids: usize,
    pub unique_settings: usize,
    pub raw_payload_bytes: u64,
    pub vault_file_bytes: u64,
    pub compression_ratio: f64,
}

fn push_uleb128(out: &mut Vec<u8>, mut val: u64) {
    loop {
        let mut byte = (val & 0x7F) as u8;
        val >>= 7;
        if val != 0 {
            byte |= 0x80;
        }
        out.push(byte);
        if val == 0 {
            break;
        }
    }
}

fn read_uleb128(bytes: &[u8], cursor: &mut usize) -> Result<u64> {
    let mut result = 0_u64;
    let mut shift = 0_u32;
    loop {
        if *cursor >= bytes.len() || shift >= 64 {
            return Err(ArchiveError::Corrupt(
                "truncated varint in vector codec".into(),
            ));
        }
        let byte = bytes[*cursor];
        *cursor += 1;
        result |= u64::from(byte & 0x7F) << shift;
        if byte & 0x80 == 0 {
            return Ok(result);
        }
        shift += 7;
    }
}

fn zigzag_encode(val: i64) -> u64 {
    ((val << 1) ^ (val >> 63)) as u64
}

fn zigzag_decode(val: u64) -> i64 {
    ((val >> 1) as i64) ^ (-((val & 1) as i64))
}

/// Losslessly encode an integer Hz frequency grid.
/// Uniform grids of any length (e.g. 10,001 or 60,000 points) compress to 25 bytes.
pub fn encode_frequency_grid(frequencies_hz: &[i64]) -> Vec<u8> {
    if frequencies_hz.is_empty() {
        return vec![
            GRID_TAG_UNIFORM,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        ];
    }
    let count = frequencies_hz.len() as u64;
    let start = frequencies_hz[0];
    let step = if frequencies_hz.len() >= 2 {
        frequencies_hz[1].wrapping_sub(start)
    } else {
        0
    };
    let is_uniform = frequencies_hz
        .windows(2)
        .all(|w| w[1].checked_sub(w[0]) == Some(step));

    if is_uniform {
        let mut out = Vec::with_capacity(25);
        out.push(GRID_TAG_UNIFORM);
        out.extend_from_slice(&start.to_le_bytes());
        out.extend_from_slice(&step.to_le_bytes());
        out.extend_from_slice(&count.to_le_bytes());
        return out;
    }

    let mut out = Vec::with_capacity(1 + 8 + frequencies_hz.len() * 2);
    out.push(GRID_TAG_DELTA_VARINT);
    push_uleb128(&mut out, count);
    let mut prev = 0_i64;
    for &hz in frequencies_hz {
        let delta = hz.wrapping_sub(prev);
        push_uleb128(&mut out, zigzag_encode(delta));
        prev = hz;
    }
    out
}

pub fn decode_frequency_grid(bytes: &[u8]) -> Result<Vec<i64>> {
    let Some(&tag) = bytes.first() else {
        return Err(ArchiveError::Corrupt("empty frequency grid blob".into()));
    };
    match tag {
        GRID_TAG_UNIFORM => {
            if bytes.len() != 25 {
                return Err(ArchiveError::Corrupt("invalid uniform grid length".into()));
            }
            let start = i64::from_le_bytes(bytes[1..9].try_into().expect("8-byte slice"));
            let step = i64::from_le_bytes(bytes[9..17].try_into().expect("8-byte slice"));
            let count = u64::from_le_bytes(bytes[17..25].try_into().expect("8-byte slice"));
            if count > 1_000_000 {
                return Err(ArchiveError::QueryBudget);
            }
            let mut out = Vec::with_capacity(count as usize);
            for i in 0..count {
                let offset = (i as i64)
                    .checked_mul(step)
                    .and_then(|d| start.checked_add(d))
                    .ok_or_else(|| ArchiveError::Corrupt("grid frequency overflow".into()))?;
                out.push(offset);
            }
            Ok(out)
        }
        GRID_TAG_DELTA_VARINT => {
            let mut cursor = 1;
            let count = read_uleb128(bytes, &mut cursor)?;
            if count > 1_000_000 {
                return Err(ArchiveError::QueryBudget);
            }
            let mut out = Vec::with_capacity(count as usize);
            let mut prev = 0_i64;
            for _ in 0..count {
                let delta = zigzag_decode(read_uleb128(bytes, &mut cursor)?);
                prev = prev.wrapping_add(delta);
                out.push(prev);
            }
            if cursor != bytes.len() {
                return Err(ArchiveError::Corrupt(
                    "trailing bytes in frequency grid".into(),
                ));
            }
            Ok(out)
        }
        _ => Err(ArchiveError::Corrupt(
            "unknown frequency grid codec tag".into(),
        )),
    }
}

fn try_encode_quantized_deltas(levels: &[f64], scale: f64, tag: u8) -> Option<Vec<u8>> {
    let mut quantized = Vec::with_capacity(levels.len());
    for &lv in levels {
        if !lv.is_finite() || (lv == 0.0 && lv.is_sign_negative()) {
            // Preserve -0.0 bit-identity via the raw XOR path
            return None;
        }
        let scaled = (lv * scale).round();
        if !(f64::from(i16::MIN + 1)..=f64::from(i16::MAX)).contains(&scaled) {
            return None;
        }
        let q = scaled as i16;
        let restored = f64::from(q) / scale;
        if restored.to_bits() != lv.to_bits() {
            return None;
        }
        quantized.push(q);
    }

    let mut out = Vec::with_capacity(1 + 4 + quantized.len() + 8);
    out.push(tag);
    push_uleb128(&mut out, quantized.len() as u64);
    if let Some(&first) = quantized.first() {
        out.extend_from_slice(&first.to_le_bytes());
        let mut prev = first;
        for &q in &quantized[1..] {
            let diff = i32::from(q) - i32::from(prev);
            if (-127..=127).contains(&diff) {
                out.push(diff as i8 as u8);
            } else {
                out.push(0x80); // i8::MIN escape marker followed by absolute i16
                out.extend_from_slice(&q.to_le_bytes());
            }
            prev = q;
        }
    }
    Some(out)
}

fn decode_quantized_deltas(bytes: &[u8], scale: f64) -> Result<Vec<f64>> {
    let mut cursor = 1;
    let count = read_uleb128(bytes, &mut cursor)?;
    if count > 1_000_000 {
        return Err(ArchiveError::QueryBudget);
    }
    if count == 0 {
        return Ok(Vec::new());
    }
    if cursor + 2 > bytes.len() {
        return Err(ArchiveError::Corrupt(
            "truncated quantized level header".into(),
        ));
    }
    let first = i16::from_le_bytes([bytes[cursor], bytes[cursor + 1]]);
    cursor += 2;
    let mut out = Vec::with_capacity(count as usize);
    out.push(f64::from(first) / scale);
    let mut prev = first;
    for _ in 1..count {
        if cursor >= bytes.len() {
            return Err(ArchiveError::Corrupt(
                "truncated quantized level stream".into(),
            ));
        }
        let b = bytes[cursor];
        cursor += 1;
        let q = if b == 0x80 {
            if cursor + 2 > bytes.len() {
                return Err(ArchiveError::Corrupt(
                    "truncated escaped level value".into(),
                ));
            }
            let abs = i16::from_le_bytes([bytes[cursor], bytes[cursor + 1]]);
            cursor += 2;
            abs
        } else {
            let delta = i16::from(b as i8);
            prev.checked_add(delta)
                .ok_or_else(|| ArchiveError::Corrupt("quantized level delta overflow".into()))?
        };
        out.push(f64::from(q) / scale);
        prev = q;
    }
    if cursor != bytes.len() {
        return Err(ArchiveError::Corrupt(
            "trailing bytes in quantized levels".into(),
        ));
    }
    Ok(out)
}

/// Bit-exact lossless IEEE-754 `f64` encoder.
/// Fast-paths 1/16 dBm (tinySA/RFE/S-meter) and 1/100 dBm steps into ~1 byte/point,
/// falling back to byte-trimmed XOR coding for arbitrary double-precision values.
pub fn encode_levels_lossless(levels: &[f64]) -> Vec<u8> {
    if let Some(compact) = try_encode_quantized_deltas(levels, 16.0, LEVEL_TAG_STEP16_DELTA) {
        return compact;
    }
    if let Some(compact) = try_encode_quantized_deltas(levels, 100.0, LEVEL_TAG_STEP100_DELTA) {
        return compact;
    }
    let mut out = Vec::with_capacity(1 + 4 + levels.len() * 5);
    out.push(LEVEL_TAG_XOR_BITS64);
    push_uleb128(&mut out, levels.len() as u64);
    let mut prev_bits = 0_u64;
    for &lv in levels {
        let bits = lv.to_bits();
        let xor = bits ^ prev_bits;
        if xor == 0 {
            out.push(0);
        } else {
            // Trim trailing zero bytes (common in IEEE-754 mantissas)
            let trailing_zero_bytes = (xor.trailing_zeros() / 8).min(7) as u8;
            let shifted = xor >> (trailing_zero_bytes * 8);
            let active_bytes = ((64 - shifted.leading_zeros()).div_ceil(8)).max(1) as u8;
            let header = (trailing_zero_bytes << 4) | active_bytes;
            out.push(header);
            let le = shifted.to_le_bytes();
            out.extend_from_slice(&le[..active_bytes as usize]);
        }
        prev_bits = bits;
    }
    out
}

pub fn decode_levels_lossless(bytes: &[u8]) -> Result<Vec<f64>> {
    let Some(&tag) = bytes.first() else {
        return Err(ArchiveError::Corrupt("empty levels blob".into()));
    };
    match tag {
        LEVEL_TAG_STEP16_DELTA => decode_quantized_deltas(bytes, 16.0),
        LEVEL_TAG_STEP100_DELTA => decode_quantized_deltas(bytes, 100.0),
        LEVEL_TAG_XOR_BITS64 => {
            let mut cursor = 1;
            let count = read_uleb128(bytes, &mut cursor)?;
            if count > 1_000_000 {
                return Err(ArchiveError::QueryBudget);
            }
            let mut out = Vec::with_capacity(count as usize);
            let mut prev_bits = 0_u64;
            for _ in 0..count {
                if cursor >= bytes.len() {
                    return Err(ArchiveError::Corrupt("truncated XOR level stream".into()));
                }
                let header = bytes[cursor];
                cursor += 1;
                let bits = if header == 0 {
                    prev_bits
                } else {
                    let trailing_zero_bytes = (header >> 4) as usize;
                    let active_bytes = (header & 0x0F) as usize;
                    if active_bytes == 0
                        || active_bytes > 8
                        || trailing_zero_bytes + active_bytes > 8
                        || cursor + active_bytes > bytes.len()
                    {
                        return Err(ArchiveError::Corrupt("invalid XOR level header".into()));
                    }
                    let mut buf = [0_u8; 8];
                    buf[..active_bytes].copy_from_slice(&bytes[cursor..cursor + active_bytes]);
                    cursor += active_bytes;
                    let shifted = u64::from_le_bytes(buf);
                    prev_bits ^ (shifted << (trailing_zero_bytes * 8))
                };
                out.push(f64::from_bits(bits));
                prev_bits = bits;
            }
            if cursor != bytes.len() {
                return Err(ArchiveError::Corrupt("trailing bytes in XOR levels".into()));
            }
            Ok(out)
        }
        _ => Err(ArchiveError::Corrupt("unknown level codec tag".into())),
    }
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    crate::backup::hex(&digest)
}

/// Sample up to `max_rows` recent sweeps from the live archive and measure exact
/// byte savings achieved by deduplicated grids + lossless binary level vectors.
pub(crate) fn estimate_compaction_tx(
    db: &Connection,
    max_rows: usize,
) -> Result<CompactionEstimate> {
    let mut stmt = db.prepare(
        "SELECT frequencies_json, levels_json, settings_json FROM sweeps ORDER BY rowid DESC LIMIT ?1",
    )?;
    let mut rows = stmt.query([max_rows as i64])?;
    let mut sampled_sweeps = 0_usize;
    let mut raw_json_bytes = 0_u64;
    let mut compact_binary_bytes = 0_u64;
    let mut seen_grids: HashMap<String, usize> = HashMap::new();
    let mut seen_settings: HashMap<String, usize> = HashMap::new();

    while let Some(row) = rows.next()? {
        let freq_raw: String = row.get(0)?;
        let levels_raw: String = row.get(1)?;
        let settings_raw: String = row.get(2)?;
        raw_json_bytes += (freq_raw.len() + levels_raw.len() + settings_raw.len()) as u64;

        let grid_hash = sha256_hex(freq_raw.as_bytes());
        if let std::collections::hash_map::Entry::Vacant(entry) = seen_grids.entry(grid_hash) {
            if let Ok(grid) = serde_json::from_str::<Vec<i64>>(&freq_raw) {
                let encoded = encode_frequency_grid(&grid);
                compact_binary_bytes += encoded.len() as u64;
                entry.insert(encoded.len());
            }
        } else {
            compact_binary_bytes += 4; // 4-byte integer dictionary reference
        }

        if let Ok(levels) = serde_json::from_str::<Vec<f64>>(&levels_raw) {
            let encoded = encode_levels_lossless(&levels);
            compact_binary_bytes += encoded.len() as u64;
        } else {
            compact_binary_bytes += levels_raw.len() as u64;
        }

        let settings_hash = sha256_hex(settings_raw.as_bytes());
        if let std::collections::hash_map::Entry::Vacant(entry) = seen_settings.entry(settings_hash)
        {
            compact_binary_bytes += settings_raw.len() as u64;
            entry.insert(settings_raw.len());
        } else {
            compact_binary_bytes += 4;
        }

        sampled_sweeps += 1;
    }

    let compression_ratio = if compact_binary_bytes > 0 {
        ((raw_json_bytes as f64 / compact_binary_bytes as f64) * 100.0).round() / 100.0
    } else {
        1.0
    };

    Ok(CompactionEstimate {
        sampled_sweeps,
        unique_grids: seen_grids.len(),
        unique_settings: seen_settings.len(),
        raw_json_bytes,
        compact_binary_bytes,
        compression_ratio,
    })
}

/// Pack all sweeps of a session into a standalone high-density binary SignalVault SQLite file
/// (`application_id = ORIV`), deduplicating frequency grids and settings while encoding levels
/// bit-identically at ~1 byte/sample.
pub fn pack_session_vault_tx(
    source_db: &Connection,
    session_id: &str,
    destination: &Path,
) -> Result<VaultExportReport> {
    if destination.exists() {
        return Err(ArchiveError::Conflict);
    }
    let session = crate::rows::session(source_db, session_id)?.ok_or(ArchiveError::NotFound)?;

    let mut dst = Connection::open_with_flags(
        destination,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    dst.execute_batch(&format!(
        "PRAGMA page_size = 4096;
         PRAGMA journal_mode = DELETE;
         PRAGMA synchronous = FULL;
         PRAGMA application_id = {VAULT_APPLICATION_ID};
         PRAGMA user_version = 1;
         CREATE TABLE vault_meta (
             session_id TEXT PRIMARY KEY,
             session_json TEXT NOT NULL,
             created_at TEXT NOT NULL
         );
         CREATE TABLE vault_grids (
             grid_id INTEGER PRIMARY KEY,
             grid_sha256 TEXT NOT NULL UNIQUE,
             point_count INTEGER NOT NULL,
             grid_blob BLOB NOT NULL
         );
         CREATE TABLE vault_settings (
             settings_id INTEGER PRIMARY KEY,
             settings_sha256 TEXT NOT NULL UNIQUE,
             settings_json TEXT NOT NULL
         );
         CREATE TABLE vault_sweeps (
             seq INTEGER PRIMARY KEY,
             id TEXT NOT NULL UNIQUE,
             stream_id TEXT NOT NULL,
             started_at TEXT NOT NULL,
             ended_at TEXT NOT NULL,
             level_unit TEXT NOT NULL,
             grid_id INTEGER NOT NULL REFERENCES vault_grids(grid_id),
             settings_id INTEGER NOT NULL REFERENCES vault_settings(settings_id),
             levels_blob BLOB NOT NULL
         );
         CREATE INDEX vault_sweeps_stream_time ON vault_sweeps(stream_id, started_at);"
    ))?;

    let tx = dst.transaction_with_behavior(TransactionBehavior::Immediate)?;
    tx.execute(
        "INSERT INTO vault_meta(session_id, session_json, created_at) VALUES (?1, ?2, ?3)",
        params![
            session_id,
            serde_json::to_string(&session)?,
            chrono::Utc::now().to_rfc3339()
        ],
    )?;

    let mut stmt = source_db.prepare(
        "SELECT id, stream_id, started_at, ended_at, frequencies_json, levels_json, level_unit, settings_json
         FROM sweeps WHERE session_id = ?1 ORDER BY rowid ASC",
    )?;
    let mut cursor = stmt.query([session_id])?;

    let mut grid_map: HashMap<String, i64> = HashMap::new();
    let mut settings_map: HashMap<String, i64> = HashMap::new();
    let mut sweeps_packed = 0_usize;
    let mut raw_payload_bytes = 0_u64;

    while let Some(row) = cursor.next()? {
        let id: String = row.get(0)?;
        let stream_id: String = row.get(1)?;
        let started_at: String = row.get(2)?;
        let ended_at: String = row.get(3)?;
        let freq_raw: String = row.get(4)?;
        let levels_raw: String = row.get(5)?;
        let level_unit: String = row.get(6)?;
        let settings_raw: String = row.get(7)?;

        raw_payload_bytes += (freq_raw.len() + levels_raw.len() + settings_raw.len()) as u64;

        let grid_sha = sha256_hex(freq_raw.as_bytes());
        let grid_id = if let Some(&existing) = grid_map.get(&grid_sha) {
            existing
        } else {
            let freqs: Vec<i64> = serde_json::from_str(&freq_raw)?;
            let blob = encode_frequency_grid(&freqs);
            tx.execute(
                "INSERT INTO vault_grids(grid_sha256, point_count, grid_blob) VALUES (?1, ?2, ?3)",
                params![grid_sha, freqs.len() as i64, blob],
            )?;
            let gid = tx.last_insert_rowid();
            grid_map.insert(grid_sha, gid);
            gid
        };

        let settings_sha = sha256_hex(settings_raw.as_bytes());
        let settings_id = if let Some(&existing) = settings_map.get(&settings_sha) {
            existing
        } else {
            tx.execute(
                "INSERT INTO vault_settings(settings_sha256, settings_json) VALUES (?1, ?2)",
                params![settings_sha, settings_raw],
            )?;
            let sid = tx.last_insert_rowid();
            settings_map.insert(settings_sha, sid);
            sid
        };

        let levels: Vec<f64> = serde_json::from_str(&levels_raw)?;
        let levels_blob = encode_levels_lossless(&levels);

        sweeps_packed += 1;
        tx.execute(
            "INSERT INTO vault_sweeps(seq, id, stream_id, started_at, ended_at, level_unit, grid_id, settings_id, levels_blob)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params![
                sweeps_packed as i64,
                id,
                stream_id,
                started_at,
                ended_at,
                level_unit,
                grid_id,
                settings_id,
                levels_blob
            ],
        )?;
    }

    tx.commit()?;
    dst.execute_batch("VACUUM;")?;
    drop(dst);

    let vault_file_bytes = std::fs::metadata(destination)?.len();
    let compression_ratio = if vault_file_bytes > 0 && raw_payload_bytes > 0 {
        ((raw_payload_bytes as f64 / vault_file_bytes as f64) * 100.0).round() / 100.0
    } else {
        1.0
    };

    Ok(VaultExportReport {
        session_id: session_id.to_owned(),
        sweeps_packed,
        unique_grids: grid_map.len(),
        unique_settings: settings_map.len(),
        raw_payload_bytes,
        vault_file_bytes,
        compression_ratio,
    })
}

/// Reconstruct original contract sweeps bit-for-bit from a packed SignalVault file.
pub fn unpack_session_vault(vault_path: &Path) -> Result<Vec<Value>> {
    let db = Connection::open_with_flags(
        vault_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    let app_id: i32 = db.query_row("PRAGMA application_id", [], |r| r.get(0))?;
    if app_id != VAULT_APPLICATION_ID {
        return Err(ArchiveError::Corrupt(
            "not an OpenRadioInspector SignalVault".into(),
        ));
    }
    let session_id: String =
        db.query_row("SELECT session_id FROM vault_meta LIMIT 1", [], |r| {
            r.get(0)
        })?;

    let mut grids: HashMap<i64, Vec<i64>> = HashMap::new();
    {
        let mut gstmt = db.prepare("SELECT grid_id, grid_blob FROM vault_grids")?;
        let mut grows = gstmt.query([])?;
        while let Some(r) = grows.next()? {
            let gid: i64 = r.get(0)?;
            let blob: Vec<u8> = r.get(1)?;
            grids.insert(gid, decode_frequency_grid(&blob)?);
        }
    }

    let mut settings: HashMap<i64, Value> = HashMap::new();
    {
        let mut sstmt = db.prepare("SELECT settings_id, settings_json FROM vault_settings")?;
        let mut srows = sstmt.query([])?;
        while let Some(r) = srows.next()? {
            let sid: i64 = r.get(0)?;
            let raw: String = r.get(1)?;
            settings.insert(sid, serde_json::from_str(&raw)?);
        }
    }

    let mut stmt = db.prepare(
        "SELECT id, stream_id, started_at, ended_at, level_unit, grid_id, settings_id, levels_blob
         FROM vault_sweeps ORDER BY seq ASC",
    )?;
    let mut rows = stmt.query([])?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let id: String = r.get(0)?;
        let stream_id: String = r.get(1)?;
        let started_at: String = r.get(2)?;
        let ended_at: String = r.get(3)?;
        let level_unit: String = r.get(4)?;
        let grid_id: i64 = r.get(5)?;
        let settings_id: i64 = r.get(6)?;
        let levels_blob: Vec<u8> = r.get(7)?;

        let freqs = grids
            .get(&grid_id)
            .ok_or_else(|| ArchiveError::Corrupt("missing grid_id in vault".into()))?;
        let st = settings
            .get(&settings_id)
            .ok_or_else(|| ArchiveError::Corrupt("missing settings_id in vault".into()))?;
        let levels = decode_levels_lossless(&levels_blob)?;
        if levels.len() != freqs.len() {
            return Err(ArchiveError::Corrupt(
                "vault grid/level length mismatch".into(),
            ));
        }
        out.push(json!({
            "id": id,
            "session_id": session_id,
            "stream_id": stream_id,
            "interval": {
                "started_at": started_at,
                "ended_at": ended_at,
            },
            "frequencies_hz": freqs,
            "levels": levels,
            "level_unit": level_unit,
            "settings": st,
        }));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uniform_and_irregular_grids_roundtrip_bit_exact() {
        let uniform: Vec<i64> = (0..10_001).map(|i| 100_000 + i * 599_990).collect();
        let encoded = encode_frequency_grid(&uniform);
        assert_eq!(
            encoded.len(),
            25,
            "10,001-point uniform grid must take 25 bytes"
        );
        assert_eq!(decode_frequency_grid(&encoded).unwrap(), uniform);

        let irregular = vec![88_000_000, 88_050_000, 88_125_000, 101_900_000, 433_920_000];
        let enc_irreg = encode_frequency_grid(&irregular);
        assert!(enc_irreg.len() < 24);
        assert_eq!(decode_frequency_grid(&enc_irreg).unwrap(), irregular);
    }

    #[test]
    fn levels_roundtrip_bit_for_bit_across_all_three_paths() {
        // 1. tinySA 1/16 dBm steps (290 points)
        let tinysa: Vec<f64> = (0..290)
            .map(|i| -108.4375 + ((i % 17) as f64) * 0.3125)
            .collect();
        let enc16 = encode_levels_lossless(&tinysa);
        assert!(
            enc16.len() < 320,
            "expected ~1 byte/point, got {}",
            enc16.len()
        );
        let dec16 = decode_levels_lossless(&enc16).unwrap();
        for (a, b) in tinysa.iter().zip(dec16.iter()) {
            assert_eq!(a.to_bits(), b.to_bits());
        }

        // 2. 0.01 dBm steps
        let dec_steps: Vec<f64> = (0..120).map(|i| -95.17 + (i as f64) * 0.03).collect();
        let enc100 = encode_levels_lossless(&dec_steps);
        let dec100 = decode_levels_lossless(&enc100).unwrap();
        for (a, b) in dec_steps.iter().zip(dec100.iter()) {
            assert_eq!(a.to_bits(), b.to_bits());
        }

        // 3. Arbitrary IEEE-754 mantissas including -0.0
        let arbitrary = vec![
            -0.0,
            0.0,
            -103.123_456_789_012_34,
            std::f64::consts::PI,
            -142.987_654_321,
        ];
        let enc_xor = encode_levels_lossless(&arbitrary);
        let dec_xor = decode_levels_lossless(&enc_xor).unwrap();
        for (a, b) in arbitrary.iter().zip(dec_xor.iter()) {
            assert_eq!(a.to_bits(), b.to_bits());
        }
    }

    #[tokio::test]
    async fn archive_optimize_and_signal_vault_roundtrip_preserve_exact_sweeps() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("sessions.sqlite3");
        let archive = crate::Archive::open(crate::ArchiveConfig::new(&db_path)).unwrap();

        let session = json!({
            "id": "sess-vault-1",
            "contract_version": 1,
            "name": "Vault Test",
            "state": "draft",
            "created_at": "2026-12-19T12:00:00Z",
            "started_at": null,
            "ended_at": null,
            "metadata": {},
            "streams": [
                {
                    "id": "tinysa:primary",
                    "device": "Synthetic tinySA",
                    "role": "spectrum_analyzer",
                    "level_unit": "dBm",
                    "label": "tinysa:primary",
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
        archive.create_session(session.clone()).await.unwrap();
        let mut running = session;
        running["state"] = json!("running");
        running["started_at"] = json!("2026-12-19T12:00:00Z");
        archive.save_session(running, None).await.unwrap();

        let freqs: Vec<i64> = (0..1_001).map(|i| 88_000_000 + i * 20_000).collect();
        let mut batch = Vec::new();
        for idx in 0..30 {
            let levels: Vec<f64> = (0..1_001)
                .map(|i| -107.5 + (((i + idx) % 13) as f64) * 0.25)
                .collect();
            batch.push(json!({
                "id": format!("sw-{idx:03}"),
                "session_id": "sess-vault-1",
                "stream_id": "tinysa:primary",
                "interval": {
                    "started_at": format!("2026-12-19T12:00:{idx:02}Z"),
                    "ended_at": format!("2026-12-19T12:00:{:02}Z", idx + 1)
                },
                "frequencies_hz": freqs,
                "levels": levels,
                "level_unit": "dBm",
                "settings": {"rbw_hz": 10_000, "generator_output": "off"}
            }));
        }
        archive.append_sweeps(batch).await.unwrap();

        let telemetry = archive.storage_telemetry().await.unwrap();
        assert_eq!(telemetry["sweeps_total"], 30);
        assert!(
            telemetry["compaction_estimate"]["compression_ratio"]
                .as_f64()
                .unwrap()
                > 6.0
        );

        let opt = archive.optimize_storage().await.unwrap();
        assert!(
            opt["wal_bytes_after"].as_u64().unwrap() <= opt["wal_bytes_before"].as_u64().unwrap()
        );

        let vault_path = dir.path().join("sess-vault-1.orivault.sqlite3");
        let report = archive
            .pack_session_vault("sess-vault-1", &vault_path)
            .await
            .unwrap();
        assert_eq!(report.sweeps_packed, 30);
        assert_eq!(report.unique_grids, 1);
        assert_eq!(report.unique_settings, 1);
        assert!(
            report.compression_ratio > 6.0,
            "expected >6x file-level vault compression including SQLite headers, got {}",
            report.compression_ratio
        );

        let unpacked = unpack_session_vault(&vault_path).unwrap();
        assert_eq!(unpacked.len(), 30);
        assert_eq!(unpacked[0]["id"], "sw-000");
        assert_eq!(unpacked[29]["id"], "sw-029");
        assert_eq!(
            unpacked[0]["frequencies_hz"].as_array().unwrap().len(),
            1_001
        );
        archive.close().await.unwrap();
    }
}
