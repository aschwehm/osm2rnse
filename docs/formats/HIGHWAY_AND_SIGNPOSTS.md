# Highway Mode Splitscreen & Spoken Highway Signposts

[Format index](README.md) · Writers: [`highway_writer.py`](../../src/osm2rnse/highway_writer.py),
[`kiwi_writer.py`](../../src/osm2rnse/kiwi_writer.py), [`voice_writer.py`](../../src/osm2rnse/voice_writer.py).

All integers are big-endian. Offsets named "words" count 16-bit words; `sz32` counts 32-byte logical sectors.

---

## 1. Highway Mode Splitscreen (`ALLDATA.KWI` `mhr[18]` + L0 `frame[4]`)

When driving on a motorway (`DC[12]`) with an active route, the RNS-E 193 switches the left splitscreen
from the standard turn-by-turn maneuver list into **Highway Mode**: three stacked boxes (bottom to top)
showing upcoming exits (with exit number), parking areas (`P`), and service/rest areas (`P` + restaurant /
fuel icons), along with distance (`km`) and estimated time (`2min`, `3min`, `6min`) computed automatically
by the firmware from the active route's travel time along the motorway.

Two structures in `ALLDATA.KWI` drive Highway Mode (**verified** on EU DVD2 and clean-room builds):

### 1.1 Management Record `mhr[18]` (Highway Facility Database)

`ALLDATA.KWI` management table entry `18` (`2048 + 18 * 18`) holds `(u32 dsa, u16 2, 12 × 0x00)` — a
64-byte initial read window covering the 48-byte database header.

#### Header (48 bytes = 24 words)

| Offset | Type | Field |
|---|---|---|
| `0x00` | u16 | Header size in words (`24` = `0x0018`) |
| `0x02` | u16 | `0` |
| `0x04` | u16 | Category table word offset (`24`) |
| `0x06` | u16 | Category table count (`N_cat`) |
| `0x08` | u16 | Count / summary (`min(N_rec, 0xFFFF)`) |
| `0x0A` | u32 | Number of facility records (`N_rec`) |
| `0x0E` | u16 | `0` |
| `0x10` | u16 | Section 1 word offset (`24 + N_cat`) |
| `0x12` | u32 | Section 1 size in words |
| `0x16` | u32 | Section 2 word offset |
| `0x1A` | u32 | Section 2 size in words |
| `0x1E` | 18 B | Unused (`FFFF FFFF 0000 0000 0000 FFFF FFFF 0000 0000`) |

Immediately following the 48-byte header is the `N_cat × u16` POI category code table matching `VERPARA.KWI`
icons (e.g. `0x1080` restaurant, `0x3200` fuel station). Bit `31 - k` of `fac_mask` in Section 2 selects
category `k`.

#### Section 1 (Facility Directory)

Starts with `u32 sec1_size_words`, followed by `N_rec` × **36-byte** records:

| Offset | Type | Field |
|---|---|---|
| `0x00` | 6 B | `0` |
| `0x06` | 3 × u16 | 1-based facility ID (`fid`), repeated three times |
| `0x0C` | 12 B | `0xFF` |
| `0x18` | u32 | Word offset of this facility's detail record(s) in Section 2 |
| `0x1C` | u16 | Number of 86-byte detail records (`1` per facility) |
| `0x1E` | u16 | `0` |
| `0x20` | u32 | `0xFFFFFFFF` |

#### Section 2 (Facility Details + Exit-Number String Pool)

Starts with `u32 tail_off_w, u32 tail_sz_w`, followed by 86-byte detail records, followed by the exit-number
string pool at `tail_off_w * 2`:

| Offset | Type | Field |
|---|---|---|
| `0x00` | u16 | Facility type: `0x0140` exit, `0x0200` parking / rest / service area, `0x0800` interchange |
| `0x02` | u16 | Sequential 1-based detail index |
| `0x04` | u32 | Word offset of exit-number string from the **start of Section 2** (`tail_off_w + offset_in_tail`), or `0xFFFFFFFF` |
| `0x08` | 20 B | `0xFF` |
| `0x20` | u16 | Extra flags (`0x0000`) |
| `0x28` | u32 | `fac_mask`: MSB bit `31 - k` enables header category `k` (e.g. `0x80000000` restaurant, `0x40000000` fuel) |
| `0x2C` | u32 | 1-based `fid` |
| `0x4C` | 8 B | `PID` (`u24 lat, u8 0, u24 lon, u8 0` in `1/28800°`) |
| `0x54` | u16 | `0x0092` |

Each string in Section 2 tail is `u8 0x20, u8 wlen, u8 wlen, u8 0x00` followed by the uppercase Latin-1
text (zero-padded to even length) written twice.

