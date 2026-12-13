"""FFprobe inspection and FFmpeg H.264/AAC MP4 conversion with shared resource governance."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from core.paths import find_ffmpeg as _core_find_ffmpeg
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job

ConversionMode = Literal["compatible", "remux", "transcode"]

_COMPATIBLE_PIX_FMTS = {"yuv420p", "yuvj420p"}
_COMPATIBLE_AUDIO_CODECS = {None, "", "aac", "mp3"}
_COMPATIBLE_H264_PROFILES = {"", "baseline", "constrained baseline", "main", "high"}
_H264_LEVEL_LIMITS = [
    (10, 99, 1_485),
    (11, 396, 3_000),
    (12, 396, 6_000),
    (13, 396, 11_880),
    (21, 792, 19_800),
    (22, 1_620, 20_250),
    (30, 1_620, 40_500),
    (31, 3_600, 108_000),
    (32, 5_120, 216_000),
    (40, 8_192, 245_760),
    (42, 8_704, 522_240),
    (50, 22_080, 589_824),
    (51, 36_864, 983_040),
    (52, 36_864, 2_073_600),
]


def find_ffmpeg() -> str | None:
    return _core_find_ffmpeg()


def find_ffprobe() -> str | None:
    path = shutil.which("ffprobe")
    if path:
        return path
    ffmpeg_path = find_ffmpeg()
    if ffmpeg_path:
        sibling = Path(ffmpeg_path).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if sibling.exists():
            return str(sibling)
    return None


def is_ffmpeg_available() -> bool:
    return find_ffmpeg() is not None


@dataclass(frozen=True)
class ProbeInfo:
    video_codec: str | None
    pix_fmt: str | None
    audio_codec: str | None
    duration: float | None
    format_name: str | None
    profile: str | None = None
    level: int | None = None
    codec_tag: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None


def _parse_fps(rate_str: str | None) -> float | None:
    if not rate_str or "/" not in rate_str:
        return None
    num_s, den_s = rate_str.split("/", 1)
    try:
        num = float(num_s)
        den = float(den_s)
    except ValueError:
        return None
    if den <= 0 or num <= 0:
        return None
    return num / den


def required_h264_level(width: int | None, height: int | None, fps: float | None) -> int:
    if not width or not height or width <= 0 or height <= 0:
        return 40
    fs = math.ceil(width / 16) * math.ceil(height / 16)
    eff_fps = fps if (fps and 0 < fps <= 240.0) else 30.0
    mbps = fs * eff_fps
    for lvl, max_fs, max_mbps in _H264_LEVEL_LIMITS:
        if fs <= max_fs and mbps <= max_mbps:
            return lvl
    return 52


def format_h264_level(level: int) -> str:
    return f"{level // 10}.{level % 10}"


def needs_h264_level_patch(probe: ProbeInfo) -> int | None:
    if probe.video_codec != "h264":
        return None
    if probe.level is None or probe.level <= 0:
        return None
    req = required_h264_level(probe.width, probe.height, probe.fps)
    if probe.level < req or probe.level > 52:
        return req
    return None


def _subprocess_kwargs() -> dict[str, int]:
    if SUBPROCESS_FLAGS:
        return {"creationflags": SUBPROCESS_FLAGS}
    return {}


async def probe_video(path: Path) -> ProbeInfo | None:
    ffprobe_bin = find_ffprobe()
    if not ffprobe_bin or not path.exists():
        return None

    proc = await asyncio.create_subprocess_exec(
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **_subprocess_kwargs(),
    )
    assign_pid_to_job(proc.pid)
    stdout_bytes, _ = await proc.communicate()
    if proc.returncode != 0 or not stdout_bytes:
        return None

    try:
        data = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None

    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    video_codec = (v_stream.get("codec_name") or "").lower() or None if v_stream else None
    pix_fmt = (v_stream.get("pix_fmt") or "").lower() or None if v_stream else None
    audio_codec = (a_stream.get("codec_name") or "").lower() or None if a_stream else None

    profile = (v_stream.get("profile") or "").lower() or None if v_stream else None
    codec_tag = (v_stream.get("codec_tag_string") or "").lower() or None if v_stream else None
    raw_level = v_stream.get("level") if v_stream else None
    level = int(raw_level) if isinstance(raw_level, (int, float)) and int(raw_level) > 0 else None
    raw_w = v_stream.get("width") if v_stream else None
    raw_h = v_stream.get("height") if v_stream else None
    width = int(raw_w) if isinstance(raw_w, (int, float)) and int(raw_w) > 0 else None
    height = int(raw_h) if isinstance(raw_h, (int, float)) and int(raw_h) > 0 else None
    fps = (
        _parse_fps(v_stream.get("avg_frame_rate")) or _parse_fps(v_stream.get("r_frame_rate"))
        if v_stream
        else None
    )

    duration: float | None = None
    for raw_dur in (
        v_stream.get("duration") if v_stream else None,
        fmt.get("duration"),
    ):
        if raw_dur is not None:
            try:
                val = float(raw_dur)
                if val > 0:
                    duration = val
                    break
            except (TypeError, ValueError):
                pass

    return ProbeInfo(
        video_codec=video_codec,
        pix_fmt=pix_fmt,
        audio_codec=audio_codec,
        duration=duration,
        format_name=(fmt.get("format_name") or "").lower() or None,
        profile=profile,
        level=level,
        codec_tag=codec_tag,
        width=width,
        height=height,
        fps=fps,
    )


def classify_compatibility(path: Path, probe: ProbeInfo | None) -> ConversionMode:
    if probe is None:
        return "transcode"

    profile_ok = (probe.profile or "").lower() in _COMPATIBLE_H264_PROFILES
    if probe.video_codec == "h264" and probe.pix_fmt in _COMPATIBLE_PIX_FMTS and profile_ok:
        level_fix = needs_h264_level_patch(probe)
        tag_bad = bool(probe.codec_tag) and probe.codec_tag.lower() != "avc1"
        if (
            path.suffix.lower() == ".mp4"
            and probe.audio_codec in _COMPATIBLE_AUDIO_CODECS
            and level_fix is None
            and not tag_bad
        ):
            return "compatible"
        return "remux"

    return "transcode"


def build_ffmpeg_command(
    ffmpeg_bin: str,
    src: Path,
    dst: Path,
    mode: Literal["remux", "transcode"],
    audio_codec: str | None,
    target_level: int | None = None,
) -> list[str]:
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
    ]

    if mode == "remux":
        cmd.extend(["-c:v", "copy", "-tag:v", "avc1"])
        if target_level is not None:
            cmd.extend(["-bsf:v", f"h264_metadata=level={format_h264_level(target_level)}"])
        if audio_codec in {"aac", "mp3"}:
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.extend(
            [
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-tag:v",
                "avc1",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
        )

    cmd.extend(["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(dst)])
    return cmd


async def convert_to_h264_mp4(
    src: Path,
    dst: Path,
    on_progress: Callable[[float], None] | None = None,
) -> ConversionMode:
    ffmpeg_bin = find_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError("Không tìm thấy FFmpeg trên máy.")

    probe = await probe_video(src)
    check_path = dst if src.suffix.lower() == ".part" else src
    mode = classify_compatibility(check_path, probe)

    if mode == "compatible":
        if src.resolve() != dst.resolve():
            os.replace(src, dst)
        if on_progress:
            on_progress(100.0)
        return "compatible"

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_name(f"{dst.stem}.converting.{uuid.uuid4().hex[:6]}.mp4")
    audio_codec = probe.audio_codec if probe else None
    duration = probe.duration if probe else None
    target_level = needs_h264_level_patch(probe) if (probe and mode == "remux") else None
    cmd = build_ffmpeg_command(ffmpeg_bin, src, tmp_dst, mode, audio_codec, target_level=target_level)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **_subprocess_kwargs(),
    )
    assign_pid_to_job(proc.pid)

    try:
        assert proc.stdout is not None
        assert proc.stderr is not None

        async def _read_progress() -> None:
            while True:
                line_bytes = await proc.stdout.readline()  # type: ignore[union-attr]
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not on_progress or not duration or duration <= 0:
                    continue
                if line.startswith("out_time_us="):
                    try:
                        us = int(line.split("=", 1)[1])
                        pct = min(99.5, max(0.0, (us / 1_000_000.0 / duration) * 100.0))
                        on_progress(pct)
                    except ValueError:
                        pass
                elif line.startswith("out_time_ms="):
                    try:
                        ms = int(line.split("=", 1)[1])
                        pct = min(99.5, max(0.0, (ms / 1_000_000.0 / duration) * 100.0))
                        on_progress(pct)
                    except ValueError:
                        pass

        _, stderr_bytes = await asyncio.gather(_read_progress(), proc.stderr.read())
        returncode = await proc.wait()

        if returncode != 0 or not tmp_dst.exists() or tmp_dst.stat().st_size == 0:
            err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg lỗi ({returncode}): {err_msg or 'không rõ nguyên nhân'}")

        os.replace(tmp_dst, dst)
        if on_progress:
            on_progress(100.0)
        return mode
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if tmp_dst.exists():
            try:
                tmp_dst.unlink()
            except OSError:
                pass
        raise
    except Exception:
        if tmp_dst.exists():
            try:
                tmp_dst.unlink()
            except OSError:
                pass
        raise
