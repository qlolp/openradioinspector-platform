//! Atomic read-only candidate frequency dossier reader over SQLite.

use crate::period_conclusion::stream_period_sweeps_tx;
use crate::{Archive, Result};
use ori_monitoring::dossier::{CandidateDossierEnvelope, DossierBuilder, DossierRequest};
use rusqlite::Connection;

const UNSCHEDULED: &str = "Архив не согласован: есть свипы сеанса без порядкового номера поступления; заключение не строится";

fn read_dossier_tx(
    db: &Connection,
    session_id: &str,
    request: &DossierRequest,
) -> Result<std::result::Result<CandidateDossierEnvelope, String>> {
    let mut builder = DossierBuilder::new(request.frequency_hz, request.threshold_dbm);
    match stream_period_sweeps_tx(
        db,
        session_id,
        request.stream_id.as_deref(),
        request.from.as_deref(),
        request.from_us,
        request.until.as_deref(),
        request.until_us,
        UNSCHEDULED,
        |sweep| builder.add(sweep),
    )? {
        Ok(boundary) => Ok(builder.finish(request, boundary)),
        Err(err) => Ok(Err(err)),
    }
}

impl Archive {
    pub async fn candidate_dossier(
        &self,
        session_id: &str,
        request: DossierRequest,
    ) -> Result<std::result::Result<CandidateDossierEnvelope, String>> {
        let session_id = session_id.to_owned();
        self.inner
            .read(move |db| read_dossier_tx(db, &session_id, &request))
            .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{ArchiveConfig, ArchiveError};
    use ori_monitoring::dossier::validate_dossier_request;
    use serde_json::json;

    #[tokio::test(flavor = "current_thread")]
    async fn archive_candidate_dossier_tracks_out_of_order_episodes_breaks_and_errors() {
        let dir = tempfile::tempdir().unwrap();
        let archive = Archive::open(ArchiveConfig::new(dir.path().join("dossier.sqlite"))).unwrap();

        archive
            .create_session(json!({
                "id": "session",
                "name": "Смена",
                "created_at": "2026-12-07T08:00:00Z",
                "streams": [
                    {"id": "stream", "device": "tinySA", "role": "spectrum_analyzer", "level_unit": "dBm"}
                ]
            }))
            .await
            .unwrap();

        let mut sweeps = Vec::new();
        for idx in (0..6_usize).rev() {
            let start_sec = if idx < 4 { idx } else { idx + 10 };
            let levels = if matches!(idx, 1 | 2 | 4) {
                vec![-90.0, -55.0 - (idx as f64), -90.0]
            } else {
                vec![-90.0, -90.0, -90.0]
            };
            sweeps.push(json!({
                "id": format!("sweep-{idx:02}"),
                "session_id": "session",
                "stream_id": "stream",
                "interval": {
                    "started_at": format!("2026-12-07T08:00:{start_sec:02}.000000Z"),
                    "ended_at": format!("2026-12-07T08:00:{start_sec:02}.500000Z")
                },
                "frequencies_hz": [100_000_000, 100_010_000, 100_020_000],
                "levels": levels,
                "level_unit": "dBm",
                "settings": {"adapter": "simulator", "rbw_hz": 10_000, "sequence": idx}
            }));
        }
        archive.append_sweeps(sweeps).await.unwrap();

        let req = validate_dossier_request(&json!({
            "frequency_hz": 100_010_000,
            "threshold_dbm": -70.0
        }))
        .unwrap();
        let envelope = archive
            .candidate_dossier("session", req.clone())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(envelope.source.sweeps, 6);
        assert_eq!(envelope.dossier.episodes.count, 2);
        assert_eq!(
            envelope.dossier.levels.as_ref().unwrap().exceeding_sweeps,
            3
        );
        assert_eq!(envelope.dossier.schedule.as_ref().unwrap().intervals, 1);

        let uncovered = validate_dossier_request(&json!({
            "frequency_hz": 100_015_000,
            "threshold_dbm": -70.0
        }))
        .unwrap();
        let err = archive
            .candidate_dossier("session", uncovered)
            .await
            .unwrap()
            .unwrap_err();
        assert!(err.contains("не является отсчётом сетки"), "{err}");

        assert!(matches!(
            archive.candidate_dossier("missing", req).await,
            Err(ArchiveError::NotFound)
        ));
        archive.close().await.unwrap();
    }
}
