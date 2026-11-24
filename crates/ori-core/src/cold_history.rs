//! Indexed catalog lookups and explicit reads of locally registered originals.
use crate::{
    Core,
    error::{ApiError, ApiResult},
};
use axum::http::StatusCode;
use chrono::{DateTime, SecondsFormat};
use ori_runtime::lease::check_private_input;
use rusqlite::{Connection, OpenFlags, OptionalExtension, config::DbConfig, limits::Limit, params};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

const CATALOG_ID: u32 = 0x4f524943;
const DAY_ID: u32 = 0x4f524948;
const VERSION: u32 = 1001;
const MAX_LOCATIONS: usize = 16;

fn unavailable() -> ApiError {
    ApiError::unavailable("archive_catalog_unavailable")
}
fn missing() -> ApiError {
    ApiError::missing("restored_original_unavailable")
}
fn invalid_restore() -> ApiError {
    ApiError::new(
        StatusCode::CONFLICT,
        "restored_original_mismatch",
        "The registered local copy does not match the archived original",
    )
}
fn too_large() -> ApiError {
    ApiError::new(
        StatusCode::PAYLOAD_TOO_LARGE,
        "restored_original_too_large",
        "Use the local history reader for this original",
    )
}
fn good_hash(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn text(value: &str, limit: usize) -> bool {
    !value.trim().is_empty() && value.len() <= limit && !value.contains(char::is_control)
}
fn volume_id(value: &str) -> bool {
    value.len() == 36
        && value.bytes().enumerate().all(|(i, b)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                b == b'-'
            } else {
                b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
            }
        })
}
fn utc(us: i64) -> ApiResult<String> {
    DateTime::from_timestamp_micros(us)
        .map(|time| time.to_rfc3339_opts(SecondsFormat::Micros, true))
        .ok_or_else(unavailable)
}

fn checked_file(node: &Path, path: &Path, size: Option<u64>) -> ApiResult<()> {
    #[cfg(windows)]
    check_private_input(node, true).map_err(|_| unavailable())?;
    check_private_input(path, false).map_err(|_| unavailable())?;
    let meta = fs::symlink_metadata(path).map_err(|_| unavailable())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if fs::metadata(node).map_err(|_| unavailable())?.dev() != meta.dev() {
            return Err(unavailable());
        }
    }
    #[cfg(not(any(unix, windows)))]
    let _ = node;
    if size.is_some_and(|n| n != meta.len() || !meta.permissions().readonly()) {
        return Err(unavailable());
    }
    // The catalog is updated in ordinary rollback transactions. SQLite can
    // read the previous committed snapshot while a private journal exists.
    // A registered, sealed day file must be fully standalone.
    let companions: &[&str] = if size.is_some() {
        &["-wal", "-shm", "-journal"]
    } else {
        &["-wal", "-shm"]
    };
    for suffix in companions {
        let mut sidecar = path.as_os_str().to_owned();
        sidecar.push(*suffix);
        if !matches!(fs::symlink_metadata(sidecar), Err(e) if e.kind() == std::io::ErrorKind::NotFound)
        {
            return Err(unavailable());
        }
    }
    Ok(())
}

// A WAL-mode SQLite reader can create sidecars on its first query. Read the
// rollback header through SQLite's already-open VFS handle before that query.
// Opening and then closing a second descriptor could drop *other* connections'
// POSIX record locks, even when the descriptor only read the header.
fn rollback_header(db: &Connection, application: u32) -> ApiResult<()> {
    use rusqlite::ffi;
    let mut file: *mut ffi::sqlite3_file = std::ptr::null_mut();
    let mut header = [0u8; 100];
    // SAFETY: the connection owns main's file for this call. FILE_POINTER writes
    // one borrowed sqlite3_file pointer. xRead writes exactly header.len() bytes.
    let ok = unsafe {
        let rc = ffi::sqlite3_file_control(
            db.handle(),
            c"main".as_ptr(),
            ffi::SQLITE_FCNTL_FILE_POINTER,
            (&raw mut file).cast(),
        );
        if rc != ffi::SQLITE_OK || file.is_null() || (*file).pMethods.is_null() {
            return Err(unavailable());
        }
        let read = (*(*file).pMethods).xRead.ok_or_else(unavailable)?;
        read(file, header.as_mut_ptr().cast(), header.len() as i32, 0) == ffi::SQLITE_OK
    };
    if !ok
        || &header[..16] != b"SQLite format 3\0"
        || header[18..20] != [1, 1]
        || header[60..64] != VERSION.to_be_bytes()
        || header[68..72] != application.to_be_bytes()
    {
        return Err(unavailable());
    }
    Ok(())
}

