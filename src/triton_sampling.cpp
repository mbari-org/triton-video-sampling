#include "triton_sampling.hpp"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <fstream>
#include <mutex>
#include <regex>
#include <sys/stat.h>

#include <opencv2/imgproc.hpp>
#include <opencv2/videoio.hpp>

#include <nlohmann/json.hpp>

using json = nlohmann::json;

// ── Filename / timestamp ──────────────────────────────────────────────────────

static const std::regex FILENAME_RE(
    "(.+?)_(\\d{8}T\\d{6}Z?)_Cam(\\d)_.+\\.mp4");

std::optional<FileMeta> parse_filename(const fs::path& path) {
    std::smatch m;
    std::string name = path.filename().string();
    if (!std::regex_match(name, m, FILENAME_RE))
        return std::nullopt;
    return FileMeta{m[1], m[2], std::stoi(m[3])};
}

std::string frame_iso(const std::string& start_ts, int frame_idx, double fps) {
    struct tm tm = {};
    std::string ts = start_ts;
    if (!ts.empty() && ts.back() == 'Z') ts.pop_back();
    strptime(ts.c_str(), "%Y%m%dT%H%M%S", &tm);
    time_t t = timegm(&tm) + static_cast<time_t>(frame_idx / fps);
    struct tm* g = gmtime(&t);
    char buf[20];
    strftime(buf, sizeof(buf), "%Y%m%dT%H%M%SZ", g);
    return buf;
}

// ── Per-frame metrics ─────────────────────────────────────────────────────────

double compute_sharpness(const cv::Mat& gray) {
    cv::Mat lap;
    cv::Laplacian(gray, lap, CV_64F);
    cv::Scalar mean, stddev;
    cv::meanStdDev(lap, mean, stddev);
    return stddev[0] * stddev[0];  // variance = stddev²
}

double compute_entropy(const cv::Mat& gray) {
    cv::Mat hist;
    int sz = 256;
    float range[] = {0.f, 256.f};
    const float* ranges = range;
    cv::calcHist(&gray, 1, nullptr, cv::Mat(), hist, 1, &sz, &ranges);
    double total = cv::sum(hist)[0];
    double entropy = 0.0;
    for (int i = 0; i < 256; ++i) {
        double p = hist.at<float>(i) / total;
        if (p > 0.0) entropy -= p * std::log2(p);
    }
    return entropy;
}

// ── Video scanning ────────────────────────────────────────────────────────────

// GStreamer's global plugin/registry state is not thread-safe during open/close.
// Serialize VideoCapture construction to prevent concurrent init crashes.
static std::mutex s_cap_open_mutex;

std::vector<FrameRecord> sample_video_metrics(
    const fs::path& video_path, const FileMeta& meta, double sample_fps)
{
    cv::VideoCapture cap;
    {
        std::lock_guard<std::mutex> lk(s_cap_open_mutex);
        cap.open(video_path.string());
    }
    if (!cap.isOpened()) return {};

    double fps = cap.get(cv::CAP_PROP_FPS);
    if (fps <= 0.0) fps = 10.0;
    int interval = std::max(1, static_cast<int>(std::round(fps / sample_fps)));

    std::vector<FrameRecord> records;
    cv::Mat frame, gray, prev_gray;
    int idx = 0;

    while (cap.read(frame)) {
        if (frame.empty()) { ++idx; continue; }
        if (idx % interval == 0) {
            cv::cvtColor(frame, gray, cv::COLOR_BGR2GRAY);

            double brightness = cv::mean(gray)[0];
            double sharpness  = compute_sharpness(gray);
            double entropy    = compute_entropy(gray);
            double motion     = 0.0;
            if (!prev_gray.empty()) {
                cv::Mat diff;
                cv::absdiff(gray, prev_gray, diff);
                motion = cv::mean(diff)[0];
            }
            gray.copyTo(prev_gray);

            records.push_back({video_path, meta, idx, fps,
                               frame_iso(meta.timestamp, idx, fps),
                               brightness, sharpness, entropy, motion});
        }
        ++idx;
    }
    cap.release();
    return records;
}

