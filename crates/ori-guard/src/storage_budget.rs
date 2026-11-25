//! Continuous 30-day planning, independent of the preflight/duty horizon.
use crate::{Result, util::timestamp};
use ori_archive::{ProjectStorageSample, StreamStorageWindow};
use serde::Serialize;
use serde_json::{Value, json};

const DAYS: u64 = 30;
const DAY_MICROS: u128 = 86_400_000_000;

#[derive(Serialize)]
pub(crate) struct SourceEstimate<'a> {
    kind: &'static str,
    stream_id: &'a str,
    level_unit: &'a str,
    sample_count: i64,
    sampled_bytes: i64,
    started_at: Option<&'a str>,
    ended_at: Option<&'a str>,
    bytes_per_day: Option<u64>,
}

impl<'a> SourceEstimate<'a> {
    fn measured(
        kind: &'static str,
        stream_id: &'a str,
        level_unit: &'a str,
        window: &'a StreamStorageWindow,
        compact: bool,
    ) -> Result<Self> {
        let started_at = window.first_started_at.as_deref();
        let ended_at = window.last_ended_at.as_deref();
        let sampled_bytes = window.column_bytes.unwrap_or(0);
        let mut bytes_per_day = None;
        if window.count >= 2
            && started_at != window.last_started_at.as_deref()
            && let Some((first, last)) = started_at.zip(ended_at)
        {
            let micros = timestamp(last)?.unix_micros() - timestamp(first)?.unix_micros();
            if micros > 0 {
                // Stored columns plus 256 bytes per row for scalar/index/envelope costs.
                // In schema 7 the ledger references the analyzer's two arrays once.
                let mut modeled = 2 * (sampled_bytes as u128 + 256 * window.count as u128);
                if compact {
                    modeled -= window.array_bytes.unwrap_or(0) as u128;
                    modeled += window.compact_reference_bytes.unwrap_or(0) as u128;
                }
                bytes_per_day = u64::try_from((modeled * DAY_MICROS).div_ceil(micros as u128)).ok();
            }
        }
        Ok(Self {
            kind,
            stream_id,
            level_unit,
            sample_count: window.count,
            sampled_bytes,
            started_at,
            ended_at,
            bytes_per_day,
        })
    }
}

pub(crate) fn sources<'a>(
    project: &'a Value,
    sample: &'a ProjectStorageSample,
) -> Result<Vec<SourceEstimate<'a>>> {
    let mut sources = Vec::with_capacity(2);
    if let Some((id, window)) = project["analyzer_stream_id"]
        .as_str()
        .zip(sample.analyzer.as_ref())
    {
        sources.push(SourceEstimate::measured(
            "analyzer",
            id,
            "dBm",
            window,
            sample.compact_sweep_events,
        )?);
    }
    if let Some((id, window)) = project["receiver_stream_id"]
        .as_str()
        .zip(sample.receiver.as_ref())
    {
        sources.push(SourceEstimate::measured(
            "ardv1",
            id,
            "s_meter_count",
            window,
            false,
        )?);
    }
    Ok(sources)
}

pub(crate) struct BudgetSpace {
    pub size: u64,
    pub free: Option<u64>,
    pub quota: Option<u64>,
    pub minimum: u64,
    pub reserve_backup: bool,
    pub reserve_restore: bool,
    pub wal_current: Option<u64>,
    pub wal_peak: Option<u64>,
    pub wal_allocated: Option<u64>,
    pub wal_allocation_peak: Option<u64>,
    pub observed_daily: Option<u128>,
}

