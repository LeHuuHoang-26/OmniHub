"""FastAPI router for LnkScan (multi-asset Video, Image, and Article/Webnovel/YouTube scanner)."""

from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path
import subprocess
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from core.resource_manager import resource_manager
from .config import delete_domain_rule, load_lnkscan_config, save_lnkscan_config
from .exporter import lnkscan_manager
from .profile_manager import lnkscan_profile_manager
from .scanner import lnkscan_service

router = APIRouter(prefix="/api/lnkscan")


class LnkScanInputPayload(BaseModel):
    text: str
    deep_scan: bool = False
    drill_down: bool = False
    max_images: int = 600
    use_auth_profile: bool | None = None


class LnkScanExportPayload(BaseModel):
    token: str = ""
    url: str = ""
    target: str = "article"  # video | images | article
    formats: list[str] = Field(default_factory=lambda: ["md"])
    quality: str | None = None
    image_quality: str | None = None
    image_format: str | None = None
    render_mode: str | None = None
    download_assets: bool | None = None
    chapter_count: int = 1
    photo_indices: list[int] | None = None


class LnkScanVisualPickPayload(BaseModel):
    token: str


class LnkScanApplyRegionPayload(BaseModel):
    token: str
    selectors: list[str] = Field(default_factory=list)
    start_selector: str = ""
    end_selector: str = ""
    crop_box: dict[str, float] | None = None
    save_for_domain: bool = False


class LnkScanSummarizePayload(BaseModel):
    token: str


class LnkScanSettingsPayload(BaseModel):
    download_dir: str
    quality: str = "best"
    image_quality: str = "original"
    image_format: str = "original"
    cookies_file: str = ""
    render_mode: str = "reader"
    md_download_assets: bool = False
    slice_height: int = 1650
    viewport_width: int = 1080
    use_auth_profile: bool = True
    auth_browser: str = "auto"


class LnkScanOpenAuthPayload(BaseModel):
    url: str = "https://mypikpak.com"
    browser: str | None = None


class LnkScanOpenFolderPayload(BaseModel):
    path: str | None = None


