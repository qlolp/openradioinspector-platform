"""Exercise copy conversion and rollback using an independently retained v6-only native core."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from urllib.parse import quote
from urllib.request import urlopen

if __package__:
    from .smoke_macos_personal_rc import core, local_writer, request, verify_original
else:
    from smoke_macos_personal_rc import core, local_writer, request, verify_original


def checksum(path):
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def watermark(db, version):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != version:
            raise ValueError("Unexpected working archive schema")
        return connection.execute("SELECT max(sequence) FROM events").fetchone()[0]


def replay(url, after, last):
    events = []
    with urlopen(f"{url}/api/v1/events?after={after}", timeout=10) as response:
        while after < last:
            line = response.readline()
            if not line:
                raise RuntimeError("Durable event replay ended before the watermark")
            if line.startswith(b"data:"):
                event = json.loads(line[5:])["data"]
                if event["sequence"] != after + 1:
                    raise ValueError("Gap in durable event replay")
                after = event["sequence"]
                # Also compare sign bits and unknown numeric/string fields through the two public decoders.
                events.append(json.dumps(event, sort_keys=True, allow_nan=False, separators=(",", ":")))
    return events


def require_previous_refusal(previous, directory, env):
    with subprocess.Popen([previous, "--mode", "replay", "--data-dir", directory, "--port", "0", "--stdin-lifeline"],
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env) as child:
        try:
            code = child.wait(timeout=10)
        finally:
            child.stdin.close()
            if child.poll() is None:
                child.kill()
        error = child.stderr.read().decode(errors="replace")
    if code == 0 or "unsupported archive schema main version 7" not in error:
        raise RuntimeError("Previous executable did not explicitly reject v7: " + error)


def run(previous, expected_hash, current):
    if checksum(previous) != expected_hash or checksum(current) == expected_hash:
        raise ValueError("Supply the pinned v6-only binary and a distinct current core")
    fixture = json.loads((Path(__file__).resolve().parents[2] / "contracts/fixtures/measurement-v1.json")
                         .read_text(encoding="utf-8"))
    route = "/api/v1/sessions/" + quote(fixture["session"]["id"], safe="")
    env = {key: value for key, value in os.environ.items() if not key.startswith("ORI_RUNTIME_")}
    sweeps, observations = [], []

    def append(url, index):
        sweep = {**fixture["sweep"], "id": f"sweep-{index}",
                 "settings": {**fixture["sweep"]["settings"], "ticks": 2**53 + index}}
        receiver = {**fixture["observation"], "id": f"приём-{index}", "level": -0.0,
                    "metadata": {**fixture["observation"]["metadata"], "ticks": 2**53 + index}}
        request(url, "POST", route + "/sweeps", sweep)
        request(url, "POST", route + "/observations", receiver)
        sweeps.append(sweep)
        observations.append(receiver)

    def check_sources(url):
        for kind, records, key in (("observations", observations, "observation"), ("sweeps", sweeps, "sweep")):
            received = request(url, "GET", route + "/" + kind + "?limit=100")
            indexed = {record["id"]: record for record in received}
            if set(indexed) != {record["id"] for record in records}:
                raise RuntimeError("A source ID changed during format cutover")
            for record in records:
                verify_original(indexed[record["id"]], record, key)

    with tempfile.TemporaryDirectory(prefix="ori-v6-rollback-") as temporary:
        old, working, rollback = [Path(temporary).resolve() / name for name in ("old", "working", "rollback")]
        for directory in (old, working, rollback):
            directory.mkdir(mode=0o700)
        source, live, compatible = [p / "sessions.sqlite3" for p in (old, working, rollback)]
        with local_writer(previous, old, env, mode="replay") as url:
            request(url, "POST", "/api/v1/sessions", fixture["session"])
            request(url, "POST", route + "/start", {})
            append(url, 1)
            initial = watermark(source, 6)
            original_events = replay(url, 0, initial)
        subprocess.run([current, "archive-compact", "--stopped", source, live], env=env, check=True)
        require_previous_refusal(previous, working, env)
        with core(current, working, env) as url:
            check_sources(url)
            if replay(url, 0, initial) != original_events:
                raise ValueError("Pre-switch events changed")
            append(url, 2)
            switched = watermark(live, 7)
            post_switch = replay(url, initial, switched)
        subprocess.run([current, "archive-materialize", "--stopped", live, compatible], env=env, check=True)
        with local_writer(previous, rollback, env, mode="replay") as url:
            check_sources(url)
            if replay(url, 0, switched) != original_events + post_switch:
                raise ValueError("The v6-only core replayed different events after rollback")
            append(url, 3)
            last = watermark(compatible, 6)
            after_rollback = replay(url, switched, last)
        with core(current, rollback, env) as url:
            check_sources(url)
            if replay(url, switched, last) != after_rollback:
                raise ValueError("Re-upgrade lost rollback-writer events")
        if watermark(source, 6) != initial or watermark(live, 7) != switched:
            raise ValueError("A retained original changed")
    return {"previous_sha256": expected_hash, "current_sha256": checksum(current),
            "v7_refused_by_previous": True, "v6_before": initial, "v7_after": switched,
            "v6_rollback_after_old_writer": last, "verified_sweeps": len(sweeps),
            "verified_observations": len(observations)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-core", type=Path, required=True)
    parser.add_argument("--previous-sha256", required=True)
    parser.add_argument("--current-core", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.previous_core.resolve(strict=True), args.previous_sha256,
                         args.current_core.resolve(strict=True)), indent=2))
