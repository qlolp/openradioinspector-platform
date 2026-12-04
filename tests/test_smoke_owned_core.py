import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SMOKE = Path(__file__).resolve().parents[1] / "tools/release/smoke_owned_core.py"
CORE = """\
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import TCPServer

class LoopbackHTTPServer(HTTPServer):
    def server_bind(self):
        # This owned fixture only binds literal loopback. HTTPServer's default
        # reverse DNS can stall on native macOS before readiness is published.
        TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(int(os.environ["TEST_HEALTH_HTTP"]))
        self.end_headers()
        self.wfile.write(os.environ["TEST_HEALTH_BODY"].encode())

ready = Path(sys.argv[sys.argv.index("--ready-file") + 1])
with LoopbackHTTPServer(("127.0.0.1", 0), Health) as server:
    ready.write_text(os.environ.get("TEST_READY_PREFIX", "http://127.0.0.1:") + str(server.server_port))
    server.handle_request()
sys.stdin.buffer.read()
ready.unlink()
(ready.parent / "sessions.sqlite3").touch()
"""


def processes_referencing(fragment):
    """Command lines that still name this private launcher or fixture."""
    if os.name == "nt":
        # PowerShell is the host-supported process inventory on the Windows runner.
        powershell = shutil.which("powershell") or shutil.which("powershell.exe") or (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        completed = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command",
             "Get-CimInstance Win32_Process | ForEach-Object {"
             " if ($_.CommandLine) { '{0}|{1}' -f $_.ProcessId, $_.CommandLine } }"],
            capture_output=True, text=True, timeout=30)
        lines = completed.stdout.splitlines()
    else:
        lines = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except (FileNotFoundError, PermissionError):
                continue
            lines.append(f"{entry.name}|{command}")
    return [line for line in lines if fragment in line]


class FrozenHealthTests(unittest.TestCase):
    def launcher(self, directory, prelude=""):
        script = Path(directory) / "fixture.py"
        script.write_text(f"#!{sys.executable}\n" + prelude + CORE, encoding="utf-8")
        if os.name == "nt":
            launcher = script.with_suffix(".cmd")
            launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
        else:
            launcher = script
            launcher.chmod(0o700)
        return launcher

    def test_fixture_serves_health_without_host_reverse_dns(self):
        prelude = """\
import socket
def reject_reverse_dns(*args, **kwargs):
    raise RuntimeError("fixture attempted host reverse DNS")
socket.getfqdn = reject_reverse_dns
"""
        with tempfile.TemporaryDirectory() as directory:
            launcher = self.launcher(directory, prelude)
            result = subprocess.run(
                [sys.executable, str(SMOKE), str(launcher)],
                env={**os.environ, "TEST_HEALTH_HTTP": "200",
                     "TEST_HEALTH_BODY": '{"data":{"status":"ok"}}'},
                capture_output=True, text=True, timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("EOF shutdown and archive retention passed", result.stdout)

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
            launcher = self.launcher(directory)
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

    def test_unhealthy_health_does_not_leave_the_wrapped_python_running(self):
        with tempfile.TemporaryDirectory() as directory:
            launcher = self.launcher(directory)
            marker = str(Path(directory) / "fixture.py")
            result = subprocess.run(
                [sys.executable, str(SMOKE), str(launcher)],
                env={**os.environ, "TEST_HEALTH_HTTP": "503",
                     "TEST_HEALTH_BODY": '{"data":{"status":"ok"}}'},
                capture_output=True, text=True, timeout=45,
            )
            self.assertNotEqual(result.returncode, 0)
            leaked = processes_referencing(marker)
            self.assertEqual(leaked, [], result.stderr)