@router.post("/scan")
async def lnkscan_scan(payload: LnkScanInputPayload) -> dict[str, Any]:
    try:
        return await lnkscan_service.scan_text(
            payload.text,
            deep_scan=payload.deep_scan,
            drill_down=payload.drill_down,
            max_images=max(20, min(1500, int(payload.max_images or 600))),
            use_auth_profile=payload.use_auth_profile,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/media")
async def lnkscan_media(
    token: str = Query(...),
    kind: str = Query("thumb", pattern="^(thumb|photo|page)$"),
    idx: int = Query(0, ge=0),
    size: str = Query("full", pattern="^(thumb|full)$"),
    quality: str = Query("original", pattern="^(original|2160p|1440p|1080p|720p|upscale_2x|upscale_4k)$"),
    fmt: str = Query("original", pattern="^(original|png|jpg|webp)$"),
) -> Response:
    res = await lnkscan_service.fetch_media_bytes(token, kind, idx=idx, size=size, quality=quality, fmt=fmt)
    if not res:
        raise HTTPException(status_code=404, detail="Không tìm thấy ảnh xem trước.")
    raw, mime = res
    return Response(
        content=raw,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=1800"},
    )


@router.get("/article")
async def lnkscan_article_preview(token: str = Query(...)) -> dict[str, Any]:
    entry = lnkscan_service.get_token(token)
    if not entry or not entry.get("article"):
        raise HTTPException(status_code=404, detail="Không tìm thấy nội dung bài viết hoặc phiên quét đã hết hạn.")
    art = entry["article"]
    return {
        "title": art.get("title") or "",
        "author": art.get("author") or "",
        "site_name": art.get("site_name") or "",
        "word_count": art.get("word_count") or 0,
        "markdown": art.get("markdown") or "",
        "has_next_chapter": bool(art.get("next_chapter_url")),
    }


@router.post("/summarize")
async def lnkscan_summarize(payload: LnkScanSummarizePayload) -> dict[str, Any]:
    entry = lnkscan_service.get_token(payload.token)
    if not entry or not entry.get("article"):
        raise HTTPException(status_code=404, detail="Không tìm thấy bài viết để tóm tắt.")
    ai_mgr = resource_manager.ai_manager
    if ai_mgr is None:
        raise HTTPException(status_code=503, detail="AI Local chưa sẵn sàng.")
    art = entry["article"]
    md_sample = str(art.get("markdown") or "")[:6000]
    prompt = (
        "Hãy tóm tắt nội dung dưới đây thành ghi chú Markdown tiếng Việt gọn, rõ ý chính (dùng tiêu đề & gạch đầu dòng):\n\n"
        f"{md_sample}"
    )
    try:
        summary = await ai_mgr.chat_completion(
            [
                {"role": "system", "content": "Bạn là trợ lý tóm tắt bài viết và tài liệu chuyên nghiệp."},
                {"role": "user", "content": prompt},
            ],
            json_mode=False,
            max_tokens=900,
            temperature=0.2,
        )
        return {"ok": True, "summary": summary, "title": art.get("title") or ""}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/visual-pick")
async def lnkscan_visual_pick(payload: LnkScanVisualPickPayload) -> dict[str, Any]:
    try:
        return await lnkscan_service.prepare_visual_pick(payload.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/apply-region")
async def lnkscan_apply_region(payload: LnkScanApplyRegionPayload) -> dict[str, Any]:
    try:
        return lnkscan_service.apply_region_to_token(
            payload.token,
            selectors=payload.selectors,
            start_selector=payload.start_selector,
            end_selector=payload.end_selector,
            crop_box=payload.crop_box,
            save_for_domain=payload.save_for_domain,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/domain-rule")
async def lnkscan_delete_domain_rule(host: str = Query(...)) -> dict[str, Any]:
    removed = delete_domain_rule(host)
    return {"ok": True, "removed": removed, "host": host}


@router.post("/export")
async def lnkscan_export(payload: LnkScanExportPayload) -> dict[str, Any]:
    try:
        return lnkscan_manager.enqueue_export(
            token=payload.token,
            url=payload.url,
            target=payload.target,
            formats=payload.formats,
            quality=payload.quality,
            image_quality=payload.image_quality,
            image_format=payload.image_format,
            render_mode=payload.render_mode,
            download_assets=payload.download_assets,
            chapter_count=payload.chapter_count,
            photo_indices=payload.photo_indices,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks")
async def lnkscan_list_tasks() -> dict[str, Any]:
    return {"items": lnkscan_manager.list_tasks()}


@router.post("/tasks/clear")
async def lnkscan_clear_tasks() -> dict[str, Any]:
    return {"cleared": lnkscan_manager.clear_finished()}


@router.get("/settings")
async def lnkscan_get_settings() -> dict[str, Any]:
    return asdict(load_lnkscan_config())


@router.put("/settings")
async def lnkscan_update_settings(payload: LnkScanSettingsPayload) -> dict[str, Any]:
    from .config import LnkScanConfig

    cfg = LnkScanConfig(
        download_dir=payload.download_dir,
        quality=payload.quality,
        image_quality=payload.image_quality,
        image_format=payload.image_format,
        cookies_file=payload.cookies_file,
        render_mode=payload.render_mode,
        md_download_assets=payload.md_download_assets,
        slice_height=payload.slice_height,
        viewport_width=payload.viewport_width,
        use_auth_profile=payload.use_auth_profile,
        auth_browser=payload.auth_browser,
    )
    return asdict(save_lnkscan_config(cfg))


@router.get("/auth-profile")
async def lnkscan_get_auth_profile(browser: str | None = Query(None)) -> dict[str, Any]:
    return lnkscan_profile_manager.status(browser)


@router.post("/auth-profile/open")
async def lnkscan_open_auth_profile(payload: LnkScanOpenAuthPayload) -> dict[str, Any]:
    try:
        return lnkscan_profile_manager.open_login_browser(payload.url, browser=payload.browser)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.delete("/auth-profile")
async def lnkscan_delete_auth_profile(browser: str | None = Query(None)) -> dict[str, Any]:
    try:
        return lnkscan_profile_manager.clear_profile(browser)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/open-folder")
async def lnkscan_open_folder(payload: LnkScanOpenFolderPayload) -> dict[str, Any]:
    cfg = load_lnkscan_config()
    target = Path(payload.path) if payload.path else Path(cfg.download_dir)
    if not target.exists():
        target = Path(cfg.download_dir)
        target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        if target.is_file():
            subprocess.Popen(["explorer", f"/select,{target}"])
        else:
            os.startfile(str(target))
    return {"ok": True, "path": str(target)}
