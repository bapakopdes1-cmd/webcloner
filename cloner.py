"""
Mesin cloner — versi "siap jalan":
- buka URL pakai Playwright (render JS penuh)
- capture SEMUA response jaringan (HTML, JS, CSS, font, gambar, XHR/fetch JSON)
- rewrite semua path di HTML final: src/href/srcset/url() -> file lokal
- rewrite url() di dalam CSS -> relatif ke file lokal
- ekstrak endpoint API penting -> api_endpoints.json
- tulis README + serve.py biar hasil clone bisa langsung dijalanin
- zip semuanya
"""
import json
import mimetypes
import os
import re
import zipfile
from pathlib import Path
from urllib.parse import urlparse, unquote, urljoin

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/128.0 Safari/537.36")

KEEP_TYPES = (
    "text/html", "text/css", "application/javascript",
    "text/javascript", "application/json", "application/xml",
    "text/xml", "image/", "font/", "application/font",
    "application/wasm", "text/plain",
)


def safe_name(url: str) -> str:
    p = urlparse(url)
    path = unquote(p.path) or "/"
    if path.endswith("/"):
        path += "index.html"
    name = re.sub(r"[^A-Za-z0-9._\-/]", "_", path).lstrip("/")
    if p.query:
        q = re.sub(r"[^A-Za-z0-9._\-=&]", "_", p.query)[:60]
        name += "__" + q
    return name


def is_keep(content_type: str) -> bool:
    ct = (content_type or "").lower()
    return any(ct.startswith(k) for k in KEEP_TYPES)


def _pick_target(url: str, mapping: dict) -> str | None:
    if url in mapping:
        return mapping[url]
    if "#" in url:
        base = url.split("#", 1)[0]
        if base in mapping:
            return mapping[base]
    if "?" in url:
        base = url.split("?", 1)[0]
        if base in mapping:
            return mapping[base]
    return None


def rel_path(from_file: str, to_file: str) -> str:
    a = os.path.dirname(from_file)
    return os.path.relpath(to_file, a or ".").replace("\\", "/")


def rewrite_html(html: str, final_url: str, mapping: dict) -> str:
    soup = BeautifulSoup(html, "lxml")

    def resolve(raw: str) -> str | None:
        if not raw:
            return None
        if raw.startswith(("data:", "javascript:", "mailto:", "tel:", "#")):
            return None
        absu = urljoin(final_url, raw)
        tgt = _pick_target(absu, mapping)
        if not tgt:
            return None
        return rel_path("pages/index.html", tgt)

    for tag in soup.find_all(True):
        for attr in ("src", "href", "poster", "data-src", "data-href"):
            if tag.has_attr(attr):
                v = tag.get(attr)
                nv = resolve(v)
                if nv:
                    tag[attr] = nv

        if tag.has_attr("srcset"):
            parts = []
            for entry in tag["srcset"].split(","):
                entry = entry.strip()
                if not entry:
                    continue
                bits = entry.split()
                if not bits:
                    continue
                u = bits[0]
                nv = resolve(u)
                if nv:
                    bits[0] = nv
                parts.append(" ".join(bits))
            if parts:
                tag["srcset"] = ", ".join(parts)

        if tag.has_attr("style"):
            style = tag["style"]
            def repl_style(m):
                raw = m.group(1).strip("'\"")
                nv = resolve(raw)
                return f"url('{nv}')" if nv else m.group(0)
            tag["style"] = re.sub(r"url\(([^)]+)\)", repl_style, style)

    for st in soup.find_all("style"):
        if not st.string:
            continue
        def repl_css(m):
            raw = m.group(1).strip("'\"")
            nv = resolve(raw)
            return f"url('{nv}')" if nv else m.group(0)
        st.string = re.sub(r"url\(([^)]+)\)", repl_css, st.string)

    return str(soup)


