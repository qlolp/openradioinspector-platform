import json
import os
import platform
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.ci import gitea_native


class GiteaNativeTests(unittest.TestCase):
    def test_release_summary_explains_empty_failure_list_without_exporting_private_details(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(gitea_native.release_diagnostics(root), {"summary_available": False})
            run = root / "run-one"
            run.mkdir()
            (run / "summary.json").write_text(json.dumps({"error":
                "ReleaseCheckError: python-node-tk: command left an active owned descendant; private details"}))
            (run / "python-results.json").write_text(json.dumps({"tests_run": 50, "successful": True,
                "unexpected_skips": [["tests.test_x.C.test_y", "private reason"], ["private/path", "why"]]}))
            (run / "python-node-tk.windows-job.json").write_text(json.dumps({"members": [
                {"membership": "confirmed", "wait": "not_signaled", "image": r"C:\private\git.exe"},
                {"membership": "confirmed", "wait": "signaled", "image": r"C:\private\python.exe"},
                {"membership": "confirmed", "wait": "not_signaled", "image": r"C:\private\confidential.exe"}]}))
            self.assertEqual(gitea_native.release_diagnostics(root), {"summary_available": True, "active_job_images": ["git.exe", "other"],
                "exception": "ReleaseCheckError", "phase": "python-node-tk", "reason": "active_owned_descendant",
                "tests_run": 50, "suite_successful": True, "unexpected_skips": ["tests.test_x.C.test_y"]})

    def test_diagnostic_receipt_keeps_only_test_names(self):
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "suite.log"
            log.write_text("FAIL: test_a (tests.test_case.Case) (private parameter)\n"
                           "ERROR: test_b (tests.test_case.Case.test_b)\n"
                           "ValueError: private details\n", encoding="utf-8")
            self.assertEqual(gitea_native.failing_test_ids([log]),
                             ["tests.test_case.Case.test_a", "tests.test_case.Case.test_b"])

    def test_native_platform_must_match_the_queue_label(self):
        with patch.object(platform, "system", return_value="Linux"), patch.object(platform, "machine", return_value="aarch64"):
            gitea_native.require_host("linux-arm64")
            for lane in ("linux-x64", "windows-x64", "macos-arm64"):
                with self.assertRaisesRegex(ValueError, "runner"):
                    gitea_native.require_host(lane)

    def test_linux_windows_and_xcode_keep_their_normal_checks(self):
        dest = Path("reports")
        suites = {lane: gitea_native.commands(lane, dest) for lane in gitea_native.HOSTS}
        self.assertEqual(suites["linux-arm64"][0][0:2], ["xvfb-run", "-a"])
        self.assertIn("tests.test_windows_audio_stream.AudioCancellationTests", suites["windows-x64"][0])
        self.assertFalse(any("macos/ci/select-xcode.sh" in cmd for cmd in suites["macos-arm64"]))
        self.assertTrue(any("--swift" in cmd and "macos/ci/native_ci.py" in cmd for cmd in suites["macos-arm64"]))
        for lane, commands in suites.items():
            with self.subTest(lane=lane):
                self.assertTrue(any("tests.run_release_checks" in cmd for cmd in commands))
                self.assertIn("tests.modernization_baseline", commands[-1])

    def test_macos_gate_gets_process_local_sdk_and_swift(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            swift = "/Applications/Xcode_27.2.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift"
            calls = ["Xcode 27.2\nBuild version 123", "Apple Swift version 6.4.2 (build)", swift,
                     '{"SDKROOT":"/sdk","CC":"/clang","CXX":"/clang++"}']
            with patch("subprocess.check_output", side_effect=calls) as check:
                env = gitea_native.macos_environment(folder, folder, {"PATH":"/usr/bin"})
            self.assertEqual(env["SDKROOT"], "/sdk")
            self.assertEqual(env["CC"], "/clang")
            self.assertEqual(env["CXX"], "/clang++")
            self.assertEqual(Path(env["DEVELOPER_DIR"]).parts[-3:], ("Xcode_27.2.app", "Contents", "Developer"))
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(Path(swift).parent))
            self.assertEqual(check.call_count, 4)

    def test_driver_revision_is_distinct_from_the_pr_event(self):
        workflow = (Path(__file__).resolve().parents[1] / ".gitea/workflows/native-pilot.yaml").read_text()
        self.assertIn("CONTROL: ${{ github.workflow_sha }}", workflow)
        self.assertIn("ORI_PILOT_WORKFLOW_SHA", workflow)
        self.assertIn("github.event.pull_request.head.sha", workflow)

    def test_mismatched_source_or_reused_output_cannot_generate_passing_receipt(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(gitea_native, "require_host"), patch.object(gitea_native, "checkout_revision", return_value="a" * 40):
                with self.assertRaisesRegex(ValueError, "revision"):
                    gitea_native.run("linux-x64", root, "b"*40, root/"out")
                (root/"out").mkdir()
                with self.assertRaises(FileExistsError):
                    gitea_native.run("linux-x64", root, "a"*40, root/"out")

    def test_release_checks_use_the_pilot_command_timeout(self):
        dest = Path("reports")
        for lane in gitea_native.HOSTS:
            with self.subTest(lane=lane):
                for command in gitea_native.commands(lane, dest):
                    if "tests.run_release_checks" in command:
                        self.assertEqual(command[command.index("--command-timeout") + 1], "2400")
                        break
                else:
                    self.fail("run_release_checks is missing --command-timeout")

    def test_baseline_accepts_archive_schema_and_rejects_wrong_counts(self):
        base = {
            "raw_preserved": True,
            "workload": {"synthetic": True, "sweeps": 128, "bins": 290, "archive_schema": 6},
            "sources": {"offered": 128, "persisted": 128, "verified": 128},
        }
        self.assertEqual(gitea_native.verify_baseline(base), base["sources"])
        bad = {**base, "workload": {**base["workload"], "sweeps": 64}}
        with self.assertRaisesRegex(ValueError, "baseline"):
            gitea_native.verify_baseline(bad)
        missing = {**base, "workload": {"synthetic": True, "sweeps": 128, "bins": 290}}
        missing["sources"] = {"offered": 128, "persisted": 127, "verified": 128}
        with self.assertRaisesRegex(ValueError, "baseline"):
            gitea_native.verify_baseline(missing)
        unpreserved = {**base, "raw_preserved": False}
        with self.assertRaisesRegex(ValueError, "baseline"):
            gitea_native.verify_baseline(unpreserved)


class DocsOnlyFastPathTests(unittest.TestCase):
    def test_selection_requires_nonempty_markdown_outside_the_shipped_guide(self):
        self.assertTrue(gitea_native.docs_only_changes(["docs/roadmap.md", "README.md"]))
        for paths in ([], ["docs/roadmap.md", "crates/ori-core/src/main.rs"],
                      ["docs/operator-guide/index.md"], ["docs/operator-guide/images/x.png"],
                      ["docs/field/privacy.md"], ["docs/field/support.md"],
                      ["/absolute.md"], ["docs/../escape.md"], ["CHANGELOG.MD"]):
            with self.subTest(paths=paths):
                self.assertFalse(gitea_native.docs_only_changes(paths))

    def test_changed_files_reader_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "changed.z"
            self.assertIsNone(gitea_native.read_changed_files(path))
            path.write_bytes(b"")
            self.assertIsNone(gitea_native.read_changed_files(path))
            path.write_bytes(b"docs/a.md")
            self.assertIsNone(gitea_native.read_changed_files(path))
            path.write_bytes(b"docs/a.md\0README.md\0")
            self.assertEqual(gitea_native.read_changed_files(path), ["docs/a.md", "README.md"])

    def _run_with_fake_commands(self, root, changed_files, executed, environments=None, lane="linux-x64"):
        baseline = {"raw_preserved": True,
                    "workload": {"synthetic": True, "sweeps": 128, "bins": 290},
                    "sources": {"offered": 128, "persisted": 128, "verified": 128}}
        reports = root / "out"

        def fake_run(command, **kwargs):
            executed.append(list(command))
            if environments is not None:
                environments.append(kwargs.get("env"))
            if "tests.modernization_baseline" in command:
                destination = reports / "baseline"
                destination.mkdir(parents=True, exist_ok=True)
                (destination / "baseline.json").write_text(json.dumps(baseline))
            return SimpleNamespace(returncode=0)

        with patch.object(gitea_native, "require_host"), \
                patch.object(gitea_native, "checkout_revision", return_value="a" * 40), \
                patch.object(gitea_native.subprocess, "run", side_effect=fake_run), \
                patch.object(gitea_native.subprocess, "check_output", return_value="v26.13.0\n"), \
                patch.object(gitea_native.sys, "version_info", (3, 12, 0, "final", 0)):
            gitea_native.run(lane, root, "a" * 40, reports, changed_files)
        return json.loads((reports / "receipt.json").read_text())

    def test_docs_only_pr_runs_the_baseline_gate_and_records_step_timings(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            changed = root / "changed.z"
            changed.write_bytes(b"docs/roadmap.md\0")
            executed = []
            receipt = self._run_with_fake_commands(root, changed, executed)
            self.assertEqual(len(executed), 1)
            self.assertIn("tests.modernization_baseline", executed[0])
            self.assertTrue(receipt["passed"])
            self.assertEqual(receipt["profile"], "docs-only")
            self.assertEqual(receipt["completed_steps"], 1)
            self.assertEqual([entry["step"] for entry in receipt["step_timings"]], [1])
            self.assertTrue(all(entry["elapsed_seconds"] >= 0 for entry in receipt["step_timings"]))

    def test_missing_mixed_or_unreadable_changes_keep_the_full_suite(self):
        for content in (None, b"docs/roadmap.md\0crates/ori-core/src/main.rs\0",
                        b"docs/operator-guide/index.md\0", b""):
            with self.subTest(content=content), TemporaryDirectory() as tmp:
                root = Path(tmp)
                changed = root / "changed.z"
                if content is not None:
                    changed.write_bytes(content)
                executed = []
                receipt = self._run_with_fake_commands(root, changed, executed)
                self.assertEqual(receipt["profile"], "full")
                self.assertTrue(receipt["passed"])
                self.assertEqual(len(executed), 2)
                self.assertEqual([entry["step"] for entry in receipt["step_timings"]], [1, 2])

    def test_lane_jobs_and_per_lane_cache_root_reach_the_release_environment(self):
        for lane, expected in (("linux-arm64", "2"), ("linux-x64", "8")):
            with self.subTest(lane=lane), TemporaryDirectory() as tmp:
                root = Path(tmp)
                cache = root / "cache"
                changed = root / "changed.z"
                changed.write_bytes(b"docs/roadmap.md\0")
                executed, environments = [], []
                with patch.dict(os.environ, {"ORI_PILOT_CACHE_ROOT": str(cache)}), \
                        patch.object(gitea_native.os, "cpu_count", return_value=16):
                    # The pilot suite inherits ORI_CI_JOBS from the driver; the
                    # lane default must be asserted without that inherited value.
                    os.environ.pop("ORI_CI_JOBS", None)
                    receipt = self._run_with_fake_commands(root, changed, executed, environments, lane)
                self.assertEqual(receipt["jobs"], expected)
                self.assertEqual(environments[0]["ORI_CI_JOBS"], expected)
                self.assertEqual(environments[0]["ORI_PILOT_CACHE_ROOT"], str(cache / lane))

    def test_explicit_jobs_override_wins_over_the_lane_default(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            changed = root / "changed.z"
            changed.write_bytes(b"docs/roadmap.md\0")
            with patch.dict(os.environ, {"ORI_CI_JOBS": "3"}):
                receipt = self._run_with_fake_commands(root, changed, [])
            self.assertEqual(receipt["jobs"], "3")

    def test_workflow_adds_concurrency_schedule_and_pr_change_list(self):
        workflow = (Path(__file__).resolve().parents[1] / ".gitea/workflows/native-pilot.yaml").read_text()
        self.assertIn("cancel-in-progress: true", workflow)
        self.assertIn("schedule:", workflow)
        self.assertIn("github.event.pull_request.head.sha || github.event.inputs.source_sha || github.sha", workflow)
        self.assertIn("github.event.pull_request.base.sha", workflow)
        self.assertIn('diff --name-only -z "$BASE" "$SOURCE"', workflow)
        self.assertIn('--changed-files "$work/changed-files.z"', workflow)
