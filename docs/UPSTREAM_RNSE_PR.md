# Upstream PR Notes for `jroark/rnse`: Q2 8-bpp Fill Stride, `0xAA` Alpha-Map Copy, and `alpha_target` Scoping

> **Status: Resolved upstream in [`jroark/rnse` PR #34](https://github.com/jroark/rnse/pull/34) (`9de417c` / `b80d6fd`).**
> All three Q2 rendering fixes below were independently merged into `jroark/rnse` `main`. Users cloning current `jroark/rnse` do not need to apply `scripts/rnse_q2_fixes.patch`; it is kept here only for reproducing runs against older checkouts.

- **Target Repository:** `jroark/rnse`
- **Patch File:** [`scripts/rnse_q2_fixes.patch`](../scripts/rnse_q2_fixes.patch) (clean `git diff` against `vendor/rnse`)
- **File Changed:** `src/dev/q2.rs` (`54 insertions(+), 7 deletions(-)`)

## Proposed PR Title

`dev/q2: fix 8-bpp RCLR pixel_size check, implement 0xAA alpha-map copy, and scope 0xAB alpha surface per RSAR target`

## Problem

Running Audi RNS-E 193 firmware (`V574` / `0220`) exposes three rendering bugs in the Q2 graphics engine (`src/dev/q2.rs`) that affect both stock/reference navigation discs and synthetic `osm2rnse` KIWI discs:

1. **Destination speller heap corruption / crash (`malloc error MEMADR:aa3a1b7c`, fault `SPC=804d80ee`):** Turning the rotary knob and pressing `SELECT` in `Ort/PLZ` or `Straße` crashes V574 shortly after a `300x370` fill to an 8-bpp alpha mask buffer.
2. **Missing road shields and POI category icons:** Highway shields (`B41`, `A61`) and `Standortumkreis` POI badges render only as solid black or grey rectangles (even when booting an authentic reference DVD2 image).
3. **Corrupted opaque black shadows on unrelated surfaces:** Drop shadows anchored on map/UI widgets become solid black when a prior `0xAB` command left `alpha` active across surfaces.

## Root Cause

1. **8-bpp `pixel_size()` check (`RCLR` low bits):** V574 configures 8-bpp alpha mask fills (`fill 300x370 at 76,60 operand ffff`) with `RCLR = 0x0000_0001` (upper 16 bits zero, low bit set), whereas 16-bpp RGB555 surfaces set the upper word (e.g. `0x0036_0000`). Checking `self.reg(RCLR) == 0` misclassified `0x0000_0001` as 2 bytes/pixel, writing `600` bytes/row into a `300`-byte stride buffer and overwriting the adjacent firmware heap block header (`aa27355c`).
2. **Command `0xAA` no-op:** Command `0xAA` previously cleared `alpha = None` and advanced `pc += 24` without performing its blitter operation. Firmware uses `0xAA` to copy a 16-bpp source sprite (`SSAR`/`SSTRR`) blended through an 8-bpp source alpha map (`SASAR`/`SASTRR`) onto the destination (`RSAR`/`DSTRR`).
3. **Unscoped `0xAB` alpha state:** `0xAB` installs an `alpha` overlay surface meant for the active `RSAR` target (`alpha_target`), which persists across display lists while rendering text/blends into that surface. Reading `alpha` unconditionally when `RSAR` switches to another surface applies mismatched alpha bytes to unrelated `0x8A`, `0xA8`, and `0xAA` operations.

## Fix

1. Update `Q2::pixel_size()` to `if self.reg(RCLR) >> 16 == 0 { 1 } else { 2 }`.
2. Track `alpha_target: u32` on `Q2` (set to `self.reg(RSAR)` on `0xAB`, persisted across `run()` calls alongside `alpha`, and enforced via `alpha.filter(|_| alpha_target == self.reg(RSAR))` in `0x8A`, `0xAA`, and `0xA8`).
3. Implement `0xAA` alpha-map RGB555 blended copy from `SSAR`/`SSTRR` + `SASAR`/`SASTRR` into `RSAR`/`DSTRR` when `self.pixel_size() == 2` before clearing `alpha = None`.

## Verification

1. **Rust test suite (`vendor/rnse`):**
   ```bash
   cargo test --manifest-path vendor/rnse/Cargo.toml
   # Result: 100 lib unit tests passed + 19 integration tests (tests/disc.rs) passed; 0 failed
   ```
2. **Live RNS-E 193 `V574` (`0220`) firmware verification:**
   - **Speller UI:** Knob rotation + `SELECT` across `B -> BAD -> BAD KREUZNACH -> G -> GABELSBERGER...` completes with 0 heap faults across repeated runs (`out/screens/bonus_5a_speller_verified.png`).
   - **Road Shields & Soft Shadows:** Yellow `B41` (`bonus_5d_shields_verified.png`) and blue `A61` (`bonus_5d_a61_final.png`) render cleanly with RGB555 colors, crisp borders, and blurred drop shadows.
   - **POI Category Icons:** `Standortumkreis` lists (`Apotheke`, `Bahnhof`, `Hotel`, `Krankenhaus`, `bonus_5d_poi_menu_verified.png`) render 52x54 multi-color sprites cleanly instead of black/grey placeholders.
