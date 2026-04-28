#include "triton_sampling.hpp"

#include <algorithm>
#include <cstdio>
#include <iomanip>
#include <map>
#include <numeric>
#include <vector>

#include <CLI/CLI.hpp>

// ── Defaults (keep in sync with sample.cpp) ──────────────────────────────────

static constexpr double D_SAMPLE_FPS     = 2.0;
static constexpr int    D_MIN_BRIGHTNESS = 12;
static constexpr int    D_MAX_BRIGHTNESS = 243;
static constexpr double D_MIN_SHARPNESS  = 15.0;
static constexpr double D_MIN_ENTROPY    = 2.5;
static constexpr int    D_N_BINS         = 8;
static constexpr int    D_MAX_PER_CELL   = -1;
static constexpr const char* D_CACHE_DIR = "./.metric_cache_cpp";

// ── Helpers ───────────────────────────────────────────────────────────────────

static std::string repeat_str(const std::string& s, std::size_t count) {
    std::string result;
    result.reserve(s.length() * count);
    for (std::size_t i = 0; i < count; ++i)
        result += s;
    return result;
}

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

// ── Analysis ──────────────────────────────────────────────────────────────────

static void print_distributions(const std::vector<FrameRecord>& records) {
    constexpr double PCTS[] = {2, 5, 10, 25, 50, 75, 90, 95, 98};
    std::printf("  %-14s", "metric");
    for (double p : PCTS)
        std::printf("  %5s", (std::string("p") + std::to_string(int(p))).c_str());
    std::printf("\n  %s\n", repeat_str("─", 14 + 7*9).c_str());

    auto print_row = [&](const char* label, double FrameRecord::*field) {
        std::vector<float> vals;
        vals.reserve(records.size());
        for (const auto& r : records)
            vals.push_back(static_cast<float>(r.*field));
        
        std::printf("  %-14s", label);
        for (double p : PCTS)
            std::printf("  %5.1f", static_cast<double>(percentile(vals, p)));
        std::printf("\n");
    };

    print_row("brightness", &FrameRecord::brightness);
    print_row("sharpness",  &FrameRecord::sharpness);
    print_row("entropy",    &FrameRecord::entropy);
    print_row("motion",     &FrameRecord::motion);
}

static void print_gate_evaluation(
    const std::vector<FrameRecord>& records,
    int min_brightness, int max_brightness,
    double min_sharpness, double min_entropy)
{
    int n = static_cast<int>(records.size());
    
    auto count_rejects = [&](auto pred, const char* label, auto setting) {
        int count = 0;
        for (const auto& r : records)
            if (!pred(r))
                ++count;
        std::printf("  %-22s  %-6s  rejects %5d / %d  (%5.1f%%)\n",
                    label, std::to_string(setting).c_str(), count, n,
                    100.0 * count / n);
    };

    count_rejects([=](const auto& r) { return r.brightness >= min_brightness; },
                  "MIN_BRIGHTNESS", min_brightness);
    count_rejects([=](const auto& r) { return r.brightness <= max_brightness; },
                  "MAX_BRIGHTNESS", max_brightness);
    count_rejects([=](const auto& r) { return r.sharpness >= min_sharpness; },
                  "MIN_SHARPNESS", min_sharpness);
    count_rejects([=](const auto& r) { return r.entropy >= min_entropy; },
                  "MIN_ENTROPY", min_entropy);

    int passed = 0;
    for (const auto& r : records) {
        if (r.brightness >= min_brightness && r.brightness <= max_brightness &&
            r.sharpness >= min_sharpness && r.entropy >= min_entropy)
            ++passed;
    }
    std::printf("  %-22s         passes %5d / %d  (%5.1f%%)\n",
                "All gates combined", passed, n, 100.0 * passed / n);
}

static void print_threshold_sweep(
    const std::vector<FrameRecord>& records,
    int min_brightness, int max_brightness,
    double min_sharpness, double min_entropy)
{
    constexpr double TARGET_RATES[] = {0.80, 0.60, 0.40, 0.20};
    constexpr int COL_W = 9;

    std::vector<float> bright, sharp, ent;
    bright.reserve(records.size());
    sharp.reserve(records.size());
    ent.reserve(records.size());
    for (const auto& r : records) {
        bright.push_back(static_cast<float>(r.brightness));
        sharp.push_back(static_cast<float>(r.sharpness));
        ent.push_back(static_cast<float>(r.entropy));
    }

    std::printf("  %-22s%-*s", "gate", COL_W, "current");
    for (double r : TARGET_RATES)
        std::printf("%-*s", COL_W, (std::to_string(int(r * 100)) + "%").c_str());
    std::printf("\n  %s\n", repeat_str("─", 22 + COL_W * (1 + 4)).c_str());

    auto print_row = [&](const char* label, auto current, const std::vector<float>& vals,
                         bool is_min_gate) {
        std::printf("  %-22s%-*d", label, COL_W, current);
        for (double rate : TARGET_RATES) {
            double pct = is_min_gate ? (1 - rate) * 100 : rate * 100;
            std::printf("%-*.1f", COL_W, static_cast<double>(percentile(vals, pct)));
        }
        std::printf("\n");
    };

    print_row("MIN_BRIGHTNESS", min_brightness, bright, true);
    print_row("MAX_BRIGHTNESS", max_brightness, bright, false);
    print_row("MIN_SHARPNESS",  static_cast<int>(min_sharpness), sharp, true);
    print_row("MIN_ENTROPY",    static_cast<int>(min_entropy), ent, true);

    std::printf("\n  NOTE: each column shows the threshold value that passes that fraction\n");
    std::printf("  of frames *for that gate alone* \u2014 combined pass rate will be lower.\n");
}

