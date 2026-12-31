#!/usr/bin/env python3
"""arcadia-cli.py — Cross-platform (macOS / Linux) CLI for Project Arcadia SD cards.

Designed for open-MBR FAT32 Arcadia OS SD cards (e.g. unlocked HiChip E3100 R36S V2.6/V2.7,
or any mounted Arcadia card) with zero third-party Python dependencies.

Subcommands:
  detect         Find mounted Arcadia OS SD cards and show version/space/ROM stats
  update         Safe fail-closed SHA-256 atomic nzroot.img updater (keeps all ROMs/saves/media)
  covers         Fast parallel 200x200 box-art cover fetcher (all 18 systems, Libretro Thumbnails)
  logs           Copy boot/install logs off the SD card into a timestamped folder (read-only)
  convert-video  Transcode video with the v2.2.1 HiChip E3100 FFmpeg preset (MPEG-4 + MP3 22k)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import difflib
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_OWNER = "mehuljain866"
REPO_NAME = "Project-Arcadia"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/main"
API_BASE = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}"
USER_AGENT = "Project-Arcadia-CLI/2.2"

SYSTEM_REPOS: dict[str, str] = {
    "gba": "Nintendo_-_Game_Boy_Advance",
    "gbc": "Nintendo_-_Game_Boy_Color",
    "gb": "Nintendo_-_Game_Boy",
    "nes": "Nintendo_-_Nintendo_Entertainment_System",
    "snes": "Nintendo_-_Super_Nintendo_Entertainment_System",
    "megadrive": "Sega_-_Mega_Drive_-_Genesis",
    "psx": "Sony_-_PlayStation",
    "mastersystem": "Sega_-_Master_System_-_Mark_III",
    "gamegear": "Sega_-_Game_Gear",
    "pce": "NEC_-_PC_Engine_-_TurboGrafx_16",
    "atari2600": "Atari_-_2600",
    "atari7800": "Atari_-_7800",
    "wonderswan": "Bandai_-_WonderSwan_Color",
    "n64": "Nintendo_-_Nintendo_64",
    "nds": "Nintendo_-_Nintendo_DS",
    "dreamcast": "Sega_-_Dreamcast",
    "psp": "Sony_-_PlayStation_Portable",
    "sega32x": "Sega_-_32X",
}

ROM_EXTS = {
    ".gba", ".gbc", ".gb", ".nes", ".sfc", ".smc", ".md", ".bin", ".gen",
    ".chd", ".pbp", ".cue", ".iso", ".cso", ".cdi", ".gdi", ".nds", ".z64",
    ".n64", ".v64", ".sms", ".gg", ".pce", ".a26", ".a78", ".ws", ".wsc",
    ".32x", ".zip",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def http_get_bytes(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_text(url: str, timeout: int = 20) -> str:
    return http_get_bytes(url, timeout=timeout).decode("utf-8", errors="replace")


def download_file(url: str, dest: Path, label: str = "") -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    part = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=60) as resp, part.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        t0 = time.monotonic()
        last_pct = -1
        while True:
            buf = resp.read(1024 * 1024)
            if not buf:
                break
            out.write(buf)
            got += len(buf)
            if total > 0:
                pct = int(got * 100 / total)
                if pct != last_pct or got == total:
                    last_pct = pct
                    sec = max(time.monotonic() - t0, 0.05)
                    mbps = (got / (1024 * 1024)) / sec
                    sys.stdout.write(
                        f"\r  {label or dest.name}: {pct:3d}% ({got / 1048576:.1f}/{total / 1048576:.1f} MB @ {mbps:.1f} MB/s)   "
                    )
                    sys.stdout.flush()
    if total > 0:
        sys.stdout.write("\n")
    part.replace(dest)


def copy_with_progress(src: Path, dst: Path) -> None:
    total = src.stat().st_size
    copied = 0
    t0 = time.monotonic()
    last_pct = -1
    with src.open("rb") as fi, dst.open("wb") as fo:
        while True:
            buf = fi.read(4 * 1024 * 1024)
            if not buf:
                break
            fo.write(buf)
            copied += len(buf)
            pct = int(copied * 100 / total) if total else 100
            if pct != last_pct or copied == total:
                last_pct = pct
                sec = max(time.monotonic() - t0, 0.05)
                mbps = (copied / 1048576) / sec
                sys.stdout.write(
                    f"\r  {dst.name}: {pct:3d}% ({copied / 1048576:.1f}/{total / 1048576:.1f} MB @ {mbps:.1f} MB/s)   "
                )
                sys.stdout.flush()
        fo.flush()
        os.fsync(fo.fileno())
    sys.stdout.write("\n")


def candidate_mount_roots() -> list[Path]:
    roots: list[Path] = []
    sysname = platform.system()
    if sysname == "Darwin":
        roots.append(Path("/Volumes"))
    else:
        user = os.environ.get("USER", "")
        for p in (Path("/run/media") / user, Path("/media") / user, Path("/media"), Path("/mnt")):
            if p.is_dir():
                roots.append(p)
    return roots


def is_arcadia_card(p: Path) -> bool:
    if not p.is_dir():
        return False
    return (p / "nzeus" / "nzroot.img").is_file() or (
        (p / "cubegm" / "Bubbles.scr").is_file() and (p / "nzeus").is_dir()
    )


def find_cards() -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root in candidate_mount_roots():
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                rp = entry.resolve()
            except OSError:
                continue
            if rp in seen:
                continue
            if is_arcadia_card(entry):
                seen.add(rp)
                found.append(entry)
    return found


def resolve_card(card_arg: str | None) -> Path:
    if card_arg:
        p = Path(card_arg).expanduser()
        if not p.is_dir():
            sys.exit(f"ERROR: card path not found: {p}")
        return p
    cards = find_cards()
    if not cards:
        sys.exit(
            "ERROR: No mounted Arcadia OS SD card found under /Volumes or /media.\n"
            "Insert your open-MBR SD card or pass --card /path/to/sd."
        )
    if len(cards) > 1:
        names = ", ".join(str(c) for c in cards)
        sys.exit(f"ERROR: Multiple Arcadia cards found ({names}). Pass --card PATH.")
    return cards[0]


def cmd_detect(_args: argparse.Namespace) -> int:
    cards = find_cards()
    if not cards:
        print("No mounted Arcadia OS SD cards found.")
        return 1
    for c in cards:
        ver_p = c / "nzeus" / "VERSION"
        ver = ver_p.read_text(encoding="utf-8", errors="ignore").strip() if ver_p.is_file() else "unknown"
        usage = shutil.disk_usage(c)
        open_marker = (c / "nzeus" / "v26-card").is_file()
        plain_uimg = (c / "cubegm" / "vmlinux.uImage").is_file()
        roms_root = c / "nzeus" / "games" / "roms"
        rom_cnt = 0
        if roms_root.is_dir():
            for sub in roms_root.iterdir():
                if sub.is_dir():
                    rom_cnt += sum(1 for f in sub.iterdir() if f.is_file() and f.suffix.lower() in ROM_EXTS)
        print(f"Card:        {c}")
        print(f"  OS Ver:    {ver}")
        print(f"  Boot type: {'Open-MBR / plain uImage' if (open_marker or plain_uimg) else 'Standard / V2.7'}")
        print(f"  Space:     {usage.free / (1024**3):.2f} GB free / {usage.total / (1024**3):.2f} GB total")
        print(f"  ROMs:      {rom_cnt}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    card = resolve_card(args.card)
    nz_dir = card / "nzeus"
    card_img = nz_dir / "nzroot.img"
    if not card_img.is_file():
        sys.exit(f"ERROR: {card_img} missing. This tool updates existing Arcadia OS cards only.")

    ver_file = nz_dir / "VERSION"
    cur_ver = ver_file.read_text(encoding="utf-8", errors="ignore").strip() if ver_file.is_file() else "unknown"

    local_img_path: Path | None = None
    expected_sha = (args.sha256 or "").strip().lower()
    tag_name = ""
    img_asset = None

    if args.local_img:
        local_img_path = Path(args.local_img).expanduser()
        if not local_img_path.is_file():
            sys.exit(f"ERROR: local image not found: {local_img_path}")
        tag_name = args.tag or "local"
        # Auto-load sibling .sha256 file if present (e.g. build/out/nzroot.img.sha256)
        if not expected_sha:
            for cand_sha in (
                local_img_path.with_name("nzroot.img.sha256"),
                Path(str(local_img_path) + ".sha256"),
            ):
                if cand_sha.is_file():
                    m = re.search(r"([0-9a-fA-F]{64})", cand_sha.read_text(encoding="utf-8", errors="ignore"))
                    if m:
                        expected_sha = m.group(1).lower()
                        print(f"Loaded expected SHA-256 from {cand_sha.name}: {expected_sha[:12]}...")
                        break
        print(f"Card:           {card}")
        print(f"Installed OS:   {cur_ver}")
        print(f"Local image:    {local_img_path} ({local_img_path.stat().st_size / 1048576:.1f} MB)")
    else:
        print("Checking GitHub for Project Arcadia OS release metadata...")
        target_tag = args.tag or ""
        if not target_tag:
            vobj = json.loads(http_get_text(f"{RAW_BASE}/more/version.json", timeout=15))
            target_tag = str(vobj.get("os_tag") or "").strip()
            if not expected_sha:
                expected_sha = str(vobj.get("os_sha256") or "").strip().lower()

        rel_url = f"{API_BASE}/releases/tags/{target_tag}" if target_tag else f"{API_BASE}/releases/latest"
        rel = json.loads(http_get_text(rel_url, timeout=20))
        tag_name = str(rel.get("tag_name") or target_tag).strip()
        assets = rel.get("assets") or []
        img_asset = next((a for a in assets if a.get("name") in ("nzroot.img.gz", "nzroot.img")), None)
        sum_asset = next((a for a in assets if a.get("name") in ("nzroot.img.sha256", "SHA256SUMS")), None)
        if not img_asset:
            sys.exit(f"ERROR: Release {tag_name} has no nzroot.img / nzroot.img.gz asset.")

        if sum_asset:
            sum_text = http_get_text(sum_asset["browser_download_url"], timeout=20)
            m = re.search(r"([0-9a-fA-F]{64}).*nzroot\.img", sum_text) or re.match(r"^\s*([0-9a-fA-F]{64})\s*$", sum_text)
            if m:
                expected_sha = m.group(1).lower()

        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            sys.exit("ERROR: Refusing to update without a verified SHA-256 checksum (fail-closed).")

        print(f"Card:           {card}")
        print(f"Installed OS:   {cur_ver}")
        print(f"Target release: {tag_name} ({img_asset['name']}, {img_asset['size'] / 1048576:.1f} MB)")

    if expected_sha:
        print("Computing SHA-256 of installed nzroot.img...")
        installed_sha = sha256_file(card_img)
        if installed_sha == expected_sha and not args.force:
            print(f"Already up to date ({cur_ver}, sha256={installed_sha[:12]}). Use --force to reinstall.")
            return 0

    if not args.yes:
        ans = input("Update ONLY nzeus/nzroot.img (keeps ROMs, saves, covers, media)? [y/N] ").strip().lower()
        if ans != "y":
            print("Cancelled.")
            return 0

    with tempfile.TemporaryDirectory(prefix="arcadia-upd-") as td:
        tmp = Path(td)
        if local_img_path is not None:
            if local_img_path.name.endswith(".gz"):
                src_img = tmp / "nzroot.img"
                print(f"Decompressing {local_img_path.name}...")
                with gzip.open(local_img_path, "rb") as gi, src_img.open("wb") as go:
                    shutil.copyfileobj(gi, go, length=4 * 1024 * 1024)
            else:
                src_img = local_img_path
        else:
            assert img_asset is not None
            dl_name = img_asset["name"]
            dl_path = tmp / dl_name
            download_file(img_asset["browser_download_url"], dl_path, dl_name)

            src_img = tmp / "nzroot.img"
            if dl_name.endswith(".gz"):
                print("Decompressing nzroot.img.gz...")
                with gzip.open(dl_path, "rb") as gi, src_img.open("wb") as go:
                    shutil.copyfileobj(gi, go, length=4 * 1024 * 1024)
                dl_path.unlink(missing_ok=True)
            else:
                src_img = dl_path

        src_sha = sha256_file(src_img)
        if expected_sha and src_sha != expected_sha:
            sys.exit(f"ERROR: SHA-256 mismatch! expected={expected_sha} got={src_sha}")
        print(f"[SHA OK] {src_sha}")

        need_bytes = src_img.stat().st_size + 64 * 1024 * 1024
        free_bytes = shutil.disk_usage(card).free
        if free_bytes < need_bytes:
            sys.exit(
                f"ERROR: Not enough free space for safe atomic swap "
                f"(free={free_bytes / (1024**3):.2f} GB, need={need_bytes / (1024**3):.2f} GB)."
            )

        part_img = card_img.with_name("nzroot.img.part")
        part_img.unlink(missing_ok=True)
        print("Copying updated nzroot.img to SD card...")
        copy_with_progress(src_img, part_img)

        print("Verifying SHA-256 on SD card...")
        card_sha = sha256_file(part_img)
        if card_sha != src_sha:
            part_img.unlink(missing_ok=True)
            sys.exit("ERROR: SD card readback SHA-256 mismatch! Existing OS was NOT overwritten.")

        part_img.replace(card_img)
        ver_file.write_text(f"{tag_name}\n", encoding="utf-8")
        log_file = nz_dir / "install-log.txt"
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_file.open("a", encoding="utf-8") as lf:
            lf.write(f"{ts}  updated OS only to {tag_name} via arcadia-cli.py (sha256={src_sha[:12]})\n")
        if hasattr(os, "sync"):
            os.sync()

    print(f"[DONE] Updated {card} from {cur_ver} to {tag_name}. Safe to eject.")
    return 0


def build_cover_candidates(stem: str) -> list[str]:
    safe = re.sub(r'[&*/:`"<>?\\|]', "_", stem)
    cands: list[str] = [safe]
    no_num = re.sub(r"^\[[^\]]+\][_\s-]*", "", re.sub(r"^\d+\s*-\s*", "", safe)).strip()
    no_num_sp = re.sub(r"\s+", " ", no_num.replace("_", " ")).strip()
    if no_num and no_num != safe:
        cands.append(no_num)
    if no_num_sp and no_num_sp != no_num:
        ti = no_num_sp.title()
        cands.extend([no_num_sp, f"{ti} (USA)", f"{ti} (USA, Europe)", f"{ti} (Europe)", f"{ti} (Japan)"])
    clean = re.sub(r"\s+", " ", re.sub(r"\s*\([^)]*\)\s*", " ", no_num)).strip()
    if clean and clean != no_num:
        cands.extend([f"{clean} (USA)", f"{clean} (USA, Europe)", f"{clean} (USA, Australia)"])
    squash = clean.replace("Fire Red", "FireRed").replace("Leaf Green", "LeafGreen")
    if squash != clean:
        cands.extend([f"{squash} (USA)", f"{squash} (USA, Europe)", f"{squash} Version (USA)"])
    # Deduplicate preserving order
    return list(dict.fromkeys(c for c in cands if c))


def save_square_cover(raw_png: bytes, out_path: Path) -> None:
    try:
        from io import BytesIO
        from PIL import Image  # type: ignore

        with Image.open(BytesIO(raw_png)) as im:
            im = im.convert("RGB")
            w, h = im.size
            s = min(w, h)
            left, top = (w - s) // 2, (h - s) // 2
            im = im.crop((left, top, left + s, top + s)).resize((200, 200), Image.Resampling.BICUBIC)
            im.save(out_path, format="PNG")
            return
    except Exception:
        pass

    tmp_in = out_path.with_suffix(".raw.png")
    tmp_in.write_bytes(raw_png)
    try:
        if shutil.which("ffmpeg"):
            rc = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp_in),
                    "-vf", "crop=min(iw\\,ih):min(iw\\,ih),scale=200:200:flags=bicubic",
                    str(out_path),
                ],
                check=False,
            ).returncode
            if rc == 0 and out_path.is_file():
                return
        if shutil.which("sips"):
            shutil.copyfile(tmp_in, out_path)
            rc = subprocess.run(
                ["sips", "-z", "200", "200", str(out_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            ).returncode
            if rc == 0 and out_path.is_file():
                return
        # Last-resort fallback: store original PNG directly (arcadia-home scales on load)
        shutil.copyfile(tmp_in, out_path)
    finally:
        tmp_in.unlink(missing_ok=True)


def normalize_title(name: str) -> str:
    """Normalize a ROM stem or box-art filename for region-independent matching."""
    s = name
    # Strip trailing .png if present
    if s.lower().endswith(".png"):
        s = s[:-4]
    # Strip leading numbering / bracketed prefixes (e.g. "001 - ", "1636 - ", "[GBA]_")
    s = re.sub(r"^\d+\s*[-_.\s]+\s*", "", s)
    s = re.sub(r"^\[[^\]]+\][_\s-]*", "", s)
    # Strip parenthetical/bracketed region/version tags
    s = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", " ", s)
    # Split CamelCase (e.g. "SuperMarioAdvance2" -> "Super Mario Advance 2")
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    s = re.sub(r"([A-Za-z])(\d)", r"\1 \2", s)
    # Common ROM naming quirks
    s = s.replace("Fire Red", "FireRed").replace("Leaf Green", "LeafGreen")
    s = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    return s


def region_rank(filename: str) -> int:
    fl = filename.lower()
    if "(usa, europe)" in fl or "(world)" in fl:
        return 0
    if "(usa)" in fl or "(usa," in fl:
        return 1
    if "(europe)" in fl or "(europe," in fl:
        return 2
    if "(japan)" in fl:
        return 3
    return 4


def fetch_system_boxart_index(repo: str) -> dict[str, str]:
    """Fetch Named_Boxarts index once per system from GitHub git trees API.
    Returns {normalized_title: best_png_filename}. Falls back to {} on API limit/error.
    """
    url = f"https://api.github.com/repos/libretro-thumbnails/{repo}/git/trees/master?recursive=1"
    try:
        data = json.loads(http_get_text(url, timeout=15))
    except Exception:
        return {}
    by_norm: dict[str, list[str]] = {}
    for entry in data.get("tree") or []:
        p = entry.get("path") or ""
        if p.startswith("Named_Boxarts/") and p.endswith(".png"):
            fn = p[len("Named_Boxarts/"):]
            norm = normalize_title(fn)
            if norm:
                by_norm.setdefault(norm, []).append(fn)
    best: dict[str, str] = {}
    for norm, files in by_norm.items():
        files.sort(key=lambda f: (region_rank(f), len(f)))
        best[norm] = files[0]
    return best


def resolve_from_index(stem: str, index: dict[str, str], norm_keys: list[str]) -> str | None:
    if not index:
        return None
    norm = normalize_title(stem)
    if not norm:
        return None
    if norm in index:
        return index[norm]
    # Try adding/removing "version" (e.g. "Pokemon Emerald" <-> "Pokemon - Emerald Version")
    if f"{norm} version" in index:
        return index[f"{norm} version"]
    alt = re.sub(r"\s+", " ", re.sub(r"\bversion\b", "", norm)).strip()
    if alt in index:
        return index[alt]
    # Prefix match (e.g. "Super Mario Advance 2" -> "Super Mario Advance 2 - Super Mario World")
    pref = norm + " "
    pref_hits = [k for k in norm_keys if k.startswith(pref)]
    if pref_hits:
        pref_hits.sort(key=len)
        return index[pref_hits[0]]
    # Fuzzy match
    matches = difflib.get_close_matches(norm, norm_keys, n=1, cutoff=0.78)
    if matches:
        return index[matches[0]]
    return None


def fetch_one_cover(job: tuple[str, str, str, Path, str | None]) -> tuple[bool, str]:
    sys_id, repo, stem, out_png, indexed_fn = job
    urls: list[str] = []
    if indexed_fn:
        enc = urllib.parse.quote(indexed_fn, safe="")
        urls.append(f"https://raw.githubusercontent.com/libretro-thumbnails/{repo}/master/Named_Boxarts/{enc}")
    else:
        for cand in build_cover_candidates(stem):
            enc = urllib.parse.quote(cand, safe="")
            urls.append(f"https://raw.githubusercontent.com/libretro-thumbnails/{repo}/master/Named_Boxarts/{enc}.png")

    for url in urls:
        try:
            data = http_get_bytes(url, timeout=10)
            if len(data) > 1024:
                save_square_cover(data, out_png)
                return True, f"{sys_id}/{stem}"
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
    return False, f"{sys_id}/{stem}"


def cmd_covers(args: argparse.Namespace) -> int:
    card = resolve_card(args.card)
    roms_root = card / "nzeus" / "games" / "roms"
    covers_root = card / "nzeus" / "games" / "covers"
    if not roms_root.is_dir():
        sys.exit(f"ERROR: ROMs folder not found: {roms_root}")

    want_sys = set(args.systems) if args.systems else set(SYSTEM_REPOS.keys())
    jobs: list[tuple[str, str, str, Path, str | None]] = []
    skipped = 0
    for sys_id, repo in SYSTEM_REPOS.items():
        if sys_id not in want_sys:
            continue
        sdir = roms_root / sys_id
        if not sdir.is_dir():
            continue
        cdir = covers_root / sys_id
        cdir.mkdir(parents=True, exist_ok=True)
        missing_roms = []
        for rf in sorted(sdir.iterdir()):
            if not rf.is_file() or rf.suffix.lower() not in ROM_EXTS:
                continue
            out_png = cdir / f"{rf.stem}.png"
            if out_png.is_file():
                skipped += 1
                continue
            missing_roms.append((rf.stem, out_png))
        if not missing_roms:
            continue
        idx = fetch_system_boxart_index(repo)
        norm_keys = list(idx.keys())
        if idx:
            print(f"[Arcadia Covers] Indexed {len(idx):,} {sys_id} titles from Libretro Thumbnails.")
        for stem, out_png in missing_roms:
            matched_fn = resolve_from_index(stem, idx, norm_keys)
            jobs.append((sys_id, repo, stem, out_png, matched_fn))

    total = len(jobs)
    print(f"[Arcadia Covers] {total} missing cover(s), {skipped} already cached ({args.threads} workers).")
    if total == 0:
        return 0

    ok_cnt = 0
    miss_cnt = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, args.threads))) as ex:
        for i, (ok, label) in enumerate(ex.map(fetch_one_cover, jobs), 1):
            if ok:
                ok_cnt += 1
                print(f"  [OK {i}/{total}] {label}")
            else:
                miss_cnt += 1
                print(f"  [-- {i}/{total}] No cover: {label}")
    if hasattr(os, "sync"):
        os.sync()
    print(f"[Arcadia Covers] Done: {ok_cnt} downloaded, {skipped} cached, {miss_cnt} missing.")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    card = resolve_card(args.card)
    nz_dir = card / "nzeus"
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = Path(args.out).expanduser() if args.out else Path.cwd() / f"arcadia-logs-{stamp}"
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for fn in ("boot-log.txt", "boot-log-previous.txt", "install-log.txt", "VERSION"):
        src = nz_dir / fn
        if src.is_file():
            shutil.copy2(src, dest / fn)
            copied += 1
    print(f"Copied {copied} log file(s) from {card} -> {dest}")
    return 0


def cmd_convert_video(args: argparse.Namespace) -> int:
    if not shutil.which("ffmpeg"):
        sys.exit("ERROR: ffmpeg not found in PATH (install via `brew install ffmpeg` or apt).")
    inp = Path(args.input).expanduser()
    if not inp.is_file():
        sys.exit(f"ERROR: input video not found: {inp}")

    if args.output:
        out = Path(args.output).expanduser()
    elif args.card:
        card = resolve_card(args.card)
        vdir = card / "arcadia" / "videos"
        if not vdir.is_dir() and (card / "nzeus" / "videos").is_dir():
            vdir = card / "nzeus" / "videos"
        vdir.mkdir(parents=True, exist_ok=True)
        out = vdir / f"{inp.stem}_arcadia.avi"
    else:
        out = inp.with_name(f"{inp.stem}_arcadia.avi")

    # Tuned v2.2.1 HiChip E3100 preset: 640x480 max, MPEG-4 zero B-frames, MP3 22 kHz 64k
    cmd = [
        "ffmpeg", "-y", "-i", str(inp),
        "-vf", "scale='min(640,iw)':'min(480,ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-r", str(args.fps),
        "-c:v", "mpeg4", "-bf", "0", "-g", "48", "-q:v", str(args.quality),
        "-c:a", "libmp3lame", "-ar", "22050", "-b:a", "64k", "-ac", "2",
        str(out),
    ]
    print("Running:", " ".join(cmd))
    rc = subprocess.run(cmd, check=False).returncode
    if rc != 0:
        sys.exit(rc)
    print(f"[DONE] Wrote {out} ({out.stat().st_size / 1048576:.1f} MB)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Cross-platform macOS/Linux CLI for Project Arcadia SD cards")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect mounted Arcadia OS SD cards")
    p_det.set_defaults(func=cmd_detect)

    p_upd = sub.add_parser("update", help="Safe fail-closed SHA-256 atomic nzroot.img updater")
    p_upd.add_argument("--card", help="Mounted SD card path (auto-detected if omitted)")
    p_upd.add_argument("--local-img", help="Use a local nzroot.img or nzroot.img.gz instead of downloading from GitHub")
    p_upd.add_argument("--sha256", help="Expected raw nzroot.img SHA-256 override")
    p_upd.add_argument("--tag", help="Release tag override (default: more/version.json os_tag)")
    p_upd.add_argument("--force", action="store_true", help="Reinstall even if SHA-256 matches")
    p_upd.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_upd.set_defaults(func=cmd_update)

    p_cov = sub.add_parser("covers", help="Fetch missing 200x200 Libretro box-art covers")
    p_cov.add_argument("--card", help="Mounted SD card path (auto-detected if omitted)")
    p_cov.add_argument("--threads", type=int, default=8, help="Concurrent workers (default: 8)")
    p_cov.add_argument("--systems", nargs="+", choices=sorted(SYSTEM_REPOS.keys()), help="Limit to specific systems")
    p_cov.set_defaults(func=cmd_covers)

    p_log = sub.add_parser("logs", help="Collect boot & install logs off the SD card")
    p_log.add_argument("--card", help="Mounted SD card path (auto-detected if omitted)")
    p_log.add_argument("--out", help="Destination folder")
    p_log.set_defaults(func=cmd_logs)

    p_vid = sub.add_parser("convert-video", help="Transcode video for HiChip E3100 (v2.2.1 preset)")
    p_vid.add_argument("input", help="Source video file")
    p_vid.add_argument("output", nargs="?", help="Output .avi path (optional)")
    p_vid.add_argument("--card", help="Copy output straight to mounted SD card videos folder")
    p_vid.add_argument("--fps", type=int, default=24, help="Target FPS (default: 24)")
    p_vid.add_argument("--quality", type=int, default=5, help="MPEG-4 -q:v quality (2=best, 8=smaller, default: 5)")
    p_vid.set_defaults(func=cmd_convert_video)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
