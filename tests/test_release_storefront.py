"""The public storefront receives only approved installers and public metadata."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile
import unittest

from tools.release import storefront


REV = "a" * 40
MAC = "OpenRadioInspector-0.4.0-macos-arm64.dmg"
TAG = "v0.4.0-macos.rc.1"


def checksum(content):
    return sha256(content).hexdigest()


def source_release(tag=TAG, revision=REV, packages=None, extra=None):
    packages = {"macos": MAC} if packages is None else packages
    files = {}
    artifacts = {}
    for platform, name in packages.items():
        files[name] = b"installed and signed bytes " + platform.encode()
        artifacts[platform] = {"name": name, "bytes": len(files[name]), "sha256": checksum(files[name])}
        for suffix in ("acceptance.json", "acceptance.proof", "manifest.json"):
            files[f"{platform}-{suffix}"] = b"private bench details"
    if tag.startswith("android-"):
        name = "OpenRadioInspector-Field-0.1.0-17-universal.apk"
        files = {name: b"Play APK", "android-field-acceptance.json": b"private",
                 "android-field-acceptance.sigstore.json": b"private proof",
                 "android-field-release.json": json.dumps(dict(source_revision=revision, version_name="0.1.0",
                 version_code=17, application_id="org.openradioinspector.field", apk=name,
                 apk_bytes=8, apk_sha256=checksum(b"Play APK"), play_cert_sha256="1" * 64)).encode()}
    else:
        files["release.json"] = json.dumps(dict(schema_version=1, tag=tag, source_revision=revision, artifacts=artifacts)).encode()
    files.update(extra or {})
    files["SHA256SUMS"] = "".join(f"{checksum(files[name])}  {name}\n" for name in sorted(files)).encode()
    assets = [dict(id=i, name=name, state="uploaded", size=len(data), digest="sha256:" + checksum(data))
              for i, (name, data) in enumerate(files.items(), start=1)]
    release = dict(tag_name=tag, target_commitish=revision, immutable=True, draft=False,
                   prerelease=".rc." in tag or "-rc." in tag, assets=assets)
    return release, files


class StorefrontProjectionTests(unittest.TestCase):
    def render(self, parent, release, files, tag=TAG, approved=None):
        calls = []
        def download(asset, path):
            calls.append(asset["name"])
            path.write_bytes(files[asset["name"]])
        storefront.project(release, tag, REV, approved or checksum(files["SHA256SUMS"]), download, parent / "out")
        return calls

    def test_only_exact_rc_installer_and_public_manifest_leave_the_private_release(self):
        release, files = source_release()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloaded = self.render(root, release, files)
            output = root / "out"
            self.assertEqual(set(downloaded), {MAC, "release.json", "SHA256SUMS"})
            self.assertEqual(sorted(p.name for p in output.iterdir()), sorted([MAC, "release.json", "SHA256SUMS"]))
            self.assertEqual((output / MAC).read_bytes(), files[MAC])
            info = json.loads((output / "release.json").read_bytes())
            self.assertEqual(info["source_revision"], REV)
            self.assertEqual(info["artifacts"]["macos"]["sha256"], checksum(files[MAC]))
            self.assertIn(checksum((output / "release.json").read_bytes()), (output / "SHA256SUMS").read_text())

    def test_stable_platforms_debian_and_verified_play_apk(self):
        for tag, packages in (("v0.4.0", {"pi":"OpenRadioInspector-0.4.0-pi-arm64.deb", "macos":MAC,
                "windows":"OpenRadioInspector-0.4.0-windows-x64.exe"}),
                ("linux-amd64-v0.4.0-rc.2", {"linux-amd64":"OpenRadioInspector-0.4.0-linux-amd64.deb"}),
                ("linux-amd64-v0.4.0", {"linux-amd64":"OpenRadioInspector-0.4.0-linux-amd64.deb"}),
                ("android-field-v0.1.0", {})):
            with self.subTest(tag=tag), TemporaryDirectory() as tmp:
                root = Path(tmp)
                release, files = source_release(tag, packages=packages)
                self.render(root, release, files, tag)
                record = json.loads((root / "out/release.json").read_bytes())
                self.assertEqual(record["tag"], tag)
                if tag.startswith("android-"):
                    self.assertEqual(record["play_cert_sha256"], "1" * 64)
                    self.assertEqual((root / "out/OpenRadioInspector-Field-0.1.0-17-universal.apk").read_bytes(), b"Play APK")
                else:
                    self.assertEqual(set(record["artifacts"]), set(packages))

    def test_invalid_source_or_mixed_bytes_never_leave_a_finished_directory(self):
        for mode in ("extra", "wrong revision", "draft", "mutable", "wrong hash", "damaged binary",
                     "duplicate", "wrong series", "wrong prerelease", "mismatched index"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                root = Path(tmp)
                tag = "v0.4.0-macos.rc.01" if mode == "wrong series" else TAG
                override = {"bench.sqlite": b"secret"} if mode == "extra" else {}
                if mode == "mismatched index":
                    override["release.json"] = json.dumps(dict(tag=tag, schema_version=1,
                        source_revision="b" * 40, artifacts={})).encode()
                release, files = source_release(tag, extra=override)
                if mode == "wrong revision":
                    release["target_commitish"] = "b" * 40
                if mode == "wrong prerelease":
                    release["prerelease"] = False
                if mode == "duplicate":
                    release["assets"].append(release["assets"][0])
                if mode == "draft":
                    release["draft"] = True
                if mode == "mutable":
                    release["immutable"] = False
                if mode == "damaged binary":
                    files[MAC] += b"bad"
                with self.assertRaises(ValueError):
                    self.render(root, release, files, tag, "b"*64 if mode == "wrong hash" else None)
                self.assertFalse((root / "out").exists())

    def test_existing_output_is_preserved(self):
        release, files = source_release()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "out").mkdir()
            (root / "out/user").write_bytes(b"keep")
            with self.assertRaises((ValueError, FileExistsError)):
                self.render(root, release, files)
            self.assertEqual((root / "out/user").read_bytes(), b"keep")


class PublicReleaseOrderTests(unittest.TestCase):
    def test_windows_and_pi_wait_for_public_mac_and_stable_reuses_each_rc(self):
        revision = "c" * 40
        def previous(platform, name, tag, digest="d", source=revision, immutable=True):
            asset = {"name": name, "size": 100, "digest": "sha256:" + digest * 64, "state": "uploaded"}
            sums = {"name": "SHA256SUMS", "digest": "sha256:" + "9"*64, "state": "uploaded"}
            body = f"OpenRadioInspector {tag}\n\nSource commit `{source}`\n\nSHA256SUMS `{'9'*64}`"
            return {"tag_name": tag, "immutable": immutable, "prerelease": True, "draft": False, "body": body,
                    "assets": [asset, sums, {"name": "release.json"}]}
        wanted = {"macos": MAC, "windows": "OpenRadioInspector-0.4.0-windows-x64.exe",
                  "pi": "OpenRadioInspector-0.4.0-pi-arm64.deb"}
        packages = {platform: {"name": name, "bytes": 100, "sha256": "d"*64} for platform, name in wanted.items()}
        prior = [previous(p, name, "v0.4.0-" + p + ".rc.1") for p, name in wanted.items()]
        storefront.require_prior("v0.4.0-windows.rc.1", revision, {}, prior[:1])
        storefront.require_prior("v0.4.0", revision, packages, prior)
        for missing in (prior[:2], [*prior[:2], previous("pi", wanted["pi"], "v0.4.0-pi.rc.1", digest="e")]):
            with self.assertRaises(ValueError):
                storefront.require_prior("v0.4.0", revision, packages, missing)
        for invalid in ([], [previous("macos", MAC, TAG, source="e"*40)],
                        [previous("macos", MAC, TAG, immutable=False)]):
            with self.assertRaises(ValueError):
                storefront.require_prior("v0.4.0-pi.rc.1", revision, {}, invalid)

    def test_debian_waits_for_its_own_accepted_rc(self):
        with self.assertRaises(ValueError):
            storefront.require_prior("linux-amd64-v0.4.0", REV, {"linux-amd64": {}}, [])
        storefront.require_prior("linux-amd64-v0.4.0-rc.1", REV, {}, [])
        storefront.require_prior("android-field-v0.1.0", REV, {}, [])


class TrustedPublicationTests(unittest.TestCase):
    def test_only_matching_successful_protected_dispatch_and_immutable_inventory_qualify(self):
        url = "qlolp/openradioinspector-app"
        run = dict(id=123, run_attempt=2, path=".github/workflows/promote-release.yml", head_sha=REV,
                   head_branch="release/0.4.0", head_repository={"full_name":url}, status="completed",
                   conclusion="success", event="workflow_dispatch")
        jobs = {"total_count": 1, "jobs": [dict(name="publish", conclusion="success", runner_id=9,
                labels=["ubuntu-24.04"], steps=[dict(name="Seal the publication receipt", conclusion="success")])]}
        storefront.trusted_publication(run, jobs, TAG, REV, 123, 2)
        for change in [dict(id=124),dict(run_attempt=3),dict(head_sha="b"*40),dict(head_branch="feature/test"),
                       dict(event="pull_request"),dict(conclusion="skipped"),dict(path=".github/workflows/other.yml"),
                       dict(head_repository={"full_name": "other/repo"})]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                storefront.trusted_publication({**run, **change},jobs,TAG,REV,123,2)
        for changed_job in [dict(runner_id=0),dict(labels=["self-hosted","ubuntu-24.04"]),dict(steps=[])]:
            with self.subTest(job=changed_job), self.assertRaises(ValueError):
                storefront.trusted_publication(run,{**jobs,"jobs":[{**jobs["jobs"][0],**changed_job}]},TAG,REV,123,2)

    def test_public_review_requires_at_least_one_approver(self):
        from tools.release import repository_settings as policy
        target = dict(full_name=policy.STOREFRONT, visibility="public", fork=False, archived=False, default_branch="main")
        def api(method, path):
            if path == "repos/" + policy.STOREFRONT: return target
            if "/rules/branches/" in path: return []
            return {"required_approving_review_count": 0}
        with patch.object(policy, "github", side_effect=api), self.assertRaises(ValueError):
            policy.verify_storefront()

    def test_actions_archive_binds_the_final_release_id_source_and_private_inventory(self):
        from tools.release.publication_receipt import receipt_bytes
        sums = "e" * 64
        receipt = receipt_bytes(42, TAG, REV, sums)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "receipt.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr("receipt.json", receipt)
            def metadata():
                return dict(size_in_bytes=path.stat().st_size, digest="sha256:" + checksum(path.read_bytes()))
            storefront.verify_receipt_archive(path, metadata(), receipt)
            for other in (receipt_bytes(43, TAG, REV, sums), receipt_bytes(42, TAG, "b"*40, sums),
                          receipt_bytes(42, TAG, REV, "d"*64), receipt_bytes(42, "v0.4.0", REV, sums)):
                with self.assertRaises(ValueError):
                    storefront.verify_receipt_archive(path, metadata(), other)
            with self.assertRaises(ValueError):
                storefront.verify_receipt_archive(path, {**metadata(), "digest": "sha256:" + sums}, receipt)
            with ZipFile(path, "a") as archive:
                archive.writestr("extra.html", "private")
            with self.assertRaises(ValueError):
                storefront.verify_receipt_archive(path, metadata(), receipt)

    def test_effective_ruleset_and_classic_review_are_supported(self):
        from tools.release import repository_settings as policy
        target = dict(full_name=policy.STOREFRONT, visibility="public", fork=False, archived=False, default_branch="main")
        rule = dict(type="pull_request", parameters={"required_approving_review_count": 1})
        for responses in ([target, [rule]], [target, [], {"required_approving_review_count": 1}]):
            with patch.object(policy, "github", side_effect=responses) as api:
                policy.verify_storefront()
                self.assertEqual(api.call_count, len(responses))
