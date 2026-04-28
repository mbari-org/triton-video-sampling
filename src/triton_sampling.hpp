#pragma once

#include <filesystem>
#include <optional>
#include <string>
#include <utility>
#include <vector>

#include <opencv2/core.hpp>

namespace fs = std::filesystem;

// Metadata parsed from an AUV clip filename.
struct FileMeta {
    std::string vehicle;
    std::string timestamp;  // "YYYYMMDDTHHMMSSZ"
    int         camera = 0;
};

// All metrics and identifying fields for one examined frame.
struct FrameRecord {
    fs::path    video_path;
    FileMeta    meta;
    int         frame_idx  = 0;
    double      fps        = 0.0;
    std::string frame_ts;
    double      brightness = 0.0;
    double      sharpness  = 0.0;
    double      entropy    = 0.0;
    double      motion     = 0.0;
};

// ── Filename / timestamp ──────────────────────────────────────────────────────

std::optional<FileMeta> parse_filename(const fs::path& path);
std::string             frame_iso(const std::string& start_ts, int frame_idx, double fps);

// ── Per-frame metrics ─────────────────────────────────────────────────────────

double compute_sharpness(const cv::Mat& gray);
double compute_entropy(const cv::Mat& gray);

// ── Video scanning ────────────────────────────────────────────────────────────

std::vector<FrameRecord> sample_video_metrics(
    const fs::path& video_path, const FileMeta& meta, double sample_fps = 2.0);

std::vector<std::pair<fs::path, FileMeta>> collect_videos(
    const fs::path& root_dir, int target_camera, int max_videos = -1);

// ── Metric cache ──────────────────────────────────────────────────────────────

std::optional<std::vector<FrameRecord>> load_cached_metrics(
    const fs::path& cache_dir, const fs::path& video_path,
    const FileMeta& meta, double sample_fps);

void save_cached_metrics(
    const fs::path& cache_dir, const fs::path& video_path,
    double sample_fps, const std::vector<FrameRecord>& records);
