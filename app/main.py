from __future__ import annotations

import shutil
import uuid
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import comfy_client, sulphur_ctl
from app.config import ROOT, settings
from app.jobs import manager
from app.media import hls_dir_for, safe_stem

STATIC_DIR = ROOT / "static"

app = FastAPI(title="TP2V", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.on_event("startup")
async def _startup() -> None:
    manager.start()


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/api/health/comfy")
async def health_comfy() -> dict:
    return await sulphur_ctl.sulphur_status()


@app.post("/api/sulphur/start")
async def sulphur_start() -> dict:
    return await sulphur_ctl.sulphur_start()


@app.post("/api/sulphur/stop")
async def sulphur_stop() -> dict:
    return await sulphur_ctl.sulphur_stop()


@app.get("/api/comfy/queue")
async def comfy_queue() -> dict:
    if not await comfy_client.comfy_reachable():
        raise HTTPException(503, "ComfyUI/Sulphur3 不可达")
    return await comfy_client.get_comfy_queue()


@app.post("/api/comfy/queue/clear")
async def comfy_queue_clear() -> dict:
    """Clear pending Comfy prompts (running one keeps going unless interrupted)."""
    if not await comfy_client.comfy_reachable():
        raise HTTPException(503, "ComfyUI/Sulphur3 不可达")
    return await comfy_client.clear_comfy_pending()


class ComfyDeleteIn(BaseModel):
    prompt_ids: list[str] = Field(..., min_length=1)


@app.post("/api/comfy/queue/delete")
async def comfy_queue_delete(body: ComfyDeleteIn) -> dict:
    if not await comfy_client.comfy_reachable():
        raise HTTPException(503, "ComfyUI/Sulphur3 不可达")
    return await comfy_client.delete_comfy_prompts(body.prompt_ids)


@app.post("/api/comfy/interrupt")
async def comfy_interrupt() -> dict:
    if not await comfy_client.comfy_reachable():
        raise HTTPException(503, "ComfyUI/Sulphur3 不可达")
    await comfy_client.interrupt_comfy()
    return await comfy_client.get_comfy_queue()


@app.post("/api/comfy/interrupt_and_clear")
async def comfy_interrupt_and_clear() -> dict:
    """Stop current + clear all pending on Comfy."""
    if not await comfy_client.comfy_reachable():
        raise HTTPException(503, "ComfyUI/Sulphur3 不可达")
    return await comfy_client.interrupt_and_clear_comfy()


class BatchIn(BaseModel):
    image_ids: list[str] = Field(..., min_length=1)
    prompt: str = Field(default="")


class LongFrameIn(BaseModel):
    image_id: str
    index: int = Field(..., ge=0)


class LongIn(BaseModel):
    segment_count: int = Field(..., ge=1, le=64)
    prompts: list[str] = Field(default_factory=list)
    frames: list[LongFrameIn] = Field(default_factory=list)


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...)) -> dict:
    if not files:
        raise HTTPException(400, "no files")
    items = []
    for f in files:
        raw_name = f.filename or "image.png"
        stem = safe_stem(raw_name)
        suffix = Path(raw_name).suffix.lower() or ".png"
        if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}:
            suffix = ".png"
        file_id = f"{uuid.uuid4().hex}_{stem}{suffix}"
        dest = settings.uploads_dir / file_id
        with dest.open("wb") as out:
            shutil.copyfileobj(f.file, out)
        items.append(
            {
                "id": file_id,
                "name": raw_name,
                "url": f"/api/files/uploads/{file_id}",
            }
        )
    return {"files": items}


@app.post("/api/batch")
async def start_batch(body: BatchIn) -> dict:
    images: list[tuple[Path, str]] = []
    for image_id in body.image_ids:
        path = _resolve_upload(image_id)
        # recover original-ish name from id: uuid_stem.ext
        name = image_id.split("_", 1)[-1] if "_" in image_id else image_id
        images.append((path, name))
    ids = await manager.enqueue_batch(images, body.prompt)
    return {"job_ids": ids}


