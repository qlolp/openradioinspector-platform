import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.field import storefront_pages


class PublicGit:
    """A public repository with independent history and an ordinary review branch."""
    def __init__(self):
        self.base = "1" * 40
        self.parent_tree = "2" * 40
        self.tip = None
        self.pull = None
        self.same = False
        self.commits = []
        self.tree_entries = []
        self.private_sha = "a" * 40

    def __call__(self, path, *, data=None, optional=False):
        if path == "branches/main":
            return {"protected": True, "commit": {"sha": self.base}}
        if path.startswith("git/matching-refs/heads/field-pages-"):
            return [{"ref": "refs/heads/field-pages-" + self.private_sha, "object": {"sha": self.tip}}] if self.tip else []
        if path == "git/commits/" + self.base:
            return {"tree": {"sha": self.parent_tree}}
        if self.tip and path == "git/commits/" + self.tip:
            return {"tree": {"sha": self.tip_tree}, "parents": [{"sha": self.base}]}
        if path == "git/trees":
            self.tree_entries = data["tree"]
            self.assert_no_git_history(data)
            return {"sha": self.parent_tree if self.same else hashlib.sha1(repr(data).encode()).hexdigest()}
        if path == "git/commits":
            self.commits.append(data)
            self.tip_tree = data["tree"]
            return {"sha": "3" * 40}
        if path == "git/refs":
            self.tip = data["sha"]
            return {}
        if path.startswith("compare/"):
            return {"merge_base_commit": {"sha": self.base}}
        if path.startswith("pulls?"):
            return [self.pull] if self.pull else []
        if path == "pulls" and data:
            self.pull = {"state": "open", "html_url": "https://github.com/qlolp/openradioinspector-releases/pull/1",
                         "head": {"sha": self.tip, "repo": {"full_name": "qlolp/openradioinspector-releases"}},
                         "base": {"ref": "main"}}
            return self.pull
        raise AssertionError(path)

    def assert_no_git_history(self, tree):
        assert tree["base_tree"] == self.parent_tree
        assert self.private_sha not in repr(tree)


class FieldStorefrontTests(unittest.TestCase):
    def site(self, root):
        for path in ("index.html", "field/privacy/index.html", "field/support/index.html"):
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("<p>Approved public copy</p>")

    def test_only_three_reviewed_files_enter_one_public_commit_one_pr_on_retry(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp)
            self.site(site)
            git = PublicGit()
            first = storefront_pages.propose(git, site, git.private_sha)
            again = storefront_pages.propose(git, site, git.private_sha)
            self.assertEqual(first, again)
            self.assertEqual(git.commits[0]["parents"], [git.base])
            self.assertEqual(len(git.commits), 1)
            self.assertEqual({c["path"] for c in git.tree_entries}, {"docs/index.html",
                "docs/field/privacy/index.html", "docs/field/support/index.html"})
            git.tip_tree = "4" * 40
            with self.assertRaises(ValueError):
                storefront_pages.propose(git, site, git.private_sha)

    def test_closed_review_with_different_live_pages_is_not_reopened(self):
        with TemporaryDirectory() as tmp:
            git = PublicGit()
            self.site(Path(tmp))
            storefront_pages.propose(git, Path(tmp), git.private_sha)
            git.pull["state"] = "closed"
            with self.assertRaises(ValueError):
                storefront_pages.propose(git, Path(tmp), git.private_sha)

    def test_already_deployed_content_creates_no_branch(self):
        with TemporaryDirectory() as tmp:
            git = PublicGit()
            git.same = True
            self.site(Path(tmp))
            self.assertIsNone(storefront_pages.propose(git, Path(tmp), git.private_sha))
            self.assertIsNone(git.tip)

    def test_extra_files_and_directory_symlinks_never_enter_public_git(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            site = root / "site"
            self.site(site)
            (site / ".gitconfig").write_text("private")
            git = PublicGit()
            with self.assertRaises(ValueError):
                storefront_pages.propose(git, site, git.private_sha)
            (site / ".gitconfig").unlink()
            (site / "field/privacy").rename(root / "outside")
            (site / "field/privacy").symlink_to(root / "outside", target_is_directory=True)
            with self.assertRaises(ValueError):
                storefront_pages.propose(git, site, git.private_sha)
            self.assertFalse(git.commits)
