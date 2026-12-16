"""Persistent configuration helpers for LnkScan (migrates paths cleanly from legacy fb_config)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.paths import DATA_DIR
from modules.facebook.config import load_fb_config


IMAGE_QUALITY_CHOICES = ("original", "2160p", "1440p", "1080p", "720p", "upscale_2x", "upscale_4k")
IMAGE_FORMAT_CHOICES = ("original", "png", "jpg", "webp")


@dataclass
class LnkScanConfig:
    download_dir: str
    quality: str = "best"  # best | 1080p | 720p | audio
    image_quality: str = "original"
    image_format: str = "original"
    cookies_file: str = ""
    render_mode: str = "reader"  # reader | original
    md_download_assets: bool = False
    slice_height: int = 1650
    viewport_width: int = 1080
    use_auth_profile: bool = True
    auth_browser: str = "auto"  # auto | chrome | edge | brave | coccoc


def get_lnkscan_config_path() -> Path:
    return DATA_DIR / "lnkscan_config.json"


def default_lnkscan_download_dir() -> Path:
    d = Path.home() / "Downloads" / "OmniHub_LnkScan"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_lnkscan_config() -> LnkScanConfig:
    path = get_lnkscan_config_path()
    legacy = load_fb_config()
    cfg = LnkScanConfig(
        download_dir=str(default_lnkscan_download_dir()),
        quality=legacy.quality or "best",
        cookies_file=legacy.cookies_file or "",
    )
    if path.is_file():
        try:
            raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("download_dir"):
                    cfg.download_dir = str(raw["download_dir"])
                if raw.get("quality") in ("best", "1080p", "720p", "audio"):
                    cfg.quality = str(raw["quality"])
                if raw.get("image_quality") in IMAGE_QUALITY_CHOICES:
                    cfg.image_quality = str(raw["image_quality"])
                if raw.get("image_format") in IMAGE_FORMAT_CHOICES:
                    cfg.image_format = str(raw["image_format"])
                if "cookies_file" in raw:
                    cfg.cookies_file = str(raw.get("cookies_file") or "")
                if raw.get("render_mode") in ("reader", "original"):
                    cfg.render_mode = str(raw["render_mode"])
                if "md_download_assets" in raw:
                    cfg.md_download_assets = bool(raw["md_download_assets"])
                if "slice_height" in raw:
                    cfg.slice_height = max(800, min(3200, int(raw["slice_height"])))
                if "viewport_width" in raw:
                    cfg.viewport_width = max(720, min(1600, int(raw["viewport_width"])))
                if "use_auth_profile" in raw:
                    cfg.use_auth_profile = bool(raw["use_auth_profile"])
                if raw.get("auth_browser") in ("auto", "chrome", "edge", "brave", "coccoc"):
                    cfg.auth_browser = str(raw["auth_browser"])
        except Exception:
            pass
    Path(cfg.download_dir).mkdir(parents=True, exist_ok=True)
    return cfg


def save_lnkscan_config(cfg: LnkScanConfig) -> LnkScanConfig:
    cfg.quality = cfg.quality if cfg.quality in ("best", "1080p", "720p", "audio") else "best"
    cfg.image_quality = cfg.image_quality if cfg.image_quality in IMAGE_QUALITY_CHOICES else "original"
    cfg.image_format = cfg.image_format if cfg.image_format in IMAGE_FORMAT_CHOICES else "original"
    cfg.render_mode = cfg.render_mode if cfg.render_mode in ("reader", "original") else "reader"
    cfg.slice_height = max(800, min(3200, int(cfg.slice_height or 1650)))
    cfg.viewport_width = max(720, min(1600, int(cfg.viewport_width or 1080)))
    cfg.use_auth_profile = bool(cfg.use_auth_profile)
    cfg.auth_browser = cfg.auth_browser if cfg.auth_browser in ("auto", "chrome", "edge", "brave", "coccoc") else "auto"
    Path(cfg.download_dir).mkdir(parents=True, exist_ok=True)
    path = get_lnkscan_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def get_domain_rules_path() -> Path:
    return DATA_DIR / "lnkscan_domain_rules.json"


def _norm_host(host_or_url: str) -> str:
    raw = (host_or_url or "").strip().lower()
    if "://" in raw:
        raw = (urlparse(raw).hostname or "").lower()
    if raw.startswith("www."):
        raw = raw[4:]
    return raw


def load_domain_rules() -> dict[str, dict[str, Any]]:
    path = get_domain_rules_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_domain_rule(url_or_host: str) -> dict[str, Any] | None:
    host = _norm_host(url_or_host)
    if not host:
        return None
    rules = load_domain_rules()
    rule = rules.get(host)
    return dict(rule) if isinstance(rule, dict) else None


def save_domain_rule(url_or_host: str, rule: dict[str, Any]) -> dict[str, Any]:
    host = _norm_host(url_or_host)
    if not host:
        raise ValueError("Tên miền không hợp lệ.")
    rules = load_domain_rules()
    clean_rule = {
        "selectors": [str(s) for s in (rule.get("selectors") or []) if str(s).strip()][:40],
        "start_selector": str(rule.get("start_selector") or "").strip(),
        "end_selector": str(rule.get("end_selector") or "").strip(),
        "crop_box": rule.get("crop_box") if isinstance(rule.get("crop_box"), dict) else None,
    }
    rules[host] = clean_rule
    path = get_domain_rules_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"host": host, "rule": clean_rule}


def delete_domain_rule(url_or_host: str) -> bool:
    host = _norm_host(url_or_host)
    if not host:
        return False
    rules = load_domain_rules()
    if host not in rules:
        return False
    rules.pop(host, None)
    path = get_domain_rules_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    return True
