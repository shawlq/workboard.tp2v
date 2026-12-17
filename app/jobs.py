from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.comfy_client import JobCancelled, interrupt_comfy, run_one_i2v
from app.config import settings
from app.media import concat_videos, extract_last_frame, hls_playlist_for, package_hls, safe_stem

log = logging.getLogger("tp2v.jobs")

JobStatus = Literal["queued", "running", "done", "error", "cancelled"]
JobBucket = Literal["queue", "archive", "favorites"]

CANCEL_REASON_ZH = {
    "interrupted by tp2v restart": "TP2V 服务重启，任务被中断（引擎侧可能仍在跑，请看 Comfy 队列）",
    "cancelled": "用户手动停止",
    "deleted": "任务被删除前取消",
    "stopping": "正在停止",
    "comfy_missing": "Comfy 中已无对应任务（可能被清空/中断）",
}


def _now() -> float:
    return time.time()


def human_cancel_reason(detail: str | None, error: str | None = None) -> str:
    raw = (detail or "").strip()
    if raw in CANCEL_REASON_ZH:
        return CANCEL_REASON_ZH[raw]
    if error:
        return str(error)
    if raw:
        return raw
    return "未知原因（已取消）"


def _unique_task_dir(bucket: JobBucket, name: str) -> Path:
    base = settings.bucket_dir(bucket)
    base.mkdir(parents=True, exist_ok=True)
    candidate = base / name
    if not candidate.exists():
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    alt = base / f"{name}_{uuid.uuid4().hex[:6]}"
    alt.mkdir(parents=True, exist_ok=True)
    return alt


def _rewrite_path(path: str | None, old_root: Path, new_root: Path) -> str | None:
    if not path:
        return path
    try:
        p = Path(path).resolve()
        old = old_root.resolve()
        new = new_root.resolve()
        if str(p).startswith(str(old)):
            rel = p.relative_to(old)
            return str(new / rel)
    except Exception:
        pass
    return path


def _write_prompt(task_dir: Path, prompt: str) -> None:
    (task_dir / "prompt.txt").write_text(prompt or "", encoding="utf-8")


def _write_prompts(task_dir: Path, prompts: list[str]) -> None:
    joined = "\n---\n".join(prompts)
    _write_prompt(task_dir, joined)
    for i, p in enumerate(prompts, start=1):
        (task_dir / f"prompt_{i}.txt").write_text(p or "", encoding="utf-8")


def _join_prompts(prompts: list[str]) -> str:
    return "\n---\n".join(prompts)


def _frames_missing(frame_map: dict[str, str]) -> bool:
    for p in frame_map.values():
        if p and not Path(p).is_file():
            return True
    return False


@dataclass
class ChildJob:
    id: str
    name: str
    kind: Literal["video", "merge"] = "video"
    status: JobStatus = "queued"
    progress: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    output_path: str | None = None
    error: str | None = None
    detail: str = ""
    comfy_prompt_id: str | None = None

    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at or _now()
        return max(0.0, end - self.started_at)

    def to_dict(self, parent_id: str) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "progress": round(self.progress, 1),
            "elapsed": round(self.elapsed(), 1),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "output_url": f"/api/jobs/{parent_id}/output?child={self.id}" if self.output_path else None,
            "error": self.error,
            "detail": self.detail,
        }
        # Only merge (final) child may expose HLS; seq segments stay progressive MP4.
        if self.kind == "merge" and self.output_path:
            playlist = hls_playlist_for(Path(self.output_path))
            if playlist.is_file():
                d["hls_url"] = f"/api/jobs/{parent_id}/hls/index.m3u8"
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ChildJob:
        return cls(
            id=d["id"],
            name=d.get("name", ""),
            kind=d.get("kind", "video"),
            status=d.get("status", "queued"),
            progress=float(d.get("progress") or 0),
            started_at=d.get("started_at"),
            finished_at=d.get("finished_at"),
            output_path=d.get("output_path"),
            error=d.get("error"),
            detail=d.get("detail") or "",
            comfy_prompt_id=d.get("comfy_prompt_id"),
        )