fn open(node: &Path, path: &Path, application: u32, size: Option<u64>) -> ApiResult<Connection> {
    checked_file(node, path, size)?;
    let mut db = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY
            | OpenFlags::SQLITE_OPEN_NO_MUTEX
            | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )
    .map_err(|_| unavailable())?;
    rollback_header(&db, application)?;
    db.busy_timeout(Duration::from_millis(50))
        .map_err(|_| unavailable())?;
    db.set_db_config(DbConfig::SQLITE_DBCONFIG_TRUSTED_SCHEMA, false)
        .map_err(|_| unavailable())?;
    db.set_db_config(DbConfig::SQLITE_DBCONFIG_ENABLE_VIEW, false)
        .map_err(|_| unavailable())?;
    db.set_limit(
        Limit::SQLITE_LIMIT_LENGTH,
        if application == DAY_ID {
            ori_archive::COLD_SOURCE_BYTE_LIMIT as i32
        } else {
            65536
        },
    )
    .map_err(|_| unavailable())?;
    let until = Instant::now() + Duration::from_millis(250);
    let mut calls = 0;
    db.progress_handler(
        256,
        Some(move || {
            calls += 1;
            calls > 256 || Instant::now() >= until
        }),
    )
    .map_err(|_| unavailable())?;
    db.execute_batch("PRAGMA query_only=ON; PRAGMA temp_store=MEMORY; BEGIN")
        .map_err(|_| unavailable())?;
    let id: u32 = db
        .query_row("PRAGMA application_id", [], |r| r.get(0))
        .map_err(|_| unavailable())?;
    let version: u32 = db
        .query_row("PRAGMA user_version", [], |r| r.get(0))
        .map_err(|_| unavailable())?;
    if id != application || version != VERSION {
        return Err(unavailable());
    }
    Ok(db)
}

fn local_day(node: &Path, sha: &str) -> ApiResult<PathBuf> {
    if !good_hash(sha) {
        return Err(unavailable());
    }
    let dir = node.join("cold-restored");
    check_private_input(&dir, true).map_err(|_| unavailable())?;
    Ok(dir.join(format!("{sha}.sqlite")))
}

fn registry(db: &Connection) -> ApiResult<bool> {
    db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name='local_restores')",
        [],
        |r| r.get(0),
    )
    .map_err(|_| unavailable())
}

// Two covering-index seeks see the entire equivalence class, independent of the
// number of media copies returned. Older catalogs can seek the exact source ID
// and kind through their original UNIQUE index, under the same VM/time limits.
fn conflicting(db: &Connection, session: &str, kind: &str, id: &str) -> ApiResult<bool> {
    let indexed = db
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_schema
        WHERE type='index' AND name='by_original_fingerprint')",
            [],
            |r| r.get::<_, bool>(0),
        )
        .map_err(|_| unavailable())?;
    let index = if indexed {
        "by_original_fingerprint"
    } else {
        "sqlite_autoindex_sources_1"
    };
    let endpoint = |order| {
        let sql = format!(
            "SELECT fingerprint FROM sources INDEXED BY {index}
            WHERE source_id=? AND kind=? AND session_id=? ORDER BY fingerprint {order} LIMIT 1"
        );
        db.query_row(&sql, [id, kind, session], |r| r.get::<_, Vec<u8>>(0))
            .optional()
            .map_err(|_| unavailable())
    };
    let lo = endpoint("ASC")?;
    let hi = endpoint("DESC")?;
    if lo.as_ref().is_some_and(|f| f.len() != 32) || hi.as_ref().is_some_and(|f| f.len() != 32) {
        return Err(unavailable());
    }
    Ok(lo != hi)
}

