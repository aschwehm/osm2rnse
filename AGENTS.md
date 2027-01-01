# AGENTS.md — Contributor Guide for AI Coding Agents

This file tells AI coding agents how to work safely, accurately, and idiomatically on **osm2rnse** (pure-Python OpenStreetMap → Audi RNS-E 193 / 193PU JIS D 0810 KIWI map compiler).

Read [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`docs/formats/README.md`](docs/formats/README.md) before modifying binary writers or format specs.

---

## 1. Hard Rules (Never Violate)

1. **Clean-room & legal boundary:** Never commit, embed, or attach proprietary firmware, update files (`LOADING.KWI`, `00.VNS`, `LDM.BIN`, `*INDEX.TXT`, `A*.MOT`), OEM map/voice binaries, OEM screenshots, brand logos, or decompiled OEM code. All code, icons, and tests must be clean-room or derived from synthetic / OpenStreetMap (ODbL) data.
2. **Zero runtime dependencies:** `pyproject.toml` keeps `dependencies = []` (Python 3.11+ standard library only). Do not introduce third-party runtime packages. Optional tools (PyInstaller, Piper, Qwen3-TTS, `xorriso`) are build-time or external opt-ins only.
3. **Never claim unverified hardware results:** Distinguish clearly between unit tests, emulator checks (`jroark/rnse`), and real-car RNS-E 193 hardware tests.
4. **No private leaks:** Never commit local absolute paths, usernames, LAN IPs, private notes, or non-public test media.
5. **Cross-platform by default:** Every change and test must pass on **Linux (x86_64)**, **macOS (arm64 & x86_64)**, and **Windows (x64 & arm64)**. Never rely on POSIX-only APIs in cross-platform code or tests (e.g., `os.stat().st_blocks` does not exist on Windows; guard platform-specific code cleanly).

---

## 2. Repository Map

| Path | Role |
|---|---|
| `src/osm2rnse/osm_reader.py` | Pure-Python `.osm.pbf` & `.gpkg` parser, car-access & barrier filtering, `maxspeed` parsing, junction-connector detection |
| `src/osm2rnse/kiwi_geo.py` | KIWI coordinate projection, tiling (L0/L2/L4/L6/L8), polyline quantization, scale masks & label collision filtering |
| `src/osm2rnse/kiwi_writer.py` | `ALLDATA.KWI` builder (sector 0 `DATA VERSION`, MultiLinks, `conn_info` rings, continuation & speed-limit trailers, dense-parcel thinning, `SPW.CFG`, `EXPCTVGA`/`PCTVGA` maneuver symbols) |
| `src/osm2rnse/region_writer.py` | `REGION.KWI` hierarchical routing graph (L2/L4/L6/L8), strong connectivity, one-way reachability, rounded coordinate nudging |
| `src/osm2rnse/index_writer.py` | `INDEXDAT.KWI` & `IDX/*.IDX` (city/street/house-number/intersection search, dual ASCII+Latin-1 `LISTE` records, `SRAL` city lists, metric snapping) |
| `src/osm2rnse/poi_writer.py`, `custom_pois.py` | `POISR`/`POIDT`/`ARSSR` POI indexes, city list (`POISR` backs `"Ort/PLZ"`), and custom CSV/GPX/GeoJSON POI & PNG/BMP icon importer |
| `src/osm2rnse/highway_writer.py` | Highway Mode splitscreen (`mhr[18]`, L0 `frame[4]`) and L0 Route Guidance (`RG`) signpost frames |
| `src/osm2rnse/sds_writer.py` | Clean-room SDS speech spelling lists (`/SDS/SML/SMLFILE.CSV`, `CT_<PLATE>.SML`, large-city `ST_*.SML`, uncompressed) |
| `src/osm2rnse/verpara_writer.py` | `VERPARA.KWI` road shields, built-in & quantized custom POI icons (palette slots `6..255`), and `PCT2MNG.KWI` |
| `src/osm2rnse/compress_bpe.py` | Pure-Python `EXPBPE` / `BCMP` block compressor and `05.CMP` table |
| `src/osm2rnse/voice_writer.py`, `voice_tts.py`, `voice_phrases.py` | `VOICEDAT.KWI` spoken guidance synthesis (WAV folder, Piper CPU, Qwen3-TTS) |
| `src/osm2rnse/tmc_writer.py` | Clean-room RDS-TMC database (`ALLDATA.KWI` record `27`, `0xaf50`) from OSM `TMC:*` tags and optional ISO 14819-3 location lists |
| `src/osm2rnse/iso_builder.py`, `iso_pure.py`, `sd_builder.py`, `sd_updater.py` | Pure-Python ISO 9660 Level 1 + `xorriso` backend, MBR + FAT16/FAT32 + `0x96` SD images, and non-destructive Partition 2 updater (keeps Partition 1 MP3s bit-identical) |
| `src/osm2rnse/geofabrik.py` | Pure-Python Geofabrik catalog, HTTPS-allowlisted resumable `.osm.pbf` downloader with `.md5` check |
| `src/osm2rnse/cli.py`, `gui.py`, `parallel.py`, `workdir.py`, `countries.py` | CLI, local browser GUI, `WorkerPool`, temp-dir locking, per-user frozen data dir, country & `ZONESEL` definitions |
| `docs/formats/` | Public byte-level specs for every generated file |
| `scripts/` | Launchers and standalone packagers (`build_windows_exe.ps1`, `build_macos_app.sh`, `build_linux_appimage.sh`) |
| `site/` | Vanilla HTML/CSS/JS GitHub Pages site (no build toolchain) |
| `tests/` | Synthetic, fixture-free `pytest` suite (must pass 100% offline with no external fixtures) |

