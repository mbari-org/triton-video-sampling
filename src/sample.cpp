#include "triton_sampling.hpp"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <iomanip>
#include <map>
#include <mutex>
#include <numeric>
#include <sstream>
#include <unordered_map>
#include <vector>

#include <opencv2/imgcodecs.hpp>
#include <opencv2/videoio.hpp>

#include <CLI/CLI.hpp>

// ── Defaults ──────────────────────────────────────────────────────────────────

static constexpr const char* D_ROOT_DIR =
    "/run/user/1000/gvfs/smb-share:server=thalassa,share=m3_proj_bioinspiration"
    "/Triton/2025/09/04/Recordings";
static constexpr int    D_CAMERA         = 1;
static constexpr double D_SAMPLE_FPS     = 1.0;
static constexpr int    D_MAX_FRAMES     = 5000;
static constexpr double D_MIN_GAP        = 1.0;
static constexpr int    D_MIN_BRIGHTNESS = 12;
static constexpr int    D_MAX_BRIGHTNESS = 243;
static constexpr double D_MIN_SHARPNESS  = 15.0;
static constexpr double D_MIN_ENTROPY    = 2.5;
static constexpr int    D_N_BINS         = 8;
static constexpr const char* D_OUTPUT_DIR = "./sampled_frames";
static constexpr const char* D_CACHE_DIR  = "./.metric_cache_cpp";

// ── Helpers ───────────────────────────────────────────────────────────────────

static double interest_score(const FrameRecord& r) {
    return r.entropy * std::log1p(r.sharpness) * (1.0 + r.motion);
}

// Linear-interpolation percentile matching numpy's default behaviour.
static float percentile(std::vector<float> v, double p) {
    if (v.empty()) return 0.f;
    std::sort(v.begin(), v.end());
    int n = static_cast<int>(v.size());
    if (n == 1) return v[0];
    double idx  = (p / 100.0) * (n - 1);
    int    lo   = static_cast<int>(idx);
    if (lo >= n - 1) return v[n - 1];
    double frac = idx - lo;
    return static_cast<float>(v[lo] * (1.0 - frac) + v[lo + 1] * frac);
}

// ── Quality gate ──────────────────────────────────────────────────────────────

static std::vector<FrameRecord> apply_quality_gate(
    std::vector<FrameRecord> records,
    int min_brightness, int max_brightness,
    double min_sharpness, double min_entropy)
{
    records.erase(
        std::remove_if(records.begin(), records.end(), [&](const FrameRecord& r) {
            return r.brightness < min_brightness
                || r.brightness > max_brightness
                || r.sharpness  < min_sharpness
                || r.entropy    < min_entropy;
        }),
        records.end());
    return records;
}

static void print_metric_stats(const std::vector<FrameRecord>& c) {
    if (c.empty()) return;
    auto stat = [&](const char* name, double FrameRecord::*field) {
        std::vector<float> v;
        v.reserve(c.size());
        for (const auto& r : c) v.push_back(static_cast<float>(r.*field));
        std::sort(v.begin(), v.end());
        std::printf("  %-12s  min=%.1f  p5=%.1f  median=%.1f  p95=%.1f  max=%.1f\n",
            name,
            static_cast<double>(v.front()),
            static_cast<double>(percentile(v, 5)),
            static_cast<double>(percentile(v, 50)),
            static_cast<double>(percentile(v, 95)),
            static_cast<double>(v.back()));
    };
    stat("brightness", &FrameRecord::brightness);
    stat("sharpness",  &FrameRecord::sharpness);
    stat("entropy",    &FrameRecord::entropy);
    stat("motion",     &FrameRecord::motion);
}

// ── Diversity selection ───────────────────────────────────────────────────────

