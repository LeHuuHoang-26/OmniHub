"""Facebook module configuration (no clipboard/toast settings)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path

from core.paths import DATA_DIR

FB_CONFIG_PATH = DATA_DIR / "fb_config.json"


def get_default_fb_dir() -> str:
    return str(Path.home() / "Downloads" / "FacebookMedia")


@dataclass
class FBConfig:
    download_dir: str = ""
    quality: str = "best"  # best | 1080p | 720p | audio
    cookies_file: str = ""

    def normalize(self) -> "FBConfig":
        if not self.download_dir:
            self.download_dir = get_default_fb_dir()
        if self.quality not in ("best", "1080p", "720p", "audio"):
            self.quality = "best"
        self.cookies_file = (self.cookies_file or "").strip()
        return self


def load_fb_config() -> FBConfig:
    if not FB_CONFIG_PATH.is_file():
        cfg = FBConfig().normalize()
        save_fb_config(cfg)
        return cfg
    try:
        raw = json.loads(FB_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return FBConfig().normalize()
        return FBConfig(
            download_dir=str(raw.get("download_dir") or ""),
            quality=str(raw.get("quality") or "best"),
            cookies_file=str(raw.get("cookies_file") or ""),
        ).normalize()
    except Exception:
        return FBConfig().normalize()


def save_fb_config(cfg: FBConfig) -> FBConfig:
    cfg.normalize()
    FB_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = FB_CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, FB_CONFIG_PATH)
    return cfg
