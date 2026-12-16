"""Lightweight ephemeral screen-region capture tool for LumiScan."""

from __future__ import annotations

import ctypes
import json
import os
import tempfile
import time
import tkinter as tk
from pathlib import Path
from PIL import ImageEnhance, ImageGrab, ImageTk


def _cleanup_old_snips(max_age_sec: float = 3600.0) -> None:
    """Remove stale temporary snip screenshots older than max_age_sec to avoid %TEMP% clutter."""
    tmp_dir = Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_sec
    try:
        for p in tmp_dir.glob("omnihub_snip_*.png"):
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_virtual_screen_bounds(root: tk.Tk) -> tuple[int, int, int, int]:
    if os.name == "nt":
        user32 = ctypes.windll.user32
        left = int(user32.GetSystemMetrics(76))   # SM_XVIRTUALSCREEN
        top = int(user32.GetSystemMetrics(77))    # SM_YVIRTUALSCREEN
        width = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        height = int(user32.GetSystemMetrics(79)) # SM_CYVIRTUALSCREEN
        if width > 0 and height > 0:
            return left, top, width, height
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


def main() -> int:
    _enable_dpi_awareness()

    try:
        full_img = ImageGrab.grab(all_screens=True)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"Không chụp được màn hình: {exc}"}))
        return 1

    dimmed = ImageEnhance.Brightness(full_img).enhance(0.45)

    root = tk.Tk()
    left, top, width, height = _get_virtual_screen_bounds(root)
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.geometry(f"{width}x{height}+{left}+{top}")
    root.configure(cursor="crosshair")

    canvas = tk.Canvas(root, width=width, height=height, highlightthickness=0, bd=0)
    canvas.pack(fill="both", expand=True)

    bg_tk = ImageTk.PhotoImage(dimmed)
    canvas.create_image(0, 0, anchor="nw", image=bg_tk)

    hint_bg = canvas.create_rectangle(width // 2 - 220, 18, width // 2 + 220, 52, fill="#0f172a", outline="#38bdf8", width=1)
    hint_txt = canvas.create_text(
        width // 2,
        35,
        text="Kéo chuột để chọn vùng lịch học • Nhấn Esc để hủy",
        fill="#f8fafc",
        font=("Segoe UI", 10, "bold"),
    )

    sel = {"x0": 0, "y0": 0, "x1": 0, "y1": 0, "rect": None, "crop_id": None, "crop_tk": None, "done": False}
    result = {"ok": False, "cancelled": True}

    def on_press(event: tk.Event) -> None:
        sel["x0"] = event.x
        sel["y0"] = event.y
        sel["x1"] = event.x
        sel["y1"] = event.y
        if sel["rect"]:
            canvas.delete(sel["rect"])
        sel["rect"] = canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="#38bdf8", width=2
        )
        canvas.lift(hint_bg)
        canvas.lift(hint_txt)

    def on_drag(event: tk.Event) -> None:
        sel["x1"] = event.x
        sel["y1"] = event.y
        x0, x1 = sorted((sel["x0"], sel["x1"]))
        y0, y1 = sorted((sel["y0"], sel["y1"]))
        if sel["rect"]:
            canvas.coords(sel["rect"], x0, y0, x1, y1)
        if (x1 - x0) >= 6 and (y1 - y0) >= 6:
            crop = full_img.crop((x0, y0, x1, y1))
            sel["crop_tk"] = ImageTk.PhotoImage(crop)
            if sel["crop_id"]:
                canvas.delete(sel["crop_id"])
            sel["crop_id"] = canvas.create_image(x0, y0, anchor="nw", image=sel["crop_tk"])
            canvas.lift(sel["rect"])

    def on_release(event: tk.Event) -> None:
        x0, x1 = sorted((sel["x0"], event.x))
        y0, y1 = sorted((sel["y0"], event.y))
        if (x1 - x0) < 10 or (y1 - y0) < 10:
            return
        cropped = full_img.crop((x0, y0, x1, y1))
        _cleanup_old_snips()
        fd, out_path = tempfile.mkstemp(prefix="omnihub_snip_", suffix=".png")
        os.close(fd)
        cropped.save(out_path, format="PNG")
        result.clear()
        result.update({"ok": True, "path": out_path})
        sel["done"] = True
        root.quit()

    def on_cancel(_event: tk.Event | None = None) -> None:
        result.clear()
        result.update({"ok": False, "cancelled": True})
        root.quit()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    root.bind("<Escape>", on_cancel)
    root.bind("<Button-3>", on_cancel)

    root.focus_force()
    root.mainloop()
    try:
        root.destroy()
    except Exception:
        pass

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
