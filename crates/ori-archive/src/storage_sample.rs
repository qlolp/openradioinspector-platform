//! Bounded measurements for the storage forecast. No numeric arrays cross
//! the SQLite reader boundary. WAL size is sampled independently of page_count.
use crate::{Archive, Result};
use std::{ffi::OsString, fs, io, path::Path};

#[derive(serde::Serialize)]
pub struct SweepStorageSample {
    pub count: i64,
    pub array_bytes: Option<i64>,
    pub column_bytes: Option<i64>,
    pub first_started_at: Option<String>,
    pub last_ended_at: Option<String>,
    pub wal_bytes: Option<u64>,
    pub database_allocated_bytes: Option<u64>,
    pub wal_allocated_bytes: Option<u64>,
}

#[derive(Default, serde::Serialize)]
pub struct StreamStorageWindow {
    pub count: i64,
    pub array_bytes: Option<i64>,
    pub column_bytes: Option<i64>,
    pub first_started_at: Option<String>,
    pub last_ended_at: Option<String>,
    pub last_started_at: Option<String>,
    pub compact_reference_bytes: Option<i64>,
}

#[derive(serde::Serialize)]
pub struct ProjectStorageSample {
    pub analyzer: Option<StreamStorageWindow>,
    pub receiver: Option<StreamStorageWindow>,
    pub compact_sweep_events: bool,
    pub wal_bytes: Option<u64>,
    pub database_allocated_bytes: Option<u64>,
    pub wal_allocated_bytes: Option<u64>,
}

// A second POSIX file descriptor for the database must not be closed while SQLite
// holds process-wide advisory locks. stat(2) obtains allocated blocks without opening it.
#[cfg(unix)]
fn sizes(path: &Path) -> io::Result<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    let info = fs::metadata(path)?;
    let allocated = info
        .blocks()
        .checked_mul(512)
        .ok_or_else(|| io::Error::other("allocation overflow"))?;
    Ok((info.len(), allocated))
}
#[cfg(windows)]
fn sizes(path: &Path) -> io::Result<(u64, u64)> {
    use fs2::FileExt;
    let file = fs::File::open(path)?;
    Ok((file.metadata()?.len(), file.allocated_size()?))
}
#[cfg(not(any(unix, windows)))]
fn sizes(_path: &Path) -> io::Result<(u64, u64)> {
    Err(io::ErrorKind::Unsupported.into())
}

impl Archive {
    pub async fn sweep_storage_sample(
        &self,
        session: &str,
        stream: &str,
    ) -> Result<SweepStorageSample> {
        let sample = self
            .project_storage_sample(session, Some(stream), None)
            .await?;
        let window = sample.analyzer.expect("requested analyzer");
        Ok(SweepStorageSample {
            count: window.count,
            array_bytes: window.array_bytes,
            column_bytes: window.column_bytes,
            first_started_at: window.first_started_at,
            last_ended_at: window.last_ended_at,
            wal_bytes: sample.wal_bytes,
            database_allocated_bytes: sample.database_allocated_bytes,
            wal_allocated_bytes: sample.wal_allocated_bytes,
        })
    }

    pub async fn project_storage_sample(
        &self,
        session: &str,
        analyzer: Option<&str>,
        receiver: Option<&str>,
    ) -> Result<ProjectStorageSample> {
        let path = self.inner.config.path.clone();
        let mut wal = OsString::from(&path);
        wal.push("-wal");
        let session = session.to_owned();
        let analyzer = analyzer.map(str::to_owned);
        let receiver = receiver.map(str::to_owned);
        self.inner
            .read(move |db| {
                let database_allocated_bytes = sizes(&path).ok().map(|(_, allocated)| allocated);
                let wal_sizes = match sizes(Path::new(&wal)) {
                    Ok(pair) => Some(pair),
                    Err(error) if error.kind() == io::ErrorKind::NotFound => Some((0, 0)),
                    Err(_) => None,
                };
                let read_window = |sql: &str, stream: &str| {
                    db.query_row(sql, [&session, stream], |row| {
                        Ok(StreamStorageWindow {
                            count: row.get(0)?,
                            array_bytes: row.get(1)?,
                            column_bytes: row.get(2)?,
                            first_started_at: row.get(3)?,
                            last_ended_at: row.get(4)?,
                            last_started_at: row.get(5)?,
                            compact_reference_bytes: row.get(6)?,
                        })
                    })
                };
                Ok(ProjectStorageSample {
                    analyzer: analyzer.as_deref().map(|id| read_window(
                        include_str!("../../../radioinspector/monitoring/storage_window.sql"), id
                    )).transpose()?,
                    receiver: receiver.as_deref().map(|id| read_window(
                        include_str!("../../../radioinspector/monitoring/observation_storage_window.sql"), id
                    )).transpose()?,
                    compact_sweep_events: crate::panorama_events::enabled(db)?,
                    wal_bytes: wal_sizes.map(|(length, _)| length),
                    wal_allocated_bytes: wal_sizes.map(|(_, allocated)| allocated),
                    database_allocated_bytes,
                })
            })
            .await
    }
}
