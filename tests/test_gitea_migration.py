import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.release import gitea_migration as migration


class GiteaMigrationTests(unittest.TestCase):
    def test_api_paginates_with_the_installed_gh(self):
        pages = [list(range(100)), [100]]
        with patch("subprocess.check_output", side_effect=[json.dumps(p).encode() for p in pages]) as run:
            self.assertEqual(migration.api("pulls?state=all", True), list(range(101)))
        self.assertTrue(run.call_args_list[0].args[0][-1].endswith("&per_page=100&page=1"))
        self.assertTrue(run.call_args_list[1].args[0][-1].endswith("&per_page=100&page=2"))

    def test_target_requires_matching_default_branch_and_hides_credentials(self):
        advertised = "ref: refs/heads/release\tHEAD\n" + "b" * 40 + "\trefs/heads/main\n"
        with patch("subprocess.check_output", return_value=advertised) as invoke:
            with self.assertRaisesRegex(ValueError, "default branch"):
                migration.target_refs("https://gitea.example/team/project.git", "main")
            self.assertEqual(invoke.call_count, 1)
            with self.assertRaisesRegex(ValueError, "credentials"):
                migration.target_refs("https://secret@gitea.example/team/project.git", "main")
            self.assertEqual(invoke.call_count, 1)

    def test_fresh_restore_checks_annotated_tag_branches_and_review_head(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot = root / "source", root / "snapshot"
            snapshot.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
            def git(*args):
                return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty", "-m", "test")
            git("branch", "topic")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "tag", "-a", "v1", "-m", "sample")
            head = git("rev-parse", "HEAD")
            refs = migration.local_refs(source)
            git("bundle", "create", str(snapshot / "source.bundle"), "--branches", "--tags")
            reviews = {"pull_requests": [{"number": 1, "state": "open", "draft": True, "head": {"sha": head, "ref": "topic",
                                "repo": {"full_name": migration.SOURCE}}, "base": {"ref": "main", "sha": head}}],
                       "issues": [], "releases": []}
            (snapshot / "reviews.json").write_text(json.dumps(reviews))
            manifest = migration.make_manifest(snapshot, "main", refs)
            (snapshot / "manifest.json").write_text(json.dumps(manifest))
            result = migration.verify(snapshot)
            self.assertEqual((result["branches"], result["tags"], result["open_prs"]), (2, 1, 1))
            with self.assertRaisesRegex(ValueError, "ref"):
                migration.verify(snapshot, expected_refs={k:v for k,v in refs.items() if k!="refs/heads/topic"})
            reviews["pull_requests"][0]["head"]["ref"] = "missing"
            (snapshot / "reviews.json").write_text(json.dumps(reviews))
            manifest = migration.make_manifest(snapshot, "main", refs)
            (snapshot / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "PR #1"):
                migration.verify(snapshot)
            reviews["pull_requests"][0]["head"]["ref"] = "topic"
            reviews["pull_requests"][0]["head"]["sha"] = "a" * 40
            (snapshot / "reviews.json").write_text(json.dumps(reviews))
            with self.assertRaisesRegex(ValueError, "checksum"):
                migration.verify(snapshot)
            manifest["sha256"]["reviews.json"] = hashlib.sha256((snapshot / "reviews.json").read_bytes()).hexdigest()
            (snapshot / "manifest.json").write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "PR #1"):
                migration.verify(snapshot)
