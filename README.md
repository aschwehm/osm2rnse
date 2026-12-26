# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version 0.0.3b (Alpha)](https://img.shields.io/badge/version-0.0.3b%20(Alpha)-red)
[![CI](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml)
[![Release](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Build your own navigation maps for the Audi RNS-E 193 / 193PU from OpenStreetMap.**
osm2rnse turns an `.osm.pbf` or `.gpkg` extract into a routable DVD-ISO or SD card image: pure Python,
no runtime dependencies, Linux and Windows, command line or local browser GUI.

**[Project website](https://aschwehm.github.io/osm2rnse/)** · **[Releases](https://github.com/aschwehm/osm2rnse/releases)**

![3D birdview of a map built from OpenStreetMap data](docs/images/map-3d-birdview.png)

*Emulator screenshot of an OpenStreetMap-derived map (© OpenStreetMap contributors) in
[jroark/rnse](https://github.com/jroark/rnse) with user-supplied firmware, which is not included.
On-screen menus and controls belong to that firmware and its rights holders.*

## First real-hardware test done: more testers wanted

> [!NOTE]
> `v0.0.2b` booted and navigated on a **real Audi RNS-E 193** (`pcbbc 0310` firmware, SD Slot 2 `0x96`).
> **`v0.0.3b` (Alpha)** fixes every issue found on that first road test (live turn-by-turn guidance, maneuver
> symbols, residential street snapping, multi-region overview lines, zoomed-out label clutter, saved-destination
> country codes, FAT32 4–32 GB SD card images, and optional auto-sized `0x96` Partition 2) — verified in the emulator and ready for the next road test.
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
| First real-car boot on Audi RNS-E 193 (`pcbbc 0310`, SD Slot 2 `0x96`): 2D/3D, search, POIs, routing | ✅ |
| 2D and 3D birdview with calibrated, collision-filtered place and street names | ✅ |
| Yellow and blue road shields (`VERPARA`) + turn & roundabout maneuver boxes (`EXPCTVGA` / `PCTVGA`) | ✅ |
| Live driving map-matching, junction zoom, and Level 0/2/4/6/8 multi-region routing (`maxspeed`, one-way, roundabouts) | ✅ |
| Search: city, street, house number, intersection (OEM-compatible `ZONESEL` country zone IDs) | ✅ |
| Quality-filtered POIs: nearby, in a city, by name | ✅ |
| 8 European countries: DE/AT/CH/LI verified; FR/NL/BE/LU codes derived | ✅ |
| `05.CMP` `EXPBPE` compression (about 50% smaller) | ✅ |
| Pure-Python ISO 9660 and `0x96` SD card images (FAT16 + FAT32 with 4/8/16/32 GB card presets) | ✅ |
| Browser GUI (Linux, Windows `.bat` / `.exe`) with map bounding box selection & Voice Studio | ✅ |
| Spoken voice guidance: `VOICEDAT.KWI` (WAV folder, Piper, Qwen3-TTS); real-car audio untested | ✅ |

| Not yet / untested | |
|---|---|
| Physical DVD-R / DVD+R burn test & stock firmware test | 🚧 |
| Real-car verification of `v0.0.3a` live turn-by-turn guidance & voice audio | 🚧 |
| TMC / dynamic traffic | 🚧 |
| Cross-border multi-country PBF builds | 🚧 |
| RNS-E 192 (non-193PU) | 🚧 |

## Documentation

| Page | Content |
|---|---|
| [Quickstart](docs/QUICKSTART.md) | Install on Linux / Windows, browser GUI, Windows `.exe`, command line |
| [Gallery](docs/GALLERY.md) | Nine screenshots of OpenStreetMap-built maps and the GUI |
| [Architecture](docs/ARCHITECTURE.md) | Pipeline, disc files, emulator verification and upstream patches |
| [Hardware testing](docs/HARDWARE_TESTING.md) | Safety notes and the test report checklist |

## Reversed file formats

Byte layouts of every file, starting at the [format overview](docs/formats/README.md):

[Disc and SD layout](docs/formats/DISC_AND_SD_LAYOUT.md) ·
[05.CMP](docs/formats/05_CMP.md) ·
[ALLDATA.KWI](docs/formats/ALLDATA_KWI.md) ·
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