### 1.2 L0 Parcel `frame[4]` (`EXT[1]`, magic `0xAF540100`)

Present only on Level 0 parcels that contain motorway facilities. Referenced by slot `4` of the parcel's
6-entry frame table (`mfde_t[4]`):

- **Header (38 bytes):** 12-byte `MID`, `u32 0xAF540100`, 16 bytes
  `00 0b ff ff 00 00 ff ff ff ff 00 00 00 00 00 00`, `u16 0x000B`, `u16 pairs`, `u16 6` (words/entry).
  - Firmware `0x1c7f93c` shifts `pairs` left by 1 (`shll r0`) and loops `2 * pairs` 12-byte entries; odd entry counts are padded with one 12-byte zero sentinel (byte `+4 == 0 != 2`, skipped cleanly).
- **Entries (`2 * pairs × 12` bytes, sorted by `link_ref & 0x01FFFFFF`):**
  `u32 link_ref, u16 0x0200, u32 fid, u16 idx_extra`
  where `link_ref = (dir << 30) | (dc << 21) | (ml_idx << 9) | node_idx`:
  - `dir = 1` (`0x40000000`) = along MultiLink node order (`oneway == 1`); firmware `0x1d03824..0x1d03830` adds `+1` to the link index, so `node_idx = seg_idx + 1` (e.g. `1` for segment `0`).
  - `dir = 2` (`0x80000000`) = against MultiLink node order (`oneway == -1`); firmware adds `+0`, so `node_idx = seg_idx` (e.g. `0` for segment `0`).
  - `dc = 12` (motorway display class), `ml_idx` = 0-based MultiLink index in `DC[12]`.

---

## 2. Spoken Highway Signposts (`RG` Frame + `VOICEDAT.KWI` DSA Clips)

On motorway exits and interchanges, the RNS-E speaks the motorway number and destination city
(e.g. *"Ausfahrt auf die A 60 Richtung Mainz nehmen"*):
- Road numbers (`A60`, `B9`) are assembled from standard `VOICEDAT.KWI` letter/number phrases (`0x193000..0x193019` `A..Z`, `0x194000..0x194063` `0..99`) plus `0x1C2098` (*"Richtung"* / *"towards"*).
- Spoken destination city names (*"Mainz"*, *"Frankfurt"*, *"Ingelheim"*) are stored as CD-ROM XA ADPCM
  clips appended after the standard phrase section in `VOICEDAT.KWI` and addressed directly by
  `(u32 dsa, u16 sz32)` from the L0 parcel's **Route Guidance (`RG`) frame**.

### 2.1 Addressing the `RG` Frame

- **L0 parcel header (`+0x1C`):** `u32 rg_dsa, u16 rg_sz32` (`0xFFFFFFFF, 0` when absent).
- **L0 `parman`:** word `1` (`rt_off_w`) is set to `0x3002` (`0x6004` B = `4 + 4096 * 6`), followed by a
  second 4096-entry `(u32 rg_dsa, u16 rg_sz32)` table parallel to the map parcel table.

### 2.2 `RG` Frame Layout (32-byte aligned)

#### Header (32 bytes = 16 words)

| Offset | Type | Field |
|---|---|---|
| `0x00` | u16 | `0x0010` (16 words) |
| `0x02` | PID | Parcel south-west corner |
| `0x0A` | u16 | `(py << 8) \| px` |
| `0x0C` | u16 | `0x8011` |
| `0x0E` | u32 | `pmcode` (`country_code << 24 \| 0x00800600`) |
| `0x12` | u16 | `0x00FA` |
| `0x14` | u32 | `sec1_off_w` (`0x00000010`) |
| `0x18` | u16 | `sec1_size / 4` (in 4-byte units) |
| `0x1A` | u32 | `sec2_off_w` |
| `0x1E` | u16 | `sec2_size / 4` (in 4-byte units) |

#### Section 1 (Per-Link Signpost Records)

Sequence of variable-length records sorted by `in_link`:
- `u16 rec_words`, `u16 0x0200` (signpost flag), `u32 in_link` (`(dc << 21) | (ml_idx << 9) | seg_idx`), `u16 sp_off_w` (word offset from `sec1_off`), `u16 1`
- Signpost payload at `sp_off_w`:
  - `u16 w0 = (dir_bits << 14) | (n_items << 11)` (`dir_bits`: `1` = along, `2` = against; `n_items`: `1..7`)
  - `u16 w1 = 0x3F80`
  - `n_items × (u16 ihdr, u32 sec2_item_off_w)`:
    - `ihdr = 0xD101 | dir_bit`: road number (`A60`, `B9`)
    - `ihdr = 0x3101 | dir_bit`: destination city (`MAINZ`, `FRANKFURT`)
    - `ihdr = 0x9111 | dir_bit`: exit number (`49`, `50`)
    - `dir_bit = 0x0040` for `dir_bits == 1`, `0x0080` for `dir_bits == 2`.

