# POI search indexes

[Format index](README.md) · Writer: [`poi_writer.py`](../../src/osm2rnse/poi_writer.py).
Shared blocks (`DFSR`, paths, titles, linked records, `INDEXDAT`): [address search](ADDRESS_AND_INTERSECTION_IDX.md).

| File | Purpose |
|---|---|
| `IDX/ARGSR001.IDX` | Category menu |
| `IDX/ARSSR001.IDX` | Nearby search (spatial mesh) |
| `IDX/POIDTnnn.IDX` | POI data records |
| `IDX/POISRnnn.IDX` | Search by name, city and category, per zone |
| `IDX/ZNPOISRC.IDX` | Zone → `POISRnnn.IDX` (falls back to `SADSRnnn.IDX` for a zone without POIs) |

## Categories

`CTGY` is a `u16`. Main groups span `code..code+0x0FFF`, leaves `code..code+0x007F`.
The top nibble is the main group.

| Main | Leaf codes |
|---|---|
| `0x1000` Restaurant | `0x1080` restaurant |
| `0x2000` Hotel | `0x2080` hotel |
| `0x3000` Car | `0x3100` car park, `0x3200` petrol station |
| `0x4000` Travel | `0x4200` railway station |
| `0x7000` Community | `0x7200` hospital, `0x7480` supermarket, `0x7500` pharmacy |

## ARGSR001.IDX (category tree)

`DFSR` / `SRAG`. A list is `u16 0`, `u32 first`, `u32 last`, `u32 count`, then records with
`u16 prev_words, u16 next_words`:

`u8 BF 00` (group) or `B8 01` (leaf), `[10, u32 child list]`, `"SDME"`, `u16 code`, `u16 last code`,
names in 8 slots, and for leaves a parameter string `%50%<radius>%<icon>` in 8 slots.

A text block is `u16 bytes`, `8 × u16` word offsets, then `u16 len` + Latin-1 strings.

## ARSSR001.IDX (nearby search)

Two parts: `DFSM` / `SRME` (mesh directory) and `DFSR` / `SRAR` (category groups and hits).

### Morton mesh code

```text
a = lat_units >> 8                    lat_units, lon_units in 1/28800 degree
b = (lon_units + 910800) >> 8         origin: -31.625 degrees
code = interleave(a in even bits, b in odd bits), 13 bits each
```

The bottom `2 × level` bits are cleared. A mesh starts at level 5 (8192 units, about 0.284°) and is split down to
level 2 while it holds more than 3500 POIs.

| Table | Entry |
|---|---|
| Key | `u32 0`, `u32 meshes`, `u16 n`, then per top byte: `u8 code>>24`, `u8 0x21`, `u32 offset`, `u32 words` |
| Mesh (10 bytes) | `u32 code`, `u8 level`, `u8 0x41`, `u32` group offset |
| Group | `u16 n`, then per main group: `u16 first CTGY`, `u16 last CTGY`, `u32` hit offset, `u32` count |
| Hit (14 bytes) | `u16 CTGY`, NORMP6, `u16 POIG`, `u32` offset into the `POIDT` data |

`POIG` is the 1-based position of the `POIDT` file among the `PINR` entries of `INDEXDAT.KWI`.
**Verified:** with a wrong value the list appears, but selecting an entry does nothing.

## POIDTnnn.IDX (data records)

`PINR, u32 1, u32 0x28, u32 8`, then `DPOI` header, field description and records (linked, `u16` lengths),
sorted by `ARCD`, latitude, longitude.

| Size | Field |
|---|---|
| 4 | `ARCD` (city, see `FMCDT001.IDX`) |
| 6 | NORMP6 position |
| 1 + n | Name length, Latin-1 name (≤ 60) |
| 1 | `0x2D` |
| 1 | Flags: `4` address, `1` phone |
| 1 + 1 | `0`, side of road |
| 4 | `LKID`: routing link for guidance |
| 1 + 2 | `0x01`, `CTGY` |
| var | Phone (if flagged) |
| 1 + n | Address (if flagged) |

### BCD phone number

Nibbles: digit count, then digits; `+` is `0xD`; pad with `0xF` to a full byte; at most 15 digits.
`+49 1` → nibbles `4 D 4 9 1 F` → bytes `4D 49 1F`.

## POISRnnn.IDX (name, city, category search)

Four linked `DFSR` blocks:

| Level | Sections | Content |
|---|---|---|
| L1 | `SRMX`, `SRHA` → L2, `SRHG` → L3 | all names, cities, categories of the zone |
| L2 | `SRMX`, `SRHG` → L4 | POIs within one city |
| L3 | `SRMX`, `SRHA` → L4 | POIs of one category |
| L4 | `SRMX` | one city and one category |

**Name record** (after the linked header): `u8 0x01`, `u32 ARCD`, `80 7D 01 00` (key is the display name) or
`00 7D 03 00` (name follows), `u16 CTGY`, NORMP6, `u8 0x30`, `u32` POIDT offset, `u32 1`, `u8 len` + key,
`[u8 len + name]`.

**City record:** `"ARCD"`, `u32 ARCD`, `u8 80/00`, `u8 len` + key, `27 00` / `37 00`, pointer kinds
(`41` one pointer, `44 12` two), `u32` offsets, `[name]`, NORMP6.

**Category tree (`SRHG`):** lists as in `ARGSR`, records `00 "CTGY"`, `u16 code`, `u16 last`, `00`,
name block, `0F`, pointer kinds, `u32` offsets, `u32` sizes.

Name sections use the same prefix trie as address search.

**Partial:** category constants, kind bytes and the `%50%…` parameters are taken from reference media.
Postcode sections of the original indexes are not written and were not needed.
