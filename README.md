# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version 0.0.7a (Alpha)](https://img.shields.io/badge/version-0.0.7a%20(Alpha)-red)
[![CI](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml)
[![Release](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Build your own navigation maps for the Audi RNS-E 193 / 193PU from OpenStreetMap.**
osm2rnse turns an `.osm.pbf` or `.gpkg` extract into a routable DVD-ISO or SD card image: pure Python,
no runtime dependencies, Linux, macOS (Apple Silicon & Intel), and Windows (x64 & ARM64), command line or local browser GUI.

**[Project website](https://aschwehm.github.io/osm2rnse/)** · **[Releases](https://github.com/aschwehm/osm2rnse/releases)**

![3D birdview with active route, ETA and calibrated labels](docs/images/map-3d-birdview.png)

*Emulator screenshot of an OpenStreetMap-derived map (© OpenStreetMap contributors) in
[jroark/rnse](https://github.com/jroark/rnse) with user-supplied firmware, which is not included.
On-screen menus and controls belong to that firmware and its rights holders.*

<p>
  <img src="docs/images/gui-cockpit.png" alt="osm2rnse browser GUI with Geofabrik downloader, TMC and Build Summary" width="49%">
  <img src="docs/images/gui-bbox-map.png" alt="Map area selection with live OpenStreetMap tiles" width="49%">
</p>

## Real-hardware road-tested: more testers wanted

> [!NOTE]
> `v0.0.3b` passed a **live real-car road test on an Audi RNS-E 193** (`pcbbc 0310` firmware, SD Slot 2 `0x96`):
> 2D/3D maps, search, routing, roundabout exit announcements, one-way icons, 3–4 s rerouting, clean zoomed-out
> overview labels, and **spoken `VOICEDAT.KWI` voice guidance over car speakers** all worked.
> **`v0.0.7a` (Alpha)** adds **standalone binaries for all 5 platforms** (Windows x64 & ARM64 `.exe`,
> macOS Apple Silicon & Intel `.app`, Linux `x86_64` `.AppImage`), a built-in **one-click Geofabrik region
> downloader** (resumable HTTPS with MD5 check), a **non-destructive SD card Partition 2 (`0x96`) updater**
> that replaces only the map while keeping your FAT16/FAT32 MP3 music bit-identical (with full SHA-256 read-back
> verification), and a **clean-room RDS-TMC traffic database** (`ALLDATA.KWI` record `27`, `0xaf50`) displaying
> traffic messages with road shields, directions, and hazard icons in the RNS-E `Info` list and detail screen
> (emulator-verified; map overlay / dynamic rerouting via parcel frame 3 is specified as follow-up).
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
| Search: city, street, house number, intersection (OEM-compatible `ZONESEL` IDs, umlauts/accents in `LISTE`, `SRAL` city disambiguation) | ✅ |
| Quality-filtered POIs: nearby, in a city, by name | ✅ |
| 8 European countries: DE/AT/CH/LI verified; FR/NL/BE/LU codes derived | ✅ |
| `05.CMP` `EXPBPE` compression (about 50% smaller) | ✅ |
| Pure-Python ISO 9660, `0x96` SD images (FAT16 + FAT32, 4/8/16/32 GB presets, `--sd-fit-data`) & non-destructive Partition 2 updater (`--update-sd`, keeps MP3s bit-identical; verified on `.img`, real physical card writes need testing) | ✅ |
| Built-in Geofabrik region downloader (`--list-regions`, `--download`, resumable HTTPS + MD5 check) in CLI & GUI | ✅ |
| Clean-room RDS-TMC traffic database (`ALLDATA.KWI` record `27` from OSM `TMC:*` tags + optional `--tmc-lcl`): `Info` list, detail view, road shields & hazard icons (emulator-verified; OSM-only covers ~2% of DE codes — supply an ISO 14819-3 LCL for full coverage) | ✅ |
| Standalone GUI & CLI across Linux (`x86_64` AppImage), macOS (`arm64` & `x86_64` `.app`), and Windows (`x64` & `arm64` `.exe`) with map area selector & Voice Studio | ✅ |
| Spoken voice guidance (`VOICEDAT.KWI`: WAV folder, Piper CPU, Qwen3-TTS GPU) — verified in real car | ✅ |

| Not yet / untested | |
|---|---|
| Physical DVD-R / DVD+R burn test & stock firmware test | 🚧 |
| TMC map overlay ("Show on map") & dynamic traffic detours (parcel frame 3 documented in `docs/formats/TMC.md`, planned next) + live car FM RDS-TMC reception test | 🚧 |
| Physical SD card raw-device `--update-sd` tests on Windows & macOS (verified on `.img` + mocked device enumeration) | 🚧 |
| Cross-border multi-country PBF builds | 🚧 |
| RNS-E 192 (non-193PU) | 🚧 |

## Documentation

| Page | Content |
|---|---|
| [Quickstart](docs/QUICKSTART.md) | Standalone downloads (Windows/macOS/Linux), Geofabrik download, SD Partition 2 updater, TMC & Voice Studio |
| [Gallery](docs/GALLERY.md) | Fourteen screenshots of OpenStreetMap-built maps, speed signs, TMC traffic info, and the GUI |
| [Architecture](docs/ARCHITECTURE.md) | Pipeline, disc files, emulator verification and upstream patches |
| [Hardware testing](docs/HARDWARE_TESTING.md) | Safety notes and the test report checklist |
| [AGENTS.md](AGENTS.md) | Contributor guide and KIWI/RNS-E invariants for AI coding agents |

## Reversed file formats

Byte layouts of every file, starting at the [format overview](docs/formats/README.md):

[Disc and SD layout](docs/formats/DISC_AND_SD_LAYOUT.md) ·
[05.CMP](docs/formats/05_CMP.md) ·
[ALLDATA.KWI](docs/formats/ALLDATA_KWI.md) ·
[RDS-TMC traffic](docs/formats/TMC.md) ·
[REGION.KWI](docs/formats/REGION_KWI.md) ·
[Address and intersection search](docs/formats/ADDRESS_AND_INTERSECTION_IDX.md) ·
[POI search](docs/formats/POI_IDX.md) ·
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
