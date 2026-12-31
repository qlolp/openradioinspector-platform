"""Stage one reviewed engineering package as a private Gitea draft."""
import json
import os
from pathlib import Path
import subprocess

from . import gitea_pilot_release as release
from . import pilot_packages
from .gitea_site import read_gitea_server

# Tests patch this override. An empty value reads ORI_GITEA_SERVER / ORI_GITEA_SITE.
SERVER = ""
REPO = "evgeny/openradioinspector-migration-pilot"


def gitea_server():
    if SERVER:
        return SERVER.rstrip("/")
    return read_gitea_server()


INVENTORY = pilot_packages.ROOT / "docs/release/pilot-2.json"
NOTES = {
    "macos": "DMG ad-hoc для Apple Silicon. Исправлена отрисовка спектра. Требуется повторный тест нагрузки.",
    "windows": "Установщик x64 без Authenticode. Исправлены возврат к обзору и повтор экспорта при HTTP 503.",
    "pi": "Инженерный DEB для Raspberry Pi 5 arm64. Обновлена сборка для glibc 2.36.",
    "linux-amd64": "Инженерный DEB для Debian 12/13 x86-64. Обновлена сборка для glibc 2.36.",
    "android": "Field для испытаний с USB OTG. Устанавливается отладочный APK. AAB предназначен для подготовки поставки.",
    "ios": "Field для работы с .orifield. Архив Xcode без подписи. Для установки потребуется экспорт через TestFlight.",
}


def check_files(candidate, files):
    if sorted(files, key=lambda f: f["name"]) != sorted(candidate["files"], key=lambda f: f["name"]):
        raise ValueError("Package differs from the reviewed Gitea build")


def create_draft(root, revision, target, token):
    inventory = json.loads(INVENTORY.read_text(encoding="utf-8"))
    if revision != inventory["source_sha"] or target not in inventory["targets"]:
        raise ValueError("Unreviewed revision or target")
    candidate = inventory["targets"][target]
    directory = root / "pilot-packages" / revision / target
    if not root.is_absolute() or directory.resolve() != root.resolve() / "pilot-packages" / revision / target:
        raise ValueError("Unexpected runner package path")
    manifest = pilot_packages.verify(directory, revision, target)
    check_files(candidate, manifest["files"])
    if set(manifest) != {"source_sha", "platform", "channel", "files"}:
        raise ValueError("Unexpected engineering metadata")
    tag = candidate["tag"]
    server = gitea_server()
    client = release.GiteaClient(server, REPO, token)
    if client.request_json("GET", f"/tags/{tag}", allow_404=True) is not None:
        raise ValueError("Existing tag, refusing to reuse")
    note = (f"{NOTES[target]} Сборка [#{candidate['run']}]({server}/{REPO}/actions/runs/{candidate['run']}). "
            "Аппаратная приёмка этого пакета не завершена.")
    return release.publish_release(
        directory, revision, target, server=server, repo=REPO, tag=tag, token=token,
        hardware_note=note, require_signing="adhoc" if target == "macos" else "engineering",
        draft=True,
    )


def main():
    reports = os.environ["ORI_CI_REPORTS"]
    if os.name == "nt" and reports.startswith("/"):
        reports = subprocess.check_output(["cygpath", "-aw", reports], text=True).strip()
    result = create_draft(Path(reports), os.environ["SOURCE_SHA"], os.environ["TARGET"], release.read_token())
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
