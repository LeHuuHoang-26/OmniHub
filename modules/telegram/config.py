"""Persistent Telegram module configuration and directory helpers."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from core.paths import PROJECT_ROOT, TG_DATA_DIR


def get_project_root() -> Path:
    return PROJECT_ROOT


def get_data_dir() -> Path:
    env_dir = os.environ.get("TG_DL_DATA_DIR")
    data_dir = Path(env_dir) if env_dir else TG_DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_thumbs_dir() -> Path:
    thumbs_dir = get_data_dir() / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    return thumbs_dir


def get_previews_dir() -> Path:
    previews_dir = get_data_dir() / "previews"
    previews_dir.mkdir(parents=True, exist_ok=True)
    return previews_dir


def get_config_path() -> Path:
    return get_data_dir() / "config.json"


def get_default_download_dir() -> str:
    return str(Path.home() / "Downloads" / "TelegramVideos")


def get_preset_download_dirs() -> list[dict[str, str]]:
    home = Path.home()
    return [
        {"label": "Downloads\\TelegramVideos", "path": str(home / "Downloads" / "TelegramVideos")},
        {"label": "Videos\\TelegramVideos", "path": str(home / "Videos" / "TelegramVideos")},
        {"label": "Desktop\\TelegramVideos", "path": str(home / "Desktop" / "TelegramVideos")},
    ]


@dataclass
class AppConfig:
    """Application settings persisted in data/telegram/config.json."""

    api_id: int | None = None
    api_hash: str = ""
    download_dir: str = ""
    max_concurrent: int = 2
    organize_by_chat: bool = True
    include_album: bool = True
    ensure_h264_mp4: bool = True

    def __post_init__(self) -> None:
        if not self.download_dir:
            self.download_dir = get_default_download_dir()
        self.max_concurrent = max(1, min(5, int(self.max_concurrent or 2)))
        self.api_hash = (self.api_hash or "").strip()
        if self.api_id is not None:
            try:
                self.api_id = int(self.api_id)
            except (TypeError, ValueError):
                self.api_id = None


def load_config() -> AppConfig:
    path = get_config_path()
    if not path.exists():
        return AppConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppConfig()
        return AppConfig(
            api_id=raw.get("api_id"),
            api_hash=raw.get("api_hash", ""),
            download_dir=raw.get("download_dir", ""),
            max_concurrent=raw.get("max_concurrent", 2),
            organize_by_chat=bool(raw.get("organize_by_chat", True)),
            include_album=bool(raw.get("include_album", True)),
            ensure_h264_mp4=bool(raw.get("ensure_h264_mp4", True)),
        )
    except (OSError, json.JSONDecodeError):
        return AppConfig()


def save_config(cfg: AppConfig) -> AppConfig:
    normalized = AppConfig(
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        download_dir=cfg.download_dir,
        max_concurrent=cfg.max_concurrent,
        organize_by_chat=cfg.organize_by_chat,
        include_album=cfg.include_album,
        ensure_h264_mp4=cfg.ensure_h264_mp4,
    )
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(asdict(normalized), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp_path, path)
    return normalized
