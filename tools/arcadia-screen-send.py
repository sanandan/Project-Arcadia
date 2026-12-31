#!/usr/bin/env python3
"""arcadia-screen-send.py — macOS / Linux PC 2nd Screen & Stream Deck client for Project Arcadia.

Talks to `arcadia-screen` (TCP :7474 over USB-C RNDIS/NCM) using its native wire format:
  12-byte LE header: magic ("ARCZ" RLE RGB565 or "ARCD" raw RGB565), uint16 w, uint16 h, uint32 len
  ARCZ payload:      repeating 4-byte LE tuples [uint16 run_count, uint16 rgb565_le]
  Reverse channel:   console sends "DECK <0..11>\\n" on button presses (A..RIGHT)

Zero third-party Python dependencies (pure stdlib; uses `ffmpeg` for --screen / --image decoding).
"""

from __future__ import annotations

import argparse
import array
import json
import os
import platform
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

SCR_W = 640
SCR_H = 480
DEFAULT_PORT = 7474

DECK_NAMES = [
    "A", "B", "X", "Y", "L1", "R1", "L2", "R2", "UP", "DOWN", "LEFT", "RIGHT",
]


def rgb888_to_565(r: int, g: int, b: int) -> int:
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | ((b & 0xF8) >> 3)


def encode_arcz(rgb565_bytes: bytes, w: int, h: int) -> bytes:
    """Encode packed little-endian RGB565 pixels into an ARCZ (or ARCD if smaller) frame."""
    px = array.array("H")
    px.frombytes(rgb565_bytes)
    if sys.byteorder != "little":
        px.byteswap()

    out = bytearray()
    n = len(px)
    i = 0
    max_rle_bytes = len(rgb565_bytes)
    while i < n:
        val = px[i]
        run = 1
        j = i + 1
        limit = min(n, i + 65535)
        while j < limit and px[j] == val:
            j += 1
        run = j - i
        out += struct.pack("<HH", run, val)
        if len(out) >= max_rle_bytes:
            # RLE did not save space; send raw ARCD instead
            return struct.pack("<4sHHI", b"ARCD", w, h, len(rgb565_bytes)) + rgb565_bytes
        i = j

    return struct.pack("<4sHHI", b"ARCZ", w, h, len(out)) + bytes(out)


