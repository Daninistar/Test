#!/usr/bin/env bash
# Compila adlxbridge.exe desde Linux con MinGW-w64 (sin Visual Studio).
#   sudo apt install g++-mingw-w64-x86-64-posix
#   ./native/adlxbridge/build_mingw.sh [ruta/a/ADLX]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
adlx="${1:-$here/../../vendor/ADLX}"
[ -f "$adlx/SDK/Include/ADLX.h" ] || git clone --depth 1 https://github.com/GPUOpen-LibrariesAndSDKs/ADLX "$adlx"
shim="$(mktemp -d)"; echo '#include <windows.h>' > "$shim/Windows.h"   # ADLX incluye <Windows.h> con mayúscula
mkdir -p "$here/prebuilt"
x86_64-w64-mingw32-g++ -std=c++17 -O2 -s -I"$shim" -I"$adlx" \
  "$here/src/main.cpp" "$adlx/SDK/ADLXHelper/Windows/Cpp/ADLXHelper.cpp" "$adlx/SDK/Platform/Windows/WinAPIs.cpp" \
  -static -static-libgcc -static-libstdc++ -o "$here/prebuilt/adlxbridge.exe"
sha256sum "$here/prebuilt/adlxbridge.exe"
