CREATE TABLE nodes(id INTEGER PRIMARY KEY,name TEXT UNIQUE NOT NULL);
CREATE TABLE segments(
    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, node INTEGER NOT NULL REFERENCES nodes(id),
    day TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL, coverage TEXT NOT NULL,
    event_watermark INTEGER NOT NULL, ingestion_watermark INTEGER NOT NULL,
    sqlite_bytes INTEGER NOT NULL, sweep_count INTEGER NOT NULL DEFAULT 0,
    observation_count INTEGER NOT NULL DEFAULT 0, artifact_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(node,snapshot_sha256,day));
CREATE TABLE sources(
    id INTEGER PRIMARY KEY, node INTEGER NOT NULL REFERENCES nodes(id), kind TEXT NOT NULL, source_id TEXT NOT NULL,
    session_id TEXT NOT NULL, stream_id TEXT NOT NULL, start_us INTEGER NOT NULL, end_us INTEGER NOT NULL,
    fingerprint BLOB NOT NULL, UNIQUE(source_id,kind,node));
CREATE INDEX by_time ON sources(start_us,kind,source_id,node);
CREATE INDEX by_session ON sources(session_id,stream_id,start_us);
CREATE INDEX by_original_fingerprint ON sources(source_id,kind,session_id,fingerprint);
CREATE TABLE source_segments(source INTEGER NOT NULL REFERENCES sources(id), segment INTEGER NOT NULL
    REFERENCES segments(id), PRIMARY KEY(source,segment)) WITHOUT ROWID;
CREATE TABLE volumes(id TEXT PRIMARY KEY,label TEXT NOT NULL,mount TEXT NOT NULL);
CREATE TABLE copies(
    segment TEXT NOT NULL REFERENCES segments(sha256),volume TEXT NOT NULL REFERENCES volumes(id),
    packed_sha256 TEXT NOT NULL, packed_bytes INTEGER NOT NULL,
    retired INTEGER NOT NULL CHECK(retired IN (0,1)), PRIMARY KEY(segment,volume)) WITHOUT ROWID;
CREATE TABLE local_restores(segment TEXT PRIMARY KEY REFERENCES segments(sha256));
