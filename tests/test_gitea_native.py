import json
import os
import platform
from pathlib import Path
from tempfile import TemporaryDirectory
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
