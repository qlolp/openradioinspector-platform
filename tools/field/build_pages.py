"""Build the two public Field pages from the documents bundled in the apps."""
import argparse
from html import escape
from pathlib import Path
import subprocess
from urllib.parse import urlsplit


DOCUMENTS = Path(__file__).resolve().parents[2] / "docs" / "field"
SITE_URL = (DOCUMENTS / "public-site.txt").read_text(encoding="utf-8").strip()
PAGES = ("privacy", "support")


def write_page(index, title, canonical, body):
    html = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<link rel="canonical" href="{escape(canonical, quote=True)}">
<style>
  :root {{ color-scheme: light dark }}
  body {{ max-width: 46rem; margin: 0 auto; padding: 1.5rem; font: 1.1rem/1.6 Inter, system-ui, sans-serif; overflow-wrap: anywhere }}
  h1, h2, h3 {{ line-height: 1.25 }}
  h1 {{ font-size: clamp(1.6rem, 6vw, 2.25rem) }}
</style>
</head>
<body><main>
{body}</main></body>
</html>
"""
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(html.encode("utf-8"))


def site_root(site_url):
    address = urlsplit(site_url)
    if (address.scheme != "https" or not address.hostname or address.username is not None
            or address.password is not None or address.query or address.fragment or "\\" in site_url
            or any(ch.isspace() for ch in site_url)):
        raise ValueError("Field pages require an absolute HTTPS site address without credentials, query or fragment")
    return site_url.rstrip("/") + "/"


def build(destination, *, site_url=SITE_URL):
    base = site_root(site_url)
    public_url = base + "field/"
    # The Pages artifact must never pick up an existing file from a staging directory.
    destination.mkdir(parents=True, exist_ok=False)
    entries = []
    for page in PAGES:
        source = DOCUMENTS / f"{page}.md"
        if source.is_symlink():
            raise ValueError(f"Expected a regular Field document: {source.name}")
        markdown = source.read_text(encoding="utf-8")
        heading = markdown.splitlines()[0]
        if not heading.startswith("# "):
            raise ValueError(f"Missing document title: {source.name}")
        body = subprocess.run(
            ["pandoc", "--quiet", "--sandbox", "--from=gfm-raw_html", "--to=html5", "--wrap=none"],
            input=markdown, stdout=subprocess.PIPE, check=True, encoding="utf-8",
        ).stdout
        for target in PAGES:
            body = body.replace(f'href="{target}.md"', f'href="../{target}/index.html"')
        title = heading[2:]
        write_page(destination / "field" / page / "index.html", title, f"{public_url}{page}/", body)
        entries.append(f'<li><a href="field/{page}/index.html">{escape(title)}</a></li>')

    # GitHub Pages requires an entry file at the top level of an Actions artifact.
    title = "OpenRadioInspector Field"
    write_page(destination / "index.html", title, base, f"<h1>{title}</h1><ul>{''.join(entries)}</ul>\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", nargs="?", type=Path, help="a new directory for the Pages artifact")
    parser.add_argument("--site-url", default=SITE_URL, help="override the bundled address for a staging build")
    parser.add_argument("--print-urls", action="store_true", help="print the privacy and support URLs for stores")
    args = parser.parse_args()
    if args.print_urls and args.destination is None:
        for page in PAGES:
            print(f"{site_root(args.site_url)}field/{page}/")
    elif args.destination and not args.print_urls:
        build(args.destination, site_url=args.site_url)
    else:
        parser.error("supply either a new destination directory or --print-urls")
