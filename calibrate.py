#!/usr/bin/env python3
"""
calibrate.py — analyze a single AUV video clip to calibrate sample.py.

Runs the same metric extraction as the main sampler (using the shared lib) on
every examined frame — with no quality gating — then reports:

  1. Metric distributions (percentile table)
  2. Rejection breakdown at the specified thresholds (per-gate and combined)
  3. Threshold sweep: what value of each gate gives a target combined pass rate
  4. CDF figure: one panel per metric showing the full value distribution
     with threshold lines and rejection regions  [<stem>_calibration.png]
  5. Time-domain figure: all four metrics over video time, with rejected spans
     shaded; plus interest score and rolling acceptance rate  [<stem>_time.png]
  6. Grid occupancy figure: three 2D histogram panels — one per pair of feature
     axes (brightness×sharpness, brightness×entropy, sharpness×entropy) — showing
     how quality-passed frames populate the diversity grid  [<stem>_grid.png]

Usage
-----
    python calibrate.py <video_path> [options]

    --sample-fps FLOAT      frames/s to examine  [default: 2.0]
    --min-brightness INT    lower brightness threshold to evaluate  [default: 12]
    --max-brightness INT    upper brightness threshold to evaluate  [default: 243]
    --min-sharpness FLOAT   sharpness threshold to evaluate  [default: 35]
    --min-entropy FLOAT     entropy threshold to evaluate  [default: 2.5]
    --n-bins INT            grid bins per axis, must match sample.py  [default: 8]
    --max-per-cell INT      max frames per 3D cell, must match sample.py  [default: 2]
    --cache-dir PATH        directory for per-video metric caches  [default: ./.metric_cache]
    --no-cache              ignore existing cache and force a full re-scan
    --plot-dir DIR          directory for all output figures (must be given explicitly;
                            plots are skipped if omitted and no --plot-* path is set)
    --plot-out PATH         exact path for the CDF figure (overrides --plot-dir)
    --plot-grid-out PATH    exact path for the grid occupancy figure (overrides --plot-dir)
    --no-plot               skip all matplotlib figures

These defaults intentionally match sample.py — edit both together if you
change the baseline thresholds.
"""

import argparse
import sys
from pathlib import Path

import numpy as np

from triton_sampling import (
    parse_filename,
    sample_video_metrics,
    load_cached_metrics,
    save_cached_metrics,
)

# ─── DEFAULTS (keep in sync with sample.py) ──────────────────────────────────
DEFAULT_SAMPLE_FPS     = 2.0
DEFAULT_MIN_BRIGHTNESS = 12
DEFAULT_MAX_BRIGHTNESS = 243
DEFAULT_MIN_SHARPNESS  = 35.0
DEFAULT_MIN_ENTROPY    = 2.5
DEFAULT_N_BINS         = 8    # must match sample.py _D_N_BINS
DEFAULT_MAX_PER_CELL   = 2    # must match sample.py _D_MAX_PER_CELL
DEFAULT_CACHE_DIR      = "./.metric_cache"


# ─── ANALYSIS ─────────────────────────────────────────────────────────────────

PERCENTILES = (2, 5, 10, 25, 50, 75, 90, 95, 98)


def _pct_row(values, label, width=7):
    pcts = [f"{np.percentile(values, p):{width}.1f}" for p in PERCENTILES]
    return f"  {label:<14s}" + "".join(pcts)


def print_distributions(records):
    header = f"  {'metric':<14s}" + "".join(f"  {'p'+str(p):>5}" for p in PERCENTILES)
    sep    = "  " + "─" * (len(header) - 2)
    print(header)
    print(sep)
    for key in ("brightness", "sharpness", "entropy", "motion"):
        vals = np.array([r[key] for r in records])
        print(_pct_row(vals, key))


