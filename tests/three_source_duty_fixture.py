"""Start a local Python node with deterministic three-source replay measurements.

Seed a separate replay node of either runtime with the same inputs via --node.
"""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit


EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
TARGET_HZ = 433_010_000
TINY_GRID = [433_000_000, TARGET_HZ, 433_020_000]
RF_GRID = [432_990_000, TARGET_HZ, 433_030_000]


def stamp(seconds):
    return (EPOCH + timedelta(seconds=seconds)).isoformat(timespec="microseconds").replace("+00:00", "Z")


def interval(seconds):
    return {"started_at": stamp(seconds), "ended_at": stamp(seconds + 0.2)}


def duty_session(plan="crosscheck", session_id="duty"):
    grids = (TINY_GRID, RF_GRID if plan == "crosscheck" else
             [434_000_000, 434_010_000, 434_020_000])
    streams = [
        {
            "id": f"{session_id}-{suffix}",
            "device": name,
            "role": "spectrum_analyzer",
            "level_unit": "dBm",
            "settings": {"adapter": adapter, "start_hz": grid[0], "stop_hz": grid[-1]},
        }
        for suffix, name, adapter, grid in (
            ("tiny", "tinySA Ultra+", "tinysa-serial", grids[0]),
            ("rf", "RF Explorer 3G Combo", "rf-explorer-3g-serial", grids[1]),
        )
    ]
    streams.append({
        "id": f"{session_id}-ar",
        "device": "AOR AR-DV1",
        "role": "receiver",
        "level_unit": "s_meter_count",
        "settings": {"adapter": "ardv1-serial", "frequency_hz": TARGET_HZ},
    })
    return {
        "id": session_id,
        "name": "Three-source replay",
        "metadata": {"duty_plan": plan, "receive_only": True, "replay": True},
        "streams": streams,
    }


def sweep_series(stream, grid, *, offset=0, active=True):
    settings = {
        "adapter": stream["settings"]["adapter"],
        "simulated": True,
        "settings_source": "synthetic_fixture",
        "detector": "normal",
        "artifact_kind": "raw_spectrum",
        "step_hz": grid[1] - grid[0],
        "rbw_hz": 3000,
    }
    return [
        {
            "id": f"{stream['id']}-{i:02}",
            "stream_id": stream["id"],
            "interval": interval(i * 4 + offset),
            "frequencies_hz": grid,
            "levels": [-100, -91 if i >= 22 and active else -100, -100],
            "level_unit": "dBm",
            "settings": settings,
        }
        for i in range(25)
    ]



def receiver_sample(stream, *, readback=True):
    return {
        "id": f"{stream['id']}/raw",
        "stream_id": stream["id"],
        "interval": interval(96),
        "frequency_hz": TARGET_HZ,
        "mode": "FM",
        "level": 7,
        "level_unit": "s_meter_count",
        "metadata": {"simulated": True, "observed_frequency_hz": TARGET_HZ if readback else TARGET_HZ + 10},
    }


def request_json(node, method, path, payload=None):
    base = urlsplit(node)
    if base.scheme != "http" or base.hostname not in ("127.0.0.1", "localhost") or base.port is None:
        raise ValueError("Use an explicit loopback HTTP node")
    with closing(http.client.HTTPConnection(base.hostname, base.port, timeout=10)) as connection:
        connection.request(method, "/api/v1" + path, body=None if payload is None else json.dumps(payload),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def seed(node):
    def add(path, data):
        code, document = request_json(node, "POST", path, data)
        if code != 201:
            raise RuntimeError(f"{path} returned {code}: {document}")

    sessions = {}
    for plan in ("crosscheck", "coverage_split"):
        session = duty_session(plan, plan)
        tiny, rf, ar = session["streams"]
        rf_grid = RF_GRID if plan == "crosscheck" else [434_000_000, 434_010_000, 434_020_000]
        root = f"/sessions/{session['id']}"
        add("/sessions", session)
        for stream, grid in ((tiny, TINY_GRID), (rf, rf_grid)):
            add(root + "/sweeps/batch", {"items": sweep_series(stream, grid)})
        add(root + "/observations", receiver_sample(ar))
        sessions[plan] = node + "/api/v1" + root + f"/duty-evidence?at={stamp(97)}&frequency_hz={TARGET_HZ}"
    return {"node": node, "as_of": stamp(97), "frequency_hz": TARGET_HZ, "evidence_urls": sessions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--node", help="Seed an empty, isolated replay node bound to loopback")
    target.add_argument("--database", type=Path, help="Create a new fixture SQLite archive and serve it")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--web-assets", type=Path, help="Optionally serve built modern web assets")
    args = parser.parse_args()
    if args.node:
        print(json.dumps(seed(args.node)), flush=True)
        return
    if args.database.exists():
        parser.error("--database must name a new SQLite file")
    from radioinspector.web import server
    if args.web_assets is not None:
        server.MODERN_DIR = args.web_assets.resolve(strict=True)
    node = server.create_server(host="127.0.0.1", port=args.port, session_database=str(args.database))
    thread = Thread(target=node.serve_forever, kwargs={"poll_interval": 0.1})
    thread.start()
    try:
        print(json.dumps(seed(f"http://127.0.0.1:{node.server_port}")), flush=True)
        thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        node.shutdown()
        thread.join()
        node.server_close()


if __name__ == "__main__":
    main()
