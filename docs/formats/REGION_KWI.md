# REGION.KWI (routing graph)

[Format index](README.md) · Writer: [`region_writer.py`](../../src/osm2rnse/region_writer.py).
Map roads referencing these links: [ALLDATA.KWI](ALLDATA_KWI.md).

## Levels

The base graph is **L2** (regions of the finest links). Above it, **L4, L6, L8** merge chains of major roads
into longer links. A search starts in L2, climbs to the upper levels near the start and only descends at the
destination, so (**verified**):

- every node in a region needs a directed path up to L4 and back inside the same region (accounting for one-way roads); tertiary roads therefore belong in L4 as well,
- each upper level must be strongly connected, and the top level (L8) should stay a single region whenever possible (up to 6,900 links with no neighbours) to avoid cross-region long-distance detours,
- rounded coordinates of connected endpoints in slots 7/9 must differ on both axes (zero-length or axis-parallel links on upper levels can trigger a firmware loop near cell boundaries),
- map parcels must exist on every routing level used and draw the routed major roads (including federal roads at L6/L8).

## File layout

```text
header (160 bytes) | region table (24 bytes each) | pad | region blocks (2048-byte aligned)
```

### Header

| Offset | Type | Field |
|---|---|---|
| `0x00` | u16 | `0x0041` |
| `0x04` | u32 | Total region entries |
| `0x08` | u32 | `5` (DSA of the region table = byte 160) |
| `0x0C` | u16 | Table size in 32-byte units |
| `0x2C` | u16, u8, u8, u16 | `3, 5, 0, 8` |
| `0x32` | 5 × 16 | Level descriptors in order `-32, 8, 6, 4, 2`: `u16 level<<10\|flags, u16 count, u16 12, 3, 3, 9, 1, 2` |

### Region entry (24 bytes)

| Offset | Type | Field |
|---|---|---|
| 0 | 4 × s24 | max lat, min lat, min lon, max lon (1/28800°) |
| 12 | u16 | Parent region index (`0xFFFF` on L8) |
| 14 | u32 | `first_child << 16 \| child_count`; `0xFFFF0000` if none |
| 18 | u32 | Block DSA |
| 22 | u16 | Block size in 32-byte units |

The table starts with one fixed placeholder for level `-32`, then L8, L6, L4, L2. A level without roads keeps
one entry with DSA `FFFFFFFF`.

## Region block

`u16 0x37` (header words), `u16 region_index`, bytes `03 00 00 00`, 15 × `(u32 word offset, u16 words)`,
12 zero bytes. Absent slots are `FFFFFFFF, 0`.

| Slot | Content |
|---|---|
| 0 | Nodes |
| 1 | Node links (adjacency) |
| 2 | Link attributes |
| 3, 4 | Links to the same node on upper levels |
| 7 | Node coordinates |
| 9 | Link shapes |

### Slot 0: nodes

Header `9 × u16`: `9, nodes, sum_degree, 1, nodes, boundary_nodes, sum_degree, 0, level - 2`.
Then 6 bytes per node: `u32`, `u8 0`, `u8 0`.

| Bits | Field |
|---|---|
| 27..29 | Number of upper levels containing this node |
| 25 | Boundary node (shared with another region) |
| 21..24 | degree - 1 (max 16) |
| 0..20 | Word offset of the node's entries in slot 1 |

**Verified:** boundary nodes must come first (indices `0..boundary-1`).

### Slot 1: node links

Per node, one entry per incident link, then for nodes with upper levels one `u16`: index of its first
slot 3 record (**verified:** without it the search never leaves L2).

| Size | Field |
|---|---|
| u16 | Neighbour node index |
| u16 | Slot 2 record index |
| u16 | `0x2000` if this node is the link's end, `<< 9` continuation position (15 = none), bits 0..8 compass bearing |
| u16 | Only for boundary nodes: region of the neighbour |

Links are ordered by upper class (highest first), then link ID, identically on every level.

### Slot 2: link attributes

