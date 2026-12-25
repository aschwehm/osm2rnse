# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version: 0.0.1c (Alpha)](https://img.shields.io/badge/version-0.0.1c%20(Alpha)-red)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Platform: Linux | Windows](https://img.shields.io/badge/platform-Linux%20%7C%20Windows-lightgrey)
![Format: JIS D 0810 (KIWI)](https://img.shields.io/badge/format-JIS%20D%200810%20(KIWI)-orange)

**Build your own navigation maps for the Audi RNS-E 193 / 193PU from OpenStreetMap.**
osm2rnse turns an `.osm.pbf` or `.gpkg` extract into a routable DVD-ISO or SD card image with map,
road shields, routing and destination search. It is pure Python with no runtime dependencies, and runs
on Linux and Windows from the command line or a local browser GUI.

![3D birdview of a map built from OpenStreetMap data](docs/images/map-3d-birdview.png)

*Emulator screenshots show 100% OpenStreetMap-derived maps (© OpenStreetMap contributors) rendered in the
[jroark/rnse](https://github.com/jroark/rnse) emulator using user-supplied firmware, which is not included.
The on-screen menus and controls belong to that firmware and its rights holders.*

> [!WARNING]
> **Current version: `v0.0.1c` (Alpha) — Experimental.** Verified in the emulator only; no test on real hardware has been performed yet.
> Use at your own risk and do **not** modify the unit's firmware.

## Features

| Area | What works |
|---|---|
| Base map | 2D and 3D birdview, street and place names, water and land use |
| Road shields | Yellow and blue shields (`VERPARA` / `PCT2MNG`) |
| Routing | Level 0/2/4/6/8 hierarchy, road-following overview line, `maxspeed`, one-way streets, roundabouts, travel times based on speed limits |
| Search | Cities, streets, real house number ranges, intersections |
| POIs | Nearby, in a city, by name; strict quality filtering and deduplication |
| Countries | DE, AT, CH, LI, FR, NL, BE, LU (codes for FR, NL, BE, LU are derived and less verified) |
| Compression | `05.CMP` `EXPBPE` in pure Python, about 50% smaller map data |
| Output | ISO 9660 written in pure Python (or `xorriso`), optional SD card image with `0x96` partition |
| GUI | Local browser UI (EN/DE), map-based bounding box selection, Linux launcher and Windows `.bat` |

## Gallery

### 2D map with blue A61 motorway shield

![2D map with blue A61 motorway shield](docs/images/map-shields-2d.png)

### 2D map with yellow B41 federal road shield

![2D map with yellow B41 federal road shield](docs/images/map-shields-b41.png)

### Route overview, 14 km and 30 km

![Route overview, 14 km and 30 km](docs/images/routing-longrange.png)

### Routing through one-way roundabouts

![Routing through one-way roundabouts](docs/images/routing-roundabout.png)

### Destination entry by intersection

![Destination entry by intersection](docs/images/search-intersection.png)

### Points of interest in a city

![Points of interest in a city](docs/images/poi-in-city.png)

### Browser GUI after a finished build

![Browser GUI after a finished build](docs/images/gui-cockpit.png)

### Map area selection

![Map area selection](docs/images/gui-bbox-map.png)

## Quickstart

Requires Python 3.11 or newer. `xorriso` is optional.

### Install (Linux, then Windows)

```bash
git clone https://github.com/aschwehm/osm2rnse.git && cd osm2rnse
python3 -m venv .venv
.venv/bin/pip install -e .
```

```bat
py -m venv .venv
.venv\Scripts\pip install -e .
```

### Browser GUI (Linux, Windows, optional Windows `.exe` with PyInstaller)

The GUI listens on `127.0.0.1` by default.

```bash
./scripts/osm2rnse-gui
```

```bat
scripts\osm2rnse-gui.bat
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows_exe.ps1
```

### Command line

Get an extract from [Geofabrik](https://download.geofabrik.de/). On Windows use `.venv\Scripts\osm2rnse`.

```bash
# PBF to compressed DVD-ISO
.venv/bin/osm2rnse liechtenstein.osm.pbf -o out/li.iso --compress --iso-backend pure

# One country, one bounding box (min_lon,min_lat,max_lon,max_lat)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --country DE --bbox 7.747,49.755,8.045,49.928

# SD card image (0x96)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.img
```

`osm2rnse --help` lists all options.

## Architecture and formats

`osm_reader` parses the input, `kiwi_geo` tiles it, the writer modules emit the files, and
`iso_pure` / `sd_builder` package them.

| File | Content |
|---|---|
| `ALLDATA.KWI` | Map parcels, multiple zoom levels |
| `REGION.KWI` | Routing graph |
| `INDEXDAT.KWI, IDX/*.IDX` | City, street, house number, intersection and POI search |
| `VERPARA.KWI` | Road shield definitions |
| `05.CMP` | Block table of the compressed files (`--compress`) |
| `PAD.BIN` | Padding so the unit detects a DVD |

## Emulator verification and upstream patches

Verification uses the [jroark/rnse](https://github.com/jroark/rnse) emulator by John Roark with the
`scripts/test_*_in_emu.sh` harnesses. You need to supply firmware yourself. Rendering fixes found along the way are in
[scripts/rnse_q2_fixes.patch](scripts/rnse_q2_fixes.patch), described in
[docs/UPSTREAM_RNSE_PR.md](docs/UPSTREAM_RNSE_PR.md).

## Legal

osm2rnse is an independent open-source interoperability implementation of JIS D 0810 (KIWI), written
from scratch in Python, containing zero proprietary firmware, OEM code, or commercial map data.
Format details come from public sources and from observing and analysing reference media and firmware
for interoperability.

It is not affiliated with, endorsed by, or sponsored by AUDI AG, Volkswagen AG, or Aisin AW.
All product names and trademarks belong to their respective owners.

License: [MIT](LICENSE). Third-party material: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).