---

## 3. Critical KIWI & RNS-E 193 Invariants

Breaking any of these causes real-hardware crashes, silent routing failures, or corrupt search lists even if files still parse:

### Disc, ISO & SD Layout (`docs/formats/DISC_AND_SD_LAYOUT.md`, `05_CMP.md`)
- **ISO 9660 Level 1 only** — never emit Rock Ridge or Joliet (`xorriso` requires `--norock -iso-level 1`).
- **`05.CMP` LBA ordering:** In compressed builds, `05.CMP` must sit at the **lowest LBA** (before every compressed file); `PAD.BIN` sits at the highest LBA.
- **`SPW.CFG`, `PCT2MNG.KWI`, `EXPCTVGA.KWI`, `PCTVGA.KWI`, `VERPARA.KWI`, and `/SDS/SML/*`** stay **uncompressed** alongside `05.CMP`.
- **DVD threshold vs `--sd-fit-data`:** Optical drives / emulators require `> 450,000` sectors (~879 MiB via `PAD.BIN`) to detect a DVD; `--sd-fit-data` omits `PAD.BIN` for SD Partition 2 (`0x96`) only.
- **MBR disk signature:** Write a deterministic non-zero 32-bit disk ID at MBR offset `0x1B8` so Windows does not collide multiple SD images.
- **Non-destructive SD Partition 2 updater (`sd_updater.py`):** Never bypass removable-device checks, never write any byte below `part2_start_lba * 512` except MBR bytes `462..478` (last, after `fsync`), verify card MBR fingerprint against swap, and perform full SHA-256 read-back across the whole ISO range.
- **Clean-room RDS-TMC (`tmc_writer.py`, `docs/formats/TMC.md`):** Never embed OEM location tables or vendor text blobs; generate `ALLDATA.KWI` record `27` (`0xaf50`) strictly from OSM `TMC:*` tags and/or user-supplied open ISO 14819-3 location lists.

### `ALLDATA.KWI` & Guidance (`docs/formats/ALLDATA_KWI.md`)
- **Content-hashed `DATA VERSION` (Sector 0 `+0xE0`):** Always derive `DATA VERSION NN/NN/NN/NN` from the map body (`content_version()`). A constant version prevents the RNS-E from re-snapping saved address-book / NVRAM destinations after a map update.
- **MultiLink header bits `0x3000`:** Required on routable L0 MultiLinks so the unit reads both the continuation word and speed-limit trailer.
- **Never set `lattr` bit `0x0040` with `span > 0`:** Crashes the unit.
- **Junctions & continuations:** Every `conn_info` ring must reference valid link IDs only (invalid IDs loop intersection search forever). Short internal junction pieces get link type `4`. When L0 parcel encoding reverses a road's points, it must also flip `oneway` and directional `limits`.
- **Speed-limit signs:** Require both per-direction limits in the MultiLink trailer (`0xFF` = unlimited blue `130` advisory sign on motorway/trunk, numeric ≤ `160` km/h for red-bordered signs) **and** a matching country entry in `/SPW.CFG` (`0x3FFF`).
- **Parcel size cap (`MAX_PARCEL_BYTES = 115_000`):** Thin non-routable roads, dead ends from the tip, and minor street names incrementally so through-roads are never severed and dense-city turn boxes keep their street names.