def print_gate_evaluation(records, thresholds):
    """
    Show how many frames each gate rejects individually and combined.
    """
    n  = len(records)
    mb = thresholds["min_brightness"]
    MB = thresholds["max_brightness"]
    ms = thresholds["min_sharpness"]
    me = thresholds["min_entropy"]

    bright  = np.array([r["brightness"] for r in records])
    sharp   = np.array([r["sharpness"]  for r in records])
    ent     = np.array([r["entropy"]    for r in records])

    def rej(mask, label, setting):
        count = int((~mask).sum())
        print(f"  {label:<22s}  {str(setting):<6}  rejects {count:>5} / {n}  "
              f"({100*count/n:5.1f}%)")

    rej(bright >= mb, "MIN_BRIGHTNESS",  mb)
    rej(bright <= MB, "MAX_BRIGHTNESS",  MB)
    rej(sharp  >= ms, "MIN_SHARPNESS",   ms)
    rej(ent    >= me, "MIN_ENTROPY",     me)

    combined = (bright >= mb) & (bright <= MB) & (sharp >= ms) & (ent >= me)
    passed   = int(combined.sum())
    print(f"  {'All gates combined':<22s}         passes {passed:>5} / {n}  "
          f"({100*passed/n:5.1f}%)")
    return combined


def apply_gate(records, thresholds):
    """Return the subset of records that pass all quality gates."""
    mb, MB = thresholds["min_brightness"], thresholds["max_brightness"]
    ms, me = thresholds["min_sharpness"],  thresholds["min_entropy"]
    return [r for r in records
            if mb <= r["brightness"] <= MB
            and r["sharpness"] >= ms
            and r["entropy"]   >= me]


def print_threshold_sweep(records, thresholds, target_rates=(0.80, 0.60, 0.40, 0.20)):
    """
    For each target combined pass rate, find the single-gate threshold values
    that — applied *independently* (all other gates fixed at current settings) —
    would achieve that rate.

    Reading guide: if the combined rate with your current settings is, say, 70%
    and you want 40%, tighten whichever gate's column-40% value is most
    meaningful for your data.
    """
    bright = np.array([r["brightness"] for r in records])
    sharp  = np.array([r["sharpness"]  for r in records])
    ent    = np.array([r["entropy"]    for r in records])

    # For a MIN gate: to keep fraction X, the threshold ≈ percentile(values, (1-X)*100)
    # For a MAX gate: to keep fraction X, the threshold ≈ percentile(values, X*100)
    cols = ["current"] + [f"{int(r*100)}%" for r in target_rates]
    col_w = 9

    def row(label, current_val, pct_fn, vals):
        cells = [f"{str(current_val):<{col_w}}"]
        for r in target_rates:
            cells.append(f"{pct_fn(vals, r):<{col_w}.1f}")
        return f"  {label:<22s}" + "".join(cells)

    header = f"  {'gate':<22s}" + "".join(f"{c:<{col_w}}" for c in cols)
    print(header)
    print("  " + "─" * (len(header) - 2))
    print(row("MIN_BRIGHTNESS", thresholds["min_brightness"],
              lambda v, r: np.percentile(v, (1-r)*100), bright))
    print(row("MAX_BRIGHTNESS", thresholds["max_brightness"],
              lambda v, r: np.percentile(v, r*100), bright))
    print(row("MIN_SHARPNESS",  thresholds["min_sharpness"],
              lambda v, r: np.percentile(v, (1-r)*100), sharp))
    print(row("MIN_ENTROPY",    thresholds["min_entropy"],
              lambda v, r: np.percentile(v, (1-r)*100), ent))
    print()
    print("  NOTE: each column shows the threshold value that passes that fraction")
    print("  of frames *for that gate alone* — combined pass rate will be lower.")


# ─── PLOTTING HELPERS ─────────────────────────────────────────────────────────

def _rejection_spans(times, passes):
    """
    Return a list of (t_start, t_end) pairs covering every contiguous stretch
    of frames that fail at least one quality gate.  Used to shade rejected
    regions on time-series plots.
    """
    if len(times) == 0:
        return []
    dt = (times[-1] - times[0]) / max(len(times) - 1, 1)
    spans, in_span, t_start = [], False, None
    for t, p in zip(times, passes):
        if not p and not in_span:
            t_start, in_span = t, True
        elif p and in_span:
            spans.append((t_start, t))
            in_span = False
    if in_span:
        spans.append((t_start, float(times[-1]) + dt))
    return spans


