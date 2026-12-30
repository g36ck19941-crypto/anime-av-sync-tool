#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地动画音画同步检查与修复工具 (A/V Sync Checker & Fixer)

功能：
  1. 批量/单文件扫描 MP4 / MKV / MOV 等视频，检测音画不同步问题：
     - 音视频起始时间偏移 (start_time / 首包 PTS 差异)
     - 音视频时长漂移与帧率错配 (如 Video2X 常见的 23.976fps ↔ 24.000fps 渐进式不同步)
     - 容器帧率与平均帧率不一致 (潜在 VFR / 元数据异常)
     - 可选深度检测 (--deep)：抽样检查包时间戳跳变、非单调 DTS 与 VFR 抖动
  2. 多种无损优先的修复方案（默认不覆盖原文件，输出 *_fixed.<ext>）：
     - auto         : 根据诊断结果自动选择最佳无损修复方案
     - remux        : 无损重封装并规范时间戳
     - offset       : 无损平移音频/视频固定延迟 (支持正负秒数)
     - scale-video  : 无损缩放视频 PTS/DTS 匹配音频时长 (专治 Video2X 渐进漂移，不重编码)
     - stretch-audio: 保持视频不动，使用 atempo 拉伸/压缩音频匹配视频时长
     - ref          : 以原始未超分视频为参考，校准视频时长并无损复用原片音轨/字幕/章节
  3. 修复完成后自动复检输出文件，对比修复前后的同步状态。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm", ".ts", ".flv"}

# 诊断阈值
START_WARN_SEC = 0.040      # 40ms: 人耳/人眼开始可察觉的音画偏移
START_ERROR_SEC = 0.120     # 120ms: 明显起始偏移
DUR_WARN_SEC = 0.300        # 300ms: 轻微时长差异（部分压制片尾静默可能达到 0.15~0.3s）
DUR_ERROR_SEC = 0.800       # 800ms: 明显时长不一致/渐进漂移
RATIO_WARN_DIFF = 0.0005    # 0.05% 速度差（24分钟 ≈ 0.72秒）
FPS_VFR_WARN_DIFF = 0.005   # r_fps 与 avg_fps 偏差 > 0.5% 提示 VFR/元数据异常

# 常见标准帧率漂移比
KNOWN_DRIFT_RATIOS: List[Tuple[Fraction, str]] = [
    (Fraction(1001, 1000), "24.000 → 23.976 fps (NTSC 1001/1000，Video2X 常见渐进漂移)"),
    (Fraction(1000, 1001), "23.976 → 24.000 fps (NTSC 1000/1001)"),
    (Fraction(25025, 24000), "25.000 → 23.976 fps (PAL ↔ NTSC)"),
    (Fraction(24000, 25025), "23.976 → 25.000 fps (NTSC ↔ PAL)"),
]


# ---------------------------------------------------------------------------
# 终端颜色支持
# ---------------------------------------------------------------------------
def _enable_windows_ansi() -> bool:
    if os.name != "nt":
        return sys.stdout.isatty()
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            return True
    except Exception:
        pass
    return False


USE_COLOR = _enable_windows_ansi()


def ctext(text: str, code: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def c_ok(t: str) -> str:
    return ctext(t, "92")


def c_warn(t: str) -> str:
    return ctext(t, "93")


def c_err(t: str) -> str:
    return ctext(t, "91")


def c_info(t: str) -> str:
    return ctext(t, "96")


def c_dim(t: str) -> str:
    return ctext(t, "90")


def c_bold(t: str) -> str:
    return ctext(t, "1")


# ---------------------------------------------------------------------------
# 工具查找与解析辅助
# ---------------------------------------------------------------------------
def find_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"未在 PATH 中找到 `{name}`，请先安装 FFmpeg 并将其加入系统环境变量。")
    return path


def parse_fraction(val: Optional[str]) -> Optional[Fraction]:
    if not val or val in ("0/0", "N/A"):
        return None
    try:
        if "/" in val:
            num, den = val.split("/", 1)
            d = int(den)
            if d == 0:
                return None
            return Fraction(int(num), d)
        return Fraction(val).limit_denominator(100000)
    except Exception:
        return None


def parse_float(val: Any) -> Optional[float]:
    if val is None or val == "N/A" or val == "":
        return None
    try:
        v = float(val)
        return None if math.isnan(v) or math.isinf(v) else v
    except Exception:
        return None


def parse_hms_duration(val: Optional[str]) -> Optional[float]:
    """解析 MKV 标签里的 DURATION，例如 '00:41:10.427000000'。"""
    if not val:
        return None
    m = re.match(r"^\s*(\d+):(\d+):(\d+(?:\.\d+)?)\s*$", val)
    if not m:
        return parse_float(val)
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600.0 + mi * 60.0 + s


def fmt_sec(sec: Optional[float], signed: bool = False) -> str:
    if sec is None:
        return "N/A"
    sign = "+" if (signed and sec >= 0) else ""
    return f"{sign}{sec:.3f}s"


def fmt_ms(sec: Optional[float], signed: bool = True) -> str:
    if sec is None:
        return "N/A"
    ms = sec * 1000.0
    sign = "+" if (signed and ms >= 0) else ""
    return f"{sign}{ms:.1f}ms"


