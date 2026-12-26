# Hardware testing

[README](../README.md) · [Quickstart](QUICKSTART.md) · [Gallery](GALLERY.md) · [Architecture](ARCHITECTURE.md)

## Safety & brick-risk evaluation

osm2rnse has passed its **first real-car test** on a physical Audi RNS-E 193 (`pcbbc 0310` firmware,
SD Slot 2 `0x96` image): boot, 2D/3D maps, city/street/house-number search, POIs, and routing worked.
`v0.0.3a` ships fixes for every issue reported on that test (live guidance, maneuver symbols, residential
street snapping, multi-region overview lines, zoomed-out label clutter, OEM-compatible country zones, and
FAT32 4–32 GB SD card images); physical DVD burns and real-car voice audio remain untested so far.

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
  - Write the `.img` with Rufus or `dd` to a **separate 4–32 GB SDHC card** and insert it into **Slot 2 (right slot)**.
  - Note: Third-party tools like NavPOInt expect proprietary OEM update files (`LOADING.KWI`/`00.VNS`) on an ISO;
    flash the `.img` produced by osm2rnse directly instead.
  - Slot 2 overrides any DVD in the optical drive; pulling the card restores the DVD immediately.
- **Voice guidance note:** Optional spoken guidance (`VOICEDAT.KWI`) can be generated via Voice Studio (Piper CPU, Qwen3-TTS GPU, or custom WAVs). Without it, visual guidance works silently; real-car audio playback is untested so far.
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
| Search (city, street, house number, intersection) | | |
| POIs | | |
| Road shields | | |
| Voice guidance (`VOICEDAT.KWI`, if enabled) | | |

**Observations / photos:**
```
