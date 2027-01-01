//! Compatible canonical SQLite archive. All mutations run on one bounded dedicated writer.
mod actor;
pub use actor::check_response_size;
mod archive_baseline;
mod backup;
mod bookmarks;
mod candidate_dossier;
mod candidate_precision;
mod checkpoint;
mod cold_source;
pub use cold_source::{COLD_SOURCE_BYTE_LIMIT, verified_cold_source};
mod domains;
mod duty_outbox;
mod duty_snapshot;
pub use duty_outbox::{ClaimedDutyDelivery, DutyChannel, DutyKind, DutyOccurrence};
pub use duty_snapshot::{DUTY_SWEEP_LIMIT, DutySnapshot};
mod error;
mod export_indexes;
mod json;
mod model;
mod outbox;
mod panorama_events;
mod period_analytics;
mod period_conclusion;
mod queries;
mod query_indexes;
mod receiver_panorama;
mod sweep_summaries;
pub use receiver_panorama::{verified_receiver_readback, verified_receiver_scan_context};
mod rf_explorer;
mod rows;
mod scalar;
pub use scalar::{
    SCALAR_BATCH_LIMIT, SCALAR_PAGE_LIMIT, SCALAR_SCHEMA_VERSION, SENSOR_STREAM_CAPABILITY,
    ScalarQuery, is_sensor_stream, mark_sensor_stream, valid_scalar_channel,
};
mod schema;
mod session_journal;
mod session_lifecycle;
mod session_queries;
mod snapshot_export;
mod storage_sample;
mod validate;
pub mod vector_codec;
pub use storage_sample::{ProjectStorageSample, StreamStorageWindow, SweepStorageSample};
pub use vector_codec::{CompactionEstimate, VaultExportReport};
mod writer;
pub use backup::{
    BackupCancellation, BackupIoBudget, BackupOptions, backup_stopped_archive,
    checkpoint_stopped_archive, compact_archive, compact_stopped_archive, init_compact_archive,
    materialize_archive, materialize_stopped_archive, restore_backup, verify_backup,
};
pub use checkpoint::{CheckpointBudget, CheckpointIoPermit};
pub use error::{ArchiveError, Result};
pub use json::parse_json_value;
pub use model::*;
pub use outbox::{
    ClaimedNotification, NotificationClaim, NotificationCompletion, NotificationRow, WebhookConfig,
};
pub use queries::{BaselineSelection, CapturePosition, KnownSignalTarget, RecordPage};
pub use schema::{MAIN_VERSION, MONITORING_VERSION, PRECISION_DDL, PRECISION_VERSION};
use serde_json::{Value, json};
pub use session_lifecycle::SessionLifecycleReceipt;
pub use snapshot_export::{
    ScopedSnapshotExport, ScopedSnapshotInfo, ScopedSnapshotKind, ScopedSnapshotQuery,
    ScopedSnapshotRecord, SnapshotExport, SnapshotExportInfo, SnapshotExportKind,
    SnapshotExportLimits, SnapshotExportQuery, SnapshotExportRecord,
};
use std::sync::Arc;