// ── Main ──────────────────────────────────────────────────────────────────────

int main(int argc, char* argv[]) {
    CLI::App app{"Analyze AUV video clips to calibrate quality thresholds.\n\n"
                 "Reports metric distributions, gate evaluation, and threshold sweep.\n"
                 "For visualization plots, use the Python calibrate.py tool."};

    std::vector<std::string> video_paths;
    double      sample_fps      = D_SAMPLE_FPS;
    int         min_brightness  = D_MIN_BRIGHTNESS;
    int         max_brightness  = D_MAX_BRIGHTNESS;
    double      min_sharpness   = D_MIN_SHARPNESS;
    double      min_entropy     = D_MIN_ENTROPY;
    int         n_bins          = D_N_BINS;
    int         max_per_cell    = D_MAX_PER_CELL;
    std::string cache_dir       = D_CACHE_DIR;
    bool        no_cache        = false;

    app.add_option("video_paths", video_paths, "One or more .mp4 clips to analyze")
       ->required();
    app.add_option("--sample-fps",     sample_fps,     "Frames per second to examine")
       ->capture_default_str();
    app.add_option("--min-brightness", min_brightness, "Lower brightness threshold")
       ->capture_default_str();
    app.add_option("--max-brightness", max_brightness, "Upper brightness threshold")
       ->capture_default_str();
    app.add_option("--min-sharpness",  min_sharpness,  "Sharpness threshold")
       ->capture_default_str();
    app.add_option("--min-entropy",    min_entropy,    "Entropy threshold")
       ->capture_default_str();
    app.add_option("--n-bins",         n_bins,         "Grid bins per axis")
       ->capture_default_str();
    app.add_option("--max-per-cell",   max_per_cell,   "Max frames per grid cell (-1 = auto)")
       ->capture_default_str();
    app.add_option("--cache-dir",      cache_dir,      "Directory for per-video metric caches")
       ->capture_default_str();
    app.add_flag  ("--no-cache",       no_cache,       "Ignore cache; force re-scan");

    CLI11_PARSE(app, argc, argv);

    if (max_per_cell <= 0) {
        max_per_cell = std::max(1,
            static_cast<int>(std::ceil(5000.0 / (n_bins * n_bins * n_bins))));
    }

    // Validate video paths
    std::vector<fs::path> videos;
    for (const auto& p : video_paths) {
        fs::path path(p);
        if (!fs::exists(path)) {
            std::fprintf(stderr, "Error: file not found: %s\n", p.c_str());
            return 1;
        }
        videos.push_back(path);
    }

    std::printf("\nAnalyzing %zu video(s)  [sample_fps=%.1f]\n", videos.size(), sample_fps);
    if (!no_cache)
        std::printf("Cache dir: %s\n", cache_dir.c_str());

    // Extract metrics from all videos
    std::vector<FrameRecord> all_records;

    for (std::size_t idx = 0; idx < videos.size(); ++idx) {
        const fs::path& video_path = videos[idx];
        std::printf("\n[%zu/%zu] %s\n", idx + 1, videos.size(), video_path.filename().c_str());

        auto meta = parse_filename(video_path);
        if (!meta) {
            std::printf("  Warning: filename doesn't match expected pattern\n");
            meta = FileMeta{video_path.stem().string(), "19700101T000000Z", 0};
        }

        std::vector<FrameRecord> records;
        bool cache_hit = false;

        if (!no_cache) {
            if (auto cached = load_cached_metrics(cache_dir, video_path, *meta, sample_fps)) {
                records = std::move(*cached);
                cache_hit = true;
                std::printf("  [cache hit]  %zu frames\n", records.size());
            }
        }

        if (!cache_hit) {
            records = sample_video_metrics(video_path, *meta, sample_fps);
            if (!records.empty()) {
                double fps = records[0].fps;
                int interval = std::max(1, static_cast<int>(std::round(fps / sample_fps)));
                double duration = records.back().frame_idx / fps;
                std::printf("  fps=%.1f  interval=%d  duration≈%.0fs  %zu frames examined\n",
                           fps, interval, duration, records.size());
                
                if (!no_cache) {
                    save_cached_metrics(cache_dir, video_path, sample_fps, records);
                    std::printf("  [cache saved]\n");
                }
            } else {
                std::printf("  [warning] no frames read \u2014 skipping\n");
            }
        }

        all_records.insert(all_records.end(), records.begin(), records.end());
    }

    if (all_records.empty()) {
        std::fprintf(stderr, "\nNo frames could be read from any video.\n");
        return 1;
    }

    std::printf("\n%s\n", repeat_str("─", 70).c_str());
    std::printf("Combined: %zu frames across %zu video(s)\n\n", 
                all_records.size(), videos.size());

    // ── 1. Distributions ──────────────────────────────────────────────────────
    std::printf("\u2500\u2500 1. Metric distributions (all examined frames) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n");
    print_distributions(all_records);

    // ── 2. Gate evaluation ────────────────────────────────────────────────────
    std::printf("\n\u2500\u2500 2. Quality gate evaluation \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n");
    print_gate_evaluation(all_records, min_brightness, max_brightness,
                         min_sharpness, min_entropy);

    // ── 3. Threshold sweep ────────────────────────────────────────────────────
    std::printf("\n\u2500\u2500 3. Per-gate threshold sweep (to achieve target pass rates) \u2500\u2500\u2500\u2500\u2500\u2500\n");
    print_threshold_sweep(all_records, min_brightness, max_brightness,
                         min_sharpness, min_entropy);

    std::printf("\nFor visualization plots (CDF, time-domain, grid occupancy),\n");
    std::printf("use the Python calibrate.py tool with matplotlib installed.\n");

    return 0;
}
