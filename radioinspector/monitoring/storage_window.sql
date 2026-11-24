-- Limit the exact stream by ingestion sequence before reading measurements.
-- The time index supplies normalized UTC even for historical offset timestamps.
WITH captures AS (
    SELECT sweep_id FROM sweep_ingestion INDEXED BY sweep_ingestion_stream
    WHERE session_id = ? AND stream_id = ?
    ORDER BY sequence DESC LIMIT 128
), recent AS (
    SELECT i.started_at, i.ended_at,
           -- Schema 7 stores a second source ID and wraps the ledger payload
           -- in ["<64 hex digits>",payload]. Account for the database encoding.
           length(CAST(s.id AS BLOB)) + 69 * length(CAST('0' AS BLOB)) AS reference_bytes,
           length(CAST(s.frequencies_json AS BLOB)) + length(CAST(s.levels_json AS BLOB)) AS arrays,
           length(CAST(s.settings_json AS BLOB)) + length(CAST(s.id AS BLOB))
             + length(CAST(s.stream_id AS BLOB)) + length(CAST(s.session_id AS BLOB))
             + length(CAST(s.level_unit AS BLOB))
             + length(CAST(s.started_at AS BLOB)) + length(CAST(s.ended_at AS BLOB)) AS metadata
    FROM captures AS c
    CROSS JOIN sweeps AS s ON s.id = c.sweep_id
    CROSS JOIN monitoring_sweep_index AS i ON i.sweep_id = c.sweep_id
)
SELECT count(*), sum(arrays), sum(arrays) + sum(metadata),
       min(started_at), max(ended_at), max(started_at), sum(reference_bytes) FROM recent
