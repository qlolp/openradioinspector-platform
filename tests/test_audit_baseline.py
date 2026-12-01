"""Local static audit baseline regression tests."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

AUDIT = Path(__file__).resolve().parents[1] / "tools/audit/code_checks.py"
BASELINE = "baseline.json"


class AuditBaselineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "app").mkdir()
        self.baseline = self.root / BASELINE

    def source(self, source, filename="app/checks.py"):
        (self.root / filename).write_text(source, encoding="utf-8")

    def run_audit(self, *args, target="app", status=0):
        result = subprocess.run(
            [sys.executable, str(AUDIT), target, *args], cwd=self.root,
            capture_output=True, text=True, encoding="utf-8",
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, output)
        return output

    def test_default_and_rule_filter_remain_informational(self):
        self.source("import json\nassert ready\n")
        output = self.run_audit()
        self.assertIn("ASSERT-IN-PROD", output)
        self.assertIn("UNUSED-IMPORT", output)
        output = self.run_audit("--rule", "UNUSED-IMPORT")
        self.assertIn("UNUSED-IMPORT", output)
        self.assertNotIn("ASSERT-IN-PROD", output)

    def test_identity_tracks_movement_replacement_and_multiplicity(self):
        self.source("def probe():\n    assert ready\n")
        self.run_audit("--write-baseline", BASELINE)
        self.source("\n\ndef probe():\n    assert ready\n")
        self.run_audit("--baseline", BASELINE)
        self.source("def probe():\n    assert connected\n")
        self.assertIn("ASSERT-IN-PROD", self.run_audit("--baseline", BASELINE, status=1))
        self.source("def probe():\n    assert ready\n    assert ready\n")
        self.run_audit("--baseline", BASELINE, status=1)
        self.source("def another_probe():\n    assert ready\n")
        self.run_audit("--baseline", BASELINE, status=1)
        self.source("def probe():\n    return ready\n")
        self.run_audit("--baseline", BASELINE)

    def test_replacing_one_silent_handler_with_another_is_new(self):
        source = "def probe():\n    try:\n        read()\n    except Exception:\n        pass\n"
        self.source(source)
        self.run_audit("--write-baseline", BASELINE)
        self.source(source.replace("read()", "write()"))
        self.assertIn("SWALLOW-EXC", self.run_audit("--baseline", BASELINE, status=1))

    def test_replacing_the_resolved_callee_is_new(self):
        for module, old, new, rule in (
            ("os", "system", "popen", "SHELL"),
            ("pickle", "load", "loads", "UNSAFE-PICKLE"),
            ("builtins", "eval", "exec", "DYNAMIC-CODE"),
        ):
            with self.subTest(rule=rule):
                self.source(f"from {module} import {old} as launch\nlaunch(command)\n")
                self.run_audit("--write-baseline", BASELINE)
                self.source(f"from {module} import {new} as launch\nlaunch(command)\n")
                self.assertIn(rule, self.run_audit("--baseline", BASELINE, status=1))

    def test_informational_findings_are_excluded(self):
        self.source("pass\n")
        self.run_audit("--write-baseline", BASELINE)
        self.source("import json\ndef probe():\n" + "    if ready: pass\n" * 160)
        output = self.run_audit("--baseline", BASELINE)
        self.assertIn("COMPLEXITY", output)
        self.assertIn("UNUSED-IMPORT", output)

    def test_invalid_baselines_and_wrong_scope_fail_closed(self):
        self.source("assert ready\n")
        self.run_audit("--baseline", BASELINE, status=2)
        self.run_audit("--write-baseline", BASELINE)
        saved = json.loads(self.baseline.read_text(encoding="utf-8"))
        self.run_audit("--baseline", BASELINE, target="app/checks.py", status=2)
        self.run_audit("--baseline", BASELINE, "--rule", "UNUSED-IMPORT", status=2)
        for payload in ("{", "{}", '{"version":1,"version":1}', json.dumps({**saved, "version": 2})):
            self.baseline.write_text(payload, encoding="utf-8")
            self.run_audit("--baseline", BASELINE, status=2)
        for changed_entry in (
            {**saved["findings"][0], "path": "../app/checks.py"},
            {**saved["findings"][0], "path": "other/checks.py"},
            {**saved["findings"][0], "count": True},
            {**saved["findings"][0], "rule": "SECRET"},
        ):
            self.baseline.write_text(json.dumps({**saved, "findings": [changed_entry]}), encoding="utf-8")
            self.run_audit("--baseline", BASELINE, status=2)
        self.baseline.write_text(json.dumps(saved), encoding="utf-8")
        self.run_audit("--write-baseline", "app/checks.py", status=2)
        self.assertEqual((self.root / "app/checks.py").read_text(encoding="utf-8"), "assert ready\n")
        (self.root / "app/checks.py").unlink()
        self.run_audit("--baseline", BASELINE, status=2)

    def test_syntax_error_fails_the_gate_and_cannot_be_baselined(self):
        self.source("pass\n")
        self.run_audit("--write-baseline", BASELINE)
        self.source("def malformed(:\n")
        self.assertIn("SYNTAX", self.run_audit("--baseline", BASELINE, status=1))
        self.run_audit("--write-baseline", BASELINE, status=1)

    def test_secret_values_do_not_enter_output_or_baseline(self):
        self.source('TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"\n')
        self.run_audit("--write-baseline", BASELINE)
        original_baseline = self.baseline.read_bytes()
        fake_secret = "synthetic-token-value-123"
        self.source(f'TOKEN = "{fake_secret}"\npayload = {{"token": "{fake_secret}", "password": "{fake_secret}"}}\n')
        for args, status in (((), 0), (("--baseline", BASELINE), 1), (("--write-baseline", BASELINE), 1)):
            output = self.run_audit(*args, status=status)
            self.assertEqual(sum(line.startswith("SECRET ") for line in output.splitlines()), 3)
            self.assertNotIn(fake_secret, output)
        self.assertEqual(self.baseline.read_bytes(), original_baseline)


if __name__ == "__main__":
    unittest.main()
