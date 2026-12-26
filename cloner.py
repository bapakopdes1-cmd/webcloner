"""
Caya WebCloner — maximal capture + progress callback.

- SEMUA response jaringan (page + context/iframe/worker)
- SEMUA request (method, url, headers, post_data, post_data_buffer)
- request failed / aborted / cors -> tetap dicatat
- api_calls: xhr/fetch, non-asset ct, non-GET, URL ber-hint API
- WebSocket frames (send/recv)
- HAR export -> network.har
- cookie + localStorage + sessionStorage -> storage.json
- multi-page crawl + auto-scroll + auto-click
- rewrite path HTML + CSS -> lokal
- replay_scripts/curl.sh + requests.py
- api_endpoints.json + manifest.json + serve.py + README.md
- progress(percent, stage) 1..100
- ZIP
"""
import base64
import json
import mimetypes
import os
import re
import time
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
    "application/wasm", "text/plain", "application/octet-stream",
    "application/x-www-form-urlencoded", "multipart/",
    "application/grpc", "application/problem+json",
    "application/ld+json",
)

ASSET_TYPES = (
    "text/html", "text/css", "application/javascript",
    "text/javascript", "image/", "font/", "application/font",
    "application/wasm",
)

PAGE_EXTS = (".html", ".htm", ".php", ".asp", ".aspx", ".jsp")

API_HINTS = ("/api/", "/v1/", "/v2/", "/v3/", "/graphql",
             "/rest/", "/rpc/", "/gql", "/auth/", "/oauth",
             "/token", "/session", "/login", "/logout",
             "/wp-json/", "/_next/data/", "/_next/webpack-hmr")


async def _emit(progress, percent: int, stage: str = ""):
    if progress is None:
        return
    try:
        await progress(int(max(1, min(100, percent))), stage)
    except Exception:
        pass


def safe_name(url: str) -> str:
    p = urlparse(url)
    path = unquote(p.path) or "/"
    if path.endswith("/"):
        path += "index.html"
    name = re.sub(r"[^A-Za-z0-9._\-/]", "_", path).lstrip("/")
    if p.query:
        q = re.sub(r"[^A-Za-z0-9._\-=&]", "_", p.query)[:60]
        name += "__" + q
    return name or "file"


def is_keep(content_type: str) -> bool:
    ct = (content_type or "").lower()
    return any(ct.startswith(k) for k in KEEP_TYPES)


def is_asset_ct(content_type: str) -> bool:
    ct = (content_type or "").lower()
    return any(ct.startswith(k) for k in ASSET_TYPES)


def _pick_target(url: str, mapping: dict):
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


def rewrite_html(html: str, final_url: str, mapping: dict, page_rel: str) -> str:
    soup = BeautifulSoup(html, "lxml")

    def resolve(raw: str):
        if not raw:
            return None
        if raw.startswith(("data:", "javascript:", "mailto:", "tel:", "#")):
            return None
        absu = urljoin(final_url, raw)
        tgt = _pick_target(absu, mapping)
        if not tgt:
            return None
        return rel_path(page_rel, tgt)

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


async def do_autoscroll(page):
    stable = 0
    for _ in range(25):
        try:
            h = await page.evaluate("document.body ? document.body.scrollHeight : 0")
        except Exception:
            break
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(700)
        try:
            h2 = await page.evaluate("document.body ? document.body.scrollHeight : 0")
        except Exception:
            break
        if h2 <= h:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0


async def do_clicks(page, selectors):
    for sel in selectors:
        sel = sel.strip()
        if not sel:
            continue
        try:
            els = await page.query_selector_all(sel)
        except Exception:
            continue
        for el in els[:10]:
            try:
                await el.click(timeout=1500)
                await page.wait_for_timeout(700)
            except Exception:
                pass


