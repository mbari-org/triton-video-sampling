# Triton Video Sampling

High-performance, diversity-aware frame sampling tool for autonomous underwater vehicle (AUV) midwater transect video. Extracts sparse, high-quality frames distributed across varied visual conditions for training computer vision models.

## Overview

This toolkit provides two complementary C++ executables:

- **`sample`** — Production frame sampler with three-pass pipeline:
  1. **Quality filtering**: Compute metrics (brightness, sharpness, entropy, motion) and reject problematic frames
  2. **Diversity selection**: 3D grid-based selection ensuring broad coverage of quality space
  3. **Frame extraction**: Save selected frames as PNG/JPEG with ISO timestamp filenames

- **`calibrate`** — Threshold calibration tool for tuning quality gates:
  - Reports metric distributions across one or more videos
  - Shows per-gate and combined rejection rates
  - Generates threshold sweep recommendations for target pass rates
  - For visualization plots, use `calibrate.py` (requires Python + matplotlib)

## Key Features

- **Quality gates**: Configurable thresholds for brightness, sharpness, entropy
- **Diversity selection**: 3D feature-space grid ensures visual variety
- **Temporal filtering**: Enforces minimum time gaps between frames
- **Interest scoring**: Prioritizes frames by `entropy × log(1+sharpness) × (1+motion)`
- **Parallel processing**: OpenMP support for multi-threaded metric extraction
- **Metric caching**: FNV-1a hash-based per-video caching for efficient re-runs
- **Format options**: Output as PNG (default) or JPEG

## Build Requirements

- **C++17 compiler** (GCC 7+, Clang 5+)
- **CMake 3.16+**
- **OpenCV 4.x** with video I/O support (FFMPEG or GStreamer)
  - Ubuntu/Debian: `sudo apt install libopencv-dev`
  - Fedora: `sudo dnf install opencv-devel`
- **OpenMP** (optional, for `--jobs` parallelism)

