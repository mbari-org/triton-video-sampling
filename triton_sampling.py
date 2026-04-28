"""
triton_sampling.py — shared library for AUV midwater video sampling tools.

Provides pure functions for filename parsing, timestamp arithmetic, per-frame
metric computation, and raw metric extraction from video files.  All
quality-gating, selection, and persistence logic lives in the calling scripts.
"""

import hashlib
import json
import re
import cv2
import numpy as np
from pathlib import Path
from datetime import datetime, timedelta, timezone

# ─── FILENAME / TIMESTAMP ─────────────────────────────────────────────────────

FILENAME_RE = re.compile(
    r"(?P<vehicle>.+?)_(?P<timestamp>\d{8}T\d{6}Z?)_Cam(?P<cam>\d)_.+\.mp4"
)


def parse_filename(path):
    """Return metadata dict parsed from an AUV clip filename, or None on mismatch."""
    m = FILENAME_RE.match(Path(path).name)
    if not m:
        return None
    return {
        "vehicle":   m.group("vehicle"),
        "timestamp": m.group("timestamp"),
        "camera":    int(m.group("cam")),
    }


def parse_utc(ts_str):
    """'20250904T120000Z' → UTC-aware datetime."""
    return datetime.strptime(ts_str.rstrip('Z'), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)


def frame_iso(start_dt, frame_idx, fps):
    """Compact ISO8601 UTC string for the wall-clock time of a specific frame index."""
    t = start_dt + timedelta(seconds=frame_idx / fps)
    return t.strftime("%Y%m%dT%H%M%SZ")


# ─── PER-FRAME METRICS ────────────────────────────────────────────────────────

def compute_sharpness(gray):
    """Laplacian variance of an 8-bit grayscale frame — proxy for focus quality."""
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def compute_entropy(gray):
    """Shannon entropy in bits over the 256-level grayscale histogram."""
    hist = cv2.calcHist([gray], [0], None, [256], [0, 256]).flatten()
    hist = hist / hist.sum()
    hist = hist[hist > 0]
    return float(-np.sum(hist * np.log2(hist)))


# ─── RAW METRIC EXTRACTION ────────────────────────────────────────────────────

def sample_video_metrics(video_path, meta, sample_fps=2.0):
    """
    Subsample *video_path* at *sample_fps* and return a metric record for every
    examined frame.  No quality gating is applied — the caller decides what to
    filter.

    Motion is computed as the mean absolute pixel difference against the
    previous *examined* frame (not the previous retained frame), so it reflects
    true scene-change rate regardless of downstream filtering.

    Each record is a dict with keys:
        video_path, meta, frame_idx, fps, frame_ts,
        brightness, sharpness, entropy, motion
    """
    video_path = Path(video_path)
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []

    fps = cap.get(cv2.CAP_PROP_FPS) or 10.0
    frame_interval = max(1, int(round(fps / sample_fps)))
    start_dt = parse_utc(meta["timestamp"])

    records   = []
    prev_gray = None
    frame_idx = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        if frame_idx % frame_interval == 0:
            gray       = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            brightness = float(np.mean(gray))
            sharpness  = compute_sharpness(gray)
            ent        = compute_entropy(gray)
            motion     = (float(np.mean(cv2.absdiff(gray, prev_gray)))
                          if prev_gray is not None else 0.0)
            prev_gray  = gray

            records.append({
                "video_path": video_path,
                "meta":       meta,
                "frame_idx":  frame_idx,
                "fps":        fps,
                "frame_ts":   frame_iso(start_dt, frame_idx, fps),
                "brightness": brightness,
                "sharpness":  sharpness,
                "entropy":    ent,
                "motion":     motion,
            })

        frame_idx += 1

    cap.release()
    return records


# ─── METRIC CACHE ─────────────────────────────────────────────────────────────
# Cache version — bump this when the record schema changes to force a full
# re-scan of all videos rather than loading stale cached records.
_CACHE_VERSION = 1


def _cache_path(cache_dir, video_path):
    h = hashlib.sha1(str(Path(video_path).resolve()).encode()).hexdigest()[:12]
    return Path(cache_dir) / f"{h}.json"


def _fingerprint(video_path, sample_fps):
    st = Path(video_path).stat()
    return {
        "version":    _CACHE_VERSION,
        "sample_fps": sample_fps,
        "mtime":      st.st_mtime,
        "size":       st.st_size,
    }


def load_cached_metrics(cache_dir, video_path, meta, sample_fps):
    """
    Return cached raw metric records for *video_path* if the cache is valid,
    else None.  Re-attaches video_path and meta (not stored on disk) so the
    result is drop-in compatible with sample_video_metrics().

    Records are stored pre-quality-gate so that threshold changes do not
    require re-scanning the video.
    """
    cp = _cache_path(cache_dir, video_path)
    if not cp.exists():
        return None
    try:
        with open(cp) as f:
            cached = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None

    if any(cached.get(k) != v for k, v in _fingerprint(video_path, sample_fps).items()):
        return None  # stale

    video_path = Path(video_path)
    for r in cached["records"]:
        r["video_path"] = video_path
        r["meta"]       = meta
    return cached["records"]


def save_cached_metrics(cache_dir, video_path, sample_fps, records):
    """
    Persist raw metric records for *video_path* to *cache_dir*.  Written
    atomically via a .tmp rename so an interrupted write never corrupts the
    cache.  video_path and meta are stripped (re-attached on load).
    """
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    cp      = _cache_path(cache_dir, video_path)
    payload = {
        **_fingerprint(video_path, sample_fps),
        "records": [
            {k: v for k, v in r.items() if k not in ("video_path", "meta")}
            for r in records
        ],
    }
    tmp = cp.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(payload, f)
    tmp.replace(cp)


# ─── VIDEO DISCOVERY ──────────────────────────────────────────────────────────

def collect_videos(root_dir, target_camera, max_videos=None):
    """
    Recursively find all .mp4 files under *root_dir* whose filename matches
    FILENAME_RE and whose camera number equals *target_camera*.
    Returns a sorted list of (Path, meta_dict) tuples.
    """
    videos = []
    for path in sorted(Path(root_dir).rglob("*.mp4")):
        meta = parse_filename(path)
        if meta and meta["camera"] == target_camera:
            videos.append((path, meta))
    if max_videos is not None:
        videos = videos[:max_videos]
    return videos
