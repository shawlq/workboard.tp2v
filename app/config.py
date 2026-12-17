from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load() -> dict:
    path = ROOT / "config.json"
    return json.loads(path.read_text(encoding="utf-8"))


_raw = _load()


class Settings:
    host: str = str(_raw.get("host", "0.0.0.0"))
    port: int = int(_raw.get("port", 12006))
    comfy_url: str = str(_raw.get("comfy_url", "http://127.0.0.1:8188")).rstrip("/")
    sulphur_service: Path = (ROOT / str(_raw.get("sulphur_service", "../models/Sulphur3-uncensored/service.sh"))).resolve()
    data_dir: Path = (ROOT / str(_raw.get("data_dir", "data"))).resolve()
    workflow_path: Path = (ROOT / str(_raw.get("workflow_path", "workflows/sulphur3_webui_video_api.json"))).resolve()
    default_seconds: int = int(_raw.get("default_seconds", 15))
    default_size: str = str(_raw.get("default_size", "864x480"))
    fps: float = float(_raw.get("fps", 24))
    video_timeout: float = float(_raw.get("video_timeout", 1800))

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def outputs_dir(self) -> Path:
        """Legacy flat outputs; kept for migration / old file lookup."""
        return self.data_dir / "outputs"

    @property
    def queue_dir(self) -> Path:
        return self.data_dir / "queue"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def favorites_dir(self) -> Path:
        return self.data_dir / "favorites"

    def bucket_dir(self, bucket: str) -> Path:
        if bucket == "archive":
            return self.archive_dir
        if bucket == "favorites":
            return self.favorites_dir
        return self.queue_dir


settings = Settings()
settings.uploads_dir.mkdir(parents=True, exist_ok=True)
settings.outputs_dir.mkdir(parents=True, exist_ok=True)
settings.queue_dir.mkdir(parents=True, exist_ok=True)
settings.archive_dir.mkdir(parents=True, exist_ok=True)
settings.favorites_dir.mkdir(parents=True, exist_ok=True)
