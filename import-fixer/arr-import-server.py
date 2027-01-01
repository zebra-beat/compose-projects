#!/usr/bin/env python3
"""
Local HTTP microservice + WebUI for Sonarr v4 / Radarr v5 "Import Using Script",
manual media track fixing, and Dolby Vision (Profile 7 -> 8.1 / HDR10) conversion.

Runs on MiniPC using cryptochrome/dovi_convert:latest (pre-installed with
python3, mkvtoolnix, ffmpeg, mediainfo, dovi_tool, dovi_convert) and exposes:
- GET  /                   -> WebUI (webui.html)
- GET  /health             -> {"status": "ok"}
- POST /import             -> 3-stage SSD pipeline for Sonarr/Radarr:
    1. Remux any non-MKV video container into MKV on NVMe SSD (preserving
       Blu-ray .clpi language tags when importing .m2ts from a BDMV folder).
    2. Detect Dolby Vision Profile 7 (safe MEL / Simple FEL -> Profile 8.1 when
       AUTO_DOVI_CONVERT=1) and fix audio & subtitle tracks on NVMe SSD (keep all
       audio tracks, promote best native-language track to #1 default, apply
       subtitle policy).
    3. Copy the verified MKV locally from NVMe SSD to the media array and
       return Sonarr/Radarr [MediaFile] / [MoveStatus] directives.
- GET  /api/browse         -> browse/search /media-files
- POST /api/scan           -> batch diagnose files/folders (tracks + HDR/DoVi)
- GET  /api/inspect        -> detailed track list, HDR/DoVi info & diagnosis
- GET  /api/audio-sample   -> stream 10s MP3 sample of any audio stream
- GET  /api/jobs           -> active job, pending queue, history, import status
- POST /api/jobs           -> enqueue auto, custom, dovi_inspect, dovi_backup, dovi_restore jobs
- POST /api/jobs/cancel    -> cancel a pending job
- GET  /api/logs           -> tail arr-import-fix-tracks.log
"""

import json
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath

DOWNLOADS_ROOT = Path("/downloads").resolve()
DOWNLOADS_COMPLETE_ROOT = Path("/downloads-complete").resolve()
MEDIA_ROOT = Path("/media-files").resolve()
SCRATCH_ROOT = Path("/scratch").resolve()
LOG_PATH = MEDIA_ROOT / "import-scripts" / "arr-import-fix-tracks.log"
WEBUI_PATH = Path(__file__).resolve().parent / "webui.html"

AUTO_DOVI = os.environ.get("AUTO_DOVI_CONVERT", "1").strip().lower() not in ("0", "false", "no", "off")

PROCESS_LOCK = threading.Lock()
IMPORT_ACTIVE = False

CACHE_LOCK = threading.Lock()
DEEP_INSPECT_CACHE: dict[tuple[str, int, int], dict] = {}

JOBS_LOCK = threading.Lock()
JOBS_COND = threading.Condition(JOBS_LOCK)
JOBS_ACTIVE: dict | None = None
JOBS_PENDING: list[dict] = []
JOBS_HISTORY: list[dict] = []
MAX_HISTORY = 100

SKIP_TOP_DIRS = {"import-scripts", "recycling", "roms"}

REMUX_VIDEO_EXTS = {
    ".mp4", ".m4v", ".m2ts", ".mts", ".ts", ".avi", ".mov",
    ".mpg", ".mpeg", ".vob", ".webm", ".wmv", ".asf", ".flv",
    ".ogm", ".ogv", ".divx",
}
ALL_VIDEO_EXTS = {".mkv"} | REMUX_VIDEO_EXTS

LANG_GROUPS = [
    {"eng", "en", "en-us", "en-gb", "english"},
    {"kor", "ko", "korean"},
    {"jpn", "ja", "japanese"},
    {"spa", "es", "spanish"},
    {"fre", "fra", "fr", "french"},
    {"ger", "deu", "de", "german"},
    {"dut", "nld", "nl", "dutch"},
    {"ita", "it", "italian"},
    {"por", "pt", "portuguese"},
    {"rus", "ru", "russian"},
    {"chi", "zho", "zh", "chinese"},
    {"pol", "pl", "polish"},
    {"ukr", "uk", "ukrainian"},
    {"tur", "tr", "turkish"},
    {"swe", "sv", "swedish"},
    {"nor", "no", "nob", "nno", "norwegian"},
    {"dan", "da", "danish"},
    {"fin", "fi", "finnish"},
    {"ara", "ar", "arabic"},
    {"hin", "hi", "hindi"},
    {"tha", "th", "thai"},
    {"vie", "vi", "vietnamese"},
    {"cze", "ces", "cs", "czech"},
]

LANG_CANONICAL = {}
for group in LANG_GROUPS:
    canon = sorted(group, key=lambda x: (len(x) != 3, x))[0]
    for alias in group:
        LANG_CANONICAL[alias] = canon


def canonical_lang(lang: str | None) -> str:
    if not lang:
        return ""
    s = lang.strip().lower()
    if s in LANG_CANONICAL:
        return LANG_CANONICAL[s]
    base = s.split("-")[0]
    return LANG_CANONICAL.get(base, s)


def normalize_lang_code(lang: str | None) -> str:
    s = (lang or "").strip().lower()
    if not s:
        return "und"
    c = canonical_lang(s)
    return c if c else "und"


def is_eng(lang: str | None) -> bool:
    return canonical_lang(lang) == "eng"