Header `u16 3, u16 0, u16 count`, then 18 bytes per link, **sorted by link ID** (binary search).

| Offset | Field |
|---|---|
| 0 | `u32` link ID |
| 4 | `u16` span: further lower-level link IDs covered |
| 6 | `u16` upper class `<< 13 \| 0x0800` |
| 8 | `u16` bits 14-15 direction (3 both, 2 along, 1 against), `0x1800`, bits 7..9 lanes (**inferred**), bits 4..6 link type, bits 0..3 road type |
| 10 | `u16` `(exp << 12) \| m`: length is `m * 4^exp` metres |
| 12 | `u16` start node |
| 14 | `u16` `0x4000 \| speed_code << 4` (**inferred**) |
| 16 | `u16` link type `<< 11 \| rural_percent << 4` |

Link types: 0 roundabout, 1 single, 2 dual carriageway, 3 collector lane, 4 junction connector, 5 ramp.
The labelled middle link of an exit ramp (see `ALLDATA_KWI.md`) stays type 5 with the ramp's road type here; only its
Level 0 MultiLink differs.

#### Speed limits, one-way, roundabouts

One-way is the direction field, a roundabout is link type 0. **Verified:** travel time depends only on road type
and rural share, `t = L * (p / v_rural + (1 - p) / v_urban)`:

| Road type | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|---|---|
| urban km/h | 108.5 | 92 | 40 | 35 | 30 | 25 | 20 | 15 |
| rural km/h | 108.5 | 92 | 75 | 67 | 57.5 | 49 | 40 | 30 |

`osm2rnse` picks `p` so the effective speed is 0.75 × the OSM `maxspeed`, clamped to the type's range.

### Slots 3 and 4: parent and child links between levels

Slot 3: `u16 count, u16 0`, then `3 × u16` per (node, upper level), lowest level first:
`((upper_degree - 1) << 12) | last_flag(0x0800) | 0x0400`, upper node index, word offset into slot 4.
Slot 4: nibbles naming the node's link positions that continue upward (`i` in position `i`, `0xF` = empty),
one `u16` per 4 links.

### Slot 7: node coordinates

`u16 9`, `s24` cell height, `s24` cell width, `u16 0x0D0C, 9, cell_words, 9 + cell_words, node_words`,
then the cell table (`s24 lat, s24 lon` per cell), then `u32` per node:
`cell(8 bit) << 24 | x(12 bit) << 12 | y(12 bit)`, `x`/`y` in 1/4096 of a cell.

| Level | L2 | L4 | L6 | L8 |
|---|---|---|---|---|
| Cell (lat × lon, 1/28800°) | 2400×3600 | 9600×14400 | 38400×57600 | 153600×230400 |

A block holds at most 256 cells. **Verified:** a point exactly on an L2 cell border, or a shape step with
`dx == 0` or `dy == 0`, can make route clipping fail, so the writer nudges by one unit.

### Slot 9: link shapes (route line geometry)

16 zero bytes, `u16 7, 7, 0, 7, 0, 7, section_words`, then the section: `u16 count`, `count × u16` offsets
(one per slot 2 record, `0x7FFF` = straight line), then records `u16 (k << 12) | n` and `n × (int8 dx, int8 dy)`,
scaled by `2^k`. Offsets count words from the start of the section header.

## Overview route line

The line drawn on zoomed-out maps does not come from slot 9 alone: map MultiLinks on L2..L8 carry the routing
`link_id` and `span`, see [ALLDATA.KWI](ALLDATA_KWI.md#multilink-map-only-22-byte-header). Without them the
unit draws a straight line. A parcel names only one region, so roads of a second region in it carry no IDs.

## Writer limits and open points

- Per region: ≤ 7500 nodes, 4500 links, 200 cells, 28,000 shape words (safety margins below field widths).
- Link IDs of one upper link are consecutive: the writer numbers chains before building blocks.
- **Partial:** routing across real national borders and L6/L8 over several large regions are untested.
  Constants such as `0x0D0C` are copied from reference media.
