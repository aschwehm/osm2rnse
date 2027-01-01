# VOICEDAT.KWI: spoken guidance

[Format index](README.md) · Writer and decoder: [`voice_writer.py`](../../src/osm2rnse/voice_writer.py) ·
Phrase IDs: [`voice_phrases.py`](../../src/osm2rnse/voice_phrases.py)

`VOICEDAT.KWI` holds the voice prompts: a directory per language, then the audio clips.
The file is optional; without it the unit navigates silently.
**Verified in the emulator:** the unit's software finds, decodes and plays clips written by this project,
also from a table with a single clip. **Not yet tested in a car.**

All integers are big-endian. Offsets and sizes named "words" count 16-bit words.

## How the unit finds the file

Entry 6 of the management table in [`ALLDATA.KWI`](ALLDATA_KWI.md) (18 bytes per entry, table at byte 2048) must name it:

| Size | Type | Field |
|---|---|---|
| 4 | u32 | `0` |
| 2 | u16 | Directory size in 32-byte units, rounded up |
| 12 | ASCII | `VOICEDAT.KWI` |

Without this entry the file is ignored. `link_voicedat()` writes it.

## Directory

```text
header | one group per language | entries | zero pad to 128 bytes | clips
```

| Size | Type | Field |
|---|---|---|
| 4 | u32 | Directory size in words (header, groups and entries, without padding) |
| 2 | u16 | Number of language groups (8 on known discs) |

Group (28 bytes):

| Size | Type | Field |
|---|---|---|
| 2 | u16 | Number of records, `1` |
| 12 | bytes | Medium ID; must equal the first 12 bytes of `ALLDATA.KWI` |
| 2 | u16 | `0x0010` |
| 2 | u16 | `0x0014` |
| 2 | u16 | Number of entries |
| 4 | u32 | Offset of the first entry, in words from the start of the file |
| 4 | u32 | Size of the entries in words |

Entry (12 bytes, sorted by key):

| Size | Type | Field |
|---|---|---|
| 1 | u8 | Language code; `1` English, `3` German |
| 3 | u24 | Phrase ID: `u8` category, `u16` number |
| 2 | u16 | Number of segments, `1` |
| 4 | u32 | Offset of the clip in words from the start of the file |
| 2 | u16 | Length of the clip in words |

- The unit picks the group **by position**, from its menu language (first English, second German). It compares only
  the phrase ID, not the language code. Several groups may point to the same entries: this writer lets all
  eight share one directory, so the prompts are heard with any menu language.
- Phrases without an entry are skipped. No clip is mandatory.
- The unit reads whole 2048-byte sectors. The writer adds zeroes behind the last clip.

## Audio codec

4-bit ADPCM as in CD-ROM XA, **mono, 18,900 Hz**, without CD sector headers.
Audio is a sequence of 128-byte sound groups; one group holds 8 sound units of 28 samples (224 samples).

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | Copy of bytes 4..7 |
| 4 | 4 | Parameters of units 0..3 |
| 8 | 4 | Parameters of units 4..7 |
| 12 | 4 | Copy of bytes 8..11 |
| 16 | 112 | 28 rows of 4 bytes, one row per sample index |

- Parameter byte: high nibble filter (0..3), low nibble range (0..12).
- In every row, unit `u` uses byte `u >> 1`: the low nibble if `u` is even, the high nibble if odd.

```python
K0, K1 = (0, 60, 115, 98), (0, 0, -52, -55)
sample = (signed_nibble << (12 - range)) + ((K0[f] * previous + K1[f] * before_previous + 32) >> 6)
```

The result is clamped to 16 bits. The predictor runs on across units and groups, and starts at zero for each clip.

Clips are padded with silence to whole frames of 18 groups (2304 bytes, 4032 samples, 0.213 s).
A clip can have at most 56 frames (11.9 s), because its length is a `u16`.

## Phrase IDs

The unit builds an announcement from several phrases, for example a distance followed by a manoeuvre.

| Category | Content | Examples |
|---|---|---|
| `13` | Notices | `130001` follow the marked route |
| `14` | Turns | `140001` left, `140002` right, `143001` keep left, `147001` make a U-turn |
| `15` | Roundabouts and exits | `151001`..`15100f` exit 1..15 |
| `16` | Distances | `164001` 100 m, `164005` 500 m, `16400a` 1 km |
| `18` | Guidance start and end | `181000` start, `183005` end |
| `19` | Compass directions, letters, feet, numbers | `194000`..`194063` 0..99 |
| `1a` | System messages | `1a0000` volume sample |
| `1b` | Traffic messages | `1b0201` traffic jam |
| `1c` | Combined manoeuvres, arrival | `1c2070` turn left now, `1c20ab` destination reached |
| `1d` | Route status | `1d2011` calculating the route |

## Spoken highway signpost clips

Spoken destination city names (e.g. *"Mainz"*, *"Frankfurt"*) are **not** stored in the phrase directory.
Instead, `append_signpost_clips()` appends 18.9 kHz CD-ROM XA ADPCM clips (whole 2304-byte frames) after
the standard phrase clips and returns `{NAME: (dsa, sz32)}`. L0 Route Guidance (`RG`) frames in
[`ALLDATA.KWI`](HIGHWAY_AND_SIGNPOSTS.md#2-spoken-highway-signposts-rg-frame--voicedatkwi-dsa-clips)
address these clips directly by `(DSA, size_32B)`, while the firmware combines them with `0x1C2098`
(*"Richtung"*) and `0x193xxx`/`0x194xxx` (letters and numbers for motorway refs like *"A 60"*).

## Compression

`osm2rnse` compresses the file together with the others, see [05.CMP](05_CMP.md). All of these play:
compressed, listed as stored, not listed in `05.CMP`, and a disc without `05.CMP`.
ADPCM hardly shrinks (about 10 % for speech), so storing it is fine.

## Making a file

```python
from osm2rnse.voice_writer import build_voicedat_kwi, encode_wav

clips = {0x140001: encode_wav("left.wav"), 0x140002: encode_wav("right.wav")}
voicedat = build_voicedat_kwi(clips)
# build_iso(..., voicedat_bytes=voicedat) or compress_disc_files(..., voicedat_bytes=voicedat)
```

`encode_wav` takes 16-bit mono PCM WAV files of any sample rate. Use only recordings you have the rights to;
the prompts of original discs are copyrighted and not part of this project.
