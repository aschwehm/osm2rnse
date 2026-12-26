# Disc and SD card layout

[Format index](README.md) · Writers: [`iso_builder.py`](../../src/osm2rnse/iso_builder.py),
[`iso_pure.py`](../../src/osm2rnse/iso_pure.py), [`sd_builder.py`](../../src/osm2rnse/sd_builder.py)

## ISO 9660 image

Plain **ISO 9660 Level 1**, 2048-byte sectors, **no Rock Ridge, no Joliet**. **Verified:** Rock Ridge entries
make the unit reject the disc.

Two backends produce it: `xorriso -as mkisofs --norock -iso-level 1` or the built-in pure-Python writer.
The volume ID defaults to `86271_V574D1` (upper case, `A-Z 0-9 _`, at most 32 characters).

```text
/ALLDATA.KWI          map parcels
/REGION.KWI           routing graph
/INDEXDAT.KWI         search directory
/IDX/*.IDX            search indexes
/VERPARA.KWI          road shields and POI icons
/EXPCTVGA.KWI         maneuver symbol directory (turns & roundabouts)
/PCTVGA.KWI           maneuver symbol bitmaps & masks
/PCT2MNG.KWI          management table pointing to EXPCTVGA, PCTVGA & VERPARA
/SPW.CFG              speed-limit sign enable table per country (uncompressed)
/05.CMP               only for compressed builds
/PAD.BIN              zero filler
```

Only `ALLDATA.KWI` and `PAD.BIN` are needed to load and draw a map (**verified**); everything else adds routing,
search, POIs or compression. Which optional files are written depends on the build options.

### `SPW.CFG` (speed-limit signs)

Header `u8 country_count, u16 2, u8 4`, followed by `country_count × (u16 country_code, u16 road_type_mask)`.
Bit `n` of the mask enables on-screen speed-limit signs for road type `n` (`0x3FFF` enables all road classes).
Without a country entry, the unit ignores speed limits in the MultiLink trailer.

### `VERSION.TXT`

`osm2rnse` does **not** write it, and the emulator loads the disc without it. Reference media carry a one-line
`KEY=value;` text file (`COMMENT`, `DISC`, `MAP`). **Inferred:** descriptive only.

### `PAD.BIN` and the DVD threshold

The drive type is judged by size. In the emulator a disc counts as **DVD only above 450,000 sectors**
(about 879 MiB); smaller images are reported as CD-ROM. `PAD.BIN` fills the image up to at least
`452,000` sectors (`MIN_DVD_SECTORS`). It is zero-filled, so it compresses well for distribution.

### File order

| Position | File | Why |
|---|---|---|
| Lowest LBA | `05.CMP` | Must precede every compressed file (**verified**) |
| Middle | all other files | |
| Highest LBA | `PAD.BIN` | Keeps real data together |

With `xorriso` this is done by `--sort-weight 1000 /05.CMP` and `--sort-weight -1000 /PAD.BIN`.

### Pure-Python writer layout

| Sector | Content |
|---|---|
| 0..15 | System area (zeros) |
| 16 | Primary Volume Descriptor (system ID `OSM2RNSE`) |
| 17 | Volume Descriptor Set Terminator |
| 18.. | Directories, breadth first |
| then | Type-L path table, Type-M path table |
| then | File data, sector aligned |

Directory records use `NAME;1` for files.

## SD card image (`0x96`)

A card with an MBR and two partitions. Partition 2 holds the ISO image **raw**, byte for byte.

```text
LBA 0          MBR
LBA 2048       partition 1: FAT16 (0x06) or FAT32 (0x0C) for music/media
LBA 2048+F     partition 2: type 0x96, ISO 9660 image
```

`F = fat_mb * 2048` (512-byte sectors, default 16 MiB, allowed 16..30000 MiB). With `--sd-fs auto` (default),
volumes `16..511 MiB` use FAT16 (`0x06`) and `512..30000 MiB` use FAT32 (`0x0C`, with FSInfo at sector 1 and
backup boot sector at sector 6). `--sd-card-gb {4,8,16,32}` automatically sizes Partition 1 to fill an SDHC card
with a ~2% flash-variance margin so the `.img` flashes cleanly with Rufus or `dd`. Passing `--sd-fit-data`
omits `PAD.BIN` from the SD ISO so Partition 2 (`0x96`) matches the exact size of the generated navigation files
(giving ~750–850 MiB back to FAT32 Partition 1 on regional builds; note that the `jroark/rnse` emulator's
`is_dvd()` check still expects > 450,000 sectors).

### MBR (512 bytes)

| Offset | Size | Field |
|---|---|---|
| 0 | 440 | Zero (no boot code) |
| 440 | 4 | Non-zero deterministic 32-bit disk signature (avoids Windows volume collisions) |
| 444 | 2 | Zero |
| 446 | 16 | Entry 1: type `0x06` (FAT16) or `0x0C` (FAT32 LBA), start 2048, `F` sectors |
| 462 | 16 | Entry 2: type `0x96`, start `2048+F`, `ceil(iso_bytes / 512)` sectors |
| 478 | 32 | Zero |
| 510 | 2 | `55 AA` |

Entry layout (little-endian): `u8 status=0, 3B CHS, u8 type, 3B CHS, u32 start_lba, u32 sectors`.
Both CHS fields are the LBA sentinel `FE FF FF`.

- Partition 2 starts on a 1 MiB boundary, so ISO sectors stay 2048-byte aligned. The ISO's `CD001` sits at
  `partition_start_byte + 16 * 2048 + 1`.
- The image is padded to a multiple of 1024 sectors (512 KiB).
- Partition 1 is a normal FAT16 or FAT32 volume (volume label `RNSE_MEDIA`, 2 FATs).

**Verified:** the emulator boots the map from this image through its own `0x96` loader, and the `0x96` SD card
image has been hardware-tested on a physical Audi RNS-E 193 running `pcbbc 0310` firmware in SD Slot 2.
