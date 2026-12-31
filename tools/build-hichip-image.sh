#!/usr/bin/env bash
# build-hichip-image.sh — Build a verified HiChip E3100 nzroot.img.gz locally on Linux or macOS.
#
# Auto-detects host OS:
#   - Linux: uses `sudo mount -o loop` + `e2fsck -fy`
#   - macOS: uses `e2fsprogs` (`debugfs -w` + `e2fsck -fy`, no Docker/VM/sudo needed; `brew install e2fsprogs`)
#
# Outputs persist in ./build/out/ (gitignored):
#   build/out/nzroot.img.gz
#   build/out/nzroot.img.sha256   (extracted raw nzroot.img SHA-256)
#
# Usage:
#   ./tools/build-hichip-image.sh [--base /path/to/nzroot.img(.gz)] [--version 2.2.2-custom] [--keep-raw]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="$ROOT/build"
BIN_DIR="$BUILD_DIR/mipsel"
CACHE_DIR="$BUILD_DIR/cache"
OUT_DIR="$BUILD_DIR/out"

BASE_ARG=""
VER_STR="2.2.2-local"
KEEP_RAW=0

while [ $# -gt 0 ]; do
    case "$1" in
        --base)     BASE_ARG="$2"; shift 2 ;;
        --version)  VER_STR="$2"; shift 2 ;;
        --keep-raw) KEEP_RAW=1; shift ;;
        -h|--help)
            sed -n '2,15p' "$0"
            exit 0
            ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done

mkdir -p "$CACHE_DIR" "$OUT_DIR"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

find_e2fs_tool() {
    local tool="$1"
    if command -v "$tool" >/dev/null 2>&1; then
        command -v "$tool"
        return 0
    fi
    for p in "/opt/homebrew/opt/e2fsprogs/sbin/$tool" "/usr/local/opt/e2fsprogs/sbin/$tool" "/sbin/$tool" "/usr/sbin/$tool"; do
        if [ -x "$p" ]; then
            echo "$p"
            return 0
        fi
    done
    return 1
}

# 1. Cross-compile fresh static mipsel binaries
"$ROOT/tools/build-hichip.sh"

# 2. Obtain & verify base nzroot.img (defaults to pinned v2.2 release, which already includes libarcadia_ff.so)
WORK_IMG="$OUT_DIR/nzroot.img"
rm -f "$WORK_IMG"

if [ -n "$BASE_ARG" ]; then
    [ -f "$BASE_ARG" ] || { echo "ERROR: base image not found: $BASE_ARG" >&2; exit 1; }
    echo "[base] Using local base image: $BASE_ARG"
    case "$BASE_ARG" in
        *.gz) gunzip -c "$BASE_ARG" > "$WORK_IMG" ;;
        *)    cp "$BASE_ARG" "$WORK_IMG" ;;
    esac
else
    BASE_GZ="$CACHE_DIR/nzroot-v2.2.img.gz"
    BASE_URL="https://github.com/mehuljain866/Project-Arcadia/releases/download/v2.2/nzroot.img.gz"
    EXP_RAW_SHA="4782013b0d12d8f71afa4c364ae8ef30a41f063fb7b93228902ddb4f6efc8d03"
    if [ ! -f "$BASE_GZ" ]; then
        echo "[base] Downloading v2.2 nzroot.img.gz to $BASE_GZ ..."
        curl -fSL --retry 3 -o "$BASE_GZ.part" "$BASE_URL"
        mv "$BASE_GZ.part" "$BASE_GZ"
    fi
    echo "[base] Decompressing $BASE_GZ ..."
    gunzip -c "$BASE_GZ" > "$WORK_IMG"
    got_sha="$(sha256_of "$WORK_IMG")"
    if [ "$got_sha" != "$EXP_RAW_SHA" ]; then
        rm -f "$WORK_IMG"
        echo "ERROR: Base nzroot.img SHA-256 mismatch! expected=$EXP_RAW_SHA got=$got_sha" >&2
        exit 1
    fi
    echo "[base] Verified v2.2 base image ($got_sha)"
fi

# 3. Inject binaries & scripts into ext4 nzroot.img
E2FSCK="$(find_e2fs_tool e2fsck || true)"
if [ -z "$E2FSCK" ]; then
    echo "ERROR: e2fsck not found. On macOS run: brew install e2fsprogs (on Linux: apt install e2fsprogs)." >&2
    exit 1
