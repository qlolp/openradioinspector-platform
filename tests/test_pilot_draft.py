"""Exercise retained package admission and the draft-only publisher."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.release import pilot_draft as draft, pilot_packages
from tests.test_gitea_pilot_release import _FakeGiteaState, _start_fake_gitea, TOKEN


class PilotDraftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = json.loads(draft.INVENTORY.read_text(encoding="utf-8"))
        self.rev = self.data["source_sha"]
        self.local = self.root / "reviewed.json"
        inventory = patch.object(draft, "INVENTORY", self.local)
        inventory.start()
        self.addCleanup(inventory.stop)

    def stage(self, platform):
        candidate = self.data["targets"][platform]
        files = []
        for entry in candidate["files"]:
            path = self.root / entry["name"]
            path.write_bytes(b"test package")
            files.append(path)
        folder = self.root / "pilot-packages" / self.rev / platform
        manifest = pilot_packages.stage(files, folder, self.rev, platform)
        candidate["files"] = manifest["files"]
        self.local.write_text(json.dumps(self.data))
        return folder

    def test_missing_gitea_site_stops_publication(self):
        self.stage("android")
        with patch.dict("os.environ", {"ORI_GITEA_SERVER": "", "ORI_GITEA_SITE": ""}, clear=False):
            with patch.object(draft, "SERVER", ""):
                with self.assertRaisesRegex(Exception, "ORI_GITEA_SERVER or ORI_GITEA_SITE"):
                    draft.create_draft(self.root, self.rev, "android", TOKEN)

    def test_refuse_other_revision_extra_metadata_and_replaced_bytes(self):
        folder = self.stage("android")
        with self.assertRaisesRegex(ValueError, "Unreviewed"):
            draft.create_draft(self.root, "0" * 40, "android", TOKEN)
        manifest = folder / "pilot.json"
        original = json.loads(manifest.read_text())
        manifest.write_text(json.dumps(dict(original, extra="unexpected")))
        with self.assertRaisesRegex(ValueError, "metadata"):
            draft.create_draft(self.root, self.rev, "android", TOKEN)
        entry = original["files"][0]
        path = folder / entry["name"]
        path.write_bytes(b"fake package")
        entry["sha256"] = pilot_packages.digest(path)
        manifest.write_text(json.dumps(original))
        with self.assertRaisesRegex(ValueError, "reviewed Gitea build"):
            draft.create_draft(self.root, self.rev, "android", TOKEN)

    @patch.object(draft.release, "GiteaClient")
    def test_existing_tag_blocks_creation(self, client):
        self.stage("ios")
        client.return_value.request_json.return_value = {"name": "existing"}
        with patch.object(draft, "SERVER", "https://gitea.example.test/git"):
            with self.assertRaisesRegex(ValueError, "Existing tag"):
                draft.create_draft(self.root, self.rev, "ios", TOKEN)

    def test_all_six_drafts_round_trip(self):
        from tests.test_gitea_pilot_release import REV
        self.rev = self.data["source_sha"] = REV
        state = _FakeGiteaState()
        server, url = _start_fake_gitea(state)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = draft.release.GiteaClient
        def local_client(*args, **kwargs):
            kwargs["allow_loopback_http"] = True
            return client(*args, **kwargs)
        with patch.object(draft, "SERVER", url), patch.object(draft.release, "GiteaClient", local_client):
            for platform in pilot_packages.PLATFORMS:
                with self.subTest(platform=platform):
                    self.stage(platform)
                    result = draft.create_draft(self.root, self.rev, platform, TOKEN)
                    self.assertTrue(result["draft"])
                    self.assertTrue(result["prerelease"])
                    self.assertEqual(result["tag"], self.data["targets"][platform]["tag"])
        self.assertEqual(len(state.releases), 6)