async def capture_page(ctx, url, wait_ms, auto_scroll, click_selectors,
                       progress=None, p_base=0, p_span=10):
    page = await ctx.new_page()
    captured = []
    console_msgs = []
    requests_all = []
    failed_requests = []
    api_seen = {}
    ws_frames = []

    await _emit(progress, p_base + 1, f"buka {url[:60]}")

    async def on_response(resp):
        try:
            ct = resp.headers.get("content-type", "")
            if not is_keep(ct):
                return
            body = await resp.body()
            req = resp.request
            post_b64 = None
            try:
                pd = req.post_data_buffer
                if pd:
                    post_b64 = base64.b64encode(pd).decode("ascii")
            except Exception:
                pass
            captured.append({
                "url": resp.url,
                "status": resp.status,
                "method": req.method,
                "content_type": ct,
                "body": body,
                "post_data": req.post_data,
                "post_data_b64": post_b64,
                "resource_type": req.resource_type,
                "req_headers": dict(req.headers),
                "res_headers": dict(resp.headers),
            })
        except Exception:
            pass

    ctx.on("response", on_response)
    page.on("response", on_response)
    page.on("console", lambda m: console_msgs.append({"type": m.type, "text": m.text[:500]}))

    def on_request(req):
        try:
            rt = req.resource_type
            entry = {
                "url": req.url,
                "method": req.method,
                "resource_type": rt,
                "headers": dict(req.headers),
                "post_data": req.post_data,
            }
            try:
                pd = req.post_data_buffer
                if pd:
                    entry["post_data_b64"] = base64.b64encode(pd).decode("ascii")
            except Exception:
                pass
            requests_all.append(entry)

            u = req.url.lower()
            if rt in ("xhr", "fetch") or req.method != "GET" or any(h in u for h in API_HINTS):
                key = (req.method, req.url)
                if key not in api_seen:
                    api_seen[key] = entry
        except Exception:
            pass

    page.on("request", on_request)

    def on_request_failed(req):
        try:
            entry = {
                "url": req.url,
                "method": req.method,
                "resource_type": req.resource_type,
                "failure": str(req.failure) if req.failure else "unknown",
                "headers": dict(req.headers),
                "post_data": req.post_data,
            }
            failed_requests.append(entry)
            u = req.url.lower()
            if req.resource_type in ("xhr", "fetch") or req.method != "GET" or any(h in u for h in API_HINTS):
                key = (req.method, req.url)
                if key not in api_seen:
                    api_seen[key] = {**entry, "note": "request gagal / aborted"}
        except Exception:
            pass

    page.on("requestfailed", on_request_failed)

    def on_websocket(ws):
        try:
            ws_frames.append({"dir": "open", "url": ws.url})
            ws.on("framesent", lambda p: ws_frames.append({"dir": "send", "url": ws.url, "data": str(p)[:5000]}))
            ws.on("framereceived", lambda p: ws_frames.append({"dir": "recv", "url": ws.url, "data": str(p)[:5000]}))
        except Exception:
            pass

    page.on("websocket", on_websocket)

    goto_err = None
    try:
        await page.goto(url, wait_until="networkidle", timeout=90000)
    except Exception as e:
        goto_err = str(e)
    await _emit(progress, p_base + max(2, int(p_span * 0.4)), "halaman dimuat — tunggu network idle")
    await page.wait_for_timeout(wait_ms)
    await _emit(progress, p_base + max(3, int(p_span * 0.5)), "menunggu dinamis / JS")

    if auto_scroll:
        try:
            await _emit(progress, p_base + max(4, int(p_span * 0.6)), "auto-scroll (lazy load)")
            await do_autoscroll(page)
        except Exception:
            pass

    if click_selectors:
        try:
            await _emit(progress, p_base + max(5, int(p_span * 0.7)), "auto-click selector")
            await do_clicks(page, click_selectors)
        except Exception:
            pass

    final_html = await page.content()
    final_url = page.url

    try:
        shot = await page.screenshot(full_page=True, type="png")
    except Exception:
        shot = None

    try:
        ls = await page.evaluate("Object.entries(localStorage)")
    except Exception:
        ls = []
    try:
        ss = await page.evaluate("Object.entries(sessionStorage)")
    except Exception:
        ss = []
    try:
        cookies = await ctx.cookies()
    except Exception:
        cookies = []

    try:
        ctx.remove_listener("response", on_response)
    except Exception:
        pass
    await page.close()
    await _emit(progress, p_base + p_span, "halaman selesai di-capture")

    return {
        "requested_url": url,
        "final_url": final_url,
        "final_html": final_html,
        "screenshot": shot,
        "captured": captured,
        "requests_all": requests_all,
        "failed_requests": failed_requests,
        "console": console_msgs,
        "api_seen": api_seen,
        "ws_frames": ws_frames,
        "localStorage": ls,
        "sessionStorage": ss,
        "cookies": cookies,
        "goto_error": goto_err,
    }