def make_test_pattern(w: int = SCR_W, h: int = SCR_H) -> bytes:
    """Generate a crisp 640x480 RGB565 color-bar + border test pattern (no external deps)."""
    bars = [
        rgb888_to_565(235, 235, 235),  # white
        rgb888_to_565(235, 235, 32),   # yellow
        rgb888_to_565(32, 220, 235),   # cyan
        rgb888_to_565(40, 210, 64),    # green
        rgb888_to_565(220, 48, 210),   # magenta
        rgb888_to_565(230, 48, 48),    # red
        rgb888_to_565(48, 96, 235),    # blue
        rgb888_to_565(24, 26, 32),     # dark
    ]
    border = rgb888_to_565(0, 200, 255)
    grid = rgb888_to_565(48, 52, 64)
    bg = rgb888_to_565(16, 18, 24)
    px = array.array("H", [bg] * (w * h))
    bar_h = (h * 2) // 3
    for y in range(h):
        row = y * w
        if y < 4 or y >= h - 4:
            for x in range(w):
                px[row + x] = border
            continue
        if y < bar_h:
            for x in range(w):
                if x < 4 or x >= w - 4:
                    px[row + x] = border
                else:
                    px[row + x] = bars[(x * len(bars)) // w]
        else:
            for x in range(w):
                if x < 4 or x >= w - 4:
                    px[row + x] = border
                elif (x % 32 == 0) or (y % 32 == 0):
                    px[row + x] = grid
    if sys.byteorder != "little":
        px.byteswap()
    return px.tobytes()


def decode_image_to_rgb565(path: Path, w: int = SCR_W, h: int = SCR_H) -> bytes:
    if not shutil.which("ffmpeg"):
        sys.exit("ERROR: ffmpeg is required for --image mode (install via `brew install ffmpeg` or apt).")
    cmd = [
        "ffmpeg", "-loglevel", "error", "-i", str(path),
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black",
        "-pix_fmt", "rgb565le", "-f", "rawvideo", "pipe:1",
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, check=True)
    expected = w * h * 2
    if len(res.stdout) != expected:
        raise RuntimeError(f"Unexpected RGB565 size: got {len(res.stdout)}, expected {expected}")
    return res.stdout


def start_deck_listener(sock: socket.socket, deck_map: dict[str, str], stop_ev: threading.Event) -> threading.Thread:
    def _worker() -> None:
        buf = b""
        sock.settimeout(0.5)
        while not stop_ev.is_set():
            try:
                chunk = sock.recv(256)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", errors="ignore").strip()
                    if text.startswith("DECK "):
                        idx_s = text[5:].strip()
                        try:
                            idx = int(idx_s)
                            name = DECK_NAMES[idx] if 0 <= idx < len(DECK_NAMES) else f"#{idx}"
                        except ValueError:
                            name = idx_s
                        cmd = deck_map.get(idx_s) or deck_map.get(name)
                        if cmd:
                            print(f"[DECK] {name} (tile {idx_s}) -> {cmd}", flush=True)
                            subprocess.Popen(cmd, shell=True)
                        else:
                            print(f"[DECK] {name} (tile {idx_s})", flush=True)
            except socket.timeout:
                continue
            except OSError:
                break

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return t


def build_screen_ffmpeg_cmd(args: argparse.Namespace) -> list[str]:
    if not shutil.which("ffmpeg"):
        sys.exit("ERROR: ffmpeg is required for --screen mode.")
    sysname = platform.system()
    cmd = ["ffmpeg", "-loglevel", "error"]
    if sysname == "Darwin":
        cmd += ["-f", "avfoundation", "-framerate", str(args.fps), "-capture_cursor", "1", "-i", f"{args.display}:none"]
    else:
        disp = os.environ.get("DISPLAY", ":0.0")
        cmd += ["-f", "x11grab", "-framerate", str(args.fps), "-i", disp]

    vf_parts: list[str] = []
    if args.crop:
        # Format: X:Y:W:H
        x, y, cw, ch = args.crop.split(":")
        vf_parts.append(f"crop={cw}:{ch}:{x}:{y}")
    vf_parts.append(f"scale={SCR_W}:{SCR_H}:force_original_aspect_ratio=decrease")
    vf_parts.append(f"pad={SCR_W}:{SCR_H}:(ow-iw)/2:(oh-ih)/2:black")
    cmd += ["-vf", ",".join(vf_parts), "-pix_fmt", "rgb565le", "-f", "rawvideo", "pipe:1"]
    return cmd


def main() -> int:
    ap = argparse.ArgumentParser(description="macOS/Linux PC 2nd Screen & Stream Deck sender for Project Arcadia")
    ap.add_argument("--host", required=True, help="R36S USB network IP (e.g. 192.168.7.2 or 10.1.1.2)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"TCP port (default: {DEFAULT_PORT})")
    ap.add_argument("--deck-config", help="Optional JSON mapping button index ('0'..'11') or name ('A'..'RIGHT') to shell command")

    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--test-pattern", action="store_true", help="Send a built-in 640x480 test pattern and listen for DECK presses")
    mode.add_argument("--image", help="Send a PNG/JPG/BMP image file (use --watch to resend on file change)")
    mode.add_argument("--screen", action="store_true", help="Stream live desktop/region via ffmpeg")

    ap.add_argument("--watch", action="store_true", help="With --image, resend automatically whenever the file updates")
    ap.add_argument("--fps", type=int, default=10, help="With --screen, target capture FPS (default: 10)")
    ap.add_argument("--display", default="1", help="macOS avfoundation screen device index (default: 1; list via `ffmpeg -f avfoundation -list_devices true -i \"\"`)")
    ap.add_argument("--crop", help="Optional screen crop region X:Y:W:H (e.g. 0:0:1280:960)")
    args = ap.parse_args()

    deck_map: dict[str, str] = {}
    if args.deck_config:
        deck_map = json.loads(Path(args.deck_config).expanduser().read_text(encoding="utf-8"))

    print(f"Connecting to arcadia-screen at {args.host}:{args.port} ...")
    sock = socket.create_connection((args.host, args.port), timeout=5)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print("[CONNECTED] Press Ctrl+C to stop (or SELECT+START on console).")

    stop_ev = threading.Event()
    start_deck_listener(sock, deck_map, stop_ev)

    try:
        if args.test_pattern:
            frame = encode_arcz(make_test_pattern(), SCR_W, SCR_H)
            print(f"Sending test pattern ({len(frame):,} B, magic={frame[:4].decode()}) ...")
            sock.sendall(frame)
            # Keep alive with periodic resend (arcadia-screen has 3s SO_RCVTIMEO only mid-frame,
            # and idles cleanly between frames; resending every 2s keeps link active)
            while True:
                time.sleep(2.0)
                sock.sendall(frame)

        elif args.image:
            img_p = Path(args.image).expanduser()
            if not img_p.is_file():
                sys.exit(f"ERROR: image not found: {img_p}")
            last_mtime = -1.0
            frame = b""
            while True:
                st = img_p.stat()
                if st.st_mtime != last_mtime:
                    last_mtime = st.st_mtime
                    frame = encode_arcz(decode_image_to_rgb565(img_p), SCR_W, SCR_H)
                    sock.sendall(frame)
                    print(f"Sent {img_p.name} ({len(frame):,} B, {frame[:4].decode()})", flush=True)
                if not args.watch:
                    break
                time.sleep(0.5)

        elif args.screen:
            cmd = build_screen_ffmpeg_cmd(args)
            print("Capture:", " ".join(cmd))
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
            frame_bytes = SCR_W * SCR_H * 2
            frames = 0
            t0 = time.monotonic()
            try:
                assert proc.stdout is not None
                while True:
                    raw = proc.stdout.read(frame_bytes)
                    if len(raw) < frame_bytes:
                        break
                    pkt = encode_arcz(raw, SCR_W, SCR_H)
                    sock.sendall(pkt)
                    frames += 1
                    if frames % max(1, args.fps * 5) == 0:
                        dt = max(time.monotonic() - t0, 0.1)
                        print(f"[STREAM] {frames / dt:.1f} fps, last pkt {len(pkt):,} B ({pkt[:4].decode()})", flush=True)
            finally:
                proc.terminate()
                proc.wait(timeout=3)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        stop_ev.set()
        sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
