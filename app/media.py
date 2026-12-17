from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("tp2v.media")

VIDEO_SIZE_ALLOWED = {"864x480", "480x864", "640x640"}
_PORTRAIT_HINTS = ("竖屏", "手机", "9:16", "抖音", "portrait")
_SQUARE_HINTS = ("方形", "正方形", "1:1", "square")
_LANDSCAPE_HINTS = ("横屏", "16:9", "landscape")


def get_comfyui_video_length(seconds: float, fps: float) -> int:
    return max(round(seconds * fps / 8), 1) * 8 + 1


def parse_prompt_video_params(
    prompt: str,
    *,
    default_seconds: int = 15,
    default_size: str = "864x480",
    fps: float = 24.0,
) -> tuple[int, int, int, float]:
    """Return (width, height, length_frames, seconds) from prompt hints or defaults."""
    text = prompt or ""
    lower = text.lower()

    seconds = float(default_seconds)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:s|sec|secs|seconds|秒)", lower)
    if m:
        seconds = float(m.group(1))

    size = default_size if default_size in VIDEO_SIZE_ALLOWED else "864x480"
    m_size = re.search(r"(\d+)\s*[x×]\s*(\d+)", text, re.IGNORECASE)
    if m_size:
        w, h = int(m_size.group(1)), int(m_size.group(2))
        candidate = f"{w}x{h}"
        if candidate in VIDEO_SIZE_ALLOWED:
            size = candidate
        elif h > w:
            size = "480x864"
        elif w == h:
            size = "640x640"
        else:
            size = "864x480"
    elif any(h in text or h in lower for h in _PORTRAIT_HINTS):
        size = "480x864"
    elif any(h in text or h in lower for h in _SQUARE_HINTS):
        size = "640x640"
    elif any(h in text or h in lower for h in _LANDSCAPE_HINTS):
        size = "864x480"

    width, height = (int(x) for x in size.split("x"))
    length = get_comfyui_video_length(seconds, fps)
    return width, height, length, seconds


def extract_last_frame(video_path: Path, out_png: Path) -> Path:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-sseof",
        "-0.05",
        "-i",
        str(video_path),
        "-update",
        "1",
        "-q:v",
        "2",
        "-frames:v",
        "1",
        str(out_png),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_png.is_file():
        raise RuntimeError(f"extract last frame failed: {proc.stderr[-800:]}")
    return out_png


def concat_videos(paths: list[Path], out_mp4: Path) -> Path:
    if not paths:
        raise ValueError("no videos to concat")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    list_file = out_mp4.with_suffix(".concat.txt")
    lines = []
    for p in paths:
        # ffmpeg concat demuxer: escape single quotes
        escaped = str(p.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cmd_copy = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-c",
        "copy",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd_copy, capture_output=True, text=True)
    if proc.returncode == 0 and out_mp4.is_file():
        list_file.unlink(missing_ok=True)
        return out_mp4

    cmd_reencode = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    proc2 = subprocess.run(cmd_reencode, capture_output=True, text=True)
    list_file.unlink(missing_ok=True)
    if proc2.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError(f"concat failed: {proc2.stderr[-800:] or proc.stderr[-800:]}")
    return out_mp4


def safe_stem(name: str) -> str:
    stem = Path(name).stem
    stem = re.sub(r"[^\w.\-]+", "_", stem, flags=re.UNICODE).strip("._") or "image"
    return stem[:120]


def hls_dir_for(mp4: Path) -> Path:
    return mp4.with_suffix(".hls")


def hls_playlist_for(mp4: Path) -> Path:
    return hls_dir_for(mp4) / "index.m3u8"


def ensure_faststart(mp4: Path) -> Path:
    """Remux MP4 in place so moov is at the start (progressive download / fallback play)."""
    if not mp4.is_file():
        raise FileNotFoundError(str(mp4))
    tmp = mp4.with_suffix(".faststart.tmp.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp4),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(tmp),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"faststart remux failed: {proc.stderr[-800:]}")
    tmp.replace(mp4)
    return mp4


def package_hls(mp4: Path) -> Path:
    """Create sibling `{stem}.hls/` with index.m3u8 + TS segments; also faststart the MP4.

    Returns the playlist path. Prefer stream copy; fall back to re-encode if needed.
    """
    if not mp4.is_file():
        raise FileNotFoundError(str(mp4))

    try:
        ensure_faststart(mp4)
    except Exception as e:
        log.warning("faststart skipped for %s: %s", mp4, e)

    out_dir = hls_dir_for(mp4)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    playlist = out_dir / "index.m3u8"
    segment_pattern = str(out_dir / "seg_%03d.ts")

    cmd_copy = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp4),
        "-c",
        "copy",
        "-hls_time",
        "4",
        "-hls_list_size",
        "0",
        "-hls_segment_filename",
        segment_pattern,
        str(playlist),
    ]
    proc = subprocess.run(cmd_copy, capture_output=True, text=True)
    if proc.returncode == 0 and playlist.is_file():
        return playlist

    # Re-encode fallback (e.g. incompatible bitstream for MPEG-TS)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd_reencode = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp4),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-hls_time",
        "4",
        "-hls_list_size",
        "0",
        "-hls_segment_filename",
        segment_pattern,
        str(playlist),
    ]
    proc2 = subprocess.run(cmd_reencode, capture_output=True, text=True)
    if proc2.returncode != 0 or not playlist.is_file():
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        raise RuntimeError(
            f"package_hls failed: {proc2.stderr[-800:] or proc.stderr[-800:]}"
        )
    return playlist
