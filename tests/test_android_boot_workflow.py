"""Offline checks for the hosted emulator preflight, bounded observations and private artifact."""
import errno
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import mock_open, patch


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/android-field.yml").read_text(encoding="utf-8")


def program(marker):
    lines = WORKFLOW.split(f"<<'{marker}'", 1)[1].splitlines()[1:]
    end = next(index for index, line in enumerate(lines) if line.strip() == marker)
    return textwrap.dedent("\n".join(lines[:end]))


def shell_step(name):
    step = WORKFLOW.split(f"      - name: {name}", 1)[1].split("      - ", 1)[0]
    return textwrap.dedent(step.split("        run: |\n", 1)[1])


class BootWorkflowTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "The hosted emulator uses Linux KVM")
    def test_kvm_creates_and_closes_a_vm_as_the_job_user(self):
        import fcntl
        with patch("builtins.open", mock_open()) as device, patch("fcntl.ioctl", side_effect=[12, 73]) as ioctl, \
                patch("os.close") as close, patch("sys.stdout", new_callable=io.StringIO) as output:
            exec(program("KVM"), {})
        device.assert_called_once_with("/dev/kvm", "rb+", buffering=0)
        self.assertEqual([call.args[1:] for call in ioctl.call_args_list], [(0xAE00,), (0xAE01, 0)])
        close.assert_called_once_with(73)
        self.assertIn("create_vm=ok", output.getvalue())

        for responses in [[11], [12, OSError(errno.EPERM, "excluded detail")]]:
            with self.subTest(responses=responses), patch("builtins.open", mock_open()), \
                    patch.object(fcntl, "ioctl", side_effect=responses), patch("sys.stdout", new_callable=io.StringIO) as output:
                with self.assertRaises(SystemExit) as result:
                    exec(program("KVM"), {})
                self.assertNotEqual(result.exception.code, 0)
                self.assertNotIn("create_vm=ok", output.getvalue())
                self.assertNotIn("excluded detail", output.getvalue())

    def test_observer_reads_only_the_selected_emulator_and_redacts_unknown_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "field-boot").mkdir()
            responses = [
                subprocess.CompletedProcess([], 1, b"", b"device 'emulator-5554' not found: private detail"),
                subprocess.TimeoutExpired([], 2),
                subprocess.CompletedProcess([], 0, b"private-state\n", b""),
                subprocess.CompletedProcess([], 0, b"device\n", b""),
                subprocess.CompletedProcess([], 0, b"0\nprivate-service\nrunning\n", b""),
                subprocess.CompletedProcess([], 0, b"device\n", b""),
                subprocess.CompletedProcess([], 0, b"1\nstopped\nrunning\n", b""),
            ]
            with patch.dict(os.environ, {"RUNNER_TEMP": directory, "ANDROID_HOME": directory}), \
                    patch("subprocess.run", side_effect=responses) as run, patch("time.sleep"):
                exec(program("WATCH"), {})
            rows = (root / "field-boot-adb.live").read_text().splitlines()
            self.assertEqual([row.split("\t")[1:] for row in rows[1:]], [
                ["missing", "-", "-", "-"], ["timeout", "-", "-", "-"], ["unknown", "-", "-", "-"],
                ["device", "0", "unknown", "running"], ["device", "1", "stopped", "running"]])
            for call in run.call_args_list:
                self.assertEqual(call.args[0][:3], [root / "platform-tools/adb", "-s", "emulator-5554"])
                self.assertEqual(call.kwargs["timeout"], 2)
            self.assertTrue((root / "field-boot-finished").exists())

    def test_guest_evidence_contains_only_counts(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"RUNNER_TEMP": directory}):
            log = Path(directory) / "field-guest-boot.raw"
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                exec(program("STAGES"), {})
            self.assertEqual(output.getvalue(), "guest_log_created=0\n")
            log.write_bytes(b"I/Zygote(  125): private guest output\n11-24 00:00:01.120 45 56 I SystemServer: private data\n"
                            b"W/Other(1): guest message with I/BootAnimation(22): private value\n")
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                exec(program("STAGES"), {})
            self.assertEqual(output.getvalue().splitlines(), [
                "guest_log_created=1", "BootAnimation_lines_in_first_MiB=0",
                "Zygote_lines_in_first_MiB=1", "SystemServer_lines_in_first_MiB=1"])

    @unittest.skipUnless(os.name == "posix", "GitHub runs this shell step on Ubuntu")
    def test_failed_boot_selects_only_preboot_evidence(self):
        script = shell_step("Collect private evidence for a failed KVM check or emulator boot")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proof = root / "field-boot"
            proof.mkdir()
            (root / "field-boot-adb.live").write_bytes(b"complete record\npartial record")
            output = root / "outputs"
            env = dict(os.environ, RUNNER_TEMP=directory, GITHUB_OUTPUT=str(output))
            subprocess.run(["bash", "-eu", "-c", script], check=True, env=env)
            self.assertEqual(output.read_text(), "retain=true\n")
            self.assertEqual((proof / "guest-stages.txt").read_text(), "guest_log_created=0\n")
            self.assertEqual((proof / "adb.tsv").read_bytes(), b"complete record\n")
            self.assertTrue((root / "field-boot-stop").exists())
            output.unlink()
            # The pinned action already entered its test script before an application failure.
            subprocess.run(["bash", "-eu", "-c", script], check=True, env=env)
            self.assertFalse(output.exists())

    def test_artifact_cannot_replace_connected_tests_or_publish_raw_output(self):
        steps = ["Verify KVM and prepare", "Exercise the ARM64 APK", ":app:connectedDebugAndroidTest", "adb pull ",
                 "Collect private evidence", "Retain private boot diagnostics", "Verify the Android export with the offline reader",
                 "Retain verified synthetic Android export"]
        self.assertEqual([WORKFLOW.index(step) for step in steps], sorted(WORKFLOW.index(step) for step in steps))
        self.assertIn("reactivecircus/android-emulator-runner@1dcd0090116d15e7c562f8db72807de5e036a4ed", WORKFLOW)
        self.assertIn("api-level: 31\n          target: google_apis\n          arch: x86_64", WORKFLOW)
        self.assertIn("timeout-minutes: 50", WORKFLOW)
        self.assertNotIn("emulator-boot-timeout:", WORKFLOW)
        artifact = WORKFLOW.split("name: Retain private boot diagnostics", 1)[1].split("      - name:", 1)[0]
        self.assertIn("failure() && github.event.repository.private && steps.boot_proof.outputs.retain == 'true'", artifact)
        files = [line.strip() for line in artifact.splitlines() if "runner.temp" in line]
        self.assertEqual(files, ["${{ runner.temp }}/field-boot/" + name for name in ["kvm.txt", "adb.tsv", "guest-stages.txt"]])
        self.assertNotIn("continue-on-error", WORKFLOW)
