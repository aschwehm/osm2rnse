# Reversed file formats

[README](../../README.md) · [Architecture](../ARCHITECTURE.md)

Reference pages for every binary file `osm2rnse` writes. Each page follows the open-source Python writer,
so you can read the table and then jump to working code in [`src/osm2rnse`](../../src/osm2rnse).

| Page | Files | Writer |
|---|---|---|
| [Disc and SD layout](DISC_AND_SD_LAYOUT.md) | ISO 9660 tree, `PAD.BIN`, `0x96` SD image & Partition 2 updater | `iso_builder.py`, `iso_pure.py`, `sd_builder.py`, `sd_updater.py` |
| [05.CMP](05_CMP.md) | `05.CMP` block table and `EXPBPE` compression | `compress_bpe.py` |
| [ALLDATA.KWI](ALLDATA_KWI.md) | Map parcels: roads, background, names | `kiwi_geo.py`, `kiwi_writer.py` |
| [Highway Mode & signposts](HIGHWAY_AND_SIGNPOSTS.md) | `ALLDATA.KWI` `mhr[18]`, L0 `frame[4]`, L0 `RG` signposts & `VOICEDAT.KWI` clips | `highway_writer.py`, `kiwi_writer.py`, `voice_writer.py` |
| [RDS-TMC traffic database](TMC.md) | `ALLDATA.KWI` record 27 (`0xaf50`) Alert-C locations, events, texts & parcel frame 3 | `tmc_writer.py` |
| [REGION.KWI](REGION_KWI.md) | Routing graph | `region_writer.py` |
| [Address and intersection search](ADDRESS_AND_INTERSECTION_IDX.md) | `INDEXDAT.KWI`, `ZONESEL`, `ZN*SRC`, `FMCDT`, `SADSR`, `ITSSR`, `ITSDT` | `index_writer.py`, `countries.py` |
| [POI search](POI_IDX.md) | `ARGSR`, `ARSSR`, `POIDT`, `POISR`, `ZNPOISRC` | `poi_writer.py` |
| [Road shields and icons](VERPARA_AND_SHIELDS.md) | `VERPARA.KWI`, `PCT2MNG.KWI` | `verpara_writer.py` |
| [Spoken guidance](VOICEDAT_KWI.md) | `VOICEDAT.KWI`: phrase table and ADPCM clips | `voice_writer.py`, `voice_phrases.py` |
| [SDS speech spelling](SDS.md) | `/SDS/SML/SMLFILE.CSV`, `CT_*.SML`, `ST_*.SML` | `sds_writer.py` |

## How much to trust a field

| Mark | Meaning |
|---|---|
| **Verified** | The behaviour was observed in the [jroark/rnse](https://github.com/jroark/rnse) emulator |
| **Inferred** | Copied from reference media or derived by analogy; the effect of the value is not proven |
| **Partial** | The structure works, but some values or ranges are unexplored |

Core map, routing, address search, POI, spoken `VOICEDAT.KWI` guidance, and `0x96` SD image formats have been
road-tested on a physical Audi RNS-E 193 (`pcbbc 0310`); physical DVD-R burns, stock firmware, live FM TMC
reception, live SDS voice dialogue, and Highway Mode RG signpost city-clip playback remain pending real-car
verification. Fields without a mark belong to a structure that loads and works in the emulator as a whole;
that does not prove the meaning of every single byte.

## Common primitives

### Byte order and units

- All KIWI and index files are **big-endian** (ISO 9660 and the MBR follow their own standards).
- `u8`, `u16`, `u32` are unsigned; `s24` is a **sign-magnitude** 24-bit value (bit 23 = negative), not two's complement.
- "Word" means 2 bytes. Many offsets and lengths count words.
- Text in map and index files is ISO 8859-1 (Latin-1). Search keys are upper-case ASCII.

### Coordinates (JIS D 0810)

One unit is 1/28800 degree (1/8 arc second). North and east are positive.

```text
geonum  = s24                         3 bytes
PID     = lat s24, 00, lon s24, 00    8 bytes
NORMP6  = lat s24, lon s24            6 bytes ("RLXY" in index files)
```

### Parcel grid

The map frame covers longitude -31.625 to 96.375 (128 degrees) and latitude 0 to 85 1/3 degrees.
Grid indices `(gx, gy)` count from the south-west corner.

| Level | Grid (lon x lat) | Parcel size (lon x lat) | Use |
|---|---|---|---|
| L0 | 4096 x 4096 | 1/32° x 1/48° | All streets; finest routing links |
| L2 | 1024 x 1024 | 1/8° x 1/12° | Routing base graph |
| L4 | 256 x 256 | 1/2° x 1/3° | Upper routing and overview |
| L6 | 64 x 64 | 2° x 4/3° | Upper routing and overview |
| L8 | 16 x 16 | 8° x 16/3° | Upper routing and overview |

Levels 10 and 12 exist in the level table but get no parcels. Inside a parcel, `x` runs east and `y` north,
both `0..4096`, whatever the level.

### Sectors and addresses

- A CD/DVD sector is **2048 bytes**. Files and most sections are padded to it.
- `ALLDATA.KWI` and `REGION.KWI` address data in 32-byte logical sectors: `DSA = (sector << 8) | (byte_in_sector / 32)`.
- `0xFFFFFFFF` (DSA) or `0xFFFF` (word offset) means "not present".