def rewrite_css(css: str, css_url: str, css_file: str, mapping: dict) -> str:
    def repl(m):
        raw = m.group(1).strip("'\"")
        absu = urljoin(css_url, raw)
        tgt = _pick_target(absu, mapping)
        if not tgt:
            return m.group(0)
        return f"url('{rel_path(css_file, tgt)}')"
    return re.sub(r"url\(([^)]+)\)", repl, css)


def build_api_endpoints(api_calls: list) -> list:
    seen = set()
    out = []
    for a in api_calls:
        u = a.get("url", "")
        m = a.get("method", "GET")
        key = (m, u)
        if key in seen:
            continue
        seen.add(key)

        ct = (a.get("content_type") or "").lower()
        if not ("json" in ct or "xml" in ct or a.get("response_file")):
            continue

        entry = {
            "method": m,
            "url": u,
            "status": a.get("status"),
            "content_type": ct,
            "request_body": a.get("post_data"),
        }
        if a.get("response_file"):
            entry["response_file"] = a["response_file"]
        if a.get("json_preview") is not None:
            entry["response_sample"] = a["json_preview"]
        out.append(entry)
    return out


async def clone(url: str, out_root: Path, wait_ms: int = 4000) -> dict:
    out_root.mkdir(parents=True, exist_ok=True)
    resources_dir = out_root / "resources"
    resources_dir.mkdir(exist_ok=True)
    pages_dir = out_root / "pages"
    pages_dir.mkdir(exist_ok=True)

    manifest = {
        "target": url,
        "pages": [],
        "api_calls": [],
        "resources": [],
        "console": [],
        "total_bytes": 0,
    }

    captured = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        ctx = await browser.new_context(user_agent=UA,
                                        viewport={"width": 1440, "height": 900})
        page = await ctx.new_page()

        async def on_response(resp):
            try:
                ct = resp.headers.get("content-type", "")
                if not is_keep(ct):
                    return
                body = await resp.body()
                captured.append({
                    "url": resp.url,
                    "status": resp.status,
                    "method": resp.request.method,
                    "content_type": ct,
                    "body": body,
                    "post_data": resp.request.post_data,
                    "resource_type": resp.request.resource_type,
                })
            except Exception:
                pass

        page.on("response", on_response)

        def on_console(msg):
            manifest["console"].append({
                "type": msg.type, "text": msg.text[:500],
            })
        page.on("console", on_console)

        api_seen = {}

        def on_request(req):
            if req.resource_type in ("xhr", "fetch"):
                key = f"{req.method} {req.url}"
                if key not in api_seen:
                    api_seen[key] = {
                        "url": req.url,
                        "method": req.method,
                        "headers": dict(req.headers),
                        "post_data": req.post_data,
                    }
        page.on("request", on_request)

        try:
            await page.goto(url, wait_until="networkidle", timeout=90000)
        except Exception as e:
            manifest["error"] = f"goto: {e}"
        await page.wait_for_timeout(wait_ms)

        final_html = await page.content()
        final_url = page.url

        try:
            shot = await page.screenshot(full_page=True, type="png")
            (pages_dir / "screenshot.png").write_bytes(shot)
            manifest["resources"].append({
                "url": "(screenshot)",
                "file": "pages/screenshot.png",
                "bytes": len(shot),
                "content_type": "image/png",
            })
            manifest["total_bytes"] += len(shot)
        except Exception:
            pass

        await ctx.close()
        await browser.close()

    mapping = {}
    seen_urls = set()
    for c in captured:
        if c["url"] in seen_urls:
            continue
        seen_urls.add(c["url"])

        ct = (c["content_type"] or "").lower()
        if ct.startswith("text/html") and c["url"] == final_url:
            continue

        fname = safe_name(c["url"])
        if "." not in Path(fname).name:
            ext = mimetypes.guess_extension(ct.split(";")[0]) or ".bin"
            fname += ext

        target = resources_dir / fname
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(c["body"])
        except Exception as e:
            manifest["resources"].append({"url": c["url"], "error": str(e)})
            continue

        relfile = str(target.relative_to(out_root))
        mapping[c["url"]] = relfile
        if "?" in c["url"]:
            mapping[c["url"].split("?", 1)[0]] = relfile

        manifest["resources"].append({
            "url": c["url"],
            "file": relfile,
            "bytes": len(c["body"]),
            "content_type": ct,
            "status": c["status"],
        })
        manifest["total_bytes"] += len(c["body"])

        if c["resource_type"] == "xhr" or "json" in ct:
            api_entry = {
                "url": c["url"],
                "method": c["method"],
                "status": c["status"],
                "content_type": ct,
                "response_file": relfile,
                "post_data": c["post_data"],
            }
            if "json" in ct:
                try:
                    api_entry["json_preview"] = json.loads(
                        c["body"].decode("utf-8", "ignore")
                    )
                except Exception:
                    pass
            manifest["api_calls"].append(api_entry)

    for k, v in api_seen.items():
        if not any(a["url"] == v["url"] for a in manifest["api_calls"]):
            manifest["api_calls"].append({
                "url": v["url"],
                "method": v["method"],
                "status": None,
                "headers": v["headers"],
                "post_data": v["post_data"],
                "note": "request terdeteksi, response tidak tertangkap",
            })

    for c in captured:
        ct = (c["content_type"] or "").lower()
        if not ct.startswith("text/css"):
            continue
        relfile = mapping.get(c["url"])
        if not relfile:
            continue
        try:
            text = c["body"].decode("utf-8", "ignore")
            new = rewrite_css(text, c["url"], relfile, mapping)
            (out_root / relfile).write_text(new, encoding="utf-8")
        except Exception:
            pass

    rewritten_html = rewrite_html(final_html, final_url, mapping)
    (pages_dir / "index.html").write_text(rewritten_html, encoding="utf-8")
    manifest["total_bytes"] += len(rewritten_html.encode("utf-8", "ignore"))

    manifest["pages"].append({
        "requested": url,
        "final_url": final_url,
        "html_file": "pages/index.html",
        "html_bytes": len(rewritten_html.encode("utf-8", "ignore")),
        "rewritten": True,
    })

    endpoints = build_api_endpoints(manifest["api_calls"])
    (out_root / "api_endpoints.json").write_text(
        json.dumps(endpoints, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    manifest["api_endpoints_count"] = len(endpoints)

    serve_py = '''#!/usr/bin/env python3
import http.server
import socketserver
import sys
from pathlib import Path

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
ROOT = Path(__file__).parent / "pages"

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)
    def log_message(self, fmt, *args):
        pass

with socketserver.TCPServer(("", PORT), Handler) as httpd:
    print(f"serving on http://localhost:{PORT}")
    print("tekan Ctrl+C buat stop")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
'''
    (out_root / "serve.py").write_text(serve_py, encoding="utf-8")

    readme = f"""# Hasil Clone: {url}

## cara jalanin
1. extract zip ini
2. buka terminal di folder ini
3. jalankan: python serve.py
4. buka http://localhost:8080 di browser

alternatif: python -m http.server 8080 --directory pages

## isi
- pages/index.html       HTML final, path udah di-rewrite ke lokal
- pages/screenshot.png   screenshot full page
- resources/             semua JS, CSS, gambar, font, JSON
- api_endpoints.json     daftar endpoint API penting
- manifest.json          metadata lengkap
- serve.py               HTTP server preview

## catatan
- aset eksternal (CDN) tetep URL absolut kalau gak ke-capture
- cuma 1 halaman (URL yang lo masukin)
"""
    (out_root / "README.md").write_text(readme, encoding="utf-8")

    (out_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    return manifest


def make_zip(out_root: Path) -> Path:
    zip_path = out_root.parent / f"{out_root.name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in out_root.rglob("*"):
            if f.is_file():
                z.write(f, f.relative_to(out_root.parent))
    return zip_path