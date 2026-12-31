# Address and intersection search

[Format index](README.md) · Writers: [`index_writer.py`](../../src/osm2rnse/index_writer.py),
[`countries.py`](../../src/osm2rnse/countries.py), `build_poi_indexdat_kwi` in
[`poi_writer.py`](../../src/osm2rnse/poi_writer.py). POI files: [POI search](POI_IDX.md).

Offsets count 16-bit words unless noted. All values are big-endian.

## File chain

```text
INDEXDAT.KWI
  -> IDX/ZONESEL.IDX     country list
  -> IDX/ZNSADSRC.IDX    zone -> SADSRnnn.IDX    (city, street, house number)
  -> IDX/ZNITSSRC.IDX    zone -> ITSSRnnn.IDX    (intersections) -> ITSDTnnn.IDX points
  -> IDX/FMCDT001.IDX    city name dictionary (all countries)
```

`nnn` is the zone number.

## Shared blocks

| Block | Layout |
|---|---|
| Path | `u16 words`, ASCII path with `\`, zero padded |
| Title | `u16 10+w`, `8 × u16 9`, `u16 w`, ASCII |
| Field description | `DCTF` or `DCSF` + `REAL`, `u32 0`, `u32 count`, then 16 bytes per field: 4-char name, 6-char type, `u16 count`, `u32 0` |
| Linked record | `u8 words_of_previous`, `u8 own_words` (0 at the ends), body, pad to even |

Each file describes its own record fields, so the descriptions are the best starting point for new record types.

## INDEXDAT.KWI

Starts `DCTR OSM2RNSE`, zero padded to `0x38`, then `u32`: `FFFFFFFF, 0x1E, area_chain_offset,
n_sources, 50, first_source_offset, n_data_files, 50, first_data_offset`, a title, then 100-byte records:

`tag, "FNME", u32 0, u32 FFFFFFFF, "NORM" or u32 0, 4 × (s24, 00) bbox, u32 header_offset, u32 0x27,
title, u32 0, path`

| Tag | Target | Tag | Target |
|---|---|---|---|
| `DSRC FSLZ` | `ZONESEL.IDX` | `DSRC FARG` | `ARGSR001.IDX` |
| `DSRC FSAD` | `ZNSADSRC.IDX` | `DFSM FMES` | `ARSSR001.IDX` |
| `DSRC FITS` | `ZNITSSRC.IDX` | `PINR PKIT` | `ITSDTnnn.IDX` |
| `DSRC FPOI` | `ZNPOISRC.IDX` | `PINR PKNR` | `POIDTnnn.IDX` |

The **1-based position among the PINR entries** is the `POIG` value that indexes use to name their data file.
After the records, an area chain (`DFDA -> DFCF -> DFC1 -> DFM2`) points to `FMCDT001.IDX`.

## Countries and zones

`SZCD` (zone) only numbers the files on this disc and is free to choose. The **country code** must match what
the unit expects, both in `ZONESEL.IDX` and in the map's country polygon.

| ISO | Zone | Code | Plate | Code status |
|---|---|---|---|---|
| DE | 1 | 3 | D | **Verified** (reference media) |
| LI | 2 | 11 | FL | **Verified** (reference media) |
| AT | 3 | 8 | A | **Verified** (reference media) |
| CH | 4 | 7 | CH | **Verified** (reference media) |
| FR | 5 | 2 | F | **Inferred** (position in the unit's country list) |
| NL | 6 | 5 | NL | **Inferred** |
| BE | 7 | 4 | B | **Inferred** |
| LU | 8 | 6 | L | **Inferred** |

Each country has 8 name slots: English, German, French, Spanish, Italian, Dutch, Danish, Portuguese.

## ZONESEL.IDX

`DFSR` with one `SRSZ` section. Records: linked header, `u32 SZCD`, `u32 country code`, name block, plate block.
A name block is `u8 total`, `8 × u8` word offsets, then `u8 len` + Latin-1 strings (even padded).

## ZN*SRC.IDX

`DFSA` / `SRZN`. Data at byte `0x148`: `u32 count`, then per zone `u32 SZCD`, 6 zero bytes, `char path[16]`.
**Verified:** every zone of `ZONESEL.IDX` must also appear in `ZNPOISRC.IDX`, or "city / postcode" will not open.

## FMCDT001.IDX (area code dictionary)

`DFM2` + `SRBT`. Name records: linked header, `u8 len`, Latin-1 name, even padded.
A city reference is `ARCD = 0x1E000000 | word offset of its name`. A two-level key table (up to `0x1999`
keys per leaf) maps `ARCD` to the record.

## SADSRnnn.IDX

Chained `DFSR` blocks: `[SRMX all streets, SRHA cities]`, `SRMX` streets per city, `SRT1` address ranges.

**Block framing:** `DFSR, u32 n_sections, u32 stride_words, u32 8`, section headers, data. A section header names
its tag, description, key tree (trie), records, the next block, and a title, each as word offset plus path.

| Record | Body after the linked header |
|---|---|
| Street (`SRMX`) | `u8 FGFZ` (`80` = key is display name), `3B STFG` (`3F0000` / `BF0000`), `u32 STID`, `u8 0x51`, `u32` offset into `SRT1`, `u32` record count, `u8 len` + key, `[u8 len + name]` |
| City (`SRHA`) | `"ARCD"`, `u32 ARCD`, `u8 FGFZ`, `u8 len` + key, `27 00` / `37 00`, `u8 0x41`, `u32` city-street trie offset, `[name]`, NORMP6 |

Search keys are ASCII: accents removed, `ß` → `SS`. A trie is flat up to 40 entries
(`u32 first, u32 count, u32 count, u16 0`), above that one level by first letter.

### SRT1 house number records

`u8 prev_words, u8 next_words, u8 FGSA, u8 0x01, u32 ARCD, NORMP6, u32 LKID, …`

| Size | When | Tail after `LKID` |
|---|---|---|
| 20 | no numbers | `u8 STFG=0`, `u8` pad |
| 28 | range | `u8 STFG=04`, `u32 lo`, `u32 hi`, pad |
| 32 / 34 | range + 4 / 5 digit postcode | `u8 STFG=05`, `u8 len`, digits, `u32 lo`, `u32 hi`, pad if odd |

**Verified:** `LKID` (a routing link ID on L0) must not be 0; the point is snapped onto that link. A street may have
more than 255 ranges (301 tested in the emulator).

#### FGSA: parity and side of the street

| Bit | Meaning |
|---|---|
| `80` | First record of the street in this city |
| `01` | Odd numbers on the right |
| `02` | Even numbers on the right |
| `04` | Odd numbers on the left |
| `08` | Even numbers on the left |

- Right and left are seen **along the points of the link as `ALLDATA.KWI` stores them**. If the writer turns a link
  around, the sides swap. A one-way street or the direction of travel does not matter: the unit works out the side as
  the driver sees it.
- The parity bits also decide which digits the unit offers, so every range needs at least one of them. The writer
  gives odd and even numbers separate ranges, and starts a new range where the side changes.
- Side of a house: sign of the cross product of the closest segment and the vector from its start to the house
  (positive = left). Within 1 m of the line, or ahead of the end of a cul-de-sac, the side is not known: the writer
  then sets **both** bits of the parity (`05` or `0A`).
- 20-byte records have no side (`80` / `00`).

**Verified in the emulator** with a synthetic map, one house on each side and arrivals from both ends:

| Destination | Phrases of [`VOICEDAT.KWI`](VOICEDAT_KWI.md) before arrival |
|---|---|
| House on the driver's right | `1C2084` "you will reach your destination" + `1C20A9` "It is on the right." |
| House on the driver's left | `1C2084` + `1C20AA` "It is on the left." |
| Both bits set | `1C2084` only |
| Street without a number | `1C2084` only |

At the destination itself follows `1C20AB` "You have reached your destination". **Not yet tested in a car.**

### Which cities list a street

A street is listed in the nearest place (`FINTHEN`) and in the city that this place is a part of (`MAINZ`), with the
same address ranges. The first rule that gives an answer decides:

1. `addr:city` of most addresses of this street near that place, if it names another place on the map. A name with an
   addition counts for the city it starts with (`Mainz-Finthen`, `Paris 10e Arrondissement`).
2. The area of a city or town around the point: `boundary=administrative` with `admin_level` 4 to 8, or
   `place=city` / `town`, that has the name of the city and contains its centre. The smallest one counts, up to
   2000 km², because provinces often share the name of their capital.
3. `addr:city` of most addresses near that place. If they name the place itself, it is independent.
4. Distance: a suburb belongs to a city within 12 km or a town within 5 km, any other place to a town or city within
   3.5 km. Not used for a city whose area is known.

## ITSSRnnn.IDX and ITSDTnnn.IDX (intersections)

| Part | Layout |
|---|---|
| `SRBT` `INTERSECTION` keys | `u32 count`, then `u32 STID, u8 0x20, u32 record offset, u8 0`; above `0x1999` keys, a root page (`0x10` = subpage) |
| Street record (14 bytes) | `u8 0x70/0x07` nibbles (previous/next), `u32 STID`, `u32` cross-street trie offset, `u8 1`, `u32 ARCD` |
| `SRAL` `CROSS STREET` record | linked header, `u8 STFG` (`33` / `3B` with name), `u8 FGFZ`, `u8 len` + key, `[name]`, `u32 POIO` (offset into `ITSDT`), `u16 POIC` |
| `ITSDT` (`PINR` + `DPOI`) row, 10 bytes | `u8 prev=5`, `u8 next=5`, NORMP6, `00 00` |

- `STID` must be the same street number as in `SADSR`, unique within the zone.
- **Verified:** `POIC` must be `1`; a street pair meeting several times appears as repeated records.
- Points closer than 40 m are merged into one intersection.
