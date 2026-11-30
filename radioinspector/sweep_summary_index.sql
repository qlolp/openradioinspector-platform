CREATE TABLE IF NOT EXISTS ori_sweep_summaries_v1 (
    sweep_id TEXT PRIMARY KEY REFERENCES sweeps(id) ON DELETE CASCADE,
    ingestion_sequence INTEGER NOT NULL CHECK (ingestion_sequence > 0),
    point_count INTEGER NOT NULL CHECK (point_count > 0),
    min_hz INTEGER NOT NULL,
    max_hz INTEGER NOT NULL,
    peak_hz INTEGER NOT NULL,
    peak_level_json TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ori_sweep_summary_progress_v1 (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    last_sequence INTEGER NOT NULL CHECK (last_sequence >= 0)
);

INSERT OR IGNORE INTO ori_sweep_summary_progress_v1 VALUES (1, 0);

CREATE TRIGGER IF NOT EXISTS ori_sweep_summary_update_v1 AFTER UPDATE ON sweeps
BEGIN
    DELETE FROM ori_sweep_summaries_v1 WHERE sweep_id IN (OLD.id, NEW.id);
END;

CREATE TRIGGER IF NOT EXISTS ori_sweep_summary_delete_v1 AFTER DELETE ON sweeps
BEGIN
    DELETE FROM ori_sweep_summaries_v1 WHERE sweep_id = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS ori_sweep_summary_insert_v1 AFTER INSERT ON sweeps
BEGIN
    DELETE FROM ori_sweep_summaries_v1 WHERE sweep_id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS ori_sweep_summary_revisit_v1 AFTER DELETE ON ori_sweep_summaries_v1
BEGIN
    UPDATE ori_sweep_summary_progress_v1 SET last_sequence = MIN(last_sequence, OLD.ingestion_sequence - 1)
    WHERE singleton = 1;
END;