def fmt_hms(sec: Optional[float]) -> str:
    if sec is None:
        return "N/A"
    neg = sec < 0
    sec = abs(sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60.0
    prefix = "-" if neg else ""
    return f"{prefix}{h:02d}:{m:02d}:{s:06.3f}"


def fmt_fps(frac: Optional[Fraction]) -> str:
    if frac is None:
        return "N/A"
    f = float(frac)
    if frac.denominator == 1:
        return f"{frac.numerator}"
    return f"{f:.3f} ({frac.numerator}/{frac.denominator})"


def extract_stream_duration(stream: Dict[str, Any], fmt_dur: Optional[float]) -> Tuple[Optional[float], str]:
    """
    提取流时长，返回 (duration_sec, source_label)。
    MP4 通常在 stream['duration']；MKV 通常在 stream['tags']['DURATION']。
    """
    d = parse_float(stream.get("duration"))
    if d is not None and d > 0:
        return d, "stream"
    tags = stream.get("tags") or {}
    for k, v in tags.items():
        if k.upper() == "DURATION" or k.upper().startswith("DURATION-"):
            td = parse_hms_duration(str(v))
            if td is not None and td > 0:
                return td, "tag"
    # 尝试用 nb_frames / avg_frame_rate 估算视频时长
    if stream.get("codec_type") == "video":
        nb = parse_float(stream.get("nb_frames"))
        avg = parse_fraction(stream.get("avg_frame_rate"))
        if nb and nb > 0 and avg and avg > 0:
            return nb / float(avg), "frames"
    return fmt_dur, "format"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class StreamInfo:
    index: int
    codec_type: str
    codec_name: str
    language: str
    start_time: Optional[float]
    first_pts: Optional[float]
    duration: Optional[float]
    duration_source: str
    r_fps: Optional[Fraction] = None
    avg_fps: Optional[Fraction] = None
    nb_frames: Optional[int] = None
    sample_rate: Optional[int] = None
    channels: Optional[int] = None
    bit_rate: Optional[int] = None
    is_default: bool = False


@dataclasses.dataclass
class DeepCheckResult:
    checked_packets: int = 0
    non_monotonic_dts: int = 0
    large_gaps: List[Tuple[float, float]] = dataclasses.field(default_factory=list)
    is_vfr_detected: bool = False
    fps_min: Optional[float] = None
    fps_max: Optional[float] = None


@dataclasses.dataclass
class FileDiagnosis:
    path: Path
    format_name: str
    format_duration: Optional[float]
    video: Optional[StreamInfo]
    audios: List[StreamInfo]
    subtitle_count: int
    attachment_count: int
    data_count: int
    start_diff: Optional[float]         # primary_audio_start - video_start
    dur_diff: Optional[float]           # primary_audio_dur - video_dur
    dur_ratio: Optional[float]          # primary_audio_dur / video_dur
    matched_drift_hint: Optional[str]
    status: str                         # "OK" | "WARN" | "DESYNC" | "ERROR"
    issues: List[str]
    recommendation: str
    suggested_mode: str                 # "none" | "remux" | "offset" | "scale-video"
    deep: Optional[DeepCheckResult] = None
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# FFprobe 检查逻辑
# ---------------------------------------------------------------------------
def run_ffprobe_json(ffprobe: str, args: List[str]) -> Dict[str, Any]:
    cmd = [ffprobe, "-v", "error", "-print_format", "json"] + args
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"ffprobe 退出码 {proc.returncode}")
    return json.loads(proc.stdout)


def probe_first_pts(ffprobe: str, path: Path, stream_spec: str) -> Optional[float]:
    """读取流的前几个包，取最小有效 pts_time（能识别 B 帧重排后的真实起始 PTS）。"""
    try:
        data = run_ffprobe_json(
            ffprobe,
            [
                "-select_streams", stream_spec,
                "-show_packets",
                "-show_entries", "packet=pts_time,dts_time",
                "-read_intervals", "%+#12",
                str(path),
            ],
        )
        pts_list: List[float] = []
        for pkt in data.get("packets", []):
            p = parse_float(pkt.get("pts_time"))
            if p is not None:
                pts_list.append(p)
        return min(pts_list) if pts_list else None
    except Exception:
        return None


