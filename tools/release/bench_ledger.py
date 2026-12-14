"""Read completed benchmark ledgers without opening a writer or replaying a WAL."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from .release_artifacts import require


@contextmanager
def completed_ledger(path):
    wal = Path(str(path) + "-wal")
    require(
        path.is_file() and not path.is_symlink() and not wal.exists() and not wal.is_symlink(),
        "use a completed, checkpointed private benchmark ledger",
    )
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        require(
            db.execute("PRAGMA application_id").fetchone() == (0x4F524942,) and version in (1, 2),
            "unexpected benchmark ledger format",
        )
        # Version 2 adds producer timing stages. Never promote a relabelled v1 file.
        if version == 2:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            columns = {r[1] for r in db.execute("PRAGMA table_info(offers)")}
            require(
                tables == {"offers", "rendered"}
                and {"dequeued_ns", "request_started_ns", "response_ns", "verified_ns"} <= columns,
                "incomplete benchmark ledger version 2",
            )
        yield db
