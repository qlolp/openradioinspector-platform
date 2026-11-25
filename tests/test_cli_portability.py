"""CLI resource lifetime and redirected UTF-8 output contracts."""

import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from radioinspector.cli import main
from radioinspector.panorama import PanoramaStore


class CliPortabilityTests(unittest.TestCase):
    def test_package_still_exports_original_measurement_types_and_submodules(self):
        from importlib import import_module

        import radioinspector
        from radioinspector import PanoramaStore as public_store, field_strength_rms_v2
        from radioinspector.measurements import field_strength_rms_v2 as implementation

        self.assertIs(public_store, PanoramaStore)
        self.assertIs(field_strength_rms_v2, implementation)
        self.assertEqual(radioinspector.contracts.__name__, "radioinspector.contracts")
        self.assertEqual(radioinspector.units.__name__, "radioinspector.units")
        for name in radioinspector.__all__:
            with self.subTest(name=name):
                self.assertIn(name, dir(radioinspector))
                exported = getattr(radioinspector, name)
                if name != "__version__":
                    self.assertIs(exported, getattr(import_module(exported.__module__), name))

    def test_help_and_version_start_without_loading_measurement_backends(self):
        root = Path(__file__).resolve().parents[1]
        for arguments in (["--help"], ["scan", "--help"], ["--version"]):
            with self.subTest(arguments=arguments):
                result = subprocess.run(
                    [sys.executable, "-B", "-X", "importtime", "-m", "radioinspector", *arguments],
                    cwd=root, capture_output=True, encoding="utf-8", errors="replace", check=True,
                )
                modules = {line.rsplit("|", 1)[-1].strip() for line in result.stderr.splitlines()
                           if line.startswith("import time:")}
                self.assertIn("radioinspector.cli", modules)
                self.assertFalse({"numpy", "radioinspector.devices.registry", "radioinspector.docx_report"} & modules)
                self.assertIn("radio-inspector", result.stdout)

    def test_devices_output_is_utf8_on_legacy_redirected_stream(self):
        output = io.BytesIO()
        stream = io.TextIOWrapper(output, encoding="cp1252")
        with patch("sys.stdout", stream):
            self.assertEqual(main(["devices"]), 0)
        stream.flush()
        self.assertIn("транспорт", output.getvalue().decode("utf-8"))

    def test_demo_closes_database_after_success_and_failure(self):
        close = PanoramaStore.close
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                closed = []

                def record_close(store):
                    closed.append(store.path)
                    close(store)

                with patch.object(PanoramaStore, "close", record_close), patch("sys.stdout", io.StringIO()):
                    if fail:
                        with patch("radioinspector.cli._synthetic_panorama", side_effect=RuntimeError("injected")):
                            with self.assertRaisesRegex(RuntimeError, "injected"):
                                main(["demo", "--output", directory, "--cycles", "1"])
                    else:
                        self.assertEqual(main(["demo", "--output", directory, "--cycles", "1"]), 0)
                self.assertEqual(len(closed), 1)
                self.assertEqual(Path(closed[0]).parent, Path(directory))