def _smooth(x, window_frac=0.04, min_window=5):
    """Boxcar moving average.  Window is max(min_window, fraction of len(x))."""
    w = max(min_window, int(len(x) * window_frac))
    w = min(w, len(x))
    return np.convolve(x, np.ones(w) / w, mode="same")


def _shade_rejected(ax, spans, alpha=0.15):
    for t0, t1 in spans:
        ax.axvspan(t0, t1, alpha=alpha, color="crimson", linewidth=0)


def _mmss_formatter(x, _pos):
    """Format seconds as M:SS for x-axis tick labels."""
    m, s = divmod(max(0, int(x)), 60)
    return f"{m}:{s:02d}"


def _grid_normalize(records):
    """
    Replicate sample.py's _normalize_for_grid exactly:
    (brightness, log₁₊sharpness, entropy) → [0, 1] via 2nd–98th percentile clip.

    Returns:
      features  — (n, 3) float32 array
      ranges    — list of (lo, hi, is_log_compressed) per axis
    """
    bright = np.array([r["brightness"] for r in records], dtype=np.float32)
    sharp  = np.log1p(np.array([r["sharpness"] for r in records], dtype=np.float32))
    ent    = np.array([r["entropy"]    for r in records], dtype=np.float32)

    def pnorm(x):
        lo, hi = np.percentile(x, 2), np.percentile(x, 98)
        if hi <= lo:
            hi = lo + 1e-6
        return np.clip((x - lo) / (hi - lo), 0.0, 1.0), lo, hi

    b_n, b_lo, b_hi = pnorm(bright)
    s_n, s_lo, s_hi = pnorm(sharp)
    e_n, e_lo, e_hi = pnorm(ent)

    features = np.stack([b_n, s_n, e_n], axis=1)
    ranges   = [
        (b_lo, b_hi, False),  # brightness — linear
        (s_lo, s_hi, True),   # sharpness  — values are already log₁₊; invert for labels
        (e_lo, e_hi, False),  # entropy    — linear
    ]
    return features, ranges


def _bin_edge_labels(lo, hi, n_bins, is_log_compressed):
    """Axis tick labels at bin boundaries in original-scale units."""
    edges = np.linspace(lo, hi, n_bins + 1)
    if is_log_compressed:
        return [f"{np.expm1(e):.0f}" for e in edges]
    return [f"{e:.1f}" for e in edges]


# ─── PLOTTING ─────────────────────────────────────────────────────────────────

