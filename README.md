# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version 0.1.4](https://img.shields.io/badge/version-0.1.4-blue)
[![CI](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml)
[![Release](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Build your own navigation maps for the Audi RNS-E 193 / 193PU from OpenStreetMap.**
osm2rnse turns an `.osm.pbf` or `.gpkg` extract into a routable DVD-ISO or SD card image: pure Python,
no runtime dependencies, Linux, macOS (Apple Silicon & Intel), and Windows (x64 & ARM64), command line or local browser GUI.

**[Project website](https://aschwehm.github.io/osm2rnse/)** · **[Releases](https://github.com/aschwehm/osm2rnse/releases)**

![3D birdview on A60 motorway cloverleaf with blue shield, turn-by-turn splitscreen, roundabout icon, POIs & ETA](docs/images/map-3d-birdview.png)

*Emulator screenshot of an OpenStreetMap-derived map (© OpenStreetMap contributors) in
[jroark/rnse](https://github.com/jroark/rnse) with user-supplied firmware, which is not included.
On-screen menus and controls belong to that firmware and its rights holders.*

<p>
  <img src="docs/images/highway-splitscreen.png" alt="Highway Mode splitscreen on A61 with upcoming exits, parking, 1min timer and 130 sign" width="49%">
  <img src="docs/images/custom-pois.png" alt="Custom coloured POI icons (purple circle &amp; custom PNG) rendered on the 2D map" width="49%">
</p>

<p>
  <img src="docs/images/gui-cockpit.png" alt="osm2rnse v0.1.4 browser GUI with Saved Profiles, 1-Click SD Refresh, Multi-Country queue, Geofabrik downloader &amp; Pre-Flash Check PASS (8/8)" width="49%">
  <img src="docs/images/gui-bbox-map.png" alt="Europe-wide map area selector with live OpenStreetMap tiles (DACH / 24 EU countries)" width="49%">
</p>

## Real-hardware road-tested: more testers wanted

> [!NOTE]
> `v0.0.3b` passed a **live real-car road test on an Audi RNS-E 193** (`pcbbc 0310` firmware, SD Slot 2 `0x96`):
> 2D/3D maps, search, routing, roundabout exit announcements, one-way icons, 3–4 s rerouting, clean zoomed-out
> overview labels, and **spoken `VOICEDAT.KWI` voice guidance over car speakers** all worked.
> **`v0.1.4`** expands support from 8 to **24 European countries** (`DE, AT, CH, LI, FR, NL, BE, LU, IT, ES, PT,
> DK, SE, NO, FI, GB, IE, PL, CZ, SK, HU, SI, HR, GR` — with firmware codes, left-hand-traffic metadata for
> `GB`/`IE`, island polygons, TMC tables, `SPW.CFG`, `ZONESEL.IDX`, `/SDS/SML/`, and EU highway shields) and adds
> a **Pre-Flash Quality Verifier** (`osm2rnse verify <file.iso|file.img> [--json]`, `--verify` build flag, GUI
> `POST /api/verify`, and automatic Build Summary & pre-flash SD safety checks).
> Built on **`v0.1.3`** (Multi-Country Europe Builds + Saved Profiles & 1-Click SD Partition 2 Refresh),
> **`v0.1.2`** (Live-TMC parcel Frame 3 map overlay & dynamic detours across L0–L6), **`v0.1.1`**
> (`L10`/`L12` overview parcels & `L8→L10` guidance fix), and **`v0.1.0`** (**clean-room SDS `/SDS/SML/`**,
> **Highway Mode splitscreen**, **Custom POIs with custom coloured icons**, **Europe-wide district search**,
> **left/right arrival announcements**, **5-platform apps**, **Geofabrik downloads**, and **clean-room RDS-TMC**).
> Use at your own risk and do **not** modify the unit's firmware.

If you own an RNS-E 193 and want to try a disc, please
**[open a Hardware Test Report](https://github.com/aschwehm/osm2rnse/issues/new?template=hardware-test-report.md)**.
Failures are as useful as successes. Read [hardware testing](docs/HARDWARE_TESTING.md) first, or copy this table:

```markdown
| Field | Your result |
|---|---|
| Hardware / unit index | |
| Firmware | |
| Media (DVD / SD 0x96) | |
| Map region / source | |
| Boot | |
| 2D map | |
| 3D birdview | |
| Routing | |
| Search | |
| POIs | |
| Notes | |
```

## Status

| Verified | |
|---|---|
| Real-car road test on Audi RNS-E 193 (`pcbbc 0310`, SD Slot 2 `0x96`): 2D/3D, search, POIs, live turn-by-turn guidance, roundabouts, rerouting, and spoken voice guidance | ✅ |
| 2D and 3D birdview with calibrated, collision-filtered place and street names | ✅ |
| Yellow and blue road shields (`VERPARA`), turn & roundabout boxes (`EXPCTVGA` / `PCTVGA`), and on-screen speed-limit signs (`SPW.CFG` + MultiLink limits) | ✅ |
| Live driving map-matching, junction zoom, continuation-aware maneuvers, and Level 0/2/4/6/8 multi-region routing (`maxspeed`, one-way, roundabouts, car access filtering) | ✅ |
| Search: city, street, house number (incl. left/right side-of-street arrival announcements), intersection (Europe-wide district-to-parent-city indexing, OEM `ZONESEL` IDs, umlauts/accents in `LISTE`, `SRAL` city disambiguation) | ✅ |
| Clean-room SDS speech spelling lists (`/SDS/SML/SMLFILE.CSV`, `CT_<PLATE>.SML`, large-city `ST_*.SML`, uncompressed; boot-time load by firmware `0x0200fc76` verified in emulator) | ✅ |
| Highway Mode splitscreen (`mhr[18]` + L0 `frame[4]`): upcoming motorway exits with numbers, `P` parking, rest/service areas, fuel & restaurants, live `Xmin` timers, plus L0 `RG` motorway signposts & spoken motorway refs (`A60` etc.) | ✅ |
| Quality-filtered built-in POIs + **Custom POIs with custom coloured icons** (`.csv`/`.gpx`/`.geojson` + 14 coloured circle/glyph presets or `.png`/`.bmp` upload quantized into `VERPARA.KWI`, rendered on 2D/3D map & searchable in *Sonderziele*) | ✅ |
| **24 European countries** (`DE, AT, CH, LI, FR, NL, BE, LU, IT, ES, PT, DK, SE, NO, FI, GB, IE, PL, CZ, SK, HU, SI, HR, GR`) with firmware codes, left-hand-traffic metadata (`GB`/`IE`), island outlines, TMC tables, EU shields & seamless multi-country merging (`read_osm_multi`) | ✅ |
| **Pre-flash quality verifier** (`osm2rnse verify <iso|img> [--json]`, `--verify`, GUI auto-verify & pre-SD-flash gate) checking container layout, `05.CMP`, `ALLDATA.KWI`, `L0→L10` parcel coverage, routing, search, SDS, TMC & voice | ✅ |
| Saved GUI & CLI build profiles (`--save-profile` / `--profile` / `--list-profiles`) & 1-click SD Partition 2 refresh | ✅ |
| `05.CMP` `EXPBPE` compression (about 50% smaller) | ✅ |
| Pure-Python ISO 9660, `0x96` SD images (FAT16 + FAT32, 4/8/16/32 GB presets, `--sd-fit-data`) & non-destructive Partition 2 updater (`--update-sd`, keeps MP3s bit-identical; verified on `.img`, real physical card writes need testing) | ✅ |
| Built-in Geofabrik region downloader (`--list-regions`, `--download`, resumable HTTPS + MD5 check) in CLI & GUI | ✅ |
| Clean-room RDS-TMC traffic database (`ALLDATA.KWI` record `27` + parcel `Frame 3` link tables across L0/L2/L4/L6 from OSM `TMC:*` tags + optional `--tmc-lcl`): `Info` list, detail view, map overlay & dynamic detour link tables (OSM-only covers ~2% of DE codes — supply an ISO 14819-3 LCL for full coverage) | ✅ |
| Standalone GUI & CLI across Linux (`x86_64` AppImage), macOS (`arm64` & `x86_64` `.app`), and Windows (`x64` & `arm64` `.exe`) with map area selector & Voice Studio | ✅ |
| Spoken voice guidance (`VOICEDAT.KWI`: WAV folder, Piper CPU, Qwen3-TTS GPU) — verified in real car | ✅ |

| Not yet / untested | |
|---|---|
| Real-car SDS voice dialogue test (`"Zielort eingeben"` / `"Straße eingeben"`) & real-car Highway Mode `RG` signpost destination-city clip playback | 🚧 |
| Physical DVD-R / DVD+R burn test & stock firmware test | 🚧 |
| Live car FM RDS-TMC reception & Frame 3 detour road test (binary & emulator verified) | 🚧 |
| Physical SD card raw-device `--update-sd` tests on Windows & macOS (verified on `.img` + mocked device enumeration) | 🚧 |
| Real-car hardware tests in the 16 newly added European countries (incl. left-hand-traffic `GB`/`IE`) | 🚧 |
| RNS-E 192 (non-193PU) | 🚧 |

## Documentation

| Page | Content |
|---|---|
| [Quickstart](docs/QUICKSTART.md) | Standalone downloads (Windows/macOS/Linux), Geofabrik download, SD Partition 2 updater, TMC & Voice Studio |
| [Gallery](docs/GALLERY.md) | Sixteen screenshots of OpenStreetMap-built maps, Highway Mode splitscreen, custom POI icons, speed signs, TMC traffic info, and the GUI |
| [Architecture](docs/ARCHITECTURE.md) | Pipeline, disc files, emulator verification and upstream patches |
| [Hardware testing](docs/HARDWARE_TESTING.md) | Safety notes and the test report checklist |
| [AGENTS.md](AGENTS.md) | Contributor guide and KIWI/RNS-E invariants for AI coding agents |

## Reversed file formats

Byte layouts of every file, starting at the [format overview](docs/formats/README.md):

[Disc and SD layout](docs/formats/DISC_AND_SD_LAYOUT.md) ·
[05.CMP](docs/formats/05_CMP.md) ·
[ALLDATA.KWI](docs/formats/ALLDATA_KWI.md) ·
[Highway Mode & signposts](docs/formats/HIGHWAY_AND_SIGNPOSTS.md) ·
[RDS-TMC traffic](docs/formats/TMC.md) ·
[REGION.KWI](docs/formats/REGION_KWI.md) ·
[Address and intersection search](docs/formats/ADDRESS_AND_INTERSECTION_IDX.md) ·
[POI search](docs/formats/POI_IDX.md) ·
[SDS speech spelling](docs/formats/SDS.md) ·
[VERPARA and road shields](docs/formats/VERPARA_AND_SHIELDS.md)

## AI development disclaimer

Large parts of the reverse engineering, code, tests, UI and documentation were developed with AI assistance, using
Claude Opus 5.6, Claude Sonnet 5.6, DeepSeek v4.1 Flash, Gemini 4 Helium and Gemini 4 Neon.

## Legal and license

osm2rnse is an independent open-source interoperability implementation of JIS D 0810 (KIWI), written from
scratch, with no proprietary firmware, OEM code or commercial map data. Format details come from public
sources and from analysing reference media and firmware for interoperability. It is not affiliated with,
endorsed by or sponsored by AUDI AG, Volkswagen AG or Aisin AW; trademarks belong to their owners.
Map data © OpenStreetMap contributors ([ODbL](https://www.openstreetmap.org/copyright)).

[MIT License](LICENSE) · [Third-party material](THIRD_PARTY_LICENSES.md) · [Contributing](CONTRIBUTING.md)
