"""Regression tests for the mandatory promotion provenance gate."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools.release import publish_release as publish


REV = "a" * 40


class GitProvenanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ori-promote-provenance-")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)

        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

        self.git = git
        git("init", "-q", "-b", "main")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        self.commit("clean base")

    def commit(self, message, content="clean"):
        (self.repo / "sample.txt").write_text(content, encoding="utf-8")
        self.git("add", "sample.txt")
        self.git("commit", "--allow-empty", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def test_clean_release_tree_and_history_pass(self):
        revision = self.commit("clean tip")
        publish.ensure_promote_provenance(self.repo, revision, blocked=set())

    def test_blocked_blob_in_release_tree_is_rejected(self):
        revision = self.commit("blocked tip", "denylisted fixture")
        blocked = {self.git("rev-parse", "HEAD:sample.txt")}
        with self.assertRaisesRegex(ValueError, "promote blocked"):
            publish.ensure_promote_provenance(self.repo, revision, blocked=blocked)

    def test_blocked_blob_only_in_reachable_history_is_rejected(self):
        blocked_revision = self.commit("blocked ancestor", "denylisted fixture")
        blocked = {self.git("rev-parse", f"{blocked_revision}:sample.txt")}
        revision = self.commit("clean tip")
        with self.assertRaisesRegex(ValueError, "promote blocked"):
            publish.ensure_promote_provenance(self.repo, revision, blocked=blocked)

    def test_unrelated_ref_does_not_expand_release_history_scope(self):
        clean_revision = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "unreleased")
        self.commit("blocked only on another ref", "denylisted fixture")
        blocked = {self.git("rev-parse", "HEAD:sample.txt")}
        self.git("checkout", "-q", "main")
        publish.ensure_promote_provenance(self.repo, clean_revision, blocked=blocked)

    def test_invalid_revision_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "full release revision"):
            publish.ensure_promote_provenance(self.repo, "not-a-revision", blocked=set())
        with self.assertRaisesRegex(ValueError, "could not be completed"):
            publish.ensure_promote_provenance(self.repo, "f" * 40, blocked=set())


class RegistryAndPromotionBoundaryTests(unittest.TestCase):
    def test_missing_or_malformed_registry_fails_before_scanning(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            missing = root / "missing.txt"
            with self.assertRaisesRegex(ValueError, "unavailable"):
                publish.blocked_blob_ids([missing])
            malformed = root / "malformed.txt"
            malformed.write_text("not-a-git-blob-id\n", encoding="ascii")
            with self.assertRaisesRegex(ValueError, "invalid provenance registry entry"):
                publish.blocked_blob_ids([malformed])
            with patch.object(publish, "blocked_blob_ids", side_effect=ValueError("registry failed")), \
                    patch.object(publish, "violations") as scan:
                with self.assertRaisesRegex(ValueError, "registry failed"):
                    publish.ensure_promote_provenance(root, REV)
                scan.assert_not_called()

    def test_gate_precedes_output_tags_drafts_and_uploads(self):
        repo = Mock(revision=REV)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(publish, "ensure_promote_provenance", side_effect=ValueError("blocked")):
                with self.assertRaisesRegex(ValueError, "blocked"):
                    publish.promote(repo, "stable", {"macos": 1, "windows": 1, "pi": 1}, 42, None, root)
            self.assertFalse((root / "publish").exists())
            repo.published.assert_not_called()
            repo.publish.assert_not_called()
            repo.api.assert_not_called()

    def test_every_retry_repeats_the_gate(self):
        repo = Mock(revision=REV)
        repo.published.side_effect = RuntimeError("stop after provenance")
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            with patch.object(publish, "ensure_promote_provenance") as gate:
                for attempt in range(2):
                    root = base / str(attempt)
                    root.mkdir()
                    with self.assertRaisesRegex(RuntimeError, "stop after provenance"):
                        publish.promote(repo, "stable", {"macos": 1, "windows": 1, "pi": 1}, 42, None, root)
                self.assertEqual(gate.call_count, 2)
                self.assertEqual(repo.published.call_count, 2)


if __name__ == "__main__":
    unittest.main()