fi

VER_TMP="$OUT_DIR/.arcadia-version.tmp"
printf '%s\n' "$VER_STR" > "$VER_TMP"

OS="$(uname -s)"
if [ "$OS" = "Linux" ] && command -v mount >/dev/null 2>&1; then
    echo "[inject] Linux mode: mount -o loop"
    MNT="$OUT_DIR/.mnt"
    mkdir -p "$MNT"
    cleanup_mnt() {
        if mountpoint -q "$MNT" 2>/dev/null; then
            sync
            sudo umount "$MNT" || true
        fi
        rmdir "$MNT" 2>/dev/null || true
    }
    trap cleanup_mnt EXIT
    sudo mount -o loop "$WORK_IMG" "$MNT"

    for b in arcadia-home arcadia-screen arcadia-taskmgr; do
        hits="$(sudo find "$MNT" -maxdepth 5 -type f -name "$b" 2>/dev/null || true)"
        if [ -n "$hits" ]; then
            for h in $hits; do
                echo "  updating $h"
                sudo cp "$BIN_DIR/$b" "$h"
                sudo chmod 0755 "$h"
                sudo chown 0:0 "$h"
            done
        else
            echo "  installing /usr/local/bin/$b"
            sudo mkdir -p "$MNT/usr/local/bin"
            sudo cp "$BIN_DIR/$b" "$MNT/usr/local/bin/$b"
            sudo chmod 0755 "$MNT/usr/local/bin/$b"
            sudo chown 0:0 "$MNT/usr/local/bin/$b"
        fi
    done

    sudo mkdir -p "$MNT/usr/local/bin" "$MNT/usr/local/share/arcadia"
    for b in n64-watchdog arcadia-video-ctl; do
        echo "  installing /usr/local/bin/$b"
        sudo cp "$BIN_DIR/$b" "$MNT/usr/local/bin/$b"
        sudo chmod 0755 "$MNT/usr/local/bin/$b"
        sudo chown 0:0 "$MNT/usr/local/bin/$b"
    done

    sudo cp "$ROOT/src/system/nzeus-video" "$MNT/usr/local/bin/arcadia-video"
    sudo chmod 0755 "$MNT/usr/local/bin/arcadia-video"
    sudo chown 0:0 "$MNT/usr/local/bin/arcadia-video"
    if [ -d "$MNT/usr/local/lib/nzeus/deck-bin" ]; then
        sudo cp "$ROOT/src/system/nzeus-video" "$MNT/usr/local/lib/nzeus/deck-bin/nzeus-video"
        sudo chmod 0755 "$MNT/usr/local/lib/nzeus/deck-bin/nzeus-video"
        sudo chown 0:0 "$MNT/usr/local/lib/nzeus/deck-bin/nzeus-video"
    fi

    sudo mkdir -p "$MNT/usr/local/sbin" "$MNT/usr/local/lib/arcadia"
    sudo cp "$ROOT/src/system/nzeus-zram" "$MNT/usr/local/sbin/nzeus-zram"
    sudo chmod 0755 "$MNT/usr/local/sbin/nzeus-zram"
    sudo chown 0:0 "$MNT/usr/local/sbin/nzeus-zram"
    if [ -f "$BIN_DIR/libarcadia_ff.so" ]; then
        sudo cp "$BIN_DIR/libarcadia_ff.so" "$MNT/usr/local/lib/arcadia/libarcadia_ff.so"
        sudo chmod 0755 "$MNT/usr/local/lib/arcadia/libarcadia_ff.so"
        sudo chown 0:0 "$MNT/usr/local/lib/arcadia/libarcadia_ff.so"
    fi

    sudo cp "$VER_TMP" "$MNT/etc/arcadia-version"
    sudo chmod 0644 "$MNT/etc/arcadia-version"
    sudo cp "$VER_TMP" "$MNT/usr/local/share/arcadia/VERSION"
    sudo chmod 0644 "$MNT/usr/local/share/arcadia/VERSION"

    sync
    sudo umount "$MNT"
    rmdir "$MNT" 2>/dev/null || true
    trap - EXIT