def probe_tail_end_pts(ffprobe: str, path: Path, stream_spec: str, fmt_dur: Optional[float]) -> Tuple[Optional[float], bool]:
    """
    当 MKV 等容器缺失流级别 DURATION 标签时，从片尾抽样读取数据包以获取真实末尾时间戳。
    返回 (end_pts_sec, truncated_flag)。
    """
    start_seek = max(0.0, (fmt_dur - 15.0)) if (fmt_dur and fmt_dur > 20.0) else 0.0
    cmd = [
        ffprobe, "-v", "warning", "-print_format", "json",
        "-select_streams", stream_spec,
        "-show_packets",
        "-show_entries", "packet=pts_time,duration_time",
        "-read_intervals", f"{start_seek:.1f}%",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        truncated = "ended prematurely" in proc.stderr.lower() or "truncated" in proc.stderr.lower()
        if not proc.stdout.strip():
            return None, truncated
        data = json.loads(proc.stdout)
        ends: List[float] = []
        for pkt in data.get("packets", []):
            p = parse_float(pkt.get("pts_time"))
            if p is not None:
                d = parse_float(pkt.get("duration_time")) or 0.0
                ends.append(p + d)
        return (max(ends) if ends else None), truncated
    except Exception:
        return None, False


def deep_check_video(ffprobe: str, path: Path, duration: Optional[float]) -> DeepCheckResult:
    """
    在片头、片中、片尾抽样读取视频包，检查：
    - 非单调 DTS
    - 时间戳异常跳变 (> 0.5s)
    - 帧间隔抖动 (VFR 检测)
    """
    res = DeepCheckResult()
    intervals = ["0%+#120"]
    if duration and duration > 40:
        intervals.append(f"{duration * 0.5:.1f}%+#120")
        intervals.append(f"{max(0.0, duration - 15.0):.1f}%+#120")

    all_deltas: List[float] = []
    for iv in intervals:
        try:
            data = run_ffprobe_json(
                ffprobe,
                [
                    "-select_streams", "v:0",
                    "-show_packets",
                    "-show_entries", "packet=pts_time,dts_time,duration_time",
                    "-read_intervals", iv,
                    str(path),
                ],
            )
        except Exception:
            continue

        packets = data.get("packets", [])
        res.checked_packets += len(packets)

        prev_dts: Optional[float] = None
        pts_vals: List[float] = []
        for pkt in packets:
            dts = parse_float(pkt.get("dts_time"))
            pts = parse_float(pkt.get("pts_time"))
            if dts is not None:
                if prev_dts is not None and dts < prev_dts - 1e-6:
                    res.non_monotonic_dts += 1
                prev_dts = dts
            if pts is not None:
                pts_vals.append(pts)

        pts_vals.sort()
        for a, b in zip(pts_vals, pts_vals[1:]):
            dt = b - a
            if dt > 0.5:
                res.large_gaps.append((a, dt))
            elif 0.001 < dt < 0.25:
                all_deltas.append(dt)

    if len(all_deltas) >= 20:
        med = statistics.median(all_deltas)
        # 剔除极少数 1% 离群值后观察帧间隔离散度
        sorted_d = sorted(all_deltas)
        p05 = sorted_d[int(len(sorted_d) * 0.05)]
        p95 = sorted_d[int(len(sorted_d) * 0.95)]
        if p05 > 0 and p95 > 0:
            res.fps_max = 1.0 / p05
            res.fps_min = 1.0 / p95
        # 若 5%~95% 分位帧间隔相对中位数差异超过 12%（排除 1ms MKV 量化误差），判定存在 VFR
        if med > 0 and (p95 - p05) / med > 0.12 and (p95 - p05) > 0.004:
            res.is_vfr_detected = True

    return res


def match_known_drift(ratio: float) -> Optional[str]:
    for frac, label in KNOWN_DRIFT_RATIOS:
        if abs(ratio - float(frac)) < 0.00025:
            return label
    return None


def analyze_file(ffprobe: str, path: Path, deep: bool = False) -> FileDiagnosis:
    try:
        info = run_ffprobe_json(ffprobe, ["-show_format", "-show_streams", str(path)])
    except Exception as exc:
        return FileDiagnosis(
            path=path,
            format_name="unknown",
            format_duration=None,
            video=None,
            audios=[],
            subtitle_count=0,
            attachment_count=0,
            data_count=0,
            start_diff=None,
            dur_diff=None,
            dur_ratio=None,
            matched_drift_hint=None,
            status="ERROR",
            issues=[f"无法读取文件元数据：{exc}"],
            recommendation="检查文件是否损坏或被占用",
            suggested_mode="none",
            error=str(exc),
        )

    fmt = info.get("format") or {}
    fmt_name = fmt.get("format_name", "unknown")
    fmt_dur = parse_float(fmt.get("duration"))
    streams = info.get("streams") or []

    video: Optional[StreamInfo] = None
    audios: List[StreamInfo] = []
    subtitle_count = 0
    attachment_count = 0
    data_count = 0

    for st in streams:
        ctype = st.get("codec_type", "")
        disp = st.get("disposition") or {}
        if ctype == "video":
            # 忽略封面图 (attached_pic)
            if disp.get("attached_pic"):
                attachment_count += 1
                continue
            if video is None:
                dur, src = extract_stream_duration(st, fmt_dur)
                tags = st.get("tags") or {}
                nb_raw = parse_float(st.get("nb_frames"))
                video = StreamInfo(
                    index=int(st["index"]),
                    codec_type="video",
                    codec_name=st.get("codec_name", "?"),
                    language=tags.get("language", "und"),
                    start_time=parse_float(st.get("start_time")),
                    first_pts=probe_first_pts(ffprobe, path, "v:0"),
                    duration=dur,
                    duration_source=src,
                    r_fps=parse_fraction(st.get("r_frame_rate")),
                    avg_fps=parse_fraction(st.get("avg_frame_rate")),
                    nb_frames=int(nb_raw) if nb_raw else None,
                    bit_rate=int(st["bit_rate"]) if parse_float(st.get("bit_rate")) else None,
                    is_default=bool(disp.get("default")),
                )
        elif ctype == "audio":
            dur, src = extract_stream_duration(st, fmt_dur)
            tags = st.get("tags") or {}
            a_idx = len(audios)
            audios.append(
                StreamInfo(
                    index=int(st["index"]),
                    codec_type="audio",
                    codec_name=st.get("codec_name", "?"),
                    language=tags.get("language", "und"),
                    start_time=parse_float(st.get("start_time")),
                    first_pts=probe_first_pts(ffprobe, path, f"a:{a_idx}") if a_idx == 0 else None,
                    duration=dur,
                    duration_source=src,
                    sample_rate=int(st["sample_rate"]) if parse_float(st.get("sample_rate")) else None,
                    channels=int(st["channels"]) if parse_float(st.get("channels")) else None,
                    bit_rate=int(st["bit_rate"]) if parse_float(st.get("bit_rate")) else None,
                    is_default=bool(disp.get("default")),
                )
            )
        elif ctype == "subtitle":
            subtitle_count += 1
        elif ctype == "attachment":
            attachment_count += 1
        elif ctype == "data":
            data_count += 1

    issues: List[str] = []
    status = "OK"
    suggested_mode = "none"

    if video is None:
        return FileDiagnosis(
            path=path,
            format_name=fmt_name,
            format_duration=fmt_dur,
            video=None,
            audios=audios,
            subtitle_count=subtitle_count,
            attachment_count=attachment_count,
            data_count=data_count,
            start_diff=None,
            dur_diff=None,
            dur_ratio=None,
            matched_drift_hint=None,
            status="ERROR",
            issues=["未检测到视频流"],
            recommendation="无可用视频轨道",
            suggested_mode="none",
        )

    if not audios:
        return FileDiagnosis(
            path=path,
            format_name=fmt_name,
            format_duration=fmt_dur,
            video=video,
            audios=[],
            subtitle_count=subtitle_count,
            attachment_count=attachment_count,
            data_count=data_count,
            start_diff=None,
            dur_diff=None,
            dur_ratio=None,
            matched_drift_hint=None,
            status="WARN",
            issues=["未检测到音频流（纯视频文件）"],
            recommendation="如需合并音轨，请使用参考原片模式 (--mode ref --ref <原片>)",
            suggested_mode="none",
        )

    primary_audio_idx = next((i for i, a in enumerate(audios) if a.is_default), 0)
    primary_audio = audios[primary_audio_idx]
    if primary_audio.first_pts is None:
        primary_audio.first_pts = probe_first_pts(ffprobe, path, f"a:{primary_audio_idx}")

    # 若容器缺少流级时长标签（MKV 常见于未写完或部分重封装文件），用尾包实测真实结束时间
    truncated_detected = False
    if video.duration_source == "format":
        v_end, v_trunc = probe_tail_end_pts(ffprobe, path, "v:0", fmt_dur)
        truncated_detected = truncated_detected or v_trunc
        if v_end is not None and v_end > 0:
            v_s = video.first_pts if video.first_pts is not None else (video.start_time or 0.0)
            video.duration = max(0.0, v_end - v_s)
            video.duration_source = "tail_pkt"
    if primary_audio.duration_source == "format":
        a_end, a_trunc = probe_tail_end_pts(ffprobe, path, f"a:{primary_audio_idx}", fmt_dur)
        truncated_detected = truncated_detected or a_trunc
        if a_end is not None and a_end > 0:
            a_s = primary_audio.first_pts if primary_audio.first_pts is not None else (primary_audio.start_time or 0.0)
            primary_audio.duration = max(0.0, a_end - a_s)
            primary_audio.duration_source = "tail_pkt"

    if truncated_detected or (
        fmt_dur and video.duration and video.duration_source == "tail_pkt" and (fmt_dur - video.duration) > 5.0
    ):
        issues.append(
            f"文件疑似截断/未完整写入：实际末尾 {fmt_hms(video.duration)}，远小于容器声明时长 {fmt_hms(fmt_dur)}"
        )
        status = "ERROR"

    # 1. 起始时间偏移检查（优先使用实测首包 PTS，其次使用流 start_time）
    v_start = video.first_pts if video.first_pts is not None else (video.start_time or 0.0)
    a_start = primary_audio.first_pts if primary_audio.first_pts is not None else (primary_audio.start_time or 0.0)
    start_diff = a_start - v_start

    # 检查容器头 start_time 与首包 PTS 是否不一致
    if video.start_time is not None and video.first_pts is not None:
        if abs(video.start_time - video.first_pts) > 0.10:
            issues.append(
                f"视频流头 start_time ({video.start_time:.3f}s) 与首帧 PTS ({video.first_pts:.3f}s) 不一致（可能含异常 Edit List）"
            )
            status = "WARN"

    if abs(start_diff) >= START_ERROR_SEC:
        direction = "音频滞后于画面" if start_diff > 0 else "音频超前于画面"
        issues.append(f"明显起始偏移：{direction} {abs(start_diff) * 1000:.1f}ms (音频 {a_start:.3f}s vs 视频 {v_start:.3f}s)")
        status = "DESYNC"
        suggested_mode = "offset"
    elif abs(start_diff) >= START_WARN_SEC:
        direction = "音频略滞后" if start_diff > 0 else "音频略超前"
        issues.append(f"轻微起始偏移：{direction} {abs(start_diff) * 1000:.1f}ms")
        if status == "OK":
            status = "WARN"
            suggested_mode = "offset"

    # 2. 时长漂移 / 帧率错配检查
    dur_diff: Optional[float] = None
    dur_ratio: Optional[float] = None
    matched_drift_hint: Optional[str] = None

    if video.duration and primary_audio.duration and video.duration > 1.0:
        dur_diff = primary_audio.duration - video.duration
        dur_ratio = primary_audio.duration / video.duration
        matched_drift_hint = match_known_drift(dur_ratio)

        # 如果仅仅是起始偏移引起的总长度差，先扣除 start_diff 看真实内容时长差
        effective_dur_diff = dur_diff
        rel_diff = abs(dur_ratio - 1.0)

        if matched_drift_hint and abs(dur_diff) >= DUR_WARN_SEC:
            issues.append(
                f"检测到典型帧率比例漂移：{matched_drift_hint}，"
                f"音频比视频{'长' if dur_diff > 0 else '短'} {abs(dur_diff):.3f}s (比例 {dur_ratio:.6f})"
            )
            status = "DESYNC"
            suggested_mode = "scale-video"
        elif abs(effective_dur_diff) >= DUR_ERROR_SEC:
            issues.append(
                f"明显音视频时长不一致：音频 {primary_audio.duration:.3f}s vs 视频 {video.duration:.3f}s "
                f"(差值 {fmt_sec(dur_diff, True)}，比例 {dur_ratio:.6f})"
            )
            status = "DESYNC"
            if 0.90 <= dur_ratio <= 1.10:
                suggested_mode = "scale-video"
        elif abs(effective_dur_diff) >= DUR_WARN_SEC and rel_diff >= RATIO_WARN_DIFF:
            issues.append(
                f"轻微时长差异：差值 {fmt_sec(dur_diff, True)} (比例 {dur_ratio:.6f}，可能是片尾静默或轻微漂移)"
            )
            if status == "OK":
                status = "WARN"
                suggested_mode = "scale-video"

    # 3. r_frame_rate vs avg_frame_rate 检查
    if video.r_fps and video.avg_fps and float(video.avg_fps) > 0:
        fps_rel = abs(float(video.r_fps) - float(video.avg_fps)) / float(video.avg_fps)
        if fps_rel > FPS_VFR_WARN_DIFF:
            issues.append(
                f"帧率元数据不一致：r_fps={fmt_fps(video.r_fps)} vs avg_fps={fmt_fps(video.avg_fps)}（可能为 VFR 可变帧率或时间戳不规则）"
            )
            if status == "OK":
                status = "WARN"
                suggested_mode = "remux"

    # 4. 深度数据包检测（可选）
    deep_res: Optional[DeepCheckResult] = None
    if deep:
        deep_res = deep_check_video(ffprobe, path, video.duration or fmt_dur)
        if deep_res.non_monotonic_dts > 0:
            issues.append(f"深度检测发现 {deep_res.non_monotonic_dts} 处非单调 DTS 时间戳错误")
            status = "DESYNC"
            if suggested_mode == "none":
                suggested_mode = "remux"
        if deep_res.large_gaps:
            first_t, first_gap = deep_res.large_gaps[0]
            issues.append(
                f"深度检测发现 {len(deep_res.large_gaps)} 处视频时间戳异常断层（首处位于 {fmt_hms(first_t)}，跳变 {first_gap:.2f}s）"
            )
            status = "DESYNC"
            if suggested_mode == "none":
                suggested_mode = "remux"
        if deep_res.is_vfr_detected:
            issues.append(
                f"深度检测确认为 VFR 可变帧率（局部帧率约 {deep_res.fps_min:.2f}~{deep_res.fps_max:.2f} fps），"
                f"若经 Video2X 按固定帧率处理极易导致音画不同步"
            )
            if status == "OK":
                status = "WARN"

    # 5. 生成修复建议文本
    if status == "OK":
        recommendation = "音画时间戳与时长均正常，无需修复。"
    elif suggested_mode == "scale-video":
        if matched_drift_hint:
            recommendation = (
                f"推荐使用无损视频时长缩放 (scale-video) 修复 {matched_drift_hint} 漂移，"
                f"或使用参考原片模式 (ref) 直接对齐原片。"
            )
        else:
            recommendation = (
                "若播放时越往后越不同步，建议使用无损缩放视频时长 (scale-video) 或拉伸音频 (stretch-audio)；"
                "若只是片尾多出黑屏/静音则无需处理。"
            )
    elif suggested_mode == "offset":
        fix_off = -start_diff
        recommendation = (
            f"建议使用无损偏移修复 (offset)，自动对齐起始时间（音频偏移 {fmt_sec(fix_off, True)}）。"
        )
    elif suggested_mode == "remux":
        recommendation = "建议先尝试无损重封装修复时间戳 (remux)。"
    else:
        recommendation = "可先试看确认，若存在固定偏差可用手动偏移修复 (offset)。"

    return FileDiagnosis(
        path=path,
        format_name=fmt_name,
        format_duration=fmt_dur,
        video=video,
        audios=audios,
        subtitle_count=subtitle_count,
        attachment_count=attachment_count,
        data_count=data_count,
        start_diff=start_diff,
        dur_diff=dur_diff,
        dur_ratio=dur_ratio,
        matched_drift_hint=matched_drift_hint,
        status=status,
        issues=issues,
        recommendation=recommendation,
        suggested_mode=suggested_mode,
        deep=deep_res,
    )


# ---------------------------------------------------------------------------
# 报告打印
# ---------------------------------------------------------------------------
def status_badge(status: str) -> str:
    if status == "OK":
        return c_ok("[正常]")
    if status == "WARN":
        return c_warn("[留意]")
    if status == "DESYNC":
        return c_err("[不同步]")
    return c_err("[错误]")


def print_diagnosis(diag: FileDiagnosis, verbose: bool = True) -> None:
    print(f"\n{status_badge(diag.status)} {c_bold(str(diag.path))}")
    if diag.error:
        print(f"  {c_err(diag.error)}")
        return

    if diag.video:
        v = diag.video
        print(
            f"  视频 #{v.index}: {v.codec_name} | 帧率 r={fmt_fps(v.r_fps)}, avg={fmt_fps(v.avg_fps)} | "
            f"起始={fmt_sec(v.first_pts if v.first_pts is not None else v.start_time)} | "
            f"时长={fmt_hms(v.duration)} ({v.duration_source})"
        )
    for a in diag.audios:
        tag = " [默认]" if a.is_default else ""
        sr = f"{a.sample_rate}Hz" if a.sample_rate else "?"
        ch = f"{a.channels}ch" if a.channels else "?"
        print(
            f"  音频 #{a.index}{tag}: {a.codec_name} ({a.language}, {sr}, {ch}) | "
            f"起始={fmt_sec(a.first_pts if a.first_pts is not None else a.start_time)} | "
            f"时长={fmt_hms(a.duration)} ({a.duration_source})"
        )
    if verbose and (diag.subtitle_count or diag.attachment_count or diag.data_count):
        print(
            c_dim(
                f"  其他轨道: 字幕 {diag.subtitle_count} 条 | 附件 {diag.attachment_count} 个 | 数据轨 {diag.data_count} 条"
            )
        )

    if diag.start_diff is not None or diag.dur_diff is not None:
        ratio_str = f"{diag.dur_ratio:.6f}" if diag.dur_ratio is not None else "N/A"
        print(
            f"  同步指标: 起始偏移={fmt_ms(diag.start_diff)} | "
            f"时长差(音-视)={fmt_sec(diag.dur_diff, True)} | 比例={ratio_str}"
        )

    if diag.issues:
        for iss in diag.issues:
            color = c_err if diag.status == "DESYNC" else c_warn
            print(f"  {color('• ' + iss)}")
    print(f"  {c_info('建议: ' + diag.recommendation)}")


# ---------------------------------------------------------------------------
# FFmpeg 修复逻辑
# ---------------------------------------------------------------------------
def build_output_path(src: Path, output: Optional[Path], overwrite: bool) -> Path:
    if output is not None:
        return output
    if overwrite:
        return src
    candidate = src.with_name(f"{src.stem}_fixed{src.suffix}")
    idx = 2
    while candidate.exists():
        candidate = src.with_name(f"{src.stem}_fixed_{idx}{src.suffix}")
        idx += 1
    return candidate


def common_container_flags(out_path: Path) -> List[str]:
    ext = out_path.suffix.lower()
    if ext in (".mp4", ".mov", ".m4v"):
        return ["-movflags", "+faststart"]
    return []


def map_extra_streams(input_idx: int, out_path: Path) -> List[str]:
    """保留字幕与附件（MP4 容器不复制 MKV 字体附件与问题 bin_data 轨道，但保留章节与元数据）。"""
    ext = out_path.suffix.lower()
    args = [f"-map", f"{input_idx}:s?"]
    if ext in (".mkv", ".mka", ".mks"):
        args += ["-map", f"{input_idx}:t?"]
    args += ["-map_metadata", str(input_idx), "-map_chapters", str(input_idx)]
    return args


def build_atempo_chain(tempo: float) -> str:
    """将任意倍率拆分为合法的 FFmpeg atempo (0.5 ~ 2.0) 滤镜链。"""
    factors: List[float] = []
    cur = tempo
    while cur > 2.0:
        factors.append(2.0)
        cur /= 2.0
    while cur < 0.5:
        factors.append(0.5)
        cur /= 0.5
    factors.append(cur)
    return ",".join(f"atempo={f:.8f}" for f in factors)


def run_ffmpeg_safe(ffmpeg: str, cmd: List[str], final_out: Path, overwrite_in_place: bool) -> None:
    tmp_out = final_out
    if overwrite_in_place:
        tmp_out = final_out.with_name(f"{final_out.stem}.tmp_syncfix{final_out.suffix}")
    full_cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "warning", "-stats"] + cmd + [str(tmp_out)]
    print(c_dim("  执行命令: " + " ".join(f'"{a}"' if " " in a else a for a in full_cmd)))
    proc = subprocess.run(full_cmd)
    if proc.returncode != 0:
        if tmp_out.exists() and tmp_out != final_out:
            tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg 执行失败（退出码 {proc.returncode}）")
    if overwrite_in_place:
        bak = final_out.with_name(f"{final_out.stem}.bak{final_out.suffix}")
        if not bak.exists():
            shutil.move(str(final_out), str(bak))
            print(c_dim(f"  原文件已备份至: {bak}"))
        else:
            final_out.unlink()
        shutil.move(str(tmp_out), str(final_out))