def log_msg(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            os.chown(LOG_PATH, 99, 100)
        except OSError:
            pass
    except Exception:
        pass


def translate_path(raw: str) -> Path | None:
    if not raw:
        return None
    s = raw.strip()
    prefixes = [
        ("/media/downloads_complete/", DOWNLOADS_COMPLETE_ROOT),
        ("/media/downloads_complete", DOWNLOADS_COMPLETE_ROOT),
        ("/media/downloads-complete/", DOWNLOADS_COMPLETE_ROOT),
        ("/media/downloads-complete", DOWNLOADS_COMPLETE_ROOT),
        ("/media/Unraid_Downloads_Complete/", DOWNLOADS_COMPLETE_ROOT),
        ("/media/Unraid_Downloads_Complete", DOWNLOADS_COMPLETE_ROOT),
        ("/downloads-complete/", DOWNLOADS_COMPLETE_ROOT),
        ("/downloads-complete", DOWNLOADS_COMPLETE_ROOT),
        ("/downloads_complete/", DOWNLOADS_COMPLETE_ROOT),
        ("/downloads_complete", DOWNLOADS_COMPLETE_ROOT),
        ("/media/Unraid_Downloads/", DOWNLOADS_ROOT),
        ("/media/Unraid_Downloads", DOWNLOADS_ROOT),
        ("/media/Unraid_Media/", MEDIA_ROOT),
        ("/media/Unraid_Media", MEDIA_ROOT),
        ("/downloads/", DOWNLOADS_ROOT),
        ("/downloads", DOWNLOADS_ROOT),
        ("/media-files/", MEDIA_ROOT),
        ("/media-files", MEDIA_ROOT),
    ]
    for pref, root in prefixes:
        if s == pref:
            return root
        if s.startswith(pref) and pref.endswith("/"):
            rel = s[len(pref):].lstrip("/")
            candidate = (root / rel).resolve()
            if candidate == root or root in candidate.parents:
                return candidate
            return None
    return None


def is_under(path: Path, roots: tuple[Path, ...]) -> bool:
    for r in roots:
        if path == r or r in path.parents:
            return True
    return False


def is_valid_video_file(p: Path) -> bool:
    if not p.is_file():
        return False
    name = p.name
    if name.startswith(".") or name.startswith("._"):
        return False
    low = name.lower()
    if low.endswith(".arr_tmp") or low.endswith(".remux_tmp.mkv") or low.endswith(".remux_tmp"):
        return False
    return p.suffix.lower() in ALL_VIDEO_EXTS


def resolve_media_rel(rel: str) -> Path | None:
    s = (rel or "").strip().replace("\\", "/")
    s = s.lstrip("/")
    if s.startswith("media-files/"):
        s = s[len("media-files/"):]
    elif s == "media-files":
        s = ""
    if not s:
        return MEDIA_ROOT
    candidate = (MEDIA_ROOT / s).resolve()
    if candidate != MEDIA_ROOT and MEDIA_ROOT not in candidate.parents:
        return None
    if candidate != MEDIA_ROOT:
        rel_parts = candidate.relative_to(MEDIA_ROOT).parts
        if rel_parts and rel_parts[0].lower() in SKIP_TOP_DIRS:
            return None
    return candidate


def to_media_rel(p: Path) -> str:
    return p.resolve().relative_to(MEDIA_ROOT).as_posix()


def list_media_roots() -> list[str]:
    roots = []
    if not MEDIA_ROOT.exists():
        return roots
    for entry in sorted(MEDIA_ROOT.iterdir(), key=lambda x: x.name.lower()):
        if not entry.is_dir():
            continue
        if entry.name.startswith(".") or entry.name.lower() in SKIP_TOP_DIRS:
            continue
        roots.append(entry.name)
    return roots


def ensure_parent_dirs(dst: Path):
    to_chown = []
    cur = dst.parent
    while cur != MEDIA_ROOT and MEDIA_ROOT in cur.parents:
        if not cur.exists():
            to_chown.append(cur)
        cur = cur.parent
    dst.parent.mkdir(parents=True, exist_ok=True)
    for d in reversed(to_chown):
        try:
            os.chown(d, 99, 100)
            os.chmod(d, 0o775)
        except OSError:
            pass


def codec_tier(codec: str) -> int:
    c = (codec or "").lower()
    if "truehd" in c or "mlp" in c:
        return 5
    if "dts-hd master" in c or "pcm" in c or "flac" in c:
        return 4
    if "dts-hd" in c or "e-ac-3" in c or "eac3" in c or "dts" in c:
        return 3
    if "ac-3" in c or "ac3" in c:
        return 2
    if "aac" in c or "opus" in c:
        return 1
    return 0


def is_secondary_track(t: dict) -> bool:
    pr = t.get("properties", {})
    if pr.get("flag_commentary") or pr.get("flag_visual_impaired"):
        return True
    name = (pr.get("track_name") or "").lower()
    return any(w in name for w in ("commentary", "director", "audio description", "visual"))


def rank_audio(t: dict) -> tuple:
    pr = t.get("properties", {})
    sec = 1 if is_secondary_track(t) else 0
    ch = pr.get("audio_channels") or 0
    tier = codec_tier(t.get("codec", ""))
    try:
        bps = int(pr.get("tag_bps") or 0)
    except Exception:
        bps = 0
    return (sec, -ch, -tier, -bps, t["id"])


def inspect_media(path: Path) -> dict:
    out = subprocess.check_output(["mkvmerge", "-J", str(path)], text=True)
    return json.loads(out)


def get_duration(path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            text=True,
        ).strip()
        return float(out)
    except Exception:
        return None


def parse_hms(s: str | None) -> float | None:
    if not s:
        return None
    try:
        h, m, sec = s.split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        return None


def copy_large(src: Path, dst: Path):
    with src.open("rb") as fsrc, dst.open("wb") as fdst:
        shutil.copyfileobj(fsrc, fdst, length=8 * 1024 * 1024)
        fdst.flush()
        os.fsync(fdst.fileno())


def copy_large_with_progress(src: Path, dst: Path, progress_cb=None):
    total = max(1, src.stat().st_size)
    copied = 0
    last_pct = -1
    chunk_size = 8 * 1024 * 1024
    with src.open("rb") as fsrc, dst.open("wb") as fdst:
        while True:
            buf = fsrc.read(chunk_size)
            if not buf:
                break
            fdst.write(buf)
            copied += len(buf)
            pct = min(100, int(copied * 100 / total))
            if progress_cb and pct != last_pct:
                last_pct = pct
                progress_cb(pct)
        fdst.flush()
        os.fsync(fdst.fileno())
    if progress_cb and last_pct != 100:
        progress_cb(100)


def run_mkvmerge_with_progress(cmd: list[str], progress_cb=None) -> tuple[int, str]:
    """
    Run mkvmerge/mkvextract reading raw chunks via os.read() because they print
    `Progress: NN%\\r` separated by carriage returns rather than newlines.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    tail = ""
    carry = ""
    last_pct = -1
    fd = proc.stdout.fileno()
    try:
        while True:
            raw = os.read(fd, 1024)
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace")
            combined = carry + text
            matches = re.findall(r"Progress:\s*(\d+)%", combined)
            if matches and progress_cb:
                pct = min(100, max(0, int(matches[-1])))
                if pct != last_pct:
                    last_pct = pct
                    progress_cb(pct)
            carry = combined[-24:]
            tail = (tail + text)[-2000:]
    finally:
        proc.stdout.close()
    rc = proc.wait()
    if progress_cb and rc in (0, 1) and last_pct != 100:
        progress_cb(100)
    return rc, tail


# ── Dolby Vision & HDR Helpers ──────────────────────────────────────────────

def pq_to_nits(code_val: int) -> int:
    """Convert 12-bit PQ code value (0-4095) to nits using ST.2084 EOTF."""
    if code_val <= 0:
        return 0
    m1 = 2610.0 / 16384.0
    m2 = 2523.0 / 32.0
    c1 = 3424.0 / 4096.0
    c2 = 2413.0 / 128.0
    c3 = 2392.0 / 128.0
    v = code_val / 4095.0
    if v <= 0:
        return 0
    try:
        vp = math.pow(v, 1.0 / m2)
        num = max(vp - c1, 0.0)
        den = c2 - c3 * vp
        if den == 0:
            den = 0.000001
        base_val = max(num / den, 0.0)
        return int(round(10000.0 * math.pow(base_val, 1.0 / m1)))
    except (ValueError, OverflowError):
        return 0


def find_l1_values(obj, max_vals: list[int]) -> None:
    """Recursively collect L1 max_pq values from parsed dovi_tool JSON."""
    if isinstance(obj, dict):
        for key in ("Level1", "l1", "L1"):
            if key in obj:
                l1_data = obj[key]
                if isinstance(l1_data, dict):
                    for mkey in ("max_pq", "max", "Max"):
                        if mkey in l1_data and isinstance(l1_data[mkey], (int, float)):
                            max_vals.append(int(l1_data[mkey]))
        for v in obj.values():
            find_l1_values(v, max_vals)
    elif isinstance(obj, list):
        for item in obj:
            find_l1_values(item, max_vals)


def cache_key_for_file(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return (str(path.resolve()), st.st_mtime_ns, st.st_size)


def get_mediainfo_video(path: Path) -> dict:
    """Extract HDR/DoVi metadata, FPS, frame count, and backup presence."""
    el_backup_file = path.with_suffix(".dovi")
    bak_file = path.with_suffix(".mkv.bak.dovi_convert")
    el_exists = el_backup_file.is_file()
    el_size = el_backup_file.stat().st_size if el_exists else 0
    bak_exists = bak_file.is_file()

    out = {
        "base_profile": "unknown",
        "profile": "unknown",
        "label": "Unknown",
        "verdict": "NONE",
        "safe_auto": False,
        "convertible": False,
        "reason": "",
        "hdr_format": "",
        "hdr_profile": "",
        "hdr_compat": "",
        "codec_id": "",
        "fps": "",
        "frame_count": None,
        "width": None,
        "height": None,
        "resolution": "",
        "bl_peak": 1000,
        "bl_peak_default": True,
        "el_backup_exists": el_exists,
        "el_backup_size": el_size,
        "bak_exists": bak_exists,
        "deep_inspected": False,
        "peak_l1_nits": None,
    }
    if not shutil.which("mediainfo"):
        return out

    try:
        proc = subprocess.run(
            ["mediainfo", "--Output=JSON", str(path)],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return out
        mi = json.loads(proc.stdout)
        vtrack = next(
            (t for t in mi.get("media", {}).get("track", []) if t.get("@type") == "Video"),
            None,
        )
        if not vtrack:
            return out

        hdr_format = str(vtrack.get("HDR_Format") or "")
        hdr_profile = str(vtrack.get("HDR_Format_Profile") or "")
        hdr_compat = str(vtrack.get("HDR_Format_Compatibility") or "")
        codec_id = str(vtrack.get("CodecID") or "")
        fps = str(vtrack.get("FrameRate") or "")
        fc_raw = str(vtrack.get("FrameCount") or "").strip()
        frame_count = int(fc_raw) if fc_raw.isdigit() else None
        width = int(vtrack["Width"]) if str(vtrack.get("Width") or "").isdigit() else None
        height = int(vtrack["Height"]) if str(vtrack.get("Height") or "").isdigit() else None

        maxcll_raw = str(vtrack.get("MaxCLL") or "")
        m_cll = re.search(r"(\d+)", maxcll_raw)
        bl_peak = 1000
        bl_peak_default = True
        if m_cll:
            val = int(m_cll.group(1))
            if val >= 100:
                bl_peak = val
                bl_peak_default = False

        mi_str = f"{hdr_format} {hdr_profile} {hdr_compat} {codec_id}"
        if "dvhe.07" in mi_str or "Profile 7" in mi_str:
            base_profile = "dv_p7"
            label = "DV Profile 7"
            convertible = True
        elif "dvhe.08" in mi_str or "Profile 8" in mi_str:
            base_profile = "dv_p8"
            label = "DV Profile 8.1"
            convertible = False
        elif "dvhe.05" in mi_str or "Profile 5" in mi_str:
            base_profile = "dv_p5"
            label = "DV Profile 5"
            convertible = False
        elif "Dolby Vision" in mi_str:
            base_profile = "dv_other"
            label = "Dolby Vision"
            convertible = False
        elif "2094" in mi_str or "HDR10+" in mi_str:
            base_profile = "hdr10plus"
            label = "HDR10+"
            convertible = False
        elif "HLG" in mi_str or "Hybrid Log Gamma" in mi_str:
            base_profile = "hlg"
            label = "HLG"
            convertible = False
        elif "2086" in mi_str or "HDR10" in mi_str or "SMPTE ST 2086" in mi_str:
            base_profile = "hdr10"
            label = "HDR10"
            convertible = False
        else:
            base_profile = "sdr"
            label = "SDR"
            convertible = False

        out.update({
            "base_profile": base_profile,
            "profile": base_profile,
            "label": label,
            "convertible": convertible,
            "hdr_format": hdr_format,
            "hdr_profile": hdr_profile,
            "hdr_compat": hdr_compat,
            "codec_id": codec_id,
            "fps": fps,
            "frame_count": frame_count,
            "width": width,
            "height": height,
            "resolution": f"{width}x{height}" if width and height else "",
            "bl_peak": bl_peak,
            "bl_peak_default": bl_peak_default,
        })
    except Exception as e:
        log_msg(f"[WARN] mediainfo failed for {path.name}: {e}")
    return out


def analyze_p7_fel(path: Path, bl_peak: int, dur_sec: float) -> dict:
    """
    Scratch-isolated 10-point FEL complexity probe for Dolby Vision Profile 7.
    Checks DEEP_INSPECT_CACHE first so full RPU inspection verdicts persist.
    """
    try:
        ck = cache_key_for_file(path)
        with CACHE_LOCK:
            cached = DEEP_INSPECT_CACHE.get(ck)
        if cached:
            return dict(cached)
    except OSError:
        pass

    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    if not dur_sec or dur_sec < 10:
        timestamps = [0]
    else:
        timestamps = [int(dur_sec * p) for p in (0.05, 0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95)]

    threshold = bl_peak + 50
    probe_count = 0
    peak_l1_nits = 0
    tag = f"{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}"

    for t in timestamps:
        temp_hevc = SCRATCH_ROOT / f"probe_{tag}_{t}.hevc"
        temp_rpu = SCRATCH_ROOT / f"probe_{tag}_{t}.rpu"
        temp_json = SCRATCH_ROOT / f"probe_{tag}_{t}.json"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-analyzeduration", "100M", "-probesize", "100M",
                    "-ss", str(t), "-i", str(path),
                    "-map", "0:v:0", "-c:v", "copy", "-an", "-sn", "-dn",
                    "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-t", "1",
                    str(temp_hevc),
                ],
                capture_output=True, stdin=subprocess.DEVNULL,
            )
            if not temp_hevc.is_file() or temp_hevc.stat().st_size == 0:
                continue

            subprocess.run(
                ["dovi_tool", "extract-rpu", str(temp_hevc), "-o", str(temp_rpu)],
                capture_output=True, stdin=subprocess.DEVNULL,
            )
            temp_hevc.unlink(missing_ok=True)
            if not temp_rpu.is_file() or temp_rpu.stat().st_size == 0:
                continue

            subprocess.run(
                ["dovi_tool", "export", "-i", temp_rpu.name, "-d", f"all={temp_json.name}"],
                capture_output=True, stdin=subprocess.DEVNULL, cwd=str(SCRATCH_ROOT),
            )
            temp_rpu.unlink(missing_ok=True)
            if not temp_json.is_file() or temp_json.stat().st_size == 0:
                continue

            probe_count += 1
            json_text = temp_json.read_text(encoding="utf-8", errors="replace")
            if '"el_type":"MEL"' in json_text or '"el_type": "MEL"' in json_text:
                return {
                    "profile": "dv_p7_mel",
                    "label": "DV P7 MEL",
                    "verdict": "SAFE",
                    "safe_auto": True,
                    "convertible": True,
                    "reason": "Minimal Enhancement Layer (MEL) — lossless convert to Profile 8.1",
                    "peak_l1_nits": None,
                    "deep_inspected": False,
                }

            try:
                data = json.loads(json_text)
                max_vals: list[int] = []
                find_l1_values(data, max_vals)
                if max_vals:
                    l1_nits = pq_to_nits(max(max_vals))
                    if l1_nits > peak_l1_nits:
                        peak_l1_nits = l1_nits
                    if l1_nits > threshold:
                        return {
                            "profile": "dv_p7_fel_complex",
                            "label": "DV P7 Complex FEL",
                            "verdict": "COMPLEX",
                            "safe_auto": False,
                            "convertible": True,
                            "reason": f"Active FEL brightness expansion (L1 {l1_nits} nits > BL {bl_peak} nits @ {t}s)",
                            "peak_l1_nits": l1_nits,
                            "deep_inspected": False,
                        }
            except Exception:
                pass
        finally:
            for p_tmp in (temp_hevc, temp_rpu, temp_json):
                try:
                    p_tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    min_required = max(1, len(timestamps) // 2)
    if probe_count >= min_required:
        return {
            "profile": "dv_p7_fel_simple",
            "label": "DV P7 Simple FEL",
            "verdict": "SAFE",
            "safe_auto": True,
            "convertible": True,
            "reason": f"Static/Simple FEL (max L1 {peak_l1_nits} nits <= BL {bl_peak} nits across {probe_count}/{len(timestamps)} probes)",
            "peak_l1_nits": peak_l1_nits,
            "deep_inspected": False,
        }

    return {
        "profile": "dv_p7_unknown",
        "label": "DV P7 (Check Failed)",
        "verdict": "UNKNOWN",
        "safe_auto": False,
        "convertible": True,
        "reason": f"RPU probe inconclusive ({probe_count}/{len(timestamps)} probes succeeded)",
        "peak_l1_nits": peak_l1_nits or None,
        "deep_inspected": False,
    }


def get_frame_count_mediainfo(path: Path) -> int | None:
    if not shutil.which("mediainfo"):
        return None
    try:
        res = subprocess.run(
            ["mediainfo", "--Output=Video;%FrameCount%", str(path)],
            capture_output=True, text=True, check=False,
        )
        raw = res.stdout.strip()
        return int(raw) if raw.isdigit() else None
    except Exception:
        return None


def get_frame_count_ffprobe(path: Path) -> int:
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-count_packets", "-show_entries", "stream=nb_read_packets",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True, text=True, check=False,
        )
        raw = res.stdout.strip()
        return int(raw) if raw.isdigit() else 0
    except Exception:
        return 0


def verify_frame_counts(orig_path: Path, new_path: Path) -> None:
    orig_fc = get_frame_count_mediainfo(orig_path)
    new_fc = get_frame_count_mediainfo(new_path)
    if orig_fc is None or new_fc is None:
        return
    if orig_fc == new_fc:
        return
    ff_orig = get_frame_count_ffprobe(orig_path)
    if ff_orig > 0 and ff_orig == new_fc:
        return
    raise RuntimeError(f"DoVi frame count mismatch: orig={orig_fc} (stream={ff_orig}) vs new={new_fc}")


def should_auto_convert_dovi(hdr_info: dict, dovi_mode: str) -> bool:
    if hdr_info.get("base_profile") != "dv_p7":
        return False
    mode = (dovi_mode or "auto").strip().lower()
    if mode == "off":
        return False
    if mode == "force_p81":
        return True
    if mode == "mel_only":
        return hdr_info.get("profile") == "dv_p7_mel"
    return bool(hdr_info.get("safe_auto"))


def _read_ffmpeg_progress(stderr_pipe, dur_sec: float | None, stderr_lines: list[str], progress_cb=None):
    last_pct = -1
    dur_us = (dur_sec * 1_000_000.0) if dur_sec and dur_sec > 0 else None
    try:
        for raw_line in iter(stderr_pipe.readline, b""):
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if line.startswith("out_time_us="):
                val = line.split("=", 1)[1].strip()
                if val.isdigit() and dur_us and progress_cb:
                    pct = min(99, max(0, int(int(val) * 100 / dur_us)))
                    if pct != last_pct:
                        last_pct = pct
                        progress_cb(pct)
            elif not any(
                line.startswith(p)
                for p in ("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time_ms=", "out_time=", "dup_frames=", "drop_frames=", "speed=", "progress=")
            ):
                stderr_lines.append(line)
                if len(stderr_lines) > 40:
                    stderr_lines.pop(0)
    finally:
        try:
            stderr_pipe.close()
        except Exception:
            pass


def convert_dovi_hevc_on_ssd(
    src_path: Path,
    out_hevc: Path,
    target_mode: str,
    video_track_id: int | None,
    dur_sec: float | None,
    progress_cb=None,
) -> str:
    """
    Convert a Profile 7 video stream to Profile 8.1 ('p81') or pure HDR10 ('hdr10')
    on NVMe scratch. Uses zero-temp pipe mode first, automatically falling back to
    Safe Mode (extract -> convert) on stream/timestamp errors.
    """
    out_hevc.unlink(missing_ok=True)
    if target_mode == "hdr10":
        dovi_args = ["dovi_tool", "remove", "-", "-o", str(out_hevc)]
        dovi_file_prefix = ["dovi_tool", "remove"]
    else:
        dovi_args = ["dovi_tool", "-m", "2", "convert", "--discard", "-", "-o", str(out_hevc)]
        dovi_file_prefix = ["dovi_tool", "-m", "2", "convert", "--discard"]

    # Standard Pipe Mode
    ff_cmd = [
        "ffmpeg", "-y", "-v", "error", "-nostats", "-progress", "pipe:2",
        "-i", str(src_path),
        "-map", "0:v:0", "-c:v", "copy",
        "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-",
    ]
    ff_stderr_lines: list[str] = []
    ff_proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    dovi_proc = subprocess.Popen(dovi_args, stdin=ff_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ff_proc.stdout.close()

    t_err = threading.Thread(
        target=_read_ffmpeg_progress,
        args=(ff_proc.stderr, dur_sec, ff_stderr_lines, progress_cb),
        daemon=True,
    )
    t_err.start()
    _, dovi_stderr_b = dovi_proc.communicate()
    ff_rc = ff_proc.wait()
    dovi_rc = dovi_proc.returncode
    t_err.join(timeout=5)

    if ff_rc == 0 and dovi_rc == 0 and out_hevc.is_file() and out_hevc.stat().st_size > 0:
        if progress_cb:
            progress_cb(100)
        return "pipe"

    out_hevc.unlink(missing_ok=True)
    ff_err_txt = "\n".join(ff_stderr_lines)
    dovi_err_txt = (dovi_stderr_b or b"").decode("utf-8", errors="replace").strip()
    combined_err = f"{ff_err_txt} {dovi_err_txt}".strip()
    if any(k in combined_err for k in ("No space left on device", "Permission denied", "Read-only file system")):
        raise RuntimeError(f"DoVi conversion critical error: {combined_err[-400:]}")

    log_msg(f"[DOVI-FALLBACK] Pipe mode failed on {src_path.name} ({combined_err[-200:]}); trying Safe Extraction Mode")

    # Automatic Safe Extraction Mode
    raw_hevc = SCRATCH_ROOT / f"dovi_raw_{os.getpid()}_{int(time.time() * 1000)}.hevc"
    try:
        if src_path.suffix.lower() == ".mkv" and video_track_id is not None:
            rc, ex_tail = run_mkvmerge_with_progress(
                ["mkvextract", str(src_path), "tracks", f"{video_track_id}:{raw_hevc}"],
                progress_cb=lambda p: progress_cb(int(p * 0.6)) if progress_cb else None,
            )
            if rc not in (0, 1) or not raw_hevc.is_file():
                raise RuntimeError(f"mkvextract failed (rc={rc}): {ex_tail[-300:]}")
        else:
            ff_ex = subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error", "-i", str(src_path),
                    "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc",
                    str(raw_hevc),
                ],
                capture_output=True, text=True,
            )
            if ff_ex.returncode != 0 or not raw_hevc.is_file():
                raise RuntimeError(f"ffmpeg extract failed: {(ff_ex.stderr or '')[-300:]}")
            if progress_cb:
                progress_cb(60)

        if progress_cb:
            progress_cb(65)
        dv_res = subprocess.run(
            dovi_file_prefix + [str(raw_hevc), "-o", str(out_hevc)],
            capture_output=True, text=True,
        )
        if dv_res.returncode != 0 or not out_hevc.is_file() or out_hevc.stat().st_size == 0:
            raise RuntimeError(f"dovi_tool safe mode failed: {(dv_res.stderr or dv_res.stdout or '')[-400:]}")
        if progress_cb:
            progress_cb(100)
        return "safe"
    finally:
        raw_hevc.unlink(missing_ok=True)


def mux_hevc_with_tracks_on_ssd(
    conv_hevc: Path,
    work_mkv: Path,
    out_mkv: Path,
    vtrack_meta: dict,
    fps_str: str,
    input1_args: list[str],
    kept_a_ids: list[int],
    kept_s_ids: list[int],
    target_mode: str,
    title: str | None = None,
    progress_cb=None,
) -> None:
    """
    Single-pass mkvmerge muxing converted HEVC (input 0) with audio/subtitle tracks
    from work_mkv (input 1). Converts minimum_timestamp (ns) -> --sync (ms).
    """
    v_props = vtrack_meta.get("properties", {}) if vtrack_meta else {}
    v_lang = normalize_lang_code(v_props.get("language") or "und")
    v_name = v_props.get("track_name") or ""
    default_dur_ns = v_props.get("default_duration")
    min_ts_ns = v_props.get("minimum_timestamp") or 0
    delay_ms = int(round(min_ts_ns / 1_000_000))

    order_parts = ["0:0"] + [f"1:{tid}" for tid in (kept_a_ids + kept_s_ids)]
    cmd = ["mkvmerge", "-o", str(out_mkv)]
    if title is not None:
        cmd += ["--title", str(title)]
    cmd += ["--track-order", ",".join(order_parts)]

    # Input 0: converted HEVC video stream
    cmd += [
        "--default-track-flag", "0:yes",
        "--forced-display-flag", "0:no",
        "--language", f"0:{v_lang}",
    ]
    if v_name:
        cmd += ["--track-name", f"0:{v_name}"]
    if default_dur_ns:
        cmd += ["--default-duration", f"0:{int(default_dur_ns)}ns"]
    elif fps_str:
        cmd += ["--default-duration", f"0:{fps_str}fps"]
    if delay_ms != 0:
        cmd += ["--sync", f"0:{delay_ms}"]
    cmd.append(str(conv_hevc))

    # Input 1: audio + subtitles (and chapters/attachments) from work_mkv
    cmd += ["--no-video"] + input1_args + [str(work_mkv)]

    rc, tail = run_mkvmerge_with_progress(cmd, progress_cb=progress_cb)
    if rc not in (0, 1) or not out_mkv.is_file():
        raise RuntimeError(f"DoVi mux mkvmerge exit {rc}: {tail[-400:]}")

    verify_frame_counts(work_mkv, out_mkv)
    new_hdr = get_mediainfo_video(out_mkv)
    if target_mode == "p81":
        if new_hdr["base_profile"] != "dv_p8":
            raise RuntimeError(f"Expected DV Profile 8.1 output, got {new_hdr['label']} ({new_hdr['hdr_profile']})")
    elif target_mode == "hdr10":
        if new_hdr["base_profile"] == "dv_p7":
            raise RuntimeError(f"Expected non-Profile-7 HDR10 output, got {new_hdr['label']}")


def should_clear_sub(sub_track: dict, native_canon: str) -> bool:
    if native_canon == "eng":
        return True
    return not is_eng(sub_track.get("properties", {}).get("language"))


def subs_satisfy_policy(stracks: list[dict], native_canon: str) -> bool:
    for t in stracks:
        if should_clear_sub(t, native_canon):
            pr = t.get("properties", {})
            if pr.get("default_track") or pr.get("forced_track"):
                return False
    return True


def normalize_title_cmp(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def detect_script_lang(s: str) -> str | None:
    has_hangul = False
    has_kana = False
    has_cjk = False
    for ch in s:
        cp = ord(ch)
        if 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF:
            has_hangul = True
        elif 0x3040 <= cp <= 0x30FF:
            has_kana = True
        elif 0x4E00 <= cp <= 0x9FFF:
            has_cjk = True
    if has_hangul:
        return "kor"
    if has_kana:
        return "jpn"
    if has_cjk:
        return "chi"
    return None


def is_non_latin_script(s: str) -> bool:
    return any(ord(ch) > 0x024F and ch.isalpha() for ch in s)


def get_nfo_lang_hint(path: Path) -> tuple[str | None, str | None]:
    suggested = None
    hint = None
    try:
        rel = to_media_rel(path)
        if rel.lower().startswith("anime/"):
            suggested = "jpn"
    except Exception:
        pass

    candidates = []
    for directory in (path.parent, path.parent.parent):
        if not directory.exists():
            continue
        for fname in ("movie.nfo", "tvshow.nfo"):
            p = directory / fname
            if p.is_file():
                candidates.append(p)
        ep_nfo = path.with_suffix(".nfo")
        if ep_nfo.is_file():
            candidates.append(ep_nfo)

    seen = set()
    for nfo in candidates:
        if nfo in seen:
            continue
        seen.add(nfo)
        try:
            root = ET.parse(nfo).getroot()
            title_el = root.find("title")
            orig_el = root.find("originaltitle")
            title = title_el.text.strip() if title_el is not None and title_el.text else ""
            orig = orig_el.text.strip() if orig_el is not None and orig_el.text else ""
            if not orig:
                continue
            if is_non_latin_script(orig):
                script_lang = detect_script_lang(orig)
                if script_lang and not suggested:
                    suggested = script_lang
                hint = f"originaltitle {orig!r} ({nfo.name})"
                break
            if title and normalize_title_cmp(orig) != normalize_title_cmp(title):
                hint = f"originaltitle {orig!r} != {title!r} ({nfo.name})"
                break
        except Exception:
            continue
    return suggested, hint


def diagnose_file(
    path: Path,
    native_canon: str | None = None,
    include_duration: bool = True,
    analyze_p7: bool = True,
) -> dict:
    suggested_lang, nfo_hint = get_nfo_lang_hint(path)
    effective_suggested = suggested_lang or "eng"
    active_lang = canonical_lang(native_canon) if native_canon else effective_suggested
    if not active_lang:
        active_lang = effective_suggested

    info = inspect_media(path)
    container_info = info.get("container", {})
    container_type = container_info.get("type") or path.suffix.lstrip(".").upper()
    container_props = container_info.get("properties", {})
    file_title = container_props.get("title") or ""

    tracks = info.get("tracks", [])
    atracks = [t for t in tracks if t["type"] == "audio"]
    stracks = [t for t in tracks if t["type"] == "subtitles"]
    vtracks = [t for t in tracks if t["type"] == "video"]

    duration = get_duration(path) if (include_duration or analyze_p7) else None
    if duration is None and vtracks:
        duration = parse_hms(vtracks[0].get("properties", {}).get("tag_duration"))

    hdr_info = get_mediainfo_video(path)
    if hdr_info["base_profile"] == "dv_p7" and analyze_p7:
        fel = analyze_p7_fel(path, hdr_info["bl_peak"], duration or 0.0)
        hdr_info.update(fel)
    elif hdr_info["base_profile"] == "dv_p7":
        hdr_info["reason"] = "Dolby Vision Profile 7 detected (scan/inspect for FEL complexity)"

    norm_audio = []
    for a_idx, t in enumerate(atracks):
        pr = t.get("properties", {})
        bps = 0
        try:
            bps = int(pr.get("tag_bps") or 0)
        except Exception:
            bps = 0
        norm_audio.append({
            "id": t["id"],
            "orig_audio_index": a_idx,
            "codec": t.get("codec", ""),
            "channels": pr.get("audio_channels"),
            "pid": pr.get("stream_id") or pr.get("number") if path.suffix.lower() in {".m2ts", ".mts", ".ts"} else None,
            "bps": bps,
            "language": (pr.get("language") or "und").lower(),
            "name": pr.get("track_name") or "",
            "default": bool(pr.get("default_track")),
            "forced": bool(pr.get("forced_track")),
            "commentary": bool(pr.get("flag_commentary")),
            "visual_impaired": bool(pr.get("flag_visual_impaired")),
        })

    norm_subs = []
    for t in stracks:
        pr = t.get("properties", {})
        norm_subs.append({
            "id": t["id"],
            "codec": t.get("codec", ""),
            "pid": pr.get("stream_id") or pr.get("number") if path.suffix.lower() in {".m2ts", ".mts", ".ts"} else None,
            "language": (pr.get("language") or "und").lower(),
            "name": pr.get("track_name") or "",
            "default": bool(pr.get("default_track")),
            "forced": bool(pr.get("forced_track")),
        })

    issues = []
    is_mkv = path.suffix.lower() == ".mkv"
    if not is_mkv:
        issues.append(f"Non-MKV container ({path.suffix.lower()}) — should be remuxed to MKV")

    if hdr_info.get("safe_auto"):
        issues.append(f"Dolby Vision Profile 7 ({hdr_info['label']}) — safe to convert to Profile 8.1")

    native_tracks = [
        t for t in atracks
        if canonical_lang(t.get("properties", {}).get("language")) == active_lang
    ]
    needs_reorder = False
    needs_flags = False
    missing_lang = False

    if not atracks:
        issues.append("No audio tracks detected")
    elif not native_tracks:
        missing_lang = True
        issues.append(f"No audio track tagged '{active_lang}' ({len(atracks)} audio track(s))")
    else:
        ranked_native = sorted(native_tracks, key=rank_audio)
        best = ranked_native[0]
        if atracks[0]["id"] != best["id"]:
            needs_reorder = True
            best_ch = best.get("properties", {}).get("audio_channels") or "?"
            cur_lang = atracks[0].get("properties", {}).get("language") or "und"
            issues.append(
                f"Track #1 is {cur_lang}/{atracks[0].get('codec')} instead of best {active_lang} "
                f"({best.get('codec')} {best_ch}ch, ID {best['id']})"
            )
        audio_flags_ok = (
            bool(atracks[0]["properties"].get("default_track"))
            and not bool(atracks[0]["properties"].get("forced_track"))
            and all(
                not bool(t["properties"].get("default_track"))
                and not bool(t["properties"].get("forced_track"))
                for t in atracks[1:]
            )
        )
        if not audio_flags_ok:
            needs_flags = True
            issues.append("Audio default/forced flags need fixing")

    if not subs_satisfy_policy(stracks, active_lang):
        needs_flags = True
        bad_subs = sum(
            1 for t in stracks
            if should_clear_sub(t, active_lang)
            and (t.get("properties", {}).get("default_track") or t.get("properties", {}).get("forced_track"))
        )
        issues.append(f"{bad_subs} subtitle track(s) have default/forced flags enabled")

    if not is_mkv:
        status = "needs_remux"
    elif needs_reorder:
        status = "needs_reorder"
    elif needs_flags:
        status = "needs_flags"
    elif hdr_info.get("safe_auto"):
        status = "needs_dovi"
    elif missing_lang:
        status = "missing_lang"
    else:
        status = "clean"

    st = path.stat()
    return {
        "rel_path": to_media_rel(path),
        "name": path.name,
        "container": container_type,
        "ext": path.suffix.lower(),
        "size": st.st_size,
        "duration": duration,
        "title": file_title,
        "status": status,
        "issues": issues,
        "hdr": hdr_info,
        "suggested_lang": effective_suggested,
        "active_lang": active_lang,
        "nfo_foreign_hint": nfo_hint,
        "audio_count": len(norm_audio),
        "sub_count": len(norm_subs),
        "audio_tracks": norm_audio,
        "subtitle_tracks": norm_subs,
    }


def parse_clpi_languages(m2ts_path: Path) -> dict[int, str]:
    candidates = [
        m2ts_path.parent.parent / "CLIPINF" / f"{m2ts_path.stem}.clpi",
        m2ts_path.parent.parent / "clipinf" / f"{m2ts_path.stem}.clpi",
    ]
    clpi = next((p for p in candidates if p.is_file()), None)
    if not clpi:
        return {}

    audio_types = {0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0xA1, 0xA2}
    pg_types = {0x90, 0x91}
    text_sub_types = {0x92}

    pid_langs: dict[int, str] = {}
    try:
        data = clpi.read_bytes()
        if len(data) < 20 or not data.startswith(b"HDMV"):
            return {}
        prog_info_addr = struct.unpack(">I", data[12:16])[0]
        if prog_info_addr == 0 or prog_info_addr + 6 > len(data):
            return {}
        pos = prog_info_addr + 4
        pos += 1
        num_progs = data[pos]
        pos += 1
        for _ in range(num_progs):
            if pos + 8 > len(data):
                break
            pos += 6
            num_streams = data[pos]
            pos += 2
            for _ in range(num_streams):
                if pos + 3 > len(data):
                    break
                pid = struct.unpack(">H", data[pos:pos + 2])[0]
                info_len = data[pos + 2]
                pos += 3
                info = data[pos:pos + info_len]
                pos += info_len
                if not info:
                    continue
                coding_type = info[0]
                raw_lang = b""
                if coding_type in audio_types and len(info) >= 5:
                    raw_lang = info[2:5]
                elif coding_type in pg_types and len(info) >= 4:
                    raw_lang = info[1:4]
                elif coding_type in text_sub_types and len(info) >= 5:
                    raw_lang = info[2:5]
                if len(raw_lang) == 3 and all(65 <= b <= 90 or 97 <= b <= 122 for b in raw_lang):
                    lang_str = raw_lang.decode("ascii").lower()
                    if lang_str != "und":
                        pid_langs[pid] = lang_str
    except Exception as e:
        log_msg(f"[WARN] Could not parse CLPI {clpi}: {e}")
        return {}
    return pid_langs


def remux_to_mkv_on_ssd(src: Path, out_mkv: Path, progress_cb=None) -> tuple[float, str]:
    orig_size = src.stat().st_size
    orig_dur = get_duration(src)
    ext = src.suffix.lower()

    clpi_langs: dict[int, str] = {}
    lang_args: list[str] = []
    if ext in {".m2ts", ".mts"}:
        clpi_langs = parse_clpi_languages(src)
        if clpi_langs:
            try:
                src_info = inspect_media(src)
                applied = 0
                for t in src_info.get("tracks", []):
                    pr = t.get("properties", {})
                    pid = pr.get("stream_id") or pr.get("number")
                    if pid in clpi_langs and not pr.get("language"):
                        lang_args += ["--language", f"{t['id']}:{clpi_langs[pid]}"]
                        applied += 1
                if applied:
                    log_msg(f"[CLPI] Applied {applied} language tags from BDMV CLIPINF for {src.name}")
            except Exception as e:
                log_msg(f"[WARN] Failed inspecting {src.name} for CLPI language tags: {e}")

    t0 = time.time()
    tool_used = "mkvmerge"
    cmd = ["mkvmerge", "-o", str(out_mkv)] + lang_args + [str(src)]
    rc, mkv_out = run_mkvmerge_with_progress(cmd, progress_cb=progress_cb)

    if rc not in (0, 1):
        if out_mkv.exists():
            out_mkv.unlink()
        mkv_err = mkv_out[-300:].strip()
        log_msg(f"[STAGE1-FALLBACK] mkvmerge failed on {src.name} ({mkv_err}); trying ffmpeg -c copy")
        tool_used = "ffmpeg"
        ff_cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(src),
            "-map", "0",
            "-c", "copy",
            "-max_muxing_queue_size", "4096",
            str(out_mkv),
        ]
        ff_proc = subprocess.run(ff_cmd, capture_output=True, text=True)
        if ff_proc.returncode != 0:
            if out_mkv.exists():
                out_mkv.unlink()
            raise RuntimeError(
                f"Both mkvmerge and ffmpeg failed remuxing {src.name}: "
                f"{(ff_proc.stderr or ff_proc.stdout or '')[-400:]}"
            )
        if progress_cb:
            progress_cb(100)

    t_stage1 = time.time() - t0
    if not out_mkv.exists():
        raise RuntimeError(f"Stage 1 MKV missing after {tool_used}: {out_mkv}")

    new_size = out_mkv.stat().st_size
    new_info = inspect_media(out_mkv)
    new_tracks = new_info.get("tracks", [])
    if not any(t["type"] in ("video", "audio") for t in new_tracks):
        raise RuntimeError(f"Stage 1 MKV has no video/audio tracks: {src.name}")

    min_ratio = 0.75 if ext in {".m2ts", ".mts", ".ts"} else 0.85
    if orig_size > 1024 * 1024 and new_size < orig_size * min_ratio:
        raise RuntimeError(f"Stage 1 MKV too small: {new_size} vs {orig_size}")

    new_dur = get_duration(out_mkv)
    dur_tol = 5.0 if ext in {".m2ts", ".mts", ".ts"} else 3.0
    if orig_dur and new_dur and abs(new_dur - orig_dur) > dur_tol:
        raise RuntimeError(f"Stage 1 duration mismatch: new={new_dur:.2f}s vs orig={orig_dur:.2f}s")

    return t_stage1, tool_used


def run_propedit_on_ssd(
    mkv_path: Path,
    atracks: list[dict],
    stracks: list[dict],
    native_canon: str,
    set_audio_flags: bool,
):
    cmd = ["mkvpropedit", str(mkv_path)]
    edits = 0
    if set_audio_flags and atracks:
        for idx in range(1, len(atracks) + 1):
            cmd += [
                "--edit", f"track:a{idx}",
                "--set", f"flag-default={1 if idx == 1 else 0}",
                "--set", "flag-forced=0",
            ]
            edits += 1
    for idx, st_track in enumerate(stracks, start=1):
        if should_clear_sub(st_track, native_canon):
            cmd += [
                "--edit", f"track:s{idx}",
                "--set", "flag-default=0",
                "--set", "flag-forced=0",
            ]
            edits += 1
    if edits == 0:
        return
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)

    new_info = inspect_media(mkv_path)
    new_a = [t for t in new_info["tracks"] if t["type"] == "audio"]
    new_s = [t for t in new_info["tracks"] if t["type"] == "subtitles"]
    if set_audio_flags and new_a:
        assert new_a[0]["properties"].get("default_track") is True
        assert not new_a[0]["properties"].get("forced_track")
        assert all(
            not t["properties"].get("default_track") and not t["properties"].get("forced_track")
            for t in new_a[1:]
        )
    assert subs_satisfy_policy(new_s, native_canon)


def rename_trickplay_if_present(old_path: Path, new_path: Path):
    if old_path == new_path:
        return
    old_tp = old_path.with_suffix(".trickplay")
    new_tp = new_path.with_suffix(".trickplay")
    if old_tp.is_dir() and not new_tp.exists():
        try:
            old_tp.rename(new_tp)
            log_msg(f"[TRICKPLAY] Renamed {old_tp.name} -> {new_tp.name}")
        except OSError as e:
            log_msg(f"[WARN] Could not rename trickplay {old_tp}: {e}")


def build_auto_track_args(desired_audio: list[dict], stracks: list[dict], native_canon: str) -> list[str]:
    args: list[str] = []
    for i, t in enumerate(desired_audio):
        tid = t["id"]
        args += ["--default-track-flag", f"{tid}:{'yes' if i == 0 else 'no'}"]
        args += ["--forced-display-flag", f"{tid}:no"]
    for st_track in stracks:
        sid = st_track["id"]
        pr = st_track.get("properties", {})
        if should_clear_sub(st_track, native_canon):
            args += ["--default-track-flag", f"{sid}:no", "--forced-display-flag", f"{sid}:no"]
        else:
            args += [
                "--default-track-flag", f"{sid}:{'yes' if pr.get('default_track') else 'no'}",
                "--forced-display-flag", f"{sid}:{'yes' if pr.get('forced_track') else 'no'}",
            ]
    return args


def handle_import(payload: dict) -> tuple[int, str]:
    ha_src = str(payload.get("source_path") or "")
    ha_dst = str(payload.get("destination_path") or "")
    transfer_mode = str(payload.get("transfer_mode") or "Copy")
    orig_lang_raw = str(payload.get("original_language") or "eng")
    series_type = str(payload.get("series_type") or "")
    title = str(payload.get("title") or "")

    native_canon = canonical_lang(orig_lang_raw) or "eng"

    src = translate_path(ha_src)
    dst = translate_path(ha_dst)

    if not src or not dst:
        log_msg(f"[DEFER-MOVE] Path outside allowed mounts: src={ha_src!r} dst={ha_dst!r}")
        return 200, "[MoveStatus] DeferMove\n"

    allowed_src_roots = (DOWNLOADS_COMPLETE_ROOT, DOWNLOADS_ROOT, MEDIA_ROOT)
    if not is_under(src, allowed_src_roots) or not is_under(dst, (MEDIA_ROOT,)):
        log_msg(f"[DEFER-MOVE] Path safety check rejected: src={src} dst={dst}")
        return 200, "[MoveStatus] DeferMove\n"

    if not src.exists() or not src.is_file():
        log_msg(f"[DEFER-MOVE] Source does not exist: {src}")
        return 200, "[MoveStatus] DeferMove\n"

    src_ext = src.suffix.lower()
    if src_ext != ".mkv" and src_ext not in REMUX_VIDEO_EXTS:
        log_msg(f"[DEFER-MOVE] Unsupported non-video extension ({src_ext}): {src.name}")
        return 200, "[MoveStatus] DeferMove\n"

    converted_to_mkv = src_ext != ".mkv"
    if converted_to_mkv:
        dst_final = dst.with_suffix(".mkv")
        ha_dst_final = str(PurePosixPath(ha_dst).with_suffix(".mkv"))
    else:
        dst_final = dst
        ha_dst_final = ha_dst

    if src.resolve() == dst_final.resolve():
        log_msg(f"[DEFER-MOVE] Source equals destination: {src}")
        return 200, "[MoveStatus] DeferMove\n"

    ensure_parent_dirs(dst_final)
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time() * 1000)}"
    scratch_stage1 = SCRATCH_ROOT / f"arr_stage1_{tag}.mkv"
    scratch_dovi = SCRATCH_ROOT / f"arr_dovi_{tag}.hevc"
    scratch_stage2 = SCRATCH_ROOT / f"arr_stage2_{tag}.mkv"
    dst_tmp = dst_final.with_name(f"{dst_final.name}.arr_tmp")

    for p_clean in (scratch_stage1, scratch_dovi, scratch_stage2, dst_tmp):
        p_clean.unlink(missing_ok=True)

    t_start = time.time()
    t_stage1 = 0.0
    t_stage2 = 0.0
    stage1_tool = ""
    reordered = False
    dovi_converted = False

    try:
        # ── Stage 1: Remux non-MKV containers into MKV on NVMe SSD ───────────
        if converted_to_mkv:
            t_stage1, stage1_tool = remux_to_mkv_on_ssd(src, scratch_stage1)
            work_mkv = scratch_stage1
        else:
            work_mkv = src

        # ── Stage 2: DoVi P7->P8.1 check + audio/subtitle track fix on SSD ───
        info = inspect_media(work_mkv)
        tracks = info.get("tracks", [])
        vtracks = [t for t in tracks if t["type"] == "video"]
        atracks = [t for t in tracks if t["type"] == "audio"]
        stracks = [t for t in tracks if t["type"] == "subtitles"]

        work_size = work_mkv.stat().st_size
        work_dur = get_duration(work_mkv)
        vdur = parse_hms(vtracks[0]["properties"].get("tag_duration")) if vtracks else None

        # Check Dolby Vision Profile 7
        hdr_info = get_mediainfo_video(work_mkv)
        do_dovi = False
        dovi_note = ""
        if AUTO_DOVI and hdr_info["base_profile"] == "dv_p7" and vtracks:
            fel = analyze_p7_fel(work_mkv, hdr_info["bl_peak"], work_dur or vdur or 0.0)
            if fel["safe_auto"]:
                do_dovi = True
                dovi_note = fel["label"]
            else:
                log_msg(f"[DOVI-SKIP] Keeping Profile 7 ({fel['reason']}) for {src.name}")

        native_tracks = [
            t for t in atracks
            if canonical_lang(t.get("properties", {}).get("language")) == native_canon
        ]
        non_native_tracks = [
            t for t in atracks
            if canonical_lang(t.get("properties", {}).get("language")) != native_canon
        ]

        ready_mkv = work_mkv
        action_desc = ""
        best_desc = "none"

        if do_dovi:
            t2 = time.time()
            conv_method = convert_dovi_hevc_on_ssd(
                work_mkv, scratch_dovi, "p81", vtracks[0]["id"], work_dur or vdur,
            )
            if native_tracks:
                ranked_native = sorted(native_tracks, key=rank_audio)
                best = ranked_native[0]
                best_desc = f"{best['codec']} {best['properties'].get('audio_channels')}ch ({native_canon})"
                desired_audio = ranked_native + non_native_tracks
                input1_args = build_auto_track_args(desired_audio, stracks, native_canon)
                a_ids = [t["id"] for t in desired_audio]
                if atracks[0]["id"] != best["id"]:
                    reordered = True
            else:
                a_ids = [t["id"] for t in atracks]
                input1_args = []
                for st_track in stracks:
                    if should_clear_sub(st_track, native_canon):
                        sid = st_track["id"]
                        input1_args += ["--default-track-flag", f"{sid}:no", "--forced-display-flag", f"{sid}:no"]
                best_desc = f"no {native_canon} audio ({len(atracks)} tracks)"

            s_ids = [t["id"] for t in stracks]
            mux_hevc_with_tracks_on_ssd(
                scratch_dovi, work_mkv, scratch_stage2,
                vtracks[0], hdr_info["fps"], input1_args, a_ids, s_ids,
                target_mode="p81",
            )
            scratch_dovi.unlink(missing_ok=True)
            if scratch_stage1.exists():
                scratch_stage1.unlink()

            new_size = scratch_stage2.stat().st_size
            assert new_size >= work_size * 0.70, f"DoVi output too small: {new_size} vs {work_size}"
            t_stage2 = time.time() - t2
            ready_mkv = scratch_stage2
            dovi_converted = True
            prefix = f"remux({stage1_tool})+" if converted_to_mkv else ""
            action_desc = f"{prefix}dovi-p81({conv_method})+{dovi_note}"

        elif not atracks:
            action_desc = f"remux({stage1_tool})+no-audio" if converted_to_mkv else "copy-no-audio"
        elif not native_tracks:
            subs_ok = subs_satisfy_policy(stracks, native_canon)
            single_a_needs_def = (
                len(atracks) == 1
                and (
                    not bool(atracks[0]["properties"].get("default_track"))
                    or bool(atracks[0]["properties"].get("forced_track"))
                )
            )
            if converted_to_mkv and (not subs_ok or single_a_needs_def):
                t2 = time.time()
                run_propedit_on_ssd(
                    work_mkv, atracks, stracks, native_canon,
                    set_audio_flags=single_a_needs_def,
                )
                t_stage2 = time.time() - t2
                action_desc = f"remux({stage1_tool})+propedit-nonative"
            elif converted_to_mkv:
                action_desc = f"remux({stage1_tool})+nonative"
            else:
                action_desc = "copy-nonative"
            best_desc = f"no {native_canon} audio ({len(atracks)} tracks)"
        else:
            ranked_native = sorted(native_tracks, key=rank_audio)
            best = ranked_native[0]
            best_desc = f"{best['codec']} {best['properties'].get('audio_channels')}ch ({native_canon})"

            audio_flags_ok = (
                bool(atracks[0]["properties"].get("default_track"))
                and not bool(atracks[0]["properties"].get("forced_track"))
                and all(
                    not bool(t["properties"].get("default_track"))
                    and not bool(t["properties"].get("forced_track"))
                    for t in atracks[1:]
                )
            )
            subs_ok = subs_satisfy_policy(stracks, native_canon)

            if atracks[0]["id"] != best["id"]:
                desired_audio = ranked_native + non_native_tracks
                v_ids = [t["id"] for t in vtracks]
                a_ids = [t["id"] for t in desired_audio]
                s_ids = [t["id"] for t in stracks]
                order_parts = [f"0:{tid}" for tid in (v_ids + a_ids + s_ids)]

                cmd = ["mkvmerge", "-o", str(scratch_stage2)]
                cmd += build_auto_track_args(desired_audio, stracks, native_canon)
                cmd += ["--track-order", ",".join(order_parts), str(work_mkv)]

                t2 = time.time()
                proc = subprocess.run(cmd, capture_output=True, text=True)
                t_stage2 = time.time() - t2
                if proc.returncode not in (0, 1):
                    raise RuntimeError(f"Stage 2 mkvmerge exit {proc.returncode}: {(proc.stderr or proc.stdout or '')[-400:]}")

                new_size = scratch_stage2.stat().st_size
                new_info = inspect_media(scratch_stage2)
                new_v = [t for t in new_info["tracks"] if t["type"] == "video"]
                new_a = [t for t in new_info["tracks"] if t["type"] == "audio"]
                new_s = [t for t in new_info["tracks"] if t["type"] == "subtitles"]
                new_dur = get_duration(scratch_stage2)

                assert len(new_v) == len(vtracks), f"video count mismatch: {len(new_v)} != {len(vtracks)}"
                assert len(new_a) == len(a_ids), f"audio count mismatch: {len(new_a)} != {len(a_ids)}"
                assert len(new_s) == len(s_ids), f"sub count mismatch: {len(new_s)} != {len(s_ids)}"
                assert canonical_lang(new_a[0]["properties"].get("language")) == native_canon, "audio #1 language mismatch"
                assert new_a[0]["properties"].get("default_track") is True, "audio #1 not default"
                assert not new_a[0]["properties"].get("forced_track"), "audio #1 forced"
                assert new_a[0]["codec"] == best["codec"], "audio #1 codec mismatch"
                assert new_a[0]["properties"].get("audio_channels") == best["properties"].get("audio_channels"), "audio #1 ch mismatch"
                assert all(
                    not t["properties"].get("default_track") and not t["properties"].get("forced_track")
                    for t in new_a[1:]
                ), "secondary audio active"
                assert subs_satisfy_policy(new_s, native_canon), "subtitle policy violated"
                if new_dur and (work_dur or vdur):
                    ref_ok = (work_dur and abs(new_dur - work_dur) < 3.0) or (vdur and abs(new_dur - vdur) < 2.5)
                    assert ref_ok, f"duration mismatch: new={new_dur:.2f} vs work={work_dur} vdur={vdur}"
                assert new_size >= work_size * 0.85, f"output too small: {new_size} vs {work_size}"

                if scratch_stage1.exists():
                    scratch_stage1.unlink()

                ready_mkv = scratch_stage2
                reordered = True
                action_desc = f"remux({stage1_tool})+reorder" if converted_to_mkv else "ssd-reorder"

            elif not (audio_flags_ok and subs_ok):
                t2 = time.time()
                if work_mkv == src:
                    copy_large(src, scratch_stage1)
                    work_mkv = scratch_stage1
                run_propedit_on_ssd(work_mkv, atracks, stracks, native_canon, set_audio_flags=True)
                t_stage2 = time.time() - t2
                ready_mkv = work_mkv
                action_desc = f"remux({stage1_tool})+propedit" if converted_to_mkv else "ssd-propedit"

            else:
                ready_mkv = work_mkv
                action_desc = f"remux({stage1_tool})+clean" if converted_to_mkv else "clean-copy"

        # ── Stage 3: Copy verified MKV from SSD to media array ───────────────
        t3 = time.time()
        expected_size = ready_mkv.stat().st_size
        copy_large(ready_mkv, dst_tmp)
        assert dst_tmp.stat().st_size == expected_size, "destination copy size mismatch"
        try:
            os.chown(dst_tmp, 99, 100)
        except OSError:
            pass
        os.chmod(dst_tmp, 0o664)
        os.replace(dst_tmp, dst_final)
        t_stage3 = time.time() - t3

        if transfer_mode.strip().lower() == "move":
            try:
                src.unlink()
            except OSError as e:
                log_msg(f"[WARN] Could not remove source after Move: {src}: {e}")

        move_status = "RenameRequested" if (converted_to_mkv or reordered or dovi_converted) else "MoveComplete"
        elapsed = time.time() - t_start
        log_msg(
            f"[{move_status.upper()}] {action_desc} {src.name} in {elapsed:.1f}s "
            f"(s1={t_stage1:.1f}s, s2={t_stage2:.1f}s, copy={t_stage3:.1f}s, "
            f"a1={best_desc}, kept {len(atracks)} audio, mode={transfer_mode}, "
            f"title={title!r}, type={series_type!r}) -> {ha_dst_final}"
        )
        return 200, f"[MediaFile] {ha_dst_final}\n[MoveStatus] {move_status}\n"

    except Exception as e:
        log_msg(f"[ERROR] Failed importing {ha_src} -> {ha_dst}: {e}")
        return 500, f"Error: {e}\n"
    finally:
        for p_clean in (dst_tmp, scratch_stage1, scratch_dovi, scratch_stage2):
            p_clean.unlink(missing_ok=True)


# ── WebUI Manual Fix & DoVi Executors ───────────────────────────────────────

def create_el_backup_for_file(path: Path, update_job_cb=None) -> Path:
    if path.suffix.lower() != ".mkv":
        raise ValueError("EL backup (.dovi) is only supported on MKV files.")
    archive_path = path.with_suffix(".dovi")
    if archive_path.is_file():
        return archive_path
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    if update_job_cb:
        update_job_cb("Creating .dovi EL backup...", 15)
    res = subprocess.run(
        ["dovi_convert", "backup", str(path), "--temp", str(SCRATCH_ROOT)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=str(path.parent),
    )
    if res.returncode != 0 or not archive_path.is_file():
        raise RuntimeError(f"dovi_convert backup failed: {(res.stdout or '')[-300:]} {(res.stderr or '')[-300:]}")
    try:
        os.chown(archive_path, 99, 100)
        os.chmod(archive_path, 0o664)
    except OSError:
        pass
    return archive_path


def execute_auto_fix_inplace(
    path: Path,
    native_canon: str,
    update_job_cb,
    dovi_mode: str = "auto",
    el_backup: bool = False,
) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    native_canon = canonical_lang(native_canon) or "eng"
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time() * 1000)}"
    scratch_s1 = SCRATCH_ROOT / f"webui_s1_{tag}.mkv"
    scratch_dovi = SCRATCH_ROOT / f"webui_dovi_{tag}.hevc"
    scratch_s2 = SCRATCH_ROOT / f"webui_s2_{tag}.mkv"
    is_mkv = path.suffix.lower() == ".mkv"
    dst_final = path if is_mkv else path.with_suffix(".mkv")
    dst_tmp = dst_final.with_name(f"{dst_final.name}.arr_tmp")

    for p_clean in (scratch_s1, scratch_dovi, scratch_s2, dst_tmp):
        p_clean.unlink(missing_ok=True)

    t0 = time.time()
    try:
        work_mkv = path
        notes: list[str] = []

        if not is_mkv:
            update_job_cb("Stage 1: Remuxing to MKV on SSD", 0)
            _, tool = remux_to_mkv_on_ssd(
                path, scratch_s1,
                progress_cb=lambda p: update_job_cb("Stage 1: Remuxing to MKV on SSD", p),
            )
            work_mkv = scratch_s1
            notes.append(f"remux({tool})")

        info = inspect_media(work_mkv)
        vtracks = [t for t in info["tracks"] if t["type"] == "video"]
        atracks = [t for t in info["tracks"] if t["type"] == "audio"]
        stracks = [t for t in info["tracks"] if t["type"] == "subtitles"]

        work_size = work_mkv.stat().st_size
        work_dur = get_duration(work_mkv)
        vdur = parse_hms(vtracks[0]["properties"].get("tag_duration")) if vtracks else None

        # Check DoVi conversion eligibility
        hdr_info = get_mediainfo_video(work_mkv)
        if hdr_info["base_profile"] == "dv_p7":
            fel = analyze_p7_fel(work_mkv, hdr_info["bl_peak"], work_dur or vdur or 0.0)
            hdr_info.update(fel)
        do_dovi = bool(vtracks) and should_auto_convert_dovi(hdr_info, dovi_mode)

        native_tracks = [
            t for t in atracks
            if canonical_lang(t.get("properties", {}).get("language")) == native_canon
        ]
        non_native_tracks = [
            t for t in atracks
            if canonical_lang(t.get("properties", {}).get("language")) != native_canon
        ]

        if do_dovi:
            if el_backup and is_mkv and not path.with_suffix(".dovi").is_file():
                create_el_backup_for_file(path, update_job_cb)
                notes.append(".dovi backup")

            update_job_cb("Converting DoVi P7 -> P8.1 on SSD", 0)
            conv_method = convert_dovi_hevc_on_ssd(
                work_mkv, scratch_dovi, "p81", vtracks[0]["id"], work_dur or vdur,
                progress_cb=lambda p: update_job_cb("Converting DoVi P7 -> P8.1 on SSD", p),
            )
            notes.append(f"DoVi P7->P8.1 ({conv_method})")

            if native_tracks:
                ranked = sorted(native_tracks, key=rank_audio)
                best = ranked[0]
                desired_audio = ranked + non_native_tracks
                input1_args = build_auto_track_args(desired_audio, stracks, native_canon)
                a_ids = [t["id"] for t in desired_audio]
                if atracks[0]["id"] != best["id"]:
                    notes.append(f"promoted {best['codec']} {best['properties'].get('audio_channels')}ch ({native_canon})")
            else:
                a_ids = [t["id"] for t in atracks]
                input1_args = []
                for st_track in stracks:
                    if should_clear_sub(st_track, native_canon):
                        sid = st_track["id"]
                        input1_args += ["--default-track-flag", f"{sid}:no", "--forced-display-flag", f"{sid}:no"]

            s_ids = [t["id"] for t in stracks]
            update_job_cb("Muxing P8.1 MKV + tracks on SSD", 0)
            mux_hevc_with_tracks_on_ssd(
                scratch_dovi, work_mkv, scratch_s2,
                vtracks[0], hdr_info["fps"], input1_args, a_ids, s_ids,
                target_mode="p81",
                progress_cb=lambda p: update_job_cb("Muxing P8.1 MKV + tracks on SSD", p),
            )
            scratch_dovi.unlink(missing_ok=True)
            if scratch_s1.exists():
                scratch_s1.unlink()

            new_size = scratch_s2.stat().st_size
            assert new_size >= work_size * 0.70, f"DoVi output too small: {new_size} vs {work_size}"

            update_job_cb("Copying MKV to media array", 0)
            copy_large_with_progress(
                scratch_s2, dst_tmp,
                progress_cb=lambda p: update_job_cb("Copying MKV to media array", p),
            )
            assert dst_tmp.stat().st_size == new_size, "destination copy size mismatch"
            try:
                os.chown(dst_tmp, 99, 100)
            except OSError:
                pass
            os.chmod(dst_tmp, 0o664)
            os.replace(dst_tmp, dst_final)
            if not is_mkv:
                rename_trickplay_if_present(path, dst_final)
                path.unlink()

            elapsed = time.time() - t0
            summary = ", ".join(notes)
            log_msg(f"[WEBUI-AUTO-DOVI] {path.name} -> {dst_final.name} in {elapsed:.1f}s ({summary})")
            return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(dst_final)}

        # Non-DoVi path (or DoVi skipped)
        if not is_mkv:
            ready_mkv = scratch_s1
            if not atracks:
                notes.append("no audio")
            elif not native_tracks:
                subs_ok = subs_satisfy_policy(stracks, native_canon)
                single_def = (
                    len(atracks) == 1
                    and (not atracks[0]["properties"].get("default_track") or atracks[0]["properties"].get("forced_track"))
                )
                if not subs_ok or single_def:
                    run_propedit_on_ssd(scratch_s1, atracks, stracks, native_canon, set_audio_flags=single_def)
                    notes.append("propedit flags (no matching lang)")
                else:
                    notes.append(f"no {native_canon} audio")
            else:
                ranked = sorted(native_tracks, key=rank_audio)
                best = ranked[0]
                if atracks[0]["id"] != best["id"]:
                    desired_audio = ranked + non_native_tracks
                    v_ids = [t["id"] for t in vtracks]
                    a_ids = [t["id"] for t in desired_audio]
                    s_ids = [t["id"] for t in stracks]
                    order_parts = [f"0:{tid}" for tid in (v_ids + a_ids + s_ids)]
                    cmd = ["mkvmerge", "-o", str(scratch_s2)]
                    cmd += build_auto_track_args(desired_audio, stracks, native_canon)
                    cmd += ["--track-order", ",".join(order_parts), str(scratch_s1)]
                    rc, out_tail = run_mkvmerge_with_progress(
                        cmd,
                        progress_cb=lambda p: update_job_cb("Stage 2: Reordering tracks on SSD", p),
                    )
                    if rc not in (0, 1):
                        raise RuntimeError(f"Stage 2 mkvmerge exit {rc}: {out_tail[-400:]}")
                    new_info = inspect_media(scratch_s2)
                    new_a = [t for t in new_info["tracks"] if t["type"] == "audio"]
                    new_s = [t for t in new_info["tracks"] if t["type"] == "subtitles"]
                    assert len(new_a) == len(a_ids) and len(new_s) == len(s_ids)
                    assert new_a[0]["properties"].get("default_track") is True
                    assert subs_satisfy_policy(new_s, native_canon)
                    if scratch_s1.exists():
                        scratch_s1.unlink()
                    ready_mkv = scratch_s2
                    notes.append(f"promoted {best['codec']} {best['properties'].get('audio_channels')}ch ({native_canon})")
                else:
                    run_propedit_on_ssd(scratch_s1, atracks, stracks, native_canon, set_audio_flags=True)
                    notes.append(f"flags fixed ({native_canon} already #1)")

            expected_size = ready_mkv.stat().st_size
            update_job_cb("Stage 3: Copying MKV to media array", 0)
            copy_large_with_progress(
                ready_mkv, dst_tmp,
                progress_cb=lambda p: update_job_cb("Stage 3: Copying MKV to media array", p),
            )
            assert dst_tmp.stat().st_size == expected_size, "destination copy size mismatch"
            try:
                os.chown(dst_tmp, 99, 100)
            except OSError:
                pass
            os.chmod(dst_tmp, 0o664)
            os.replace(dst_tmp, dst_final)
            rename_trickplay_if_present(path, dst_final)
            path.unlink()

            elapsed = time.time() - t0
            summary = f"Converted to MKV ({', '.join(notes)})"
            log_msg(f"[WEBUI-AUTO] {path.name} -> {dst_final.name} in {elapsed:.1f}s ({', '.join(notes)})")
            return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(dst_final)}

        # Already MKV & no DoVi conversion
        if not atracks:
            return {"status": "skipped_clean", "summary": "No audio tracks", "output_rel_path": to_media_rel(path)}

        if not native_tracks:
            if not subs_satisfy_policy(stracks, native_canon):
                update_job_cb("Updating subtitle flags in-place", 50)
                run_propedit_on_ssd(path, atracks, stracks, native_canon, set_audio_flags=False)
                update_job_cb("Done", 100)
                log_msg(f"[WEBUI-AUTO] propedit subs {path.name} (no {native_canon} audio)")
                return {
                    "status": "completed",
                    "summary": f"Cleared subtitle flags in-place (no {native_canon} audio track)",
                    "output_rel_path": to_media_rel(path),
                }
            skip_reason = f"No matching {native_canon} track; left untouched"
            if hdr_info.get("profile") == "dv_p7_fel_complex":
                skip_reason += " (Complex FEL kept as P7)"
            return {"status": "skipped_clean", "summary": skip_reason, "output_rel_path": to_media_rel(path)}

        ranked = sorted(native_tracks, key=rank_audio)
        best = ranked[0]
        audio_flags_ok = (
            bool(atracks[0]["properties"].get("default_track"))
            and not bool(atracks[0]["properties"].get("forced_track"))
            and all(
                not bool(t["properties"].get("default_track"))
                and not bool(t["properties"].get("forced_track"))
                for t in atracks[1:]
            )
        )
        subs_ok = subs_satisfy_policy(stracks, native_canon)

        if atracks[0]["id"] == best["id"] and audio_flags_ok and subs_ok:
            msg = "Already clean"
            if hdr_info.get("profile") == "dv_p7_fel_complex":
                msg = "Tracks clean (Complex FEL kept as P7)"
            return {"status": "skipped_clean", "summary": msg, "output_rel_path": to_media_rel(path)}

        if atracks[0]["id"] == best["id"]:
            update_job_cb("Updating MKV flags in-place", 50)
            run_propedit_on_ssd(path, atracks, stracks, native_canon, set_audio_flags=True)
            update_job_cb("Done", 100)
            elapsed = time.time() - t0
            summary = f"Updated flags in-place ({best['codec']} {best['properties'].get('audio_channels')}ch {native_canon})"
            log_msg(f"[WEBUI-AUTO] propedit {path.name} in {elapsed:.1f}s ({summary})")
            return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(path)}

        desired_audio = ranked + non_native_tracks
        v_ids = [t["id"] for t in vtracks]
        a_ids = [t["id"] for t in desired_audio]
        s_ids = [t["id"] for t in stracks]
        order_parts = [f"0:{tid}" for tid in (v_ids + a_ids + s_ids)]

        cmd = ["mkvmerge", "-o", str(scratch_s2)]
        cmd += build_auto_track_args(desired_audio, stracks, native_canon)
        cmd += ["--track-order", ",".join(order_parts), str(path)]

        update_job_cb("Stage 1/2: Reordering tracks on SSD", 0)
        rc, out_tail = run_mkvmerge_with_progress(
            cmd,
            progress_cb=lambda p: update_job_cb("Stage 1/2: Reordering tracks on SSD", p),
        )
        if rc not in (0, 1):
            raise RuntimeError(f"mkvmerge exit {rc}: {out_tail[-400:]}")

        new_size = scratch_s2.stat().st_size
        new_info = inspect_media(scratch_s2)
        new_v = [t for t in new_info["tracks"] if t["type"] == "video"]
        new_a = [t for t in new_info["tracks"] if t["type"] == "audio"]
        new_s = [t for t in new_info["tracks"] if t["type"] == "subtitles"]
        new_dur = get_duration(scratch_s2)

        assert len(new_v) == len(vtracks), f"video count mismatch: {len(new_v)} != {len(vtracks)}"
        assert len(new_a) == len(a_ids), f"audio count mismatch: {len(new_a)} != {len(a_ids)}"
        assert len(new_s) == len(s_ids), f"sub count mismatch: {len(new_s)} != {len(s_ids)}"
        assert canonical_lang(new_a[0]["properties"].get("language")) == native_canon
        assert new_a[0]["properties"].get("default_track") is True
        assert all(
            not t["properties"].get("default_track") and not t["properties"].get("forced_track")
            for t in new_a[1:]
        )
        assert subs_satisfy_policy(new_s, native_canon)
        if new_dur and (work_dur or vdur):
            ref_ok = (work_dur and abs(new_dur - work_dur) < 3.0) or (vdur and abs(new_dur - vdur) < 2.5)
            assert ref_ok, f"duration mismatch: new={new_dur:.2f} vs work={work_dur} vdur={vdur}"
        assert new_size >= work_size * 0.85, f"output too small: {new_size} vs {work_size}"

        update_job_cb("Stage 2/2: Copying MKV to media array", 0)
        copy_large_with_progress(
            scratch_s2, dst_tmp,
            progress_cb=lambda p: update_job_cb("Stage 2/2: Copying MKV to media array", p),
        )
        assert dst_tmp.stat().st_size == new_size, "destination copy size mismatch"
        try:
            os.chown(dst_tmp, 99, 100)
        except OSError:
            pass
        os.chmod(dst_tmp, 0o664)
        os.replace(dst_tmp, dst_final)

        elapsed = time.time() - t0
        summary = f"Reordered to {best['codec']} {best['properties'].get('audio_channels')}ch ({native_canon})"
        log_msg(f"[WEBUI-AUTO] remux {path.name} in {elapsed:.1f}s ({summary})")
        return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(dst_final)}
    finally:
        for p_clean in (scratch_s1, scratch_dovi, scratch_s2, dst_tmp):
            p_clean.unlink(missing_ok=True)


def execute_custom_fix_inplace(path: Path, spec: dict, update_job_cb) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    info = inspect_media(path)
    tracks = info.get("tracks", [])
    orig_v = [t for t in tracks if t["type"] == "video"]
    orig_a = [t for t in tracks if t["type"] == "audio"]
    orig_s = [t for t in tracks if t["type"] == "subtitles"]
    orig_a_ids = {t["id"] for t in orig_a}
    orig_s_ids = {t["id"] for t in orig_s}

    spec_a = spec.get("audio_tracks")
    spec_s = spec.get("subtitle_tracks")
    dovi_action = str(spec.get("dovi_action") or "keep").strip().lower()
    el_backup = bool(spec.get("el_backup"))
    if dovi_action not in ("keep", "p81", "hdr10"):
        raise ValueError(f"Invalid dovi_action: {dovi_action}")

    if spec_a is None:
        spec_a = [{"id": t["id"], "keep": True} for t in orig_a]
    if spec_s is None:
        spec_s = [{"id": t["id"], "keep": True} for t in orig_s]

    for item in spec_a:
        if item["id"] not in orig_a_ids:
            raise ValueError(f"Unknown audio track id: {item['id']}")
    for item in spec_s:
        if item["id"] not in orig_s_ids:
            raise ValueError(f"Unknown subtitle track id: {item['id']}")

    kept_a = [item for item in spec_a if item.get("keep", True)]
    kept_s = [item for item in spec_s if item.get("keep", True)]

    if orig_a and not kept_a:
        raise ValueError("Cannot drop all audio tracks; keep at least 1 audio track.")

    is_mkv = path.suffix.lower() == ".mkv"
    same_a_order = len(kept_a) == len(orig_a) and [x["id"] for x in kept_a] == [t["id"] for t in orig_a]
    same_s_order = len(kept_s) == len(orig_s) and [x["id"] for x in kept_s] == [t["id"] for t in orig_s]
    all_kept = len(kept_a) == len(orig_a) and len(kept_s) == len(orig_s)

    t0 = time.time()

    # Fast in-place mkvpropedit path (only when video stream is kept untouched)
    if dovi_action == "keep" and is_mkv and all_kept and same_a_order and same_s_order:
        update_job_cb("Applying track metadata in-place (mkvpropedit)", 50)
        cmd = ["mkvpropedit", str(path)]
        if "title" in spec and spec["title"] is not None:
            cmd += ["--edit", "info", "--set", f"title={spec['title']}"]
        for idx, item in enumerate(kept_a, start=1):
            lang = normalize_lang_code(item.get("language"))
            name = str(item.get("name") or "")
            cmd += [
                "--edit", f"track:a{idx}",
                "--set", f"language={lang}",
                "--set", f"name={name}",
                "--set", f"flag-default={1 if item.get('default') else 0}",
                "--set", f"flag-forced={1 if item.get('forced') else 0}",
                "--set", f"flag-commentary={1 if item.get('commentary') else 0}",
            ]
        for idx, item in enumerate(kept_s, start=1):
            lang = normalize_lang_code(item.get("language"))
            name = str(item.get("name") or "")
            cmd += [
                "--edit", f"track:s{idx}",
                "--set", f"language={lang}",
                "--set", f"name={name}",
                "--set", f"flag-default={1 if item.get('default') else 0}",
                "--set", f"flag-forced={1 if item.get('forced') else 0}",
            ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
        update_job_cb("Done", 100)
        elapsed = time.time() - t0
        summary = f"Updated metadata in-place via mkvpropedit ({elapsed:.1f}s)"
        log_msg(f"[WEBUI-CUSTOM-PROPEDIT] {path.name} in {elapsed:.1f}s ({len(kept_a)} audio, {len(kept_s)} subs)")
        return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(path)}

    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time() * 1000)}"
    scratch_s1 = SCRATCH_ROOT / f"webui_custom_s1_{tag}.mkv"
    scratch_dovi = SCRATCH_ROOT / f"webui_custom_dovi_{tag}.hevc"
    scratch_out = SCRATCH_ROOT / f"webui_custom_{tag}.mkv"
    dst_final = path.with_suffix(".mkv")
    dst_tmp = dst_final.with_name(f"{dst_final.name}.arr_tmp")

    for p_clean in (scratch_s1, scratch_dovi, scratch_out, dst_tmp):
        p_clean.unlink(missing_ok=True)

    try:
        orig_size = path.stat().st_size
        orig_dur = get_duration(path)

        def build_input_track_args(use_a_items: list[dict], use_s_items: list[dict]) -> list[str]:
            c: list[str] = []
            if use_a_items:
                c += ["--audio-tracks", ",".join(str(x["id"]) for x in use_a_items)]
            else:
                c += ["--no-audio"]
            if use_s_items:
                c += ["--subtitle-tracks", ",".join(str(x["id"]) for x in use_s_items)]
            else:
                c += ["--no-subtitles"]
            for item in use_a_items:
                tid = item["id"]
                c += [
                    "--language", f"{tid}:{normalize_lang_code(item.get('language'))}",
                    "--track-name", f"{tid}:{str(item.get('name') or '')}",
                    "--default-track-flag", f"{tid}:{'yes' if item.get('default') else 'no'}",
                    "--forced-display-flag", f"{tid}:{'yes' if item.get('forced') else 'no'}",
                    "--commentary-flag", f"{tid}:{'yes' if item.get('commentary') else 'no'}",
                ]
            for item in use_s_items:
                tid = item["id"]
                c += [
                    "--language", f"{tid}:{normalize_lang_code(item.get('language'))}",
                    "--track-name", f"{tid}:{str(item.get('name') or '')}",
                    "--default-track-flag", f"{tid}:{'yes' if item.get('default') else 'no'}",
                    "--forced-display-flag", f"{tid}:{'yes' if item.get('forced') else 'no'}",
                ]
            return c

        if dovi_action in ("p81", "hdr10"):
            if not orig_v:
                raise ValueError("File has no video track to convert.")
            work_mkv = path
            if not is_mkv:
                update_job_cb("Stage 1/3: Remuxing to MKV on SSD", 0)
                remux_to_mkv_on_ssd(
                    path, scratch_s1,
                    progress_cb=lambda p: update_job_cb("Stage 1/3: Remuxing to MKV on SSD", p),
                )
                work_mkv = scratch_s1
                # Re-map track IDs if container conversion changed them
                w_info = inspect_media(work_mkv)
                w_v = [t for t in w_info["tracks"] if t["type"] == "video"]
                w_a = [t for t in w_info["tracks"] if t["type"] == "audio"]
                w_s = [t for t in w_info["tracks"] if t["type"] == "subtitles"]
                orig_a_pos = {t["id"]: idx for idx, t in enumerate(orig_a)}
                orig_s_pos = {t["id"]: idx for idx, t in enumerate(orig_s)}
                use_a = [{**x, "id": w_a[orig_a_pos[x["id"]]]["id"]} for x in kept_a if orig_a_pos[x["id"]] < len(w_a)]
                use_s = [{**x, "id": w_s[orig_s_pos[x["id"]]]["id"]} for x in kept_s if orig_s_pos[x["id"]] < len(w_s)]
                use_vtrack = w_v[0]
            else:
                use_a = kept_a
                use_s = kept_s
                use_vtrack = orig_v[0]

            if el_backup and is_mkv and not path.with_suffix(".dovi").is_file():
                create_el_backup_for_file(path, update_job_cb)

            hdr_info = get_mediainfo_video(work_mkv)
            label_target = "Profile 8.1" if dovi_action == "p81" else "HDR10"
            update_job_cb(f"Converting DoVi -> {label_target} on SSD", 0)
            conv_method = convert_dovi_hevc_on_ssd(
                work_mkv, scratch_dovi, dovi_action, use_vtrack["id"], orig_dur,
                progress_cb=lambda p: update_job_cb(f"Converting DoVi -> {label_target} on SSD", p),
            )
            input1_args = build_input_track_args(use_a, use_s)
            update_job_cb(f"Muxing {label_target} MKV + custom tracks on SSD", 0)
            mux_hevc_with_tracks_on_ssd(
                scratch_dovi, work_mkv, scratch_out,
                use_vtrack, hdr_info["fps"], input1_args,
                [x["id"] for x in use_a], [x["id"] for x in use_s],
                target_mode=dovi_action,
                title=spec.get("title") if "title" in spec else None,
                progress_cb=lambda p: update_job_cb(f"Muxing {label_target} MKV + custom tracks on SSD", p),
            )
            scratch_dovi.unlink(missing_ok=True)
            if scratch_s1.exists():
                scratch_s1.unlink()
            dovi_summary_prefix = f"DoVi->{label_target}({conv_method}), "
        else:
            v_ids = [t["id"] for t in orig_v]
            dovi_summary_prefix = ""

            def build_custom_cmd(src_path: Path, use_a_items: list[dict], use_s_items: list[dict], use_v_ids: list[int]) -> list[str]:
                c = ["mkvmerge", "-o", str(scratch_out)]
                if "title" in spec and spec["title"] is not None:
                    c += ["--title", str(spec["title"])]
                c += build_input_track_args(use_a_items, use_s_items)
                order = [f"0:{tid}" for tid in (use_v_ids + [x["id"] for x in use_a_items] + [x["id"] for x in use_s_items])]
                if order:
                    c += ["--track-order", ",".join(order)]
                c.append(str(src_path))
                return c

            update_job_cb("Stage 1/2: Remuxing custom track layout on SSD", 0)
            cmd = build_custom_cmd(path, kept_a, kept_s, v_ids)
            rc, out_tail = run_mkvmerge_with_progress(
                cmd,
                progress_cb=lambda p: update_job_cb("Stage 1/2: Remuxing custom track layout on SSD", p),
            )

            if rc not in (0, 1) and not is_mkv:
                if scratch_out.exists():
                    scratch_out.unlink()
                log_msg(f"[WEBUI-CUSTOM-FALLBACK] mkvmerge failed on {path.name}; trying ffmpeg -c copy stage 1")
                update_job_cb("Stage 1/2: Converting container with ffmpeg", 10)
                ff_proc = subprocess.run(
                    [
                        "ffmpeg", "-y", "-v", "error",
                        "-i", str(path), "-map", "0", "-c", "copy",
                        "-max_muxing_queue_size", "4096", str(scratch_s1),
                    ],
                    capture_output=True, text=True,
                )
                if ff_proc.returncode != 0:
                    raise RuntimeError(f"Both mkvmerge and ffmpeg failed: {(ff_proc.stderr or '')[-400:]}")
                s1_info = inspect_media(scratch_s1)
                s1_v = [t["id"] for t in s1_info["tracks"] if t["type"] == "video"]
                s1_a_list = [t for t in s1_info["tracks"] if t["type"] == "audio"]
                s1_s_list = [t for t in s1_info["tracks"] if t["type"] == "subtitles"]
                orig_a_pos = {t["id"]: idx for idx, t in enumerate(orig_a)}
                orig_s_pos = {t["id"]: idx for idx, t in enumerate(orig_s)}
                mapped_a = [{**item, "id": s1_a_list[orig_a_pos[item["id"]]]["id"]} for item in kept_a if orig_a_pos[item["id"]] < len(s1_a_list)]
                mapped_s = [{**item, "id": s1_s_list[orig_s_pos[item["id"]]]["id"]} for item in kept_s if orig_s_pos[item["id"]] < len(s1_s_list)]
                cmd2 = build_custom_cmd(scratch_s1, mapped_a, mapped_s, s1_v)
                rc, out_tail = run_mkvmerge_with_progress(
                    cmd2,
                    progress_cb=lambda p: update_job_cb("Stage 1/2: Remuxing custom track layout on SSD", p),
                )
                if scratch_s1.exists():
                    scratch_s1.unlink()

            if rc not in (0, 1):
                raise RuntimeError(f"mkvmerge exit {rc}: {out_tail[-400:]}")

        new_size = scratch_out.stat().st_size
        new_info = inspect_media(scratch_out)
        new_a = [t for t in new_info["tracks"] if t["type"] == "audio"]
        new_s = [t for t in new_info["tracks"] if t["type"] == "subtitles"]
        assert len(new_a) == len(kept_a), f"audio count mismatch: {len(new_a)} != {len(kept_a)}"
        assert len(new_s) == len(kept_s), f"sub count mismatch: {len(new_s)} != {len(kept_s)}"
        for i, item in enumerate(kept_a):
            assert bool(new_a[i]["properties"].get("default_track")) == bool(item.get("default")), f"audio #{i+1} default mismatch"
            assert bool(new_a[i]["properties"].get("forced_track")) == bool(item.get("forced")), f"audio #{i+1} forced mismatch"

        new_dur = get_duration(scratch_out)
        if orig_dur and new_dur and abs(new_dur - orig_dur) > 5.0:
            raise RuntimeError(f"Duration mismatch: new={new_dur:.2f}s vs orig={orig_dur:.2f}s")
        if all_kept and orig_size > 1024 * 1024:
            min_ratio = 0.70 if dovi_action != "keep" else (0.75 if not is_mkv else 0.85)
            if new_size < orig_size * min_ratio:
                raise RuntimeError(f"Output too small: {new_size} vs {orig_size}")

        update_job_cb("Copying MKV to media array", 0)
        copy_large_with_progress(
            scratch_out, dst_tmp,
            progress_cb=lambda p: update_job_cb("Copying MKV to media array", p),
        )
        assert dst_tmp.stat().st_size == new_size, "destination copy size mismatch"
        try:
            os.chown(dst_tmp, 99, 100)
        except OSError:
            pass
        os.chmod(dst_tmp, 0o664)
        os.replace(dst_tmp, dst_final)

        if dst_final != path:
            rename_trickplay_if_present(path, dst_final)
            path.unlink()

        elapsed = time.time() - t0
        a1_desc = ""
        if new_a:
            p0 = new_a[0]["properties"]
            a1_desc = f", #1={p0.get('language')}/{new_a[0]['codec']}"
        summary = f"{dovi_summary_prefix}Remuxed to MKV ({len(new_a)} audio, {len(new_s)} subs{a1_desc})"
        log_msg(f"[WEBUI-CUSTOM-REMUX] {path.name} -> {dst_final.name} in {elapsed:.1f}s ({summary})")
        return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(dst_final)}
    finally:
        for p_clean in (scratch_s1, scratch_dovi, scratch_out, dst_tmp):
            p_clean.unlink(missing_ok=True)


def execute_dovi_inspect(path: Path, update_job_cb) -> dict:
    """
    Full frame-by-frame RPU inspection on NVMe scratch. Updates DEEP_INSPECT_CACHE.
    """
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    hdr = get_mediainfo_video(path)
    if hdr["base_profile"] != "dv_p7":
        return {
            "status": "skipped_clean",
            "summary": f"Not Profile 7 ({hdr['label']})",
            "output_rel_path": to_media_rel(path),
        }

    info = inspect_media(path)
    vtracks = [t for t in info.get("tracks", []) if t["type"] == "video"]
    dur_sec = get_duration(path) or 0.0
    bl_peak = hdr["bl_peak"]
    threshold = bl_peak + 50

    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time() * 1000)}"
    temp_rpu = SCRATCH_ROOT / f"inspect_{tag}.rpu"
    temp_json = SCRATCH_ROOT / f"inspect_{tag}.json"
    raw_hevc = SCRATCH_ROOT / f"inspect_{tag}.hevc"

    t0 = time.time()
    try:
        update_job_cb("Deep RPU Inspect: Extracting full RPU stream", 0)
        ff_cmd = [
            "ffmpeg", "-y", "-v", "error", "-nostats", "-progress", "pipe:2",
            "-i", str(path), "-map", "0:v:0", "-c:v", "copy",
            "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-",
        ]
        ff_errs: list[str] = []
        ff_proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        dv_proc = subprocess.Popen(
            ["dovi_tool", "extract-rpu", "-", "-o", str(temp_rpu)],
            stdin=ff_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        ff_proc.stdout.close()
        t_err = threading.Thread(
            target=_read_ffmpeg_progress,
            args=(ff_proc.stderr, dur_sec, ff_errs, lambda p: update_job_cb("Deep RPU Inspect: Extracting full RPU stream", int(p * 0.8))),
            daemon=True,
        )
        t_err.start()
        dv_proc.communicate()
        ff_rc = ff_proc.wait()
        t_err.join(timeout=5)

        if ff_rc != 0 or dv_proc.returncode != 0 or not temp_rpu.is_file() or temp_rpu.stat().st_size == 0:
            temp_rpu.unlink(missing_ok=True)
            if path.suffix.lower() == ".mkv" and vtracks:
                update_job_cb("Deep RPU Inspect: Safe extraction fallback", 20)
                rc, _ = run_mkvmerge_with_progress(
                    ["mkvextract", str(path), "tracks", f"{vtracks[0]['id']}:{raw_hevc}"],
                    progress_cb=lambda p: update_job_cb("Deep RPU Inspect: Safe extraction fallback", 20 + int(p * 0.5)),
                )
                if rc not in (0, 1) or not raw_hevc.is_file():
                    raise RuntimeError("Deep inspect mkvextract fallback failed")
                subprocess.run(
                    ["dovi_tool", "extract-rpu", str(raw_hevc), "-o", str(temp_rpu)],
                    check=True, capture_output=True, stdin=subprocess.DEVNULL,
                )
                raw_hevc.unlink(missing_ok=True)
            else:
                raise RuntimeError("Deep inspect RPU extraction failed")

        update_job_cb("Deep RPU Inspect: Exporting & analyzing RPU JSON", 85)
        subprocess.run(
            ["dovi_tool", "export", "-i", temp_rpu.name, "-d", f"all={temp_json.name}"],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, cwd=str(SCRATCH_ROOT),
        )
        temp_rpu.unlink(missing_ok=True)

        is_mel = False
        max_pq = 0
        frame_entries = 0
        with temp_json.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not is_mel and ('"el_type":"MEL"' in line or '"el_type": "MEL"' in line):
                    is_mel = True
                if "max_pq" in line:
                    m = re.search(r'"max_pq"\s*:\s*(\d+)', line)
                    if m:
                        frame_entries += 1
                        v = int(m.group(1))
                        if v > max_pq:
                            max_pq = v

        peak_l1_nits = pq_to_nits(max_pq) if max_pq > 0 else 0
        if is_mel:
            verdict_dict = {
                "profile": "dv_p7_mel",
                "label": "DV P7 MEL",
                "verdict": "SAFE",
                "safe_auto": True,
                "convertible": True,
                "reason": f"Deep RPU Inspect: MEL confirmed ({frame_entries} L1 entries)",
                "peak_l1_nits": peak_l1_nits or None,
                "deep_inspected": True,
            }
        elif peak_l1_nits > threshold:
            verdict_dict = {
                "profile": "dv_p7_fel_complex",
                "label": "DV P7 Complex FEL",
                "verdict": "COMPLEX",
                "safe_auto": False,
                "convertible": True,
                "reason": f"Deep RPU Inspect: Active FEL expansion (peak L1 {peak_l1_nits} nits > BL {bl_peak} nits across {frame_entries} entries)",
                "peak_l1_nits": peak_l1_nits,
                "deep_inspected": True,
            }
        else:
            verdict_dict = {
                "profile": "dv_p7_fel_simple",
                "label": "DV P7 Simple FEL",
                "verdict": "SAFE",
                "safe_auto": True,
                "convertible": True,
                "reason": f"Deep RPU Inspect: No brightness expansion (peak L1 {peak_l1_nits} nits <= BL {bl_peak} nits across {frame_entries} entries)",
                "peak_l1_nits": peak_l1_nits,
                "deep_inspected": True,
            }

        with CACHE_LOCK:
            DEEP_INSPECT_CACHE[cache_key_for_file(path)] = verdict_dict

        elapsed = time.time() - t0
        summary = f"{verdict_dict['label']} — {verdict_dict['reason']}"
        log_msg(f"[WEBUI-DOVI-INSPECT] {path.name} in {elapsed:.1f}s -> {summary}")
        return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(path)}
    finally:
        for p_clean in (temp_rpu, temp_json, raw_hevc):
            p_clean.unlink(missing_ok=True)


def execute_dovi_backup(path: Path, update_job_cb) -> dict:
    t0 = time.time()
    archive = create_el_backup_for_file(path, update_job_cb)
    sz_mb = archive.stat().st_size / (1024 ** 2)
    elapsed = time.time() - t0
    summary = f"EL backup ready: {archive.name} ({sz_mb:.1f} MiB)"
    log_msg(f"[WEBUI-DOVI-BACKUP] {path.name} in {elapsed:.1f}s -> {summary}")
    return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(path)}


def execute_dovi_restore(path: Path, update_job_cb) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    archive = path.with_suffix(".dovi")
    if not archive.is_file():
        raise FileNotFoundError(f"EL backup archive not found: {archive.name}")

    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    expected_restored = SCRATCH_ROOT / f"{path.stem}.restored.mkv"
    dst_tmp = path.with_name(f"{path.name}.arr_tmp")
    expected_restored.unlink(missing_ok=True)
    dst_tmp.unlink(missing_ok=True)

    t0 = time.time()
    try:
        update_job_cb("Restoring DV Profile 7 from .dovi backup on SSD", 20)
        res = subprocess.run(
            ["dovi_convert", "restore", str(path), "--temp", str(SCRATCH_ROOT), "--output", str(SCRATCH_ROOT)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=str(path.parent),
        )
        if res.returncode != 0 or not expected_restored.is_file():
            raise RuntimeError(f"dovi_convert restore failed: {(res.stdout or '')[-300:]} {(res.stderr or '')[-300:]}")

        update_job_cb("Verifying restored Profile 7 MKV", 70)
        verify_frame_counts(path, expected_restored)
        new_hdr = get_mediainfo_video(expected_restored)
        if new_hdr["base_profile"] != "dv_p7":
            raise RuntimeError(f"Expected restored DV Profile 7, got {new_hdr['label']}")

        expected_size = expected_restored.stat().st_size
        update_job_cb("Copying restored Profile 7 MKV to media array", 0)
        copy_large_with_progress(
            expected_restored, dst_tmp,
            progress_cb=lambda p: update_job_cb("Copying restored Profile 7 MKV to media array", p),
        )
        assert dst_tmp.stat().st_size == expected_size, "destination copy size mismatch"
        try:
            os.chown(dst_tmp, 99, 100)
        except OSError:
            pass
        os.chmod(dst_tmp, 0o664)
        os.replace(dst_tmp, path)

        elapsed = time.time() - t0
        summary = "Restored DV Profile 7 from .dovi EL backup"
        log_msg(f"[WEBUI-DOVI-RESTORE] {path.name} in {elapsed:.1f}s")
        return {"status": "completed", "summary": summary, "output_rel_path": to_media_rel(path)}
    finally:
        expected_restored.unlink(missing_ok=True)
        dst_tmp.unlink(missing_ok=True)


def public_job_view(j: dict) -> dict:
    now = time.time()
    elapsed = None
    if j.get("started_at"):
        end = j.get("finished_at") or now
        elapsed = max(0.0, end - j["started_at"])
    return {
        "id": j["id"],
        "mode": j["mode"],
        "rel_path": j["rel_path"],
        "name": j["name"],
        "native_language": j.get("native_language"),
        "dovi_mode": j.get("dovi_mode"),
        "status": j["status"],
        "stage": j.get("stage", ""),
        "progress": j.get("progress", 0),
        "summary": j.get("summary", ""),
        "error": j.get("error", ""),
        "output_rel_path": j.get("output_rel_path", ""),
        "created_at": j["created_at"],
        "elapsed_s": elapsed,
    }


def job_worker_loop():
    global JOBS_ACTIVE
    while True:
        with JOBS_COND:
            while not JOBS_PENDING:
                JOBS_COND.wait()
            job = JOBS_PENDING.pop(0)
            if job["status"] == "cancelled":
                continue
            job["status"] = "running"
            job["stage"] = "Waiting for lock..."
            job["progress"] = 0
            job["started_at"] = time.time()
            JOBS_ACTIVE = job

        def update_cb(stage: str, progress: int):
            with JOBS_LOCK:
                job["stage"] = stage
                job["progress"] = max(0, min(100, int(progress)))

        try:
            target = resolve_media_rel(job["rel_path"])
            if not target:
                raise ValueError(f"Invalid media path: {job['rel_path']}")
            with PROCESS_LOCK:
                mode = job["mode"]
                if mode == "auto":
                    res = execute_auto_fix_inplace(
                        target,
                        job.get("native_language") or "eng",
                        update_cb,
                        dovi_mode=job.get("dovi_mode") or "auto",
                        el_backup=bool(job.get("el_backup")),
                    )
                elif mode == "custom":
                    res = execute_custom_fix_inplace(target, job["spec"], update_cb)
                elif mode == "dovi_inspect":
                    res = execute_dovi_inspect(target, update_cb)
                elif mode == "dovi_backup":
                    res = execute_dovi_backup(target, update_cb)
                elif mode == "dovi_restore":
                    res = execute_dovi_restore(target, update_cb)
                else:
                    raise ValueError(f"Unknown job mode: {mode}")
            with JOBS_LOCK:
                job["status"] = res["status"]
                job["summary"] = res.get("summary", "")
                job["output_rel_path"] = res.get("output_rel_path", job["rel_path"])
                job["stage"] = "Done"
                job["progress"] = 100
        except Exception as e:
            log_msg(f"[WEBUI-JOB-ERROR] {job['mode']} {job['rel_path']}: {e}")
            with JOBS_LOCK:
                job["status"] = "failed"
                job["error"] = str(e)
                job["stage"] = "Failed"
        finally:
            with JOBS_LOCK:
                job["finished_at"] = time.time()
                JOBS_HISTORY.insert(0, job)
                if len(JOBS_HISTORY) > MAX_HISTORY:
                    del JOBS_HISTORY[MAX_HISTORY:]
                JOBS_ACTIVE = None


def expand_video_files(rel_paths: list[str], limit: int = 500) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for rel in rel_paths:
        target = resolve_media_rel(rel)
        if not target or not target.exists():
            continue
        if target.is_file():
            if is_valid_video_file(target) and target not in seen:
                seen.add(target)
                files.append(target)
        elif target.is_dir():
            for root, dirs, fnames in os.walk(target):
                dirs[:] = sorted(
                    d for d in dirs
                    if not d.startswith(".") and not d.lower().endswith(".trickplay")
                    and (Path(root) != MEDIA_ROOT or d.lower() not in SKIP_TOP_DIRS)
                )
                for fn in sorted(fnames):
                    fp = Path(root) / fn
                    if is_valid_video_file(fp) and fp not in seen:
                        seen.add(fp)
                        files.append(fp)
                        if len(files) >= limit:
                            return files
    return files


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_json(self, code: int, obj: dict):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if route in ("/", "/index.html"):
            if not WEBUI_PATH.is_file():
                self.send_json(500, {"error": f"webui.html missing at {WEBUI_PATH}"})
                return
            body = WEBUI_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return

        if route == "/health":
            self.send_json(200, {"status": "ok"})
            return

        if route == "/api/browse":
            rel = (qs.get("path") or [""])[0]
            q = (qs.get("q") or [""])[0].strip().lower()
            target = resolve_media_rel(rel)
            if not target or not target.is_dir():
                self.send_json(404, {"error": f"Directory not found: {rel}"})
                return
            entries = []
            truncated = False
            max_entries = 300
            if q:
                for root, dirs, fnames in os.walk(target):
                    dirs[:] = sorted(
                        d for d in dirs
                        if not d.startswith(".") and not d.lower().endswith(".trickplay")
                        and (Path(root) != MEDIA_ROOT or d.lower() not in SKIP_TOP_DIRS)
                    )
                    for fn in sorted(fnames):
                        fp = Path(root) / fn
                        if not is_valid_video_file(fp):
                            continue
                        rel_fp = to_media_rel(fp)
                        if q in fn.lower() or q in rel_fp.lower():
                            st = fp.stat()
                            entries.append({
                                "name": fn,
                                "rel_path": rel_fp,
                                "is_dir": False,
                                "size": st.st_size,
                                "ext": fp.suffix.lower(),
                                "mtime": int(st.st_mtime),
                            })
                            if len(entries) >= max_entries:
                                truncated = True
                                break
                    if truncated:
                        break
            else:
                items = list(target.iterdir())
                items.sort(key=lambda x: (not x.is_dir(), x.name.lower()))
                for item in items:
                    name = item.name
                    if name.startswith("."):
                        continue
                    if item.is_dir():
                        if name.lower().endswith(".trickplay"):
                            continue
                        if target == MEDIA_ROOT and name.lower() in SKIP_TOP_DIRS:
                            continue
                        entries.append({
                            "name": name,
                            "rel_path": to_media_rel(item),
                            "is_dir": True,
                            "size": 0,
                            "ext": "",
                            "mtime": int(item.stat().st_mtime),
                        })
                    elif is_valid_video_file(item):
                        st = item.stat()
                        entries.append({
                            "name": name,
                            "rel_path": to_media_rel(item),
                            "is_dir": False,
                            "size": st.st_size,
                            "ext": item.suffix.lower(),
                            "mtime": int(st.st_mtime),
                        })
            cur_rel = "" if target == MEDIA_ROOT else to_media_rel(target)
            self.send_json(200, {
                "path": cur_rel,
                "roots": list_media_roots(),
                "entries": entries,
                "truncated": truncated,
            })
            return

        if route == "/api/inspect":
            rel = (qs.get("path") or [""])[0]
            lang = (qs.get("lang") or [""])[0].strip() or None
            target = resolve_media_rel(rel)
            if not target or not is_valid_video_file(target):
                self.send_json(404, {"error": f"Video file not found: {rel}"})
                return
            try:
                data = diagnose_file(target, native_canon=lang, include_duration=True, analyze_p7=True)
                self.send_json(200, data)
            except Exception as e:
                self.send_json(500, {"error": str(e)})
            return

        if route == "/api/audio-sample":
            rel = (qs.get("path") or [""])[0]
            target = resolve_media_rel(rel)
            if not target or not is_valid_video_file(target):
                self.send_json(404, {"error": "File not found"})
                return
            try:
                audio_idx = int((qs.get("audio_index") or ["0"])[0])
                start_sec = max(0, int((qs.get("start") or ["90"])[0]))
            except ValueError:
                self.send_json(400, {"error": "Invalid audio_index or start"})
                return
            if audio_idx < 0:
                self.send_json(400, {"error": "Invalid audio_index"})
                return

            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", str(start_sec),
                "-t", "10",
                "-i", str(target),
                "-map", f"0:a:{audio_idx}",
                "-ac", "1",
                "-ar", "22050",
                "-b:a", "64k",
                "-f", "mp3",
                "pipe:1",
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                first = proc.stdout.read(4096)
                if not first:
                    err = proc.stderr.read().decode("utf-8", errors="replace").strip()
                    self.send_json(500, {"error": f"Audio sample failed: {err or 'empty output'}"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(first)
                while True:
                    chunk = proc.stdout.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.stdout.close()
                    proc.stderr.close()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            return

        if route == "/api/jobs":
            with JOBS_LOCK:
                active = public_job_view(JOBS_ACTIVE) if JOBS_ACTIVE else None
                pending = [public_job_view(j) for j in JOBS_PENDING]
                history = [public_job_view(j) for j in JOBS_HISTORY]
            self.send_json(200, {
                "import_active": IMPORT_ACTIVE,
                "active": active,
                "pending": pending,
                "history": history,
            })
            return

        if route == "/api/logs":
            try:
                n = min(500, max(10, int((qs.get("lines") or ["150"])[0])))
            except ValueError:
                n = 150
            lines: list[str] = []
            if LOG_PATH.is_file():
                try:
                    all_lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
                    lines = all_lines[-n:]
                except Exception as e:
                    lines = [f"Error reading log: {e}"]
            self.send_json(200, {"path": str(LOG_PATH), "lines": lines})
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        global IMPORT_ACTIVE
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route == "/import":
            try:
                payload = self.read_json_body()
            except Exception as e:
                body = f"Invalid JSON: {e}\n".encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            with PROCESS_LOCK:
                IMPORT_ACTIVE = True
                try:
                    status, text = handle_import(payload)
                finally:
                    IMPORT_ACTIVE = False

            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if route == "/api/scan":
            try:
                payload = self.read_json_body()
            except Exception as e:
                self.send_json(400, {"error": f"Invalid JSON: {e}"})
                return
            raw_paths = payload.get("paths")
            if raw_paths is None and payload.get("path"):
                raw_paths = [payload["path"]]
            if not isinstance(raw_paths, list):
                self.send_json(400, {"error": "paths must be a list"})
                return
            lang = str(payload.get("native_language") or "").strip() or None
            files = expand_video_files(raw_paths, limit=250)
            results = {}
            for fp in files:
                try:
                    d = diagnose_file(fp, native_canon=lang, include_duration=False, analyze_p7=True)
                    h = d["hdr"]
                    results[d["rel_path"]] = {
                        "status": d["status"],
                        "issues": d["issues"],
                        "audio_count": d["audio_count"],
                        "sub_count": d["sub_count"],
                        "suggested_lang": d["suggested_lang"],
                        "nfo_foreign_hint": d["nfo_foreign_hint"],
                        "hdr": {
                            "base_profile": h["base_profile"],
                            "profile": h["profile"],
                            "label": h["label"],
                            "verdict": h["verdict"],
                            "safe_auto": h["safe_auto"],
                            "convertible": h["convertible"],
                            "reason": h["reason"],
                            "el_backup_exists": h["el_backup_exists"],
                            "deep_inspected": h["deep_inspected"],
                        },
                    }
                except Exception as e:
                    results[to_media_rel(fp)] = {
                        "status": "error",
                        "issues": [str(e)],
                        "audio_count": 0,
                        "sub_count": 0,
                    }
            self.send_json(200, {"results": results})
            return

        if route == "/api/jobs":
            try:
                payload = self.read_json_body()
            except Exception as e:
                self.send_json(400, {"error": f"Invalid JSON: {e}"})
                return
            mode = str(payload.get("mode") or "").strip().lower()
            queued = []

            if mode == "auto":
                raw_paths = payload.get("paths")
                if raw_paths is None and payload.get("path"):
                    raw_paths = [payload["path"]]
                if not isinstance(raw_paths, list) or not raw_paths:
                    self.send_json(400, {"error": "paths must be a non-empty list"})
                    return
                lang = normalize_lang_code(payload.get("native_language") or "eng")
                dovi_mode = str(payload.get("dovi_mode") or "auto").strip().lower()
                if dovi_mode not in ("auto", "mel_only", "force_p81", "off"):
                    dovi_mode = "auto"
                el_backup = bool(payload.get("el_backup"))
                files = expand_video_files(raw_paths, limit=500)
                if not files:
                    self.send_json(400, {"error": "No valid video files found in selection"})
                    return
                with JOBS_COND:
                    for fp in files:
                        j = {
                            "id": uuid.uuid4().hex[:10],
                            "mode": "auto",
                            "rel_path": to_media_rel(fp),
                            "name": fp.name,
                            "native_language": lang,
                            "dovi_mode": dovi_mode,
                            "el_backup": el_backup,
                            "status": "pending",
                            "stage": "Queued",
                            "progress": 0,
                            "summary": "",
                            "error": "",
                            "output_rel_path": "",
                            "created_at": time.time(),
                        }
                        JOBS_PENDING.append(j)
                        queued.append(public_job_view(j))
                    JOBS_COND.notify()
                self.send_json(200, {"queued": queued})
                return

            if mode == "custom":
                rel = str(payload.get("path") or "").strip()
                target = resolve_media_rel(rel)
                if not target or not is_valid_video_file(target):
                    self.send_json(404, {"error": f"Video file not found: {rel}"})
                    return
                spec = {
                    "audio_tracks": payload.get("audio_tracks"),
                    "subtitle_tracks": payload.get("subtitle_tracks"),
                    "dovi_action": str(payload.get("dovi_action") or "keep").strip().lower(),
                    "el_backup": bool(payload.get("el_backup")),
                }
                if "title" in payload:
                    spec["title"] = payload["title"]
                j = {
                    "id": uuid.uuid4().hex[:10],
                    "mode": "custom",
                    "rel_path": to_media_rel(target),
                    "name": target.name,
                    "native_language": "",
                    "dovi_mode": spec["dovi_action"],
                    "spec": spec,
                    "status": "pending",
                    "stage": "Queued",
                    "progress": 0,
                    "summary": "",
                    "error": "",
                    "output_rel_path": "",
                    "created_at": time.time(),
                }
                with JOBS_COND:
                    JOBS_PENDING.append(j)
                    queued.append(public_job_view(j))
                    JOBS_COND.notify()
                self.send_json(200, {"queued": queued})
                return

            if mode in ("dovi_inspect", "dovi_backup", "dovi_restore"):
                rel = str(payload.get("path") or "").strip()
                target = resolve_media_rel(rel)
                if not target or not is_valid_video_file(target):
                    self.send_json(404, {"error": f"Video file not found: {rel}"})
                    return
                j = {
                    "id": uuid.uuid4().hex[:10],
                    "mode": mode,
                    "rel_path": to_media_rel(target),
                    "name": target.name,
                    "native_language": "",
                    "dovi_mode": mode,
                    "status": "pending",
                    "stage": "Queued",
                    "progress": 0,
                    "summary": "",
                    "error": "",
                    "output_rel_path": "",
                    "created_at": time.time(),
                }
                with JOBS_COND:
                    JOBS_PENDING.append(j)
                    queued.append(public_job_view(j))
                    JOBS_COND.notify()
                self.send_json(200, {"queued": queued})
                return

            self.send_json(400, {"error": "Invalid job mode"})
            return

        if route == "/api/jobs/cancel":
            try:
                payload = self.read_json_body()
            except Exception as e:
                self.send_json(400, {"error": f"Invalid JSON: {e}"})
                return
            jid = str(payload.get("id") or "").strip()
            if not jid:
                self.send_json(400, {"error": "Missing job id"})
                return
            with JOBS_LOCK:
                for i, j in enumerate(JOBS_PENDING):
                    if j["id"] == jid:
                        j["status"] = "cancelled"
                        j["stage"] = "Cancelled"
                        j["finished_at"] = time.time()
                        JOBS_PENDING.pop(i)
                        JOBS_HISTORY.insert(0, j)
                        if len(JOBS_HISTORY) > MAX_HISTORY:
                            del JOBS_HISTORY[MAX_HISTORY:]
                        self.send_json(200, {"ok": True, "status": "cancelled"})
                        return
            self.send_json(404, {"error": "Pending job not found (may already be running or completed)"})
            return

        self.send_response(404)
        self.end_headers()


def main():
    port = int(os.environ.get("PORT", "9876"))
    worker = threading.Thread(target=job_worker_loop, daemon=True)
    worker.start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    log_msg(f"[START] arr-import-fixer (+ WebUI + DoVi, AUTO_DOVI={AUTO_DOVI}) listening on 0.0.0.0:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