static std::vector<FrameRecord> temporal_filter(
    const std::vector<FrameRecord>& candidates, double min_gap_sec)
{
    std::map<std::string, std::vector<std::size_t>> by_video;
    for (std::size_t i = 0; i < candidates.size(); i++)
        by_video[candidates[i].video_path.string()].push_back(i);

    std::vector<FrameRecord> kept;
    for (auto& [_, indices] : by_video) {
        std::sort(indices.begin(), indices.end(),
            [&](std::size_t a, std::size_t b) {
                return candidates[a].frame_idx < candidates[b].frame_idx;
            });
        double last_idx = -1e9;
        double fps = candidates[indices[0]].fps;
        for (std::size_t i : indices) {
            const auto& r = candidates[i];
            if ((r.frame_idx - last_idx) / fps >= min_gap_sec) {
                kept.push_back(r);
                last_idx = r.frame_idx;
            }
        }
    }
    return kept;
}

static std::vector<FrameRecord> grid_diversity(
    const std::vector<FrameRecord>& candidates, int max_frames,
    double min_gap_sec, int n_bins, int max_per_cell)
{
    auto after_temporal = temporal_filter(candidates, min_gap_sec);
    std::printf("After temporal filter (%.1fs gap):  %zu\n",
                min_gap_sec, after_temporal.size());
    if (after_temporal.empty()) return {};

    std::size_t n = after_temporal.size();

    // Build per-dimension feature vectors then normalize to [0,1] via 2nd–98th percentile.
    std::vector<float> bright(n), sharp(n), ent(n);
    for (std::size_t i = 0; i < n; i++) {
        bright[i] = static_cast<float>(after_temporal[i].brightness);
        sharp[i]  = std::log1p(static_cast<float>(after_temporal[i].sharpness));
        ent[i]    = static_cast<float>(after_temporal[i].entropy);
    }

    auto pnorm = [&](std::vector<float> x) {
        float lo = percentile(x, 2), hi = percentile(x, 98);
        if (hi <= lo) return std::vector<float>(x.size(), 0.f);
        for (auto& v : x) v = std::clamp((v - lo) / (hi - lo), 0.f, 1.f);
        return x;
    };
    bright = pnorm(std::move(bright));
    sharp  = pnorm(std::move(sharp));
    ent    = pnorm(std::move(ent));

    auto bin = [&](float v) { return std::clamp(static_cast<int>(v * n_bins), 0, n_bins - 1); };

    std::unordered_map<int, std::vector<std::size_t>> cell_map;
    cell_map.reserve(static_cast<std::size_t>(n_bins * n_bins * n_bins));
    for (std::size_t i = 0; i < n; i++) {
        int key = bin(bright[i])
                + bin(sharp[i]) * n_bins
                + bin(ent[i])   * n_bins * n_bins;
        cell_map[key].push_back(i);
    }

    std::vector<FrameRecord> grid_kept;
    for (auto& [_, indices] : cell_map) {
        std::sort(indices.begin(), indices.end(),
            [&](std::size_t a, std::size_t b) {
                return interest_score(after_temporal[a]) > interest_score(after_temporal[b]);
            });
        int limit = std::min(static_cast<int>(indices.size()), max_per_cell);
        for (int j = 0; j < limit; j++)
            grid_kept.push_back(after_temporal[indices[j]]);
    }

    std::printf("After grid filter (%d\xc2\xb3 cells, \xe2\x89\xa4%d/cell):  %zu  (%zu occupied cells)\n",
                n_bins, max_per_cell, grid_kept.size(), cell_map.size());

    if (static_cast<int>(grid_kept.size()) > max_frames) {
        std::sort(grid_kept.begin(), grid_kept.end(),
            [](const FrameRecord& a, const FrameRecord& b) {
                return interest_score(a) > interest_score(b);
            });
        grid_kept.resize(max_frames);
        std::printf("Trimmed to budget:  %d\n", max_frames);
    }

    return grid_kept;
}

// ── Frame saving ──────────────────────────────────────────────────────────────

