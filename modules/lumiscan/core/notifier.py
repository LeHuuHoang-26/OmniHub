"""Windows notification scheduler for LumiScan (only notifies when today has scheduled classes)."""

from __future__ import annotations

import datetime as dt
import logging
import threading
from typing import Any, Callable

from modules.lumiscan.core.models import ScheduleProfile, compute_semester_time_info
from modules.lumiscan.core.storage import LocalStorage

logger = logging.getLogger("omnihub.lumiscan.notifier")


def clamp_notify_lead_minutes(raw: Any, default: int = 15) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = default
    return max(5, min(60, val))


def find_due_class_notifications(
    profile: ScheduleProfile | None,
    settings: dict[str, Any] | None,
    *,
    now_dt: dt.datetime | None = None,
    notified_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """Return due class reminders for *now_dt*; empty list unless today's schedule is genuinely active."""
    cfg = settings or {}
    if not bool(cfg.get("notify_enabled", True)) or profile is None:
        return []

    ref_dt = now_dt or dt.datetime.now()
    info = compute_semester_time_info(
        profile,
        fallback_period_times=cfg.get("period_times"),
        now=ref_dt,
    )
    if not info.get("can_evaluate_today"):
        return []

    next_s = info.get("next_session")
    if not isinstance(next_s, dict):
        return []

    lead_min = clamp_notify_lead_minutes(cfg.get("notify_lead_minutes", 15))
    try:
        mins_until = int(next_s.get("minutes_until", -1))
    except (TypeError, ValueError):
        return []

    if mins_until <= 0 or mins_until > lead_min:
        return []

    today_iso = ref_dt.date().isoformat()
    key = f"{today_iso}:{profile.id}:{next_s.get('course_id', '')}:{next_s.get('start_period', '')}"
    if notified_keys is not None and key in notified_keys:
        return []

    course_name = str(next_s.get("course_name") or "Môn học")
    room = str(next_s.get("room") or "").strip()
    start_time = str(next_s.get("start_time") or "")
    room_txt = f" · Phòng {room}" if room else ""
    return [
        {
            "key": key,
            "title": "LumiScan · Sắp vào học",
            "message": f"{course_name}{room_txt} bắt đầu lúc {start_time} (còn {mins_until} phút)",
        }
    ]


class LumiScanNotifier:
    """Background daemon loop dispatching Windows tray notifications when classes are due."""

    def __init__(self, storage: LocalStorage | None = None, poll_interval_sec: float = 30.0) -> None:
        self._storage = storage or LocalStorage()
        self._poll_sec = max(5.0, float(poll_interval_sec))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sender: Callable[[str, str], bool] | None = None
        self._notified_keys: set[str] = set()
        self._last_day: str = ""

    def bind_sender(self, sender: Callable[[str, str], bool] | None) -> None:
        with self._lock:
            self._sender = sender

    def _emit(self, title: str, message: str) -> bool:
        with self._lock:
            sender = self._sender
        if sender is None:
            return False
        try:
            return bool(sender(title, message))
        except Exception as exc:
            logger.debug("LumiScan notify send skipped: %s", exc)
            return False

    def check_once(self, now_dt: dt.datetime | None = None) -> int:
        ref = now_dt or dt.datetime.now()
        today_iso = ref.date().isoformat()
        with self._lock:
            if self._last_day and self._last_day != today_iso:
                self._notified_keys.clear()
            self._last_day = today_iso
            seen = set(self._notified_keys)

        settings = self._storage.load_settings()
        profiles = self._storage.load_profiles()
        profile = self._storage.get_profile(profiles, str(settings.get("active_profile_id") or ""))
        due = find_due_class_notifications(
            profile,
            settings,
            now_dt=ref,
            notified_keys=seen,
        )
        sent_count = 0
        for item in due:
            if self._emit(item["title"], item["message"]):
                with self._lock:
                    self._notified_keys.add(item["key"])
                sent_count += 1
        return sent_count

    def send_test_notification(self, profile: ScheduleProfile | None, settings: dict[str, Any] | None) -> dict[str, Any]:
        cfg = settings or {}
        if profile is not None:
            info = compute_semester_time_info(profile, fallback_period_times=cfg.get("period_times"))
            nxt = info.get("next_session") if info.get("can_evaluate_today") else None
            if isinstance(nxt, dict):
                room = f" · Phòng {nxt['room']}" if nxt.get("room") else ""
                title = "LumiScan · Lịch sắp tới hôm nay"
                msg = f"{nxt['course_name']}{room} lúc {nxt['start_time']} (còn {nxt['minutes_until']} phút)"
                sent = self._emit(title, msg)
                return {"ok": sent, "title": title, "message": msg}
        title = "LumiScan · Nhắc lịch học"
        msg = "Thông báo Windows đang hoạt động — sẽ chỉ nhắc trước giờ học khi hôm nay có lịch."
        sent = self._emit(title, msg)
        return {"ok": sent, "title": title, "message": msg}

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, name="lumiscan-notifier", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            th = self._thread
            self._thread = None
        if th is not None and th.is_alive():
            th.join(timeout=1.5)

    def _run_loop(self) -> None:
        while not self._stop_event.wait(self._poll_sec):
            try:
                self.check_once()
            except Exception as exc:
                logger.debug("LumiScan notifier tick error: %s", exc)


lumiscan_notifier = LumiScanNotifier()
