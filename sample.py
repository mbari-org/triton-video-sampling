#!/usr/bin/env python3
"""
sample.py — sparse, diverse frame sampler for AUV midwater transect video.

Three-pass pipeline:
  Pass 1  Scan all videos: extract quality metrics (no pixel data retained).
          Results are cached per-video so interrupted runs resume cheaply.
  Pass 2  Select a sparse, diverse subset via temporal spacing + feature-space
          grid binning over (brightness, log-sharpness, entropy).
  Pass 3  Seek-and-save: reopen each video, seek to selected frame indices, and
          write JPEGs with ISO8601 frame timestamps in the filename.

Usage
-----
    python sample.py [options]

Run with --help for the full option list.
"""
from math import ceil

import os
import argparse
import cv2
import numpy as np
from pathlib import Path
from collections import defaultdict

from triton_sampling import (
    collect_videos,
    sample_video_metrics,
    load_cached_metrics,
    save_cached_metrics,
)

# ─── DEFAULTS ─────────────────────────────────────────────────────────────────
# Edit these to change the out-of-the-box behaviour, or override on the CLI.
_D_ROOT_DIR       = "/run/user/1000/gvfs/smb-share:server=thalassa,share=m3_proj_bioinspiration/Triton/2025/09/04/Recordings"
_D_CAMERA         = 1
_D_SAMPLE_FPS     = 1.0
_D_MAX_FRAMES     = 5000
_D_MIN_GAP        = 1.0    # seconds between selected frames within the same clip
_D_MIN_BRIGHTNESS = 12
_D_MAX_BRIGHTNESS = 243
_D_MIN_SHARPNESS  = 15.0
_D_MIN_ENTROPY    = 2.5
_D_N_BINS         = 8      # bins per feature axis; cube this for total cells (e.g. 8³=512)
_D_MAX_PER_CELL   = ceil(_D_MAX_FRAMES / (_D_N_BINS ** 3))      # max candidates kept per grid cell
_D_OUTPUT_DIR     = "./sampled_frames"
_D_CACHE_DIR      = "./.metric_cache"

# ─── CLI ──────────────────────────────────────────────────────────────────────

def parse_args():
    ap = argparse.ArgumentParser(
        description="Sparse, diverse frame sampler for AUV midwater transect video.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    ap.add_argument("--root-dir",        default=_D_ROOT_DIR,
                    help="Root directory to search for .mp4 files")
    ap.add_argument("--camera",          type=int,   default=_D_CAMERA,
                    help="Camera index to select (matches Cam<N> in filename)")
    ap.add_argument("--sample-fps",      type=float, default=_D_SAMPLE_FPS,
                    help="Frames per second of video to examine in pass 1")
    ap.add_argument("--max-frames",      type=int,   default=_D_MAX_FRAMES,
                    help="Target number of output frames")
    ap.add_argument("--min-gap",         type=float, default=_D_MIN_GAP,
                    metavar="SEC",
                    help="Minimum seconds between selected frames in the same clip")

    gate = ap.add_argument_group("quality gates",
        "Frames failing any gate are excluded before diversity selection. "
        "Run calibrate.py on a representative clip to choose appropriate values.")
    gate.add_argument("--min-brightness", type=int,   default=_D_MIN_BRIGHTNESS,
                      help="Minimum mean pixel value (rejects near-black frames)")
    gate.add_argument("--max-brightness", type=int,   default=_D_MAX_BRIGHTNESS,
                      help="Maximum mean pixel value (rejects overexposed frames)")
    gate.add_argument("--min-sharpness",  type=float, default=_D_MIN_SHARPNESS,
                      help="Minimum Laplacian variance (rejects blurry frames)")
    gate.add_argument("--min-entropy",    type=float, default=_D_MIN_ENTROPY,
                      help="Minimum Shannon entropy in bits (rejects featureless frames)")

    div = ap.add_argument_group("diversity grid",
        "Feature space (brightness × log-sharpness × entropy) is divided into "
        "a uniform grid; at most --max-per-cell frames are kept per cell.")
    div.add_argument("--n-bins",       type=int, default=_D_N_BINS,
                     help="Bins per feature axis (n³ total cells)")
    div.add_argument("--max-per-cell", type=int, default=_D_MAX_PER_CELL,
                     help="Max candidates per grid cell before interest-ranking")

    ap.add_argument("--output-dir", default=_D_OUTPUT_DIR,
                    help="Directory to write selected JPEG frames")
    ap.add_argument("--cache-dir", default=_D_CACHE_DIR,
                    help="Directory for per-video metric caches (pass 1). "
                         "Each video gets one JSON file keyed by path hash; "
                         "cache is invalidated if the file or --sample-fps changes.")
    ap.add_argument("--no-cache", action="store_true",
                    help="Ignore existing cache and force a full re-scan")
    ap.add_argument("--max-videos", type=int, default=None,
                    help="Maximum number of videos to process (for testing)")

    return ap.parse_args()