def fix_file(
    ffmpeg: str,
    ffprobe: str,
    diag: FileDiagnosis,
    mode: str = "auto",
    offset_sec: Optional[float] = None,
    ratio: Optional[float] = None,
    target_fps: Optional[str] = None,
    ref_path: Optional[Path] = None,
    output: Optional[Path] = None,
    overwrite: bool = False,
) -> Optional[Path]:
    src = diag.path
    if diag.video is None:
        raise RuntimeError("该文件没有视频流，无法修复。")

    # 自动决策模式
    chosen_mode = mode
    if chosen_mode == "auto":
        if ref_path is not None:
            chosen_mode = "ref"
        elif offset_sec is not None:
            chosen_mode = "offset"
        elif ratio is not None or target_fps is not None:
            chosen_mode = "scale-video"
        elif diag.suggested_mode != "none":
            chosen_mode = diag.suggested_mode
        else:
            chosen_mode = "remux"

    out_path = build_output_path(src, output, overwrite)
    in_place = overwrite and (out_path.resolve() == src.resolve())
    print(f"\n{c_info('>>> 开始修复')} [{chosen_mode}] {src.name} -> {out_path.name}")

    # ---------------- 模式 1: 无损重封装 ----------------
    if chosen_mode == "remux":
        cmd = [
            "-fflags", "+genpts",
            "-i", str(src),
            "-map", "0:v",
            "-map", "0:a?",
        ] + map_extra_streams(0, out_path) + [
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
        ] + common_container_flags(out_path)
        run_ffmpeg_safe(ffmpeg, cmd, out_path, in_place)

    # ---------------- 模式 2: 无损固定延迟偏移 ----------------
    elif chosen_mode == "offset":
        if offset_sec is None:
            if diag.start_diff is None or abs(diag.start_diff) < 0.005:
                raise RuntimeError("未检测到显著起始偏移，请使用 --offset <秒数> 手动指定偏移量（正数=声音延后，负数=声音提前）。")
            # 如果音频滞后 (+start_diff)，需要给音频施加 -start_diff
            offset_sec = -diag.start_diff
            print(f"  自动计算补偿偏移量: {fmt_sec(offset_sec, True)}")

        if offset_sec >= 0:
            # 延后音频 (+offset)
            cmd = [
                "-i", str(src),
                "-itsoffset", f"{offset_sec:.6f}",
                "-i", str(src),
                "-map", "0:v",
                "-map", "1:a?",
            ] + map_extra_streams(0, out_path) + [
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
            ] + common_container_flags(out_path)
        else:
            # 提前音频 (-|offset|)：如果原音频本身有足够正 start_time，直接给音频减偏移；否则延后视频与字幕更安全无损
            a_start = diag.audios[0].first_pts if (diag.audios and diag.audios[0].first_pts is not None) else 0.0
            if a_start + offset_sec >= -0.03:
                cmd = [
                    "-i", str(src),
                    "-itsoffset", f"{offset_sec:.6f}",
                    "-i", str(src),
                    "-map", "0:v",
                    "-map", "1:a?",
                ] + map_extra_streams(0, out_path) + [
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                ] + common_container_flags(out_path)
            else:
                v_delay = abs(offset_sec)
                print(c_dim(f"  采用无损延后画面/字幕 +{v_delay:.3f}s 实现音频提前，避免截断片头音频"))
                cmd = [
                    "-itsoffset", f"{v_delay:.6f}",
                    "-i", str(src),
                    "-i", str(src),
                    "-map", "0:v",
                    "-map", "1:a?",
                ] + map_extra_streams(0, out_path) + [
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                ] + common_container_flags(out_path)
        run_ffmpeg_safe(ffmpeg, cmd, out_path, in_place)

    # ---------------- 模式 3: 无损缩放视频 PTS/DTS ----------------
    elif chosen_mode == "scale-video":
        scale_frac: Optional[Fraction] = None
        if target_fps:
            tf = parse_fraction(target_fps)
            cur_fps = diag.video.avg_fps or diag.video.r_fps
            if not tf or not cur_fps:
                raise RuntimeError("无法解析当前帧率或目标帧率。")
            scale_frac = cur_fps / tf
            print(f"  按帧率缩放: {fmt_fps(cur_fps)} -> {fmt_fps(tf)} (系数 {float(scale_frac):.6f})")
        elif ratio is not None:
            scale_frac = Fraction(ratio).limit_denominator(100000)
            print(f"  按指定比例缩放视频时长: {float(scale_frac):.6f} ({scale_frac.numerator}/{scale_frac.denominator})")
        else:
            if diag.dur_ratio is None:
                raise RuntimeError("无法计算音视频时长比例，请指定 --ratio 或 --target-fps。")
            # 若非常接近已知 NTSC/PAL 精确分数（如 1001/1000），优先使用精确有理数
            exact = None
            for frac, label in KNOWN_DRIFT_RATIOS:
                if abs(diag.dur_ratio - float(frac)) < 0.00025:
                    exact = frac
                    print(f"  匹配标准比例 {frac.numerator}/{frac.denominator} ({label})")
                    break
            scale_frac = exact if exact is not None else Fraction(diag.dur_ratio).limit_denominator(100000)
            if exact is None:
                print(
                    f"  按实测音/视时长比缩放视频: {float(scale_frac):.6f} "
                    f"({scale_frac.numerator}/{scale_frac.denominator})"
                )

        n, d = scale_frac.numerator, scale_frac.denominator
        bsf_expr = f"setts=pts=round(PTS*{n}/{d}):dts=round(DTS*{n}/{d})"
        cmd = [
            "-i", str(src),
            "-map", "0:v",
            "-map", "0:a?",
        ] + map_extra_streams(0, out_path) + [
            "-c", "copy",
            "-bsf:v", bsf_expr,
            "-avoid_negative_ts", "make_zero",
        ] + common_container_flags(out_path)
        run_ffmpeg_safe(ffmpeg, cmd, out_path, in_place)

    # ---------------- 模式 4: 拉伸/压缩音频 (atempo) ----------------
    elif chosen_mode == "stretch-audio":
        if not diag.audios:
            raise RuntimeError("文件没有音频轨，无法拉伸音频。")
        # tempo = audio_dur / video_dur (>1 加快音频变短以匹配较短视频；<1 放慢音频变长以匹配较长视频)
        tempo = ratio if ratio is not None else diag.dur_ratio
        if tempo is None or tempo <= 0:
            raise RuntimeError("无法确定音频伸缩比例，请提供 --ratio。")
        atempo_filter = build_atempo_chain(tempo)
        print(f"  保持视频无损，对音频应用 {atempo_filter} (倍率 {tempo:.6f})")

        ext = out_path.suffix.lower()
        audio_enc = ["-c:a", "aac", "-b:a", "256k"] if ext in (".mp4", ".mov", ".m4v") else ["-c:a", "flac"]
        if ext in (".mkv", ".webm") and diag.audios[0].codec_name in ("aac", "ac3", "eac3", "opus"):
            audio_enc = ["-c:a", "aac", "-b:a", "256k"]

        cmd = [
            "-i", str(src),
            "-map", "0:v",
            "-map", "0:a?",
        ] + map_extra_streams(0, out_path) + [
            "-c:v", "copy",
            "-c:s", "copy",
            "-af", f"aresample=async=1,{atempo_filter}",
        ] + audio_enc + [
            "-avoid_negative_ts", "make_zero",
        ] + common_container_flags(out_path)
        run_ffmpeg_safe(ffmpeg, cmd, out_path, in_place)

    # ---------------- 模式 5: 参考原片校准并复用音轨/字幕 ----------------
    elif chosen_mode == "ref":
        if ref_path is None or not ref_path.is_file():
            raise RuntimeError("参考模式 (--mode ref) 必须提供有效的原片路径 (--ref <原片路径>)。")
        ref_diag = analyze_file(ffprobe, ref_path, deep=False)
        if ref_diag.video is None:
            raise RuntimeError("参考原片中未检测到视频流。")

        print(f"  参考原片: {ref_path.name}")
        print(
            f"  原片视频时长={fmt_hms(ref_diag.video.duration)} | "
            f"当前视频时长={fmt_hms(diag.video.duration)}"
        )

        # 如果当前视频与原片视频时长存在明显漂移，先无损缩放当前视频对齐原片视频时长
        bsf_args: List[str] = []
        if diag.video.duration and ref_diag.video.duration and diag.video.duration > 1.0:
            r = ref_diag.video.duration / diag.video.duration
            diff = ref_diag.video.duration - diag.video.duration
            if abs(diff) >= 0.08:
                exact = None
                for frac, label in KNOWN_DRIFT_RATIOS:
                    if abs(r - float(frac)) < 0.00025:
                        exact = frac
                        print(f"  检测到相对原片的标准帧率漂移 {frac.numerator}/{frac.denominator} ({label})，同步无损校正视频时间戳")
                        break
                sf = exact if exact is not None else Fraction(r).limit_denominator(100000)
                if exact is None:
                    print(f"  将无损缩放视频时间戳以匹配原片时长 (系数 {float(sf):.6f})")
                bsf_args = ["-bsf:v", f"setts=pts=round(PTS*{sf.numerator}/{sf.denominator}):dts=round(DTS*{sf.numerator}/{sf.denominator})"]

        # 若输出容器为 MP4 但原片含 ASS/PGS 字幕，提示改输出为 MKV 更稳妥
        if out_path.suffix.lower() in (".mp4", ".mov") and ref_diag.subtitle_count > 0 and output is None and not overwrite:
            out_path = out_path.with_suffix(".mkv")
            print(c_warn(f"  原片包含 {ref_diag.subtitle_count} 条字幕，自动改用 .mkv 输出以无损保留全部字幕/附件: {out_path.name}"))

        cmd = [
            "-i", str(src),
            "-i", str(ref_path),
            "-map", "0:v:0",
            "-map", "1:a?",
        ] + map_extra_streams(1, out_path) + [
            "-c", "copy",
        ] + bsf_args + [
            "-avoid_negative_ts", "make_zero",
        ] + common_container_flags(out_path)
        run_ffmpeg_safe(ffmpeg, cmd, out_path, in_place)

    else:
        raise RuntimeError(f"未知的修复模式: {chosen_mode}")

    # ---------------- 修复后自动复检 ----------------
    print(c_info("  正在复检修复后的文件..."))
    after = analyze_file(ffprobe, out_path, deep=False)
    print(
        f"  复检结果: {status_badge(after.status)} | "
        f"起始偏移 {fmt_ms(diag.start_diff)} -> {fmt_ms(after.start_diff)} | "
        f"时长差 {fmt_sec(diag.dur_diff, True)} -> {fmt_sec(after.dur_diff, True)}"
    )
    if after.issues:
        for iss in after.issues:
            print(f"    {c_warn('• ' + iss)}")
    else:
        print(f"  {c_ok('✓ 修复完成并通过同步验证！')}")
    return out_path