### `REGION.KWI` Routing Graph (`docs/formats/REGION_KWI.md`)
- **Slot invariants:** Boundary nodes come first in Slot 0; Slot 2 is sorted by `link_id`; nodes with upper levels require the trailing Slot-3 index word in Slot 1.
- **Hierarchy & reachability:** The unit uses L2 only in the start/destination regions and L4+ in between. Tertiary roads belong in L4, and every node in an L2 region must have a directed (one-way-aware) path up to L4 and back inside its region. Keep L8 as a single region when it fits (≤ 6,900 links with no neighbours) to prevent cross-region detours.
- **No degenerate rounded links:** Connected endpoints in Slots 7/9 on L2/L4/L6/L8 must differ on **both** axes (0 zero-length and 0 axis-parallel links), otherwise long routes can hit a firmware clipping loop and fail with "Route not found".
- **Upper-level map parity:** Major roads routed on L6/L8 (including federal roads) must also be drawn on L6/L8 map parcels with shields and city names.

### Search, Umlauts & Countries (`docs/formats/ADDRESS_AND_INTERSECTION_IDX.md`, `POI_IDX.md`)
- **Dual records for accented/umlaut names:** `LISTE` only renders entries with `FGFZ & 0x80`. Any name containing umlauts, `ß`, or accents needs both an ASCII search record (`FGFZ = 0x00`, `NAME = display`) and a Latin-1 display record (`FGFZ = 0x80 | first_diff_idx`), with `FNLT` equal to the number of `0x80` display rows — otherwise `LISTE` shows blank unselectable rows at the end.
- **City search reads `POISR`:** Every town must be listed in `POISR` even if it has zero POIs (otherwise it disappears from `"Ort/PLZ"`).
- **Statewide street search (`SRAL`):** Group `SRT1` records per `ARCD` and emit an `SRAL` city-disambiguation block for streets occurring in ≥ 100 towns.
- **Fixed `ZONESEL` country zone IDs (`countries.py`):** Keep OEM-compatible zone IDs (`DE=5, AT=1, CH=4, LI=9`) so existing NVRAM destinations keep their country label.

### Frozen Packaging & Multiprocessing (`parallel.py`, `gui.py`, `scripts/`)
- Always call `multiprocessing.freeze_support()` at entry in `cli.py`, `gui.py`, and PyInstaller wrapper scripts.
- Use `spawn` (not `fork` or `forkserver`) on macOS and inside frozen binaries (`getattr(sys, "frozen", False)`).
- Resolve bundled assets (`.woff2` fonts) with a `sys._MEIPASS` fallback so editable installs, wheels, Windows `.exe`, macOS `.app`, and Linux AppImage all find them.

---

## 4. Development & Verification Workflow

### Local Setup & Tests
```bash
python3 -m venv .venv
.venv/bin/pip install -e . pytest
.venv/bin/pytest -q
```
- All tests in `tests/` must run **completely fixture-free** (synthetic data only) and pass on Linux, macOS, and Windows.
- Keep CPU usage reasonable during local runs (e.g., `--workers 4`).
- Add a focused regression test in `tests/` for every bug fix or format change.

### Standalone Packaging Scripts
- **Windows (x64 & ARM64):** `pwsh -File scripts/build_windows_exe.ps1` (run with native x64 or ARM64 Python 3.11+ + PyInstaller)
- **macOS (arm64 & x86_64):** `./scripts/build_macos_app.sh` (ad-hoc signed `.app` + `.zip` via `ditto`)
- **Linux (x86_64 AppImage):** `./scripts/build_linux_appimage.sh` (PyInstaller `--onedir` + `appimagetool --appimage-extract-and-run`)

### Pull Request Checklist
1. `pytest -q` passes 100% with zero skipped/broken assertions and no external fixture assumptions.
2. Code follows Python 3.11+, type hints, 120-char lines, zero third-party runtime dependencies, and English comments explaining *why*.
3. Binary layout changes are documented in the matching file under `docs/formats/`.
4. User-facing feature or CLI/GUI changes update both `README.md` and `README.de.md` (and `site/index.html` / `site/app.js` if downloads or status changed).
5. Diff contains zero proprietary files, zero private paths, and zero untracked temporary outputs.
