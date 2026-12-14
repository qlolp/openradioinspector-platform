"""Launch contract: use synthetic build folders only, never a receiver or browser."""
from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.release import stand_run as launch


class StandRun(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        root = self.base / "repo"
        (root / ".git").mkdir(parents=True)
        for file in ["radioinspector/web/modern/index.html", "clients/web/node_modules/playwright/index.mjs"]:
            asset = root / file
            asset.parent.mkdir(parents=True)
            asset.write_text("test", encoding="utf8")
        self.binary = root / "candidate"
        self.binary.write_bytes(b"synthetic")
        self.binary.chmod(0o700)
        self.args = Namespace(candidate=self.binary, output=self.base / "reports", mode="pair",
                              series="test-261213", revision="1" * 40)
        self.calls = []
        self.code = 0
        self.change = False
        for p in (patch.object(launch, "ROOT", root),
                  patch.object(launch, "revision", return_value=self.args.revision),
                  patch.object(launch, "host", return_value="windows-x64"),
                  patch.object(launch.platform, "platform", return_value="Windows-11-AMD64"),
                  patch.object(launch.platform, "machine", return_value="AMD64"),
                  patch.dict(launch.os.environ, {"ORI_BROWSER_EXECUTABLE": ""}),
                  patch.object(launch.subprocess, "run", side_effect=self.fake)):
            p.start()
            self.addCleanup(p.stop)

    def fake(self, cmd, **kwargs):
        if "--check" in cmd:
            return subprocess.CompletedProcess(cmd, 0)
        self.calls.append(cmd)
        output = Path(cmd[cmd.index("--output-dir") + 1])
        output.mkdir()
        data = dict(run_status="diagnostic_passed" if "--diagnostic-only" in cmd else "passed",
                    candidate_sha256=launch.digest(self.binary), actual_30_minute_run_observed=True,
                    restore={"status": "passed"}, phase_latency={"status": "measured"})
        (output / "report.json").write_text(json.dumps(data), encoding="utf8")
        if self.change:
            self.binary.write_bytes(b"different")
        return subprocess.CompletedProcess(cmd, self.code)

    def execute(self):
        with redirect_stdout(io.StringIO()):
            return launch.run(self.args)

    def test_pair_keeps_two_private_receipts_and_distinct_source_ids(self):
        self.assertEqual(self.execute(), 0)
        self.assertEqual(len(self.calls), 2)
        for n, cmd in enumerate(self.calls, 1):
            self.assertNotIn("--smoke-seconds", cmd)
            self.assertNotIn("--diagnostic-only", cmd)
            row = json.loads((self.args.output / str(n) / "reference-build.json").read_bytes())
            self.assertTrue(row["full_requested"])
            self.assertFalse(row["hardware_tested"])
            self.assertEqual(row["run_id"], f"test-261213-windows-x64-{n}")
            self.assertEqual(row["run_id"], cmd[cmd.index("--run-id") + 1])
            self.assertEqual(row["attempt"], n)
            self.assertEqual(row["candidate_sha256"], launch.digest(self.binary))
        with self.assertRaises(FileExistsError):
            self.execute()

    def test_failure_stops_pair_and_retains_first_attempt(self):
        self.code = 1
        self.assertEqual(self.execute(), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue((self.args.output / "1/reference-build.json").is_file())

    def render_failure(self, *, joined=True, elapsed=1800, errors=None):
        self.args.repeat_on_render_failure = True
        fake = self.fake

        def first_failed(cmd, **kwargs):
            completed = fake(cmd, **kwargs)
            if "--check" in cmd or len(self.calls) != 1:
                return completed
            root = self.args.output / "1/reference"
            path = root / "report.json"
            report = json.loads(path.read_bytes())
            report.update(run_status="failed", producer_status=1, errors=[], full_30_minute_reference=True,
                          actual_30_minute_run_observed=False, background={"status": "passed"},
                          restore={"status": "passed", "joined": joined},
                          owned_nodes=[dict(joined=True, graceful=True, exit_code=0)])
            path.write_text(json.dumps(report))
            (root / "producer").mkdir()
            checks = {k: dict(status="passed") for k in ("complete_delivery", "archive_integrity", "offered_accounting")}
            checks["render_latency"] = dict(status="failed")
            data = dict(errors=errors or [], checks=checks, observer_completed=True,
                        production=dict(production_elapsed_seconds=elapsed))
            (root / "producer/report.json").write_text(json.dumps(data))
            return subprocess.CompletedProcess(cmd, 1)

        with patch.object(launch.subprocess, "run", side_effect=first_failed):
            self.assertEqual(self.execute(), 1)

    def test_repeat_never_turns_failed_first_attempt_into_success(self):
        self.render_failure()
        self.assertEqual(len(self.calls), 2)
        codes = [json.loads((self.args.output / str(n) / "reference-build.json").read_bytes())["exit_code"]
                 for n in (1, 2)]
        self.assertEqual(codes, [1, 0])

    def test_repeat_rejects_unfinished_or_errored_run(self):
        for i, options in enumerate([dict(joined=False), dict(elapsed=1799), dict(errors=["bad"])]):
            self.calls.clear()
            self.args.output = self.base / ("negative-" + str(i))
            self.render_failure(**options)
            self.assertEqual(len(self.calls), 1)

    def test_diagnostic_cannot_claim_full_trial(self):
        for mode, flag in [("startup", "--diagnostic-only"), ("smoke", "--smoke-seconds")]:
            self.args.mode = mode
            self.args.output = self.base / mode
            self.assertEqual(self.execute(), 0)
            self.assertIn(flag, self.calls[-1])
            row = json.loads((self.args.output / "1/reference-build.json").read_bytes())
            self.assertFalse(row["full_requested"])
            self.assertFalse((self.args.output / "2").exists())

    def test_build_change_stops_before_second_attempt(self):
        self.change = True
        with self.assertRaisesRegex(ValueError, "build changed"):
            self.execute()
        self.assertEqual(len(self.calls), 1)

        row = json.loads((self.args.output / "1/reference-build.json").read_bytes())
        self.assertEqual((row["child_exit_code"], row["exit_code"]), (0, 1))

    def test_browser_change_after_second_run_is_not_certified(self):
        browser = self.base / "browser"
        browser.write_bytes(b"unchanged")
        fake = self.fake

        def change_after_second(cmd, **kwargs):
            completed = fake(cmd, **kwargs)
            if len(self.calls) == 2:
                browser.write_bytes(b"changed")
            return completed

        with patch.dict(launch.os.environ, {"ORI_BROWSER_EXECUTABLE": str(browser)}), \
                patch.object(launch.subprocess, "run", side_effect=change_after_second):
            with self.assertRaisesRegex(ValueError, "Browser changed"):
                self.execute()
        codes = [json.loads((self.args.output / str(n) / "reference-build.json").read_bytes())["exit_code"]
                 for n in (1, 2)]
        self.assertEqual(codes, [0, 1])

    def test_wrong_revision_or_unsafe_location(self):
        self.args.revision = "2" * 40
        with self.assertRaisesRegex(ValueError, "revision mismatch"):
            self.execute()
        self.args.output = self.binary.parent / "out"
        with self.assertRaisesRegex(ValueError, "outside"):
            self.execute()
        self.assertEqual(self.calls, [])
