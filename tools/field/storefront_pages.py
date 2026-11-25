"""Propose the three rendered Field pages in the public repository or verify their deployed bytes."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlencode

from .build_pages import SITE_URL
from tools.release.macos_rc_package import digest
from tools.release import repository_settings as policy
from tools.release.release_artifacts import require, sha


PAGE_FILES = ("index.html", "field/privacy/index.html", "field/support/index.html")


def files(site):
    require(site.is_dir() and not site.is_symlink(), "expected a regular Field staging directory")
    paths = list(site.rglob("*"))
    require(not any(p.is_symlink() for p in paths) and
            {p.relative_to(site).as_posix() for p in paths if not p.is_dir()} == set(PAGE_FILES),
            "unexpected or missing Field page")
    for name in PAGE_FILES:
        page = site / name
        require(page.is_file() and 0 < page.stat().st_size <= 128 * 1024, "invalid rendered Field page")
    return [site / name for name in PAGE_FILES]


def propose(api, site, source):
    require(sha(source, 40), "invalid approved source revision")
    entries = [dict(path="docs/" + p.relative_to(site).as_posix(), type="blob", mode="100644",
                    content=p.read_text(encoding="utf-8")) for p in files(site)]
    main = api("branches/main")
    require(main.get("protected") is True, "public main must be protected")
    main_sha = main["commit"]["sha"]
    main_tree = api("git/commits/" + main_sha)["tree"]["sha"]
    desired = api("git/trees", data=dict(base_tree=main_tree, tree=entries))["sha"]
    if desired == main_tree:
        return None
    branch = "field-pages-" + source
    matches = api("git/matching-refs/heads/" + branch)
    refs = [r for r in matches if r["ref"] == "refs/heads/" + branch]
    require(len(refs) <= 1, "ambiguous public review branch")
    ref = refs[0] if refs else None
    if ref:
        commit = api("git/commits/" + ref["object"]["sha"])
        parents = commit["parents"]
        require(len(parents) == 1, "unexpected existing public review branch")
        parent = parents[0]["sha"]
        require(api(f"compare/{parent}...{main_sha}")["merge_base_commit"]["sha"] == parent,
                "public review branch is outside public main history")
        if parent == main_sha:
            tree = desired
        else:
            previous_tree = api("git/commits/" + parent)["tree"]["sha"]
            tree = api("git/trees", data=dict(base_tree=previous_tree, tree=entries))["sha"]
        require(commit["tree"]["sha"] == tree, "existing public review branch contains a different edit")
        head = ref["object"]["sha"]
    else:
        head = api("git/commits", data=dict(message="Update Field privacy and support pages", tree=desired,
                                             parents=[main_sha]))["sha"]
        api("git/refs", data=dict(ref="refs/heads/" + branch, sha=head))
    params = urlencode(dict(state="all", head=policy.STOREFRONT.split("/")[0] + ":" + branch, base="main"))
    pulls = api("pulls?" + params)
    require(len(pulls) <= 1, "multiple public reviews for these Field pages")
    if pulls:
        pull = pulls[0]
        require(pull.get("state") == "open", "the prior Field review is closed and live pages differ")
    else:
        pull = api("pulls", data=dict(title="Обновить страницы поддержки и конфиденциальности Field",
                                      head=branch, base="main", body="Обновление трёх HTML-файлов сайта Field."))
    require(pull["head"]["sha"] == head and pull["head"]["repo"]["full_name"] == policy.STOREFRONT
            and pull["base"]["ref"] == "main", "public Field review head or base differs")
    return pull["html_url"]


def verify(site):
    expected = "https://qlolp.github.io/openradioinspector-releases/"
    require(SITE_URL == expected, "unexpected public Field address")
    with tempfile.TemporaryDirectory() as temp:
        for path in files(site):
            route = path.relative_to(site).as_posix().removesuffix("index.html")
            output = Path(temp) / "page"
            result = subprocess.check_output(["curl", "-qfsS", "--proto", "=https", "--max-time", "30", "--output",
                str(output), "--write-out", "%{http_code} %{content_type}", expected + route], text=True)
            require(result.split(";", 1)[0].strip() == "200 text/html" and digest(output) == digest(path),
                    "published Field page differs: " + route)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("propose", "verify"))
    parser.add_argument("site", type=Path)
    parser.add_argument("--source")
    args = parser.parse_args()
    if args.operation == "verify":
        verify(args.site)
        return
    policy.verify_storefront()
    def api(path, *, data=None):
        return policy.github("POST" if data is not None else "GET", f"repos/{policy.STOREFRONT}/{path}", data)
    result = propose(api, args.site, args.source)
    print(result or "Reviewed Field pages are already present in public main.")


if __name__ == "__main__":
    main()
