# Reproducible Upstream Patches & Build Commands (HiChip E3100 MIPS32 74Kc)

All binaries are cross-compiled on macOS Apple Silicon using Project Arcadia's cached Zig 0.13.0 (`Project-Arcadia/build/.zig-0.13.0/zig`).

## 1. `nzeus-emulators` (`patches/nzeus-emulators/`)
- **Upstream base:** `https://github.com/hedgeg0d/nzeus-emulators` branch `main` @ `b3ce3599`
- **Patches:** `0001`–`0005` (Items 7a cached GE stretch, 7b Q16.16/Q12 fixed-point audio resampler with zero int32 overflow UB, 7c skip ROM `malloc`/`fread` on `need_fullpath`, `-mfp32` PIE ABI fix).
- **Build command:**
  ```bash
  zig cc -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfp32 -mdsp -mdspr2 -O2 -fPIE -pie -s \
    -Icommon hub/*.c common/*.c -ldl -o nzeus-emulators
  ```

## 2. `nzeus-pcsx` (`patches/nzeus-pcsx4all/`)
- **Upstream base:** `https://github.com/hedgeg0d/nzeus-pcsx4all` branch `emulators-integration` @ `379692ad` (preserves `Save state`, `Load state`, `NZ_GAMES_BIOS`, `NZ_SHOW_FPS`, BT audio, and branch-free textured poly spans).
- **Patches:** `0001` (X7 E3100 patches: `jalr` dynarec dispatch, `SB`/`SH` zero-extend fix, DSP `ext`/`ins`/`lbux` Gouraud/flat texture lighting, `-DNZ_FILL_PFS` `pref 30` fills, `-DGPU_UNAI_TEX_PREFETCH=4`), `0002` (`gpuClearImage` odd-width `w0 == 1` underflow guard).
- **Build command:** Requires `NZEUS_EMULATORS` pointing to `nzeus-emulators` (`common/`) and static MIPS32 `libz.a` (`-G0 -fno-pic -mno-abicalls`):
  ```bash
  make -C nzeus -j8 PGO=0 LTO=1 OPT=-O3 NZEUS_EMULATORS="$NZEUS_EMU" \
    EXTRA_CFLAGS="-DNZ_FILL_PFS -DGPU_UNAI_TEX_PREFETCH=4" \
    CC="zig cc -target mipsel-linux-musl -mcpu=mips32r2 -mfp32 -mdspr2 -falign-functions=32 -I$ZLIB_SRC" \
    CXX="zig c++ -target mipsel-linux-musl -mcpu=mips32r2 -mfp32 -mdspr2 -falign-functions=32 -I$ZLIB_SRC"
  zig c++ -target mipsel-linux-musl -mcpu=mips32r2 -mfp32 -mdspr2 -falign-functions=32 \
    -O3 -flto -G0 -fno-pic -mno-abicalls -static -s -Wl,--gc-sections \
    nzeus/out-ei/obj/*.o libz.a -lm -lpthread -lrt -o nzeus-pcsx
  ```

## 3. `picodrive_libretro.so` (X7 E3100 build)
- **Upstream base:** `https://github.com/irixxxx/picodrive` @ `eaeea47`
- **Build command:**
  ```bash
  make -f Makefile.libretro -j8 platform=unix ARCH=mipsel \
    CC="zig cc -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfp32 -mdspr2 -O3 -flto -falign-functions=32 -fomit-frame-pointer -DMIPS_USE_SYNCI -DDRC_SH2" \
    CXX="zig c++ -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfp32 -mdspr2 -O3 -flto -falign-functions=32 -fomit-frame-pointer -DMIPS_USE_SYNCI -DDRC_SH2" \
    CC_AS="zig cc -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfp32 -mdspr2" \
    AR="zig ar" LDFLAGS="-shared -s -flto -Wl,-Bsymbolic -falign-functions=32"
  ```

## 4. `snes9x2005_libretro.so` (X7 E3100 build)
- **Upstream base:** `https://github.com/X7-Game/snes9x2005` @ `fa75546`
- **Build command:**
  ```bash
  make -j8 platform=unix \
    CC="zig cc -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfp32 -mdspr2 -O3 -falign-functions=32" \
    LDFLAGS="-shared -s -Wl,--symbol-ordering-file=patches/snes9x2005/functions.lld.txt"
  ```

## 5. `gpsp_libretro.so` (GBA — `master @ e887ade` + `1b47df2` BIOS + issue #315 fix, **29/29 GBA PASS**)
- **Upstream base:** `https://github.com/libretro/gpsp` @ `e887ade` (all 106 commits ahead of `5819380c`: MIPS branch cache, dynarec idle loops, inline block transfers, C89 front-to-back renderer, sound-timer hang fix).
- **Exact bisect finding:**
  - The sole regression across all 106 commits was **`21aa8dd`** (`bios: keep Div and DivArm's |quotient| in r3` — `bios/open_gba_bios.bin` stopped preserving `r3` across SWIs), which broke *Ecks vs. Sever* (black) and *Final Fantasy VI Advance* (white).
  - Resolved by checking out `bios/open_gba_bios.bin` from `1b47df2` and rebuilding with a fresh `ZIG_GLOBAL_CACHE_DIR` (Zig's `.S` cache does not track `.incbin` dependencies).
  - Applied `patches/gpsp/issue315-savestate-sound-rate.patch` (`sound_frequency_changed()` in `gba_load_state()`) + `patches/gpsp/mips-cacheflush.patch`.
- **Build command:**
  ```bash
  git checkout e887ade
  git checkout 1b47df2 -- bios/open_gba_bios.bin bios/source/core.s
  patch -p1 < patches/gpsp/mips-cacheflush.patch
  patch -p1 < patches/gpsp/issue315-savestate-sound-rate.patch
  rm -rf /tmp/zc_gpsp *.o mips/*.o libretro/*.o gpsp_libretro.so
  ZIG_GLOBAL_CACHE_DIR=/tmp/zc_gpsp ZIG_LOCAL_CACHE_DIR=/tmp/zc_gpsp \
    make -j8 platform=unix CPU_ARCH=mips HAVE_DYNAREC=1 MMAP_JIT_CACHE=0 \
    CC="zig cc -target mipsel-linux-gnueabihf.2.36 -mcpu=mips32r2 -mfp32 -mdspr2 -O3 -falign-functions=32 -DPIC -fPIC" \
    LDFLAGS="-shared -s -Wl,-Bsymbolic"
  # Fail build unless the expected 1b47df2 BIOS bytes are embedded in gpsp_libretro.so
  python3 -c 'assert open("bios/open_gba_bios.bin","rb").read() in open("gpsp_libretro.so","rb").read(), "BIOS mismatch!"'
  ```
