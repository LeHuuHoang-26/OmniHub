"""Async Telethon client wrapper with Lazy Connect and Idle Auto-Disconnect."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
import logging
import os
from pathlib import Path
import time
from typing import Any

from .config import get_data_dir, get_previews_dir, get_thumbs_dir, load_config, save_config
from .link_parser import _IMAGE_MIME_TO_EXT, build_media_filename, parse_telegram_links
from .video_converter import is_ffmpeg_available

logger = logging.getLogger(__name__)

_TELETHON_READY = False
CRYPTG_ENABLED = False


def _ensure_telethon() -> None:
    """Lazy-load Telethon only when Telegram functionality is actually used."""
    global _TELETHON_READY, CRYPTG_ENABLED
    if _TELETHON_READY:
        return

    from telethon import TelegramClient as _TelegramClient
    from telethon.errors import (
        ApiIdInvalidError as _ApiIdInvalidError,
        FloodWaitError as _FloodWaitError,
        PasswordHashInvalidError as _PasswordHashInvalidError,
        PhoneCodeExpiredError as _PhoneCodeExpiredError,
        PhoneCodeInvalidError as _PhoneCodeInvalidError,
        PhoneNumberInvalidError as _PhoneNumberInvalidError,
        SessionPasswordNeededError as _SessionPasswordNeededError,
    )
    from telethon.tl.types import (
        Channel as _Channel,
        Chat as _Chat,
        DocumentAttributeFilename as _DocumentAttributeFilename,
        DocumentAttributeImageSize as _DocumentAttributeImageSize,
        DocumentAttributeVideo as _DocumentAttributeVideo,
        InputMessagesFilterDocument as _InputMessagesFilterDocument,
        InputMessagesFilterPhotoVideo as _InputMessagesFilterPhotoVideo,
        InputMessagesFilterPhotos as _InputMessagesFilterPhotos,
        InputMessagesFilterVideo as _InputMessagesFilterVideo,
        PeerChannel as _PeerChannel,
        PhotoCachedSize as _PhotoCachedSize,
        PhotoSize as _PhotoSize,
        PhotoSizeProgressive as _PhotoSizeProgressive,
        PhotoStrippedSize as _PhotoStrippedSize,
        User as _User,
    )
    from telethon.utils import get_peer_id as _get_peer_id, stripped_photo_to_jpg as _stripped_photo_to_jpg

    g = globals()
    g.update(
        {
            "TelegramClient": _TelegramClient,
            "ApiIdInvalidError": _ApiIdInvalidError,
            "FloodWaitError": _FloodWaitError,
            "PasswordHashInvalidError": _PasswordHashInvalidError,
            "PhoneCodeExpiredError": _PhoneCodeExpiredError,
            "PhoneCodeInvalidError": _PhoneCodeInvalidError,
            "PhoneNumberInvalidError": _PhoneNumberInvalidError,
            "SessionPasswordNeededError": _SessionPasswordNeededError,
            "Channel": _Channel,
            "Chat": _Chat,
            "DocumentAttributeFilename": _DocumentAttributeFilename,
            "DocumentAttributeImageSize": _DocumentAttributeImageSize,
            "DocumentAttributeVideo": _DocumentAttributeVideo,
            "InputMessagesFilterDocument": _InputMessagesFilterDocument,
            "InputMessagesFilterPhotoVideo": _InputMessagesFilterPhotoVideo,
            "InputMessagesFilterPhotos": _InputMessagesFilterPhotos,
            "InputMessagesFilterVideo": _InputMessagesFilterVideo,
            "PeerChannel": _PeerChannel,
            "PhotoCachedSize": _PhotoCachedSize,
            "PhotoSize": _PhotoSize,
            "PhotoSizeProgressive": _PhotoSizeProgressive,
            "PhotoStrippedSize": _PhotoStrippedSize,
            "User": _User,
            "get_peer_id": _get_peer_id,
            "stripped_photo_to_jpg": _stripped_photo_to_jpg,
        }
    )
    try:
        import cryptg  # noqa: F401

        CRYPTG_ENABLED = True
    except ImportError:
        CRYPTG_ENABLED = False
    _TELETHON_READY = True


class TelegramService:
    """Manages a single lazy Telethon client session."""

    _MSG_CACHE_MAX = 600
    _MSG_CACHE_TTL = 600.0
    _DIALOG_CACHE_TTL = 60.0
    _STREAM_HEAD_BYTES = 512 * 1024
    _STREAM_HEAD_MAX = 20

    def __init__(self) -> None:
        self.client: TelegramClient | None = None
        self._lock = asyncio.Lock()
        self._pending_phone: str | None = None
        self._pending_phone_code_hash: str | None = None
        self._dialog_cache_loaded = False
        self._last_error: str | None = None
        self._last_activity: float = 0.0
        self._entity_cache: dict[Any, Any] = {}
        self._msg_cache: OrderedDict[tuple[int, int], tuple[float, Any]] = OrderedDict()
        self._dialogs_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._thumb_sem = asyncio.Semaphore(8)
        self._inflight_thumbs: dict[tuple[int, int], asyncio.Task[Path | None]] = {}
        self._stream_head_cache: OrderedDict[tuple[int, int], bytes] = OrderedDict()
        self._stream_head_inflight: dict[tuple[int, int], asyncio.Task[bytes]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def clear_memory_caches(self) -> None:
        self._entity_cache.clear()
        self._msg_cache.clear()
        self._dialogs_cache = None
        self._stream_head_cache.clear()

    def _session_prefix(self) -> str:
        return str(get_data_dir() / "telegram")

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    def is_connected(self) -> bool:
        return bool(self.client is not None and self.client.is_connected())

    async def startup(self) -> None:
        """Lazy connect: do not connect Telethon on daemon boot."""
        return None

    async def disconnect_idle(self) -> None:
        async with self._lock:
            if self.client is not None:
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                self.client = None
                self._dialog_cache_loaded = False
            self.clear_memory_caches()

    async def disconnect_if_idle(
        self,
        idle_sec: int,
        *,
        has_active_jobs: bool = False,
        ui_open: bool = False,
    ) -> bool:
        if has_active_jobs or ui_open or not self.is_connected():
            return False
        if self._last_activity and (time.monotonic() - self._last_activity) >= idle_sec:
            logger.info("Disconnecting idle Telegram session after %ss", idle_sec)
            await self.disconnect_idle()
            return True
        return False

    async def shutdown(self) -> None:
        await self.disconnect_idle()

    async def _init_client(self, api_id: int, api_hash: str) -> None:
        _ensure_telethon()
        async with self._lock:
            if self.client is not None:
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                self.client = None

            self._last_error = None
            self._dialog_cache_loaded = False
            self.clear_memory_caches()
            client = TelegramClient(
                self._session_prefix(),
                api_id,
                api_hash,
                connection_retries=5,
                retry_delay=1,
            )
            try:
                await client.connect()
                self.client = client
                self.touch()
            except Exception as exc:
                self._last_error = str(exc)
                self.client = client

    async def _ensure_connected(self) -> TelegramClient:
        _ensure_telethon()
        self.touch()
        if self.client is None:
            cfg = load_config()
            if not (cfg.api_id and cfg.api_hash):
                raise PermissionError("Chưa cấu hình API ID và API Hash.")
            await self._init_client(cfg.api_id, cfg.api_hash)

        assert self.client is not None
        if not self.client.is_connected():
            await self.client.connect()
        self.touch()
        return self.client

    async def _ensure_authorized(self) -> TelegramClient:
        client = await self._ensure_connected()
        if not await client.is_user_authorized():
            raise PermissionError("Chưa đăng nhập tài khoản Telegram.")
        return client

    async def configure_api(self, api_id: int, api_hash: str) -> dict[str, Any]:
        clean_hash = (api_hash or "").strip()
        if api_id <= 0 or len(clean_hash) < 16:
            raise ValueError("API ID hoặc API Hash không hợp lệ.")

        cfg = load_config()
        changed = cfg.api_id != api_id or cfg.api_hash != clean_hash
        cfg.api_id = api_id
        cfg.api_hash = clean_hash
        save_config(cfg)

        if changed or self.client is None:
            await self._init_client(api_id, clean_hash)

        return await self.get_auth_status()

    async def get_auth_status(self, connect: bool = True) -> dict[str, Any]:
        cfg = load_config()
        configured = bool(cfg.api_id and cfg.api_hash)
        connected = False
        authorized = False
        user_info = None

        if configured and self.client is None and connect:
            assert cfg.api_id is not None
            await self._init_client(cfg.api_id, cfg.api_hash)

        if configured and self.client is not None:
            try:
                self.touch()
                if not self.client.is_connected() and connect:
                    await self.client.connect()
                connected = self.client.is_connected()
                if connected:
                    authorized = await self.client.is_user_authorized()
                if authorized:
                    me = await self.client.get_me()
                    if me:
                        full_name = " ".join(
                            part for part in [me.first_name or "", me.last_name or ""] if part
                        ).strip()
                        user_info = {
                            "id": me.id,
                            "name": full_name or me.username or str(me.id),
                            "username": me.username,
                            "phone": me.phone,
                        }
            except Exception as exc:
                self._last_error = str(exc)

        return {
            "configured": configured,
            "connected": connected,
            "authorized": authorized,
            "cryptg_enabled": CRYPTG_ENABLED,
            "ffmpeg_enabled": is_ffmpeg_available(),
            "api_id": cfg.api_id,
            "user": user_info,
            "error": self._last_error,
        }

    async def send_code(self, phone: str) -> dict[str, Any]:
        clean_phone = (phone or "").strip()
        if not clean_phone:
            raise ValueError("Vui lòng nhập số điện thoại (ví dụ +84912345678).")

        client = await self._ensure_connected()
        try:
            sent = await client.send_code_request(clean_phone)
        except PhoneNumberInvalidError as exc:
            raise ValueError("Số điện thoại không hợp lệ. Hãy nhập kèm mã quốc gia, ví dụ +84...") from exc
        except ApiIdInvalidError as exc:
            raise ValueError("API ID / API Hash không đúng. Vui lòng kiểm tra lại.") from exc
        except FloodWaitError as exc:
            raise ValueError(f"Telegram đang giới hạn gửi mã, vui lòng thử lại sau {exc.seconds} giây.") from exc

        self._pending_phone = clean_phone
        self._pending_phone_code_hash = sent.phone_code_hash
        return {"status": "code_sent", "phone": clean_phone}

    async def verify_code(self, code: str) -> dict[str, Any]:
        clean_code = (code or "").strip().replace("-", "").replace(" ", "")
        if not clean_code:
            raise ValueError("Vui lòng nhập mã xác nhận.")
        if not self._pending_phone or not self._pending_phone_code_hash:
            raise ValueError("Phiên gửi mã đã hết hạn, vui lòng gửi lại mã xác nhận.")

        client = await self._ensure_connected()
        try:
            await client.sign_in(
                phone=self._pending_phone,
                code=clean_code,
                phone_code_hash=self._pending_phone_code_hash,
            )
            self._pending_phone_code_hash = None
            return {"status": "authorized", "auth": await self.get_auth_status()}
        except SessionPasswordNeededError:
            return {"status": "2fa_required"}
        except PhoneCodeInvalidError as exc:
            raise ValueError("Mã xác nhận không đúng.") from exc
        except PhoneCodeExpiredError as exc:
            raise ValueError("Mã xác nhận đã hết hạn, vui lòng gửi lại mã mới.") from exc
        except FloodWaitError as exc:
            raise ValueError(f"Thử sai quá nhiều lần, vui lòng đợi {exc.seconds} giây.") from exc

    async def verify_password(self, password: str) -> dict[str, Any]:
        if not password:
            raise ValueError("Vui lòng nhập mật khẩu 2FA.")
        client = await self._ensure_connected()
        try:
            await client.sign_in(password=password)
            self._pending_phone_code_hash = None
            return {"status": "authorized", "auth": await self.get_auth_status()}
        except PasswordHashInvalidError as exc:
            raise ValueError("Mật khẩu 2FA không đúng.") from exc

    async def logout(self) -> dict[str, Any]:
        async with self._lock:
            if self.client is not None:
                try:
                    if not self.client.is_connected():
                        await self.client.connect()
                    if await self.client.is_user_authorized():
                        await self.client.log_out()
                except Exception:
                    pass
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                self.client = None

            self._pending_phone = None
            self._pending_phone_code_hash = None
            self._dialog_cache_loaded = False
            self.clear_memory_caches()

            for suffix in ("", ".session", ".session-journal"):
                p = Path(f"{self._session_prefix()}{suffix}")
                if p.exists() and p.is_file():
                    try:
                        p.unlink()
                    except OSError:
                        pass

        cfg = load_config()
        if cfg.api_id and cfg.api_hash:
            await self._init_client(cfg.api_id, cfg.api_hash)
        return await self.get_auth_status()

    def _cache_message(self, chat_id: int, msg: Any) -> None:
        if not msg or not getattr(msg, "id", None):
            return
        key = (int(chat_id), int(msg.id))
        self._msg_cache[key] = (time.monotonic(), msg)
        self._msg_cache.move_to_end(key)
        while len(self._msg_cache) > self._MSG_CACHE_MAX:
            self._msg_cache.popitem(last=False)

    def _get_cached_message(self, chat_id: int, msg_id: int) -> Any | None:
        key = (int(chat_id), int(msg_id))
        entry = self._msg_cache.get(key)
        if not entry:
            return None
        ts, msg = entry
        if (time.monotonic() - ts) > self._MSG_CACHE_TTL:
            self._msg_cache.pop(key, None)
            return None
        self._msg_cache.move_to_end(key)
        return msg

    async def _resolve_entity(self, target: Any) -> Any:
        if isinstance(target, int) and target in self._entity_cache:
            return self._entity_cache[target]
        client = await self._ensure_authorized()
        try:
            entity = await client.get_entity(target)
        except ValueError:
            await client.get_dialogs(limit=None)
            self._dialog_cache_loaded = True
            entity = await client.get_entity(target)
        peer_id = get_peer_id(entity)
        self._entity_cache[peer_id] = entity
        if isinstance(target, int):
            self._entity_cache[target] = entity
        return entity

    @staticmethod
    def _entity_title(entity: Any) -> str:
        if isinstance(entity, User):
            name = " ".join(p for p in [entity.first_name or "", entity.last_name or ""] if p).strip()
            return name or entity.username or f"User {entity.id}"
        return getattr(entity, "title", None) or getattr(entity, "username", None) or str(getattr(entity, "id", "Chat"))

    @staticmethod
    def _dialog_type(entity: Any) -> str:
        if isinstance(entity, Channel):
            return "group" if (entity.megagroup or entity.gigagroup) else "channel"
        if isinstance(entity, Chat):
            return "group"
        return "user"

    async def list_dialogs(
        self,
        search: str = "",
        filter_type: str = "all",
        limit: int = 200,
        refresh: bool = False,
    ) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached_all: list[dict[str, Any]] | None = None
        if not refresh and self._dialogs_cache is not None:
            ts, rows = self._dialogs_cache
            if (now - ts) <= self._DIALOG_CACHE_TTL:
                cached_all = rows

        if cached_all is None:
            client = await self._ensure_authorized()
            dialogs = await client.get_dialogs(limit=limit)
            self._dialog_cache_loaded = True

            raw_items: list[dict[str, Any]] = []
            for dialog in dialogs:
                entity = dialog.entity
                self._entity_cache[dialog.id] = entity
                dtype = self._dialog_type(entity)
                restricted = bool(getattr(entity, "noforwards", False))
                username = getattr(entity, "username", None)
                title = dialog.name or self._entity_title(entity)
                raw_items.append(
                    {
                        "id": dialog.id,
                        "title": title,
                        "username": username,
                        "type": dtype,
                        "restricted": restricted,
                        "unread_count": dialog.unread_count,
                    }
                )
            self._dialogs_cache = (time.monotonic(), raw_items)
            cached_all = raw_items

        q = (search or "").strip().lower()
        items: list[dict[str, Any]] = []
        for row in cached_all:
            if filter_type == "restricted" and not row["restricted"]:
                continue
            if filter_type in ("channel", "group", "user") and row["type"] != filter_type:
                continue
            if q:
                haystack = f"{row['title']} {row['username'] or ''}".lower()
                if q not in haystack:
                    continue
            items.append(row)
        return items

    @staticmethod
    def is_video_message(msg: Any) -> bool:
        if not msg or not getattr(msg, "document", None):
            return False
        if getattr(msg, "video", None) is not None:
            return True
        mime = (msg.document.mime_type or "").lower()
        return mime.startswith("video/")

    @staticmethod
    def is_photo_message(msg: Any) -> bool:
        if not msg:
            return False
        if getattr(msg, "photo", None) is not None:
            return True
        doc = getattr(msg, "document", None)
        if doc is not None:
            mime = (getattr(doc, "mime_type", None) or "").lower()
            return mime.startswith("image/")
        return False

    @classmethod
    def is_media_message(cls, msg: Any) -> bool:
        return cls.is_video_message(msg) or cls.is_photo_message(msg)

    @staticmethod
    def get_photo_dimensions_and_size(photo: Any) -> tuple[int | None, int | None, int]:
        _ensure_telethon()
        sizes = getattr(photo, "sizes", None) or []
        best_w: int | None = None
        best_h: int | None = None
        best_size = 0

        for s in sizes:
            if isinstance(s, PhotoSizeProgressive):
                sz = max(s.sizes) if s.sizes else 0
                if sz >= best_size:
                    best_size = sz
                    best_w = getattr(s, "w", None)
                    best_h = getattr(s, "h", None)
            elif isinstance(s, PhotoSize):
                sz = int(getattr(s, "size", 0) or 0)
                if sz >= best_size:
                    best_size = sz
                    best_w = getattr(s, "w", None)
                    best_h = getattr(s, "h", None)
            elif isinstance(s, PhotoCachedSize) and best_size == 0:
                best_size = len(getattr(s, "bytes", b"") or b"")
                best_w = getattr(s, "w", None)
                best_h = getattr(s, "h", None)

        return best_w, best_h, best_size

    @staticmethod
    def extract_stripped_thumb_data_uri(msg: Any) -> str | None:
        _ensure_telethon()
        sizes: list[Any] = []
        if getattr(msg, "photo", None) is not None:
            sizes = getattr(msg.photo, "sizes", None) or []
        elif getattr(msg, "document", None) is not None:
            sizes = getattr(msg.document, "thumbs", None) or []

        for s in sizes:
            if isinstance(s, PhotoCachedSize):
                raw = getattr(s, "bytes", b"") or b""
                if raw:
                    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
        for s in sizes:
            if isinstance(s, PhotoStrippedSize):
                raw = getattr(s, "bytes", b"") or b""
                if raw:
                    try:
                        jpg_bytes = stripped_photo_to_jpg(raw)
                        if jpg_bytes:
                            return "data:image/jpeg;base64," + base64.b64encode(jpg_bytes).decode("ascii")
                    except Exception:
                        pass
        return None

    @classmethod
    def serialize_media_message(cls, msg: Any, chat_id: int, chat_title: str) -> dict[str, Any]:
        _ensure_telethon()
        caption = msg.message or ""
        orig_name = None
        duration = None
        width = None
        height = None
        size = 0
        mime_type = None
        has_thumb = False

        if cls.is_video_message(msg):
            media_type = "video"
            doc = msg.document
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, DocumentAttributeFilename):
                    orig_name = attr.file_name
                elif isinstance(attr, DocumentAttributeVideo):
                    duration = attr.duration
                    width = attr.w
                    height = attr.h
            mime_type = getattr(doc, "mime_type", None)
            size = int(getattr(doc, "size", 0) or 0)
            has_thumb = bool(getattr(doc, "thumbs", None))
        elif getattr(msg, "photo", None) is not None:
            media_type = "photo"
            width, height, size = cls.get_photo_dimensions_and_size(msg.photo)
            mime_type = "image/jpeg"
            has_thumb = True
        else:
            media_type = "photo"
            doc = msg.document
            for attr in getattr(doc, "attributes", []) or []:
                if isinstance(attr, DocumentAttributeFilename):
                    orig_name = attr.file_name
                elif isinstance(attr, DocumentAttributeImageSize):
                    width = attr.w
                    height = attr.h
            mime_type = getattr(doc, "mime_type", None) or "image/jpeg"
            size = int(getattr(doc, "size", 0) or 0)
            has_thumb = True

        suggested_filename = build_media_filename(msg.id, media_type, orig_name, caption, mime_type)

        return {
            "msg_id": msg.id,
            "chat_id": chat_id,
            "chat_title": chat_title,
            "media_type": media_type,
            "date": msg.date.isoformat() if msg.date else None,
            "caption": caption,
            "file_name": orig_name,
            "suggested_filename": suggested_filename,
            "size": size,
            "mime_type": mime_type,
            "duration": duration,
            "width": width,
            "height": height,
            "has_thumb": has_thumb,
            "thumb_blur": cls.extract_stripped_thumb_data_uri(msg),
            "grouped_id": str(msg.grouped_id) if getattr(msg, "grouped_id", None) else None,
            "restricted": bool(getattr(msg, "noforwards", False)),
        }

    @classmethod
    def serialize_video_message(cls, msg: Any, chat_id: int, chat_title: str) -> dict[str, Any]:
        return cls.serialize_media_message(msg, chat_id, chat_title)

    async def list_chat_media(
        self,
        chat_id: int,
        limit: int = 30,
        offset_id: int = 0,
        search: str = "",
        include_docs: bool = False,
        media_type: str = "all",
    ) -> dict[str, Any]:
        client = await self._ensure_authorized()
        entity = await self._resolve_entity(chat_id)
        resolved_chat_id = get_peer_id(entity)
        chat_title = self._entity_title(entity)
        restricted = bool(getattr(entity, "noforwards", False))

        if media_type == "video":
            matcher = self.is_video_message
            tl_filter = InputMessagesFilterVideo()
        elif media_type == "photo":
            matcher = self.is_photo_message
            tl_filter = InputMessagesFilterPhotos()
        else:
            matcher = self.is_media_message
            tl_filter = InputMessagesFilterPhotoVideo()

        items: list[dict[str, Any]] = []
        last_seen_id = offset_id
        has_more = False

        if not include_docs:
            fetched = await client.get_messages(
                entity,
                limit=limit + 1,
                offset_id=offset_id,
                filter=tl_filter,
                search=search or None,
            )
            has_more = len(fetched) > limit
            for msg in fetched[:limit]:
                last_seen_id = msg.id
                if matcher(msg):
                    self._cache_message(resolved_chat_id, msg)
                    items.append(self.serialize_media_message(msg, resolved_chat_id, chat_title))
        else:
            scan_limit = limit * 4
            scanned = 0
            async for msg in client.iter_messages(
                entity,
                limit=scan_limit,
                offset_id=offset_id,
                filter=InputMessagesFilterDocument(),
                search=search or None,
            ):
                scanned += 1
                last_seen_id = msg.id
                if matcher(msg):
                    self._cache_message(resolved_chat_id, msg)
                    items.append(self.serialize_media_message(msg, resolved_chat_id, chat_title))
                    if len(items) >= limit:
                        has_more = True
                        break
            if not has_more and scanned >= scan_limit:
                has_more = True

        prefetch_ids = [it["msg_id"] for it in items[:12] if it.get("has_thumb")]
        if prefetch_ids:
            self._spawn_bg_task(self.prefetch_thumbnails(resolved_chat_id, prefetch_ids))

        return {
            "chat_id": resolved_chat_id,
            "chat_title": chat_title,
            "restricted": restricted,
            "items": items,
            "next_offset_id": last_seen_id if items or has_more else 0,
            "has_more": has_more,
        }

    async def list_chat_videos(
        self,
        chat_id: int,
        limit: int = 30,
        offset_id: int = 0,
        search: str = "",
        include_docs: bool = False,
    ) -> dict[str, Any]:
        return await self.list_chat_media(
            chat_id=chat_id,
            limit=limit,
            offset_id=offset_id,
            search=search,
            include_docs=include_docs,
            media_type="video",
        )

    async def resolve_links(self, text: str, include_album: bool = True) -> dict[str, Any]:
        await self._ensure_authorized()
        parsed_links, errors = parse_telegram_links(text)
        client = self.client
        assert client is not None

        seen: set[tuple[int, int]] = set()
        resolved_items: list[dict[str, Any]] = []
        non_media_count = 0
        video_count = 0
        photo_count = 0

        for parsed in parsed_links:
            target = PeerChannel(parsed.chat_ref) if parsed.kind == "private" else parsed.chat_ref
            try:
                entity = await self._resolve_entity(target)
            except Exception as exc:
                errors.append(f"Không truy cập được chat ({parsed.raw}): {exc}")
                continue

            chat_id = get_peer_id(entity)
            chat_title = self._entity_title(entity)

            try:
                msgs = await client.get_messages(entity, ids=parsed.message_ids)
            except Exception as exc:
                errors.append(f"Lỗi đọc tin nhắn ({parsed.raw}): {exc}")
                continue

            if not isinstance(msgs, list):
                msgs = [msgs]

            expanded_msgs = []
            seen_group_ids: set[int] = set()

            for msg in msgs:
                if msg is None:
                    errors.append(f"Không tìm thấy tin nhắn ({parsed.raw})")
                    continue
                expanded_msgs.append(msg)

                grouped_id = getattr(msg, "grouped_id", None)
                if include_album and not parsed.single and grouped_id and grouped_id not in seen_group_ids:
                    seen_group_ids.add(grouped_id)
                    neighbor_ids = [
                        mid
                        for mid in range(max(1, msg.id - 10), msg.id + 11)
                        if mid != msg.id
                    ]
                    try:
                        neighbors = await client.get_messages(entity, ids=neighbor_ids)
                        for nb in neighbors:
                            if nb is not None and getattr(nb, "grouped_id", None) == grouped_id:
                                expanded_msgs.append(nb)
                    except Exception:
                        pass

            for msg in expanded_msgs:
                key = (chat_id, msg.id)
                if key in seen:
                    continue
                seen.add(key)
                if self.is_media_message(msg):
                    self._cache_message(chat_id, msg)
                    serialized = self.serialize_media_message(msg, chat_id, chat_title)
                    resolved_items.append(serialized)
                    if serialized["media_type"] == "photo":
                        photo_count += 1
                    else:
                        video_count += 1
                else:
                    non_media_count += 1

        # Prefetch first batch of thumbnails for resolved links
        by_chat: dict[int, list[int]] = {}
        for it in resolved_items[:12]:
            if it.get("has_thumb"):
                by_chat.setdefault(int(it["chat_id"]), []).append(int(it["msg_id"]))
        for cid, mids in by_chat.items():
            self._spawn_bg_task(self.prefetch_thumbnails(cid, mids))

        return {
            "items": resolved_items,
            "errors": errors,
            "video_count": video_count,
            "photo_count": photo_count,
            "non_media_count": non_media_count,
            "non_video_count": non_media_count,
        }

    def _spawn_bg_task(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def prefetch_thumbnails(self, chat_id: int, msg_ids: list[int], max_items: int = 12) -> None:
        thumbs_dir = get_thumbs_dir()
        pending = []
        for mid in msg_ids[:max_items]:
            p = thumbs_dir / f"{chat_id}_{mid}.jpg"
            if not (p.exists() and p.stat().st_size > 0):
                pending.append(self.get_thumbnail_path(chat_id, mid))
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def get_message(self, chat_id: int, msg_id: int, use_cache: bool = True) -> Any:
        if use_cache:
            cached = self._get_cached_message(chat_id, msg_id)
            if cached is not None:
                await self._ensure_authorized()
                return cached
        client = await self._ensure_authorized()
        entity = await self._resolve_entity(chat_id)
        msg = await client.get_messages(entity, ids=msg_id)
        if not msg:
            raise ValueError(f"Tin nhắn #{msg_id} không tồn tại hoặc đã bị xóa.")
        if not self.is_media_message(msg):
            raise ValueError(f"Tin nhắn #{msg_id} không phải là video hoặc ảnh.")
        self._cache_message(get_peer_id(entity), msg)
        self._cache_message(chat_id, msg)
        return msg

    @staticmethod
    def _pick_photo_thumb(photo: Any) -> Any:
        _ensure_telethon()
        sizes = getattr(photo, "sizes", None) or []
        by_type = {getattr(s, "type", ""): s for s in sizes if not isinstance(s, PhotoStrippedSize)}
        for pref in ("m", "s", "x", "y"):
            if pref in by_type:
                return by_type[pref]
        non_stripped = [s for s in sizes if not isinstance(s, PhotoStrippedSize)]
        if non_stripped:
            return non_stripped[-1]
        return -1

    @staticmethod
    def _pick_doc_thumb(doc: Any) -> Any:
        _ensure_telethon()
        thumbs = getattr(doc, "thumbs", None) or []
        non_stripped = [s for s in thumbs if not isinstance(s, PhotoStrippedSize)]
        by_type = {getattr(s, "type", ""): s for s in non_stripped}
        for pref in ("m", "s", "x", "y"):
            if pref in by_type:
                return by_type[pref]
        if non_stripped:
            return non_stripped[-1]
        return -1

    @staticmethod
    def _pick_photo_preview_size(photo: Any) -> Any | None:
        _ensure_telethon()
        sizes = getattr(photo, "sizes", None) or []
        by_type = {getattr(s, "type", ""): s for s in sizes if not isinstance(s, PhotoStrippedSize)}
        for pref in ("y", "x", "w"):
            if pref in by_type:
                return by_type[pref]
        return None

    async def get_thumbnail_path(self, chat_id: int, msg_id: int) -> Path | None:
        cache_path = get_thumbs_dir() / f"{chat_id}_{msg_id}.jpg"
        if cache_path.exists() and cache_path.stat().st_size > 0:
            self.touch()
            return cache_path

        key = (int(chat_id), int(msg_id))
        inflight = self._inflight_thumbs.get(key)
        if inflight is not None:
            return await inflight

        task = asyncio.create_task(self._download_thumbnail(chat_id, msg_id, cache_path))
        self._inflight_thumbs[key] = task
        try:
            return await task
        finally:
            self._inflight_thumbs.pop(key, None)

    async def _download_thumbnail(self, chat_id: int, msg_id: int, cache_path: Path) -> Path | None:
        tmp_path = cache_path.with_suffix(".tmp")
        async with self._thumb_sem:
            if cache_path.exists() and cache_path.stat().st_size > 0:
                self.touch()
                return cache_path
            try:
                client = await self._ensure_authorized()
                msg = self._get_cached_message(chat_id, msg_id)
                if msg is None:
                    entity = await self._resolve_entity(chat_id)
                    msg = await client.get_messages(entity, ids=msg_id)
                    if msg:
                        self._cache_message(chat_id, msg)
                if not msg:
                    return None

                if getattr(msg, "photo", None) is not None:
                    thumb_choice = self._pick_photo_thumb(msg.photo)
                    if isinstance(thumb_choice, PhotoCachedSize) and getattr(thumb_choice, "bytes", None):
                        tmp_path.write_bytes(thumb_choice.bytes)
                    else:
                        with open(tmp_path, "wb") as fh:
                            await client.download_media(msg, file=fh, thumb=thumb_choice)
                elif getattr(msg, "document", None) is not None:
                    doc = msg.document
                    if getattr(doc, "thumbs", None):
                        thumb_choice = self._pick_doc_thumb(doc)
                        if isinstance(thumb_choice, PhotoCachedSize) and getattr(thumb_choice, "bytes", None):
                            tmp_path.write_bytes(thumb_choice.bytes)
                        else:
                            with open(tmp_path, "wb") as fh:
                                await client.download_media(msg, file=fh, thumb=thumb_choice)
                    elif self.is_photo_message(msg) and int(getattr(doc, "size", 0) or 0) <= 5 * 1024 * 1024:
                        with open(tmp_path, "wb") as fh:
                            await client.download_media(msg, file=fh)
                    else:
                        return None
                else:
                    return None

                if tmp_path.exists() and tmp_path.stat().st_size > 0:
                    os.replace(tmp_path, cache_path)
                    return cache_path
            except Exception:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                return None
        return None

    async def get_stream_head_chunk(self, chat_id: int, msg_id: int, doc: Any) -> bytes:
        key = (int(chat_id), int(msg_id))
        cached = self._stream_head_cache.get(key)
        if cached is not None:
            self._stream_head_cache.move_to_end(key)
            self.touch()
            return cached

        inflight = self._stream_head_inflight.get(key)
        if inflight is not None:
            return await inflight

        async def _fetch_head() -> bytes:
            client = await self._ensure_authorized()
            buf = bytearray()
            async for chunk in client.iter_download(doc, offset=0, request_size=self._STREAM_HEAD_BYTES):
                self.touch()
                buf.extend(chunk)
                if len(buf) >= self._STREAM_HEAD_BYTES:
                    break
            data = bytes(buf[: self._STREAM_HEAD_BYTES])
            if data:
                self._stream_head_cache[key] = data
                self._stream_head_cache.move_to_end(key)
                while len(self._stream_head_cache) > self._STREAM_HEAD_MAX:
                    self._stream_head_cache.popitem(last=False)
            return data

        task = asyncio.create_task(_fetch_head())
        self._stream_head_inflight[key] = task
        try:
            return await task
        finally:
            self._stream_head_inflight.pop(key, None)

    @staticmethod
    def _prune_preview_cache(previews_dir: Path, max_files: int = 120) -> None:
        files = [p for p in previews_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
        if len(files) <= max_files:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for old in files[: len(files) - max_files]:
            try:
                old.unlink()
            except OSError:
                pass

    async def get_preview_path(self, chat_id: int, msg_id: int) -> tuple[Path, str]:
        previews_dir = get_previews_dir()
        ext_to_mime = {v: k for k, v in _IMAGE_MIME_TO_EXT.items()}
        ext_to_mime[".jpeg"] = "image/jpeg"

        for existing in previews_dir.glob(f"{chat_id}_{msg_id}.*"):
            if existing.suffix != ".tmp" and existing.stat().st_size > 0:
                self.touch()
                return existing, ext_to_mime.get(existing.suffix.lower(), "image/jpeg")

        msg = await self.get_message(chat_id, msg_id)
        if not self.is_photo_message(msg):
            raise ValueError("Tin nhắn này là video, hãy phát trực tiếp qua stream.")

        client = self.client
        assert client is not None

        if getattr(msg, "photo", None) is not None:
            mime_type = "image/jpeg"
            ext = ".jpg"
            preview_thumb = self._pick_photo_preview_size(msg.photo)
        else:
            doc = msg.document
            size = int(getattr(doc, "size", 0) or 0)
            if size > 25 * 1024 * 1024:
                raise ValueError("Ảnh gốc quá lớn (>25MB) để xem trước trực tiếp, hãy bấm Tải để xem.")
            mime_type = (getattr(doc, "mime_type", None) or "image/jpeg").split(";")[0].strip().lower()
            ext = _IMAGE_MIME_TO_EXT.get(mime_type, ".jpg")
            preview_thumb = None

        cache_path = previews_dir / f"{chat_id}_{msg_id}{ext}"
        tmp_path = previews_dir / f"{chat_id}_{msg_id}.tmp"
        try:
            with open(tmp_path, "wb") as fh:
                if preview_thumb is not None:
                    await client.download_media(msg, file=fh, thumb=preview_thumb)
                else:
                    await client.download_media(msg, file=fh)
            if not tmp_path.exists() or tmp_path.stat().st_size == 0:
                raise RuntimeError("Không tải được ảnh xem trước từ Telegram.")
            os.replace(tmp_path, cache_path)
            self._prune_preview_cache(previews_dir)
            return cache_path, mime_type
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
