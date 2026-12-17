from __future__ import annotations

import asyncio
import copy
import json
import logging
import mimetypes
import random
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import websockets

from app.config import settings
from app.media import parse_prompt_video_params

log = logging.getLogger("tp2v.comfy")

VIDEO_EXTENSIONS = (".mp4", ".webm", ".mkv", ".mov", ".gif", ".webp")
ProgressCb = Callable[[float, str], Awaitable[None] | None]


class JobCancelled(Exception):
    """Raised when the user stops a running generation."""


async def interrupt_comfy() -> None:
    """Ask ComfyUI to abort the currently executing prompt (best-effort)."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(f"{settings.comfy_url}/interrupt")
    except Exception as e:
        log.warning("Comfy interrupt failed: %s", e)


def _summarize_queue_item(item: list) -> dict[str, Any]:
    """Comfy queue item: [number, prompt_id, prompt_dict, extra, outputs_to_execute]."""
    prompt_id = str(item[1]) if len(item) > 1 else ""
    prompt = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
    inputs = ((prompt.get("131") or {}).get("inputs")) or {}
    text = str(inputs.get("prompt") or "")[:80]
    prefix = ((prompt.get("92") or {}).get("inputs") or {}).get("filename_prefix") or ""
    length = inputs.get("length")
    wh = None
    if inputs.get("width") and inputs.get("height"):
        wh = f"{inputs['width']}x{inputs['height']}"
    return {
        "prompt_id": prompt_id,
        "prompt": text,
        "filename_prefix": prefix,
        "length": length,
        "size": wh,
        "number": item[0] if item else None,
    }


async def get_comfy_queue() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        r = await client.get(f"{settings.comfy_url}/queue")
        r.raise_for_status()
        q = r.json()
    running = [_summarize_queue_item(x) for x in (q.get("queue_running") or [])]
    pending = [_summarize_queue_item(x) for x in (q.get("queue_pending") or [])]
    return {
        "running": running,
        "pending": pending,
        "running_count": len(running),
        "pending_count": len(pending),
    }


async def clear_comfy_pending() -> dict[str, Any]:
    """Clear all waiting prompts (does not stop the one currently running)."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(f"{settings.comfy_url}/queue", json={"clear": True})
        r.raise_for_status()
    return await get_comfy_queue()