@dataclass
class Job:
    id: str
    type: Literal["video", "long"]
    title: str
    status: JobStatus = "queued"
    progress: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    output_path: str | None = None
    error: str | None = None
    detail: str = ""
    image_path: str | None = None
    prompt: str = ""
    prompts: list[str] = field(default_factory=list)
    frame_map: dict[str, str] = field(default_factory=dict)
    children: list[ChildJob] = field(default_factory=list)
    segment_count: int = 0
    work_dir: str | None = None
    comfy_prompt_id: str | None = None
    bucket: JobBucket = "queue"
    task_dir: str | None = None

    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at or _now()
        return max(0.0, end - self.started_at)

    def segment_prompts(self) -> list[str]:
        if self.prompts:
            return list(self.prompts)
        if self.segment_count > 0:
            return [self.prompt or ""] * self.segment_count
        return [self.prompt or ""]

    def frame_images_public(self) -> list[dict[str, Any]]:
        """Sorted frame list for UI: [{index, url}, ...]."""
        items: list[tuple[int, str]] = []
        for k, p in (self.frame_map or {}).items():
            if not p or not Path(p).is_file():
                continue
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            items.append((idx, p))
        items.sort(key=lambda x: x[0])
        return [
            {"index": idx, "url": f"/api/jobs/{self.id}/image?index={idx}"}
            for idx, _ in items
        ]

    def to_dict(self) -> dict[str, Any]:
        has_image = bool(self.image_path and Path(self.image_path).is_file())
        frames_ok = not _frames_missing(self.frame_map)
        frame_images = self.frame_images_public()
        d: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "status": self.status,
            "progress": round(self.progress, 1),
            "elapsed": round(self.elapsed(), 1),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "output_url": f"/api/jobs/{self.id}/output" if self.output_path else None,
            "hls_url": (
                f"/api/jobs/{self.id}/hls/index.m3u8"
                if self.output_path and hls_playlist_for(Path(self.output_path)).is_file()
                else None
            ),
            "image_url": f"/api/jobs/{self.id}/image" if has_image else None,
            "prompt": self.prompt or "",
            "prompts": self.segment_prompts() if self.type == "long" else None,
            "frame_images": frame_images if self.type == "long" else None,
            "error": self.error,
            "detail": self.detail,
            "cancel_reason": human_cancel_reason(self.detail, self.error)
            if self.status in ("cancelled", "error")
            else None,
            "segment_count": self.segment_count,
            "bucket": self.bucket,
            "can_stop": self.status == "running" and self.bucket == "queue",
            "can_delete": self.status != "running",
            "can_retry": self.status in ("cancelled", "error", "done")
            and (not self.image_path or Path(self.image_path).is_file())
            and frames_ok,
            "can_favorite": self.bucket == "archive",
            "can_archive": self.bucket == "favorites",
        }
        if self.type == "long":
            d["children"] = [c.to_dict(self.id) for c in self.children]
        return d

    def to_persist(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "status": self.status,
            "progress": self.progress,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "output_path": self.output_path,
            "error": self.error,
            "detail": self.detail,
            "image_path": self.image_path,
            "prompt": self.prompt,
            "prompts": list(self.prompts),
            "frame_map": dict(self.frame_map),
            "segment_count": self.segment_count,
            "work_dir": self.work_dir,
            "comfy_prompt_id": self.comfy_prompt_id,
            "bucket": self.bucket,
            "task_dir": self.task_dir,
            "children": [asdict(c) for c in self.children],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Job:
        children = [ChildJob.from_dict(c) for c in (d.get("children") or [])]
        bucket = d.get("bucket")
        if bucket not in ("queue", "archive", "favorites"):
            bucket = "archive" if d.get("status") == "done" else "queue"
        prompts = d.get("prompts")
        if not isinstance(prompts, list):
            prompts = []
        frame_map = d.get("frame_map")
        if not isinstance(frame_map, dict):
            frame_map = {}
        # legacy long jobs: single image_path was first frame
        if not frame_map and d.get("image_path"):
            frame_map = {"0": d["image_path"]}
        return cls(
            id=d["id"],
            type=d.get("type", "video"),
            title=d.get("title", ""),
            status=d.get("status", "queued"),
            progress=float(d.get("progress") or 0),
            started_at=d.get("started_at"),
            finished_at=d.get("finished_at"),
            output_path=d.get("output_path"),
            error=d.get("error"),
            detail=d.get("detail") or "",
            image_path=d.get("image_path"),
            prompt=d.get("prompt") or "",
            prompts=[str(p) for p in prompts],
            frame_map={str(k): str(v) for k, v in frame_map.items()},
            children=children,
            segment_count=int(d.get("segment_count") or 0),
            work_dir=d.get("work_dir"),
            comfy_prompt_id=d.get("comfy_prompt_id"),
            bucket=bucket,
            task_dir=d.get("task_dir"),
        )


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._current_job_id: str | None = None
        self._state_path = settings.data_dir / "jobs_state.json"
        self._persist_task: asyncio.Task | None = None

    def start(self) -> None:
        self._load_state()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="tp2v-worker")
        for jid in list(self._order):
            job = self._jobs.get(jid)
            if not job or job.bucket != "queue":
                continue
            if job.status == "queued":
                self._queue.put_nowait(jid)
            elif job.status == "running":
                self._queue.put_nowait(jid)

    def list_jobs(self, bucket: str | None = None) -> list[dict[str, Any]]:
        jobs = [self._jobs[jid] for jid in reversed(self._order) if jid in self._jobs]
        if bucket:
            jobs = [j for j in jobs if j.bucket == bucket]
        return [j.to_dict() for j in jobs]

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def resolve_output(self, job_id: str, child_id: str | None = None) -> Path | None:
        job = self._jobs.get(job_id)
        if not job:
            return None
        if child_id:
            for ch in job.children:
                if ch.id == child_id and ch.output_path:
                    p = Path(ch.output_path)
                    return p if p.is_file() else None
            return None
        if job.output_path:
            p = Path(job.output_path)
            return p if p.is_file() else None
        return None

    def _schedule_persist(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._save_state_sync()
            return

        async def _delayed() -> None:
            await asyncio.sleep(0.05)
            self._save_state_sync()

        if self._persist_task and not self._persist_task.done():
            self._persist_task.cancel()
        self._persist_task = loop.create_task(_delayed())

    def _save_state_sync(self) -> None:
        payload = {
            "order": list(self._order),
            "jobs": [self._jobs[jid].to_persist() for jid in self._order if jid in self._jobs],
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._state_path)

    def _migrate_job_files(self, job: Job) -> None:
        """Best-effort: move legacy outputs into bucket/task_dir."""
        target_bucket: JobBucket = job.bucket if job.bucket in ("queue", "archive", "favorites") else "queue"
        if not job.task_dir:
            # Infer name from existing work_dir or output stem
            name = None
            if job.work_dir:
                name = Path(job.work_dir).name
            elif job.output_path:
                name = Path(job.output_path).stem
            else:
                name = safe_stem(job.title) or job.id[:8]
            task_dir = _unique_task_dir(target_bucket, name)
            job.task_dir = str(task_dir)
            job.bucket = target_bucket
            if job.prompt:
                try:
                    _write_prompt(task_dir, job.prompt)
                except Exception:
                    pass

            # Move long work_dir contents into task_dir if still under outputs/
            if job.work_dir:
                old_work = Path(job.work_dir)
                if old_work.is_dir() and old_work.resolve() != task_dir.resolve():
                    try:
                        for item in old_work.iterdir():
                            dest = task_dir / item.name
                            if not dest.exists():
                                shutil.move(str(item), str(dest))
                        # rewrite paths
                        job.work_dir = str(task_dir)
                        job.image_path = _rewrite_path(job.image_path, old_work, task_dir)
                        job.frame_map = {
                            k: _rewrite_path(v, old_work, task_dir) or v
                            for k, v in job.frame_map.items()
                        }
                        for ch in job.children:
                            ch.output_path = _rewrite_path(ch.output_path, old_work, task_dir)
                        try:
                            old_work.rmdir()
                        except OSError:
                            pass
                    except Exception as e:
                        log.warning("migrate work_dir for %s failed: %s", job.id, e)

            # Move final / short output into task_dir
            if job.output_path:
                out = Path(job.output_path)
                if out.is_file():
                    dest = task_dir / out.name
                    if out.resolve() != dest.resolve():
                        try:
                            if not dest.exists():
                                shutil.move(str(out), str(dest))
                            job.output_path = str(dest)
                        except Exception as e:
                            log.warning("migrate output for %s failed: %s", job.id, e)
            # Ensure short-video input image lives under task_dir
            if job.type == "video" and job.image_path:
                img = Path(job.image_path)
                try:
                    if img.is_file() and not str(img.resolve()).startswith(str(task_dir.resolve())):
                        dest_img = task_dir / f"input{img.suffix or '.png'}"
                        if not dest_img.exists():
                            shutil.copy2(img, dest_img)
                        job.image_path = str(dest_img)
                except Exception:
                    pass
            return

        # Already has task_dir: ensure it sits under the declared bucket
        td = Path(job.task_dir)
        if not td.exists():
            return
        expected_parent = settings.bucket_dir(job.bucket).resolve()
        if td.parent.resolve() != expected_parent:
            try:
                dest = _unique_task_dir(job.bucket, td.name)
                # _unique_task_dir already created empty dest — remove and move
                dest.rmdir()
                shutil.move(str(td), str(dest))
                old = td
                job.task_dir = str(dest)
                job.work_dir = _rewrite_path(job.work_dir, old, dest)
                job.image_path = _rewrite_path(job.image_path, old, dest)
                job.output_path = _rewrite_path(job.output_path, old, dest)
                job.frame_map = {
                    k: _rewrite_path(v, old, dest) or v for k, v in job.frame_map.items()
                }
                for ch in job.children:
                    ch.output_path = _rewrite_path(ch.output_path, old, dest)
            except Exception as e:
                log.warning("relocate task_dir for %s failed: %s", job.id, e)

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("load jobs_state failed: %s", e)
            return
        jobs = data.get("jobs") or []
        order = data.get("order") or [j["id"] for j in jobs]
        for raw in jobs:
            try:
                job = Job.from_dict(raw)
            except Exception as e:
                log.warning("skip bad job record: %s", e)
                continue
            if job.status == "cancelled" and job.detail == "interrupted by tp2v restart":
                job.status = "running"
                job.finished_at = None
                job.detail = "reconnecting"
                job.error = None
                job.bucket = "queue"
                for ch in job.children:
                    if ch.status == "cancelled" and ch.detail == "interrupted by tp2v restart":
                        ch.status = "running" if ch.kind == "video" else "queued"
                        ch.finished_at = None
                        ch.detail = "reconnecting"
                        ch.error = None
            elif job.status == "running":
                job.detail = job.detail or "reconnecting"
                job.bucket = "queue"
            try:
                self._migrate_job_files(job)
            except Exception as e:
                log.warning("migrate job %s failed: %s", job.id, e)
            self._jobs[job.id] = job
        self._order = [jid for jid in order if jid in self._jobs]
        for jid in self._jobs:
            if jid not in self._order:
                self._order.append(jid)
        self._save_state_sync()
        log.info("loaded %d jobs from %s", len(self._jobs), self._state_path)

    def _move_job_bucket(self, job: Job, target: JobBucket) -> None:
        if job.bucket == target:
            return
        old_dir = Path(job.task_dir) if job.task_dir else None
        if not old_dir or not old_dir.is_dir():
            # No dir to move — just flip bucket
            job.bucket = target
            if not job.task_dir:
                name = safe_stem(job.title) or job.id[:8]
                td = _unique_task_dir(target, name)
                job.task_dir = str(td)
            return

        dest_parent = settings.bucket_dir(target)
        dest_parent.mkdir(parents=True, exist_ok=True)
        dest = dest_parent / old_dir.name
        if dest.exists():
            dest = dest_parent / f"{old_dir.name}_{uuid.uuid4().hex[:6]}"
        shutil.move(str(old_dir), str(dest))
        job.bucket = target
        job.task_dir = str(dest)
        job.work_dir = _rewrite_path(job.work_dir, old_dir, dest)
        job.image_path = _rewrite_path(job.image_path, old_dir, dest)
        job.output_path = _rewrite_path(job.output_path, old_dir, dest)
        job.frame_map = {
            k: _rewrite_path(v, old_dir, dest) or v for k, v in job.frame_map.items()
        }
        for ch in job.children:
            ch.output_path = _rewrite_path(ch.output_path, old_dir, dest)
        log.info("moved job %s to %s (%s)", job.id, target, dest)

    async def enqueue_batch(self, images: list[tuple[Path, str]], prompt: str) -> list[str]:
        ids: list[str] = []
        for path, orig_name in images:
            stem = safe_stem(orig_name)
            task_dir = _unique_task_dir("queue", stem)
            _write_prompt(task_dir, prompt)
            suffix = Path(orig_name).suffix or ".png"
            image_copy = task_dir / f"input{suffix}"
            shutil.copy2(path, image_copy)
            out = task_dir / f"{stem}.mp4"
            job = Job(
                id=str(uuid.uuid4()),
                type="video",
                title=out.name,
                prompt=prompt,
                image_path=str(image_copy),
                output_path=str(out),
                bucket="queue",
                task_dir=str(task_dir),
                work_dir=str(task_dir),
            )
            self._register(job)
            await self._queue.put(job.id)
            ids.append(job.id)
        self._schedule_persist()
        return ids

    async def enqueue_long(
        self,
        *,
        frames: list[tuple[int, Path, str]],
        prompts: list[str],
        segment_count: int,
        orig_name: str = "t2v",
    ) -> str:
        if segment_count < 1:
            raise ValueError("segment_count must be >= 1")
        if len(prompts) != segment_count:
            raise ValueError("prompts length must equal segment_count")
        stem = safe_stem(orig_name) if orig_name else "t2v"
        task_dir = _unique_task_dir("queue", f"{stem}_long")
        _write_prompts(task_dir, prompts)

        frame_map: dict[str, str] = {}
        for idx, src, name in frames:
            suffix = Path(name).suffix or Path(src).suffix or ".png"
            dest = task_dir / f"frame_{idx}{suffix}"
            shutil.copy2(src, dest)
            frame_map[str(idx)] = str(dest)

        first_path = frame_map.get("0")

        children: list[ChildJob] = []
        for i in range(1, segment_count + 1):
            children.append(ChildJob(id=str(uuid.uuid4()), name=f"seq{i}.mp4", kind="video"))
        children.append(ChildJob(id=str(uuid.uuid4()), name="merge", kind="merge"))
        final = task_dir / f"{stem}_long.mp4"

        job = Job(
            id=str(uuid.uuid4()),
            type="long",
            title=f"{stem}_long ({segment_count} segs)",
            prompt=_join_prompts(prompts),
            prompts=list(prompts),
            frame_map=frame_map,
            image_path=first_path,
            segment_count=segment_count,
            children=children,
            work_dir=str(task_dir),
            output_path=str(final),
            bucket="queue",
            task_dir=str(task_dir),
        )
        self._register(job)
        await self._queue.put(job.id)
        self._schedule_persist()
        return job.id

    def _register(self, job: Job) -> None:
        self._jobs[job.id] = job
        self._order.append(job.id)

    async def stop_job(self, job_id: str) -> dict[str, Any]:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job.status != "running":
                raise ValueError("只有正在运行的任务可以停止")
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()
            job.detail = "stopping"
            self._schedule_persist()
        await interrupt_comfy()
        return job.to_dict()

    async def delete_jobs(self, job_ids: list[str]) -> dict[str, Any]:
        deleted: list[str] = []
        skipped: list[dict[str, str]] = []
        async with self._lock:
            for job_id in job_ids:
                job = self._jobs.get(job_id)
                if not job:
                    skipped.append({"id": job_id, "reason": "not_found"})
                    continue
                if job.status == "running":
                    skipped.append({"id": job_id, "reason": "running"})
                    continue
                if job.status == "queued":
                    job.status = "cancelled"
                    job.finished_at = _now()
                    job.detail = "deleted"
                # Remove task directory when present
                if job.task_dir:
                    td = Path(job.task_dir)
                    if td.is_dir() and str(td.resolve()).startswith(str(settings.data_dir.resolve())):
                        try:
                            shutil.rmtree(td)
                        except Exception as e:
                            log.warning("delete task_dir %s failed: %s", td, e)
                self._jobs.pop(job_id, None)
                self._cancel_events.pop(job_id, None)
                if job_id in self._order:
                    self._order.remove(job_id)
                deleted.append(job_id)
            self._schedule_persist()
        return {"deleted": deleted, "skipped": skipped}

    async def favorite_job(self, job_id: str) -> dict[str, Any]:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job.bucket != "archive":
                raise ValueError("只有归档中的任务可以收藏")
            self._move_job_bucket(job, "favorites")
            self._schedule_persist()
            return job.to_dict()

    async def archive_job(self, job_id: str) -> dict[str, Any]:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job.bucket != "favorites":
                raise ValueError("只有收藏夹中的任务可以归档")
            self._move_job_bucket(job, "archive")
            self._schedule_persist()
            return job.to_dict()

    async def retry_job(self, job_id: str) -> dict[str, Any]:
        """Re-queue a finished/cancelled/error job with the same image + prompt."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job.status == "running":
                raise ValueError("运行中的任务不能重新执行，请先停止")
            if job.status == "queued" and job.bucket == "queue":
                raise ValueError("任务已在队列中")
            if job.image_path and not Path(job.image_path).is_file():
                raise ValueError("首帧图片已丢失，无法重新执行")
            if _frames_missing(job.frame_map):
                raise ValueError("帧图片已丢失，无法重新执行")

            # Move back to queue bucket if needed
            if job.bucket != "queue":
                self._move_job_bucket(job, "queue")

            job.status = "queued"
            job.progress = 0.0
            job.started_at = None
            job.finished_at = None
            job.error = None
            job.detail = "retry"
            job.comfy_prompt_id = None
            for child in job.children:
                child.status = "queued"
                child.progress = 0.0
                child.started_at = None
                child.finished_at = None
                child.error = None
                child.detail = ""
                child.comfy_prompt_id = None
                if child.kind == "video":
                    child.output_path = None
            self._schedule_persist()

        await self._queue.put(job_id)
        return job.to_dict()

    async def _worker_loop(self) -> None:
        while True:
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            if not job or job.status == "cancelled" or job.bucket != "queue":
                self._queue.task_done()
                continue
            cancel_event = asyncio.Event()
            self._cancel_events[job_id] = cancel_event
            self._current_job_id = job_id
            try:
                if job.type == "video":
                    await self._run_video(job, cancel_event)
                else:
                    await self._run_long(job, cancel_event)
            except JobCancelled:
                self._mark_cancelled(job)
            except Exception as e:
                log.exception("job %s failed", job_id)
                if job.status != "cancelled":
                    job.status = "error"
                    job.error = str(e)
                    job.finished_at = _now()
                    job.detail = "error"
            finally:
                self._current_job_id = None
                self._cancel_events.pop(job_id, None)
                self._schedule_persist()
                self._queue.task_done()

    def _mark_cancelled(self, job: Job) -> None:
        job.status = "cancelled"
        job.finished_at = _now()
        job.detail = "cancelled"
        job.error = None
        for child in job.children:
            if child.status in ("queued", "running"):
                child.status = "cancelled"
                child.finished_at = _now()
                child.detail = "cancelled"

    async def _run_video(self, job: Job, cancel_event: asyncio.Event) -> None:
        job.status = "running"
        job.bucket = "queue"
        if job.started_at is None:
            job.started_at = _now()
        job.progress = max(job.progress, 0.0)
        job.finished_at = None
        self._schedule_persist()
        image = Path(job.image_path) if job.image_path else None
        if image is None or not image.is_file():
            raise RuntimeError("批量任务缺少首帧图片")
        out = Path(job.output_path or "")

        async def on_progress(pct: float, detail: str) -> None:
            if pct >= 0:
                job.progress = pct
            job.detail = detail

        async def on_prompt_id(pid: str) -> None:
            job.comfy_prompt_id = pid
            self._schedule_persist()

        try:
            await run_one_i2v(
                image,
                job.prompt,
                out,
                on_progress=on_progress,
                cancel_event=cancel_event,
                on_prompt_id=on_prompt_id,
                existing_prompt_id=job.comfy_prompt_id,
            )
        except RuntimeError as e:
            if "Comfy 中已无此任务" in str(e):
                job.comfy_prompt_id = None
                self._schedule_persist()
                await run_one_i2v(
                    image,
                    job.prompt,
                    out,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                    on_prompt_id=on_prompt_id,
                )
            else:
                raise
        if cancel_event.is_set():
            raise JobCancelled("stopped by user")
        try:
            await asyncio.to_thread(package_hls, out)
        except Exception as e:
            log.warning("HLS package failed for job %s (%s): %s", job.id, out, e)
        job.progress = 100.0
        job.status = "done"
        job.finished_at = _now()
        job.detail = "done"
        self._move_job_bucket(job, "archive")

    async def _run_long(self, job: Job, cancel_event: asyncio.Event) -> None:
        job.status = "running"
        job.bucket = "queue"
        if job.started_at is None:
            job.started_at = _now()
        job.finished_at = None
        self._schedule_persist()
        work = Path(job.work_dir or job.task_dir or "")
        frame_map = job.frame_map or {}
        if not frame_map and job.image_path and Path(job.image_path).is_file():
            frame_map = {"0": job.image_path}

        def _frame_path(key: str | int) -> Path | None:
            p = frame_map.get(str(key))
            if p and Path(p).is_file():
                return Path(p)
            return None

        # 第 1 段首帧 = 序号 0；后续段由上一段尾帧续写
        current_image: Path | None = _frame_path(0)
        prompts = job.segment_prompts()
        seq_paths: list[Path] = []
        video_children = [c for c in job.children if c.kind == "video"]
        merge_child = next(c for c in job.children if c.kind == "merge")
        total_steps = len(video_children) + 1

        for idx, child in enumerate(video_children):
            if cancel_event.is_set():
                raise JobCancelled("stopped by user")
            seg_no = idx + 1  # 1-based segment number
            seg_prompt = prompts[idx] if idx < len(prompts) else (job.prompt or "")
            last_image = _frame_path(seg_no)
            out = work / child.name
            if child.status == "done" and out.is_file():
                seq_paths.append(out)
                if idx < len(video_children) - 1:
                    if last_image is not None:
                        current_image = last_image
                    else:
                        next_frame = work / f"last_{seg_no}.png"
                        if not next_frame.is_file():
                            await asyncio.to_thread(extract_last_frame, out, next_frame)
                        current_image = next_frame
                continue

            child.status = "running"
            if child.started_at is None:
                child.started_at = _now()
            child.finished_at = None
            self._schedule_persist()

            async def on_progress(pct: float, detail: str, ch: ChildJob = child) -> None:
                if pct >= 0:
                    ch.progress = pct
                ch.detail = detail
                done_weight = idx + (max(pct, 0) / 100.0)
                job.progress = min(99.0, 100.0 * done_weight / total_steps)
                job.detail = f"{ch.name}: {detail}"

            async def on_prompt_id(pid: str, ch: ChildJob = child) -> None:
                ch.comfy_prompt_id = pid
                job.comfy_prompt_id = pid
                self._schedule_persist()

            try:
                try:
                    await run_one_i2v(
                        current_image,
                        seg_prompt,
                        out,
                        on_progress=on_progress,
                        cancel_event=cancel_event,
                        on_prompt_id=on_prompt_id,
                        existing_prompt_id=child.comfy_prompt_id,
                        last_image_path=last_image,
                    )
                except RuntimeError as e:
                    if "Comfy 中已无此任务" in str(e):
                        child.comfy_prompt_id = None
                        await run_one_i2v(
                            current_image,
                            seg_prompt,
                            out,
                            on_progress=on_progress,
                            cancel_event=cancel_event,
                            on_prompt_id=on_prompt_id,
                            last_image_path=last_image,
                        )
                    else:
                        raise
                if cancel_event.is_set():
                    raise JobCancelled("stopped by user")
                child.progress = 100.0
                child.status = "done"
                child.finished_at = _now()
                child.output_path = str(out)
                seq_paths.append(out)

                if idx < len(video_children) - 1:
                    if last_image is not None:
                        current_image = last_image
                    else:
                        next_frame = work / f"last_{seg_no}.png"
                        await asyncio.to_thread(extract_last_frame, out, next_frame)
                        current_image = next_frame
            except JobCancelled:
                child.status = "cancelled"
                child.finished_at = _now()
                child.detail = "cancelled"
                raise
            except Exception as e:
                child.status = "error"
                child.error = str(e)
                child.finished_at = _now()
                raise

            job.progress = 100.0 * (idx + 1) / total_steps
            self._schedule_persist()

        if cancel_event.is_set():
            raise JobCancelled("stopped by user")

        merge_child.status = "running"
        merge_child.started_at = _now()
        job.detail = "merging"
        self._schedule_persist()
        final = Path(job.output_path or "")
        try:
            await asyncio.to_thread(concat_videos, seq_paths, final)
            for p in seq_paths:
                for c in video_children:
                    if c.name == p.name:
                        c.output_path = str(p)
            merge_child.output_path = str(final)
            merge_child.progress = 100.0
            merge_child.status = "done"
            merge_child.finished_at = _now()
        except Exception as e:
            merge_child.status = "error"
            merge_child.error = str(e)
            merge_child.finished_at = _now()
            raise

        try:
            await asyncio.to_thread(package_hls, final)
        except Exception as e:
            log.warning("HLS package failed for job %s (%s): %s", job.id, final, e)

        job.progress = 100.0
        job.status = "done"
        job.finished_at = _now()
        job.detail = "done"
        self._move_job_bucket(job, "archive")


manager = JobManager()
