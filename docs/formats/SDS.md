# SDS Speech Spelling Lists (`/SDS/SML/`)

[Format index](README.md) · [Writer (`sds_writer.py`)](../../src/osm2rnse/sds_writer.py)

Clean-room specification of the `/SDS/SML/` directory read by the Audi RNS-E 193 Speech Dialogue System (SDS)
when entering a city (`"Zielort eingeben"` / `"Enter town"`) or street (`"Straße eingeben"` / `"Enter street"`)
by letter-by-letter spelling.

---

## 1. Architecture: Flash-Resident Engine vs. Disc-Resident Spelling Lists

On the RNS-E 193 unit, the entire SDS speech recognition engine, acoustic models, prompt audio, and dialogue
grammar are **flash-resident** under `/FLASH/SDS/` (installed once during a firmware update):

- `/FLASH/SDS/DEFAULT.CFG` — speech service configuration
- `/FLASH/SDS/DIALOG/*` — dialogue state machine
- `/FLASH/SDS/PROMPT/*` — spoken prompt assets
- `/FLASH/SDS/RECOG/*` — acoustic and spelling recognizer models

A navigation map disc does **not** need any proprietary acoustic models, voice prompts, or dialogue scripts.
Instead, the navigation application reads only plain ISO-8859-1 spelling lists from `/SDS/SML/` on the
ISO-9660 Level 1 disc (and writes working files into `/RAM/SDS/SML/`, `/RAM/SDS/RES/`, `/RAM/SDS/SCL/`).

### Why missing `/SDS/SML/SMLFILE.CSV` causes immediate `"Abbruch"` (Verified)

1. At disc mount, the navigation SDS bridge calls its `SMLFILE.CSV` loader (`0x0200fc76` on V574 firmware),
   which looks up `/SDS/SML/SMLFILE.CSV` on the ISO-9660 disc and parses it into an in-memory table at
   `ctx + 0x300`.
2. When the user speaks `"Zielort eingeben"` or `"Straße eingeben"`, the dialogue manager invokes
   `Navi_File_Provide`.
3. The handler checks whether the in-memory `SMLFILE.CSV` table has a non-zero entry count. If not, it
   retries loading `/SDS/SML/SMLFILE.CSV` 5 times; if it still fails, it returns error status `3`, causing
   the dialogue manager to abort immediately (`"Abbruch"`).
4. Once `SMLFILE.CSV` is loaded with at least one valid entry:
   - **City spelling (`field = 2`):** looks for a type-`1` entry matching the active country's plate code
     (e.g. `D`, `A`, `CH`, `FL`, `F`, `NL`, `B`, `L`). When found, it copies `/SDS/SML/CT_<PLATE>.SML` to
     `/RAM/SDS/SML/` for immediate spelling.
   - **Street spelling (`field = 4`):** looks for a type-`2` entry matching `(plate, CITY_NAME)`.
     - If found (large cities with prebuilt `ST_*.SML`), it copies `/SDS/SML/ST_*.SML` directly to RAM.
     - If not found (smaller towns), the lookup returns `2`, which invokes the firmware's built-in dynamic
       SML generator (`0x0200ef48`) to build the street `.SML` file in `/RAM/SDS/SML/` from `IDX/SADSR*.IDX`.

---

## 2. Disc Layout & Compression Rules

- Directory path: `/SDS/SML/` (uppercase ISO-9660 Level 1, 8.3 filenames).
- **Uncompressed:** Files under `/SDS/SML/` are **never** listed in `05.CMP` (`EXPBPE` compression applies
  only to `ALLDATA.KWI`, `REGION.KWI`, `INDEXDAT.KWI`, `VOICEDAT.KWI`, and `IDX/*.IDX`).
- No references in `ALLDATA.KWI` or `INDEXDAT.KWI` are required; the firmware resolves `/SDS/SML/SMLFILE.CSV`
  and `/SDS/SML/<filename>` directly via ISO-9660 paths.