impl BudgetSpace {
    pub(crate) fn report(&self, session: &str, sources: &[SourceEstimate]) -> Value {
        let source_daily: Option<u128> = sources
            .iter()
            .map(|s| s.bytes_per_day.map(u128::from))
            .sum();
        // Whole-archive page growth can raise the sum (e.g. auxiliary records).
        // It already contains the source measurements, and cannot establish a missing stream.
        let daily = source_daily
            .filter(|s| *s > 0)
            .and_then(|s| u64::try_from(s.max(self.observed_daily.unwrap_or(0))).ok());
        let (wal_basis, wal) =
            if let Some((peak, now)) = self.wal_allocation_peak.zip(self.wal_allocated) {
                ("allocated_bytes", Some(peak.saturating_sub(now)))
            } else if let Some((peak, now)) = self.wal_peak.zip(self.wal_current) {
                ("file_length", Some(peak.saturating_sub(now)))
            } else {
                ("unknown", None)
            };
        let growth = daily.map(|n| u128::from(n) * u128::from(DAYS));
        let snapshot = growth.map(|n| n + u128::from(self.size));
        let backup = if self.reserve_backup {
            snapshot
        } else {
            Some(0)
        };
        let restore = if self.reserve_restore {
            snapshot
        } else {
            Some(0)
        };
        let copies = u128::from(self.reserve_backup) + u128::from(self.reserve_restore);
        let fixed =
            wal.map(|w| u128::from(self.minimum) + u128::from(w) + copies * u128::from(self.size));
        let required = fixed.zip(growth).map(|(fixed, n)| fixed + (1 + copies) * n);
        let disk_short = required
            .zip(self.free)
            .map(|(n, f)| n.saturating_sub(u128::from(f)));
        let quota_short = snapshot
            .zip(self.quota)
            .map(|(n, q)| n.saturating_sub(u128::from(q)));
        let bytes = |v: Option<u128>| v.and_then(|n| u64::try_from(n).ok());
        let short = disk_short.and_then(|n| bytes(Some(n.max(quota_short.unwrap_or(0)))));
        let days = fixed.zip(self.free).zip(daily).map(|((fixed, f), day)| {
            let on_disk = u128::from(f).saturating_sub(fixed) / ((1 + copies) * u128::from(day));
            self.quota.map_or(on_disk, |q| {
                on_disk.min(u128::from(q.saturating_sub(self.size) / day))
            })
        });
        let status = match (bytes(required), short) {
            (Some(_), Some(0)) => "sufficient",
            (Some(_), Some(_)) => "shortfall",
            _ => "unknown",
        };
        json!({
            "session_id":session, "target_days":DAYS, "sources":sources, "status":status,
            "bytes_per_day":daily, "observed_archive_bytes_per_day":bytes(self.observed_daily),
            "wal_peak_bytes":self.wal_peak, "wal_peak_allocated_bytes":self.wal_allocation_peak,
            "wal_reserve_bytes":wal, "wal_reserve_basis":wal_basis, "minimum_free_bytes":self.minimum,
            "backup_reserve_bytes":bytes(backup), "restore_reserve_bytes":bytes(restore),
            "required_free_bytes":bytes(required), "filesystem_shortfall_bytes":bytes(disk_short),
            "quota_shortfall_bytes":bytes(quota_short), "shortfall_bytes":short, "available_days":bytes(days),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compact_forecast_includes_source_reference_cost_even_for_short_vectors() {
        let mut sample = StreamStorageWindow {
            count: 2,
            column_bytes: Some(1024),
            array_bytes: Some(20),
            compact_reference_bytes: Some(150),
            first_started_at: Some("2026-01-01T00:00:00.000001Z".into()),
            last_started_at: Some("2026-01-01T23:59:59.000001Z".into()),
            last_ended_at: Some("2026-01-02T00:00:00.000001Z".into()),
        };
        let rate = |s: &StreamStorageWindow, compact| {
            SourceEstimate::measured("analyzer", "a", "dBm", s, compact)
                .unwrap()
                .bytes_per_day
                .unwrap()
        };
        assert_eq!(rate(&sample, false), 3072);
        assert_eq!(rate(&sample, true), 3202);
        sample.array_bytes = Some(900);
        assert_eq!(rate(&sample, true), 2322);
    }

    #[test]
    fn quota_already_exceeded_and_large_disk_reserves_are_exact_to_one_byte() {
        let size = (1 << 53) + 7;
        let source = SourceEstimate {
            kind: "ardv1",
            stream_id: "r",
            level_unit: "s_meter_count",
            sample_count: 2,
            sampled_bytes: 2,
            started_at: None,
            ended_at: None,
            bytes_per_day: Some(5),
        };
        let need = 56 + 80 + 2 * size + 3 * 30 * 5;
        let mut space = BudgetSpace {
            size,
            free: Some(need - 1),
            quota: Some(size + 30 * 5 - 3),
            minimum: 56,
            reserve_backup: true,
            reserve_restore: true,
            wal_current: Some(99),
            wal_peak: Some(140),
            wal_allocated: Some(100),
            wal_allocation_peak: Some(180),
            observed_daily: Some(4),
        };
        let sources = [source];
        let report = space.report("s", &sources);
        assert_eq!(report["required_free_bytes"], need);
        assert_eq!(report["wal_reserve_bytes"], 80);
        assert_eq!(report["filesystem_shortfall_bytes"], 1);
        assert_eq!(report["quota_shortfall_bytes"], 3);
        assert_eq!(report["shortfall_bytes"], 3);
        assert_eq!(report["available_days"], 29);
        space.quota = Some(size - 1);
        space.observed_daily = Some(6);
        let report = space.report("s", &sources);
        assert_eq!(report["bytes_per_day"], 6);
        assert_eq!(report["shortfall_bytes"], 181);
        assert_eq!(report["available_days"], 0);
        space.observed_daily = Some(u128::from(u64::MAX) + 1);
        let overflow = space.report("s", &sources);
        assert_eq!(overflow["status"], "unknown");
        assert!(overflow["required_free_bytes"].is_null());
    }
}