# ─── QUALITY GATING ───────────────────────────────────────────────────────────

def apply_quality_gate(records, *, min_brightness, max_brightness,
                       min_sharpness, min_entropy):
    """Filter raw metric records through the supplied quality thresholds."""
    return [
        r for r in records
        if (min_brightness <= r["brightness"] <= max_brightness
            and r["sharpness"] >= min_sharpness
            and r["entropy"]   >= min_entropy)
    ]


def print_metric_stats(candidates):
    """Print a percentile summary across all quality-passed candidates."""
    if not candidates:
        return
    for key in ("brightness", "sharpness", "entropy", "motion"):
        v = np.array([c[key] for c in candidates])
        print(f"  {key:12s}  min={v.min():.1f}  p5={np.percentile(v,5):.1f}"
              f"  median={np.median(v):.1f}  p95={np.percentile(v,95):.1f}"
              f"  max={v.max():.1f}")


# ─── DIVERSITY SELECTION ──────────────────────────────────────────────────────

def interest_score(c):
    """
    Higher = more worth labelling.  Rewards sharp, complex, actively-changing
    frames.  Log-compressing sharpness prevents extremely crisp but featureless
    frames from dominating.
    """
    return c["entropy"] * np.log1p(c["sharpness"]) * (1.0 + c["motion"])


def _normalize_for_grid(candidates):
    """
    Return (n, 3) float32 array in [0, 1] for (brightness, log-sharpness, entropy).
    Uses 2nd–98th percentile clipping so outliers don't collapse the bins.
    """
    bright = np.array([c["brightness"]         for c in candidates], dtype=np.float32)
    sharp  = np.log1p(np.array([c["sharpness"] for c in candidates], dtype=np.float32))
    ent    = np.array([c["entropy"]            for c in candidates], dtype=np.float32)

    def pnorm(x):
        lo, hi = np.percentile(x, 2), np.percentile(x, 98)
        if hi <= lo:
            return np.zeros_like(x)
        return np.clip((x - lo) / (hi - lo), 0.0, 1.0)

    return np.stack([pnorm(bright), pnorm(sharp), pnorm(ent)], axis=1)


def _temporal_filter(candidates, min_gap_sec):
    """
    Within each video clip, keep only frames at least min_gap_sec apart (in
    video time), visiting in chronological order.
    """
    by_video = defaultdict(list)
    for c in candidates:
        by_video[c["video_path"]].append(c)

    kept = []
    for frames in by_video.values():
        frames.sort(key=lambda c: c["frame_idx"])
        last_idx = -1e9
        fps = frames[0]["fps"]
        for c in frames:
            if (c["frame_idx"] - last_idx) / fps >= min_gap_sec:
                kept.append(c)
                last_idx = c["frame_idx"]
    return kept


def grid_diversity(candidates, max_frames, *, min_gap_sec, n_bins, max_per_cell):
    """
    1. Temporal filter (min_gap_sec within each clip).
    2. Bin feature space into n_bins³ cells; keep max_per_cell best candidates
       per cell ranked by interest_score.
    3. If still over budget, trim globally by interest_score.
    """
    after_temporal = _temporal_filter(candidates, min_gap_sec)
    print(f"After temporal filter ({min_gap_sec}s gap):  {len(after_temporal)}")

    if not after_temporal:
        return []

    features = _normalize_for_grid(after_temporal)
    bin_idx  = np.clip((features * n_bins).astype(int), 0, n_bins - 1)

    cell_map = defaultdict(list)
    for c, b in zip(after_temporal, bin_idx):
        cell_map[tuple(b)].append(c)

    grid_kept = []
    for members in cell_map.values():
        members.sort(key=interest_score, reverse=True)
        grid_kept.extend(members[:max_per_cell])

    print(f"After grid filter ({n_bins}³ cells, ≤{max_per_cell}/cell):  "
          f"{len(grid_kept)}  ({len(cell_map)} occupied cells)")

    if len(grid_kept) > max_frames:
        grid_kept.sort(key=interest_score, reverse=True)
        grid_kept = grid_kept[:max_frames]
        print(f"Trimmed to budget:  {len(grid_kept)}")

    return grid_kept