@app.post("/api/long")
async def start_long(body: LongIn) -> dict:
    n = body.segment_count
    prompts = list(body.prompts or [])
    if len(prompts) != n:
        raise HTTPException(400, f"prompts 数量须等于视频数量 {n}")
    if not any((p or "").strip() for p in prompts) and not body.frames:
        raise HTTPException(400, "请填写提示词，或上传帧图片")

    seen: set[int] = set()
    frames: list[tuple[int, Path, str]] = []
    for fr in body.frames or []:
        idx = int(fr.index)
        if idx < 0 or idx > n:
            raise HTTPException(400, f"帧序号须在 0～{n} 之间")
        if idx in seen:
            raise HTTPException(400, f"帧序号 {idx} 重复")
        seen.add(idx)
        image_id = (fr.image_id or "").strip()
        if not image_id:
            raise HTTPException(400, "frames.image_id 不能为空")
        path = _resolve_upload(image_id)
        name = image_id.split("_", 1)[-1] if "_" in image_id else image_id
        frames.append((idx, path, name))

    stem_name = "t2v"
    if frames:
        # prefer first-frame upload name for title stem when present
        frames_sorted = sorted(frames, key=lambda x: x[0])
        stem_name = frames_sorted[0][2]

    job_id = await manager.enqueue_long(
        frames=frames,
        prompts=prompts,
        segment_count=n,
        orig_name=stem_name,
    )
    return {"job_id": job_id}


@app.get("/api/jobs")
async def list_jobs(bucket: str | None = None) -> dict:
    if bucket and bucket not in ("queue", "archive", "favorites"):
        raise HTTPException(400, "invalid bucket")
    return {"jobs": manager.list_jobs(bucket)}


@app.get("/api/jobs/{job_id}/image")
async def job_image(job_id: str, index: int | None = None) -> FileResponse:
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "image not found")
    path_str: str | None = None
    if index is not None:
        path_str = (job.frame_map or {}).get(str(index))
    elif job.image_path:
        path_str = job.image_path
    elif job.frame_map:
        # fallback: lowest index frame
        try:
            keys = sorted(int(k) for k in job.frame_map.keys())
            if keys:
                path_str = job.frame_map.get(str(keys[0]))
        except Exception:
            path_str = None
    if not path_str:
        raise HTTPException(404, "image not found")
    path = Path(path_str).resolve()
    data_root = settings.data_dir.resolve()
    if not str(path).startswith(str(data_root)) or not path.is_file():
        raise HTTPException(404, "image not found")
    return FileResponse(path)


@app.get("/api/jobs/{job_id}/output")
async def job_output(
    job_id: str, child: str | None = None, download: bool = False
) -> FileResponse:
    path = manager.resolve_output(job_id, child)
    if not path:
        raise HTTPException(404, "output not found")
    resolved = path.resolve()
    data_root = settings.data_dir.resolve()
    if not str(resolved).startswith(str(data_root)) or not resolved.is_file():
        raise HTTPException(404, "output not found")
    media = "video/mp4" if resolved.suffix.lower() == ".mp4" else None
    if download:
        name = resolved.name
        if not name.lower().endswith(".mp4"):
            name = f"{safe_stem(resolved.stem)}.mp4"
        return FileResponse(
            resolved,
            media_type=media or "application/octet-stream",
            filename=name,
            content_disposition_type="attachment",
        )
    return FileResponse(resolved, media_type=media)