def plot_cdfs(records, thresholds, out_path):
    """
    Four-panel CDF figure — one panel per metric.  For gates with hard limits,
    vertical threshold lines and shaded rejection regions are drawn.
    Saving as PNG; does not display interactively.
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("  [skip] matplotlib not installed — no plot written")
        return

    panels = [
        ("brightness", "Brightness  (mean pixel value)",
         thresholds["min_brightness"], thresholds["max_brightness"]),
        ("sharpness",  "Sharpness  (Laplacian variance, log scale)",
         thresholds["min_sharpness"], None),
        ("entropy",    "Entropy  (Shannon bits)",
         thresholds["min_entropy"], None),
        ("motion",     "Motion  (mean |diff| vs prev frame)",
         None, None),
    ]

    fig, axes = plt.subplots(2, 2, figsize=(13, 9))
    fig.suptitle(f"Metric CDFs — {out_path.stem.replace('_calibration','')}", fontsize=11)

    for ax, (key, xlabel, lo, hi) in zip(axes.flat, panels):
        raw_vals = np.array([r[key] for r in records])

        # Use log x-axis for sharpness (spans several orders of magnitude)
        log_x = (key == "sharpness")
        if log_x:
            vals = np.log1p(raw_vals)
        else:
            vals = raw_vals

        sorted_v = np.sort(vals)
        fracs    = np.arange(1, len(vals) + 1) / len(vals)

        ax.plot(sorted_v, fracs, color="steelblue", linewidth=1.5, label="CDF")
        ax.axhline(0.5, color="gray", linestyle=":", linewidth=0.8, alpha=0.7)

        if lo is not None:
            tlo = np.log1p(lo) if log_x else lo
            ax.axvline(tlo, color="crimson", linestyle="--", linewidth=1.4,
                       label=f"min={lo}")
            ax.axvspan(sorted_v[0], tlo, alpha=0.12, color="crimson",
                       label=f"{100*(vals < tlo).mean():.1f}% rejected")

        if hi is not None:
            thi = np.log1p(hi) if log_x else hi
            ax.axvline(thi, color="darkorange", linestyle="--", linewidth=1.4,
                       label=f"max={hi}")
            ax.axvspan(thi, sorted_v[-1], alpha=0.12, color="darkorange",
                       label=f"{100*(vals > thi).mean():.1f}% rejected")

        # Add median annotation
        med = np.median(vals)
        ax.annotate(f"p50={np.median(raw_vals):.1f}",
                    xy=(med, 0.5), xytext=(10, -18),
                    textcoords="offset points", fontsize=8,
                    arrowprops=dict(arrowstyle="->", color="gray", lw=0.8))

        if log_x:
            # Replace log tick labels with original values
            ticks = ax.get_xticks()
            ax.set_xticklabels([f"{np.expm1(t):.0f}" for t in ticks], fontsize=7)
            xlabel += "  [x-axis: original scale]"

        ax.set_xlabel(xlabel, fontsize=9)
        ax.set_ylabel("Fraction of frames ≤ value", fontsize=9)
        ax.set_ylim(0, 1)
        ax.legend(fontsize=7.5, loc="upper left")
        ax.grid(True, alpha=0.3)

    plt.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"  Figure saved → {out_path}")


def plot_time_domain(records, thresholds, out_path):
    """
    Five-panel time-series figure with a shared time (seconds) x-axis.

    Panel 1 — Brightness: raw signal (faint) + smoothed trend; min/max threshold
              lines; rejected spans shaded red.
    Panel 2 — Sharpness: log₁₊(Laplacian variance); threshold line; rejection shading.
    Panel 3 — Entropy: Shannon bits; threshold line; rejection shading.
    Panel 4 — Motion: mean |pixel diff| vs prev frame; top-5% spikes highlighted
              in orange; rejection shading.
    Panel 5 — Interest score vs time: green dots pass all gates, red dots fail.
              Bold smoothed trend line.  Twin right-axis shows rolling acceptance
              percentage (fraction of frames in a local window that pass).

    Red shading on panels 1–4 marks time spans where frames fail at least one
    quality gate — useful for spotting systematic problems (sensor cap still on,
    turbid water, thruster wash).
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.ticker import FuncFormatter
    except ImportError:
        print("  [skip] matplotlib not installed — no time-domain plot written")
        return

    fps = records[0]["fps"]
    times     = np.array([r["frame_idx"] / fps     for r in records])
    bright    = np.array([r["brightness"]           for r in records])
    sharp_raw = np.array([r["sharpness"]            for r in records])
    sharp     = np.log1p(sharp_raw)   # log-compressed, consistent with CDF plot
    ent       = np.array([r["entropy"]              for r in records])
    motion    = np.array([r["motion"]               for r in records])
    # Interest score: same formula as sample.py
    iscore    = ent * sharp * (1.0 + motion)

    mb, MB = thresholds["min_brightness"], thresholds["max_brightness"]
    ms, me = thresholds["min_sharpness"],  thresholds["min_entropy"]

    passes = (bright >= mb) & (bright <= MB) & (sharp_raw >= ms) & (ent >= me)
    spans  = _rejection_spans(times, passes)

    n_pass = int(passes.sum())
    n      = len(records)
    duration = float(times[-1])

    stem  = out_path.stem.replace("_time", "")
    dt_s  = float(times[1] - times[0]) if n > 1 else 0.0
    title = (f"Time-domain metrics — {stem}\n"
             f"{n} frames  ·  duration {duration:.0f}s  ·  "
             f"sample interval {dt_s:.2f}s  ·  "
             f"{n_pass}/{n} ({100*n_pass/n:.0f}%) pass all gates")

    fig, axes = plt.subplots(
        5, 1, figsize=(16, 15), sharex=True,
        gridspec_kw={"hspace": 0.07, "height_ratios": [2, 2, 2, 2, 2.5]},
    )
    fig.suptitle(title, fontsize=9.5, y=1.0)

    RAW = dict(color="steelblue", alpha=0.22, linewidth=0.7)
    SMO = dict(color="steelblue", linewidth=1.8)
    THR = dict(linestyle="--",    linewidth=1.3, alpha=0.85)

    # ── Panel 1: Brightness ───────────────────────────────────────────────────
    ax = axes[0]
    ax.plot(times, bright, **RAW)
    ax.plot(times, _smooth(bright), **SMO, label="smoothed")
    ax.axhline(mb, color="crimson",    **THR, label=f"min={mb}")
    ax.axhline(MB, color="darkorange", **THR, label=f"max={MB}")
    _shade_rejected(ax, spans)
    ax.set_ylabel("Brightness\n(mean pixel)", fontsize=8)
    ax.legend(fontsize=7, loc="upper right", ncol=3, framealpha=0.7)
    ax.grid(True, alpha=0.22)

    # ── Panel 2: Sharpness (log-compressed) ──────────────────────────────────
    ax = axes[1]
    ax.plot(times, sharp, **RAW)
    ax.plot(times, _smooth(sharp), **SMO, label="smoothed")
    ax.axhline(np.log1p(ms), color="crimson", **THR, label=f"min={ms}")
    _shade_rejected(ax, spans)
    ax.set_ylabel("Sharpness\n(log₁₊ Laplacian var)", fontsize=8)
    ax.legend(fontsize=7, loc="upper right", ncol=2, framealpha=0.7)
    ax.grid(True, alpha=0.22)

    # ── Panel 3: Entropy ──────────────────────────────────────────────────────
    ax = axes[2]
    ax.plot(times, ent, **RAW)
    ax.plot(times, _smooth(ent), **SMO, label="smoothed")
    ax.axhline(me, color="crimson", **THR, label=f"min={me}")
    _shade_rejected(ax, spans)
    ax.set_ylabel("Entropy\n(Shannon bits)", fontsize=8)
    ax.legend(fontsize=7, loc="upper right", ncol=2, framealpha=0.7)
    ax.grid(True, alpha=0.22)

    # ── Panel 4: Motion ───────────────────────────────────────────────────────
    ax = axes[3]
    p95 = np.percentile(motion, 95)
    high = motion >= p95
    ax.plot(times, motion, **RAW)
    ax.plot(times, _smooth(motion), **SMO, label="smoothed")
    ax.scatter(times[high], motion[high], s=12, color="darkorange",
               alpha=0.75, zorder=3, label=f"top 5%  (≥{p95:.1f})")
    _shade_rejected(ax, spans)
    ax.set_ylabel("Motion\n(mean |diff|)", fontsize=8)
    ax.legend(fontsize=7, loc="upper right", ncol=3, framealpha=0.7)
    ax.grid(True, alpha=0.22)

    # ── Panel 5: Interest score coloured by gate acceptance ───────────────────
    ax = axes[4]
    ax.scatter(times[passes],  iscore[passes],  s=9, color="seagreen",
               alpha=0.55, zorder=3, label="passes gates")
    ax.scatter(times[~passes], iscore[~passes], s=9, color="crimson",
               alpha=0.45, zorder=3, label="rejected")
    ax.plot(times, _smooth(iscore), color="steelblue", linewidth=1.6,
            alpha=0.75, label="smoothed")
    ax.set_ylabel("Interest score\n(entropy·log₁₊sharp·(1+motion))", fontsize=8)
    ax.grid(True, alpha=0.22)

    # Rolling acceptance rate on twin right axis
    roll_window = max(10, int(0.05 * n))
    roll_pct    = _smooth(passes.astype(float), min_window=roll_window) * 100
    ax2 = ax.twinx()
    ax2.plot(times, roll_pct, color="black", linewidth=1.1,
             linestyle=":", alpha=0.65, label=f"accept % (w={roll_window})")
    ax2.set_ylim(-5, 115)
    ax2.set_ylabel("Rolling accept %", fontsize=8)
    ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
    ax2.tick_params(axis="y", labelsize=7)

    # Merged legend
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, fontsize=7, loc="upper left",
              ncol=4, framealpha=0.75)

    axes[-1].set_xlabel("Time  (M:SS)", fontsize=9)
    axes[-1].xaxis.set_major_formatter(FuncFormatter(_mmss_formatter))

    plt.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close()
    print(f"  Figure saved → {out_path}")


