"""Executable lifecycle and scoring regressions. Pass the prepared portable bundle path."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

BUNDLE = Path(sys.argv.pop(1)).resolve()
FAKE = """#!/usr/bin/env python3
import json, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
assert '--stdin-lifeline' in sys.argv
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        Path(os.environ['TEST_CORE_PID']).with_suffix('.get').write_text(self.path)
        self.send_response(404)
        self.end_headers()
    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":{}}')
server=HTTPServer(('127.0.0.1',0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
record=Path(os.environ['TEST_CORE_PID'])
record.write_text(str(os.getpid()))
if not os.environ.get('TEST_WAIT'):
    Path(sys.argv[sys.argv.index('--ready-file')+1]).write_text(f'http://127.0.0.1:{server.server_port}')
sys.stdin.buffer.read()
record.with_suffix('.eof').write_text('shutdown')
server.server_close()
"""


def wait_for(check, seconds=12):
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("owned child did not finish before deadline")
        time.sleep(.05)


class Runner(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.work = self.base / "scratch"
        self.work.mkdir()
        self.sentinel = self.work / "unrelated"
        self.sentinel.write_text("keep")
        self.pidfile = self.base / "core.pid"
        self.binary = self.base / "fake-core"
        self.binary.write_text(FAKE)
        self.binary.chmod(0o700)
        self.output = self.base / "result"

    def launch(self, **extra):
        env = dict(os.environ, TMPDIR=str(self.work), TEST_CORE_PID=str(self.pidfile),
                   CHROME=str(self.base / "missing-browser"))
        env.update(extra)
        proc = subprocess.Popen(["node", BUNDLE / "run.mjs", self.binary, self.output],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def assert_cleanup(self):
        self.assertTrue(self.pidfile.exists(), [p.read_text() for p in self.output.glob("*") if p.is_file()])
        wait_for(lambda: self.pidfile.with_suffix(".eof").exists())
        wait_for(lambda: list(self.work.iterdir()) == [self.sentinel])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.pidfile.read_text()), 0)
        self.assertEqual(self.sentinel.read_text(), "keep")
        self.assertTrue((self.output / "core.log").is_file())
        return json.loads((self.output / "partial.json").read_text())["failure"]

    def test_failed_chrome_exits_and_closes_proxy(self):
        proc = self.launch()
        self.assertNotEqual(proc.wait(20), 0)
        self.assertIn("missing-browser", self.assert_cleanup())

    def test_supervisor_killed(self):
        proc = self.launch(TEST_WAIT="yes")
        wait_for(self.pidfile.exists)
        proc.kill()
        self.assertEqual(proc.wait(10), -signal.SIGKILL)
        self.assertIn("lifeline", self.assert_cleanup())

    @unittest.skipUnless(os.environ.get("TEST_CHROME"), "set TEST_CHROME to exercise an installed browser")
    def test_cancel_with_owned_browser_and_proxy(self):
        proc = self.launch(CHROME=os.environ["TEST_CHROME"])
        wait_for(lambda: self.pidfile.with_suffix(".get").exists())
        def owned_browser_processes():
            ps = subprocess.check_output(["ps", "-A", "-o", "pid=,command="], text=True)
            return [row for row in ps.splitlines() if str(self.work) in row and "--user-data-dir=" in row]
        self.assertTrue(owned_browser_processes())
        proc.terminate()
        self.assertEqual(proc.wait(20), 143)
        self.assertIn("lifeline", self.assert_cleanup())
        self.assertFalse(owned_browser_processes())

    def test_supervisor_terminated(self):
        proc = self.launch(TEST_WAIT="yes")
        wait_for(self.pidfile.exists)
        proc.terminate()
        self.assertEqual(proc.wait(12), 143)
        self.assertIn("lifeline", self.assert_cleanup())

    def test_score_rejects_duplicate_missing_visit(self):
        fixture = json.loads((BUNDLE / "fixture.json").read_text())
        visits = [{"at_ms": at, "hz": hz, "baseline": False, "corroborated": False,
                   "present_ms": 12, "http_ms": 3}
                  for at in fixture["visits_ms"] for hz in fixture["grid"]]
        report = self.base / "decisions.json"
        def score():
            report.write_text(json.dumps({"pilot": {"visits": visits}}))
            return subprocess.run([sys.executable, BUNDLE / "score.py", BUNDLE / "fixture.json", report],
                                  capture_output=True, text=True)
        out = json.loads(score().stdout)
        self.assertEqual((out["eligible"], out["covered_ms"], out["decision"]["recall"]), (4, 84000, 0))
        self.assertIsNone(out["eligible_cursor_to_visible_p95_ms"])
        # The first weak-event decision wins even if a later source window has a slower UI.
        for row in visits:
            if row["hz"] == 124200000 and row["at_ms"] in (98700, 101700):
                row.update(baseline=True, corroborated=True, source_start_ms=row["at_ms"]-2700,
                           source_end_ms=row["at_ms"]-300,
                           present_ms=17 if row["at_ms"]==98700 else 900)
        detected = json.loads(score().stdout)
        self.assertEqual(detected["decision"]["detected"], 1)
        self.assertEqual(detected["eligible_cursor_to_visible_samples_ms"], [17])
        self.assertEqual(detected["eligible_cursor_to_visible_p95_ms"], 17)
        visits[-1] = visits[0]
        bad = score()
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("duplicated visit", bad.stderr)


if __name__ == "__main__":
    unittest.main()