def _hdr_list(d: dict):
    return [{"name": k, "value": str(v)} for k, v in (d or {}).items()]


def build_har(pages_capture: list, started: float):
    entries = []
    for pc in pages_capture:
        for c in pc["captured"]:
            body = c["body"] or b""
            ct = c.get("content_type", "")
            try:
                text = body.decode("utf-8")
                encoding = None
                content_text = text
            except Exception:
                content_text = base64.b64encode(body).decode("ascii")
                encoding = "base64"
            entry = {
                "startedDateTime": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(started)),
                "time": 0,
                "request": {
                    "method": c.get("method", "GET"),
                    "url": c.get("url", ""),
                    "httpVersion": "HTTP/1.1",
                    "cookies": [],
                    "headers": _hdr_list(c.get("req_headers", {})),
                    "queryString": [],
                    "headersSize": -1,
                    "bodySize": len((c.get("post_data") or "").encode("utf-8")),
                    "postData": {
                        "mimeType": "application/x-www-form-urlencoded",
                        "text": c.get("post_data") or "",
                    } if c.get("post_data") else None,
                },
                "response": {
                    "status": c.get("status", 0),
                    "statusText": "",
                    "httpVersion": "HTTP/1.1",
                    "cookies": [],
                    "headers": _hdr_list(c.get("res_headers", {})),
                    "content": {
                        "size": len(body),
                        "mimeType": ct,
                        "text": content_text,
                        **({"encoding": encoding} if encoding else {}),
                    },
                    "redirectURL": "",
                    "headersSize": -1,
                    "bodySize": len(body),
                },
                "cache": {},
                "timings": {"send": 0, "wait": 0, "receive": 0},
            }
            entries.append(entry)
    return {
        "log": {
            "version": "1.2",
            "creator": {"name": "Caya WebCloner", "version": "v-final"},
            "entries": entries,
        }
    }


def _extract_links(html: str, base_url: str) -> list:
    soup = BeautifulSoup(html, "lxml")
    out = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        absu = urljoin(base_url, href)
        p = urlparse(absu)
        if p.scheme not in ("http", "https"):
            continue
        if p.path.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".svg",
                                    ".webp", ".ico", ".css", ".js", ".pdf",
                                    ".zip", ".mp4", ".mp3", ".woff", ".woff2",
                                    ".ttf", ".eot", ".json", ".xml")):
            continue
        if p.path and "." in os.path.basename(p.path):
            if not p.path.lower().endswith(PAGE_EXTS):
                continue
        absu = absu.split("#", 1)[0]
        out.add(absu)
    return sorted(out)


def build_api_endpoints(api_calls: list):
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
        entry = {
            "method": m,
            "url": u,
            "status": a.get("status"),
            "content_type": ct,
            "request_headers": a.get("req_headers") or a.get("headers") or {},
            "request_body": a.get("post_data"),
        }
        if a.get("post_data_b64"):
            entry["request_body_b64"] = a["post_data_b64"]
        if a.get("response_file"):
            entry["response_file"] = a["response_file"]
        if a.get("json_preview") is not None:
            entry["response_sample"] = a["json_preview"]
        if a.get("note"):
            entry["note"] = a["note"]
        out.append(entry)
    return out


