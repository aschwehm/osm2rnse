# Quickstart

[README](../README.md) · [Gallery](GALLERY.md) · [Architecture](ARCHITECTURE.md) · [Hardware testing](HARDWARE_TESTING.md)

Read the [hardware testing & safety notes](HARDWARE_TESTING.md) before putting a disc or SD card into a car.

## Standalone downloads (no Python needed)

Download the pre-built GUI bundle for your platform from [Releases](https://github.com/aschwehm/osm2rnse/releases)
and verify it against `SHA256SUMS.txt` in the same release:

- **Windows (x64 & ARM64):** `osm2rnse-gui-windows-x64.exe` or `osm2rnse-gui-windows-arm64.exe`
  ```powershell
  Get-FileHash .\osm2rnse-gui-windows-x64.exe -Algorithm SHA256
  ```
- **macOS (Apple Silicon & Intel):** `osm2rnse-gui-macos-arm64.zip` or `osm2rnse-gui-macos-x86_64.zip`. Unzip to get
  `osm2rnse.app`. Because the app is ad-hoc signed (not notarized with an Apple Developer ID), open it on first launch
  via **Right-click → Open** (or run `xattr -dr com.apple.quarantine osm2rnse.app` in Terminal).
- **Linux (`x86_64`):** `osm2rnse-gui-linux-x86_64.AppImage` (`chmod +x osm2rnse-gui-linux-x86_64.AppImage && ./osm2rnse-gui-linux-x86_64.AppImage`, or run with `--appimage-extract-and-run` if FUSE is unavailable).

## Install from source

Requires Python 3.11 or newer. `xorriso` is optional.

Linux:

```bash
git clone https://github.com/aschwehm/osm2rnse.git && cd osm2rnse
python3 -m venv .venv
.venv/bin/pip install -e .
```

Windows:

```bat
git clone https://github.com/aschwehm/osm2rnse.git
cd osm2rnse
py -m venv .venv
.venv\Scripts\pip install -e .
```

## Browser GUI

The GUI listens on `127.0.0.1:8765` by default. `--port` and `--no-browser` are available.

```bash
./scripts/osm2rnse-gui
```

```bat
scripts\osm2rnse-gui.bat
```

To build standalone binaries yourself (needs PyInstaller):

```powershell
# Windows (x64 or ARM64)
powershell -ExecutionPolicy Bypass -File scripts\build_windows_exe.ps1
```

```bash
# macOS (arm64 or x86_64)
./scripts/build_macos_app.sh

# Linux (x86_64 AppImage)
./scripts/build_linux_appimage.sh
```

## Command line

Download a region directly from [Geofabrik](https://download.geofabrik.de/) or pass your own `.osm.pbf` / `.gpkg`.
On Windows use `.venv\Scripts\osm2rnse`.

```bash
# 1) Built-in Geofabrik region downloader (resumable HTTPS + MD5 check)
.venv/bin/osm2rnse --list-regions bayern
.venv/bin/osm2rnse --download rheinland-pfalz -o out/rlp.iso --compress --iso-backend pure

# 2) One country, one bounding box (min_lon,min_lat,max_lon,max_lat)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --country DE --bbox 7.747,49.755,8.045,49.928

# 3) SD card image (0x96): compact 16 MiB FAT16, or full FAT32 card preset (4/8/16/32 GB)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.img
.venv/bin/osm2rnse region.osm.pbf -o out/bk_32gb.img --sd-card-gb 32

# Auto-size Partition 2 strictly to the generated nav data (omit ~883 MiB DVD PAD.BIN)
.venv/bin/osm2rnse region.osm.pbf -o out/bk_32gb.img --sd-card-gb 32 --sd-fit-data

# 4) Non-destructive SD Partition 2 (0x96) updater (keeps FAT16/FAT32 MP3s bit-identical!)
#    Note: verified on .img files; physical card writes on Linux/macOS/Windows need admin rights and real-hardware testing.
.venv/bin/osm2rnse --list-sd-devices
.venv/bin/osm2rnse --update-sd out/bk_32gb.img --iso out/new_map.iso --dry-run
.venv/bin/osm2rnse --update-sd out/bk_32gb.img --iso out/new_map.iso --yes

# 5) Clean-room RDS-TMC traffic database (ON by default from OSM TMC:* tags)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --tmc-lcl /path/to/lcl_dir_or_zip_or_csv
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --no-tmc

# 6) Custom POIs with custom coloured icons (.csv / .gpx / .geojson + preset or .png / .bmp)
#    CSV columns: name,lat,lon[,category][,phone][,street] | GPX: <wpt> | GeoJSON: Point FeatureCollection
#    Icon presets: purple-circle, blue-circle, yellow-circle, red-circle, green-circle, orange-circle,
#                  cyan-circle, pink-circle, circle:#RRGGBB, pin, star, camera, charger, flag, warning
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --custom-poi favorites.csv:Favorites:purple-circle
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --custom-pois chargers.gpx --custom-poi-name "EV Chargers" --custom-poi-icon charger.png

# 7) Clean-room SDS speech spelling lists (/SDS/SML/ — ON by default with address search; disable with --no-sds)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --no-sds

# DVD-ISO plus SD card image in one run
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --sd-image out/bk.img --sd-card-gb 32
```

**SD Partition 2 update tips:**
- Keep a backup of important MP3s before testing raw card updates.
- If you originally created the card with `--sd-fit-data`, Partition 2 has no extra headroom beyond that initial map — a significantly larger future map may not fit without re-flashing the card.
- To unmount a physical SD card **without ejecting** it: on macOS run `diskutil unmountDisk /dev/diskN` (then `sudo` for the write), on Linux run `umount /media/...` (and use `sudo` or `disk` group membership), and on Windows right-click the app/terminal and choose **Run as administrator**.

**RDS-TMC coverage note:** OpenStreetMap `TMC:*` tags cover only a fraction of all broadcast TMC codes (~870 of >40,000 German codes, ~2%). Because national authorities such as BASt restrict redistribution of their official Location Code Lists, none is bundled — obtain an ISO 14819-3 LCL yourself and pass it via `--tmc-lcl` (or the GUI field) for full coverage. Map overlays ("Show on map") and dynamic traffic detours (parcel frame 3) are planned as a follow-up.

`osm2rnse --help` lists all options.

## Voice guidance (Voice Studio)

Without a voice the unit navigates silently. In the GUI, switch on **Voice Guidance**. On the command line,
pick one source:

```bash
# Piper (CPU): install once, then build
.venv/bin/osm2rnse --voice-setup piper
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-tts piper --voice-lang de

# Qwen3-TTS (GPU, several GB of downloads): designed or cloned voice
.venv/bin/osm2rnse --voice-setup qwen3
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-tts qwen3 --voice-prompt "Calm, clear German voice"
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-tts qwen3 --voice-clone-wav me.wav

# Your own recordings (16-bit mono WAV, named by phrase ID, e.g. 140001.wav), or an existing VOICEDAT.KWI
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-dir my-voice/
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-pack out/voice-packs/name.kwi
```

| Flag | Meaning |
|---|---|
| `--voice-preset core\|full` | Essential metric turn-by-turn phrases (default) or all 597 |
| `--voice-model NAME` | Piper voice, or `voice-design`, `voice-clone`, `custom-voice` (0.6B, 4 GB VRAM) |
| `--voice-speed 0.75..1.35` | Speaking speed, Piper only |

Engines are installed into `out/voice-venv` (`OSM2RNSE_VOICE_VENV` overrides it); clips and finished packs are
cached in `out/voice-packs`, so an interrupted run resumes. `OSM2RNSE_TORCH_INDEX` overrides the PyTorch wheel index.

Licenses: the `piper-tts` package is GPL-3.0 and runs as a separate program; every Piper voice has its own
license (Thorsten and Kerstin are CC0, `en_US-lessac` is limited to research use), see the voice's model card.
Qwen3-TTS is Apache-2.0. Only clone voices you have permission to use.
