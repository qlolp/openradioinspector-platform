"""Build the two public Field pages from the documents bundled in the apps."""
import argparse
from html import escape
from pathlib import Path
import subprocess


DOCUMENTS = Path(__file__).resolve().parents[2] / "docs" / "field"
SITE_URL = "https://qlolp.github.io/openradioinspector-app/"
PUBLIC_URL = SITE_URL + "field/"
PAGES = ("privacy", "support")


def write_page(index, title, canonical, body):
    html = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<link rel="canonical" href="{canonical}">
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


def build(destination):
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
            body = body.replace(f'href="{PUBLIC_URL}{target}/"', f'href="../{target}/"')
        title = heading[2:]
        write_page(destination / "field" / page / "index.html", title, f"{PUBLIC_URL}{page}/", body)
        entries.append(f'<li><a href="field/{page}/">{escape(title)}</a></li>')

    # GitHub Pages requires an entry file at the top level of an Actions artifact.
    title = "OpenRadioInspector Field"
    write_page(destination / "index.html", title, SITE_URL, f"<h1>{title}</h1><ul>{''.join(entries)}</ul>\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="a new directory for the Pages artifact")
    build(parser.parse_args().destination)