async def delete_comfy_prompts(prompt_ids: list[str]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(f"{settings.comfy_url}/queue", json={"delete": prompt_ids})
        r.raise_for_status()
    return await get_comfy_queue()


async def interrupt_and_clear_comfy() -> dict[str, Any]:
    await interrupt_comfy()
    await asyncio.sleep(0.3)
    return await clear_comfy_pending()


def load_workflow() -> dict:
    return json.loads(settings.workflow_path.read_text(encoding="utf-8"))


async def comfy_reachable() -> bool:
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{settings.comfy_url}/system_stats")
            return r.status_code == 200
    except Exception:
        return False


async def upload_image(image_path: Path) -> str:
    mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
    data = image_path.read_bytes()
    async with httpx.AsyncClient(timeout=60.0) as client:
        files = {"image": (image_path.name, data, mime)}
        form = {"type": "input"}
        r = await client.post(f"{settings.comfy_url}/api/upload/image", files=files, data=form)
        r.raise_for_status()
        body = r.json()
    name = body.get("name")
    if not name:
        raise RuntimeError(f"Comfy upload missing name: {body}")
    return name


def _patch_workflow(
    workflow: dict,
    *,
    prompt: str,
    image_name: str | None,
    width: int,
    height: int,
    length: int,
    seed: int | None = None,
    last_image_name: str | None = None,
) -> dict:
    wf = copy.deepcopy(workflow)
    if "131" in wf:
        inputs = wf["131"].setdefault("inputs", {})
        inputs["prompt"] = prompt
        inputs["width"] = width
        inputs["height"] = height
        inputs["length"] = length
        if image_name:
            if "136" in wf:
                inputs["first_frame"] = ["136", 0]
            elif "135" in wf:
                inputs["first_frame"] = ["135", 0]
            else:
                inputs["first_frame"] = None
        else:
            # 无首帧：纯提示词生成；去掉 LoadImage 链路，避免 Comfy 校验失败
            inputs["first_frame"] = None
            wf.pop("135", None)
            wf.pop("136", None)
        if last_image_name:
            # MiniMaxH3ImageToVideo 内部会对 last_frame 做 cover-crop；直接 LoadImage 即可
            wf["137"] = {
                "class_type": "LoadImage",
                "inputs": {"image": last_image_name},
            }
            inputs["last_frame"] = ["137", 0]
        else:
            inputs.pop("last_frame", None)
            wf.pop("137", None)
    if image_name:
        if "135" in wf:
            wf["135"].setdefault("inputs", {})["image"] = image_name
        if "136" in wf:
            pad = wf["136"].setdefault("inputs", {})
            pad["target_width"] = width
            pad["target_height"] = height
    if "129" in wf:
        wf["129"].setdefault("inputs", {})["noise_seed"] = seed if seed is not None else random.randint(0, 2**53)
    if "130" in wf:
        wf["130"].setdefault("inputs", {})["fps"] = float(settings.fps)
    if "92" in wf:
        wf["92"].setdefault("inputs", {})["filename_prefix"] = "video/tp2v"
    return wf


def get_video_outputs(history: dict) -> list[dict]:
    outputs: list[dict] = []
    for node_output in (history.get("outputs") or {}).values():
        for key in ("images", "gifs", "videos"):
            for entry in node_output.get(key) or []:
                if (
                    isinstance(entry, dict)
                    and str(entry.get("filename", "")).lower().endswith(VIDEO_EXTENSIONS)
                    and entry.get("type") != "input"
                ):
                    outputs.append(entry)
    saved = [e for e in outputs if e.get("type") == "output"]
    return saved or outputs


async def _download_video(entry: dict) -> bytes:
    params = {
        "filename": entry["filename"],
        "subfolder": entry.get("subfolder", ""),
        "type": entry.get("type", "output"),
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.get(f"{settings.comfy_url}/view?{urlencode(params)}")
        r.raise_for_status()
        return r.content


async def _fetch_history(prompt_id: str) -> dict | None:
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(f"{settings.comfy_url}/history/{prompt_id}")
        r.raise_for_status()
        hist = r.json()
    return hist.get(prompt_id)


async def _maybe_await(result: Any) -> None:
    if asyncio.iscoroutine(result):
        await result


def _raise_if_cancelled(cancel_event: asyncio.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelled("stopped by user")


async def _wait_prompt(
    client_id: str,
    prompt_id: str,
    *,
    timeout: float,
    on_progress: ProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
) -> dict:
    """Wait until prompt finishes. Prefer WebSocket events; poll /history as fallback."""
    base = settings.comfy_url
    ws_url = base.replace("http://", "ws://").replace("https://", "wss://") + f"/ws?clientId={client_id}"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    done = asyncio.Event()
    history_box: dict[str, Any] = {}
    last_err: list[BaseException] = []

    async def poll_history() -> None:
        while not done.is_set():
            _raise_if_cancelled(cancel_event)
            try:
                entry = await _fetch_history(prompt_id)
                if entry:
                    status = (entry.get("status") or {}).get("status_str")
                    completed = (entry.get("status") or {}).get("completed")
                    if status == "error":
                        raise RuntimeError(f"ComfyUI prompt failed: {entry.get('status')}")
                    if entry.get("outputs") or status == "success" or completed is True:
                        history_box["entry"] = entry
                        done.set()
                        return
            except JobCancelled:
                raise
            except Exception as e:
                last_err.append(e)
                log.debug("history poll: %s", e)
            try:
                await asyncio.wait_for(done.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    async def listen_ws() -> None:
        try:
            async with websockets.connect(ws_url, max_size=32 * 1024 * 1024, ping_interval=20) as ws:
                while not done.is_set():
                    _raise_if_cancelled(cancel_event)
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=min(remaining, 15.0))
                    except asyncio.TimeoutError:
                        if on_progress:
                            await _maybe_await(on_progress(-1, "waiting"))
                        continue
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    data = msg.get("data") or {}

                    if mtype == "progress":
                        value = data.get("value")
                        max_v = data.get("max") or 1
                        if on_progress and isinstance(value, (int, float)) and max_v:
                            pct = max(0.0, min(99.0, 100.0 * float(value) / float(max_v)))
                            await _maybe_await(on_progress(pct, data.get("node") or "sampling"))
                    elif mtype == "executing":
                        if data.get("prompt_id") not in (None, prompt_id):
                            continue
                        if data.get("node") is None and data.get("prompt_id") == prompt_id:
                            entry = await _fetch_history(prompt_id)
                            if entry:
                                history_box["entry"] = entry
                            done.set()
                            return
                        if on_progress and data.get("node"):
                            await _maybe_await(on_progress(-1, f"node {data['node']}"))
                    elif mtype == "execution_error":
                        if data.get("prompt_id") in (None, prompt_id):
                            raise RuntimeError(data.get("exception_message") or "ComfyUI execution_error")
                    elif mtype == "status" and on_progress:
                        q = (data.get("status") or {}).get("exec_info") or {}
                        pending = q.get("queue_remaining")
                        if pending is not None:
                            await _maybe_await(on_progress(-1, f"queue={pending}"))
        except JobCancelled:
            raise
        except Exception as e:
            last_err.append(e)
            log.warning("websocket listen ended: %s", e)

    poll_task = asyncio.create_task(poll_history())
    ws_task = asyncio.create_task(listen_ws())
    try:
        while not done.is_set():
            _raise_if_cancelled(cancel_event)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"ComfyUI video not ready after {int(timeout)}s")
            try:
                await asyncio.wait_for(done.wait(), timeout=min(remaining, 2.0))
            except asyncio.TimeoutError:
                if on_progress:
                    await _maybe_await(on_progress(-1, "waiting"))
    except JobCancelled:
        await interrupt_comfy()
        raise
    finally:
        done.set()
        for t in (poll_task, ws_task):
            t.cancel()
        await asyncio.gather(poll_task, ws_task, return_exceptions=True)

    _raise_if_cancelled(cancel_event)
    entry = history_box.get("entry") or await _fetch_history(prompt_id)
    if not entry:
        extra = f"; last_err={last_err[-1]}" if last_err else ""
        raise RuntimeError(f"history missing for prompt_id={prompt_id}{extra}")
    status = (entry.get("status") or {}).get("status_str")
    if status == "error":
        raise RuntimeError(f"ComfyUI prompt failed: {entry.get('status')}")
    return entry


async def prompt_lifecycle(prompt_id: str) -> str:
    """Return running | pending | done | error | missing for a Comfy prompt_id."""
    if not prompt_id:
        return "missing"
    try:
        q = await get_comfy_queue()
    except Exception:
        q = {"running": [], "pending": []}
    for item in q.get("running") or []:
        if item.get("prompt_id") == prompt_id:
            return "running"
    for item in q.get("pending") or []:
        if item.get("prompt_id") == prompt_id:
            return "pending"
    try:
        hist = await _fetch_history(prompt_id)
    except Exception:
        return "missing"
    if not hist:
        return "missing"
    status = (hist.get("status") or {}).get("status_str")
    if status == "error":
        return "error"
    if hist.get("outputs") or status == "success" or (hist.get("status") or {}).get("completed") is True:
        return "done"
    return "missing"


async def _save_history_video(history: dict, out_mp4: Path) -> Path:
    outputs = get_video_outputs(history)
    if not outputs:
        raise RuntimeError("工作流未产出视频（检查 SaveVideo 节点）")
    data = await _download_video(outputs[0])
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    out_mp4.write_bytes(data)
    return out_mp4


async def finish_i2v_from_prompt(
    prompt_id: str,
    out_mp4: Path,
    *,
    on_progress: ProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
) -> Path:
    """Wait for an already-submitted Comfy prompt and download its video."""
    _raise_if_cancelled(cancel_event)
    state = await prompt_lifecycle(prompt_id)
    if state == "error":
        hist = await _fetch_history(prompt_id)
        raise RuntimeError(f"ComfyUI prompt failed: {(hist or {}).get('status')}")
    if state == "missing":
        raise RuntimeError("Comfy 中已无此任务（可能已被清空或中断）")
    if state == "done":
        history = await _fetch_history(prompt_id)
        if not history:
            raise RuntimeError("history missing after done")
    else:
        if on_progress:
            await _maybe_await(on_progress(1.0, f"comfy:{state}"))
        client_id = str(uuid.uuid4())
        history = await _wait_prompt(
            client_id,
            prompt_id,
            timeout=settings.video_timeout,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )
    _raise_if_cancelled(cancel_event)
    await _save_history_video(history, out_mp4)
    if on_progress:
        await _maybe_await(on_progress(100.0, "done"))
    return out_mp4


async def run_one_i2v(
    image_path: Path | None,
    prompt: str,
    out_mp4: Path,
    *,
    on_progress: ProgressCb | None = None,
    cancel_event: asyncio.Event | None = None,
    on_prompt_id: Callable[[str], Awaitable[None] | None] | None = None,
    existing_prompt_id: str | None = None,
    last_image_path: Path | None = None,
) -> Path:
    """Run I2V/T2V. If existing_prompt_id is still alive on Comfy, resume it instead of re-submit.

    When image_path is missing, first_frame is left empty and Sulphur generates from prompt only.
    Optional last_image_path maps to MiniMaxH3ImageToVideo.last_frame.
    """
    _raise_if_cancelled(cancel_event)
    if not await comfy_reachable():
        raise RuntimeError("ComfyUI/Sulphur3 不可达（请先在 Board 启动 Sulphur3 :8188）")

    if existing_prompt_id:
        state = await prompt_lifecycle(existing_prompt_id)
        if state in ("running", "pending", "done"):
            if on_prompt_id:
                await _maybe_await(on_prompt_id(existing_prompt_id))
            return await finish_i2v_from_prompt(
                existing_prompt_id,
                out_mp4,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        if state == "error":
            hist = await _fetch_history(existing_prompt_id)
            raise RuntimeError(f"ComfyUI prompt failed: {(hist or {}).get('status')}")
        # missing → fall through and submit a new prompt

    width, height, length, _seconds = parse_prompt_video_params(
        prompt,
        default_seconds=settings.default_seconds,
        default_size=settings.default_size,
        fps=settings.fps,
    )
    uploaded: str | None = None
    if image_path is not None and Path(image_path).is_file():
        uploaded = await upload_image(Path(image_path))
    last_uploaded: str | None = None
    if last_image_path is not None and Path(last_image_path).is_file():
        last_uploaded = await upload_image(Path(last_image_path))
    _raise_if_cancelled(cancel_event)
    workflow = _patch_workflow(
        load_workflow(),
        prompt=prompt,
        image_name=uploaded,
        width=width,
        height=height,
        length=length,
        last_image_name=last_uploaded,
    )
    client_id = str(uuid.uuid4())

    async with httpx.AsyncClient(timeout=60.0) as client:
        r = await client.post(
            f"{settings.comfy_url}/prompt",
            json={"prompt": workflow, "client_id": client_id},
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Comfy /prompt failed: {r.status_code} {r.text[:500]}")
        prompt_id = r.json()["prompt_id"]

    if on_prompt_id:
        await _maybe_await(on_prompt_id(prompt_id))

    _raise_if_cancelled(cancel_event)
    if on_progress:
        await _maybe_await(on_progress(1.0, "queued"))

    history = await _wait_prompt(
        client_id,
        prompt_id,
        timeout=settings.video_timeout,
        on_progress=on_progress,
        cancel_event=cancel_event,
    )
    _raise_if_cancelled(cancel_event)
    await _save_history_video(history, out_mp4)
    if on_progress:
        await _maybe_await(on_progress(100.0, "done"))
    return out_mp4
