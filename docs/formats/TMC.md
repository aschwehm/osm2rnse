# TMC database: texts and places for RDS-TMC messages

[Format index](README.md) · Container: [ALLDATA.KWI](ALLDATA_KWI.md) ·
Writer: [`tmc_writer.py`](../../src/osm2rnse/tmc_writer.py) · Decoder: [`test_tmc.py`](../../tests/test_tmc.py)

RDS-TMC sends traffic messages as numbers: an event code, a location code, a direction and an extent
(Alert-C, ISO 14819-1). The map medium holds the tables that turn these numbers into roads, places and texts.
The tables form one block inside `ALLDATA.KWI`. Without it the unit starts normally, but logs two read errors for the
RDS data record and cannot show any message.

All integers are big-endian, "word" means 2 bytes, text is Latin-1. The marks **Verified**, **Inferred** and **Partial**
are explained in the [format index](README.md#how-much-to-trust-a-field).

## What works, and what it needs

| Part | State |
|---|---|
| The unit loads the block and registers each country and table | **Verified** (emulator) |
| A received message appears in the *Info* list with road sign, direction, warning sign and text | **Verified** (emulator, message groups placed in the memory of the unit) |
| Detail page with the affected section between two junctions | **Verified** for locations with a neighbour code |
| Reception of real broadcasts | **Not tested**: needs a car with FM reception and a station that sends TMC |
| *Show message on map* & map overlay | **Implemented (`v0.1.2`)**: parcel [Frame 3](#link-table-of-the-map-frame-3) emitted across L0, L2, L4, L6; live car FM test pending |
| Detours around a jam | **Implemented (`v0.1.2`)**: directional stretches traced onto L0–L6 links in Frame 3; live car FM test pending |

Two limits come from the data, not from the format:

- **OpenStreetMap knows only part of the location codes.** Rhineland-Palatinate has about 870 distinct codes in OSM, the
  complete German table has more than 40,000. A message for a code that is not in the block cannot be shown.
- **A complete table needs a location code list** (LCL). In Germany the BASt provides it and has asked not to
  redistribute it, so `osm2rnse` ships none. It reads the copy of the user, see [below](#location-code-lists).

The medium cannot provide live traffic data. It always comes from the radio tuner of the car.

## Management record

Record 27 of the management table in [`ALLDATA.KWI`](ALLDATA_KWI.md) (18 bytes per record, table at byte 2048):

| Size | Type | Field |
|---|---|---|
| 4 | u32 | Disc address of the block (sector number << 8) |
| 2 | u16 | Size of the **window** in 32-byte units |
| 12 | | 0 |

The window is what the unit loads at once: header, country table and the index of location blocks. Everything behind it
is read by offset. The unit computes the window length as a signed 16-bit number, so it must stay below 32,768 bytes.
`osm2rnse` always uses 8,192. An unused record is `FFFFFFFF`, 0.

Record 26 belongs to traffic icons and stays unused. **Verified:** without it messages, signs and the display on the map
still work.

## Block

| Offset | Size | Type | Field |
|---|---|---|---|
| `0x00` | 12 | | Media ID, 0 |
| `0x0C` | 4 | u32 | `AF500000`; the unit rejects the block if `value & FFF000FF` differs |
| `0x10` | 2 | u16 | `0x000D`, words of this frame header |
| `0x12` | 3 × 8 | u32, u32 | Offset and size of the frames *locations*, *events* and *texts*, in words from `0x10` |

The frames follow without gaps. After the last one the block is filled to a whole sector.

### Text references

A text reference is a u32 word offset into the text frame, `FFFFFFFF` = no text. Each text is a record of its own:

| Size | Type | Field |
|---|---|---|
| 2 | u16 | Words of the whole record |
| 8 × 2 | u16 | Word offset, from the start of the record, per language: English, German, French, Spanish, Italian, Dutch, Danish, Portuguese. Languages may share one string |

String: `u16` words of text, `u16` 0, then the text, ended by at least one zero byte and filled to a whole word. The
text holds two variants, `metric\imperial`. `osm2rnse` writes the same text for both.

`osm2rnse` has its own German and English wording; the other languages show the English one.

## Locations

The frame starts with a header; its offsets are words from the start of the frame:

| Size | Type | Field |
|---|---|---|
| 2 | u16 | `0x0026`, bytes of this header |
| 4, 4, 4 | u32 | Country table: offset `0x13`, number of countries, words per record (`0x10`) |
| 3 × 8 | u32, u32 | Offset and size in words of the block index, the location records and the details |

### Country

One record of 32 bytes per location table, sorted by the first two bytes. The unit compares them with the received
country code and location table number (LTN).

| Size | Type | Field |
|---|---|---|
| 1 | u8 | RDS country code, e.g. `0D` Germany, `0A` Austria, `04` Switzerland |
| 1 | u8 | Location table number; the *tabcd* of the list |
| 1 | u8 | Country code of the unit, as in the map parcels (3 = Germany) |
| 1 | u8 | RDS extended country code (`E0` Germany) |
| 4 | u32 | First word of this country in the block index |
| 2, 2 | u16 | Number of blocks, 5 |
| 4 | u32 | First word of this country in the location records |
| 2, 2 | u16 | Number of locations, 5 |
| 4, 4 | u32 | First word in the details, number of words |
| 4 | u32 | Text reference: name of the country |

### Block index and records

Locations are sorted by code and split into blocks of 1,000; only the last block may be shorter. Block (10 bytes):
`u16` first code, `u16` last code, `u16` number of locations, `u32` first word among the records of the country.

Location record (10 bytes):

| Size | Type | Field |
|---|---|---|
| 2 | u16 | Location code |
| 1, 1 | u8 | Type and subtype of ISO 14819-3, e.g. 1, 3 = motorway junction |
| 2 | u16 | Bits 12–15: 4 = point, 8 = road or segment, C = area. Bits 0–11: words of the detail record (26) |
| 4 | u32 | First word of the detail record among those of the country |

The unit reads the details of a whole block with one access, so they have to follow each other in the same order.

### Detail record

26 words:

| Word | Type | Field |
|---|---|---|
| 0 | u16 | Points: `8000`, or `4000` in towns (**Inferred**). Others: 0 |
| 1 | u16 | Code of the area, 0 = none |
| 2 | u16 | `CCCC` |
| 3 | text | Name of a point or area; for roads the end in negative direction |
| 5 | text | Second name; for roads the end in positive direction |
| 7 | u16 | Code of the road or segment this location belongs to, 0 = none |
| 8 | u16 | `CCCC` |
| 9 | text | Road number. With a sign: decimal code of the [shield](VERPARA_AND_SHIELDS.md), tab, number (`2133`, tab, `A61`) |
| 11 | text | Street name, or the crossing road |
| 13 | u16 | Code of the next location in negative direction, 0 = none |
| 14 | u16 | Code of the next location in positive direction, 0 = none |
| 15 | text | Exit number |
| 17, 19 | text | Extra text per direction (**Partial**), not written |
| 21, 23 | u32 | Latitude and longitude, `s24` and a zero byte; `FFFFFFFF` = no position |
| 25 | u16 | Class of road: `0101` motorway, `0102` federal road, `0103` other numbered road, `0500` street, `FFFF` area |

The block has no link numbers. Which roads a location covers is stored in the
[map parcels](#link-table-of-the-map-frame-3).

What the *Info* list shows (**Verified**):

- The heading is the road of the point (word 7): its sign and `end → end`. The direction bit of the message decides the
  order of the ends. A road without ends shows only its sign.
- A road number without a sign, such as `L 400`, does not appear in the heading. `osm2rnse` then writes the number as
  name of the road.
- The detail page shows the name of the point. With an extent it follows words 13 and 14 and names both ends of the
  section.

If OSM has no code for the road of a point, `osm2rnse` adds a road under a code from `F800` to `FBFF`. Location codes end
at 63,487 (`F7FF`), so no message can refer to it.

## Events

The header is `u16 001A` and, for each of three parts, `u32` offset and `u32` size in words. Offsets inside a part count
from its start.

### Part 1: events

| Size | Type | Field |
|---|---|---|
| 2 | u16 | `0x0026`, bytes of this header |
| 4, 2, 2 | u32, u16, u16 | Range table: offset `0x13`, 1 record, 5 words each |
| 4, 4, 2 | u32, u32, u16 | Events: offset `0x18`, words, 7 words each |
| 4, 2, 2 | u32, u16, u16 | Category index: offset, 2 records, 4 words each |
| 4, 4, 2 | u32, u32, u16 | Categories: offset, words, 4 words each |

Range record: `u16` 1, `u16` 2047, `u32` 0, `u16` number of events. Event, sorted by code:

| Size | Type | Field |
|---|---|---|
| 2 | u16 | Bits 0–11: event code. Bits 12–13: number of directions (1 or 2). Bit 14: forecast. Bit 15: silent |
| 2 | u16 | Bits 12–15: quantifier type 0–12, F = none. Bits 8–11: duration, 1–4 = `D`, `(D)`, `L`, `(L)` of the event list (dynamic, longer lasting). Bits 6–7: urgency, 1 = urgent, 2 = extremely urgent. Bits 0–5: update class |
| 2 | u16 | 2 |
| 4 | text | Text of the event |
| 2 | u16 | Warning sign: high byte of the icon class, `FFFF` = none |
| 2 | u16 | Icon class, `FFFF` = none |

All of these attributes except the icon class are those of the public Alert-C event list.

Markup in event texts: `Q` stands for the quantifier of the message. A bracket that contains `Q` is dropped when there is
none. `(a/b)` selects between one and several, `(n)` is kept for several only. **Inferred** from reference media; the
emulator check covered events without a quantifier.

The category index has two records, `u16` kind, `u32` first word, `u16` number: kind 0 lists the warning signs, kind 1 the
icon classes. Category: `u16` ID, `u16` ID (kind 0) or `FFFF` (kind 1), text reference. The *Info* list shows the text of
the event.

| Icon class | Meaning | Icon class | Meaning |
|---|---|---|---|
| `0100`–`0109` | Accident, danger, incident, vehicle, … | `0700`, `0701` | Slippery road, temperature |
| `0200` | Road works | `0800` | Wind |
| `0300`, `0301` | Queues, stationary traffic | `0E00`–`0E03` | Closures: road, exit, entry, impassable |
| `0400` | Heavy or slow traffic | `1000` | Wrong-way driver |
| `0500` | Lanes closed | `1100` | Message withdrawn |
| `0600` | Precipitation | `1400`, `1402` | Delay, expected delay |

### Part 2: supplementary information

Header (18 bytes): `u16 0012`; `u32` 9, `u16` 1, `u16` 5; `u32` `0x0E`, `u16` words, `u16` 4. Range record: `u16` 1,
`u16` 253, `u32` 0, `u16` number. Entry: `u16` code, text reference, `u16 FFFF`. `osm2rnse` writes the codes that matter
to drivers; messages that carry such codes were not tested.

### Part 3: quantifiers

Header (18 bytes): `u16 0012`; `u32` 9, `u16` 13, `u16` 4; `u32` `0x3D`, `u16` words, `u16` 3. Then one index record per
type: `u16` ID (`0190` + type for 0–5, `01FA` + type − 6 for 6–12), `u32` offset, `u16` words. Each table: `u16` type,
`u16` number, then entries of `u16` value and text reference. The values follow ISO 14819-1:

| Type | Meaning | Value *q* |
|---|---|---|
| 0 | Small number | *q* up to 28, then 30, 32, 34, 36 |
| 1 | Number | 1–4, 10–100 in tens, 150–1000 in fifties |
| 2 | Visibility | below 10·*q* m |
| 3 | Percentage | 5·*q* % |
| 4 | Speed | 5·*q* km/h |
| 5 | Duration | 5·*q* min up to 10, then *q* − 10 h up to 22, then 6·(*q* − 20) h |
| 6 | Temperature | *q* − 51 °C |
| 7 | Time | 10·(*q* − 1) min after midnight, up to 144 |
| 8, 9 | Weight in t, length in m | *q*/10 up to 100, then 10 + (*q* − 100)/2 |
| 10 | Precipitation | *q* mm |
| 11 | FM frequency | 87.5 + *q*/10 MHz |
| 12 | AM frequency | 144 + 9·*q* kHz up to 15, then 387 + 9·*q* kHz |

Types 0–5 have 5 bits; 32 is stored as value 0.

## Link table of the map (Frame 3)

A map parcel of level 0, 2, 4 or 6 carries it as frame 3 of its [header](ALLDATA_KWI.md#parcel). It ties the location
codes to the roads of this parcel (emitted by `trace_tmc_stretches()` and `build_parcel_frame3()` in `tmc_writer.py`).
The layout is **Verified** across single- and multi-country parcels of all four levels:

| Offset | Size | Type | Field |
|---|---|---|---|
| `0x00` | 12 | | Media ID (`0`) |
| `0x0C` | 4 | u16 × 2 | `0x0031`, `0x0108` |
| `0x10` | 2 | u16 | Words of the header from here: `(18 + 3 × (6 + nc × 66)) / 2` (`0x75` for `nc = 1`, `0xD8` for `nc = 2`) |
| `0x12` | 2 | u16 | Number of country tables `nc` |
| `0x14` | 6 | u16 × 3 | `0x8000`, `0x0021`, `0x0006` |
| `0x1A` | 2 | u16 | Number of sections (`3`) |
| `0x1C` | 4, 2 | u32, u16 | Offset and size of the link list, in words from `0x10` |
| `0x22` | 3 × (6 + `nc` × 66) | | Three sections; section 1 carries active entries, sections 0 and 2 are `FFFFFFFF, 0` |

Each section header holds `u32` offset in words from `0x10` (`FFFFFFFF` = empty), `u16` words, then `nc` country
blocks sorted by `(cc, ltn)`: `u8` RDS country code, `u8` LTN, and 8 × 4 `u16` entry counts (8 groups × 4 kinds).
In section 1, entries follow country by country, group by group, kind by kind, sorted by ascending location code.

| Group | Roads |
|---|---|
| 0, 1 | From the previous location up to this one, in positive (`neg → P`) and negative (`pos → P`) direction |
| 2, 3 | Inside/at the location `P` itself, in positive and negative direction (supports extent-0 point messages) |
| 4–7 | Ramps (optional) |

Entry, 12 to 16 bytes:

| Size | Type | Field |
|---|---|---|
| 2 | u16 | `kind << 12`: `0` = complete inside parcel, `1` = starts outside (`d_before`), `2` = ends outside (`d_after`), `3` = both |
| 2 | u16 | Length of the whole stretch in 10 m units (identical in all parcels and levels) |
| 2, 2 | u16 | Number of link-list records, index of the first |
| 0, 2, 2, 4 | u16 | For kinds 1, 2, 3: `d_before` (`k=1`), `d_after` (`k=2`), or `(d_before, d_after)` (`k=3`) in 10 m units |
| 4 | u32 | Location code |

Link-list record, 12 bytes, a consecutive run of segments in one MultiLink:

| Size | Type | Field |
|---|---|---|
| 2 | u16 | Word offset of the MultiLink in the [road frame](ALLDATA_KWI.md#road-frame) |
| 2 | u16 | Forward: starting segment index `j0`. Backward: `0x8000 \| (j0 + count)` (starting node index in reverse) |
| 2 | u16 | Number of MultiLink segments in the run − 1 (`n1`) |
| 4 | u32 | Lowest L0 link ID in the run |
| 2 | u16 | Total L0 link ID span − 1 (`n2`; equals `n1` on L0, may exceed `n1` on collapsed L2/L4/L6 MultiLinks) |

## Where the data comes from

### OpenStreetMap

| Tag | Use |
|---|---|
| `TMC:cid_<c>:tabcd_<t>:LocationCode` | Code; several are separated by `;` |
| `…:Class` | `Point`, `Segment`, `Road`, `Area`; ferries are ignored |
| `…:PrevLocationCode`, `…:NextLocationCode` | Neighbours in negative and positive direction |
| `table=<c>:<t>` + `lcd=*` | The newer scheme, on relations |

`LCLversion` and `Direction` are not stored: the medium has no field for them, and both directions share one code. The
position of a point is the mean of its tagged nodes. Its road number comes from the road it lies on, its segment from the
segment relation that contains it. `cid` selects the country:

| cid | Country | RDS code | ECC | cid | Country | RDS code | ECC |
|---|---|---|---|---|---|---|---|
| 58 | Germany | D | E0 | 16 | France | F | E1 |
| 4 | Austria | A | E0 | 39 | Netherlands | 8 | E3 |
| 51 | Switzerland | 4 | E1 | 6 | Belgium | 6 | E0 |
| 30 | Liechtenstein | 9 | E2 | 32 | Luxembourg | 7 | E1 |

GeoPackage input only provides the codes on points.

### Location code lists

`read_location_list()` accepts

- the exchange format of ISO 14819-3 as a folder or ZIP: `POINTS.DAT`, `ROADS.DAT`, `SEGMENTS.DAT`, `POFFSETS.DAT`,
  `SOFFSETS.DAT`, `NAMES.DAT`, `ADMINISTRATIVEAREA.DAT`, `OTHERAREAS.DAT`
- a single delimited table (`;`, tab or comma) with a header line. Columns are found by name, for example
  `LOCATIONCODE`, `TYPE`, `ROADNUMBER`, `FIRST_NAME`, `LINEAR_REFERENCE`, `NEGATIVE_OFFSET`, `X_KOORD`.

Coordinates are WGS84 in 1/100,000 degree or in degrees. A list takes precedence over OSM tags with the same code.
The reader is tested with synthetic files in both forms, **not** with a current original list: compare the number of
locations in the build statistics with the size of your list.

## Sources

ISO 14819-1/-3 as described in the public
[TMC pages of the OpenStreetMap wiki](https://wiki.openstreetmap.org/wiki/TMC), the TMC Compendium *Location Database
Exchange Format*, and analysis of how the unit reads the block. All wording is our own; short everyday terms can coincide.