#### Section 2 (Text & Spoken Clip Pool)

Starts with `u16 0x0004, u16 0x0001, u16 0x0004, u16 n_unique_items`, followed by items:
- `u8 flags` (`0x20` = text only, `0x30` = text + spoken clip), `u8 wlen, u8 wlen, u8 0x00`
- Uppercase Latin-1 text (zero-padded to even length) written twice
- When `flags & 0x10`: `u16 0x0000, u16 0x0014, u32 voicedat_dsa, u16 voicedat_sz32` pointing directly
  to the 18.9 kHz CD-ROM XA ADPCM clip in `VOICEDAT.KWI`.

---

## 3. Emulator Verification Status (V574 0220)

- **Verified on reference EU navigation media:**
  - Driving A60 eastbound: Highway Mode splitscreen renders 3 stacked exit
    boxes (`13 1.4km`, `15 7.9km 3min`, `16 12km 6min`, footer `A60`). Confirms minute timers (`2min`, `3min`,
    `6min`) are computed automatically by firmware from route travel time inside Highway Mode boxes.
  - `RG` frame signpost items with `0x30` + `00 00 00 14 <dsa> <sz32>` decode directly to valid 18.9 kHz
    CD-ROM XA ADPCM spoken city clips (`MAINZ`, `BINGEN`, `KOBLENZ`, `KÖLN`, `LUDWIGSHAFEN`) stored past
    the standard phrase section in `VOICEDAT.KWI`.
- **Verified LIVE on clean-room `osm2rnse` A60/A61 build (`docs/images/highway-splitscreen.png`, 800×480):**
  - `0 ME ERROR`, clean routing, `130` speed limit sign, `A61`/`A60` shields, `mhr[18]` (77 facilities: 60 exits,
    7 rest areas, 5 parking, 5 interchanges), L0 `frame[4]` (`0xAF540100`), 42 L0 `RG` signpost frames
    (141 signposts, 256 voiced items), and 144 Piper-synthesized signpost clips appended to `VOICEDAT.KWI`.
  - **Live Highway Mode splitscreen (EU path `0x1d370f4` -> `0x1cf841a` -> `0x1d07530` -> `0x1c7f814` -> `0x1c6bc1e`):**
    - Driving A61 eastbound through Autobahndreieck Nahetal onto A60: `0x1c7f9ea` matches `frame[4]`,
      `GID_ishwy` (`0x01d5c95c`) and `GID_updhwy` (`0x01d5ca2a`) activate, firmware reads `mhr[18]`
      (`CDREAD:c73/c74`), and the left splitscreen renders **3 stacked Highway Mode boxes**:
      `P` + exit `2.2km 1min`, exit `46` `1.3km`, `P` + exit `0.9km`, motorway footer `A61` (and
      `4.0km 1min`, `15km 7min`, footer `A60` after merging onto A60).
  - **Live spoken motorway interchange guidance (`VOICEDAT.KWI` + `RG` frame):**
    - Firmware reads our AD Nahetal `RG` frame (`CDREAD:c22`, containing `A 60`, `MAINZ`, `BINGEN OST`, etc.)
      and `VOT0` (`0x1c1851c`) reads and decodes 6 sequential clips from our clean-room `VOICEDAT.KWI`:
      `0x16400a` (*"In einem Kilometer"*), `0x143002` (*"rechts halten"*), `0x1c2095` (*"und der"*),
      `0x193000` (*"A"*), `0x19403c` (*"60"*), `0x1c2097` (*"folgen."*), followed by `0x1c2073` (*"Jetzt rechts halten."*).
    - Note: on the A61→A60 motorway-to-motorway interchange, German V574 0220 emitted *"und der A 60 folgen"*
      (via standard phrase IDs) rather than invoking direct DSA playback (`0x0F000000` / `0x1c19b74`) for the
      `RG` frame's Piper destination city clip (`MAINZ`); additionally, the 193 emulator does not yet model
      the second SSI channel (`0xff985000`, IRQ `0xcc0`) used by `VOT0` for 18.9 kHz voice PCM output, so
      real-car playback verification of `RG` signpost destination-city clips remains for hardware testing
      (standard `VOICEDAT.KWI` turn-by-turn guidance has already passed in-car testing).