# ─── FRAME SAVING ─────────────────────────────────────────────────────────────

def save_frames(selected, output_dir):
    """
    Group by source video, sort by frame index, seek-and-save each frame.
    Output filename: {vehicle}_Cam{cam}_{frame_iso8601}_{frame_idx:07d}.jpg
    e.g.             Triton_Cam1_20250904T121533Z_0042150.jpg
    """
    by_video = defaultdict(list)
    for c in selected:
        by_video[c["video_path"]].append(c)

    total_saved = 0
    for video_path, frames in sorted(by_video.items()):
        frames.sort(key=lambda c: c["frame_idx"])

        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            print(f"[error] cannot reopen {video_path.name}")
            continue

        prev_idx   = -2   # sentinel: forces a seek on the first frame
        clip_saved = 0
        for c in frames:
            target = c["frame_idx"]
            if target != prev_idx + 1:
                cap.set(cv2.CAP_PROP_POS_FRAMES, float(target))
            ret, frame = cap.read()
            if not ret:
                continue

            meta = c["meta"]
            stem = (f"{meta['vehicle']}_Cam{meta['camera']}_"
                    f"{c['frame_ts']}_{c['frame_idx']:07d}")
            cv2.imwrite(os.path.join(output_dir, f"{stem}.jpg"), frame)
            prev_idx   = target
            clip_saved += 1
            total_saved += 1

        cap.release()
        print(f"  {video_path.name}: {clip_saved} frames saved")

    return total_saved


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main(args):
    os.makedirs(args.output_dir, exist_ok=True)
    videos = collect_videos(args.root_dir, args.camera, max_videos=args.max_videos)
    print(f"Found {len(videos)} video(s) for camera {args.camera}\n")

    # ── Pass 1: metric extraction ────────────────────────────────────────────
    cache_dir = None if args.no_cache else args.cache_dir
    print("── Pass 1: metric extraction ───────────────────────────────────────")
    all_candidates = []
    for path, meta in videos:
        print(f"{path.name}")
        raw = None
        if cache_dir is not None:
            raw = load_cached_metrics(cache_dir, path, meta, args.sample_fps)
            if raw is not None:
                print(f"  [cache hit]  {len(raw)} frames")

        if raw is None:
            raw = sample_video_metrics(path, meta, args.sample_fps)
            if raw:
                fps      = raw[0]["fps"]
                interval = max(1, int(round(fps / args.sample_fps)))
                print(f"  fps={fps:.1f}  interval={interval}  {len(raw)} frames examined")
            if cache_dir is not None:
                save_cached_metrics(cache_dir, path, args.sample_fps, raw)

        filtered = apply_quality_gate(
            raw,
            min_brightness=args.min_brightness,
            max_brightness=args.max_brightness,
            min_sharpness=args.min_sharpness,
            min_entropy=args.min_entropy,
        )
        print(f"  {len(filtered)} quality-passed candidates")
        all_candidates.extend(filtered)

    print(f"\nTotal quality candidates: {len(all_candidates)}")
    if not all_candidates:
        print("\nNo candidates survived quality gates.\n"
              "Run calibrate.py on a representative clip to see metric distributions\n"
              "and tune --min-brightness, --min-sharpness, --min-entropy accordingly.")
        return

    print("\nMetric distributions (quality-passed candidates):")
    print_metric_stats(all_candidates)

    # ── Pass 2: diversity selection ──────────────────────────────────────────
    print("\n── Pass 2: diversity selection ─────────────────────────────────────")
    selected = grid_diversity(
        all_candidates,
        args.max_frames,
        min_gap_sec=args.min_gap,
        n_bins=args.n_bins,
        max_per_cell=args.max_per_cell,
    )
    print(f"Final selection: {len(selected)} frames")
    if not selected:
        print("No frames selected — try --max-frames or --min-gap.")
        return

    # ── Pass 3: save ─────────────────────────────────────────────────────────
    print("\n── Pass 3: saving frames ───────────────────────────────────────────")
    saved = save_frames(selected, args.output_dir)
    print(f"\nDone. {saved} frames written to {args.output_dir}/")


if __name__ == "__main__":
    main(parse_args())