static int save_frames(
    const std::vector<FrameRecord>& selected, const fs::path& output_dir,
    const std::string& format)
{
    std::map<std::string, std::vector<std::size_t>> by_video;
    for (std::size_t i = 0; i < selected.size(); i++)
        by_video[selected[i].video_path.string()].push_back(i);

    int total_saved = 0;
    for (auto& [video_str, indices] : by_video) {
        std::sort(indices.begin(), indices.end(),
            [&](std::size_t a, std::size_t b) {
                return selected[a].frame_idx < selected[b].frame_idx;
            });

        cv::VideoCapture cap(video_str);
        if (!cap.isOpened()) {
            std::printf("[error] cannot reopen %s\n",
                        fs::path(video_str).filename().c_str());
            continue;
        }

        int prev_idx   = -2;
        int clip_saved = 0;
        for (std::size_t i : indices) {
            const auto& r = selected[i];
            if (r.frame_idx != prev_idx + 1)
                cap.set(cv::CAP_PROP_POS_FRAMES, static_cast<double>(r.frame_idx));

            cv::Mat frame;
            if (!cap.read(frame)) continue;

            std::ostringstream stem;
            stem << r.meta.vehicle << "_Cam" << r.meta.camera
                 << "_" << r.frame_ts
                 << "_" << std::setw(7) << std::setfill('0') << r.frame_idx;
            cv::imwrite((output_dir / (stem.str() + format)).string(), frame);

            prev_idx = r.frame_idx;
            ++clip_saved;
            ++total_saved;
        }
        cap.release();
        std::printf("  %s: %d frames saved\n",
                    fs::path(video_str).filename().c_str(), clip_saved);
    }
    return total_saved;
}

// ── Main ──────────────────────────────────────────────────────────────────────