std::vector<std::pair<fs::path, FileMeta>> collect_videos(
    const fs::path& root_dir, int target_camera, int max_videos)
{
    std::vector<fs::path> paths;
    for (const auto& e : fs::directory_iterator(
            root_dir, fs::directory_options::skip_permission_denied))
        if (e.is_regular_file() && e.path().extension() == ".mp4")
            paths.push_back(e.path());
    std::sort(paths.begin(), paths.end());

    std::vector<std::pair<fs::path, FileMeta>> videos;
    for (const auto& p : paths) {
        if (auto meta = parse_filename(p); meta && meta->camera == target_camera) {
            videos.emplace_back(p, *meta);
            if (max_videos > 0 && static_cast<int>(videos.size()) >= max_videos)
                break;
        }
    }
    return videos;
}

// ── Metric cache ──────────────────────────────────────────────────────────────

static constexpr int CACHE_VERSION = 1;

// FNV-1a 64-bit hash — fast, good distribution, no extra dependency.
// NOTE: cache files are not interchangeable with the Python tool's SHA1-keyed caches.
static uint64_t fnv1a(const std::string& s) {
    uint64_t h = 14695981039346656037ULL;
    for (unsigned char c : s) { h ^= c; h *= 1099511628211ULL; }
    return h;
}

static fs::path cache_file(const fs::path& cache_dir, const fs::path& video_path) {
    uint64_t h = fnv1a(fs::canonical(video_path).string());
    char buf[17];
    std::snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(h));
    return cache_dir / (std::string(buf) + ".json");
}

static json make_fingerprint(const fs::path& vp, double sample_fps) {
    struct ::stat st;
    ::stat(vp.c_str(), &st);
    return {{"version",    CACHE_VERSION},
            {"sample_fps", sample_fps},
            {"mtime",      static_cast<double>(st.st_mtime)},
            {"size",       static_cast<int64_t>(st.st_size)}};
}

std::optional<std::vector<FrameRecord>> load_cached_metrics(
    const fs::path& cache_dir, const fs::path& video_path,
    const FileMeta& meta, double sample_fps)
{
    auto cp = cache_file(cache_dir, video_path);
    if (!fs::exists(cp)) return std::nullopt;

    json cached;
    try { std::ifstream(cp) >> cached; } catch (...) { return std::nullopt; }

    auto fp = make_fingerprint(video_path, sample_fps);
    for (auto& [k, v] : fp.items())
        if (!cached.contains(k) || cached[k] != v) return std::nullopt;

    std::vector<FrameRecord> records;
    records.reserve(cached["records"].size());
    for (const auto& r : cached["records"])
        records.push_back({video_path, meta,
            r["frame_idx"].get<int>(),    r["fps"].get<double>(),
            r["frame_ts"].get<std::string>(),
            r["brightness"].get<double>(), r["sharpness"].get<double>(),
            r["entropy"].get<double>(),    r["motion"].get<double>()});
    return records;
}

void save_cached_metrics(
    const fs::path& cache_dir, const fs::path& video_path,
    double sample_fps, const std::vector<FrameRecord>& records)
{
    fs::create_directories(cache_dir);
    auto cp  = cache_file(cache_dir, video_path);
    auto tmp = fs::path(cp).replace_extension(".tmp");

    json payload = make_fingerprint(video_path, sample_fps);
    json recs = json::array();
    for (const auto& r : records)
        recs.push_back({{"frame_idx",  r.frame_idx}, {"fps",        r.fps},
                        {"frame_ts",   r.frame_ts},  {"brightness", r.brightness},
                        {"sharpness",  r.sharpness}, {"entropy",    r.entropy},
                        {"motion",     r.motion}});
    payload["records"] = std::move(recs);
    { std::ofstream(tmp) << payload.dump(); }
    fs::rename(tmp, cp);
}
