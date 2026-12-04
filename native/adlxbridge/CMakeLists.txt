cmake_minimum_required(VERSION 3.16)
project(adlxbridge CXX)

set(CMAKE_CXX_STANDARD 17)
set(ADLX_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../../vendor/ADLX" CACHE PATH "Path to a clone of GPUOpen-LibrariesAndSDKs/ADLX")

if(NOT EXISTS "${ADLX_ROOT}/SDK/Include/ADLX.h")
  message(FATAL_ERROR "ADLX SDK not found at ${ADLX_ROOT}. git clone https://github.com/GPUOpen-LibrariesAndSDKs/ADLX vendor/ADLX")
endif()

add_executable(adlxbridge
  src/main.cpp
  ${ADLX_ROOT}/SDK/ADLXHelper/Windows/Cpp/ADLXHelper.cpp
  ${ADLX_ROOT}/SDK/Platform/Windows/WinAPIs.cpp)
target_include_directories(adlxbridge PRIVATE ${ADLX_ROOT})
if(MSVC)
  target_compile_options(adlxbridge PRIVATE /W3 /EHsc /O2)
  set_property(TARGET adlxbridge PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreaded")
endif()