@app.get("/api/jobs/{job_id}/hls/{name}")
async def job_hls(job_id: str, name: str) -> FileResponse:
    """Serve a file from the final output's sibling `{stem}.hls/` directory."""
    if "/" in name or "\\" in name or name in (".", "..") or ".." in name:
        raise HTTPException(400, "invalid name")
    mp4 = manager.resolve_output(job_id)
    if not mp4:
        raise HTTPException(404, "output not found")
    hls_root = hls_dir_for(mp4).resolve()
    data_root = settings.data_dir.resolve()
    if not str(hls_root).startswith(str(data_root)) or not hls_root.is_dir():
        raise HTTPException(404, "hls not found")
    candidate = (hls_root / name).resolve()
    if not str(candidate).startswith(str(hls_root)) or not candidate.is_file():
        raise HTTPException(404, "hls file not found")
    suffix = candidate.suffix.lower()
    if suffix == ".m3u8":
        media = "application/vnd.apple.mpegurl"
    elif suffix == ".ts":
        media = "video/mp2t"
    else:
        media = None
    return FileResponse(candidate, media_type=media)


@app.post("/api/jobs/{job_id}/favorite")
async def favorite_job(job_id: str) -> dict:
    try:
        job = await manager.favorite_job(job_id)
    except KeyError:
        raise HTTPException(404, "job not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"job": job}


@app.post("/api/jobs/{job_id}/archive")
async def archive_job(job_id: str) -> dict:
    try:
        job = await manager.archive_job(job_id)
    except KeyError:
        raise HTTPException(404, "job not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"job": job}


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str) -> dict:
    try:
        job = await manager.retry_job(job_id)
    except KeyError:
        raise HTTPException(404, "job not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"job": job}


class JobsIdsIn(BaseModel):
    job_ids: list[str] = Field(..., min_length=1)


@app.post("/api/jobs/stop")
async def stop_job(body: JobsIdsIn) -> dict:
    """Stop running job(s). Only running jobs can be stopped."""
    results = []
    errors = []
    for job_id in body.job_ids:
        try:
            job = await manager.stop_job(job_id)
            results.append(job)
        except KeyError:
            errors.append({"id": job_id, "error": "not_found"})
        except ValueError as e:
            errors.append({"id": job_id, "error": str(e)})
    if not results and errors:
        raise HTTPException(400, detail=errors)
    return {"stopped": results, "errors": errors}


@app.post("/api/jobs/delete")
async def delete_jobs(body: JobsIdsIn) -> dict:
    """Batch-delete jobs. Running jobs are skipped (stop first)."""
    return await manager.delete_jobs(body.job_ids)


@app.get("/api/files/uploads/{name}")
async def get_upload(name: str) -> FileResponse:
    path = _safe_under(settings.uploads_dir, name)
    if not path.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(path)


@app.get("/api/files/outputs/{name}")
async def get_output(name: str) -> FileResponse:
    """Legacy flat outputs lookup; also searches queue/archive/favorites task dirs."""
    path = _safe_under(settings.outputs_dir, name)
    if path.is_file():
        media = "video/mp4" if name.endswith(".mp4") else None
        return FileResponse(path, media_type=media)
    for d in settings.outputs_dir.glob("long_*"):
        candidate = d / name
        if candidate.is_file():
            return FileResponse(candidate, media_type="video/mp4" if name.endswith(".mp4") else None)
    for bucket_dir in (settings.queue_dir, settings.archive_dir, settings.favorites_dir):
        if not bucket_dir.is_dir():
            continue
        for d in bucket_dir.iterdir():
            if not d.is_dir():
                continue
            candidate = d / name
            if candidate.is_file():
                return FileResponse(candidate, media_type="video/mp4" if name.endswith(".mp4") else None)
    raise HTTPException(404, "not found")


def _resolve_upload(image_id: str) -> Path:
    path = _safe_under(settings.uploads_dir, image_id)
    if not path.is_file():
        raise HTTPException(404, f"upload not found: {image_id}")
    return path


def _safe_under(base: Path, name: str) -> Path:
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "invalid name")
    path = (base / name).resolve()
    if not str(path).startswith(str(base.resolve())):
        raise HTTPException(400, "invalid path")
    return path