# ---------------------------------------------------------------------------
# 文件收集与交互模式
# ---------------------------------------------------------------------------
def collect_videos(targets: Sequence[str], recursive: bool, include_fixed: bool = False) -> List[Path]:
    files: List[Path] = []
    seen = set()
    for raw in targets:
        p = Path(raw.strip().strip('"').strip("'"))
        if not p.exists():
            print(c_err(f"路径不存在，已跳过: {p}"))
            continue
        if p.is_file():
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(p)
        elif p.is_dir():
            it = p.rglob("*") if recursive else p.glob("*")
            for child in sorted(it):
                if child.is_file() and child.suffix.lower() in VIDEO_EXTS:
                    if not include_fixed and re.search(r"_fixed(_\d+)?$", child.stem):
                        continue
                    rp = child.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        files.append(child)
    return files


def print_summary(diags: List[FileDiagnosis]) -> None:
    ok_n = sum(1 for d in diags if d.status == "OK")
    warn_n = sum(1 for d in diags if d.status == "WARN")
    desync_n = sum(1 for d in diags if d.status == "DESYNC")
    err_n = sum(1 for d in diags if d.status == "ERROR")
    print("\n" + "=" * 68)
    print(
        f"扫描完成，共 {len(diags)} 个文件："
        f"{c_ok(f'正常 {ok_n}')} | {c_warn(f'留意 {warn_n}')} | "
        f"{c_err(f'不同步 {desync_n}')}" + (f" | {c_err(f'错误 {err_n}')}" if err_n else "")
    )
    print("=" * 68)


