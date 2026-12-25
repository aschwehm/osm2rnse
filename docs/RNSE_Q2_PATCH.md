# `rnse` Emulator Q2 Fixes (`vendor/rnse/src/dev/q2.rs`)

`vendor/rnse` is gitignored, so this file records the reproducible emulator fixes required for the RNS-E 193 speller UI and for POI icons / road shields.

## Patch 1: `pixel_size()` 8-bpp Mask Check (Speller Crash Fix)

When rendering the speller's 8-bpp alpha mask (`fill 300x370 at 76,60 operand ffff to <addr>/800`), V574 `0220` sets `RCLR = 0x00000001` (high 16 bits zero, low bit 1). Previously `pixel_size()` checked `self.reg(RCLR) == 0`, misclassifying `RCLR = 0x00000001` as 16-bpp (2 bytes/pixel) instead of 8-bpp (1 byte/pixel). That doubled the fill width (`600` bytes/row in a `300`-byte buffer), corrupting the adjacent firmware heap block (`aa27355c` -> `malloc error MEMADR:aa3a1b7c`, fault `SPC=804d80ee`).

```diff
--- a/src/dev/q2.rs
+++ b/src/dev/q2.rs
@@ -269,7 +269,7 @@ impl Q2 {
     /// Bytes per pixel of the surfaces: the firmware sets RCLR high word
     /// (bits 31:16) to zero for its 8-bit alpha surfaces (e.g. 0 or 1)
     /// and non-zero (e.g. 0x0036_0000) for the 16-bit ones.
     fn pixel_size(&self) -> u32 {
-        if self.reg(RCLR) == 0 { 1 } else { 2 }
+        if self.reg(RCLR) >> 16 == 0 { 1 } else { 2 }
     }
```

## Patch 2: Command `0xAA` Alpha-Map Copy & `alpha_target` Scoping (Road Shields & POI Icons)

1. Command `0xAA` copies a 16-bpp source sprite (`SSAR`/`SSTRR`) blended through an 8-bpp alpha map (`SASAR`/`SASTRR`) onto the target surface (`RSAR`/`DSTRR`), rather than only clearing `0xAB` alpha state. Without it, road shields and POI icons render as black or grey boxes (even on reference DVDs).
2. `0xAB` sets an alpha surface for a specific destination surface (`RSAR`). Tracking `alpha_target` ensures `alpha` is only applied when `alpha_target == self.reg(RSAR)`, preventing foreign shadows from turning solid black.

Summary of `vendor/rnse/src/dev/q2.rs` changes:
- Add `alpha_target: u32` field on `Q2` (default `0`, saved/restored across `run()`).
- Record `alpha_target = self.reg(RSAR)` on `0xAB` and filter `alpha` with `.filter(|_| alpha_target == self.reg(RSAR))` in `0x8A`, `0xAA`, and `0xA8`.
- Implement alpha-map blended copy inside `0xAA` when `self.pixel_size() == 2` before clearing `alpha = None`.

## Rebuild & Test Command

```bash
cargo test --manifest-path vendor/rnse/Cargo.toml
cargo build --release --manifest-path vendor/rnse/Cargo.toml --bin rnse
```