fn locations(
    db: &Connection,
    node: &Path,
    session: &str,
    kind: &str,
    id: &str,
) -> ApiResult<(&'static str, Vec<Value>, bool)> {
    if !db
        .query_row("SELECT EXISTS(SELECT 1 FROM sources LIMIT 1)", [], |r| {
            r.get::<_, bool>(0)
        })
        .map_err(|_| unavailable())?
    {
        return Err(unavailable());
    }
    let ambiguous = conflicting(db, session, kind, id)?;
    let has_registry = registry(db)?;
    let mut sources = db
        .prepare(
            "SELECT s.id,n.name,s.stream_id,s.start_us,s.end_us,s.node
        FROM sources s INDEXED BY sqlite_autoindex_sources_1 CROSS JOIN nodes n ON n.id=s.node
        WHERE s.source_id=? AND s.kind=? AND s.session_id=? LIMIT ?",
        )
        .map_err(|_| unavailable())?;
    let mut nodes = sources
        .query(params![id, kind, session, MAX_LOCATIONS as i64 + 1])
        .map_err(|_| unavailable())?;
    let mut copies = db
        .prepare(
            "SELECT g.day,g.sha256,g.sqlite_bytes,v.id,v.label
        FROM source_segments ss CROSS JOIN segments g ON g.id=ss.segment AND g.node=?2
        CROSS JOIN copies c ON c.segment=g.sha256 AND c.retired=0
        CROSS JOIN volumes v ON v.id=c.volume WHERE ss.source=?1 LIMIT ?3",
        )
        .map_err(|_| unavailable())?;
    let mut first = Vec::new();
    let mut additional = Vec::new();
    let mut verified = BTreeMap::new();
    let mut truncated = false;
    let mut n_nodes = 0;
    while let Some(row) = nodes.next().map_err(|_| unavailable())? {
        n_nodes += 1;
        if n_nodes > MAX_LOCATIONS {
            truncated = true;
            break;
        }
        let source = row.get::<_, i64>(0).map_err(|_| unavailable())?;
        let name = row.get::<_, String>(1).map_err(|_| unavailable())?;
        let stream = row.get::<_, String>(2).map_err(|_| unavailable())?;
        let start = utc(row.get(3).map_err(|_| unavailable())?)?;
        let end = utc(row.get(4).map_err(|_| unavailable())?)?;
        let lineage = row.get::<_, i64>(5).map_err(|_| unavailable())?;
        if !text(&name, 256) || !text(&stream, 4096) || end < start {
            return Err(unavailable());
        }
        // Reserve at least one choice for each other lineage. Filled capacity
        // needs only one more row to prove truncation, never all copies.
        let room = MAX_LOCATIONS.saturating_sub(first.len() + additional.len());
        let mut rows = copies
            .query(params![source, lineage, room as i64 + 2])
            .map_err(|_| unavailable())?;
        let mut primary = true;
        while let Some(row) = rows.next().map_err(|_| unavailable())? {
            if !primary && first.len() + additional.len() >= MAX_LOCATIONS {
                truncated = true;
                break;
            }
            let day = row.get::<_, String>(0).map_err(|_| unavailable())?;
            let sha = row.get::<_, String>(1).map_err(|_| unavailable())?;
            let size = u64::try_from(row.get::<_, i64>(2).map_err(|_| unavailable())?)
                .map_err(|_| unavailable())?;
            let volume = row.get::<_, String>(3).map_err(|_| unavailable())?;
            let label = row.get::<_, String>(4).map_err(|_| unavailable())?;
            if start.get(..10) != Some(day.as_str())
                || !good_hash(&sha)
                || !volume_id(&volume)
                || !text(&label, 256)
            {
                return Err(unavailable());
            }
            let registered = if let Some(&known) = verified.get(&sha) {
                known
            } else {
                let registered = has_registry
                    && db
                        .query_row(
                            "SELECT EXISTS(SELECT 1 FROM local_restores WHERE segment=?)",
                            [&sha],
                            |r| r.get::<_, bool>(0),
                        )
                        .map_err(|_| unavailable())?
                    && local_day(node, &sha)
                        .and_then(|p| open(node, &p, DAY_ID, Some(size)))
                        .is_ok();
                verified.insert(sha.clone(), registered);
                registered
            };
            let item = json!({"node":name,"stream_id":stream,"started_at":start,"ended_at":end,
                "utc_day":day,"sha256":sha,"volume_id":volume,"volume_label":label,"restored_registered":registered});
            if primary {
                first.push(item);
                primary = false;
            } else {
                additional.push(item);
            }
        }
    }
    truncated |= first.len() + additional.len() > MAX_LOCATIONS;
    first.extend(additional.into_iter().take(MAX_LOCATIONS - first.len()));
    let status = if ambiguous {
        "ambiguous_source"
    } else if first.is_empty() {
        "not_found"
    } else {
        "located"
    };
    Ok((status, first, truncated))
}

