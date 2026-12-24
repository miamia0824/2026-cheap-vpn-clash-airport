"""Build the existing guide and notify IndexNow only after a verified deployment."""
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

SITE = Path("_site")
STATE = Path(os.environ["RUNNER_TEMP"]) / "pages-before.json"
KEY = "9f276bf3bded24507271dab33c67938e"
CNAME = Path("CNAME")
BASE = os.environ["PAGES_BASE"].rstrip("/") + "/"
if CNAME.exists():
    domain = CNAME.read_text().strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+", domain) or BASE != f"https://{domain}/":
        raise ValueError("Match the Pages custom domain with CNAME before deploying")
if not BASE.startswith("https://") or not urlsplit(BASE).hostname:
    raise ValueError("Invalid Pages URL")
MANIFEST = "indexnow-manifest.json"


def report(message):
    print(message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(message, file=out)
            print(file=out)


def fetch(name):
    url = BASE + name + "?check=" + str(time.time_ns())
    with urlopen(Request(url, headers={"Cache-Control": "no-cache"}), timeout=12) as r:
        if r.status != 200 or r.url != url:
            raise ValueError(f"Unexpected response for {name}: HTTP {r.status}")
        return r.read()


def before():
    try:
        previous = json.loads(fetch(MANIFEST))
        if not isinstance(previous, dict):
            raise ValueError("Invalid previous manifest")
        STATE.write_text(json.dumps(previous))
        print("Previous deployed pages:", len(previous))
    except HTTPError as exc:
        if exc.code != 404:
            raise
        STATE.write_text("{}")
        print("No published manifest (HTTP 404). Use current sitemap.")


def build():
    import markdown
    SITE.mkdir(exist_ok=False)
    if CNAME.is_file():
        shutil.copyfile(CNAME, SITE / "CNAME")
    (SITE / (KEY + ".txt")).write_bytes(KEY.encode("ascii"))
    (SITE / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {BASE}sitemap.xml\n")
    pages = {}
    sitemap = ET.Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
    sources = [(Path("README.md"), Path("index.html"))]
    for path in sorted(Path("public").rglob("*")):
        if path.is_symlink():
            raise ValueError("Symlinks are not published")
        if not path.is_file():
            continue
        rel = path.relative_to("public")
        if rel.as_posix() in {"index.html", "CNAME", MANIFEST, "robots.txt", "sitemap.xml", KEY + ".txt"}:
            raise ValueError(f"Reserved output: {rel}")
        if path.suffix == ".html":
            sources.append((path, rel))
        else:
            (SITE / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, SITE / rel)
    for source, rel in sources:
        route = rel.as_posix()
        if rel.name == "index.html":
            route = route[:-len("index.html")]
        url = BASE + quote(route)
        content = source.read_text(encoding="utf-8")
        if source.name == "README.md":
            body = markdown.markdown(content, extensions=["extra", "sane_lists"])
            title = html.escape(re.search(r"^# +(.+)$", content, re.M).group(1))
            content = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<meta name="description" content="记录一周实际流量，估算多设备月用量，对比 188 GB 和 500 GB 月付套餐及流量重置费用。">
<style>
body{{margin:0;background:#f5f7fa;color:#17263a;font:17px/1.9 system-ui,sans-serif}}
main{{max-width:42em;margin:5vh auto;padding:clamp(20px,5vw,60px);background:white;border-top:5px solid #076c65}}
h1,h2{{line-height:1.4;letter-spacing:-.02em}}h1{{font-size:clamp(26px,4vw,36px);margin-top:0}}
h2{{font-size:1.35em;margin-top:1.7em}}li{{margin:.75em 0}}a{{color:#00615b;text-underline-offset:4px}}
ol,ul{{padding-left:1.5em}}li::marker{{font-weight:bold;color:#076c65}}p,li{{overflow-wrap:anywhere}}
</style>
</head>
<body><main><article>{body}</article></main></body>
</html>"""
        if re.search(r"<meta[^>]*?\b(noindex|nofollow|none)\b|<a\b[^>]*?\bnofollow\b", content, re.I):
            raise ValueError(f"Review indexing directives: {source}")
        content = re.sub(r"""<link\b(?=[^>]*\brel\s*=\s*['"]?canonical\b)[^>]*>""", "", content, flags=re.I)
        tag = f'<link rel="canonical" href="{html.escape(url)}">'
        content, count = re.subn(r"</head\s*>", lambda _: tag + "\n</head>", content, flags=re.I)
        if count != 1:
            raise ValueError(f"Missing or invalid head in {source}")
        target = SITE / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if rel.as_posix() == "404.html" or re.search(r"<meta[^>]*?\brefresh\b", content, re.I):
            continue
        date = subprocess.check_output(["git", "log", "-1", "--format=%cs", "--", str(source)], text=True).strip()
        if not date:
            raise ValueError(f"Missing Git history: {source}")
        entry = ET.SubElement(sitemap, "url")
        ET.SubElement(entry, "loc").text = url
        ET.SubElement(entry, "lastmod").text = date
        pages[url] = hashlib.sha256(target.read_bytes()).hexdigest()
    ET.ElementTree(sitemap).write(SITE / "sitemap.xml", encoding="utf-8", xml_declaration=True)
    (SITE / MANIFEST).write_text(json.dumps(pages, sort_keys=True))
    print("Canonical pages:", pages.keys())


def notify():
    current = json.loads((SITE / MANIFEST).read_text())
    for attempt in range(5):
        try:
            for name in [KEY + ".txt", "robots.txt", "sitemap.xml", MANIFEST]:
                if fetch(name) != (SITE / name).read_bytes():
                    raise ValueError(f"Unexpected live contents: {name}")
            for url, digest in current.items():
                if hashlib.sha256(fetch(url[len(BASE):])).hexdigest() != digest:
                    raise ValueError(f"Unexpected live HTML: {url}")
            break
        except (OSError, ValueError) as exc:
            print("Checking Pages:", exc, flush=True)
            if attempt == 4:
                raise
            time.sleep(6)
    report(f"Pages HTTP 200 verified: {BASE} ({len(current)} pages), robots, sitemap, manifest and key.")
    if not STATE.exists():
        report("IndexNow skipped: previous deployment could not be verified.")
        return
    old = json.loads(STATE.read_text())
    changes = sorted(u for u in old.keys() | current.keys()
                     if u.startswith(BASE) and old.get(u) != current.get(u))
    if not changes:
        report("IndexNow skipped: no changed URLs.")
    for i in range(0, len(changes), 10000):
        urls = changes[i:i + 10000]
        payload = dict(host=urlsplit(BASE).hostname, key=KEY, keyLocation=BASE+KEY+".txt", urlList=urls)
        req = Request("https://api.indexnow.org/indexnow", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        with urlopen(req, timeout=20) as response:
            report(f"IndexNow HTTP {response.status} for {len(urls)} URL(s): {urls[:3]}")


if __name__ == "__main__":
    if sys.argv[1] == "build":
        build()
    else:
        try:
            {"before": before, "notify": notify}[sys.argv[1]]()
        except Exception as exc:
            report(f"::warning::IndexNow {sys.argv[1]}: {exc}. Pages deployment is unaffected.")
