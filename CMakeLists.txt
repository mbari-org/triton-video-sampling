cmake_minimum_required(VERSION 3.16)
project(triton_video_sampling CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

# ── Required: OpenCV ──────────────────────────────────────────────────────────
# Prefer the apt-installed OpenCV (/usr) over any locally-built one (/usr/local)
# that may lack FFMPEG/GStreamer video I/O support.
if(NOT OpenCV_DIR)
    foreach(candidate
            /usr/lib/x86_64-linux-gnu/cmake/opencv4
            /usr/lib/aarch64-linux-gnu/cmake/opencv4
            /usr/lib/cmake/opencv4)
        if(EXISTS "${candidate}/OpenCVConfig.cmake")
            set(OpenCV_DIR "${candidate}" CACHE PATH "OpenCV cmake config dir" FORCE)
            break()
        endif()
    endforeach()
endif()
find_package(OpenCV REQUIRED COMPONENTS core imgproc videoio imgcodecs)
if(NOT OpenCV_FOUND)
    message(FATAL_ERROR "OpenCV not found")
endif()
# Warn loudly if the found OpenCV has no video I/O (FFMPEG/GStreamer).
# A silent NO here causes VideoCapture to open 0 frames on every file.
message(STATUS "Using OpenCV ${OpenCV_VERSION} from ${OpenCV_DIR}")

# ── Optional: OpenMP (enables --jobs parallelism in Pass 1) ──────────────────
find_package(OpenMP)

# ── Fetched: nlohmann/json and CLI11 ─────────────────────────────────────────
include(FetchContent)

FetchContent_Declare(
    nlohmann_json
    GIT_REPOSITORY https://github.com/nlohmann/json.git
    GIT_TAG        v3.11.3
    GIT_SHALLOW    TRUE
)
FetchContent_MakeAvailable(nlohmann_json)

FetchContent_Declare(
    CLI11
    GIT_REPOSITORY https://github.com/CLIUtils/CLI11.git
    GIT_TAG        v2.4.2
    GIT_SHALLOW    TRUE
)
FetchContent_MakeAvailable(CLI11)

# ── Library: triton_sampling ─────────────────────────────────────────────────
add_library(triton_sampling STATIC src/triton_sampling.cpp)
target_include_directories(triton_sampling PUBLIC src)
target_link_libraries(triton_sampling PUBLIC
    ${OpenCV_LIBS}
    nlohmann_json::nlohmann_json
)
target_compile_options(triton_sampling PRIVATE
    $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall -Wextra>
)
if(OpenMP_CXX_FOUND)
    target_link_libraries(triton_sampling PUBLIC OpenMP::OpenMP_CXX)
endif()

# ── Executable: sample ───────────────────────────────────────────────────────
add_executable(sample src/sample.cpp)
target_link_libraries(sample PRIVATE triton_sampling CLI11::CLI11)
target_compile_options(sample PRIVATE
    $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall -Wextra -O3 -march=native>
)

# ── Executable: calibrate ────────────────────────────────────────────────────
add_executable(calibrate src/calibrate.cpp)
target_link_libraries(calibrate PRIVATE triton_sampling CLI11::CLI11)
target_compile_options(calibrate PRIVATE
    $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall -Wextra -O3 -march=native>
)
