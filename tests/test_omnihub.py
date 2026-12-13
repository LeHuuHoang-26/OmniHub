"""Automated verification suite for OmniHub."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = str(ROOT / ".venv" / "Scripts" / "python.exe")


def _http_json(url: str, method: str = "GET", payload: dict | None = None, timeout: float = 10.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))


class TestOmniHub(unittest.TestCase):
    def test_01_daemon_zero_bloat_imports(self) -> None:
        code = (
            "import sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
            "import hub_app; "
            "heavy = ['rapidocr', 'onnxruntime', 'cv2', 'numpy', 'yt_dlp', 'webview']; "
            "loaded = [m for m in heavy if m in sys.modules]; "
            "print(','.join(loaded)); "
            "assert not loaded, f'Heavy modules leaked into daemon: {loaded}'"
        )
        proc = subprocess.run([VENV_PYTHON, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}")

    def test_02_windows_job_object_active(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        sys.path.insert(0, str(ROOT))
        from core.win_job import WindowsJobObject

        job = WindowsJobObject()
        try:
            self.assertTrue(job.active, "WindowsJobObject failed SetInformationJobObject")
        finally:
            job.close()

    def test_03_no_clipboard_watcher_in_omnihub(self) -> None:
        for py_file in ROOT.rglob("*.py"):
            if ".venv" in py_file.parts or "tests" in py_file.parts:
                continue
            txt = py_file.read_text(encoding="utf-8", errors="ignore")
            self.assertNotIn("ClipboardWatcher", txt, f"Found ClipboardWatcher in {py_file}")
            self.assertNotIn("ConfirmToast", txt, f"Found ConfirmToast in {py_file}")

    def test_04_lumiscan_smart_merge_accumulation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys.path.insert(0, str(ROOT))
            from modules.lumiscan.core.models import CourseItem, Session
            from modules.lumiscan.core.storage import LocalStorage

            st = LocalStorage(base_dir=tmp)
            # 1. Start with an OCR capture course missing lecturer & accents, only Tuesday session
            ocr_item = CourseItem(
                id="ocr_1",
                code="1020292.2620.25.12",
                name="Mang may tinh",
                credits=None,
                lecturer="",
                sessions=[Session(day=3, start_period=6, end_period=7, room="B102")],
                weeks=[22, 23, 24],
                color="#E58B73",
                source="image_ocr",
                warnings=["Thiếu dấu"],
            )
            st.merge_courses("default", [ocr_item], mode="smart_merge")

            # 2. Accumulate Excel course with same code (adds Thursday lab session, clean Vietnamese name, weeks 24-26)
            xl_item = CourseItem(
                id="xl_1",
                code="1020292.2620.25.12",
                name="Mạng máy tính",
                credits=2.5,
                lecturer="Nguyễn Công Danh",
                sessions=[
                    Session(day=3, start_period=6, end_period=7, room="B102"),
                    Session(day=5, start_period=1, end_period=3, room="E201"),
                ],
                weeks=[24, 25, 26],
                color="#6FAAD8",
                source="excel",
            )
            # Plus a distinct course from Excel
            xl_item2 = CourseItem(
                id="xl_2",
                code="1020999.2620.25.12",
                name="Hệ điều hành",
                credits=3.0,
                lecturer="Trần Văn A",
                sessions=[Session(day=2, start_period=1, end_period=3, room="C101")],
                weeks=[22, 23, 24, 25],
                source="excel",
            )
            profiles = st.merge_courses("default", [xl_item, xl_item2], mode="smart_merge")
            courses = profiles[0].courses
            self.assertEqual(len(courses), 2)

            merged = next(c for c in courses if c.code == "1020292.2620.25.12")
            self.assertEqual(merged.name, "Mạng máy tính")
            self.assertEqual(merged.lecturer, "Nguyễn Công Danh")
            self.assertEqual(merged.credits, 2.5)
            self.assertEqual(merged.color, "#E58B73")  # preserves existing color
            self.assertEqual(merged.source, "merged")
            self.assertEqual(len(merged.sessions), 2)  # union without duplicating Tuesday
            self.assertEqual(merged.weeks, [22, 23, 24, 25, 26])

            # 3. Append mode keeps duplicates separate
            st.merge_courses("default", [xl_item2], mode="append")
            self.assertEqual(len(st.load_profiles()[0].courses), 3)

            # 4. Replace mode replaces all
            st.merge_courses("default", [xl_item2], mode="replace")
            self.assertEqual(len(st.load_profiles()[0].courses), 1)

    def test_05_facebook_extractors_and_settings(self) -> None:
        sys.path.insert(0, str(ROOT))
        from modules.facebook.url_utils import classify_facebook_url, extract_facebook_url
        from modules.facebook.downloader import extract_photo_urls_from_html

        url = extract_facebook_url("Check this https://www.facebook.com/reel/123456789?mibextid=abc")
        self.assertEqual(url, "https://www.facebook.com/reel/123456789?mibextid=abc")
        self.assertEqual(classify_facebook_url(url or ""), "video")

        html_sample = (
            '<html><head><meta property="og:image" content="https://scontent.xx.fbcdn.net/v/t39.30808-6/123_n.jpg?stp=dst-jpg_p480x480"></head>'
            '<body><script>{"viewer_image":{"uri":"https:\\/\\/scontent.xx.fbcdn.net\\/v\\/t39.30808-6\\/123_n.jpg?_nc_cat=1"}}</script></body></html>'
        )
        urls = extract_photo_urls_from_html(html_sample)
        self.assertEqual(len(urls), 1)
        self.assertNotIn("stp=", urls[0])  # higher-res variant selected

    def test_06_live_daemon_separated_lumiscan_and_companion_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_data:
            env = os.environ.copy()
            env["OMNIHUB_DATA_DIR"] = tmp_data
            env["OMNIHUB_PORT"] = "18765"
            env["OMNIHUB_COMPANION_PORT"] = "18892"

            runner_code = (
                "import sys, uvicorn; sys.path.insert(0, r'" + str(ROOT) + "'); "
                "from core.paths import HUB_HOST, HUB_PORT; "
                "import hub_app; "
                "uvicorn.run(hub_app.app, host=HUB_HOST, port=HUB_PORT, log_level='warning')"
            )
            kwargs = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.Popen([VENV_PYTHON, "-c", runner_code], env=env, **kwargs)
            try:
                base = "http://127.0.0.1:18765"
                comp_base = "http://127.0.0.1:18892"

                # Wait for hub port
                ready = False
                for _ in range(50):
                    try:
                        with socket.create_connection(("127.0.0.1", 18765), timeout=0.3):
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.2)
                self.assertTrue(ready, "OmniHub test server did not start in time")

                # 1. Status telemetry check (lazy Telegram, OCR stopped, AI stopped, Companion ON)
                code, _, st = _http_json(f"{base}/api/hub/status?gpu=1")
                self.assertEqual(code, 200)
                self.assertFalse(st["telegram"]["connected"])
                self.assertEqual(st["ocr"]["status"], "stopped")
                self.assertFalse(st["ai"]["running"])
                self.assertTrue(st["companion"]["running"])
                self.assertGreater(st["daemon"]["ram_mb"], 0)

                # 2. Companion :18892 health check + CORS header
                code, hdrs, health = _http_json(f"{comp_base}/api/health")
                self.assertEqual(code, 200)
                self.assertTrue(health["ok"])
                self.assertIn("Access-Control-Allow-Origin", hdrs)

                # 3. Toggle Companion OFF then back ON
                _, _, t_off = _http_json(f"{base}/api/companion/toggle", method="POST", payload={"enabled": False})
                self.assertFalse(t_off["running"])
                with self.assertRaises(Exception):
                    _http_json(f"{comp_base}/api/health", timeout=1.0)

                _, _, t_on = _http_json(f"{base}/api/companion/toggle", method="POST", payload={"enabled": True})
                self.assertTrue(t_on["running"])
                code, _, health2 = _http_json(f"{comp_base}/api/health")
                self.assertEqual(code, 200)
                self.assertTrue(health2["ok"])

                # 4. Separated Excel upload (must NOT start OCR worker!)
                csv_path = Path(tmp_data) / "sample.csv"
                csv_path.write_text(
                    "Mã LHP,Tên học phần,Số TC,Giảng viên,Thời khóa biểu,Tuần học\n"
                    "1020292.2620.25.12,Mạng máy tính,2.5,Nguyễn Công Danh,Thứ 2: 1-3;B102,22-25\n",
                    encoding="utf-8",
                )
                _, _, xl_res = _http_json(
                    f"{base}/api/lumiscan/excel/path",
                    method="POST",
                    payload={"file_path": str(csv_path)},
                )
                self.assertEqual(xl_res["kind"], "excel")
                self.assertEqual(xl_res["filtered_total"], 1)

                _, _, st_after_xl = _http_json(f"{base}/api/hub/status")
                self.assertEqual(st_after_xl["ocr"]["status"], "stopped")
                self.assertIsNone(st_after_xl["ocr"]["pid"])

                # 5. Capture image scan -> OCR worker spawns on demand, then release-ram kills it
                img_path = Path(tmp_data) / "sample_tkb.png"
                img = Image.new("RGB", (600, 180), "white")
                draw = ImageDraw.Draw(img)
                draw.rectangle([20, 20, 580, 150], outline="black", width=2)
                draw.text((35, 50), "1020292.2620.25.12  Mang may tinh  Thu 2,1-3,B102", fill="black")
                img.save(img_path)

                _, _, cap_res = _http_json(
                    f"{base}/api/lumiscan/capture/path",
                    method="POST",
                    payload={"file_path": str(img_path)},
                    timeout=60.0,
                )
                self.assertEqual(cap_res["kind"], "image")

                _, _, st_after_ocr = _http_json(f"{base}/api/hub/status")
                self.assertTrue(st_after_ocr["ocr"]["running"])
                self.assertGreater(st_after_ocr["ocr"]["ram_mb"], 0)
                print(
                    f"\n[Telemetry] Idle Daemon RAM: {st['daemon']['ram_mb']} MB | "
                    f"OCR Worker RAM: {st_after_ocr['ocr']['ram_mb']} MB | "
                    f"GPU: {st.get('gpu')}"
                )

                _, _, rel = _http_json(f"{base}/api/hub/release-ram", method="POST", payload={})
                self.assertIn("ocr_unloaded", rel["actions"])
                print(
                    f"[Telemetry] After release-ram: Daemon {rel['after_daemon_mb']} MB"
                )

                _, _, st_after_rel = _http_json(f"{base}/api/hub/status")
                self.assertFalse(st_after_rel["ocr"]["running"])
                self.assertEqual(st_after_rel["ocr"]["status"], "stopped")
                # 6. Facebook preview token security check (unknown token must return 404, no SSRF)
                with self.assertRaises(urllib.error.HTTPError) as ctx404:
                    urllib.request.urlopen(f"{base}/api/fb/preview-media?token=nonexistent&kind=thumb", timeout=3.0)
                self.assertEqual(ctx404.exception.code, 404)
                ctx404.exception.close()

            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def test_07_telegram_preview_speed_caches_and_stripped_thumb(self) -> None:
        sys.path.insert(0, str(ROOT))
        from types import SimpleNamespace
        from telethon.tl.types import PhotoCachedSize, PhotoSize
        from modules.telegram.telegram_service import TelegramService

        svc = TelegramService()
        # 1. Message cache & entity cache hit + clear_memory_caches
        dummy_msg = SimpleNamespace(id=77, chat_id=-100123)
        svc._cache_message(-100123, dummy_msg)
        svc._entity_cache[-100123] = object()
        self.assertIs(svc._get_cached_message(-100123, 77), dummy_msg)

        # 2. _pick_doc_thumb picks fast medium thumb 'm' over larger 'y'
        t_s = PhotoSize(type="s", w=90, h=90, size=1200)
        t_m = PhotoSize(type="m", w=320, h=320, size=9500)
        t_y = PhotoSize(type="y", w=1280, h=720, size=85000)
        doc = SimpleNamespace(thumbs=[t_y, t_s, t_m])
        self.assertIs(svc._pick_doc_thumb(doc), t_m)
        self.assertIs(svc._pick_photo_preview_size(SimpleNamespace(sizes=[t_s, t_m, t_y])), t_y)

        # 3. extract_stripped_thumb_data_uri returns inline base64 URI from PhotoCachedSize
        fake_msg = SimpleNamespace(
            photo=SimpleNamespace(sizes=[PhotoCachedSize(type="i", w=40, h=40, bytes=b"\xff\xd8\xff\xe0test")]),
            document=None,
        )
        uri = svc.extract_stripped_thumb_data_uri(fake_msg)
        self.assertIsNotNone(uri)
        self.assertTrue((uri or "").startswith("data:image/jpeg;base64,"))

        svc.clear_memory_caches()
        self.assertIsNone(svc._get_cached_message(-100123, 77))
        self.assertEqual(len(svc._entity_cache), 0)

    def test_08_facebook_fast_html_preview_and_token_security(self) -> None:
        sys.path.insert(0, str(ROOT))
        from modules.facebook.preview import FBPreviewService, parse_facebook_html_preview

        # 1. Fast HTML/JSON extractor on video HTML
        video_html = (
            '<html><head>'
            '<title>Video Test Demo | Facebook</title>'
            '<meta property="og:image" content="https://scontent.xx.fbcdn.net/v/thumb.jpg" />'
            '</head><body><script>'
            '{"playable_duration_in_ms":42500,"browser_native_sd_url":"https:\\/\\/video.xx.fbcdn.net\\/sd.mp4?a=1"}'
            '</script></body></html>'
        )
        v_res = parse_facebook_html_preview("https://www.facebook.com/reel/999", video_html, media_kind="video")
        self.assertEqual(v_res["title"], "Video Test Demo")
        self.assertEqual(v_res["media_type"], "video")
        self.assertEqual(v_res["duration"], 42)
        self.assertEqual(v_res["video_url"], "https://video.xx.fbcdn.net/sd.mp4?a=1")
        self.assertEqual(v_res["thumb_url"], "https://scontent.xx.fbcdn.net/v/thumb.jpg")

        # 2. Fast HTML extractor on photo post HTML
        photo_html = (
            '<html><head>'
            '<meta content="Album Snapshot" property="og:title">'
            '<meta property="og:image" content="https://scontent.xx.fbcdn.net/v/pic1.jpg?stp=p480x480">'
            '</head><body><script>{"viewer_image":{"uri":"https:\\/\\/scontent.xx.fbcdn.net\\/v\\/pic1.jpg?_nc_cat=1"}}</script></body></html>'
        )
        p_res = parse_facebook_html_preview("https://www.facebook.com/photo?fbid=1", photo_html, media_kind="photo")
        self.assertEqual(p_res["media_type"], "photo")
        self.assertEqual(p_res["title"], "Album Snapshot")
        self.assertEqual(len(p_res["photo_urls"]), 1)
        self.assertNotIn("stp=", p_res["photo_urls"][0])

        # 3. Token registry rejects unknown tokens and clears cleanly
        svc = FBPreviewService()
        self.assertIsNone(svc.get_token_entry("bad-token"))
        tok = svc._register_token(
            thumb_url="https://scontent.xx.fbcdn.net/v/a.jpg",
            photo_urls=["https://scontent.xx.fbcdn.net/v/a.jpg"],
            video_url="",
            cookies_file="",
        )
        self.assertIsNotNone(svc.get_token_entry(tok))
        svc.clear_caches()
        self.assertIsNone(svc.get_token_entry(tok))

    def test_09_bot_runner_lifecycle_and_stop(self) -> None:
        import asyncio
        sys.path.insert(0, str(ROOT))
        from modules.bot.manager import BotManager

        async def _run_scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                script = tmp_dir / "dummy_bot.py"
                script.write_text(
                    "import time\n"
                    "print('BOT_READY', flush=True)\n"
                    "while True:\n"
                    "    time.sleep(0.2)\n",
                    encoding="utf-8",
                )
                mgr = BotManager(config_path=tmp_dir / "bots_config.json")
                added = mgr.add_bot(path=str(script), name="Dummy Bot")
                bid = added["id"]
                self.assertFalse(added["running"])

                started = await mgr.start_bot(bid)
                self.assertTrue(started["running"])
                self.assertGreater(started["pid"], 0)
                self.assertEqual(mgr.active_count(), 1)

                # Wait briefly for stdout line to flush into log buffer
                for _ in range(25):
                    logs = mgr.get_logs(bid)
                    if "BOT_READY" in logs["text"]:
                        break
                    await asyncio.sleep(0.1)
                self.assertIn("BOT_READY", mgr.get_logs(bid)["text"])

                stopped = await mgr.stop_bot(bid)
                self.assertFalse(stopped["running"])
                self.assertEqual(stopped["status"], "stopped")
                self.assertEqual(mgr.active_count(), 0)

                deleted = await mgr.delete_bot(bid)
                self.assertTrue(deleted)
                self.assertEqual(mgr.total_count(), 0)

        asyncio.run(_run_scenario())

    def test_10_pywebview_file_filters_valid(self) -> None:
        import ast
        from webview.util import parse_file_type

        src = (ROOT / "ui_window.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        found_map = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "type_map" for t in node.targets
            ):
                type_map = ast.literal_eval(node.value)
                found_map = True
                for kind, patterns in type_map.items():
                    for pat in patterns:
                        desc, exts = parse_file_type(pat)
                        self.assertTrue(desc, f"Empty filter description for {kind}: {pat}")
                        self.assertTrue(exts, f"Empty filter exts for {kind}: {pat}")
        self.assertTrue(found_map, "type_map not found in ui_window.py")

    def test_11_bot_manager_hardening(self) -> None:
        import asyncio
        sys.path.insert(0, str(ROOT))
        from core.win_job import is_pid_running, list_descendant_pids
        from modules.bot.manager import BotManager

        async def _run_scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                script = tmp_dir / "mem_bot.py"
                script.write_text(
                    "import os, time\n"
                    "buf = bytearray(b'x') * (28 * 1024 * 1024)\n"
                    "print(f'ALLOC_PID={os.getpid()} LEN={len(buf)}', flush=True)\n"
                    "while True:\n"
                    "    time.sleep(0.2)\n",
                    encoding="utf-8",
                )
                mgr = BotManager(config_path=tmp_dir / "bots_config.json")
                added = mgr.add_bot(path=str(script), name="Mem Bot")
                bid = added["id"]

                # 1. Duplicate (path, args) must raise ValueError
                with self.assertRaises(ValueError):
                    mgr.add_bot(path=str(script), name="Dup Bot")

                # 2. Concurrent start_bot calls must start only ONE process
                s1, s2 = await asyncio.gather(mgr.start_bot(bid), mgr.start_bot(bid))
                self.assertEqual(s1["pid"], s2["pid"])
                self.assertEqual(mgr.active_count(), 1)
                stub_pid = s1["pid"]

                for _ in range(30):
                    if "ALLOC_PID=" in mgr.get_logs(bid)["text"]:
                        break
                    await asyncio.sleep(0.1)
                self.assertIn("ALLOC_PID=", mgr.get_logs(bid)["text"])

                # 3. Process-tree RAM must include child Python allocation (>= 20 MB)
                bots_snapshot = mgr.list_bots()
                self.assertEqual(len(bots_snapshot), 1)
                self.assertGreaterEqual(bots_snapshot[0]["ram_mb"], 20.0)

                descendants = list_descendant_pids(stub_pid) if os.name == "nt" else []
                tracked_pids = [stub_pid, *descendants]

                # 4. delete_bot on running bot kills entire process tree cleanly
                deleted = await mgr.delete_bot(bid)
                self.assertTrue(deleted)
                self.assertEqual(mgr.total_count(), 0)
                await asyncio.sleep(0.15)
                if os.name == "nt":
                    for pid in tracked_pids:
                        self.assertFalse(is_pid_running(pid), f"Process PID {pid} survived delete_bot")

        asyncio.run(_run_scenario())


if __name__ == "__main__":
    unittest.main(verbosity=2)