else
    DEBUGFS="$(find_e2fs_tool debugfs || true)"
    if [ -z "$DEBUGFS" ]; then
        echo "ERROR: debugfs not found. On macOS run: brew install e2fsprogs" >&2
        exit 1
    fi
    echo "[inject] debugfs mode ($DEBUGFS) — no sudo/mount required"

    debugfs_put() {
        local src="$1" dst="$2" mode="$3"
        echo "  writing $dst (mode $mode)"
        "$DEBUGFS" -w -R "rm $dst" "$WORK_IMG" >/dev/null 2>&1 || true
        "$DEBUGFS" -w -R "write $src $dst" "$WORK_IMG" >/dev/null
        "$DEBUGFS" -w -R "set_inode_field $dst mode $mode" "$WORK_IMG" >/dev/null
        "$DEBUGFS" -w -R "set_inode_field $dst uid 0" "$WORK_IMG" >/dev/null
        "$DEBUGFS" -w -R "set_inode_field $dst gid 0" "$WORK_IMG" >/dev/null
    }

    # Update binaries in /usr/local/bin (and /usr/local/sbin if present)
    for b in arcadia-home arcadia-screen arcadia-taskmgr n64-watchdog arcadia-video-ctl; do
        placed=0
        for dir in /usr/local/bin /usr/local/sbin; do
            if "$DEBUGFS" -R "stat $dir/$b" "$WORK_IMG" 2>&1 | grep -q "Type: regular"; then
                debugfs_put "$BIN_DIR/$b" "$dir/$b" "0100755"
                placed=1
            fi
        done
        if [ "$placed" -eq 0 ]; then
            debugfs_put "$BIN_DIR/$b" "/usr/local/bin/$b" "0100755"
        fi
    done

    debugfs_put "$ROOT/src/system/nzeus-video" "/usr/local/bin/arcadia-video" "0100755"
    if "$DEBUGFS" -R "stat /usr/local/lib/nzeus/deck-bin" "$WORK_IMG" 2>&1 | grep -q "Type: directory"; then
        debugfs_put "$ROOT/src/system/nzeus-video" "/usr/local/lib/nzeus/deck-bin/nzeus-video" "0100755"
    fi
    debugfs_put "$ROOT/src/system/nzeus-zram" "/usr/local/sbin/nzeus-zram" "0100755"
    if [ -f "$BIN_DIR/libarcadia_ff.so" ] && "$DEBUGFS" -R "stat /usr/local/lib/arcadia" "$WORK_IMG" 2>&1 | grep -q "Type: directory"; then
        debugfs_put "$BIN_DIR/libarcadia_ff.so" "/usr/local/lib/arcadia/libarcadia_ff.so" "0100755"
    fi

    debugfs_put "$VER_TMP" "/etc/arcadia-version" "0100644"
    if "$DEBUGFS" -R "stat /usr/local/share/arcadia" "$WORK_IMG" 2>&1 | grep -q "Type: directory"; then
        debugfs_put "$VER_TMP" "/usr/local/share/arcadia/VERSION" "0100644"
    fi
fi

rm -f "$VER_TMP"

# 4. Filesystem integrity check
echo "[fsck] Running $E2FSCK -fy ..."
set +e
"$E2FSCK" -fy "$WORK_IMG"
fsck_rc=$?
set -e
if [ "$fsck_rc" -gt 1 ]; then
    echo "FATAL: e2fsck failed with rc=$fsck_rc" >&2
    exit 1
fi

# 5. Hash raw image & compress
raw_sha="$(sha256_of "$WORK_IMG")"
printf '%s  nzroot.img\n' "$raw_sha" > "$OUT_DIR/nzroot.img.sha256"
echo "[hash] RAW SHA-256: $raw_sha"

echo "[gzip] Compressing to $OUT_DIR/nzroot.img.gz ..."
gzip -6 -c "$WORK_IMG" > "$OUT_DIR/nzroot.img.gz"
gzip -t "$OUT_DIR/nzroot.img.gz"

if [ "$KEEP_RAW" -eq 0 ]; then
    rm -f "$WORK_IMG"
fi

ls -lh "$OUT_DIR"/nzroot.img*
echo ""
echo "[DONE] Deploy to your open-MBR SD card with:"
echo "       ./tools/arcadia-cli.py update --local-img build/out/nzroot.img.gz"
