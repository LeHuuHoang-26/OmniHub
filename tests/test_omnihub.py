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

        # 3. Mixed Video + Attached Photos post (excludes video poster t15.5256-10, keeps attached t39.30808-6 photos)
        mixed_html = (
            '<html><head>'
            '<meta property="og:title" content="Mixed Post Demo | Facebook" />'
            '<meta property="og:image" content="https://scontent.xx.fbcdn.net/v/t15.5256-10/999_n.jpg" />'
            '</head><body><script>'
            '{"playable_duration_in_ms":30000,'
            '"browser_native_sd_url":"https:\\/\\/video.xx.fbcdn.net\\/mix_sd.mp4",'
            '"browser_native_hd_url":"https:\\/\\/video.xx.fbcdn.net\\/mix_hd.mp4",'
            '"viewer_image":{"uri":"https:\\/\\/scontent.xx.fbcdn.net\\/v\\/t15.5256-10\\/999_n.jpg"},'
            '"viewer_image":{"uri":"https:\\/\\/scontent.xx.fbcdn.net\\/v\\/t39.30808-6\\/pic_a.jpg"},'
            '"viewer_image":{"uri":"https:\\/\\/scontent.xx.fbcdn.net\\/v\\/t39.30808-6\\/pic_b.jpg"}}'
            '</script></body></html>'
        )
        m_res = parse_facebook_html_preview("https://www.facebook.com/share/p/demo/", mixed_html, media_kind="post")
        self.assertEqual(m_res["media_type"], "mixed")
        self.assertEqual(m_res["video_url"], "https://video.xx.fbcdn.net/mix_sd.mp4")
        self.assertEqual(m_res["video_hd_url"], "https://video.xx.fbcdn.net/mix_hd.mp4")
        self.assertEqual(len(m_res["photo_urls"]), 2)
        self.assertTrue(all("t39.30808-6" in u for u in m_res["photo_urls"]))

        # 4. Token registry rejects unknown tokens and clears cleanly
        svc = FBPreviewService()
        self.assertIsNone(svc.get_token_entry("bad-token"))
        tok = svc._register_token(
            thumb_url="https://scontent.xx.fbcdn.net/v/a.jpg",
            photo_urls=["https://scontent.xx.fbcdn.net/v/a.jpg"],
            video_url="https://video.xx.fbcdn.net/mix_sd.mp4",
            video_hd_url="https://video.xx.fbcdn.net/mix_hd.mp4",
            cookies_file="",
        )
        self.assertIsNotNone(svc.get_token_entry(tok))
        payload = svc._build_preview_payload(
            url="https://www.facebook.com/share/p/demo/",
            media_kind="post",
            media_type="mixed",
            title="Mixed",
            description="",
            duration=30,
            token=tok,
            has_thumb=True,
            photo_count=1,
            has_video=True,
            has_video_hd=True,
            source="html",
            error="",
        )
        self.assertIn("&q=hd", payload["video_hd_proxy_url"])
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

        # 5. Fresh-subprocess nested Job Object regression check:
        #    When an auto_start bot starts BEFORE a sibling UI process is assigned to _GLOBAL_JOB,
        #    stopping the bot must NOT kill sibling processes in _GLOBAL_JOB.
        if os.name == "nt":
            probe = (
                "import asyncio, subprocess, tempfile\n"
                "from pathlib import Path\n"
                "from core.paths import get_python_exe\n"
                "from core.win_job import UI_SUBPROCESS_FLAGS, assign_pid_to_job, get_job_object, is_pid_running\n"
                "from modules.bot.manager import BotManager\n"
                "async def check():\n"
                "    get_job_object()\n"
                "    with tempfile.TemporaryDirectory() as d:\n"
                "        bot_s = Path(d) / 'b.py'\n"
                "        bot_s.write_text('import time; print(1, flush=True); time.sleep(30)\\n', encoding='utf-8')\n"
                "        mgr = BotManager(config_path=Path(d) / 'bots.json')\n"
                "        item = mgr.add_bot(path=str(bot_s), name='FirstBot')\n"
                "        started = await mgr.start_bot(item['id'])\n"
                "        bot_pid = started['pid']\n"
                "        sib = subprocess.Popen([get_python_exe(windowless=True), '-c', 'import time; time.sleep(30)'], stdin=subprocess.PIPE, creationflags=UI_SUBPROCESS_FLAGS)\n"
                "        assign_pid_to_job(sib.pid)\n"
                "        await asyncio.sleep(0.3)\n"
                "        assert sib.poll() is None and is_pid_running(sib.pid)\n"
                "        await mgr.stop_bot(item['id'])\n"
                "        await asyncio.sleep(0.4)\n"
                "        alive = (sib.poll() is None) and is_pid_running(sib.pid)\n"
                "        bot_alive = is_pid_running(bot_pid)\n"
                "        sib.terminate()\n"
                "        try: sib.wait(timeout=2)\n"
                "        except Exception: sib.kill()\n"
                "        assert not bot_alive, 'Bot survived stop_bot'\n"
                "        assert alive, 'Sibling in _GLOBAL_JOB was killed by stop_bot!'\n"
                "asyncio.run(check())\n"
            )
            kwargs: dict[str, object] = {"cwd": str(ROOT), "capture_output": True, "text": True, "timeout": 20}
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.run([VENV_PYTHON, "-c", probe], **kwargs)  # type: ignore[arg-type]
            self.assertEqual(proc.returncode, 0, f"Nested Job Object regression failed:\n{proc.stdout}\n{proc.stderr}")

    def test_12_multi_extension_manager_and_zip_export(self) -> None:
        import zipfile
        sys.path.insert(0, str(ROOT))
        from modules.companion.extensions_manager import BUILTIN_EXT_ID, ExtensionManager

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            vault_dir = tmp_dir / "vault"
            exports_dir = tmp_dir / "exports"
            mgr = ExtensionManager(
                config_path=tmp_dir / "extensions_registry.json",
                vault_dir=vault_dir,
                exports_dir=exports_dir,
                builtin_dir=ROOT / "extension",
            )

            # 1. Built-in OmniMedia Saver must be present, valid MV3, and protected from deletion
            items = mgr.list_extensions()
            builtin = next((x for x in items if x["id"] == BUILTIN_EXT_ID), None)
            self.assertIsNotNone(builtin)
            assert builtin is not None
            self.assertTrue(builtin["valid"])
            self.assertEqual(builtin["manifest_version"], 3)
            self.assertTrue(builtin["has_icon"])
            self.assertTrue(any(f["rel_path"] == "manifest.json" for f in builtin["files"]))
            with self.assertRaises(ValueError):
                mgr.remove_extension(BUILTIN_EXT_ID)

            # 2. Add unpacked folder extension directly & reject duplicate
            ext_folder = tmp_dir / "my_helper_ext"
            ext_folder.mkdir()
            (ext_folder / "manifest.json").write_text(
                json.dumps(
                    {
                        "manifest_version": 3,
                        "name": "Helper Ext",
                        "version": "1.2.0",
                        "description": "Test helper",
                        "permissions": ["tabs", "storage"],
                    }
                ),
                encoding="utf-8",
            )
            (ext_folder / "content.js").write_text("console.log('hi');", encoding="utf-8")

            added_folder = mgr.add_extension(str(ext_folder))
            self.assertEqual(added_folder["name"], "Helper Ext")
            self.assertEqual(added_folder["version"], "1.2.0")
            self.assertFalse(added_folder["managed_copy"])
            self.assertEqual(added_folder["permissions"], ["tabs", "storage"])
            with self.assertRaises(ValueError):
                mgr.add_extension(str(ext_folder))

            # 3. Path traversal in resolve_extension_file must raise ValueError
            with self.assertRaises(ValueError):
                mgr.resolve_extension_file(added_folder["id"], "../../secret")

            # 4. Add .zip extension containing an outer folder -> safely extracted to vault_dir
            zip_in = tmp_dir / "packed_ext.zip"
            with zipfile.ZipFile(zip_in, "w") as zf:
                zf.writestr(
                    "outer_wrap/manifest.json",
                    json.dumps({"manifest_version": 3, "name": "Zip Ext", "version": "2.0.1"}),
                )
                zf.writestr("outer_wrap/background.js", "// bg")

            added_zip = mgr.add_extension(str(zip_in))
            self.assertEqual(added_zip["name"], "Zip Ext")
            self.assertTrue(added_zip["managed_copy"])
            zip_ext_dir = Path(added_zip["path"])
            self.assertTrue((zip_ext_dir / "manifest.json").is_file())
            self.assertEqual(os.path.commonpath([str(vault_dir.resolve()), str(zip_ext_dir.resolve())]), str(vault_dir.resolve()))

            # 5. Export ZIP cleanly
            exported_zip = mgr.export_zip(added_zip["id"])
            self.assertTrue(exported_zip.is_file())
            with zipfile.ZipFile(exported_zip, "r") as zout:
                self.assertIn("manifest.json", zout.namelist())
                self.assertIn("background.js", zout.namelist())

            # 6. Removing managed_copy extension deletes both entry and vault copy folder
            removed = mgr.remove_extension(added_zip["id"])
            self.assertTrue(removed)
            self.assertFalse(zip_ext_dir.exists())

    def test_13_extension_contextual_companion_modes(self) -> None:
        import asyncio
        sys.path.insert(0, str(ROOT))
        from core.win_job import is_pid_running, list_descendant_pids
        from modules.companion.extensions_manager import BUILTIN_EXT_ID, ExtensionManager

        async def _run_scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                mgr = ExtensionManager(
                    config_path=tmp_dir / "extensions_registry.json",
                    vault_dir=tmp_dir / "vault",
                    exports_dir=tmp_dir / "exports",
                    builtin_dir=ROOT / "extension",
                )

                # 1. Built-in OmniMedia Saver is locked to "shared"
                builtin = mgr.get_extension(BUILTIN_EXT_ID)
                self.assertIsNotNone(builtin)
                assert builtin is not None
                self.assertEqual(builtin["companion_mode"], "shared")
                with self.assertRaises(ValueError):
                    await mgr.update_companion_config(BUILTIN_EXT_ID, companion_mode="none")

                # 2. User extension defaults to "none", can switch to "shared" and "custom"
                ext_dir = tmp_dir / "custom_comp_ext"
                ext_dir.mkdir()
                (ext_dir / "manifest.json").write_text(
                    json.dumps({"manifest_version": 3, "name": "Ext With Companion", "version": "1.0.0"}),
                    encoding="utf-8",
                )
                comp_script = ext_dir / "comp_worker.py"
                comp_script.write_text(
                    "import os, time\n"
                    "buf = bytearray(b'c') * (24 * 1024 * 1024)\n"
                    "print(f'COMP_READY_PID={os.getpid()} LEN={len(buf)}', flush=True)\n"
                    "while True:\n"
                    "    time.sleep(0.2)\n",
                    encoding="utf-8",
                )

                added = mgr.add_extension(str(ext_dir))
                eid = added["id"]
                self.assertEqual(added["companion_mode"], "none")

                shared_cfg = await mgr.update_companion_config(eid, companion_mode="shared")
                self.assertEqual(shared_cfg["companion_mode"], "shared")

                custom_cfg = await mgr.update_companion_config(
                    eid,
                    companion_mode="custom",
                    companion_script=str(comp_script),
                    companion_args="--port 19999",
                    companion_auto_start=True,
                )
                self.assertEqual(custom_cfg["companion_mode"], "custom")
                self.assertTrue(custom_cfg["companion_auto_start"])

                started = await mgr.start_custom_companion(eid)
                cc = started["custom_companion"]
                self.assertTrue(cc["running"])
                self.assertGreater(cc["pid"], 0)
                self.assertEqual(mgr.active_custom_count(), 1)
                stub_pid = cc["pid"]

                for _ in range(30):
                    if "COMP_READY_PID=" in mgr.get_custom_companion_logs(eid)["text"]:
                        break
                    await asyncio.sleep(0.1)
                self.assertIn("COMP_READY_PID=", mgr.get_custom_companion_logs(eid)["text"])

                cur = mgr.get_extension(eid)
                self.assertIsNotNone(cur)
                assert cur is not None
                self.assertGreaterEqual(cur["custom_companion"]["ram_mb"], 18.0)

                descendants = list_descendant_pids(stub_pid) if os.name == "nt" else []
                tracked_pids = [stub_pid, *descendants]

                # 3. Switching mode back to "none" automatically stops the custom companion process tree
                reset_cfg = await mgr.update_companion_config(eid, companion_mode="none")
                self.assertEqual(reset_cfg["companion_mode"], "none")
                self.assertFalse(reset_cfg["custom_companion"]["running"])
                self.assertEqual(mgr.active_custom_count(), 0)
                await asyncio.sleep(0.15)
                if os.name == "nt":
                    for pid in tracked_pids:
                        self.assertFalse(is_pid_running(pid), f"Custom companion PID {pid} survived mode switch")

        asyncio.run(_run_scenario())

    def test_14_lumiscan_semester_datetime_and_anchor(self) -> None:
        import datetime as dt

        sys.path.insert(0, str(ROOT))
        from modules.lumiscan.core.exporter import export_ics
        from modules.lumiscan.core.models import (
            CourseItem,
            ScheduleProfile,
            Session,
            compute_semester_time_info,
            compute_week1_monday,
            normalize_to_monday,
        )
        from modules.lumiscan.core.storage import LocalStorage

        # 1. Anchor math (Wednesday 2026-01-07 snaps to Monday 2026-01-05)
        self.assertEqual(normalize_to_monday("2026-01-07"), "2026-01-05")
        w1 = compute_week1_monday("2026-01-07", 22)
        self.assertEqual(w1, "2025-08-11")

        # 2. DUT-style semester (weeks 22-25;29-40, Monday T1-2 + Monday T6-7)
        weeks_list = [*range(22, 26), *range(29, 41)]
        profile = ScheduleProfile(
            id="hk2",
            name="HK2 DUT",
            week1_monday=w1,
            anchor_week=22,
            courses=[
                CourseItem(
                    id="c1",
                    code="1020001",
                    name="Mạng máy tính",
                    sessions=[Session(day=2, start_period=1, end_period=2, room="H207")],
                    weeks=weeks_list,
                    weeks_raw="22-25;29-40",
                ),
                CourseItem(
                    id="c2",
                    code="1020002",
                    name="Lập trình Java",
                    sessions=[Session(day=2, start_period=6, end_period=7, room="B102")],
                    weeks=weeks_list,
                    weeks_raw="22-25;29-40",
                ),
            ],
        )

        # Upcoming check
        up = compute_semester_time_info(profile, now=dt.datetime(2025, 12, 15, 10, 0))
        self.assertTrue(up["configured"])
        self.assertEqual(up["status"], "upcoming")
        self.assertEqual(up["days_until_start"], 21)
        self.assertEqual(up["start_date"], "2026-01-05")

        # Active class & next class check (Monday Week 22 at 07:30 -> Tiết 1)
        act = compute_semester_time_info(profile, now=dt.datetime(2026, 1, 5, 7, 30))
        self.assertEqual(act["status"], "active")
        self.assertEqual(act["current_week"], 22)
        self.assertEqual(act["current_period"], 1)
        self.assertIsNotNone(act["active_session"])
        self.assertEqual(act["active_session"]["course_id"], "c1")
        self.assertIsNotNone(act["next_session"])
        self.assertEqual(act["next_session"]["course_id"], "c2")

        # Mid-semester break check (Monday Week 26, not in [22..25, 29..40])
        brk = compute_semester_time_info(profile, now=dt.datetime(2026, 2, 2, 9, 0))
        self.assertEqual(brk["status"], "break")
        self.assertEqual(brk["current_week"], 26)
        self.assertIsNone(brk["active_session"])

        # Ended semester check
        end_info = compute_semester_time_info(profile, now=dt.datetime(2026, 6, 1, 9, 0))
        self.assertEqual(end_info["status"], "ended")
        self.assertGreater(end_info["days_since_end"], 0)
        self.assertFalse(end_info["can_evaluate_today"])

        # Unconfigured semester with specific weeks must NOT notify/claim today's sessions
        unconf_weeks = ScheduleProfile(
            id="unconf_w",
            name="Unconfigured With Weeks",
            week1_monday="",
            anchor_week=1,
            courses=profile.courses,
        )
        uc_info = compute_semester_time_info(unconf_weeks, now=dt.datetime(2026, 1, 5, 7, 30))
        self.assertFalse(uc_info["configured"])
        self.assertFalse(uc_info["can_evaluate_today"])
        self.assertIsNone(uc_info["active_session"])
        self.assertIsNone(uc_info["next_session"])

        # Unconfigured semester with NO week restriction still evaluates weekday sessions
        unconf_plain = ScheduleProfile(
            id="unconf_plain",
            name="Unconfigured Generic",
            week1_monday="",
            anchor_week=1,
            courses=[
                CourseItem(
                    id="c_gen",
                    code="GEN1",
                    name="Toán rời rạc",
                    sessions=[Session(day=2, start_period=1, end_period=2, room="H101")],
                    weeks=[],
                )
            ],
        )
        ug_info = compute_semester_time_info(unconf_plain, now=dt.datetime(2026, 1, 5, 7, 30))
        self.assertTrue(ug_info["can_evaluate_today"])
        self.assertIsNotNone(ug_info["active_session"])
        self.assertEqual(ug_info["active_session"]["course_id"], "c_gen")

        # 4. Windows notification gating: only fires when today's schedule actually has an upcoming class
        from modules.lumiscan.core.notifier import find_due_class_notifications

        notified: set[str] = set()
        # Monday 2026-01-05 12:20 -> c2 starts at 12:30 (10 mins left <= lead 15)
        due = find_due_class_notifications(
            profile,
            {"notify_enabled": True, "notify_lead_minutes": 15},
            now_dt=dt.datetime(2026, 1, 5, 12, 20),
            notified_keys=notified,
        )
        self.assertEqual(len(due), 1)
        self.assertIn("Lập trình Java", due[0]["message"])
        self.assertIn("12:30", due[0]["message"])

        # Same class already notified today -> suppressed
        notified.add(due[0]["key"])
        self.assertEqual(
            find_due_class_notifications(
                profile,
                {"notify_enabled": True, "notify_lead_minutes": 15},
                now_dt=dt.datetime(2026, 1, 5, 12, 22),
                notified_keys=notified,
            ),
            [],
        )
        # Too early (25 mins before 12:30 > lead 15) -> []
        self.assertEqual(
            find_due_class_notifications(
                profile,
                {"notify_enabled": True, "notify_lead_minutes": 15},
                now_dt=dt.datetime(2026, 1, 5, 12, 5),
            ),
            [],
        )
        # Disabled, unconfigured with weeks, upcoming, or break week -> []
        self.assertEqual(
            find_due_class_notifications(
                profile,
                {"notify_enabled": False, "notify_lead_minutes": 15},
                now_dt=dt.datetime(2026, 1, 5, 12, 20),
            ),
            [],
        )
        self.assertEqual(
            find_due_class_notifications(
                unconf_weeks,
                {"notify_enabled": True, "notify_lead_minutes": 15},
                now_dt=dt.datetime(2026, 1, 5, 12, 20),
            ),
            [],
        )
        self.assertEqual(
            find_due_class_notifications(
                profile,
                {"notify_enabled": True, "notify_lead_minutes": 15},
                now_dt=dt.datetime(2025, 12, 15, 12, 20),
            ),
            [],
        )
        self.assertEqual(
            find_due_class_notifications(
                profile,
                {"notify_enabled": True, "notify_lead_minutes": 15},
                now_dt=dt.datetime(2026, 2, 2, 12, 20),
            ),
            [],
        )

        # 3. Persistence of anchor_week & per-semester custom period_times + ICS export
        with tempfile.TemporaryDirectory() as tmp:
            st = LocalStorage(base_dir=tmp)
            custom_periods = [
                {"period": 1, "start": "07:15", "end": "08:05"},
                {"period": 2, "start": "08:15", "end": "09:05"},
            ]
            _, created = st.create_profile(
                "Học kỳ Hè",
                week1_monday=w1,
                anchor_week=22,
                period_times=custom_periods,
            )
            created.courses = [profile.courses[0]]
            reloaded = st.load_profiles()
            matched = [p for p in reloaded if p.id == created.id][0]
            self.assertEqual(matched.anchor_week, 22)
            self.assertEqual(matched.period_times, custom_periods)

            ics = export_ics([profile.courses[0]], period_times=matched.period_times, week1_monday=matched.week1_monday)
            self.assertIn("DTSTART;TZID=Asia/Ho_Chi_Minh:20260105T071500", ics)
            self.assertIn("DTEND;TZID=Asia/Ho_Chi_Minh:20260105T090500", ics)

    def test_15_startup_perf_lazy_imports_and_cache(self) -> None:
        import asyncio
        import time as _time

        # 1. Subprocess import hub_app must keep heavy libs out of sys.modules
        probe = (
            "import json, sys; import hub_app; "
            "heavy = [m for m in ('telethon','bs4','requests','PIL','openpyxl','yt_dlp') if m in sys.modules]; "
            "print(json.dumps(heavy))"
        )
        proc = subprocess.run(
            [VENV_PYTHON, "-c", probe],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        loaded_heavy = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(loaded_heavy, [], f"Heavy modules eagerly loaded on hub_app import: {loaded_heavy}")

        # 2. find_ytdlp_version uses fast metadata lookup (<< 200ms)
        sys.path.insert(0, str(ROOT))
        from modules.companion.server import find_ytdlp_version
        t0 = _time.perf_counter()
        ver = find_ytdlp_version()
        elapsed_ms = (_time.perf_counter() - t0) * 1000.0
        self.assertTrue(bool(ver))
        self.assertLess(elapsed_ms, 200.0, f"find_ytdlp_version unexpectedly slow: {elapsed_ms:.1f}ms")

        # 3. Middleware serves immutable cache for versioned ?v= assets and no-cache for HTML
        from starlette.requests import Request
        from starlette.responses import Response
        import hub_app

        async def _dummy_next(_req: Request) -> Response:
            return Response("ok")

        async def _check_headers() -> tuple[str, str]:
            r_html = await hub_app.no_cache_ui_middleware(
                Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}),
                _dummy_next,
            )
            r_js = await hub_app.no_cache_ui_middleware(
                Request(
                    {"type": "http", "method": "GET", "path": "/static/js/shell.js", "query_string": b"v=1", "headers": []}
                ),
                _dummy_next,
            )
            return r_html.headers.get("cache-control", ""), r_js.headers.get("cache-control", "")

        cc_html, cc_js = asyncio.run(_check_headers())
        self.assertIn("no-cache", cc_html)
        self.assertIn("immutable", cc_js)

        # 4. Modular ESM layout present and legacy monolith JS files removed
        self.assertTrue((ROOT / "web" / "tokens.css").is_file())
        self.assertTrue((ROOT / "web" / "js" / "shell.js").is_file())
        self.assertTrue((ROOT / "modules" / "lumiscan" / "static" / "js" / "main.js").is_file())
        self.assertFalse((ROOT / "web" / "app.js").exists())
        self.assertFalse((ROOT / "modules" / "lumiscan" / "static" / "app.js").exists())

    def test_16_warm_window_hide_and_ipc(self) -> None:
        sys.path.insert(0, str(ROOT))
        import omnihub
        import ui_window

        # 1. IPC line parser
        self.assertEqual(ui_window.parse_ipc_command('{"cmd":"show","tab":"bot"}\n'), {"cmd": "show", "tab": "bot"})
        self.assertIsNone(ui_window.parse_ipc_command("   "))
        self.assertIsNone(ui_window.parse_ipc_command("{not-json"))
        self.assertIsNone(ui_window.parse_ipc_command('{"tab":"bot"}'))

        # 2. Closing handler hides instead of destroying unless force_close=True
        events: list[str] = []

        class _FakeWindow:
            def hide(self) -> None:
                events.append("hide")

        state = {"force_close": False}
        handler = ui_window.make_closing_handler(_FakeWindow(), state, trim_fn=lambda: events.append("trim"))
        self.assertFalse(handler())
        self.assertEqual(events, ["hide", "trim"])

        events.clear()
        state["force_close"] = True
        self.assertTrue(handler())
        self.assertEqual(events, [])

        # 3. UIWindowController._send_ipc & close() deliver JSON lines over stdin and exit cleanly
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "ipc_seen.txt"
            ctrl = omnihub.UIWindowController()
            mock_script = (
                "import sys; "
                f"out = open({json.dumps(str(log_file))}, 'w', encoding='utf-8'); "
                "lines = [ln.strip() for ln in sys.stdin if ln.strip()]; "
                "out.write('\\n'.join(lines)); out.close()"
            )
            kwargs: dict[str, object] = {
                "stdin": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
            }
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.Popen([VENV_PYTHON, "-c", mock_script], **kwargs)  # type: ignore[arg-type]
            ctrl._proc = proc
            self.assertTrue(ctrl._send_ipc({"cmd": "show", "tab": "facebook"}))
            ctrl.close()
            self.assertEqual(proc.returncode, 0)
            written = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(written), 2)
            self.assertEqual(json.loads(written[0]), {"cmd": "show", "tab": "facebook"})
            self.assertEqual(json.loads(written[1]), {"cmd": "quit"})

        # 4. Windows foreground focus & safe PID-scoped HWND resolution
        from core import win_job

        self.assertTrue(callable(win_job.allow_set_foreground_window))
        self.assertTrue(callable(win_job.find_hwnd_by_pid))
        self.assertTrue(callable(win_job.is_hwnd_maximized))
        if os.name == "nt":
            self.assertIsNotNone(win_job._user32.IsWindowVisible.argtypes)
            self.assertIsNotNone(win_job._user32.IsZoomed.argtypes)
            self.assertIsNotNone(win_job._user32.SetWindowPos.argtypes)
            self.assertEqual(ui_window._find_window_hwnd("__nonexistent_omnihub_window__"), 0)
            self.assertFalse(win_job.is_hwnd_maximized(0))

        # 4b. Mini-player only auto-shows in mini mode when a music track is active (and playing)
        self.assertTrue(
            ui_window.should_auto_show_mini(
                "mini",
                "http://127.0.0.1:18790/mini",
                {"current_track": {"id": "abc"}, "playing": True},
            )
        )
        self.assertFalse(
            ui_window.should_auto_show_mini(
                "mini",
                "http://127.0.0.1:18790/mini",
                {"current_track": None, "playing": False},
            )
        )
        self.assertFalse(
            ui_window.should_auto_show_mini(
                "mini",
                "http://127.0.0.1:18790/mini",
                {"current_track": {"id": "abc"}, "playing": False},
            )
        )
        self.assertTrue(
            ui_window.should_auto_show_mini(
                "mini",
                "http://127.0.0.1:18790/mini",
                {"current_track": {"id": "abc"}, "playing": False},
                require_playing=False,
            )
        )
        self.assertFalse(
            ui_window.should_auto_show_mini(
                "audio",
                "http://127.0.0.1:18790/mini",
                {"current_track": {"id": "abc"}, "playing": True},
            )
        )
        self.assertFalse(ui_window.should_auto_show_mini("mini", "http://127.0.0.1:18790/mini", None))

        # 4c. An already-detached Mini-Player stays visible when main window hides to tray
        mini_u = "http://127.0.0.1:18790/mini"
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide(
                "audio",
                mini_u,
                {"track_id": "abc", "playing": True},
                mini_already_visible=True,
            ),
            "keep",
        )
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide(
                "mini",
                mini_u,
                {"current_track": {"id": "abc"}, "playing": False},
                mini_already_visible=True,
            ),
            "keep",
        )
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide("audio", mini_u, None, mini_already_visible=True),
            "keep",
        )
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide(
                "mini",
                mini_u,
                {"track_id": None, "current_track": None, "playing": False},
                mini_already_visible=True,
            ),
            "hide",
        )
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide(
                "mini",
                mini_u,
                {"track_id": "abc", "playing": True},
                mini_already_visible=False,
            ),
            "show",
        )
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide(
                "audio",
                mini_u,
                {"track_id": "abc", "playing": True},
                mini_already_visible=False,
            ),
            "hide",
        )
        self.assertEqual(
            ui_window.resolve_mini_on_main_hide(
                "mini",
                mini_u,
                {"track_id": "abc", "playing": False},
                mini_already_visible=False,
            ),
            "hide",
        )

        call_order: list[tuple[str, object]] = []

        class _AliveProc:
            pid = 42424

            @staticmethod
            def poll() -> None:
                return None

        ctrl_order = omnihub.UIWindowController()
        ctrl_order._proc = _AliveProc()  # type: ignore[assignment]
        ctrl_order._hwnd = 98765

        orig_allow = omnihub.allow_set_foreground_window
        orig_focus = omnihub.focus_hwnd
        try:
            omnihub.allow_set_foreground_window = lambda pid=None: (call_order.append(("allow", pid)), True)[1]  # type: ignore[assignment]
            omnihub.focus_hwnd = lambda hwnd=None: (call_order.append(("parent_focus", hwnd)), True)[1]  # type: ignore[assignment]
            ctrl_order._send_ipc = lambda payload: (call_order.append(("ipc", payload)), True)[1]  # type: ignore[method-assign]
            self.assertTrue(ctrl_order.show(tab="system"))
        finally:
            omnihub.allow_set_foreground_window = orig_allow
            omnihub.focus_hwnd = orig_focus

        self.assertEqual(
            call_order,
            [("allow", 42424), ("ipc", {"cmd": "show", "tab": "system"})],
        )

    def test_17_bot_ui_manifest_chat_and_hotkey(self) -> None:
        import asyncio
        import re

        sys.path.insert(0, str(ROOT))
        from core.win_job import parse_hotkey_spec
        from modules.bot.manager import _parse_bot_ui_manifest

        # 1. _parse_bot_ui_manifest strictly accepts localhost URLs and rejects external origins
        valid = _parse_bot_ui_manifest(
            '[OMNIHUB_BOT_UI] {"name":"OmniMusic","view_url":"http://127.0.0.1:18790/view","mini_url":"http://127.0.0.1:18790/mini","chat_url":"http://127.0.0.1:18790/chat","chat_api":"http://127.0.0.1:18790/api/chat"}'
        )
        self.assertIsNotNone(valid)
        assert valid is not None
        self.assertEqual(valid["view_url"], "http://127.0.0.1:18790/view")
        self.assertIsNone(
            _parse_bot_ui_manifest(
                '[OMNIHUB_BOT_UI] {"view_url":"https://evil.example/view","chat_api":"http://127.0.0.1:18790/api/chat"}'
            )
        )
        self.assertIsNone(_parse_bot_ui_manifest("normal stdout line"))

        # 2. parse_hotkey_spec validation
        self.assertIsNotNone(parse_hotkey_spec("alt+m"))
        self.assertIsNotNone(parse_hotkey_spec("ctrl+alt+m"))
        self.assertIsNone(parse_hotkey_spec("m"))
        self.assertIsNone(parse_hotkey_spec("badmod+zzz"))

        # 3. Standalone OmniMusic_Bot engine commands + live server UI/state endpoints
        omni_bot_dir = Path(r"D:\Anothers\Bot\OmniMusic_Bot")
        self.assertTrue((omni_bot_dir / "bot.py").is_file())
        sys.path.insert(0, str(omni_bot_dir))
        try:
            import engine as music_engine

            self.assertEqual(music_engine.normalize_natural_query("bật bài lofi chill"), "lofi chill")
            self.assertEqual(music_engine.normalize_natural_query("mở nhạc sơn tùng"), "sơn tùng")
            eng = music_engine.MusicEngine()

            async def _exercise_engine() -> None:
                r_help = await eng.handle_chat("/help")
                self.assertTrue(r_help["ok"])
                r_vol = await eng.handle_chat("/vol 42")
                self.assertEqual(r_vol["state"]["volume"], 42)
                r_loop = await eng.handle_chat("/loop one")
                self.assertEqual(r_loop["state"]["loop_mode"], "one")
                r_mini = await eng.handle_chat("/mini")
                self.assertEqual(r_mini["overlay_action"], "show_mini")
                self.assertEqual(r_mini["state"]["bg_mode"], "mini")
                r_aud = await eng.handle_chat("/audio")
                self.assertEqual(r_aud["overlay_action"], "hide_mini")
                self.assertEqual(r_aud["state"]["bg_mode"], "audio")
                r_q = await eng.handle_chat("/q 720p")
                self.assertEqual(r_q["state"]["video_quality"], "720")
                self.assertEqual(r_q["state"]["media_mode"], "video")
                r_hd = await eng.handle_chat("/hd")
                self.assertEqual(r_hd["state"]["video_quality"], "auto")

                # 3b. Search pagination: refresh_search & /more cycle 5 distinct items per page
                eng.search_query = "lofi"
                eng.search_pool = [
                    {"index": i + 1, "title": f"Track {i + 1}", "webpage_url": f"https://www.youtube.com/watch?v=id{i + 1}"}
                    for i in range(12)
                ]
                eng.search_page = 0
                eng._apply_search_page()
                p1_urls = [r["webpage_url"] for r in eng.snapshot()["search_results"]]
                self.assertEqual(len(p1_urls), 5)

                s_p2 = await eng.apply_control("refresh_search")
                p2_urls = [r["webpage_url"] for r in s_p2["search_results"]]
                self.assertEqual(s_p2["search_page"], 2)
                self.assertEqual(s_p2["search_total_pages"], 3)
                self.assertEqual(len(p2_urls), 5)
                self.assertEqual(set(p1_urls) & set(p2_urls), set())

                r_more = await eng.handle_chat("/more")
                p3_urls = [r["webpage_url"] for r in r_more["state"]["search_results"]]
                self.assertEqual(r_more["state"]["search_page"], 3)
                self.assertEqual(len(p3_urls), 2)

                # 3c. Playback continuity: seek_seq unchanged on volume/loop/bg_mode & set_sink preserves non-zero position
                eng.queue = [{"id": "trk1", "title": "Song 1"}]
                eng.current_index = 0
                eng.playing = True
                eng.media_mode = "video"
                eng.position_sec = 0.0
                seq_before = eng.seek_seq

                await eng.apply_control("volume", {"volume": 65})
                await eng.apply_control("loop", {"loop_mode": "all"})
                await eng.apply_control("set_bg_mode", {"bg_mode": "audio"})
                self.assertEqual(eng.seek_seq, seq_before)
                self.assertEqual(eng.media_mode, "video")

                await eng.apply_control("sync_pos", {"position_sec": 42.5})
                self.assertEqual(eng.position_sec, 42.5)
                await eng.apply_control("sync_pos", {"position_sec": 0.0})
                self.assertEqual(eng.position_sec, 42.5)

                s_mini = await eng.apply_control("set_sink", {"active_sink": "mini", "position_sec": 42.5})
                self.assertGreater(s_mini["seek_seq"], seq_before)
                self.assertEqual(s_mini["position_sec"], 42.5)

                s_main = await eng.apply_control("set_sink", {"active_sink": "main", "position_sec": 0.0})
                self.assertEqual(s_main["position_sec"], 42.5)

                s_seek = await eng.apply_control("seek", {"position_sec": 15.0})
                self.assertEqual(s_seek["position_sec"], 15.0)
                self.assertGreater(s_seek["seek_seq"], s_main["seek_seq"])

                # 3d. Master clock + main_clients tracking (0ms audio continuity on set_sink)
                self.assertFalse(eng.clock_snapshot()["main_active"])
                eng.register_main_client()
                clk_on = eng.clock_snapshot()
                self.assertTrue(clk_on["main_active"])
                self.assertEqual(clk_on["track_id"], "trk1")
                self.assertGreater(clk_on["position_ts"], 0.0)
                seq_master = eng.seek_seq
                await eng.apply_control("set_sink", {"active_sink": "mini"})
                self.assertEqual(eng.seek_seq, seq_master)
                await eng.apply_control("set_sink", {"active_sink": "main"})
                self.assertEqual(eng.seek_seq, seq_master)
                eng.unregister_main_client()
                self.assertFalse(eng.clock_snapshot()["main_active"])

            asyncio.run(_exercise_engine())

            ui_src = (ROOT / "ui_window.py").read_text(encoding="utf-8")
            self.assertGreaterEqual(ui_src.count("easy_drag=False"), 2)
            self.assertIn("pending_mini_on_chat_hide", ui_src)
            self.assertIn("chat_resized_at", ui_src)
            self.assertIn("min(540,", ui_src)
            chat_src = (omni_bot_dir / "ui" / "chat.html").read_text(encoding="utf-8")
            self.assertIn("pywebviewready", chat_src)
            self.assertIn("!hasResults", chat_src)
        finally:
            if str(omni_bot_dir) in sys.path:
                sys.path.remove(str(omni_bot_dir))

        # 4. Spawn standalone OmniMusic_Bot on free port 0, check [OMNIHUB_BOT_UI] and 200 OK endpoints
        kwargs: dict[str, object] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(
            [VENV_PYTHON, str(omni_bot_dir / "bot.py"), "--port", "0"],
            cwd=str(omni_bot_dir),
            **kwargs,  # type: ignore[arg-type]
        )
        try:
            manifest = None
            deadline = time.monotonic() + 10.0
            assert proc.stdout is not None
            while time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                m = re.search(r"\[OMNIHUB_BOT_UI\]\s+(\{.+\})", line)
                if m:
                    manifest = json.loads(m.group(1))
                    break
            self.assertIsNotNone(manifest, "OmniMusic_Bot did not emit [OMNIHUB_BOT_UI] manifest")
            assert manifest is not None
            for key in ("view_url", "mini_url", "chat_url", "state_api"):
                req = urllib.request.Request(manifest[key], method="GET")
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    self.assertEqual(resp.status, 200)
            hls_js_url = manifest["view_url"].replace("/view", "/ui/hls.min.js")
            with urllib.request.urlopen(urllib.request.Request(hls_js_url, method="GET"), timeout=5.0) as hresp:
                self.assertEqual(hresp.status, 200)
            clock_url = manifest["view_url"].replace("/view", "/api/clock")
            with urllib.request.urlopen(urllib.request.Request(clock_url, method="GET"), timeout=5.0) as cresp:
                self.assertEqual(cresp.status, 200)
                cjson = json.loads(cresp.read().decode("utf-8"))
                for fld in ("track_id", "playing", "position_sec", "server_now", "main_active", "seek_seq"):
                    self.assertIn(fld, cjson)
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()

    def test_18_lnkscan_extractor_slicer_and_api(self) -> None:
        from io import BytesIO
        import shutil
        from PIL import Image, ImageDraw
        from fastapi.testclient import TestClient

        from modules.lnkscan.article_extractor import extract_article_from_html
        from modules.lnkscan.config import load_lnkscan_config, save_lnkscan_config
        from modules.lnkscan.renderer import slice_png_smart
        from modules.lnkscan.scanner import lnkscan_service
        import hub_app

        # 1. Article HTML extractor: title, markdown, table, code, images, embedded video, next chapter, noise removal
        sample_html = """<!doctype html>
        <html>
          <head>
            <title>Hướng dẫn Python nâng cao - TechBlog</title>
            <meta property="og:site_name" content="TechBlog" />
            <meta property="og:image" content="https://cdn.example.com/cover.jpg" />
          </head>
          <body>
            <nav>Menu điều hướng cần bỏ</nav>
            <article>
              <h1>Hướng dẫn Python nâng cao</h1>
              <p class="author">Tác giả: Nguyễn Văn A</p>
              <p>Đây là đoạn mở đầu dài hơn để đảm bảo trích xuất chuẩn bài viết với nhiều nội dung hơn năm mươi từ cho thử nghiệm LnkScan.</p>
              <h2>Bảng thông số</h2>
              <table>
                <tr><th>Mục</th><th>Giá trị</th></tr>
                <tr><td>Chuẩn</td><td>HTTP/2</td></tr>
              </table>
              <pre><code>def hello():\n    return "ok"</code></pre>
              <img src="/img/diagram.png" alt="Sơ đồ" />
              <video src="/vid/demo.mp4"></video>
              <p>Đoạn kết luận với thông tin bổ sung về kiến trúc hệ thống và hiệu suất chạy thực tế trên Windows và Edge headless.</p>
              <div class="advertisement">Quảng cáo cần loại bỏ</div>
              <a rel="next" href="/chap-2">Chương tiếp theo</a>
            </article>
            <footer>Bản quyền footer</footer>
          </body>
        </html>"""

        art = extract_article_from_html(sample_html, "https://example.com/chap-1")
        self.assertIn("Hướng dẫn Python nâng cao", art["title"])
        self.assertEqual(art["site_name"], "TechBlog")
        self.assertTrue(art["is_article"])
        self.assertIn("| Mục | Giá trị |", art["markdown"])
        self.assertIn("```", art["markdown"])
        self.assertIn("https://example.com/img/diagram.png", art["photo_urls"])
        self.assertIn("https://example.com/vid/demo.mp4", art["embedded_videos"])
        self.assertEqual(art["next_chapter_url"], "https://example.com/chap-2")
        self.assertNotIn("Quảng cáo cần loại bỏ", art["markdown"])

        # 2. Smart whitespace-aware PNG slicer
        img = Image.new("RGB", (800, 4200), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        for band_start in (200, 1200, 2100, 3100):
            draw.rectangle((40, band_start, 760, band_start + 500), fill=(25, 25, 25))
        buf = BytesIO()
        img.save(buf, format="PNG")
        pages = slice_png_smart(buf.getvalue(), target_height=1500)
        self.assertGreaterEqual(len(pages), 3)
        total_sliced_h = 0
        for page_bytes in pages:
            with Image.open(BytesIO(page_bytes)) as p_img:
                self.assertEqual(p_img.width, 800)
                total_sliced_h += p_img.height
        self.assertEqual(total_sliced_h, 4200)

        # 3. FastAPI /api/lnkscan/scan + /api/lnkscan/export (.md + assets + multi-chapter) via local HTTP server
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        chap2_html = """<!doctype html>
        <html>
          <head><title>Chương 2: Triển khai - TechBlog</title></head>
          <body>
            <article>
              <h1>Chương 2: Triển khai</h1>
              <p>Nội dung chi tiết của chương hai với hơn năm mươi từ để kiểm chứng tính năng nối nhiều chương tự động trong LnkScan.</p>
              <p>Hệ thống tự động gom nội dung chương tiếp theo theo thẻ liên kết rel next và nối thành một tệp Markdown hoàn chỉnh.</p>
            </article>
          </body>
        </html>""".encode("utf-8")
        chap1_bytes = sample_html.encode("utf-8")
        png_bytes = pages[0]

        class _MockHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/chap-1":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(chap1_bytes)
                elif self.path == "/chap-2":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(chap2_html)
                elif self.path == "/img/diagram.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(png_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        base_srv = f"http://127.0.0.1:{srv.server_address[1]}"

        old_cfg = load_lnkscan_config()
        tmp_dir = ROOT / "data" / "_test_lnkscan_api"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            test_cfg = load_lnkscan_config()
            test_cfg.download_dir = str(tmp_dir)
            save_lnkscan_config(test_cfg)

            with TestClient(hub_app.app) as client:
                r_scan = client.post("/api/lnkscan/scan", json={"text": f"{base_srv}/chap-1"})
                self.assertEqual(r_scan.status_code, 200)
                scan_data = r_scan.json()
                self.assertEqual(scan_data["count"], 1)
                item = scan_data["items"][0]
                self.assertIn("article", item["available_types"])
                self.assertIn("image", item["available_types"])
                self.assertIn("video", item["available_types"])

                r_art = client.get(f"/api/lnkscan/article?token={item['token']}")
                self.assertEqual(r_art.status_code, 200)
                self.assertTrue(r_art.json()["has_next_chapter"])

                r_exp = client.post(
                    "/api/lnkscan/export",
                    json={
                        "token": item["token"],
                        "url": item["url"],
                        "target": "article",
                        "formats": ["md"],
                        "download_assets": True,
                        "chapter_count": 2,
                    },
                )
                self.assertEqual(r_exp.status_code, 200)
                task_id = r_exp.json()["task"]["id"]

                deadline = time.monotonic() + 10.0
                final_task = None
                while time.monotonic() < deadline:
                    tasks = client.get("/api/lnkscan/tasks").json()["items"]
                    match = next((t for t in tasks if t["id"] == task_id), None)
                    if match and match["status"] in ("completed", "failed"):
                        final_task = match
                        break
                    time.sleep(0.15)
                self.assertIsNotNone(final_task)
                assert final_task is not None
                self.assertEqual(final_task["status"], "completed", msg=str(final_task))
                work_dir = Path(final_task["output_path"])
                self.assertTrue(work_dir.is_dir(), msg=str(work_dir))
                md_files = list(work_dir.glob("*.md"))
                self.assertEqual(len(md_files), 1)
                md_text = md_files[0].read_text(encoding="utf-8")
                self.assertIn("./assets/img_01_", md_text)
                self.assertIn("Chương 2: Triển khai", md_text)
                self.assertTrue(list((work_dir / "assets").glob("img_01_*.png")))
                client.post("/api/lnkscan/tasks/clear")
        finally:
            srv.shutdown()
            srv.server_close()
            save_lnkscan_config(old_cfg)
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_19_lnkscan_visual_region_and_fb_scoped(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from fastapi.testclient import TestClient

        from modules.facebook.downloader import extract_photo_urls_from_html, extract_scoped_fb_post_data
        from modules.lnkscan.article_extractor import extract_article_from_html
        from modules.lnkscan.config import delete_domain_rule, get_domain_rule
        import hub_app

        # 1. Facebook post-scoped extraction must ignore avatars, comments, and related feed photos
        long_caption = " ".join(["Đây là nội dung đầy đủ của bài viết Facebook"] * 12)
        fb_payload = {
            "require": [
                [
                    "RelayPrefetchedStreamCache",
                    "next",
                    [],
                    {
                        "result": {
                            "data": {
                                "node": {
                                    "comet_sections": {
                                        "content": {
                                            "story": {
                                                "message": {"text": long_caption},
                                                "attachments": [
                                                    {
                                                        "styles": {
                                                            "attachment": {
                                                                "all_subattachments": {
                                                                    "nodes": [
                                                                        {
                                                                            "media": {
                                                                                "viewer_image": {
                                                                                    "uri": "https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-6/post_pic_1.jpg?_nc_cat=101",
                                                                                    "width": 1080,
                                                                                    "height": 1350,
                                                                                }
                                                                            }
                                                                        },
                                                                        {
                                                                            "media": {
                                                                                "viewer_image": {
                                                                                    "uri": "https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-6/post_pic_2.jpg?_nc_cat=102",
                                                                                    "width": 1080,
                                                                                    "height": 1080,
                                                                                }
                                                                            }
                                                                        },
                                                                    ]
                                                                }
                                                            }
                                                        }
                                                    }
                                                ],
                                            }
                                        },
                                        "feedback": {
                                            "comments": [
                                                {
                                                    "attachments": [
                                                        {
                                                            "media": {
                                                                "photo_image": {
                                                                    "uri": "https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-6/comment_noise_99.jpg?_nc_cat=109",
                                                                    "width": 800,
                                                                    "height": 800,
                                                                }
                                                            }
                                                        }
                                                    ]
                                                }
                                            ]
                                        },
                                    },
                                    "actor": {
                                        "profile_picture": {
                                            "uri": "https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-1/avatar_noise.jpg"
                                        }
                                    },
                                    "related_stories": [
                                        {
                                            "attachments": [
                                                {
                                                    "media": {
                                                        "viewer_image": {
                                                            "uri": "https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-6/feed_noise_1.jpg",
                                                            "width": 900,
                                                            "height": 900,
                                                        }
                                                    }
                                                }
                                            ]
                                        }
                                    ],
                                }
                            }
                        }
                    },
                ]
            ]
        }
        fb_html = (
            '<html><head><meta property="og:description" content="Cắt ngắn..."/></head><body>'
            + f'<script type="application/json">{json.dumps(fb_payload)}</script>'
            + '<img src="https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-6/sidebar_noise.jpg" />'
            + "</body></html>"
        )
        scoped = extract_scoped_fb_post_data(fb_html)
        self.assertTrue(scoped["scoped"])
        self.assertEqual(scoped["full_text"], long_caption)
        photos = extract_photo_urls_from_html(fb_html)
        self.assertEqual(len(photos), 2, msg=str(photos))
        self.assertTrue(all("post_pic_" in p for p in photos))

        # 2. Webnovel breadcrumb & nav stripping + visual start_selector downward selection
        novel_html = """<!doctype html>
        <html>
          <head><title>[Dịch] Thế Giới Hoàn Mỹ - Chương 2010</title></head>
          <body>
            <header><h1>VIVU TRUYỆN đọc truyện online</h1></header>
            <div class="wrapper">
              <div class="breadcrumb">ĐỌC TRUYỆN FULL ONLINE &raquo; [Dịch] Thế giới hoàn mỹ &raquo; Chương 2010</div>
              <div class="chapter-nav">
                <a href="/chap-2009">&lt;&lt; Chương trước</a>
                <a href="/chap-2011">Chương tiếp &gt;&gt;</a>
              </div>
              <h2 id="novel-title">[Dịch] Thế Giới Hoàn Mỹ</h2>
              <h3 id="chap-sub">Chương 2010 : Cổ Địa Chung Cực.</h3>
              <div id="chap-body">
                <p>Đó là một luồng sức mạnh kinh người không gì sánh bằng, nó hóa thành ký hiệu trôi theo làn gió đánh thẳng về phía sau bờ đê.</p>
                <p>Năm chương nữa là hoàn thành bộ truyện sau gần chục năm theo dõi cùng bạn đọc yêu thích thể loại huyền huyễn tu tiên dài kỳ.</p>
                <p>Khung cảnh mênh mông của cổ địa mở ra với những bí mật thiên cổ chưa từng có ai khám phá được trong lịch sử.</p>
              </div>
            </div>
          </body>
        </html>"""

        auto_art = extract_article_from_html(novel_html, "https://vivu.example.com/chap-2010")
        self.assertNotIn("ĐỌC TRUYỆN FULL ONLINE", auto_art["markdown"])
        self.assertNotIn("Chương tiếp >>", auto_art["markdown"])
        self.assertIn("Thế Giới Hoàn Mỹ", auto_art["markdown"])

        region_art = extract_article_from_html(
            novel_html,
            "https://vivu.example.com/chap-2010",
            start_selector="#novel-title",
        )
        self.assertTrue(region_art["region_applied"])
        self.assertTrue(region_art["body_markdown"].lstrip("# ").startswith("[Dịch] Thế Giới Hoàn Mỹ"))
        self.assertIn("Đó là một luồng sức mạnh kinh người", region_art["body_markdown"])
        self.assertNotIn("VIVU TRUYỆN", region_art["body_markdown"])

        # 3. API /api/lnkscan/apply-region + domain rule persistence & deletion
        class _H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(novel_html.encode("utf-8"))

            def log_message(self, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        novel_url = f"http://127.0.0.1:{srv.server_address[1]}/chap-2010"
        try:
            with TestClient(hub_app.app) as client:
                r_scan = client.post("/api/lnkscan/scan", json={"text": novel_url})
                self.assertEqual(r_scan.status_code, 200)
                tok = r_scan.json()["items"][0]["token"]

                r_apply = client.post(
                    "/api/lnkscan/apply-region",
                    json={
                        "token": tok,
                        "start_selector": "#novel-title",
                        "save_for_domain": True,
                    },
                )
                self.assertEqual(r_apply.status_code, 200)
                adata = r_apply.json()
                self.assertTrue(adata["region_applied"])
                self.assertTrue(adata["domain_rule_active"])
                self.assertIsNotNone(get_domain_rule("127.0.0.1"))

                r_del = client.delete("/api/lnkscan/domain-rule?host=127.0.0.1")
                self.assertEqual(r_del.status_code, 200)
                self.assertTrue(r_del.json()["removed"])
                self.assertIsNone(get_domain_rule("127.0.0.1"))
        finally:
            delete_domain_rule("127.0.0.1")
            srv.shutdown()
            srv.server_close()

    def test_20_lnkscan_highres_upgrader_and_deep_spa(self) -> None:
        from bs4 import BeautifulSoup
        from modules.lnkscan.article_extractor import _pick_img_url
        from modules.lnkscan.media_utils import upgrade_highres_image_url
        from modules.lnkscan.renderer import _sniff_media_from_json_obj

        # 1. High-Res CDN Upgrader rules + signed URL safety
        self.assertEqual(
            upgrade_highres_image_url("https://pbs.twimg.com/media/Abc123?format=jpg&name=small"),
            "https://pbs.twimg.com/media/Abc123?format=jpg&name=orig",
        )
        self.assertEqual(
            upgrade_highres_image_url("https://blog.example.com/uploads/2026/05/photo-300x200.jpg"),
            "https://blog.example.com/uploads/2026/05/photo.jpg",
        )
        self.assertEqual(
            upgrade_highres_image_url("https://cdn.example.com/pic.png?x-oss-process=image/resize,w_400"),
            "https://cdn.example.com/pic.png",
        )
        self.assertEqual(
            upgrade_highres_image_url("https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Demo.jpg/800px-Demo.jpg"),
            "https://upload.wikimedia.org/wikipedia/commons/a/ab/Demo.jpg",
        )
        signed_fb = "https://scontent.fhan1-1.fna.fbcdn.net/v/t39.30808-6/img.jpg?stp=dst-jpg_s600x600&_nc_ohc=xyz&oe=1234"
        self.assertEqual(upgrade_highres_image_url(signed_fb), signed_fb)
        signed_oss = "https://cdn.example.com/file.jpg?x-oss-process=image/resize,w_400&Signature=abc123&Expires=999999"
        self.assertEqual(upgrade_highres_image_url(signed_oss), signed_oss)

        # 2. _pick_img_url prefers srcset / <picture><source> / wrapping <a href="...jpg"> over low-res src
        soup = BeautifulSoup(
            """
            <div>
              <a href="https://example.com/full-from-anchor.jpg"><img src="https://example.com/thumb-150x150.jpg" /></a>
              <picture>
                <source srcset="https://example.com/pic-400.webp 400w, https://example.com/pic-2400.webp 2400w" />
                <img src="https://example.com/pic-low.webp" />
              </picture>
              <img src="https://example.com/tiny.jpg" srcset="https://example.com/small.jpg 400w, https://example.com/hero.jpg 2048w" />
            </div>
            """,
            "html.parser",
        )
        imgs = soup.find_all("img")
        self.assertEqual(_pick_img_url(imgs[0], "https://example.com/"), "https://example.com/full-from-anchor.jpg")
        self.assertEqual(_pick_img_url(imgs[1], "https://example.com/"), "https://example.com/pic-2400.webp")
        self.assertEqual(_pick_img_url(imgs[2], "https://example.com/"), "https://example.com/hero.jpg")

        # 3. Network JSON sniffer upgrades preview thumbnails to original/web_content_link + captures videos
        photo_map: dict[str, dict[str, object]] = {}
        videos: list[str] = []
        seen_v: set[str] = set()
        api_payload = {
            "files": [
                {
                    "id": "file_001",
                    "mime_type": "image/jpeg",
                    "thumbnail_link": "https://thumb.example.com/p1_thumb.jpg",
                    "web_content_link": "https://cdn.example.com/p1_orig.jpg?width=800",
                },
                {
                    "id": "file_002",
                    "mime_type": "video/mp4",
                    "web_content_link": "https://cdn.example.com/clip.mp4",
                },
            ]
        }
        _sniff_media_from_json_obj(api_payload, photo_map, videos, seen_v)
        self.assertIn("id:file_001", photo_map)
        self.assertEqual(photo_map["id:file_001"]["url"], "https://cdn.example.com/p1_orig.jpg")
        self.assertEqual(photo_map["id:file_001"]["fallback"], "https://thumb.example.com/p1_thumb.jpg")
        self.assertEqual(videos, ["https://cdn.example.com/clip.mp4"])

        # 4. Tier 3 Lightbox drill-down: skips 42x42 navbar logo, steps ArrowRight through 3 full-res images
        import asyncio
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from io import BytesIO
        import threading
        from modules.lnkscan.renderer import deep_scan_page

        b_sm, b_lg = BytesIO(), BytesIO()
        Image.new("RGB", (120, 120), (150, 100, 80)).save(b_sm, format="PNG")
        Image.new("RGB", (600, 450), (40, 140, 220)).save(b_lg, format="PNG")
        png_sm, png_lg = b_sm.getvalue(), b_lg.getvalue()

        lb_html = """<!doctype html>
        <html>
          <head><title>Lightbox Gallery QA</title></head>
          <body style="margin:0;padding:16px;">
            <header><img src="/logo.png" style="width:42px;height:42px;" alt="Brand" /></header>
            <div style="display:flex;gap:12px;">
              <div onclick="openLb(0)"><img src="/thumb_1.png" style="width:160px;height:160px;" /></div>
              <div onclick="openLb(1)"><img src="/thumb_2.png" style="width:160px;height:160px;" /></div>
              <div onclick="openLb(2)"><img src="/thumb_3.png" style="width:160px;height:160px;" /></div>
            </div>
            <div id="lb" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.8);">
              <img id="lb-img" style="width:600px;height:450px;" />
            </div>
            <script>
              const fulls = ['/full_1.png', '/full_2.png', '/full_3.png'];
              let idx = -1;
              function openLb(i) {
                idx = i;
                document.getElementById('lb').style.display = 'block';
                document.getElementById('lb-img').src = fulls[idx];
              }
              window.addEventListener('keydown', (e) => {
                if (e.key === 'ArrowRight' && idx >= 0 && idx + 1 < fulls.length) openLb(idx + 1);
              });
            </script>
          </body>
        </html>""".encode("utf-8")

        class _LbH(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/gallery":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(lb_html)
                elif self.path.startswith("/full_"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(png_lg)
                elif self.path.endswith(".png"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(png_sm)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _LbH)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            res = asyncio.run(deep_scan_page(f"http://127.0.0.1:{srv.server_address[1]}/gallery", drill_down=True, max_images=20))
            urls = [p["url"] for p in res["photos"]]
            self.assertEqual(len(urls), 3, msg=str(urls))
            self.assertTrue(all("/full_" in u for u in urls), msg=str(urls))
            self.assertFalse(any("/logo.png" in u or "/thumb_" in u for u in urls), msg=str(urls))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_21_lnkscan_auth_profile_lifecycle_and_cookies(self) -> None:
        import asyncio
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from io import BytesIO
        import shutil
        import threading
        from fastapi.testclient import TestClient

        from modules.lnkscan.media_utils import list_chromium_browsers
        from modules.lnkscan.profile_manager import LnkScanProfileManager, get_auth_profile_dir
        from modules.lnkscan.renderer import deep_scan_page
        import hub_app

        # 0. Multi-browser discovery & distinct isolated profile paths
        browsers = list_chromium_browsers()
        self.assertGreaterEqual(len(browsers), 1)
        self.assertNotEqual(get_auth_profile_dir("chrome"), get_auth_profile_dir("edge"))

        # 1. Isolated LnkScanProfileManager lock + persistence protection + cleanup
        tmp_prof = ROOT / "data" / "_test_lnkscan_profile"
        shutil.rmtree(tmp_prof, ignore_errors=True)
        try:
            mgr = LnkScanProfileManager(profile_dir=tmp_prof)
            self.assertFalse(mgr.has_profile())

            async def _exercise_lock() -> None:
                async with mgr.acquire_for_headless() as (pdir, _bexe):
                    (pdir / "Default").mkdir(parents=True, exist_ok=True)
                    (pdir / "Default" / "Preferences").write_text("{}", encoding="utf-8")
                    with self.assertRaises(RuntimeError):
                        mgr.clear_profile()

            asyncio.run(_exercise_lock())
            self.assertTrue(mgr.has_profile())
            st = mgr.clear_profile()
            self.assertFalse(st["has_profile"])
            self.assertFalse(tmp_prof.exists())
        finally:
            shutil.rmtree(tmp_prof, ignore_errors=True)

        # 2. Session cookies harvested by deep_scan_page forward cleanly through /api/lnkscan/media proxy
        b_hd = BytesIO()
        Image.new("RGB", (800, 600), (30, 120, 200)).save(b_hd, format="PNG")
        hd_png = b_hd.getvalue()

        auth_spa_html = """<!doctype html>
        <html>
          <head><title>Auth Gated SPA Gallery</title></head>
          <body>
            <div id="app"></div>
            <script>
              document.cookie = "auth_tok=ok123; path=/";
              document.getElementById('app').innerHTML = '<img src="/hd_1.png" style="width:400px;height:300px;" />';
            </script>
          </body>
        </html>""".encode("utf-8")

        class _AuthH(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/spa":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Set-Cookie", "auth_tok=ok123; Path=/")
                    self.end_headers()
                    self.wfile.write(auth_spa_html)
                elif self.path == "/hd_1.png":
                    cookie_hdr = self.headers.get("Cookie") or ""
                    if "auth_tok=ok123" not in cookie_hdr:
                        self.send_response(403)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(hd_png)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _AuthH)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        spa_url = f"http://127.0.0.1:{srv.server_address[1]}/spa"
        try:
            deep_res = asyncio.run(deep_scan_page(spa_url, max_images=10))
            ck_names = {c["name"]: c["value"] for c in deep_res.get("session_cookies") or []}
            self.assertEqual(ck_names.get("auth_tok"), "ok123")

            with TestClient(hub_app.app) as client:
                r_st = client.get("/api/lnkscan/auth-profile")
                self.assertEqual(r_st.status_code, 200)
                st_data = r_st.json()
                for key in (
                    "configured_browser",
                    "selected_browser",
                    "selected_browser_name",
                    "has_profile",
                    "login_open",
                    "size_mb",
                    "path",
                    "browser_available",
                    "available_browsers",
                ):
                    self.assertIn(key, st_data)

                r_scan = client.post("/api/lnkscan/scan", json={"text": spa_url})
                self.assertEqual(r_scan.status_code, 200)
                item = r_scan.json()["items"][0]
                self.assertGreaterEqual(item["photo_count"], 1)

                r_media = client.get(item["photo_proxy_urls"][0])
                self.assertEqual(r_media.status_code, 200)
                with Image.open(BytesIO(r_media.content)) as im:
                    self.assertEqual(im.size, (800, 600))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_22_lnkscan_fullres_resolver_and_mime_sniff(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from io import BytesIO
        import shutil
        import threading
        from fastapi.testclient import TestClient

        from modules.lnkscan.config import load_lnkscan_config, save_lnkscan_config
        from modules.lnkscan.media_utils import sniff_image_mime_and_ext
        from modules.lnkscan.scanner import lnkscan_service
        import hub_app

        # 1. Magic-byte MIME & extension sniffing overrides generic octet-stream
        b_png, b_jpg, b_webp = BytesIO(), BytesIO(), BytesIO()
        Image.new("RGB", (2000, 1200), (20, 90, 180)).save(b_png, format="PNG")
        Image.new("RGB", (120, 120), (180, 90, 20)).save(b_jpg, format="JPEG")
        Image.new("RGB", (64, 64), (30, 160, 80)).save(b_webp, format="WEBP")
        png_bytes = b_png.getvalue()
        jpg_bytes = b_jpg.getvalue()
        webp_bytes = b_webp.getvalue()

        self.assertEqual(
            sniff_image_mime_and_ext(png_bytes, "application/octet-stream", "sample.jpg"),
            ("image/png", ".png"),
        )
        self.assertEqual(
            sniff_image_mime_and_ext(jpg_bytes, "application/octet-stream", ""),
            ("image/jpeg", ".jpg"),
        )
        self.assertEqual(
            sniff_image_mime_and_ext(webp_bytes, "application/octet-stream", ""),
            ("image/webp", ".webp"),
        )

        # 2. Local mock for /drive/v1/share/file_info -> 2000x1200 PNG vs 120x120 JPEG thumb
        counters = {"file_info_calls": 0}

        class _MockPikPakHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
                if self.path.startswith("/drive/v1/share/file_info"):
                    auth = self.headers.get("Authorization") or ""
                    if auth != "Bearer test-tok":
                        self.send_response(401)
                        self.end_headers()
                        return
                    counters["file_info_calls"] += 1
                    payload = json.dumps(
                        {
                            "share_status": "OK",
                            "file_info": {
                                "id": "f_001",
                                "name": "ArtScene_4K.png",
                                "mime_type": "image/png",
                                "web_content_link": f"{base_url}/download/orig_4k.bin",
                            },
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path == "/download/orig_4k.bin":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()
                    self.wfile.write(png_bytes)
                elif self.path == "/thumb.jpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.end_headers()
                    self.wfile.write(jpg_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockPikPakHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        mock_base = f"http://127.0.0.1:{srv.server_address[1]}"
        thumb_u = f"{mock_base}/thumb.jpg"

        old_cfg = load_lnkscan_config()
        tmp_dir = ROOT / "data" / "_test_lnkscan_resolver"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            test_cfg = load_lnkscan_config()
            test_cfg.download_dir = str(tmp_dir)
            save_lnkscan_config(test_cfg)

            tok = lnkscan_service.register_token(
                {
                    "kind": "web",
                    "url": "https://mypikpak.com/s/testshare",
                    "host": "mypikpak.com",
                    "thumb_url": thumb_u,
                    "photo_urls": [thumb_u],
                    "photo_fallbacks": [thumb_u],
                    "photo_thumbs": [thumb_u],
                    "photo_names": ["ArtScene_4K.png"],
                    "photo_file_ids": ["f_001"],
                    "pikpak_ctx": {
                        "provider": "pikpak",
                        "share_id": "testshare",
                        "pass_code_token": "tok+1/2=",
                        "api_base": mock_base,
                        "headers": {"Authorization": "Bearer test-tok"},
                        "logged_in": True,
                    },
                    "resolved_full_urls": {},
                    "has_video": False,
                    "article": None,
                }
            )

            with TestClient(hub_app.app) as client:
                # Thumbnail proxy returns 120x120 JPEG without calling file_info
                r_thumb = client.get(f"/api/lnkscan/media?token={tok}&kind=photo&idx=0&size=thumb")
                self.assertEqual(r_thumb.status_code, 200)
                self.assertEqual(r_thumb.headers.get("content-type"), "image/jpeg")
                with Image.open(BytesIO(r_thumb.content)) as im_t:
                    self.assertEqual(im_t.size, (120, 120))
                self.assertEqual(counters["file_info_calls"], 0)

                # Full-res proxy resolves via file_info once (cached on 2nd call) and returns 2000x1200 PNG
                r_full_1 = client.get(f"/api/lnkscan/media?token={tok}&kind=photo&idx=0&size=full")
                self.assertEqual(r_full_1.status_code, 200)
                self.assertEqual(r_full_1.headers.get("content-type"), "image/png")
                with Image.open(BytesIO(r_full_1.content)) as im_f1:
                    self.assertEqual(im_f1.size, (2000, 1200))
                self.assertEqual(counters["file_info_calls"], 1)

                r_full_2 = client.get(f"/api/lnkscan/media?token={tok}&kind=photo&idx=0&size=full")
                self.assertEqual(r_full_2.status_code, 200)
                self.assertEqual(counters["file_info_calls"], 1)

                # Batch image exporter saves 2000x1200 file as 001_ArtScene_4K.png
                r_exp = client.post(
                    "/api/lnkscan/export",
                    json={
                        "token": tok,
                        "url": "https://mypikpak.com/s/testshare",
                        "target": "images",
                        "photo_indices": [0],
                    },
                )
                self.assertEqual(r_exp.status_code, 200)
                task_id = r_exp.json()["task"]["id"]

                deadline = time.monotonic() + 10.0
                final_task = None
                while time.monotonic() < deadline:
                    tasks = client.get("/api/lnkscan/tasks").json()["items"]
                    match = next((t for t in tasks if t["id"] == task_id), None)
                    if match and match["status"] in ("completed", "failed"):
                        final_task = match
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(final_task)
                assert final_task is not None
                self.assertEqual(final_task["status"], "completed", msg=str(final_task))
                out_files = [Path(p) for p in (final_task.get("files") or [])]
                self.assertEqual(len(out_files), 1)
                self.assertEqual(out_files[0].name, "001_ArtScene_4K.png")
                with Image.open(out_files[0]) as im_saved:
                    self.assertEqual(im_saved.size, (2000, 1200))
                client.post("/api/lnkscan/tasks/clear")
        finally:
            save_lnkscan_config(old_cfg)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            srv.shutdown()
            srv.server_close()

    def test_23_lnkscan_image_quality_downscale_upscale_and_format(self) -> None:
        from dataclasses import asdict
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from io import BytesIO
        import shutil
        import threading
        from fastapi.testclient import TestClient

        from modules.lnkscan.config import load_lnkscan_config, save_lnkscan_config
        from modules.lnkscan.media_utils import process_image_bytes
        from modules.lnkscan.scanner import lnkscan_service
        import hub_app

        # 1. process_image_bytes fast-path, downscale (1080p / 720p), upscale (2x / 4k), and transcode (webp / jpg)
        b_big, b_sm, b_fhd, b_rgba = BytesIO(), BytesIO(), BytesIO(), BytesIO()
        Image.new("RGB", (3000, 2000), (60, 120, 180)).save(b_big, format="PNG")
        Image.new("RGB", (400, 300), (200, 80, 60)).save(b_sm, format="PNG")
        Image.new("RGB", (1920, 1080), (40, 180, 100)).save(b_fhd, format="PNG")
        Image.new("RGBA", (640, 360), (20, 140, 220, 180)).save(b_rgba, format="PNG")

        big_png = b_big.getvalue()
        sm_png = b_sm.getvalue()
        fhd_png = b_fhd.getvalue()
        rgba_png = b_rgba.getvalue()

        raw_orig, ext_orig = process_image_bytes(big_png, image_quality="original", image_format="original")
        self.assertEqual(raw_orig, big_png)
        self.assertEqual(ext_orig, ".png")

        b_1080, ext_1080 = process_image_bytes(big_png, image_quality="1080p", image_format="original")
        self.assertEqual(ext_1080, ".png")
        with Image.open(BytesIO(b_1080)) as im_1080:
            self.assertEqual(im_1080.size, (1920, 1280))

        b_720, _ = process_image_bytes(big_png, image_quality="720p", image_format="original")
        with Image.open(BytesIO(b_720)) as im_720:
            self.assertEqual(im_720.size, (1280, 853))

        b_up2, _ = process_image_bytes(sm_png, image_quality="upscale_2x", image_format="original")
        with Image.open(BytesIO(b_up2)) as im_up2:
            self.assertEqual(im_up2.size, (800, 600))

        b_up4k_rgba, ext_webp = process_image_bytes(rgba_png, image_quality="upscale_4k", image_format="webp")
        self.assertEqual(ext_webp, ".webp")
        with Image.open(BytesIO(b_up4k_rgba)) as im_4k_r:
            self.assertEqual(im_4k_r.size, (2560, 1440))

        b_up4k_fhd, ext_jpg = process_image_bytes(fhd_png, image_quality="upscale_4k", image_format="jpg")
        self.assertEqual(ext_jpg, ".jpg")
        with Image.open(BytesIO(b_up4k_fhd)) as im_4k_f:
            self.assertEqual(im_4k_f.size, (3840, 2160))

        # RGBA -> JPG composites cleanly without error
        b_jpg, ext_j2 = process_image_bytes(rgba_png, image_quality="original", image_format="jpg")
        self.assertEqual(ext_j2, ".jpg")
        with Image.open(BytesIO(b_jpg)) as im_j:
            self.assertEqual(im_j.mode, "RGB")

        # 2. Settings persistence + /api/lnkscan/media live resolution & cache + /api/lnkscan/export
        img_hits = {"count": 0}

        class _ImgH(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/big.png":
                    img_hits["count"] += 1
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(big_png)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ImgH)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        img_u = f"http://127.0.0.1:{srv.server_address[1]}/big.png"

        old_cfg = load_lnkscan_config()
        tmp_dir = ROOT / "data" / "_test_lnkscan_img_proc"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            with TestClient(hub_app.app) as client:
                cfg_payload = asdict(old_cfg)
                cfg_payload["download_dir"] = str(tmp_dir)
                cfg_payload["image_quality"] = "1080p"
                cfg_payload["image_format"] = "webp"
                r_set = client.put("/api/lnkscan/settings", json=cfg_payload)
                self.assertEqual(r_set.status_code, 200)
                s_data = r_set.json()
                self.assertEqual(s_data["image_quality"], "1080p")
                self.assertEqual(s_data["image_format"], "webp")

                tok = lnkscan_service.register_token(
                    {
                        "kind": "web",
                        "url": "https://example.com/gallery",
                        "host": "example.com",
                        "thumb_url": img_u,
                        "photo_urls": [img_u],
                        "photo_fallbacks": [img_u],
                        "photo_thumbs": [img_u],
                        "photo_names": ["PhotoBig.png"],
                        "has_video": False,
                        "article": None,
                    }
                )

                # Live preview resolution + LRU raw cache reuse (1 upstream hit total)
                r_m_orig = client.get(f"/api/lnkscan/media?token={tok}&kind=photo&idx=0&size=full&quality=original")
                self.assertEqual(r_m_orig.status_code, 200)
                with Image.open(BytesIO(r_m_orig.content)) as im_mo:
                    self.assertEqual(im_mo.size, (3000, 2000))
                self.assertEqual(img_hits["count"], 1)

                r_m_1080 = client.get(f"/api/lnkscan/media?token={tok}&kind=photo&idx=0&size=full&quality=1080p")
                self.assertEqual(r_m_1080.status_code, 200)
                with Image.open(BytesIO(r_m_1080.content)) as im_m1:
                    self.assertEqual(im_m1.size, (1920, 1280))
                self.assertEqual(img_hits["count"], 1)

                r_m_720 = client.get(f"/api/lnkscan/media?token={tok}&kind=photo&idx=0&size=full&quality=720p&fmt=webp")
                self.assertEqual(r_m_720.status_code, 200)
                self.assertEqual(r_m_720.headers.get("content-type"), "image/webp")
                with Image.open(BytesIO(r_m_720.content)) as im_m7:
                    self.assertEqual(im_m7.size, (1280, 853))
                self.assertEqual(img_hits["count"], 1)

                # Export also reuses raw cache cleanly (hits still 1)
                r_exp = client.post(
                    "/api/lnkscan/export",
                    json={
                        "token": tok,
                        "url": "https://example.com/gallery",
                        "target": "images",
                        "photo_indices": [0],
                        "image_quality": "720p",
                        "image_format": "webp",
                    },
                )
                self.assertEqual(r_exp.status_code, 200)
                task_id = r_exp.json()["task"]["id"]

                deadline = time.monotonic() + 10.0
                final_task = None
                while time.monotonic() < deadline:
                    tasks = client.get("/api/lnkscan/tasks").json()["items"]
                    match = next((t for t in tasks if t["id"] == task_id), None)
                    if match and match["status"] in ("completed", "failed"):
                        final_task = match
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(final_task)
                assert final_task is not None
                self.assertEqual(final_task["status"], "completed", msg=str(final_task))
                out_files = [Path(p) for p in (final_task.get("files") or [])]
                self.assertEqual(len(out_files), 1)
                self.assertEqual(out_files[0].name, "001_PhotoBig.webp")
                with Image.open(out_files[0]) as im_out:
                    self.assertEqual(im_out.size, (1280, 853))
                self.assertEqual(img_hits["count"], 1)
                self.assertIsNotNone(lnkscan_service.get_cached_raw_photo(tok, 0))
                lnkscan_service.clear_media_cache()
                self.assertIsNone(lnkscan_service.get_cached_raw_photo(tok, 0))
                client.post("/api/lnkscan/tasks/clear")
        finally:
            save_lnkscan_config(old_cfg)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            srv.shutdown()
            srv.server_close()

    def test_24_omnimusic_single_video_local_folder_and_queue_manifest(self) -> None:
        import asyncio
        import re
        import shutil
        import tempfile
        from modules.bot.manager import _parse_bot_ui_manifest

        # 1. _parse_bot_ui_manifest preserves supports_queue flag
        manifest_ok = _parse_bot_ui_manifest(
            '[OMNIHUB_BOT_UI] {"name":"OmniMusic","view_url":"http://127.0.0.1:18790/view","supports_queue":true}'
        )
        self.assertIsNotNone(manifest_ok)
        assert manifest_ok is not None
        self.assertTrue(manifest_ok.get("supports_queue"))

        omni_bot_dir = Path(r"D:\Anothers\Bot\OmniMusic_Bot")
        sys.path.insert(0, str(omni_bot_dir))
        tmp_dir = Path(tempfile.mkdtemp(prefix="omnimusic_local_"))
        try:
            import engine as music_engine

            # 2. _prepare_media_url strips Mix/Radio/Playlist query params on single-video URLs by default
            u_clean, exp1 = music_engine._prepare_media_url(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&start_radio=1&index=3",
                allow_playlist=False,
            )
            self.assertFalse(exp1)
            self.assertEqual(u_clean, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

            u_short, exp2 = music_engine._prepare_media_url(
                "https://youtu.be/dQw4w9WgXcQ?list=PL12345&t=12",
                allow_playlist=False,
            )
            self.assertFalse(exp2)
            self.assertEqual(u_short, "https://youtu.be/dQw4w9WgXcQ?t=12")

            u_pl, exp3 = music_engine._prepare_media_url(
                "https://www.youtube.com/playlist?list=PL1234567890",
                allow_playlist=False,
            )
            self.assertTrue(exp3)
            self.assertIn("list=PL1234567890", u_pl)

            u_rd_pl, exp4 = music_engine._prepare_media_url(
                "https://www.youtube.com/playlist?list=RDMM12345",
                allow_playlist=False,
            )
            self.assertFalse(exp4)

            u_forced, exp5 = music_engine._prepare_media_url(
                "https://www.youtube.com/watch?v=abc&list=PL123",
                allow_playlist=True,
            )
            self.assertTrue(exp5)
            self.assertIn("list=PL123", u_forced)

            # 3. _try_local_media_tracks handles mixed audio/video folders + natural sort + recursive -r
            (tmp_dir / "10.mp3").write_bytes(b"ID3")
            (tmp_dir / "2.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
            (tmp_dir / "1.flac").write_bytes(b"fLaC")
            (tmp_dir / "notes.txt").write_text("ignore me", encoding="utf-8")
            sub = tmp_dir / "sub"
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "3.mkv").write_bytes(b"\x1a\x45\xdf\xa3")

            res_flat = music_engine._try_local_media_tracks(f'"{tmp_dir}"')
            self.assertIsNotNone(res_flat)
            assert res_flat is not None
            tracks_flat, meta_flat = res_flat
            self.assertEqual(meta_flat["source"], "folder")
            self.assertEqual([t["title"] for t in tracks_flat], ["1", "2", "10"])
            self.assertEqual([t["audio_badge"] for t in tracks_flat], ["FLAC", "MP4", "MP3"])
            self.assertTrue(tracks_flat[0]["is_audio_only_file"])
            self.assertFalse(tracks_flat[1]["is_audio_only_file"])
            self.assertTrue(tracks_flat[2]["is_audio_only_file"])

            res_rec = music_engine._try_local_media_tracks(f'"{tmp_dir}" -r')
            self.assertIsNotNone(res_rec)
            assert res_rec is not None
            tracks_rec, meta_rec = res_rec
            self.assertTrue(meta_rec["recursive"])
            self.assertEqual(len(tracks_rec), 4)
            self.assertIn("3", [t["title"] for t in tracks_rec])

            with self.assertRaises(ValueError):
                music_engine._try_local_media_tracks(r"C:\definitely_missing_omnimusic_xyz_999")

            # 4. MusicEngine /play folder enqueues cleanly & /playlist triggers allow_playlist path
            eng = music_engine.MusicEngine()

            async def _exercise_local() -> None:
                r_dir = await eng.handle_chat(f'/play "{tmp_dir}"')
                self.assertTrue(r_dir["ok"])
                self.assertEqual(len(r_dir["state"]["queue"]), 3)
                self.assertEqual(r_dir["state"]["current_track"]["title"], "1")
                r_bad = await eng.handle_chat(r"/play C:\definitely_missing_omnimusic_xyz_999")
                self.assertIn("Không phát được", r_bad["reply"])

            asyncio.run(_exercise_local())
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if str(omni_bot_dir) in sys.path:
                sys.path.remove(str(omni_bot_dir))

        # 5. Live OmniMusic_Bot --port 0 manifest includes supports_queue: True
        kwargs: dict[str, object] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(
            [VENV_PYTHON, str(omni_bot_dir / "bot.py"), "--port", "0"],
            cwd=str(omni_bot_dir),
            **kwargs,  # type: ignore[arg-type]
        )
        try:
            manifest = None
            deadline = time.monotonic() + 10.0
            assert proc.stdout is not None
            while time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                m = re.search(r"\[OMNIHUB_BOT_UI\]\s+(\{.+\})", line)
                if m:
                    manifest = json.loads(m.group(1))
                    break
            self.assertIsNotNone(manifest)
            assert manifest is not None
            self.assertTrue(manifest.get("supports_queue"))
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()

    def test_25_omnimusic_yt_auth_cookies_and_error_reporting(self) -> None:
        import asyncio
        import shutil
        import tempfile
        from unittest import mock

        omni_bot_dir = Path(r"D:\Anothers\Bot\OmniMusic_Bot")
        sys.path.insert(0, str(omni_bot_dir))
        tmp_dir = Path(tempfile.mkdtemp(prefix="omnimusic_ytauth_"))
        try:
            import yt_auth
            import engine as music_engine

            old_cfg_path = yt_auth.YT_AUTH_CONFIG
            old_def_ck = yt_auth.DEFAULT_COOKIES_FILE
            old_eng_ck = music_engine.DEFAULT_COOKIES_FILE
            yt_auth.YT_AUTH_CONFIG = tmp_dir / "yt_auth.json"
            yt_auth.DEFAULT_COOKIES_FILE = tmp_dir / "cookies.txt"
            music_engine.DEFAULT_COOKIES_FILE = yt_auth.DEFAULT_COOKIES_FILE
            try:
                # 1. write_netscape_cookies filters non-YouTube domains & count_netscape_cookies counts accurately
                sample_cookies = [
                    {"domain": ".youtube.com", "path": "/", "secure": True, "expires": 1999999999, "name": "SID", "value": "abc"},
                    {"domain": ".google.com", "path": "/", "secure": True, "expires": 1999999999, "name": "SAPISID", "value": "xyz"},
                    {"domain": ".example.com", "path": "/", "secure": False, "expires": 1999999999, "name": "IGNORE", "value": "123"},
                ]
                ck_path = tmp_dir / "custom_cookies.txt"
                written = yt_auth.write_netscape_cookies(sample_cookies, ck_path)
                self.assertEqual(written, 2)
                self.assertEqual(yt_auth.count_netscape_cookies(ck_path), 2)

                # 2. apply_yt_auth_opts works across file / browser / off modes
                yt_auth.save_yt_auth({"mode": "file", "cookie_file": str(ck_path)})
                opts_file = yt_auth.apply_yt_auth_opts({})
                self.assertEqual(opts_file.get("cookiefile"), str(ck_path))

                yt_auth.save_yt_auth({"mode": "browser", "browser": "edge"})
                opts_browser = yt_auth.apply_yt_auth_opts({})
                self.assertEqual(opts_browser.get("cookiesfrombrowser"), ("edge",))

                yt_auth.clear_yt_auth(delete_default_file=True)
                opts_off = yt_auth.apply_yt_auth_opts({})
                self.assertNotIn("cookiefile", opts_off)
                self.assertNotIn("cookiesfrombrowser", opts_off)

                # 3. format_yt_dlp_error gives actionable Vietnamese diagnostics
                err_bot = yt_auth.format_yt_dlp_error(
                    RuntimeError("ERROR: [youtube] rEFltLHHtPM: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies")
                )
                self.assertIn("/login", err_bot)
                self.assertIn("cookies", err_bot.lower())

                err_dpapi = yt_auth.format_yt_dlp_error(RuntimeError("ERROR: Could not copy Chrome cookie database"))
                self.assertIn("/login", err_dpapi)

                # 4. MusicEngine /cookies commands & snapshot()["yt_auth"]
                eng = music_engine.MusicEngine()

                async def _exercise_auth_cmds() -> None:
                    r_set = await eng.handle_chat(f'/cookies "{ck_path}"')
                    self.assertTrue(r_set["ok"])
                    self.assertTrue(r_set["state"]["yt_auth"]["configured"])
                    self.assertEqual(r_set["state"]["yt_auth"]["source"], "file")
                    self.assertEqual(r_set["state"]["yt_auth"]["cookie_count"], 2)

                    r_br = await eng.handle_chat("/cookies browser edge")
                    self.assertEqual(r_br["state"]["yt_auth"]["source"], "browser")
                    self.assertEqual(r_br["state"]["yt_auth"]["browser"], "edge")

                    r_off = await eng.handle_chat("/cookies off")
                    self.assertFalse(r_off["state"]["yt_auth"]["configured"])

                asyncio.run(_exercise_auth_cmds())

                # 5. _extract_yt_sync propagates auth failure instead of masking with "Không tìm thấy bài nhạc phù hợp"
                class _FakeYdl:
                    def __init__(self, opts: dict[str, object]) -> None:
                        self.opts = opts

                    def __enter__(self) -> "_FakeYdl":
                        return self

                    def __exit__(self, *args: object) -> bool:
                        return False

                    def extract_info(self, url: str, download: bool = False) -> None:
                        raise RuntimeError("ERROR: [youtube] rEFltLHHtPM: Sign in to confirm you're not a bot.")

                with mock.patch("yt_dlp.YoutubeDL", _FakeYdl):
                    with self.assertRaises(RuntimeError) as ctx:
                        music_engine._extract_yt_sync("https://www.youtube.com/watch?v=rEFltLHHtPM")
                    self.assertIn("/login", str(ctx.exception))

                # 6. Fresh login profile creation & old profile cleanup per /login
                self.assertIn("accounts.google.com/ServiceLogin", yt_auth.YOUTUBE_LOGIN_URL)
                self.assertIn("youtube", yt_auth.YOUTUBE_LOGIN_URL)
                p1 = yt_auth.create_fresh_login_profile_dir("chrome", base_dir=tmp_dir)
                p2 = yt_auth.create_fresh_login_profile_dir("chrome", base_dir=tmp_dir)
                self.assertNotEqual(p1, p2)
                self.assertTrue(p1.is_dir())
                self.assertTrue(p2.is_dir())
                removed = yt_auth.cleanup_old_login_profiles(keep=p2, base_dir=tmp_dir)
                self.assertGreaterEqual(removed, 1)
                self.assertFalse(p1.exists())
                self.assertTrue(p2.is_dir())

                # 7. _pick_formats & select_http_video_variant support DASH HTTPS 4K/2K/1080p/720p when HLS is absent
                dash_info = {
                    "id": "vid123",
                    "title": "HD Music Mix",
                    "duration": 240,
                    "formats": [
                        {"format_id": "313", "protocol": "https", "ext": "webm", "width": 3840, "height": 2160, "vcodec": "vp9", "acodec": "none", "tbr": 15000, "url": "https://cdn.example/2160.webm"},
                        {"format_id": "271", "protocol": "https", "ext": "webm", "width": 2560, "height": 1440, "vcodec": "vp9", "acodec": "none", "tbr": 8000, "url": "https://cdn.example/1440.webm"},
                        {"format_id": "137", "protocol": "https", "ext": "mp4", "width": 1920, "height": 1080, "vcodec": "avc1.640028", "acodec": "none", "tbr": 3100, "url": "https://cdn.example/1080.mp4"},
                        {"format_id": "399", "protocol": "https", "ext": "mp4", "width": 1920, "height": 1080, "vcodec": "av01.0.08M.08", "acodec": "none", "tbr": 2100, "url": "https://cdn.example/1080_av1.mp4"},
                        {"format_id": "136", "protocol": "https", "ext": "mp4", "width": 1280, "height": 720, "vcodec": "avc1.4D401F", "acodec": "none", "tbr": 1100, "url": "https://cdn.example/720.mp4"},
                        {"format_id": "18", "protocol": "https", "ext": "mp4", "width": 640, "height": 360, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "tbr": 700, "url": "https://cdn.example/360_muxed.mp4"},
                        {"format_id": "251", "protocol": "https", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 160, "url": "https://cdn.example/audio.webm"},
                    ],
                }
                picked = music_engine._pick_formats(dash_info)
                self.assertEqual(picked["available_qualities"], ["2160", "1440", "1080", "720", "360"])
                self.assertEqual(picked["audio_badge"], "OPUS")
                self.assertEqual(music_engine.select_http_video_variant(picked, "auto")["height"], 1080)
                self.assertIn("avc1", music_engine.select_http_video_variant(picked, "auto")["vcodec"])
                self.assertEqual(music_engine.select_http_video_variant(picked, "2160")["height"], 2160)
                self.assertEqual(music_engine.select_http_video_variant(picked, "720")["height"], 720)
                self.assertIn("360_muxed", picked["video_url"])
            finally:
                yt_auth.YT_AUTH_CONFIG = old_cfg_path
                yt_auth.DEFAULT_COOKIES_FILE = old_def_ck
                music_engine.DEFAULT_COOKIES_FILE = old_eng_ck
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if str(omni_bot_dir) in sys.path:
                sys.path.remove(str(omni_bot_dir))

    def test_26_readonly_install_dir_fallback(self) -> None:
        import tempfile
        from unittest import mock
        import core.paths as core_paths

        with tempfile.TemporaryDirectory(prefix="omnihub_paths_test_") as td:
            base = Path(td)
            fake_root = base / "Program Files" / "OmniHub"
            fake_localappdata = base / "LocalAppData"
            explicit_dir = base / "ExplicitData"

            # 1. Explicit OMNIHUB_DATA_DIR always wins
            with mock.patch.dict(os.environ, {"OMNIHUB_DATA_DIR": str(explicit_dir)}, clear=False):
                self.assertEqual(core_paths._resolve_data_dir(fake_root), explicit_dir.resolve())

            # 2. Writable portable ./data is preferred when no env override
            clean_env = {k: v for k, v in os.environ.items() if k != "OMNIHUB_DATA_DIR"}
            clean_env["LOCALAPPDATA"] = str(fake_localappdata)
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(core_paths._resolve_data_dir(fake_root), (fake_root / "data").resolve())

            # 3. Read-only Program Files (WinError 5) falls back cleanly to %LOCALAPPDATA%\OmniHub\data
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch.object(core_paths, "_is_dir_writable", return_value=False),
            ):
                resolved = core_paths._resolve_data_dir(fake_root)
                self.assertEqual(resolved, (fake_localappdata / "OmniHub" / "data").resolve())

            # 4. ensure_base_dirs ignores PermissionError on optional BIN_DIR / MODELS_DIR
            writable_data = base / "UserData"

            class _ReadOnlyPath:
                def mkdir(self, *args: object, **kwargs: object) -> None:
                    raise PermissionError(13, "Access is denied")

            with (
                mock.patch.object(core_paths, "DATA_DIR", writable_data),
                mock.patch.object(core_paths, "TG_DATA_DIR", writable_data / "telegram"),
                mock.patch.object(core_paths, "LUMI_DATA_DIR", writable_data / "lumiscan"),
                mock.patch.object(core_paths, "WEBVIEW_STORAGE_DIR", writable_data / "webview"),
                mock.patch.object(core_paths, "BIN_DIR", _ReadOnlyPath()),
                mock.patch.object(core_paths, "MODELS_DIR", _ReadOnlyPath()),
            ):
                core_paths.ensure_base_dirs()
                self.assertTrue((writable_data / "telegram").is_dir())
                self.assertTrue((writable_data / "lumiscan").is_dir())
                self.assertTrue((writable_data / "webview").is_dir())

    def test_27_uninstaller_script_cleanup_and_safety(self) -> None:
        import tempfile

        uninst = ROOT / "packaging" / "uninstall.ps1"
        bat = ROOT / "packaging" / "Uninstall_OmniHub.bat"
        self.assertTrue(uninst.is_file())
        self.assertTrue(bat.is_file())

        with tempfile.TemporaryDirectory(prefix="omnihub_uninst_test_") as td:
            base = Path(td)

            # 1. Safety guard: refuses to delete folder without OmniHub.exe
            unsafe_dir = base / "random_folder"
            unsafe_dir.mkdir()
            (unsafe_dir / "keep.txt").write_text("safe", encoding="utf-8")
            r_guard = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(uninst),
                    "-Mode", "Full",
                    "-InstallDir", str(unsafe_dir),
                    "-LocalAppDataDir", str(base / "appdata_guard"),
                    "-SkipProcessKill", "-SkipRegistry", "-NoSelfDelete", "-NoPause",
                ],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r_guard.returncode, 2)
            self.assertTrue((unsafe_dir / "keep.txt").is_file())

            # 2. KeepData mode: backs up portable data/ to LocalAppDataDir and removes app files
            install_keep = base / "app_keep"
            (install_keep / "data").mkdir(parents=True)
            (install_keep / "OmniHub.exe").write_bytes(b"fake-exe")
            (install_keep / "data" / "hub_config.json").write_text('{"ok":true}', encoding="utf-8")
            appdata_keep = base / "appdata_keep"
            r_keep = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(uninst),
                    "-Mode", "KeepData",
                    "-InstallDir", str(install_keep),
                    "-LocalAppDataDir", str(appdata_keep),
                    "-SkipProcessKill", "-SkipRegistry", "-NoSelfDelete", "-NoPause",
                ],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r_keep.returncode, 0, r_keep.stdout + r_keep.stderr)
            self.assertFalse((install_keep / "OmniHub.exe").exists())
            self.assertTrue((appdata_keep / "data" / "hub_config.json").is_file())

            # 3. Full mode: removes both app files and LocalAppDataDir
            install_full = base / "app_full"
            (install_full / "data").mkdir(parents=True)
            (install_full / "OmniHub.exe").write_bytes(b"fake-exe")
            appdata_full = base / "appdata_full"
            (appdata_full / "data").mkdir(parents=True)
            (appdata_full / "data" / "omnihub.log").write_text("log", encoding="utf-8")
            r_full = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(uninst),
                    "-Mode", "Full",
                    "-InstallDir", str(install_full),
                    "-LocalAppDataDir", str(appdata_full),
                    "-SkipProcessKill", "-SkipRegistry", "-NoSelfDelete", "-NoPause",
                ],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(r_full.returncode, 0, r_full.stdout + r_full.stderr)
            self.assertFalse((install_full / "OmniHub.exe").exists())
            self.assertFalse(appdata_full.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