fn original(
    db: Connection,
    node: &Path,
    session: &str,
    kind: &str,
    id: &str,
    sha: &str,
    selected_node: Option<&str>,
) -> ApiResult<Value> {
    if selected_node.is_none() && conflicting(&db, session, kind, id)? {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "ambiguous_archived_source",
            "Select the archived source node to open this original",
        ));
    }
    if !registry(&db)? {
        return Err(missing());
    }
    let record = db
        .query_row(
            "SELECT n.name,g.day,g.snapshot_sha256,g.sqlite_bytes,s.stream_id,s.start_us,
        s.end_us,s.fingerprint,g.event_watermark,g.ingestion_watermark FROM local_restores r
        CROSS JOIN segments g ON g.sha256=r.segment CROSS JOIN nodes n ON n.id=g.node
        CROSS JOIN sources s ON s.source_id=?2 AND s.kind=?3 AND s.node=g.node AND s.session_id=?4
        CROSS JOIN source_segments x ON x.source=s.id AND x.segment=g.id WHERE r.segment=?1",
            params![sha, id, kind, session],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, i64>(5)?,
                    r.get::<_, i64>(6)?,
                    r.get::<_, Vec<u8>>(7)?,
                    r.get::<_, i64>(8)?,
                    r.get::<_, i64>(9)?,
                ))
            },
        )
        .optional()
        .map_err(|_| unavailable())?
        .ok_or_else(missing)?;
    drop(db);
    let (name, day, snapshot, size, stream, start, end, fingerprint, event, ingestion) = record;
    if selected_node.is_some_and(|selected| selected != name) {
        return Err(missing());
    }
    let size = u64::try_from(size).map_err(|_| invalid_restore())?;
    if fingerprint.len() != 32 || !good_hash(&snapshot) {
        return Err(invalid_restore());
    }
    let file = local_day(node, sha).map_err(|_| missing())?;
    let day_db = open(node, &file, DAY_ID, Some(size)).map_err(|_| missing())?;
    let matches = day_db.query_row("SELECT EXISTS(SELECT 1 FROM segment_info WHERE day=? AND node=?
        AND snapshot_sha256=? AND event_watermark=? AND ingestion_watermark=? AND canonical_version IN (6,7))",
        params![day,name,snapshot,event,ingestion], |r|r.get::<_,bool>(0)).map_err(|_|invalid_restore())?;
    if !matches {
        return Err(invalid_restore());
    }
    let source =
        ori_archive::verified_cold_source(&day_db, kind, session, &stream, id, &fingerprint)
            .map_err(|e| match e {
                ori_archive::ArchiveError::QueryBudget => too_large(),
                ori_archive::ArchiveError::Sql(sql)
                    if sql.sqlite_error_code() == Some(rusqlite::ErrorCode::TooBig) =>
                {
                    too_large()
                }
                _ => invalid_restore(),
            })?;
    if source["interval"]["started_at"] != utc(start)?
        || source["interval"]["ended_at"] != utc(end)?
    {
        return Err(invalid_restore());
    }
    Ok(source)
}

pub(crate) async fn read(
    core: &Core,
    session: &str,
    action: &str,
    query: &BTreeMap<String, String>,
) -> ApiResult<Value> {
    core.archive()?;
    let id = query
        .get("source_id")
        .filter(|s| text(s, 4096))
        .ok_or_else(|| ApiError::invalid("Expected source_id"))?;
    let kind = query
        .get("kind")
        .map(String::as_str)
        .filter(|k| matches!(*k, "sweep" | "observation" | "artifact"))
        .ok_or_else(|| ApiError::invalid("Expected an archive source kind"))?;
    let segment = query.get("segment_sha256");
    let selected = query.get("node");
    let valid = match action {
        "original" => {
            query.len() == 3 + usize::from(selected.is_some())
                && segment.is_some_and(|s| good_hash(s))
                && kind != "artifact"
                && selected.is_none_or(|s| text(s, 256))
        }
        "locations" => query.len() == 2 && segment.is_none() && selected.is_none(),
        _ => false,
    };
    if !text(session, 4096) || !valid {
        return Err(ApiError::invalid("Invalid archive source lookup"));
    }
    let permit = core
        .cold_history_reads
        .clone()
        .try_acquire_owned()
        .map_err(|_| ApiError::unavailable("archive_location_busy"))?;
    let node = core.config.data_directory.clone();
    let (session, kind, id, segment, selected) = (
        session.to_owned(),
        kind.to_owned(),
        id.clone(),
        segment.cloned(),
        selected.cloned(),
    );
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let db = open(&node, &node.join("cold-history.sqlite"), CATALOG_ID,None);
        if let Some(sha) = segment {
            return original(db?, &node, &session, &kind, &id, &sha, selected.as_deref());
        }
        let (status,items,truncated) = db.and_then(|db|locations(&db,&node,&session,&kind,&id))
            .unwrap_or(("catalog_unavailable",vec![],false));
        let registered=items.iter().any(|item|item["restored_registered"]==true);
        Ok(json!({"session_id":session,"kind":kind,"source_id":id,"status":status,"locations":items,
            "truncated":truncated,"restored_copy_status":if registered {"registered"} else {"untracked"}}))
    }).await.map_err(|_|unavailable())?
}
