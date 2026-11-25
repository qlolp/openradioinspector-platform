-- A two-column SQLite index orders equal (session_id,stream_id) keys by
-- their implicit rowid. Writers append without supplying rowid. Select recent
-- arrivals before reading wide columns or normalizing historical timestamps.
WITH recent AS (
    SELECT rowid AS arrival FROM observations INDEXED BY ori_observations_arrival_v1
    WHERE session_id = ?1 AND stream_id = ?2 ORDER BY rowid DESC LIMIT 128
), measured AS (
    SELECT context_utc(o.started_at) AS start_utc, context_utc(o.ended_at) AS end_utc,
           length(CAST(o.id AS BLOB)) + length(CAST(o.session_id AS BLOB))
             + length(CAST(o.stream_id AS BLOB)) + length(CAST(o.started_at AS BLOB))
             + length(CAST(o.ended_at AS BLOB)) + length(CAST(o.mode AS BLOB))
             + length(CAST(o.level_unit AS BLOB)) + length(CAST(o.metadata_json AS BLOB))
             + coalesce(length(CAST(o.decoded_mode AS BLOB)), 0)
             + coalesce(length(CAST(o.audio_uri AS BLOB)), 0)
             + coalesce(length(p.level_bits_le), 0) AS column_bytes
    FROM recent AS c CROSS JOIN observations AS o ON o.rowid = c.arrival
    LEFT JOIN ori_observation_level_bits AS p ON p.observation_id = o.id
    WHERE o.session_id = ?1
)
SELECT count(*), NULL, sum(column_bytes), min(start_utc), max(end_utc), max(start_utc), NULL
FROM measured
