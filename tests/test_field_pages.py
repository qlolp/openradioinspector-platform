from contextlib import closing
from functools import partial
from http.client import HTTPConnection
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
import plistlib
import re
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from tests.loopback_dns import local_loopback_names
from tools.field import build_pages
from tools.release.operator_manual import GuideReferences


class PageContents(GuideReferences):
    def __init__(self):
        super().__init__()
        self.tags = set()
        self.in_main = False
        self.visible = []
        self.canonical = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        self.tags.add(tag)
        if tag == "main":
            self.in_main = True
        if tag == "link" and dict(attrs).get("rel") == "canonical":
            self.canonical.append(dict(attrs)["href"])

    def handle_endtag(self, tag):
        if tag == "main":
            self.in_main = False

    def handle_data(self, data):
        if self.in_main:
            self.visible.append(data)


class FieldPagesTests(unittest.TestCase):
    def test_both_documents_are_resources_of_the_iphone_app(self):
        ios = build_pages.DOCUMENTS.parents[1] / "clients" / "ios"
        with (ios / "Field.xcodeproj/project.pbxproj").open("rb") as project:
            objects = plistlib.load(project)["objects"]
        app = next(o for o in objects.values() if o["isa"] == "PBXNativeTarget" and o["name"] == "Field")
        resources = next(objects[p]["files"] for p in app["buildPhases"] if objects[p]["isa"] == "PBXResourcesBuildPhase")
        markdown = [(ios / objects[objects[r]["fileRef"]]["path"]).resolve() for r in resources
                    if objects[objects[r]["fileRef"]]["path"].endswith(".md")]
        self.assertCountEqual(markdown, [build_pages.DOCUMENTS / "privacy.md", build_pages.DOCUMENTS / "support.md"])

    def test_refuses_to_mix_pages_with_existing_staging_files(self):
        with TemporaryDirectory() as scratch, self.assertRaises(FileExistsError):
            build_pages.build(Path(scratch))

    def assert_reviewed_page(self, site, page, other, port):
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
            connection.request("GET", f"/openradioinspector-app/field/{page}/")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "text/html")
            contents = response.read()
        self.assertEqual(contents, (site / "field" / page / "index.html").read_bytes())
        parsed = PageContents()
        parsed.feed(contents.decode("utf-8"))
        parsed.close()
        canonical = f"https://qlolp.github.io/openradioinspector-app/field/{page}/"
        self.assertEqual(parsed.canonical, [canonical])
        links = {canonical, f"../{other}/", "mailto:9218907903@mail.ru"}
        if page == "support":
            links.add("https://github.com/qlolp/openradioinspector-app/issues")
        self.assertEqual(set(parsed.local), links)
        self.assertFalse(parsed.tags & {"script", "iframe", "img", "object", "embed", "form"})
        source = (build_pages.DOCUMENTS / f"{page}.md").read_text(encoding="utf-8")
        text = re.sub(r"^#+ ", "", source, flags=re.MULTILINE)
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        self.assertEqual("".join(parsed.visible).split(), text.split())

    @unittest.skipUnless(shutil.which("pandoc"), "Field page rendering requires Pandoc")
    def test_anonymous_project_urls_serve_only_the_reviewed_pages(self):
        with TemporaryDirectory() as scratch:
            site = Path(scratch) / "openradioinspector-app"
            build_pages.build(site)
            files = sorted(p.relative_to(site).as_posix() for p in site.rglob("*") if p.is_file())
            self.assertEqual(files, ["field/privacy/index.html", "field/support/index.html", "index.html"])
            entry = PageContents()
            entry.feed((site / "index.html").read_text(encoding="utf-8"))
            entry.close()
            self.assertEqual(entry.local, [build_pages.SITE_URL, "field/privacy/", "field/support/"])
            handler = partial(SimpleHTTPRequestHandler, directory=scratch)
            with local_loopback_names(), HTTPServer(("127.0.0.1", 0), handler) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    for page, other in (("privacy", "support"), ("support", "privacy")):
                        with self.subTest(page=page):
                            self.assert_reviewed_page(site, page, other, server.server_port)
                finally:
                    server.shutdown()
                    thread.join()
