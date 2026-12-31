#!/usr/bin/env bash
# build-hichip.sh — Local cross-compiler for HiChip E3100 (MIPS32 mipsel-linux-musl) static binaries.
# Outputs persist in ./build/mipsel/ (gitignored); Zig 0.13.0 is cached in ./build/.zig-0.13.0/.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="$ROOT/build"
OUT_DIR="$BUILD_DIR/mipsel"
ZIG_VER="0.13.0"
ZIG_DIR="$BUILD_DIR/.zig-$ZIG_VER"

mkdir -p "$OUT_DIR"

# Prefer system zig if it matches 0.13.x, otherwise use cached ./build/.zig-0.13.0/zig
if command -v zig >/dev/null 2>&1 && zig version 2>/dev/null | grep -q "^${ZIG_VER}"; then
    ZIG="$(command -v zig)"
else
    ZIG="$ZIG_DIR/zig"
    if [ ! -x "$ZIG" ]; then
        OS="$(uname -s)"
        ARCH="$(uname -m)"
        case "$OS/$ARCH" in
            Darwin/arm64)  ZIG_PKG="zig-macos-aarch64-${ZIG_VER}" ;;
            Darwin/x86_64) ZIG_PKG="zig-macos-x86_64-${ZIG_VER}" ;;
            Linux/x86_64)  ZIG_PKG="zig-linux-x86_64-${ZIG_VER}" ;;
            Linux/aarch64) ZIG_PKG="zig-linux-aarch64-${ZIG_VER}" ;;
            *) echo "Unsupported host: $OS/$ARCH" >&2; exit 1 ;;
        esac
        URL="https://ziglang.org/download/${ZIG_VER}/${ZIG_PKG}.tar.xz"
        echo "[zig] Downloading $URL ..."
        TAR_TMP="$BUILD_DIR/${ZIG_PKG}.tar.xz"
        curl -fsSL "$URL" -o "$TAR_TMP"
        tar -xJf "$TAR_TMP" -C "$BUILD_DIR"
        rm -f "$TAR_TMP"
        mv "$BUILD_DIR/$ZIG_PKG" "$ZIG_DIR"
    fi
fi

echo "[build] Using Zig: $ZIG ($("$ZIG" version))"
echo "[build] Output:    $OUT_DIR"

"$ZIG" cc -target mipsel-linux-musl -static -O2 -s -I"$ROOT/src/arcadia-home" -I"$ROOT/src/platform" \
    "$ROOT/src/arcadia-home/arcadia_home.c" "$ROOT/src/platform/hichip.c" -lm -o "$OUT_DIR/arcadia-home"

"$ZIG" cc -target mipsel-linux-musl -static -O2 -s \
    "$ROOT/src/usb-display/arcadia_screen.c" -o "$OUT_DIR/arcadia-screen"

"$ZIG" cc -target mipsel-linux-musl -static -O2 -s \
    "$ROOT/src/task-manager/arcadia_taskmgr.c" -lm -o "$OUT_DIR/arcadia-taskmgr"

"$ZIG" cc -target mipsel-linux-musl -static -Os -s -Wall -Wextra -Werror \
    "$ROOT/src/n64-lab/n64_watchdog.c" -o "$OUT_DIR/n64-watchdog"

"$ZIG" cc -target mipsel-linux-musl -static -Os -s -Wall -Wextra -Werror \
    "$ROOT/src/system/arcadia_video_ctl.c" -o "$OUT_DIR/arcadia-video-ctl"

"$ZIG" cc -target mipsel-linux-musl -static -O2 -s -Wall -Wextra -Werror \
    "$ROOT/src/system/arcadia_playd.c" -o "$OUT_DIR/arcadia-playd"

# Dynamic glibc mipsel LD_PRELOAD shim (fast-forward + safe MIPS32 FPU FTZ)
"$ZIG" cc -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfpxx -shared -fPIC -O2 -s \
    "$ROOT/src/system/arcadia_ff.c" -ldl -lpthread -o "$OUT_DIR/libarcadia_ff.so"

python3 - "$OUT_DIR" <<'PY'
import os, struct, sys
out = sys.argv[1]
for fn in sorted(os.listdir(out)):
    p = os.path.join(out, fn)
    if not os.path.isfile(p):
        continue
    d = open(p, "rb").read()
    assert d[:4] == b"\x7fELF" and d[4] == 1 and d[5] == 1, f"{fn}: bad ELF32 LE"
    em = struct.unpack_from("<H", d, 18)[0]
    assert em == 8, f"{fn}: expected MIPS (8), got {em}"
    print(f"  [MIPS32 ELF OK] {fn:20s} {len(d):>9,} B")
PY

echo "[done] Binaries ready in $OUT_DIR"