#[derive(Clone)]
pub struct Archive {
    inner: Arc<actor::Inner>,
}
impl Archive {
    /// Share only short domain read/modify/commit sections across service owners.
    /// Release before device I/O, callbacks, and long preflight work.
    pub fn domain_coordinator(&self) -> Arc<tokio::sync::Mutex<()>> {
        self.inner.domain_coordinator.clone()
    }
    pub fn open(config: ArchiveConfig) -> Result<Self> {
        Ok(Self {
            inner: actor::Inner::open(config)?,
        })
    }
    /// Supply the trusted embedding's shared background I/O policy.
    pub fn open_with_checkpoint_budget(
        config: ArchiveConfig,
        budget: Arc<dyn CheckpointBudget>,
    ) -> Result<Self> {
        Ok(Self {
            inner: actor::Inner::open_with_checkpoint_budget(config, budget)?,
        })
    }
    pub async fn apply(&self, mutations: Vec<Mutation>) -> Result<CommittedBatch> {
        self.inner.apply(mutations).await
    }
    /// Enroll an existing session on the actual canonical writer. May be called
    /// while the caller already holds domain_coordinator; no internal relock.
    /// Retain a Draft enrollment for later setup; its own check remains false.
    pub async fn capture_session_lifecycle(&self, id: &str) -> Result<SessionLifecycleReceipt> {
        self.inner.capture_session_lifecycle(id).await
    }
    /// Capture a NEW Running receipt during dispatch setup, before effects.
    /// This is cache-only and returns None for unenrolled/pending/stopped/closed.
    /// Never use this factory to refresh an already dispatched operation.
    pub fn cached_session_lifecycle(&self, id: &str) -> Option<SessionLifecycleReceipt> {
        self.inner.lifecycle.cached(id)
    }
    pub async fn create_session(&self, value: Value) -> Result<CommittedBatch> {
        self.apply(vec![Mutation::CreateSession(value)]).await
    }
    pub async fn save_session(
        &self,
        value: Value,
        event: Option<EventDraft>,
    ) -> Result<CommittedBatch> {
        self.apply(vec![Mutation::SaveSession { value, event }])
            .await
    }
    pub async fn append_sweeps(&self, values: Vec<Value>) -> Result<CommittedBatch> {
        self.apply(vec![Mutation::Sweeps(values)]).await
    }
    pub async fn append_observations(&self, values: Vec<Value>) -> Result<CommittedBatch> {
        self.apply(vec![Mutation::Observations(values)]).await
    }
    pub async fn get_session(&self, id: &str) -> Result<Option<Value>> {
        let id = id.to_owned();
        self.inner.read(move |db| rows::session(db, &id)).await
    }
    pub async fn get_sweep(&self, id: &str) -> Result<Option<Value>> {
        let id = id.to_owned();
        self.inner.read(move |db| rows::get_sweep(db, &id)).await
    }
    pub async fn get_observation(&self, id: &str) -> Result<Option<Value>> {
        let id = id.to_owned();
        self.inner
            .read(move |db| rows::get_observation(db, &id))
            .await
    }
    pub async fn events(&self, after: u64, limit: usize) -> Result<Vec<Value>> {
        validate_limit(limit, 1000)?;
        if after > i64::MAX as u64 {
            return Err(error::invalid("event cursor"));
        }
        {
            let maximum = self.inner.config.max_response_bytes;
            self.inner
                .read(move |db| {
                    let select = panorama_events::select(db)?;
                    let mut stmt = db.prepare(&format!(
                        "{select} WHERE e.sequence>? ORDER BY e.sequence LIMIT ?"
                    ))?;
                    let mut events = stmt.query(rusqlite::params![after as i64, limit as i64])?;
                    if limit == 1 {
                        // Inner::read charges the complete Vec, including both brackets.
                        // Only longer pages need a running budget while collecting rows.
                        return match events.next()? {
                            Some(row) => Ok(vec![rows::event(row)?]),
                            None => Ok(Vec::new()),
                        };
                    }
                    queries::collect(events, rows::event, maximum)
                })
                .await
        }
    }
    pub fn subscribe_commits(&self) -> tokio::sync::broadcast::Receiver<CommitNotice> {
        self.inner.notices.subscribe()
    }
    pub fn queue_status(&self) -> QueueStatus {
        self.inner.queue_status()
    }
    pub async fn status(&self) -> Result<Value> {
        let queue = self.queue_status();
        let synchronous = self.inner.writer_synchronous;
        let readers = self.inner.config.readers;
        self.inner.read(move|db|Ok(json!({"sqlite_version":rusqlite::version(),"schema_version":db.query_row("PRAGMA user_version",[],|r|r.get::<_,i64>(0))?,"monitoring_schema_version":db.query_row("SELECT version FROM monitoring_schema",[],|r|r.get::<_,i64>(0))?,"precision_schema_version":db.query_row("SELECT version FROM ori_archive_schema",[],|r|r.get::<_,i64>(0))?,"journal_mode":db.query_row("PRAGMA journal_mode",[],|r|r.get::<_,String>(0))?,"synchronous":synchronous,"readers":readers,"queue":queue}))).await
    }
    pub async fn storage_telemetry(&self) -> Result<Value> {
        let wal_path = {
            let mut s = self.inner.config.path.as_os_str().to_os_string();
            s.push("-wal");
            std::path::PathBuf::from(s)
        };
        let wal_bytes = std::fs::metadata(&wal_path).map(|m| m.len()).unwrap_or(0);
        let maximum = self.inner.config.max_database_bytes;
        self.inner
            .read(move |db| {
                let db_bytes = schema::database_bytes(db)?;
                let estimate = vector_codec::estimate_compaction_tx(db, 512)?;
                let sweeps_total: i64 =
                    db.query_row("SELECT COUNT(*) FROM sweeps", [], |r| r.get(0))?;
                let events_total: i64 =
                    db.query_row("SELECT COUNT(*) FROM events", [], |r| r.get(0))?;
                Ok(json!({
                    "database_bytes": db_bytes,
                    "wal_bytes": wal_bytes,
                    "total_disk_bytes": db_bytes.saturating_add(wal_bytes),
                    "max_database_bytes": maximum,
                    "sweeps_total": sweeps_total,
                    "events_total": events_total,
                    "compaction_estimate": estimate,
                }))
            })
            .await
    }
    pub async fn optimize_storage(&self) -> Result<Value> {
        let wal_path = {
            let mut s = self.inner.config.path.as_os_str().to_os_string();
            s.push("-wal");
            std::path::PathBuf::from(s)
        };
        let wal_before = std::fs::metadata(&wal_path).map(|m| m.len()).unwrap_or(0);
        let checkpoint = self.inner.checkpoint_truncate().await?;
        let wal_after = std::fs::metadata(&wal_path).map(|m| m.len()).unwrap_or(0);
        let mut telemetry = self.storage_telemetry().await?;
        if let Some(obj) = telemetry.as_object_mut() {
            obj.insert("wal_bytes_before".into(), json!(wal_before));
            obj.insert("wal_bytes_after".into(), json!(wal_after));
            obj.insert(
                "reclaimed_wal_bytes".into(),
                json!(wal_before.saturating_sub(wal_after)),
            );
            obj.insert("checkpoint".into(), checkpoint);
        }
        Ok(telemetry)
    }
    pub async fn pack_session_vault(
        &self,
        session_id: &str,
        destination: &std::path::Path,
    ) -> Result<VaultExportReport> {
        let sid = session_id.to_owned();
        let dst = destination.to_path_buf();
        self.inner
            .read(move |db| vector_codec::pack_session_vault_tx(db, &sid, &dst))
            .await
    }
    pub async fn close(&self) -> Result<()> {
        self.inner.close().await
    }
}
fn validate_limit(limit: usize, max: usize) -> Result<()> {
    if !(1..=max).contains(&limit) {
        return Err(error::invalid("bounded page limit"));
    }
    Ok(())
}
