# Hardware testing

[README](../README.md) · [Quickstart](QUICKSTART.md) · [Gallery](GALLERY.md) · [Architecture](ARCHITECTURE.md)

## Safety & brick-risk evaluation

osm2rnse has passed **live real-car road tests** on a physical Audi RNS-E 193 (`pcbbc 0310` firmware,
SD Slot 2 `0x96` image): boot, 2D/3D maps, city/street/house-number search, POIs, routing, roundabout
exit announcements, one-way icons, 3–4 s rerouting, and **spoken `VOICEDAT.KWI` voice guidance** over the
car speakers all worked. Through **`v0.1.4`**, osm2rnse expands coverage to 24 European countries
(including `GB`/`IE` left-hand-traffic metadata, island outlines, TMC tables, and EU highway shields), adds a
pre-flash quality verifier (`osm2rnse verify <file.iso|file.img>`, `--verify`, and GUI auto-verify), multi-country
Europe builds (merging multiple extracts with border deduplication), saved GUI/CLI build profiles & 1-click SD
Partition 2 refresh, Live-TMC parcel `Frame 3` road-link tables across `L0–L6`, and long-distance `L8 → L10`
route-parcel fixes
(emitting `L10`/`L12` overview parcels with exact per-level `PARMAN` tables) on top of clean-room SDS speech spelling lists
(`/SDS/SML/`), Highway Mode splitscreen (upcoming exits, parking, rest areas & live `Xmin` timers) plus
spoken motorway refs & `RG` signposts, Custom POIs with custom coloured icons (`.csv`/`.gpx`/`.geojson` +
`.png`/`.bmp`), Europe-wide district-under-city search, left/right house-number arrival announcements,
on-screen speed-limit signs, 5-platform standalone apps, Geofabrik downloads, a non-destructive SD Partition
2 (`0x96`) updater, and a clean-room RDS-TMC traffic database (`Info` list + detail view). Physical
DVD-R/DVD+R burns, stock firmware, physical Windows/macOS SD raw writes, live car FM RDS-TMC reception,
live SDS voice dialogue, and Highway Mode RG signpost city-clip playback remain pending real-car verification.

### Why a pure map disc or SD card cannot brick an RNS-E 193

- **No firmware or update files are generated:** osm2rnse never writes `LOADING.KWI`, `*INDEX.TXT`, `00.VNS`,
  `LDM.BIN`, or `A*.MOT`. Without an update container and a higher software index, the unit's update loader does
  not touch internal NOR flash.
- **Read-only map data:** `ALLDATA.KWI`, `REGION.KWI`, `INDEXDAT.KWI`, `IDX/*.IDX`, `VERPARA.KWI`, `PCT2MNG.KWI`,
  and `05.CMP` are read-only navigation data consumed by the map application.
- **SD Slot 2 (`0x96`) is doubly isolated:** Firmware updates on the RNS-E 193 only ever run from the optical
  drive, never from an SD card.
- **Remaining realistic risk:** An unhandled parser edge case on real hardware can freeze the navigation UI or
  trigger a watchdog reboot. This is temporary and reversible once the test media is removed.

## 3-step rollback plan

1. **Normal exit (5 s):** Eject the test DVD (or pull the test SD card out of Slot 2) and reinsert your original
   navigation media.
2. **Soft reset if the UI freezes (15 s):** Hold **`RADIO` + `SETUP`** together for ~10–15 seconds until the unit
   restarts. Remove the test SD card beforehand or eject the test DVD immediately as the faceplate powers up.
3. **Hard reset fallback (2 min):** Pull the RNS-E fuse in the vehicle fuse box for ~60 seconds, then reinsert.
   *Make sure you have your 4-digit radio PIN on hand before starting, just in case your vehicle's instrument
   cluster does not auto-authenticate the unit.*

## Media & pre-flight checklist

- **Testing is at your own risk.** Never modify or flash the unit's firmware as part of a map test.
- **Test while parked** with stable vehicle voltage (ignition/engine on). Never rely on experimental maps for
  driving decisions, and never operate the unit while driving.
- **Keep your original media untouched** and always test on a separate blank disc or spare SDHC card.
- **If testing via DVD (stock firmware or base custom firmware):**
  - Use a standard single-layer **`DVD+R` or `DVD-R` (4.7 GB)** for regional builds (~900 MB ISO).
  - Prefer a quality `DVD+R` burned slowly (2×–4×) with booktype **`DVD-ROM`** if your burner supports it.
  - **Do not use `CD-R`** (rejected as a non-DVD) and avoid **`DVD-RW` / `DVD+RW`** (frequently unreadable by aged
    RNS-E optical pickups).
- **If testing via SD Slot 2 (`0x96`, custom firmware with SD Maps enabled):**
  - Build a FAT32 card image matched to your card size (`--sd-card-gb 8|16|32` or the GUI preset) so the full
    remaining card capacity is usable for MP3s in Partition 1 (`FAT32`) right alongside Partition 2 (`0x96`).
    Add `--sd-fit-data` (or enable the auto-size toggle in the GUI) to shrink Partition 2 to the exact size of
    the generated navigation data (no 883 MiB DVD padding) and give the freed space back to Partition 1.
  - Write the `.img` with Rufus or `dd` to a **separate 4–32 GB SDHC card** and insert it into **Slot 2 (right slot)**.
  - Note: Third-party tools like NavPOInt expect proprietary OEM update files (`LOADING.KWI`/`00.VNS`) on an ISO;
    flash the `.img` produced by osm2rnse directly instead.
  - Slot 2 overrides any DVD in the optical drive; pulling the card restores the DVD immediately.
- **Voice guidance note:** Optional spoken guidance (`VOICEDAT.KWI`) can be generated via Voice Studio (Piper CPU, Qwen3-TTS GPU, or custom WAVs) and has been verified live on an RNS-E 193. Without it, visual guidance works silently.
- **Privacy in reports:** Never attach firmware, OEM map data, or OEM disc images. Hide VIN, licence plate, and
  home address in photos.

## Report checklist

**[Open a Hardware Test Report](https://github.com/aschwehm/osm2rnse/issues/new?template=hardware-test-report.md)**,
or copy this:

```markdown
| Field | Your result |
|---|---|
| Unit model / index (e.g. 193 or 193PU) | |
| Firmware version | |
| Media (DVD type / SD 0x96) | |
| osm2rnse version and flags | |
| Map region / source | |

| Check | OK / fail / not tried | Details |
|---|---|---|
| Boot: media accepted | | |
| 2D map | | |
| 3D birdview | | |
| Routing | | |
| Search (city, district, street, house number left/right, intersection) | | |
| POIs & Custom POIs / custom coloured icons | | |
| Highway Mode splitscreen (exits, parking, rest areas, `Xmin` timers) | | |
| Road shields & speed-limit signs | | |
| Voice guidance (`VOICEDAT.KWI`, incl. motorway refs & signposts) | | |
| SDS voice spelling (`"Zielort eingeben"` / `"Straße eingeben"`) | | |
| SD Partition 2 updater (`--update-sd`, MP3s preserved) | | |
| RDS-TMC `Info` list / live FM reception | | |

**Observations / photos:**
```
