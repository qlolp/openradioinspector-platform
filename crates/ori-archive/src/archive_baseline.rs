//! Atomic read-only archive baseline difference reader over SQLite.

use crate::period_conclusion::{read_session_boundary_tx, stream_period_sweeps_at_boundary_tx};
use crate::{Archive, Result};
use ori_monitoring::archive_baseline::{ArchiveBaselineEnvelope, BaselineBuilder, BaselineRequest};
use rusqlite::Connection;

const UNSCHEDULED: &str = "Архив не согласован: есть свипы сеанса без порядкового номера поступления; заключение не строится";

fn read_baseline_tx(
    db: &Connection,
    session_id: &str,
    request: &BaselineRequest,
) -> Result<std::result::Result<ArchiveBaselineEnvelope, String>> {
    let boundary = match read_session_boundary_tx(db, session_id)? {
        Ok(b) => b,
        Err(err) => return Ok(Err(err)),
    };
    let mut builder = BaselineBuilder::new(request.increase_db);
    let chosen_stream = match stream_period_sweeps_at_boundary_tx(
        db,
        session_id,
        boundary,
        request.stream_id.as_deref(),
        request.baseline_from.as_deref(),
        request.baseline_from_us,
        Some(&request.baseline_until),
        Some(request.baseline_until_us),
        UNSCHEDULED,
        |sweep| builder.add_baseline(sweep),
    )? {
        Ok(stream) => stream,
        Err(err) => return Ok(Err(err)),
    };
    if let Err(err) = builder.finish_baseline() {
        return Ok(Err(err));
    }
    let obs_stream = request.stream_id.as_deref().unwrap_or(&chosen_stream);
    if let Err(err) = stream_period_sweeps_at_boundary_tx(
        db,
        session_id,
        boundary,
        Some(obs_stream),
        Some(&request.from),
        Some(request.from_us),
        request.until.as_deref(),
        request.until_us,
        UNSCHEDULED,
        |sweep| builder.add_observed(sweep),
    )? {
        return Ok(Err(err));
    }
    Ok(builder.finish(request, boundary))
}

impl Archive {
    pub async fn archive_baseline(
        &self,
        session_id: &str,
        request: BaselineRequest,
    ) -> Result<std::result::Result<ArchiveBaselineEnvelope, String>> {
        let session_id = session_id.to_owned();
        self.inner
            .read(move |db| read_baseline_tx(db, &session_id, &request))
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{ArchiveConfig, ArchiveError};
    use ori_monitoring::archive_baseline::validate_baseline_request;
    use serde_json::json;

    #[tokio::test(flavor = "current_thread")]
    async fn archive_baseline_compares_two_periods_at_one_boundary_and_inherits_stream() {
        let dir = tempfile::tempdir().unwrap();
        let archive =
            Archive::open(ArchiveConfig::new(dir.path().join("baseline.sqlite"))).unwrap();

        archive
            .create_session(json!({
                "id": "session",
                "name": "Смена",
                "created_at": "2026-12-07T08:00:00Z",
                "streams": [
                    {"id": "stream", "device": "tinySA", "role": "spectrum_analyzer", "level_unit": "dBm"},
                    {"id": "second", "device": "RFE", "role": "spectrum_analyzer", "level_unit": "dBm"}
                ]
            }))
            .await
            .unwrap();

        let mut sweeps = Vec::new();
        for idx in (0..8_usize).rev() {
            let levels = if idx == 6 {
                vec![-90.0, -50.0, -92.0]
            } else {
                vec![-90.0, -91.0, -92.0]
            };
            sweeps.push(json!({
                "id": format!("sweep-{idx:02}"),
                "session_id": "session",
                "stream_id": "stream",
                "interval": {
                    "started_at": format!("2026-12-07T08:00:{idx:02}.000000Z"),
                    "ended_at": format!("2026-12-07T08:00:{idx:02}.500000Z")
                },
                "frequencies_hz": [100_000_000, 100_100_000, 100_200_000],
                "levels": levels,
                "level_unit": "dBm",
                "settings": {"adapter": "simulator", "rbw_hz": 10_000, "sequence": idx}
            }));
        }
        archive.append_sweeps(sweeps).await.unwrap();

        let req = validate_baseline_request(&json!({
            "baseline_until": "2026-12-07T08:00:04Z",
            "increase_db": 6.0
        }))
        .unwrap();
        let env = archive
            .archive_baseline("session", req.clone())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(env.source.baseline_sweeps, 4);
        assert_eq!(env.source.sweeps, 4);
        assert_eq!(env.difference.registered.exceeding_samples, 1);
        assert_eq!(env.difference.peak.as_ref().unwrap().increase_db, 41.0);

        assert!(matches!(
            archive.archive_baseline("missing", req).await,
            Err(ArchiveError::NotFound)
        ));
        archive.close().await.unwrap();
    }
}
