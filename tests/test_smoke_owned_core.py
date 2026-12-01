import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SMOKE = Path(__file__).resolve().parents[1] / "tools/release/smoke_owned_core.py"
CORE = """\
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(int(os.environ["TEST_HEALTH_HTTP"]))
        self.end_headers()
        self.wfile.write(os.environ["TEST_HEALTH_BODY"].encode())

ready = Path(sys.argv[sys.argv.index("--ready-file") + 1])
with HTTPServer(("127.0.0.1", 0), Health) as server:
    ready.write_text(os.environ.get("TEST_READY_PREFIX", "http://127.0.0.1:") + str(server.server_port))
    server.handle_request()
sys.stdin.buffer.read()
ready.unlink()
(ready.parent / "sessions.sqlite3").touch()
"""


class FrozenHealthTests(unittest.TestCase):
    def test_readiness_needs_a_healthy_response_in_both_interpreter_modes(self):
        cases = [
            (200, '{"data":{"status":"ok"}}', True),
            (503, '{"data":{"status":"ok"}}', False),
            (200, 'broken JSON', False),
            (200, '{"data":{"status":"starting"}}', False),
            (200, '{"data":null}', False),
            (200, '{"data":{"status":"ok"},"value":NaN}', False),
        ]
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "fixture.py"
            script.write_text(f"#!{sys.executable}\n" + CORE, encoding="utf-8")
            if os.name == "nt":
                launcher = script.with_suffix(".cmd")
                launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
            else:
                launcher = script
                launcher.chmod(0o700)
            for flags in ([], ["-O"]):
                for status, body, healthy in cases:
                    with self.subTest(flags=flags, status=status, body=body):
                        result = subprocess.run(
                            [sys.executable, *flags, str(SMOKE), str(launcher)],
                            env={**os.environ, "TEST_HEALTH_HTTP": str(status), "TEST_HEALTH_BODY": body},
                            capture_output=True, text=True, timeout=45,
                        )
                        self.assertEqual(result.returncode == 0, healthy, result.stderr)
                with self.subTest(flags=flags, readiness="malformed authority"):
                    result = subprocess.run(
                        [sys.executable, *flags, str(SMOKE), str(launcher)],
                        env={**os.environ, "TEST_READY_PREFIX": "http://127.0.0.1:extra:",
                             "TEST_HEALTH_HTTP": "200", "TEST_HEALTH_BODY": '{"data":{"status":"ok"}}'},
                        capture_output=True, text=True, timeout=45,
                    )
                    self.assertNotEqual(result.returncode, 0)
