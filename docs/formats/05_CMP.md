# 05.CMP and EXPBPE compression

[Format index](README.md) · Writer and decoder: [`compress_bpe.py`](../../src/osm2rnse/compress_bpe.py)

`05.CMP` is the seek table for block-compressed files. Without it, the unit reads files as stored.
`osm2rnse --compress` compresses `ALLDATA.KWI`, `REGION.KWI`, `INDEXDAT.KWI` and `IDX/*.IDX`.
**Verified:** maps and routes work from a compressed image.

## Container

```text
header: u32 count, then count file entries, zero pad to a 4-byte boundary
body:   one BCMP chunk per compressed file, each 4-byte aligned
```

### File entry (entries sorted by name)

| Size | Type | Field |
|---|---|---|
| 4 | u32 | Absolute offset of the BCMP chunk in `05.CMP`; `0` if uncompressed |
| 2 | u16 | `1` compressed, `0` stored |
| 2 | u16 | Name length |
| n | ASCII | Path without leading `/`, e.g. `IDX/FMCDT001.IDX` |
| 0..1 | | Zero pad if `n` is odd |

### BCMP chunk

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | `BCMP` |
| 4 | 4 | `n_blocks` |
| 8 | 2 | `n_blocks - 1` |
| 10 | 2 | Uncompressed size of the last block |
| 12 | 4 × n | Start of each block, in 2048-byte sectors from the start of the compressed file |
| 12+4n | 2 × n | Compressed byte count of each block |

## Compressed file

- The original is cut into **65,536-byte blocks**; only the last may be shorter.
- Each compressed block starts on a sector boundary and is zero padded.
- The last-block size is a `u16`, so a file whose length is a multiple of 65,536 gets 2048 zero bytes appended.
- A block's compressed size must fit `u16`. If any block does not, the whole file is stored uncompressed.

## EXPBPE block

Byte-pair encoding (Gage, 1994). A block is a series of **sub-chunks** (the writer uses 2048 input bytes each),
decoded one after another until the input is used up.

```text
sub-chunk:  pair table | u16 data_len | data_len token bytes
```

### Pair table

The table has 256 entries. Start with `left[c] = c` for all `c`, and `c = 0`. Repeat while `c < 256`:

1. Read `count`.
2. If `count > 127`: `c += count - 127`, then set `count = 0`. Stop if `c == 256`.
3. Read `count + 1` entries. Each entry is `u8 left[c]`, followed by `u8 right[c]` **only if** `left[c] != c`;
   then `c += 1`.

### Expansion

A token with `left[t] == t` is a literal. Otherwise it expands to `left[t]` then `right[t]`, recursively:

```python
stack = [byte]
while stack:
    t = stack.pop()
    if left[t] == t:
        out.append(t)
    else:
        stack += (right[t], left[t])
```

The writer limits pair nesting to 128 levels so the decoder's 256-byte stack cannot overflow.

### Literal sub-chunk

Incompressible data is stored with an all-literal table:

```text
FE 7F FE FF | u16 len | len raw bytes
```

`FE` skips 127 entries, `7F` defines entry 127 as itself; `FE` skips to 255, `FF` defines entry 255.

## Writer notes

- Pairs are built greedily from byte values the sub-chunk does not use; a pair needs at least 4 occurrences.
- `decode_expbpe()` and `decompress_bcmp_stream()` in the writer module are a reference decoder.
- `05.CMP` must have a lower LBA than the files it describes, see [Disc layout](DISC_AND_SD_LAYOUT.md).