def _bash_escape(s: str) -> str:
    return s.replace("'", "'\\''")


def make_replay_scripts(endpoints: list) -> dict:
    curl_lines = ["#!/usr/bin/env bash", "", "# auto-generated replay templates (Caya WebCloner)", ""]
    py_lines = [
        "#!/usr/bin/env python3",
        "import requests, json",
        "",
        "S = requests.Session()",
        "",
    ]
    for i, e in enumerate(endpoints):
        curl_lines.append(f"# [{i}] {e['method']} {e['url']}")
        hdr_args = []
        for k, v in (e.get("request_headers") or {}).items():
            hdr_args.append(f"-H '{_bash_escape(k)}: {_bash_escape(str(v))}'")
        data_arg = ""
        if e.get("request_body"):
            data_arg = f"--data '{_bash_escape(str(e['request_body']))}'"
        curl_lines.append(
            f"curl -X {e['method']} '{_bash_escape(e['url'])}' "
            + " ".join(hdr_args) + (" " + data_arg if data_arg else "")
        )
        curl_lines.append("")

        py_lines.append(f"# [{i}] {e['method']} {e['url']}")
        py_lines.append(
            f"r = S.request({e['method']!r}, {e['url']!r}, headers={e.get('request_headers') or {}}, data={e.get('request_body')!r})"
        )
        py_lines.append(f"print({e['method']!r}, r.status_code, len(r.content))")
        py_lines.append("")
    return {"curl.sh": "\n".join(curl_lines), "requests.py": "\n".join(py_lines)}


