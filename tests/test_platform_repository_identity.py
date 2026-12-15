"""Keep editable release files bound to the current development repository."""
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

    def test_storefront_fixture_uses_the_release_policy(self):
        text = (ROOT / "tests/test_release_storefront.py").read_text(encoding="utf-8")
        self.assertIn("url = storefront.policy.REPOSITORY", text)
        self.assertNotIn('url = "qlolp/openradioinspector-app"', text)


if __name__ == "__main__":
    unittest.main()
