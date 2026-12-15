"""Keep release automation bound to the current development repository."""
from pathlib import Path
import unittest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from tools.release import repository_settings as policy


ROOT = Path(__file__).resolve().parents[1]
CURRENT = "qlolp/openradioinspector-platform"
LEGACY = "qlolp/openradioinspector-app"
RELEASE_WORKFLOWS = (
    "signed-candidates.yml",
    "review-release-evidence.yml",
    "promote-release.yml",
    "android-field-bundle.yml",
    "android-field-release.yml",
    "storefront-release.yml",
)


class PlatformRepositoryIdentityTests(unittest.TestCase):
    def test_release_policy_targets_platform(self):
        self.assertEqual(policy.REPOSITORY, CURRENT)

    def test_package_links_do_not_depend_on_the_legacy_repository(self):
        with (ROOT / "pyproject.toml").open("rb") as source:
            urls = tomllib.load(source)["project"]["urls"]
        self.assertEqual(set(urls), {"Homepage", "Documentation", "Issues"})
        for url in urls.values():
            self.assertIn(CURRENT, url)
            self.assertNotIn(LEGACY, url)

    def test_release_workflows_run_only_in_platform(self):
        for name in RELEASE_WORKFLOWS:
            with self.subTest(workflow=name):
                text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
                self.assertIn(CURRENT, text)
                self.assertNotIn(LEGACY, text)
        storefront = (ROOT / ".github/workflows/storefront-release.yml").read_text(encoding="utf-8")
        self.assertIn("repositories: openradioinspector-platform", storefront)

    def test_storefront_fixture_uses_the_release_policy(self):
        text = (ROOT / "tests/test_release_storefront.py").read_text(encoding="utf-8")
        self.assertIn("url = storefront.policy.REPOSITORY", text)
        self.assertNotIn('url = "qlolp/openradioinspector-app"', text)


if __name__ == "__main__":
    unittest.main()
