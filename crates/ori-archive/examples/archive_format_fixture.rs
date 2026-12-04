//! Feed synthetic mixed-instrument records to the ordinary compact native writer.
use ori_archive::{Archive, ArchiveConfig, parse_json_value};
use rusqlite::Connection;
use serde_json::json;
use std::{
    io::{self, BufRead},
    path::PathBuf,
    time::Instant,
};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args_os().skip(1);
    let path = PathBuf::from(args.next().ok_or("expected a fresh archive path")?);
    if path.exists() || args.next().is_some() {
        return Err("expected one fresh archive path".into());
    }
    let mut config = ArchiveConfig::new(&path);
    config.compact_sweep_events = true;
    let archive = Archive::open(config)?;
    let mut lines = io::stdin().lock().lines();
    let session = lines.next().ok_or("expected session")??;
    archive
        .create_session(parse_json_value(session.as_bytes(), 64 * 1024)?)
        .await?;
    let db = Connection::open(&path)?;
    let empty: i64 = db.query_row(
        "SELECT page_size*page_count FROM pragma_page_size,pragma_page_count",
        [],
        |r| r.get(0),
    )?;
    let start = Instant::now();
    for line in lines {
        let mut batch = parse_json_value(line?.as_bytes(), 16 * 1024 * 1024)?;
        let items = std::mem::take(batch["items"].as_array_mut().ok_or("expected items")?);
        match batch["kind"].as_str() {
            Some("sweeps") => archive.append_sweeps(items).await?,
            Some("observations") => archive.append_observations(items).await?,
            _ => return Err("expected sweeps or observations".into()),
        };
    }
    let elapsed = start.elapsed().as_secs_f64();
    archive.close().await?;
    db.close().map_err(|(_, error)| error)?;
    println!(
        "{}",
        json!({"baseline_bytes": empty, "ingest_seconds": elapsed})
    );
    Ok(())
}