def interactive_flow(ffmpeg: str, ffprobe: str, initial_targets: List[str]) -> int:
    print(c_bold("=" * 68))
    print(c_bold("        本地动画音画同步检查与修复工具 (A/V Sync Tool)"))
    print(c_bold("=" * 68))

    targets = initial_targets
    recursive = True
    deep = False

    if not targets:
        cwd = Path.cwd()
        print(f"当前目录: {cwd}")
        print("你可以直接输入视频文件或文件夹路径（可拖入窗口），直接回车则递归扫描当前目录：")
        raw = input("目标路径 [默认: 当前目录]: ").strip()
        targets = [raw] if raw else [str(cwd)]
        d_in = input("是否开启深度数据包检测（检测 VFR / 时间戳断层，耗时略长）？[y/N]: ").strip().lower()
        deep = d_in in ("y", "yes")

    files = collect_videos(targets, recursive=recursive)
    if not files:
        print(c_warn("未找到任何视频文件。"))
        return 0

    print(c_info(f"\n共发现 {len(files)} 个视频文件，开始检查..."))
    diags = [analyze_file(ffprobe, f, deep=deep) for f in files]
    for d in diags:
        print_diagnosis(d)
    print_summary(diags)

    problematic = [d for d in diags if d.status in ("DESYNC", "WARN")]
    print("\n请选择后续操作：")
    if problematic:
        print(f"  [1] 自动无损修复所有异常文件（共 {len(problematic)} 个，输出 *_fixed 新文件，不覆盖原片）")
    print("  [2] 手动指定单个文件与修复模式（支持固定偏移 / 帧率缩放 / 拉伸音频 / 参考原片复用）")
    print("  [3] 对以上文件执行深度时间戳检测 (--deep)")
    print("  [0] 退出")

    choice = input("\n请输入选项 [0]: ").strip() or "0"
    if choice == "1" and problematic:
        for d in problematic:
            try:
                fix_file(ffmpeg, ffprobe, d, mode="auto")
            except Exception as exc:
                print(c_err(f"  修复失败 ({d.path.name}): {exc}"))
    elif choice == "2":
        if len(diags) == 1:
            sel = diags[0]
        else:
            print("\n可选文件：")
            for idx, d in enumerate(diags, 1):
                print(f"  [{idx}] {status_badge(d.status)} {d.path}")
            raw_idx = input("请输入文件编号: ").strip()
            if not raw_idx.isdigit() or not (1 <= int(raw_idx) <= len(diags)):
                print(c_err("无效编号。"))
                return 1
            sel = diags[int(raw_idx) - 1]

        print("\n修复模式：")
        print("  [1] auto          - 自动选择最佳无损修复")
        print("  [2] offset        - 无损固定延迟偏移（手动输入秒数，+声音延后 / -声音提前）")
        print("  [3] scale-video   - 无损缩放视频时长/帧率（专治 Video2X 渐进不同步）")
        print("  [4] stretch-audio - 保持视频不变，使用 atempo 拉伸音频匹配视频时长")
        print("  [5] remux         - 纯无损重封装并规范时间戳")
        print("  [6] ref           - 参考原片校准时长，并无损复用原片音轨/字幕/章节")
        m_choice = input("请选择模式 [1]: ").strip() or "1"

        mode_map = {
            "1": "auto",
            "2": "offset",
            "3": "scale-video",
            "4": "stretch-audio",
            "5": "remux",
            "6": "ref",
        }
        mode = mode_map.get(m_choice)
        if not mode:
            print(c_err("无效模式。"))
            return 1

        offset_sec = None
        target_fps = None
        ref_path = None
        if mode == "offset":
            hint = f" (检测建议: {fmt_sec(-sel.start_diff, True)})" if sel.start_diff else ""
            raw_off = input(f"请输入音频偏移秒数（正数=声音延后，负数=声音提前，直接回车使用自动值）{hint}: ").strip()
            if raw_off:
                offset_sec = float(raw_off)
        elif mode == "scale-video":
            raw_fps = input("可选输入目标帧率（如 24000/1001，直接回车则自动按音频时长比例缩放）: ").strip()
            if raw_fps:
                target_fps = raw_fps
        elif mode == "ref":
            raw_ref = input("请拖入或输入参考原片路径: ").strip().strip('"').strip("'")
            ref_path = Path(raw_ref)

        try:
            fix_file(
                ffmpeg,
                ffprobe,
                sel,
                mode=mode,
                offset_sec=offset_sec,
                target_fps=target_fps,
                ref_path=ref_path,
            )
        except Exception as exc:
            print(c_err(f"修复失败: {exc}"))
            return 1
    elif choice == "3":
        print(c_info("\n开始深度数据包检测..."))
        deep_diags = [analyze_file(ffprobe, f, deep=True) for f in files]
        for d in deep_diags:
            print_diagnosis(d)
        print_summary(deep_diags)

    return 0


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="av_sync_tool.py",
        description="本地动画音画同步检查与修复工具（基于 FFmpeg / FFprobe，默认无损且不覆盖原片）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python av_sync_tool.py --check -r .                           # 递归检查当前目录所有视频\n"
            "  python av_sync_tool.py --check --deep video.mp4               # 深度检测单个视频\n"
            "  python av_sync_tool.py --fix video.mp4                        # 自动无损修复并输出 video_fixed.mp4\n"
            "  python av_sync_tool.py --fix --mode offset --offset -0.25 a.mp4  # 音频提前 0.25s（无损）\n"
            "  python av_sync_tool.py --fix --mode scale-video --target-fps 24000/1001 v2x.mp4\n"
            "  python av_sync_tool.py --fix --mode ref --ref raw.mkv v2x.mp4 # 用原片音轨/字幕对齐超分视频\n"
        ),
    )
    p.add_argument("targets", nargs="*", help="视频文件或目录路径（留空则进入交互模式）")
    p.add_argument("-r", "--recursive", action="store_true", help="递归扫描子目录")
    p.add_argument("--check", action="store_true", help="仅检查不修复")
    p.add_argument("--deep", action="store_true", help="开启深度数据包检测（检测 VFR / 断层 / 非单调 DTS）")
    p.add_argument("--fix", action="store_true", help="执行修复（若未指定 --mode 则按诊断结果自动选择）")
    p.add_argument(
        "--mode",
        choices=["auto", "remux", "offset", "scale-video", "stretch-audio", "ref"],
        default="auto",
        help="修复模式（默认 auto）",
    )
    p.add_argument("--offset", type=float, default=None, help="音频偏移秒数（正数=声音延后，负数=声音提前）")
    p.add_argument("--ratio", type=float, default=None, help="时长缩放比例（如 1.001）")
    p.add_argument("--target-fps", type=str, default=None, help="目标视频帧率（如 24000/1001），配合 scale-video 使用")
    p.add_argument("--ref", type=str, default=None, help="参考原片路径，配合 --mode ref 使用")
    p.add_argument("-o", "--output", type=str, default=None, help="单文件修复时的输出路径")
    p.add_argument("--overwrite", action="store_true", help="覆盖原文件（会自动保留 .bak 备份）")
    p.add_argument("--fix-all", action="store_true", help="与 --fix 合用时，即使检测为正常也强制执行指定修复模式")
    p.add_argument("--interactive", action="store_true", help="强制进入交互菜单（供 .bat 拖放使用）")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出检查结果")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        ffmpeg = find_tool("ffmpeg")
        ffprobe = find_tool("ffprobe")
    except RuntimeError as exc:
        print(c_err(str(exc)), file=sys.stderr)
        return 2

    # 未给参数或明确要求交互时进入交互流程
    if args.interactive or (not args.targets and not args.check and not args.fix):
        return interactive_flow(ffmpeg, ffprobe, args.targets)

    targets = args.targets or ["."]
    files = collect_videos(targets, recursive=args.recursive)
    if not files:
        print(c_warn("未找到任何视频文件。"))
        return 0

    diags = [analyze_file(ffprobe, f, deep=args.deep) for f in files]

    if args.json:
        payload = [dataclasses.asdict(d) for d in diags]
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0

    for d in diags:
        print_diagnosis(d)
    if len(diags) > 1:
        print_summary(diags)

    if args.fix and not args.check:
        out_override = Path(args.output) if args.output else None
        ref_path = Path(args.ref) if args.ref else None
        if out_override is not None and len(diags) > 1:
            print(c_err("批量修复多个文件时不能指定单一 --output 路径。"))
            return 1

        explicit_override = (
            args.fix_all
            or args.mode != "auto"
            or args.offset is not None
            or args.ratio is not None
            or args.target_fps is not None
            or ref_path is not None
        )

        failed = 0
        for d in diags:
            if d.status == "OK" and not explicit_override:
                continue
            try:
                fix_file(
                    ffmpeg=ffmpeg,
                    ffprobe=ffprobe,
                    diag=d,
                    mode=args.mode,
                    offset_sec=args.offset,
                    ratio=args.ratio,
                    target_fps=args.target_fps,
                    ref_path=ref_path,
                    output=out_override,
                    overwrite=args.overwrite,
                )
            except Exception as exc:
                failed += 1
                print(c_err(f"  修复失败 ({d.path.name}): {exc}"))
        return 1 if failed else 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