int main(int argc, char* argv[]) {
    CLI::App app{"Sparse, diverse frame sampler for AUV midwater transect video."};
    app.formatter(std::make_shared<CLI::Formatter>());

    std::string root_dir    = D_ROOT_DIR;
    std::string output_dir  = D_OUTPUT_DIR;
    std::string cache_dir   = D_CACHE_DIR;
    std::string format      = ".png";
    int         camera          = D_CAMERA;
    double      sample_fps      = D_SAMPLE_FPS;
    int         max_frames      = D_MAX_FRAMES;
    double      min_gap         = D_MIN_GAP;
    int         min_brightness  = D_MIN_BRIGHTNESS;
    int         max_brightness  = D_MAX_BRIGHTNESS;
    double      min_sharpness   = D_MIN_SHARPNESS;
    double      min_entropy     = D_MIN_ENTROPY;
    int         n_bins          = D_N_BINS;
    int         max_per_cell    = -1;
    bool        no_cache        = false;
    int         max_videos      = -1;
    int         jobs            = 1;

    app.add_option("--root-dir",       root_dir,       "Root directory to search for .mp4 files")
       ->capture_default_str();
    app.add_option("--camera",         camera,         "Camera index (matches Cam<N> in filename)")
       ->capture_default_str();
    app.add_option("--sample-fps",     sample_fps,     "Frames per second to examine in pass 1")
       ->capture_default_str();
    app.add_option("--max-frames",     max_frames,     "Target number of output frames")
       ->capture_default_str();
    app.add_option("--min-gap",        min_gap,        "Min seconds between selected frames in same clip")
       ->capture_default_str();
    app.add_option("--min-brightness", min_brightness, "Min mean pixel value (rejects near-black frames)")
       ->capture_default_str();
    app.add_option("--max-brightness", max_brightness, "Max mean pixel value (rejects overexposed frames)")
       ->capture_default_str();
    app.add_option("--min-sharpness",  min_sharpness,  "Min Laplacian variance (rejects blurry frames)")
       ->capture_default_str();
    app.add_option("--min-entropy",    min_entropy,    "Min Shannon entropy in bits (rejects featureless frames)")
       ->capture_default_str();
    app.add_option("--n-bins",         n_bins,         "Bins per feature axis (n³ total cells)")
       ->capture_default_str();
    app.add_option("--max-per-cell",   max_per_cell,   "Max candidates per grid cell (default: ceil(max-frames/n-bins³))")
       ->capture_default_str();
    app.add_option("--output-dir",     output_dir,     "Directory to write selected frames")
       ->capture_default_str();
    app.add_option("--format",         format,         "Output format (.png, .jpg, .jpeg)")
       ->capture_default_str();
    app.add_option("--cache-dir",      cache_dir,
                   "Directory for per-video metric caches (pass 1). "
                   "Note: uses a different hash than the Python tool; "
                   "caches are not shared between the two.")
       ->capture_default_str();
    app.add_flag  ("--no-cache",       no_cache,       "Ignore existing cache; force full re-scan");
    app.add_option("--max-videos",     max_videos,     "Max videos to process (for testing; -1 = unlimited)")
       ->capture_default_str();
    app.add_option("--jobs",           jobs,           "Parallel threads for pass 1 (requires OpenMP build)")
       ->capture_default_str();

    CLI11_PARSE(app, argc, argv);

    if (max_per_cell <= 0)
        max_per_cell = std::max(1,
            static_cast<int>(std::ceil(
                static_cast<double>(max_frames) / (n_bins * n_bins * n_bins))));

    fs::create_directories(output_dir);

    // ── Find videos ──────────────────────────────────────────────────────────
    auto videos = collect_videos(root_dir, camera, max_videos);
    std::printf("Found %zu video(s) for camera %d\n\n", videos.size(), camera);

    // ── Pass 1: metric extraction ────────────────────────────────────────────
    std::printf("── Pass 1: metric extraction ──────────────────────────────────────\n");

    std::mutex output_mutex;
    std::vector<std::vector<FrameRecord>> per_video(videos.size());

#ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 1) num_threads(jobs) if(jobs > 1)
#endif
    for (int i = 0; i < static_cast<int>(videos.size()); i++) {
        const fs::path& path = videos[i].first;
        const FileMeta& meta = videos[i].second;

        std::vector<FrameRecord> raw;
        bool cache_hit = false;

        if (!no_cache) {
            if (auto cached = load_cached_metrics(cache_dir, path, meta, sample_fps)) {
                raw       = std::move(*cached);
                cache_hit = true;
            }
        }

        if (!cache_hit) {
            raw = sample_video_metrics(path, meta, sample_fps);
            if (!no_cache && !raw.empty())
                save_cached_metrics(cache_dir, path, sample_fps, raw);
        }

        auto filtered = apply_quality_gate(raw,
            min_brightness, max_brightness, min_sharpness, min_entropy);

        {
            std::lock_guard<std::mutex> lk(output_mutex);
            if (cache_hit) {
                std::printf("%s\n  [cache hit]  %zu frames  \xe2\x86\x92  %zu quality-passed\n",
                    path.filename().c_str(), raw.size(), filtered.size());
            } else {
                double fps    = raw.empty() ? 0.0 : raw[0].fps;
                int interval  = raw.empty() ? 0 :
                    std::max(1, static_cast<int>(std::round(fps / sample_fps)));
                std::printf("%s\n  fps=%.1f  interval=%d  %zu frames examined  \xe2\x86\x92  %zu quality-passed\n",
                    path.filename().c_str(), fps, interval, raw.size(), filtered.size());
            }
            std::fflush(stdout);
        }

        per_video[i] = std::move(filtered);
    }

    std::vector<FrameRecord> all_candidates;
    for (auto& pv : per_video)
        for (auto& r : pv)
            all_candidates.push_back(std::move(r));

    std::printf("\nTotal quality candidates: %zu\n", all_candidates.size());
    if (all_candidates.empty()) {
        std::printf(
            "\nNo candidates survived quality gates.\n"
            "Run calibrate.py on a representative clip to see metric distributions\n"
            "and tune --min-brightness, --min-sharpness, --min-entropy accordingly.\n");
        return 0;
    }

    std::printf("\nMetric distributions (quality-passed candidates):\n");
    print_metric_stats(all_candidates);

    // ── Pass 2: diversity selection ──────────────────────────────────────────
    std::printf("\n── Pass 2: diversity selection ─────────────────────────────────────\n");
    auto selected = grid_diversity(all_candidates, max_frames, min_gap, n_bins, max_per_cell);
    std::printf("Final selection: %zu frames\n", selected.size());
    if (selected.empty()) {
        std::printf("No frames selected — try --max-frames or --min-gap.\n");
        return 0;
    }

    // ── Pass 3: save ─────────────────────────────────────────────────────────
    std::printf("\n── Pass 3: saving frames ────────────────────────────────────────────\n");
    int saved = save_frames(selected, output_dir, format);
    std::printf("\nDone. %d frames written to %s/\n", saved, output_dir.c_str());
    return 0;
}
