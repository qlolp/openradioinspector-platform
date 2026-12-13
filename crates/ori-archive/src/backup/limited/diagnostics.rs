//! Opt-in, fixed-cardinality counters for a single private benchmark request.
//! No paths, application data, SQL, error strings or per-operation log are retained.
use super::*;
use std::{collections::BTreeMap, sync::Mutex};

#[derive(Default)]
pub(super) struct Trace {
    phase: &'static str,
    since: Option<Instant>,
    elapsed: BTreeMap<&'static str, Duration>,
    bytes: BTreeMap<&'static str, u64>,
    failed: Option<(&'static str, &'static str)>,
    snapshot_bytes: u64,
    qos_wait: Duration,
    qos_by_phase: BTreeMap<&'static str, Duration>,
    qos_calls: u64,
    small_calls: u64,
    small_wait: Duration,
    busy: u64,
    pages: i32,
    remaining: i32,
}

impl Trace {
    fn transition(&mut self, next: &'static str) {
        let now = Instant::now();
        if let Some(start) = self.since.replace(now) {
            *self.elapsed.entry(self.phase).or_default() += now.duration_since(start);
        }
        self.phase = next;
    }
}

impl BackupCancellation {
    /// One private fixture operation per instrumented token. Normal backups use
    /// the default token, which allocates no trace and takes no diagnostic locks.
    pub fn with_diagnostics() -> Self {
        Self {
            trace: Some(Arc::new(Mutex::new(Trace {
                phase: "admission",
                ..Trace::default()
            }))),
            ..Self::default()
        }
    }

    fn observe(&self, update: impl FnOnce(&mut Trace)) {
        if let Some(trace) = &self.trace
            && let Ok(mut state) = trace.lock()
        {
            update(&mut state);
        }
    }

    pub(super) fn phase(&self, next: &'static str) {
        self.observe(|t| t.transition(next));
    }

    pub(super) fn failure(&self, reason: &'static str) {
        self.observe(|t| {
            t.failed.get_or_insert((t.phase, reason));
        });
    }

    pub(super) fn error(&self, error: &ArchiveError) {
        self.failure(match error {
            ArchiveError::QueryBudget => "query_budget",
            ArchiveError::Closed => "cancelled_or_closed",
            ArchiveError::WorkerStopped => "worker_stopped",
            ArchiveError::QueueFull { .. } => "queue_full",
            ArchiveError::Corrupt(_) => "corrupt",
            ArchiveError::Sql(_) => "sqlite",
            ArchiveError::Io(_) => "io",
            ArchiveError::Json(_) => "json",
            _ => "archive",
        });
    }

    pub(super) fn snapshot(&self, bytes: u64) {
        self.observe(|t| t.snapshot_bytes = bytes);
    }

    pub(super) fn progress(&self, pages: i32, remaining: i32, busy: bool) {
        self.observe(|t| {
            t.pages = pages;
            t.remaining = remaining;
            t.busy += u64::from(busy);
        });
    }

    pub(super) fn charge(&self, bytes: u64, started: Instant, granted: bool) {
        let wait = started.elapsed();
        self.observe(|t| {
            t.qos_calls += 1;
            t.qos_wait += wait;
            *t.qos_by_phase.entry(t.phase).or_default() += wait;
            if bytes < 64 * 1024 {
                t.small_calls += 1;
                t.small_wait += wait;
            }
            if granted {
                *t.bytes.entry(t.phase).or_default() += bytes;
            }
        });
    }

    /// Read after the original operation and its cleanup have drained.
    pub fn diagnostics(&self) -> Option<Value> {
        let t = self.trace.as_ref()?.lock().ok()?;
        let elapsed = t
            .elapsed
            .iter()
            .map(|(k, d)| (*k, d.as_millis()))
            .collect::<BTreeMap<_, _>>();
        let qos = t
            .qos_by_phase
            .iter()
            .map(|(k, d)| (*k, d.as_millis()))
            .collect::<BTreeMap<_, _>>();
        let reason = t
            .failed
            .map(|(_, reason)| reason)
            .or_else(|| t.since.is_none().then_some("not_admitted"));
        Some(json!({
            "phase":t.failed.map_or(t.phase, |(phase, _)| phase),
            "reason":reason,
            "elapsed_ms":elapsed,
            "snapshot_bytes":t.snapshot_bytes,
            "logical_bytes":t.bytes.values().sum::<u64>(),
            "logical_bytes_by_phase":t.bytes,
            "qos_wait_ms":t.qos_wait.as_millis(),
            "qos_wait_ms_by_phase":qos,
            "qos_calls":t.qos_calls,
            "qos_under_64k_calls":t.small_calls,
            "qos_under_64k_wait_ms":t.small_wait.as_millis(),
            "copy_busy_or_locked":t.busy,
            "copy_pages":t.pages,
            "copy_remaining":t.remaining
        }))
    }
}
