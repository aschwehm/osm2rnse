#!/usr/bin/env bash
# Package osm2rnse-gui as a standalone macOS .app bundle + .zip archive (arm64 or x86_64).
# Requires Python 3.11+ and PyInstaller (build-time only): python3 -m pip install pyinstaller
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
ARCH="${ARCH:-$(uname -m)}"

"$PYTHON" -c "import sys, PyInstaller; sys.exit(sys.version_info < (3, 11))"

WORK="$ROOT/build/pyinstaller-macos-$ARCH"
DIST="$ROOT/dist"
mkdir -p "$WORK" "$DIST"

ENTRY="$WORK/osm2rnse_gui_entry.py"
cat > "$ENTRY" <<'PY'
import multiprocessing
if __name__ == "__main__":
    multiprocessing.freeze_support()
    from osm2rnse.gui import main
    raise SystemExit(main())
PY

SRC="$ROOT/src"
FONTS="$SRC/osm2rnse/assets/fonts"

"$PYTHON" -m PyInstaller --noconfirm --clean --onedir --windowed \
    --name osm2rnse \
    --osx-bundle-identifier "io.github.aschwehm.osm2rnse" \
    --paths "$SRC" \
    --add-data "$FONTS/*.woff2:osm2rnse/assets/fonts" \
    --distpath "$DIST" \
    --workpath "$WORK" \
    --specpath "$WORK" \
    "$ENTRY"

APP="$DIST/osm2rnse.app"
BIN="$APP/Contents/MacOS/osm2rnse"

# Ad-hoc signature so Apple Silicon (arm64) can execute the Mach-O binary locally.
# Note: not notarized with a Developer ID certificate, so downloaded copies require
# right-click -> Open (or `xattr -dr com.apple.quarantine osm2rnse.app`) on first launch.
codesign --force --deep --sign - "$APP"

# Verify Mach-O architecture and CLI smoke check
file "$BIN"
"$BIN" --help >/dev/null

ARCHIVE="$DIST/osm2rnse-gui-macos-${ARCH}.zip"
rm -f "$ARCHIVE"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ARCHIVE"
echo "Built $ARCHIVE"
