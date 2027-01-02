# ALLDATA.KWI (map parcels)

[Format index](README.md) · Writers: [`kiwi_writer.py`](../../src/osm2rnse/kiwi_writer.py),
[`kiwi_geo.py`](../../src/osm2rnse/kiwi_geo.py). Units, grid and DSA: [common primitives](README.md#common-primitives).

## File layout

| Sector | Content |
|---|---|
| 0 | Data volume header |
| 1 | Management records: 34 × `(u32 DSA, u16 size/32, char name[12])` |
| 2 | Metadata table (charset, 8 UI language codes) |
| 3.. | Parcel distribution header (PDMDH) with block tables |
| then | Parcels, 32-byte aligned |
| then | Parcel management tables, sector aligned |

Used management records: `0` PDMDH, `1` `REGION.KWI`, `2` `INDEXDAT.KWI`, `6` [`VOICEDAT.KWI`](VOICEDAT_KWI.md), `18` [Highway Mode facility database](HIGHWAY_AND_SIGNPOSTS.md), `27` [RDS-TMC database](TMC.md) (when TMC locations are present), `29` metadata, `30` `PCT2MNG.KWI`.
The rest are `FFFFFFFF, 0`.

### Volume header (selected fields)

| Offset | Content |
|---|---|
| `0x000` | Media ID (PID + 4 bytes) |
| `0x00C` | Format string `AFEU:2.45,AGEU:2.45` (**verified**: checked on load) |
| `0x040`, `0x080` | Data and system media IDs, each followed by a vendor string |
| `0x0A0`, `0x0E0` | Format version and data version text (`DATA VERSION NN/NN/NN/NN`, content-hashed from the map body so the unit re-snaps saved NVRAM destinations after a map update) |
| `0x120` | Disc title |
| `0x1C8`, `0x1D0` | Bounding box south-west and north-east (PID) |
| `0x1D8` | `u16 32` logical sector, `u16 2048` sector size, `u16 0` |

## Parcel lookup

```text
PDMDH -> level record (LMR) -> block set record -> block table -> parcel table -> parcel
```

- PDMDH header (30 bytes): `u16 words, 3 × u16 0`, four geonums (max lat, min lat, min lon, max lon),
  then `u16` LMR words, block-set record words, `3`, level count `7`, block-set count `532`.
- LMR (170 bytes): `u16 level<<10|…`, `u16`, `u32 scales[5]`, `u8 dims[12]` (block sets, blocks, parcels as
  count-1, lat before lon), `u16` offset of its block-set records, `u16`, draw-order tables from byte 40.
  **Verified:** without the draw-order tables only roads are drawn.
- Block-set record (10 bytes): `u16 (level<<10)|index`, `u32` block table word offset, `u32` table words.
- Block table: `(u32 DSA, u16 size/32)` per block, pointing at a parcel table.
- Parcel table: `u16 0, u16 0xFFFF`, then `N` × `(u32 DSA, u16 size/32)`, row-major from south-west, where
  `N = parcels_per_block` from the level's LMR (`4096` for L0–L6, `256` for L8, `16` for L10, `1` for L12).
- **Verified routing-level invariant (`REGION R -> ALLDATA R + 2`):** When building a route's parcel-coverage table,
  the firmware maps every route link at `REGION.KWI` level `R` (`2, 4, 6, 8`) to an `ALLDATA.KWI` parcel at level
  `R + 2` (`4, 6, 8, 10`). Every `L0` parcel `(gx0, gy0)` must therefore be covered by an ancestor parcel
  `(gx0 >> L, gy0 >> L)` through `L10` (and `L12` for full overview zoom); omitting `L10` causes every `REGION L8`
  route link to miss its parcel lookup and drops active guidance and the blue route line at the next `L4` boundary.

## Parcel

### Header (124 bytes)

| Offset | Type | Field |
|---|---|---|
| 0 | u16 | Header words (62) |
| 2 | PID | South-west corner |
| 10 | u16 | `(py << 8) \| px` within the block |
| 12 | u16 | `0xE000` (single, non-integrated parcel) |
| 14 | u32 | Per-level constant |
| 18 | u16 | `0x00FA` |
| 20 | u16 × 2 | Real parcel size, per level (**inferred** meaning) |
| 24 | u16 × 2 | 0 |
| 28 | u32, u16 | [Route guidance (RG) signpost frame](HIGHWAY_AND_SIGNPOSTS.md) `(DSA, sz32)` on L0 (`FFFFFFFF, 0` if none) |
| 34 | u16 | Region count (`1+` on L0–L8 where `nrsize_words > 0`; `0` on L10/L12) |
| 36 | u32 × nreg | `max(level,2) << 26 \| region index`, see [REGION.KWI](REGION_KWI.md) (omitted when `nreg = 0`) |
| 36 + 4·nreg | 6 × (u32, u16) | Frame table: word offset from parcel start, size in words (`FFFFFFFF, 0` for omitted frames, e.g. frame 0 on L10/L12) |
| 72 + 4·nreg | 8 × (u32, u16) | Neighbour parcels (clockwise from north), `FFFFFFFF, 0` where absent |

Frames 0..2 are road, background and name data; frame 3 is the TMC location-to-link table (emitted across L0, L2, L4,
and L6 by `tmc_writer.py`, documented in [TMC.md](TMC.md)); frame 4 (`EXT[1]`, magic `0xAF540100`) links L0 motorway
MultiLinks to `mhr[18]` for [Highway Mode splitscreen](HIGHWAY_AND_SIGNPOSTS.md); frame 5 is unused. A parcel is kept below 115,000 bytes
(dense parcels are thinned: labels first, then minor roads).

## Road frame

Header (100 bytes): `u16 0x32`, `u16 0xFFFF`, `u8 16` display classes, `u8 7` additional slots,
`u16 max(level,2) << 10`, then 16 × `(u16 word offset, u16 count)` and 7 × `(u16 offset, u16 words)`.
Each class list starts with `u16 0xF000` (display flags), followed by its MultiLinks.
Offsets count from the start of the road frame.

### Road classes (verified styles)

| Display class | rtype | OSM `highway` | Look |
|---|---|---|---|
| 12 | 0 | motorway | thick red |
| 10 | 1, 2 | trunk, primary | thick red |
| 9 | 3 | secondary | yellow |
| 8 | 4 | tertiary | yellow |
| 7 | 6, 7 | residential, unclassified, living street, pedestrian | white |
| 4 | 7 | service (L0 only) | thin white |

### Shape

```text
node  = u16 flags|delta_count(10 bit), u16 x, u16 y
shape = node, deltas (int8 dx, int8 dy)..., node [, deltas..., node]
```

Flags: `0x2000` one-way along the points, `0x4000` against; set on both end nodes.
Tunnel and bridge bits are not written.

### MultiLink, map only (22-byte header)

`u32 (total_words << 16) | 11`, `u16` nodes, `u16` shape words, `u16` table words, `u16 0`, `u16 0`,
`u16 lattr`, `u32 link_id`, `u16 span`; then shape, `conn_info`, table.

`lattr = rtype << 12`, plus `0x08C0` (one link) or `0x0880` (span > 0). With no `link_id` the low bits are 0.
**Verified:** setting bit `0x0040` with a span > 0 crashes the unit.

### MultiLink, routable L0 (28- or 30-byte header)

`u32 ((total_words & 0xFFF) << 16) | 0x3900 | 14`, `u16 nn`, `u16` shape words, `u16` table words, `u16 0`, `u16 0`,
`u16 lattr`, `u32 link_id`, `u16 nn - 2`, `[u16 name_words]`, `u16 1, 2, speed_words`; then shape, `conn_info` (`nn × 8`),
table, continuation trailer (`(nn - 1) × u16`, `0x8000`, `u16 speed_words`, speed entries, `0x0100`, `0x0000`).

`lattr = rtype << 12 | 0x08D0` for rtype ≤ 4, else `| 0x08C0`. Bit `0x0010` lets destination search snap to the road.
Header bits `0x3000` enable parsing of the trailer:
- Per-segment continuation word: bits `6..11` arriving at the first node, bits `0..5` arriving at the last, suppressing
  redundant straight-on prompts when passing minor side streets. Short internal junction connectors use link type `4`.
- **Merging is not a maneuver:** where a ramp ends and only one way leads on, set the continuation for bends up to 60
  degrees, but never into a roundabout. A ramp or junction connector that slides into a through road (bend up to 30
  degrees) also gets one, even though the through road continues there itself; an ordinary side street does not.
- **Text of a maneuver box (verified in the emulator):** if the outgoing link is a ramp of road type 0 to 2, a
  roundabout or a junction connector, the unit shows the name of the first link further along the route that is none of
  these, and ignores the ramp's own name. An exit and the fork behind it would therefore read the same. `osm2rnse` cuts
  the ramp between them into three links; the middle one carries the exit's text and has the road type and link type
  of the road the ramp leads to, so the search ends there. The outer two stay ramps, because the links at the exit and
  at the fork decide the kind of maneuver.
- Speed-limit table (`speed_words` words after `0x8000`, also stored in the last header word): `u16 count`, per entry
  `u16 link_count, u8 n_along, u8 n_against` (low 6 bits each), followed by `(n_along + n_against) × (u8 condition, u8 kmh)`
  and trailing `u8 1, u8 n_conditions, u16 condition_words`. Condition `0` is unconditional; `kmh = 0xFF` means unlimited
  (renders the blue advisory `130` sign on motorways/trunks), numeric values up to `160` render red-bordered signs when
  the country is enabled in `/SPW.CFG`.

### conn_info (8 bytes per node)

| Node | u32 key | u16 flags |
|---|---|---|
| first | `41 FF FF FF` | `0x4020 \| link_type` |
| middle | `01 FF FF FF` | `0x8020 \| link_type` |
| last | `81 FF FF FF` | `0x0020 \| link_type` |

Then `u16` word offset of the node's table entry. The low 25 bits of the key name the next road section;
all ones = none. **Verified:** a non-existent ID makes intersection search loop forever. Flag `0x0020` marks
the link end used for distance calculation. Link types: 0 roundabout, 1 single, 2 dual carriageway, 3 collector
lane that starts and ends at a motorway or another collector lane, 4 junction connector, 5 ramp.

The table holds, per node, the word offset of its shape; the first is followed by `0x0240`, each middle one by
the number of the link (within the span) starting there.

### Link ID table (additional slot 6, L0 routable)

36-byte header (`u32 0, 0, 0, 0xAF542305`, then `u16 6, 6, 1, 4, 10, 3n, 0x0401, 0, n, 3`), followed by
`n` sorted ranges `(u32 first_link_id, u16 count - 1)`.

## Background frame

`u16 0x41`, then 32 slots `(u16 word offset, u16 words)`. A slot holds `u16 1` (types), `u16 3`,
`u16 (shape_class << 14) | count` (class 1 line, 2 polygon), then the records:

`u16 words`, `u16 (scale_mask << 11) | n`, `u16 code`, `u16 log2(multiplier)`, `u16 x`, `u16 y`, `n × (int8, int8)`.

| Code | Slot | Feature |
|---|---|---|
| `0x0140` | 0 | residential area (beige) |
| `0x0141` | 0 | forest, park (green) |
| `0x0123` | 1 area, 3 line | water |
| `0x0142` | 6 | industrial, commercial |
| `0x0242` | 7 line | railway (dashed) |
| `0x0131` | 16 | country polygon; trailing `u16 country_code * 1000` |

Polygons are closed, counter-clockwise rings. Country codes: see [address search](ADDRESS_AND_INTERSECTION_IDX.md#countries-and-zones).

## Name frame

`u16 0x21`, then 16 lists `(u16 word offset, u16 count)`. Every record is
`u16 words, u16 (mask<<11)|(type<<8)|0x20, u16 attr, u16 0, u16 x, u16 y, …, u16 text_words, text`
(Latin-1, zero padded to even length). The writer uses mask `0x1E`.

| List | Type | Use | attr | Extra field before the length |
|---|---|---|---|---|
| 3 | 5 | street name | `0x0216` | `u16 0x1600 \| bearing` |
| 4 | 1 | road shield | `0x01FE` | none, text `<code>\t<ref>`, see [shields](VERPARA_AND_SHIELDS.md) |
| 5 | 6 | place name | `0x0104` city/town, `0x0106` other | `u16 0x8000` |

`bearing` is the text direction in compass degrees folded into `0..179`: `round((90 - angle_ccw_from_east) % 180)`.
The angle is measured in metric space, not raw parcel units. **Verified:** the same record renders correctly in
2D and 3D birdview.