def plot_grid_occupancy(records, thresholds, n_bins, max_per_cell, out_path):
    """
    Three 2D histogram panels showing how quality-passed frames distribute
    across the feature-space grid used by sample.py's diversity selector.

    Axes pairs: (brightness × sharpness),  (brightness × entropy),
                (sharpness × entropy)

    Each panel is the 2D marginal projection of the full 3D (n_bins³) grid —
    i.e. the count in each (x_bin, y_bin) cell is the sum over all bins of the
    third axis.  This lets you see which feature combinations are densely or
    sparsely populated.

    Cell annotations show the marginal frame count.  Cells whose marginal count
    equals or exceeds max_per_cell are outlined in black — those regions of
    feature space are "saturated" in at least one slice of the third axis,
    meaning some frames there will be discarded by the selector.

    Axis tick labels are in original metric units (brightness: pixel value;
    sharpness: Laplacian variance; entropy: Shannon bits).
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("  [skip] matplotlib not installed — no grid occupancy plot written")
        return

    passed = apply_gate(records, thresholds)
    if not passed:
        print("  [skip] no frames passed quality gate — nothing to plot")
        return

    features, ranges = _grid_normalize(passed)
    bins3d = np.clip((features * n_bins).astype(int), 0, n_bins - 1)

    # 3D count tensor: counts[b, s, e] = frames in that cell
    counts = np.zeros((n_bins, n_bins, n_bins), dtype=int)
    for b in bins3d:
        counts[b[0], b[1], b[2]] += 1

    # 2D marginals: sum over the third axis for each axis pair
    # axis 0 = brightness, 1 = sharpness, 2 = entropy
    marginals = [
        (0, 1, "Brightness",      "Sharpness  (log₁₊ Laplacian var)",
         ranges[0], ranges[1], counts.sum(axis=2)),   # sum over entropy
        (0, 2, "Brightness",      "Entropy  (Shannon bits)",
         ranges[0], ranges[2], counts.sum(axis=1)),   # sum over sharpness
        (1, 2, "Sharpness  (log₁₊ Laplacian var)", "Entropy  (Shannon bits)",
         ranges[1], ranges[2], counts.sum(axis=0)),   # sum over brightness
    ]

    n_cells_3d  = int((counts > 0).sum())
    n_pass      = len(passed)
    occupancy   = 100 * n_cells_3d / n_bins ** 3
    stem        = out_path.stem.replace("_grid", "")

    fig, axes = plt.subplots(1, 3, figsize=(19, 6.5))
    fig.suptitle(
        f"Feature-space grid occupancy — {stem}\n"
        f"{n_pass} quality-passed frames  ·  "
        f"{n_cells_3d} / {n_bins**3} 3D cells occupied ({occupancy:.0f}%)  ·  "
        f"grid {n_bins}³  ·  max_per_cell={max_per_cell}  ·  "
        f"panels = 2D marginals (sum over third axis)  ·  "
        f"black outline = marginal count ≥ max_per_cell",
        fontsize=8.5,
    )

    font_size = max(5, 9 - n_bins // 3)   # shrink annotations for large grids

    for ax, (_xi, _yi, xlabel, ylabel, xrange, yrange, mat) in zip(axes, marginals):
        # mat shape is (x_bins, y_bins); imshow wants (row=y, col=x) → transpose
        mat_T = mat.T

        vmax = max(int(mat_T.max()), 1)
        im = ax.pcolormesh(
            np.arange(n_bins + 1), np.arange(n_bins + 1),
            mat_T, cmap="YlOrRd", vmin=0, vmax=vmax,
        )
        plt.colorbar(im, ax=ax, label="frames (marginal sum)",
                     fraction=0.046, pad=0.04)

        # Per-cell count annotations
        for y in range(n_bins):
            for x in range(n_bins):
                count = int(mat_T[y, x])
                if count == 0:
                    continue
                text_color = "white" if count > vmax * 0.55 else "black"
                ax.text(x + 0.5, y + 0.5, str(count),
                        ha="center", va="center",
                        fontsize=font_size, color=text_color, fontweight="bold")

        # Outline saturated cells
        for y in range(n_bins):
            for x in range(n_bins):
                if mat_T[y, x] >= max_per_cell:
                    ax.add_patch(plt.Rectangle(
                        (x, y), 1, 1, fill=False,
                        edgecolor="black", linewidth=1.8, zorder=3,
                    ))

        # Original-scale tick labels at bin boundaries
        x_lo, x_hi, x_log = xrange
        y_lo, y_hi, y_log = yrange
        ax.set_xticks(np.arange(n_bins + 1))
        ax.set_xticklabels(_bin_edge_labels(x_lo, x_hi, n_bins, x_log),
                           fontsize=6.5, rotation=40, ha="right")
        ax.set_yticks(np.arange(n_bins + 1))
        ax.set_yticklabels(_bin_edge_labels(y_lo, y_hi, n_bins, y_log),
                           fontsize=6.5)
        ax.set_xlim(0, n_bins)
        ax.set_ylim(0, n_bins)
        ax.set_xlabel(xlabel, fontsize=9)
        ax.set_ylabel(ylabel, fontsize=9)
        ax.grid(False)

    plt.tight_layout()
    plt.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close()
    print(f"  Figure saved → {out_path}")


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def _synthetic_meta(video_path):
    """Fallback meta for videos that don't match the AUV naming convention."""
    print(f"  Warning: filename doesn't match expected pattern — "
          f"frame timestamps will be synthetic.")
    return {"vehicle": video_path.stem, "timestamp": "19700101T000000Z", "camera": 0}