| Path | Role |
|---|---|
| `/SDS/SML/SMLFILE.CSV` | Index of prebuilt city (`1`) and large-city street (`2`) SML files |
| `/SDS/SML/CT_<PLATE>.SML` | Per-country city spelling list (`CT_D.SML`, `CT_A.SML`, `CT_CH.SML`, `CT_FL.SML`, `CT_F.SML`, `CT_NL.SML`, `CT_B.SML`, `CT_L.SML`) |
| `/SDS/SML/ST_<PREFIX><NN>.SML` | Optional prebuilt street spelling lists for large cities (≥ 500 unique streets, e.g. `ST_BER01.SML`) |

---

## 3. `SMLFILE.CSV` Format (Verified)

Plain ISO-8859-1 CSV, comma-delimited (`,`), `CRLF` (`\r\n`) line endings, **no header row** and **no trailing
blank lines**. Each line is parsed into a 104-byte struct in firmware (`0x0200fdda`):

| Column | Offset in struct | Max length | Meaning |
|---|---|---|---|
| 1 | `0x00` (32 B) | 31 bytes | Uppercase ISO-9660 8.3 filename inside `/SDS/SML/` (e.g. `CT_D.SML`, `ST_BER01.SML`) |
| 2 | `0x20` (4 B) | 1 char | Entry kind: `1` (`0x31`) = country city list, `2` (`0x32`) = city street list |
| 3 | `0x24` (4 B) | 3 bytes | International vehicle plate code (`D`, `A`, `CH`, `FL`, `F`, `NL`, `B`, `L`), matching `ZONESEL.IDX` |
| 4 | `0x28` (64 B) | 63 bytes | `0` for kind `1`; uppercase ISO-8859-1 city name (no commas) for kind `2` |

Example:

```text
CT_D.SML,1,D,0
CT_CH.SML,1,CH,0
ST_BER01.SML,2,D,BERLIN
```

---

## 4. `.SML` Spelling File Format (Verified)

Plain ISO-8859-1 text used by the unit's `SpellmatcherService`.

### Header (7 lines, `CRLF`)

```text
#SML V1.0 ISO-8859-1 de;
#specifiles the colum with their contents
#Column1 Ortho
#Column2 CITY
#Column3 1
#Sort Ortho
#Separator 0x3b
```

For street lists (`ST_*.SML`), `#Column2 CITY` is replaced with `#Column2 STREET`. The comment line
`#specifiles the colum with their contents` matches the exact header emitted by both reference EU navigation
media and the firmware's own dynamic SML generator.

### Data Rows (`LF`)

```text
<ORTHO>;<INDEX>;0
```

- **Column 1 (`Ortho`):** Uppercase ISO-8859-1 display name (`ß` → `SS`), deduplicated, max 60 bytes
  (firmware allocates a 65-byte buffer = 64 bytes + NUL), no `;` (`0x3b`) or control characters, sorted in
  **raw ISO-8859-1 byte order** (`A..Z`, then `Ä..Ü`) to satisfy `#Sort Ortho`.
- **Column 2 (`CITY` / `STREET`):** Sequential 0-based decimal integer (`0, 1, 2, ...`).
- **Column 3:** Always `0`.

---

## 5. Verification Status

- **Emulator (`jroark/rnse`, V574):** **Verified** on both uncompressed (`--iso-backend pure`) and
  `05.CMP`-compressed (`--iso-backend xorriso --compress`) builds. At boot (`~6.7 s`), firmware calls
  `0x0200fc76`, reads and parses `/SDS/SML/SMLFILE.CSV` (including ISO-8859-1 city names), stores the parsed
  table pointer, and returns `r0 = 0x00000000` with `0 ME ERROR`.
- **Real-car RNS-E 193 hardware:** Pending live voice-dialogue test (`"Zielort eingeben"` /
  `"Straße eingeben"`).
