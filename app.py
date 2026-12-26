import asyncio
import json
import shutil
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

import cloner

app = FastAPI(title="Caya WebCloner")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
    allow_headers=["*"],
)

DOWNLOADS = Path("downloads")
DOWNLOADS.mkdir(exist_ok=True)
START_TIME = time.time()


class NoCacheStatic(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        return response


app.mount("/static", NoCacheStatic(directory="statis"), name="static")


class CloneReq(BaseModel):
    url: str
    wait_ms: int = 4000
    auto_scroll: bool = True
    max_pages: int = 5
    depth: int = 1
    click_selectors: list = []


def _job_dirs():
    dirs = [d for d in DOWNLOADS.iterdir()
            if d.is_dir() and (d / "manifest.json").exists()]
    dirs.sort(key=lambda d: (d / "manifest.json").stat().st_mtime, reverse=True)
    return dirs


def _read_manifest(job_dir: Path):
    try:
        return json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
    except Exception:
        return None


@app.get("/")
async def index():
    return FileResponse("statis/index.html")


@app.post("/api/clone/stream")
async def api_clone_stream(req: CloneReq):
    if not req.url.startswith(("http://", "https://")):
        raise HTTPException(400, "URL harus http:// atau https://")

    job_id = uuid.uuid4().hex[:10]
    out_root = DOWNLOADS / job_id
    out_root.mkdir(parents=True, exist_ok=True)

    q = asyncio.Queue()

    async def progress(percent: int, stage: str = ""):
        await q.put({"type": "progress", "percent": int(percent), "stage": stage or ""})

    async def runner():
        try:
            manifest = await cloner.clone(
                req.url, out_root,
                wait_ms=req.wait_ms,
                auto_scroll=req.auto_scroll,
                max_pages=req.max_pages,
                depth=req.depth,
                click_selectors=req.click_selectors,
                progress=progress,
            )
            zip_path = cloner.make_zip(out_root)
            await q.put({
                "type": "done",
                "job_id": job_id,
                "download_url": f"/api/download/{job_id}",
                "manifest": manifest,
                "zip_size": zip_path.stat().st_size,
            })
        except Exception as e:
            await q.put({"type": "error", "message": str(e)})
        finally:
            await q.put(None)

    async def gen():
        task = asyncio.create_task(runner())
        while True:
            item = await q.get()
            if item is None:
                break
            yield json.dumps(item) + "\n"
        await task

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.post("/api/clone")
async def api_clone(req: CloneReq):
    if not req.url.startswith(("http://", "https://")):
        raise HTTPException(400, "URL harus http:// atau https://")

    job_id = uuid.uuid4().hex[:10]
    out_root = DOWNLOADS / job_id
    out_root.mkdir(parents=True, exist_ok=True)

    try:
        manifest = await cloner.clone(
            req.url, out_root,
            wait_ms=req.wait_ms,
            auto_scroll=req.auto_scroll,
            max_pages=req.max_pages,
            depth=req.depth,
            click_selectors=req.click_selectors,
        )
    except Exception as e:
        raise HTTPException(500, f"clone gagal: {e}")

    zip_path = cloner.make_zip(out_root)

    return {
        "job_id": job_id,
        "download_url": f"/api/download/{job_id}",
        "manifest": manifest,
        "zip_size": zip_path.stat().st_size,
    }


@app.get("/api/download/{job_id}")
async def api_download(job_id: str):
    zip_path = DOWNLOADS / f"{job_id}.zip"
    if not zip_path.exists():
        raise HTTPException(404, "zip tidak ditemukan")
    return FileResponse(
        zip_path, media_type="application/zip",
        filename=f"webclone-{job_id}.zip",
    )


@app.get("/api/stats")
async def api_stats():
    jobs = _job_dirs()
    total_resources = 0
    total_api = 0
    total_bytes = 0
    total_pages = 0
    for d in jobs:
        m = _read_manifest(d)
        if not m:
            continue
        total_resources += len(m.get("resources", []))
        total_api += len(m.get("api_calls", []))
        total_bytes += m.get("total_bytes", 0)
        total_pages += len(m.get("pages", []))
    return {
        "total_jobs": len(jobs),
        "total_resources": total_resources,
        "total_api_calls": total_api,
        "total_bytes": total_bytes,
        "total_pages": total_pages,
        "uptime_seconds": int(time.time() - START_TIME),
    }


@app.get("/api/history")
async def api_history(limit: int = 20):
    out = []
    for d in _job_dirs()[:limit]:
        m = _read_manifest(d)
        if not m:
            continue
        out.append({
            "job_id": d.name,
            "target": m.get("target", ""),
            "final_url": (m.get("pages") or [{}])[0].get("final_url", ""),
            "bytes": m.get("total_bytes", 0),
            "resources": len(m.get("resources", [])),
            "api_calls": len(m.get("api_calls", [])),
            "pages": len(m.get("pages", [])),
            "console": len(m.get("console", [])),
            "time": int((d / "manifest.json").stat().st_mtime),
            "download_url": f"/api/download/{d.name}",
        })
    return {"history": out, "count": len(out)}


@app.delete("/api/history/{job_id}")
async def api_delete_history(job_id: str):
    job_dir = DOWNLOADS / job_id
    zip_path = DOWNLOADS / f"{job_id}.zip"
    if not job_dir.exists() and not zip_path.exists():
        raise HTTPException(404, "job tidak ditemukan")
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
    if zip_path.exists():
        zip_path.unlink()
    return {"deleted": job_id}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=False)