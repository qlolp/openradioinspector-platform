CREATE TABLE segment_info(
    day TEXT PRIMARY KEY, node TEXT NOT NULL, coverage TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL, canonical_version INTEGER NOT NULL,
    event_watermark INTEGER NOT NULL, ingestion_watermark INTEGER NOT NULL,
    sweep_count INTEGER NOT NULL, observation_count INTEGER NOT NULL, artifact_count INTEGER NOT NULL);
CREATE TABLE sessions(
    id TEXT PRIMARY KEY, contract_version INTEGER, name TEXT, state TEXT,
    created_at TEXT, started_at TEXT, ended_at TEXT, metadata_json TEXT);
CREATE TABLE streams(
    id TEXT PRIMARY KEY, session_id TEXT REFERENCES sessions(id), device TEXT, role TEXT,
    level_unit TEXT, label TEXT, port TEXT, model TEXT, serial_number TEXT, firmware TEXT,
    state TEXT, capabilities_json TEXT, settings_json TEXT, UNIQUE(id,session_id));
CREATE TABLE sweeps(
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, stream_id TEXT NOT NULL, started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL, frequencies_json TEXT, levels_json TEXT, level_unit TEXT, settings_json TEXT,
    UNIQUE(id,session_id,stream_id), FOREIGN KEY(stream_id,session_id) REFERENCES streams(id,session_id));
CREATE TABLE observations(
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, stream_id TEXT NOT NULL, started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL, frequency_hz INTEGER, mode TEXT, level REAL, level_unit TEXT,
    squelch_open INTEGER, decoded_mode TEXT, audio_uri TEXT, metadata_json TEXT,
    FOREIGN KEY(stream_id,session_id) REFERENCES streams(id,session_id));
CREATE TABLE instrument_artifacts(
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, stream_id TEXT NOT NULL, schema_version INTEGER,
    kind TEXT, mime_type TEXT, filename TEXT, sha256 TEXT, created_at TEXT NOT NULL,
    payload BLOB, metadata_json TEXT, FOREIGN KEY(stream_id,session_id) REFERENCES streams(id,session_id));
CREATE TABLE ori_observation_level_bits(
    observation_id TEXT PRIMARY KEY REFERENCES observations(id), level_bits_le BLOB NOT NULL);
CREATE TABLE sweep_ingestion(
    sequence INTEGER PRIMARY KEY CHECK(sequence>0), sweep_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL, stream_id TEXT NOT NULL,
    FOREIGN KEY(sweep_id,session_id,stream_id) REFERENCES sweeps(id,session_id,stream_id));
