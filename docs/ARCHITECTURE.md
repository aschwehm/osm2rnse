# Architecture

[README](../README.md) · [Quickstart](QUICKSTART.md) · [Gallery](GALLERY.md) · [Hardware testing](HARDWARE_TESTING.md)

## Pipeline

```text
.osm.pbf / .gpkg
      |  osm_reader     parse roads, areas, places, addresses, POIs
      |  kiwi_geo       tile into KIWI parcels and zoom levels
      |  writers        kiwi_writer, region_writer, index_writer, poi_writer, verpara_writer
      |  compress_bpe   optional 05.CMP EXPBPE compression
      v  iso_pure / iso_builder (xorriso) / sd_builder
DVD-ISO or SD card image (0x96)
```

`voice_tts` optionally supplies `VOICEDAT.KWI` (cached pack, WAV folder, or Piper / Qwen3-TTS running in a venv
of their own, so the core keeps no dependencies); `voice_writer` encodes it and links it into `ALLDATA.KWI`.

`cli` and `gui` drive the same pipeline. The sources are in [`src/osm2rnse`](../src/osm2rnse).

## Files on the disc

| File | Content | Format |
|---|---|---|
| `ALLDATA.KWI` | Map parcels, multiple zoom levels | [ALLDATA.KWI](formats/ALLDATA_KWI.md) |
| `REGION.KWI` | Routing graph | [REGION.KWI](formats/REGION_KWI.md) |
| `INDEXDAT.KWI`, `IDX/*.IDX` | City, street, house number, intersection and POI search | [Address and intersections](formats/ADDRESS_AND_INTERSECTION_IDX.md), [POI](formats/POI_IDX.md) |
| `VERPARA.KWI`, `EXPCTVGA.KWI`, `PCTVGA.KWI`, `PCT2MNG.KWI` | Road shields, POI icons, and turn/roundabout maneuver symbols | [Shields](formats/VERPARA_AND_SHIELDS.md) |
| `VOICEDAT.KWI` | Spoken guidance prompts (optional) | [VOICEDAT.KWI](formats/VOICEDAT_KWI.md) |
| `05.CMP` | Block table of the compressed files (`--compress`) | [05.CMP](formats/05_CMP.md) |
| `PAD.BIN` | Padding so the unit detects a DVD | [Disc and SD layout](formats/DISC_AND_SD_LAYOUT.md) |

[Format overview](formats/README.md): common primitives and links to every page.

## Emulator verification

Verification uses the [jroark/rnse](https://github.com/jroark/rnse) emulator by John Roark with these harnesses.
You need to supply the firmware yourself.

- [scripts/test_in_emu.sh](../scripts/test_in_emu.sh)
- [scripts/test_route_in_emu.sh](../scripts/test_route_in_emu.sh)
- [scripts/test_search_in_emu.sh](../scripts/test_search_in_emu.sh)

## Upstream emulator patches

Rendering fixes found along the way (Q2 graphics engine — now merged upstream in [`jroark/rnse` PR #34](https://github.com/jroark/rnse/pull/34); the patch is only needed for older checkouts):

- [scripts/rnse_q2_fixes.patch](../scripts/rnse_q2_fixes.patch): the patch itself
- [RNSE_Q2_PATCH.md](RNSE_Q2_PATCH.md): why each change was needed
- [UPSTREAM_RNSE_PR.md](UPSTREAM_RNSE_PR.md): upstream status and verification notes