async def clone(url: str, out_root: Path, wait_ms: int = 4000,
                auto_scroll: bool = True, max_pages: int = 5,
                depth: int = 1, click_selectors=None,
                progress=None) -> dict:
    out_root.mkdir(parents=True, exist_ok=True)
    resources_dir = out_root / "resources"
    resources_dir.mkdir(exist_ok=True)
    pages_dir = out_root / "pages"
    pages_dir.mkdir(exist_ok=True)
    crawled_dir = out_root / "crawled"
    crawled_dir.mkdir(exist_ok=True)

    manifest = {
        "target": url,
        "pages": [],
        "api_calls": [],
        "requests_all": [],
        "failed_requests": [],
        "resources": [],
        "console": [],
        "websocket_frames": [],
        "total_bytes": 0,
        "options": {
            "wait_ms": wait_ms,
            "auto_scroll": auto_scroll,
            "max_pages": max_pages,
            "depth": depth,
            "click_selectors": click_selectors or [],
        },
    }

    click_selectors = click_selectors or []
    seed_netloc = urlparse(url).netloc

    started = time.time()
    pages_capture = []
    all_captured = []
    all_requests = []
    all_failed = []
    all_api_seen = {}
    all_console = []
    all_ws = []
    storage = {"cookies": [], "localStorage": {}, "sessionStorage": {}}

    queue = [(url, 0)]
    seen_urls = {url}
    total_pages = 0

    await _emit(progress, 1, "memulai")
    await _emit(progress, 3, "menyiapkan browser (Chromium)")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        ctx = await browser.new_context(
            user_agent=UA,
            viewport={"width": 1440, "height": 900},
        )
        await _emit(progress, 5, "browser siap")

        crawl_span = 65
        while queue and total_pages < max_pages:
            cur_url, cur_depth = queue.pop(0)
            base = 5 + int(crawl_span * (total_pages / max(1, max_pages)))
            span = max(2, int(crawl_span / max(1, max_pages)))
            try:
                pc = await capture_page(
                    ctx, cur_url, wait_ms, auto_scroll, click_selectors,
                    progress=progress, p_base=base, p_span=span,
                )
            except Exception as e:
                manifest.setdefault("errors", []).append({"url": cur_url, "error": str(e)})
                continue

            pages_capture.append(pc)
            all_captured.extend(pc["captured"])
            all_requests.extend(pc["requests_all"])
            all_failed.extend(pc["failed_requests"])
            for k, v in pc["api_seen"].items():
                if k not in all_api_seen:
                    all_api_seen[k] = v
            all_console.extend(pc["console"])
            all_ws.extend(pc["ws_frames"])
            total_pages += 1

            if cur_depth < depth and total_pages < max_pages:
                links = _extract_links(pc["final_html"], pc["final_url"])
                for lk in links:
                    if urlparse(lk).netloc != seed_netloc:
                        continue
                    if lk in seen_urls:
                        continue
                    seen_urls.add(lk)
                    queue.append((lk, cur_depth + 1))
                    if len(queue) + total_pages >= max_pages:
                        break

        await ctx.close()
        await browser.close()

    await _emit(progress, 72, "menyimpan resource")

    mapping = {}
    seen_res = set()
    for c in all_captured:
        key = (c.get("method", "GET"), c["url"])
        if key in seen_res:
            continue
        seen_res.add(key)

        ct = (c["content_type"] or "").lower()
        if ct.startswith("text/html"):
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
            "method": c.get("method", "GET"),
            "file": relfile,
            "bytes": len(c["body"]),
            "content_type": ct,
            "status": c["status"],
        })
        manifest["total_bytes"] += len(c["body"])

        is_xhr = c.get("resource_type") in ("xhr", "fetch")
        is_api_ct = not is_asset_ct(ct)
        u_low = c["url"].lower()
        is_hint = any(h in u_low for h in API_HINTS)
        is_non_get = c.get("method") != "GET"

        if is_xhr or is_api_ct or is_hint or is_non_get:
            api_entry = {
                "url": c["url"],
                "method": c["method"],
                "status": c["status"],
                "content_type": ct,
                "response_file": relfile,
                "post_data": c["post_data"],
                "post_data_b64": c.get("post_data_b64"),
                "req_headers": c.get("req_headers", {}),
                "res_headers": c.get("res_headers", {}),
                "resource_type": c.get("resource_type"),
            }
            if "json" in ct:
                try:
                    api_entry["json_preview"] = json.loads(
                        c["body"].decode("utf-8", "ignore")
                    )
                except Exception:
                    pass
            manifest["api_calls"].append(api_entry)

    for k, v in all_api_seen.items():
        if not any(a["url"] == v["url"] and a["method"] == v["method"] for a in manifest["api_calls"]):
            manifest["api_calls"].append({
                "url": v["url"],
                "method": v["method"],
                "status": None,
                "req_headers": v.get("headers", {}),
                "post_data": v.get("post_data"),
                "post_data_b64": v.get("post_data_b64"),
                "resource_type": v.get("resource_type"),
                "note": v.get("note") or "request terdeteksi, response tidak tertangkap",
            })

    manifest["requests_all"] = all_requests[:2000]
    manifest["failed_requests"] = all_failed[:500]
    manifest["websocket_frames"] = all_ws[:2000]

    await _emit(progress, 78, "rewrite CSS")

    css_done = set()
    for c in all_captured:
        ct = (c["content_type"] or "").lower()
        if not ct.startswith("text/css"):
            continue
        relfile = mapping.get(c["url"])
        if not relfile or relfile in css_done:
            continue
        css_done.add(relfile)
        try:
            text = c["body"].decode("utf-8", "ignore")
            new = rewrite_css(text, c["url"], relfile, mapping)
            (out_root / relfile).write_text(new, encoding="utf-8")
        except Exception:
            pass

    await _emit(progress, 82, "rewrite HTML + tulis halaman")

    page_files = []
    for i, pc in enumerate(pages_capture):
        if i == 0:
            relfile = "pages/index.html"
        else:
            slug = safe_name(pc["final_url"]).replace("/", "_")[:60] or f"page{i}"
            relfile = f"crawled/{slug}/index.html"
        page_files.append(relfile)

    page_mapping = {}
    for pc, relfile in zip(pages_capture, page_files):
        page_mapping[pc["final_url"]] = relfile
        page_mapping[pc["requested_url"]] = relfile

    full_mapping = {**mapping, **page_mapping}

    for pc, relfile in zip(pages_capture, page_files):
        dst = out_root / relfile
        dst.parent.mkdir(parents=True, exist_ok=True)
        rewritten = rewrite_html(pc["final_html"], pc["final_url"], full_mapping, relfile)
        dst.write_text(rewritten, encoding="utf-8")
        manifest["total_bytes"] += len(rewritten.encode("utf-8", "ignore"))

        if pc["screenshot"]:
            shot_rel = str(Path(relfile).parent / "screenshot.png")
            shot_dst = out_root / shot_rel
            shot_dst.parent.mkdir(parents=True, exist_ok=True)
            shot_dst.write_bytes(pc["screenshot"])
            manifest["resources"].append({
                "url": "(screenshot)",
                "file": shot_rel,
                "bytes": len(pc["screenshot"]),
                "content_type": "image/png",
            })
            manifest["total_bytes"] += len(pc["screenshot"])

        manifest["pages"].append({
            "requested": pc["requested_url"],
            "final_url": pc["final_url"],
            "html_file": relfile,
            "html_bytes": len(rewritten.encode("utf-8", "ignore")),
            "rewritten": True,
            "goto_error": pc.get("goto_error"),
        })

        if pc["localStorage"]:
            storage["localStorage"][pc["final_url"]] = dict(pc["localStorage"])
        if pc["sessionStorage"]:
            storage["sessionStorage"][pc["final_url"]] = dict(pc["sessionStorage"])
        if pc["cookies"]:
            storage["cookies"].extend(pc["cookies"])

    manifest["console"] = all_console[:500]

    await _emit(progress, 88, "api_endpoints + replay scripts")

    endpoints = build_api_endpoints(manifest["api_calls"])
    (out_root / "api_endpoints.json").write_text(
        json.dumps(endpoints, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    manifest["api_endpoints_count"] = len(endpoints)

    try:
        scripts = make_replay_scripts(endpoints)
        replay_dir = out_root / "replay_scripts"
        replay_dir.mkdir(exist_ok=True)
        (replay_dir / "curl.sh").write_text(scripts["curl.sh"], encoding="utf-8")
        (replay_dir / "requests.py").write_text(scripts["requests.py"], encoding="utf-8")
    except Exception as e:
        manifest["replay_scripts_error"] = str(e)

    await _emit(progress, 92, "HAR + storage")

    try:
        har = build_har(pages_capture, started)
        (out_root / "network.har").write_text(
            json.dumps(har, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as e:
        manifest["har_error"] = str(e)

    try:
        (out_root / "storage.json").write_text(
            json.dumps(storage, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass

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

    readme = f"""# Hasil Clone (Caya WebCloner): {url}

## cara jalanin
1. extract zip ini
2. buka terminal di folder ini
3. jalankan: python serve.py
4. buka http://localhost:8080 di browser

## isi
- pages/index.html
- pages/screenshot.png
- crawled/...
- resources/
- api_endpoints.json
- replay_scripts/curl.sh + requests.py
- network.har
- storage.json
- manifest.json
- serve.py
"""
    (out_root / "README.md").write_text(readme, encoding="utf-8")

    (out_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    await _emit(progress, 96, "mengemas ZIP")
    return manifest


def make_zip(out_root: Path) -> Path:
    zip_path = out_root.parent / f"{out_root.name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in out_root.rglob("*"):
            if f.is_file():
                z.write(f, f.relative_to(out_root.parent))
    return zip_path