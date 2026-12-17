from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from app.comfy_client import comfy_reachable
from app.config import settings

log = logging.getLogger("tp2v.sulphur")


async def _run_service(cmd: str) -> tuple[int, str]:
    script = settings.sulphur_service
    if not script.is_file():
        return 1, f"service script not found: {script}"
    proc = await asyncio.create_subprocess_exec(
        str(script),
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(script.parent),
    )
    out_b, _ = await proc.communicate()
    text = (out_b or b"").decode("utf-8", errors="replace").strip()
    return proc.returncode or 0, text


async def sulphur_status() -> dict:
    code, message = await _run_service("status")
    ok = await comfy_reachable()
    queue = {"running": 0, "pending": 0}
    if ok:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.get(f"{settings.comfy_url}/queue")
                if r.status_code == 200:
                    q = r.json()
                    queue["running"] = len(q.get("queue_running") or [])
                    queue["pending"] = len(q.get("queue_pending") or [])
        except Exception as e:
            log.debug("queue probe: %s", e)
    return {
        "ok": ok,
        "script_running": code == 0,
        "message": message,
        "comfy_url": settings.comfy_url,
        "queue": queue,
        "service": str(settings.sulphur_service),
    }


async def sulphur_start() -> dict:
    code, message = await _run_service("start")
    # wait briefly for health
    for _ in range(20):
        if await comfy_reachable():
            break
        await asyncio.sleep(0.5)
    status = await sulphur_status()
    status["action"] = "start"
    status["exit_code"] = code
    status["action_message"] = message
    if code != 0 and not status["ok"]:
        status["error"] = message or "start failed"
    return status


async def sulphur_stop() -> dict:
    code, message = await _run_service("stop")
    for _ in range(20):
        if not await comfy_reachable():
            break
        await asyncio.sleep(0.3)
    status = await sulphur_status()
    status["action"] = "stop"
    status["exit_code"] = code
    status["action_message"] = message
    return status