**Fetched automatically by CMake:**
- [nlohmann/json](https://github.com/nlohmann/json) v3.11.3
- [CLI11](https://github.com/CLIUtils/CLI11) v2.4.2

## Build Instructions

```bash
# Create build directory
mkdir -p build && cd build

# Configure (Release build with optimizations)
cmake ..

# Build both executables
make -j$(nproc)

# Binaries: ./sample and ./calibrate
```

**Build options:**
```bash
# Debug build
cmake -DCMAKE_BUILD_TYPE=Debug ..

# Specify OpenCV path (if not auto-detected)
cmake -DOpenCV_DIR=/path/to/opencv/cmake ..
```

## Usage

### 1. Calibrate Thresholds

Before running the sampler on a large dataset, analyze a representative clip to tune quality thresholds:

```bash
./calibrate path/to/sample_video.mp4 \
  --sample-fps 2.0 \
  --min-brightness 12 \
  --max-brightness 243 \
  --min-sharpness 15 \
  --min-entropy 2.5
```

**Output:**
- Metric distributions (percentile table)
- Per-gate rejection breakdown
- Threshold sweep recommendations for 80%, 60%, 40%, 20% pass rates

**For visualization plots** (CDF, time-domain, grid occupancy), use the Python version:
```bash
python calibrate.py path/to/sample_video.mp4 --plot-dir ./plots
```

### 2. Sample Frames

Run the production sampler on a directory of videos:

```bash
./sample \
  --root-dir /path/to/video/directory \
  --camera 1 \
  --sample-fps 1.0 \
  --max-frames 5000 \
  --min-gap 1.0 \
  --min-brightness 12 \
  --max-brightness 243 \
  --min-sharpness 15 \
  --min-entropy 2.5 \
  --n-bins 8 \
  --format .png \
  --output-dir ./sampled_frames \
  --jobs 4
```

**Key parameters:**

- `--root-dir`: Directory containing `.mp4` files
- `--camera`: Camera index (matches `Cam<N>` in filename, e.g., `Triton43_20250904T120000Z_Cam1_*.mp4`)
- `--sample-fps`: Frames/second examined in Pass 1 (e.g., 1.0 = every 1 second)
- `--max-frames`: Target number of output frames (5000 default)
- `--min-gap`: Minimum seconds between frames from same clip (prevents adjacent frames)
- `--min-brightness` / `--max-brightness`: Reject dark/overexposed frames (0–255 scale)
- `--min-sharpness`: Laplacian variance threshold (rejects blurry frames)
- `--min-entropy`: Shannon entropy threshold (rejects featureless frames)
- `--n-bins`: Grid resolution per axis (8³ = 512 cells default)
- `--max-per-cell`: Max candidates per grid cell (auto: `ceil(max-frames/n-bins³)`)
- `--format`: Output format (`.png`, `.jpg`, `.jpeg`)
- `--output-dir`: Destination for extracted frames
- `--cache-dir`: Metric cache directory (`./.metric_cache_cpp` default)
- `--no-cache`: Force full re-scan, ignore cache
- `--jobs`: Parallel threads for Pass 1 (requires OpenMP)

**Output filenames:**
```
<vehicle>_Cam<N>_<ISO_timestamp>_<frame_idx>.png
Example: Triton43_Cam1_20250904T120315Z_0001234.png
```

### 3. Workflow Example

```bash
# Step 1: Calibrate on a representative clip
./calibrate /data/videos/Triton43_20250904T120000Z_Cam1_clip.mp4 \
  --sample-fps 2.0

# Step 2: Adjust thresholds based on output, then run sampler
./sample \
  --root-dir /data/videos \
  --camera 1 \
  --sample-fps 1.0 \
  --max-frames 5000 \
  --min-brightness 15 \
  --min-sharpness 20 \
  --min-entropy 2.8 \
  --output-dir ./training_data \
  --jobs 8

# Output: 5000 diverse, high-quality frames in ./training_data/
```

## Algorithm Details

### Quality Metrics

For each examined frame:

- **Brightness**: Mean pixel value (0–255). Rejects dark/overexposed frames.
- **Sharpness**: Variance of Laplacian operator. Measures focus/blur.
- **Entropy**: Shannon entropy of pixel histogram. Measures information content.
- **Motion**: Mean absolute pixel difference vs. previous frame. Detects camera motion or subject movement.

### Diversity Selection

1. **Normalization**: Scales brightness, log₁₊(sharpness), entropy to [0,1] via 2nd–98th percentile
2. **Grid binning**: Divides 3D feature space into `n_bins³` cells (e.g., 8³ = 512)
3. **Per-cell ranking**: Sorts frames by interest score: `entropy × log(1+sharpness) × (1+motion)`
4. **Sampling**: Takes top `max_per_cell` candidates from each occupied cell
5. **Budget enforcement**: If total exceeds `max-frames`, keeps highest-scoring frames globally

### Temporal Filtering

Enforces `min-gap` (seconds) between frames from the same video clip to avoid redundant consecutive frames. Applied before grid binning.

## Project Structure

```
triton-video-sampling/
├── src/
│   ├── triton_sampling.hpp       # Core library header
│   ├── triton_sampling.cpp       # Metric extraction, caching, video I/O
│   ├── sample.cpp                # Production sampler executable
│   └── calibrate.cpp             # Calibration tool executable
├── CMakeLists.txt                # Build configuration
├── .gitignore                    # Git ignore patterns
├── README.md                     # This file
├── requirements.txt              # Python dependencies (for calibrate.py)
├── calibrate.py                  # Python calibration tool (with plots)
├── sample.py                     # Legacy Python sampler (deprecated)
└── triton_sampling.py            # Legacy Python library (deprecated)
```

## Python Tools (Optional)

For users who prefer Python or need visualization plots:

```bash
# Create virtual environment
python3 -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows

# Install dependencies
pip install -r requirements.txt

# Run Python calibration tool with plots
python calibrate.py path/to/video.mp4 --plot-dir ./plots
```

**Note:** The C++ and Python implementations use different cache hash functions (FNV-1a vs. SHA1), so caches are not shared between them. Use `--cache-dir` to specify separate directories or `--no-cache` to disable.

## Performance Notes

- **Cache benefits**: Metric extraction is ~10× faster on cache hits
- **OpenMP scaling**: `--jobs 4-8` typical sweet spot on multi-core CPUs
- **I/O bottleneck**: Video decoding dominates runtime; SSD storage recommended
- **Memory**: ~50 MB per 1000 examined frames (metric records)

## Troubleshooting

### OpenCV can't open videos

**Symptom:** `cannot reopen <file>` or 0 frames read

**Solution:** Ensure OpenCV has FFMPEG/GStreamer support:
```bash
pkg-config --modversion opencv4
python3 -c "import cv2; print(cv2.getBuildInformation())" | grep -i ffmpeg
```

If missing, reinstall OpenCV from system packages (not pip):
```bash
sudo apt install libopencv-dev  # Ubuntu/Debian
```

### No frames pass quality gates

**Symptom:** "No frames selected" or 0% pass rate

**Solution:** Run `./calibrate` on a sample video to see metric distributions. Adjust thresholds in `sample` to match your data:
- Lower `--min-sharpness` if videos are naturally soft-focus
- Widen `--min-brightness` / `--max-brightness` for darker/brighter environments
- Lower `--min-entropy` for low-contrast scenes

### Build errors

**CMake can't find OpenCV:**
```bash
cmake -DOpenCV_DIR=/usr/lib/x86_64-linux-gnu/cmake/opencv4 ..
```

**C++17 not supported:**
Update compiler to GCC 7+ or Clang 5+

## License

This project is provided as-is for research and development purposes.

## Citation

If you use this tool in published research, please cite:
```
Triton Video Sampling Toolkit
https://github.com/your-org/triton-video-sampling
```

## Contact

For questions or issues, please open a GitHub issue or contact the maintainers.