def main():
    ap = argparse.ArgumentParser(
        description="Analyze one or more AUV video clips to calibrate sample.py thresholds.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("video_paths", nargs="+", type=Path,
                    help="One or more .mp4 clips to analyze. "
                         "CDF and grid figures aggregate across all clips; "
                         "a time-domain figure is written per clip.")
    ap.add_argument("--sample-fps",     type=float, default=DEFAULT_SAMPLE_FPS,
                    help="Frames per second of video to examine")
    ap.add_argument("--min-brightness", type=int,   default=DEFAULT_MIN_BRIGHTNESS)
    ap.add_argument("--max-brightness", type=int,   default=DEFAULT_MAX_BRIGHTNESS)
    ap.add_argument("--min-sharpness",  type=float, default=DEFAULT_MIN_SHARPNESS)
    ap.add_argument("--min-entropy",    type=float, default=DEFAULT_MIN_ENTROPY)
    ap.add_argument("--n-bins",       type=int, default=DEFAULT_N_BINS,
                    help="Bins per feature axis — must match sample.py --n-bins")
    ap.add_argument("--max-per-cell", type=int, default=DEFAULT_MAX_PER_CELL,
                    help="Max frames per grid cell — must match sample.py --max-per-cell")
    ap.add_argument("--cache-dir",    type=Path, default=DEFAULT_CACHE_DIR,
                    help="Directory for per-video metric caches")
    ap.add_argument("--no-cache",     action="store_true",
                    help="Ignore existing cache and force a full re-scan")
    ap.add_argument("--no-plot",      action="store_true",
                    help="Skip all matplotlib figures")
    ap.add_argument("--plot-dir",     type=Path, default=None,
                    help="Directory for all output figures. "
                         "Auto-named files are written here: "
                         "<stem>_time.png per clip, "
                         "<stem>[_+Nmore]_calibration.png and _grid.png combined. "
                         "Must be specified explicitly — plots are skipped if omitted "
                         "and no individual --plot-* path is given.")
    ap.add_argument("--plot-out",      type=Path, default=None,
                    help="Explicit output path for the combined CDF figure "
                         "(overrides --plot-dir for this figure)")
    ap.add_argument("--plot-grid-out", type=Path, default=None,
                    help="Explicit output path for the combined grid occupancy figure "
                         "(overrides --plot-dir for this figure)")
    args = ap.parse_args()

    missing = [p for p in args.video_paths if not p.exists()]
    if missing:
        sys.exit("Error: not found:\n" + "\n".join(f"  {p}" for p in missing))

    thresholds = {
        "min_brightness": args.min_brightness,
        "max_brightness": args.max_brightness,
        "min_sharpness":  args.min_sharpness,
        "min_entropy":    args.min_entropy,
    }
    cache_dir = None if args.no_cache else args.cache_dir
    plot_dir  = args.plot_dir
    n_videos  = len(args.video_paths)

    if plot_dir is not None:
        plot_dir.mkdir(parents=True, exist_ok=True)

    # ── Derive combined-figure output paths ───────────────────────────────────
    first = args.video_paths[0]
    base_stem = first.stem if n_videos == 1 else f"{first.stem}_+{n_videos - 1}more"

    def _combined_path(flag_value, suffix):
        """Return an explicit path or None (skip) if no plot dir was given."""
        if flag_value is not None:
            return flag_value
        if plot_dir is not None:
            return plot_dir / (base_stem + suffix)
        return None   # no output requested

    # ── Extract metrics, per video ────────────────────────────────────────────
    print(f"\nAnalyzing {n_videos} video(s)  [sample_fps={args.sample_fps}]")
    if cache_dir:
        print(f"Cache dir: {cache_dir}")
    if not args.no_plot and plot_dir is None and args.plot_out is None and args.plot_grid_out is None:
        print("(no --plot-dir specified — figures will not be written)")

    all_records = []

    for idx, video_path in enumerate(args.video_paths, 1):
        print(f"\n[{idx}/{n_videos}] {video_path.name}")
        meta    = parse_filename(video_path) or _synthetic_meta(video_path)
        records = None

        if cache_dir is not None:
            records = load_cached_metrics(cache_dir, video_path, meta, args.sample_fps)
            if records is not None:
                print(f"  [cache hit]  {len(records)} frames")

        if records is None:
            records = sample_video_metrics(video_path, meta, args.sample_fps)
            if records:
                fps      = records[0]["fps"]
                interval = max(1, int(round(fps / args.sample_fps)))
                duration = records[-1]["frame_idx"] / fps
                print(f"  fps={fps:.1f}  interval={interval}  "
                      f"duration≈{duration:.0f}s  {len(records)} frames examined")
            else:
                print(f"  [warning] no frames read — skipping")
            if cache_dir is not None and records:
                save_cached_metrics(cache_dir, video_path, args.sample_fps, records)
                print(f"  [cache saved]")

        if not records:
            continue

        all_records.extend(records)

        # Per-video time-domain figure
        if not args.no_plot and plot_dir is not None:
            time_out = plot_dir / (video_path.stem + "_time.png")
            print(f"── Time-domain figure ──────────────────────────────────────────────")
            plot_time_domain(records, thresholds, time_out)

    if not all_records:
        sys.exit("\nNo frames could be read from any video.")

    n_total = len(all_records)
    print(f"\n{'─'*70}")
    print(f"Combined: {n_total} frames across {n_videos} video(s)\n")

    # ── 1. Distributions ─────────────────────────────────────────────────────
    print("── 1. Metric distributions (all examined frames) ───────────────────")
    print_distributions(all_records)

    # ── 2. Gate evaluation ───────────────────────────────────────────────────
    print("\n── 2. Quality gate evaluation ──────────────────────────────────────")
    print_gate_evaluation(all_records, thresholds)

    # ── 3. Threshold sweep ───────────────────────────────────────────────────
    print("\n── 3. Per-gate threshold sweep (to achieve target pass rates) ──────")
    print_threshold_sweep(all_records, thresholds)

    # ── 4. Combined CDF figure ────────────────────────────────────────────────
    plot_out = _combined_path(args.plot_out, "_calibration.png")
    if not args.no_plot and plot_out is not None:
        print("\n── 4. CDF figure ───────────────────────────────────────────────────")
        plot_cdfs(all_records, thresholds, plot_out)

    # ── 5. Combined grid occupancy figure ─────────────────────────────────────
    grid_out = _combined_path(args.plot_grid_out, "_grid.png")
    if not args.no_plot and grid_out is not None:
        print("── 5. Grid occupancy figure ────────────────────────────────────────")
        plot_grid_occupancy(all_records, thresholds, args.n_bins, args.max_per_cell, grid_out)


if __name__ == "__main__":
    main()
