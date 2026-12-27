#!/usr/bin/env bash
# Package osm2rnse-gui as a standalone Linux x86_64 AppImage.
# Requires Python 3.11+, PyInstaller, and appimagetool (auto-downloaded if APPIMAGETOOL is unset).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
ARCH="${ARCH:-$(uname -m)}"

"$PYTHON" -c "import sys, PyInstaller; sys.exit(sys.version_info < (3, 11))"

WORK="$ROOT/build/pyinstaller-linux-$ARCH"
APPDIR="$WORK/AppDir"
DIST="$ROOT/dist"
rm -rf "$APPDIR"
mkdir -p "$WORK" "$APPDIR/usr/lib" "$APPDIR/usr/bin" "$DIST"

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

"$PYTHON" -m PyInstaller --noconfirm --clean --onedir --console \
    --name osm2rnse-gui \
    --paths "$SRC" \
    --add-data "$FONTS/*.woff2:osm2rnse/assets/fonts" \
    --distpath "$APPDIR/usr/lib" \
    --workpath "$WORK/work" \
    --specpath "$WORK" \
    "$ENTRY"

cat > "$APPDIR/AppRun" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/osm2rnse-gui/osm2rnse-gui" "$@"
SH
chmod +x "$APPDIR/AppRun"

cat > "$APPDIR/osm2rnse.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=osm2rnse
Comment=Build OpenStreetMap navigation maps for Audi RNS-E 193
Exec=osm2rnse-gui
Icon=osm2rnse
Categories=Utility;Geography;
Terminal=true
DESKTOP

cat > "$APPDIR/osm2rnse.svg" <<'SVG'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="12" fill="#07080a"/>
  <path d="M12 16h24l16 16-16 16H12l12-16z" fill="#dcdfe4"/>
</svg>
SVG
cp "$APPDIR/osm2rnse.svg" "$APPDIR/.DirIcon"

# Locate or download pinned appimagetool release with SHA-256 verification
APPIMAGETOOL_VERSION="1.9.1"
APPIMAGETOOL_SHA256_X86_64="ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"
TOOL="${APPIMAGETOOL:-}"
if [ -z "$TOOL" ]; then
    if command -v appimagetool >/dev/null 2>&1; then
        TOOL="$(command -v appimagetool)"
    else
        TOOL="$WORK/appimagetool-${APPIMAGETOOL_VERSION}-${ARCH}.AppImage"
        if [ ! -x "$TOOL" ]; then
            curl -fsSL -o "$TOOL" \
                "https://github.com/AppImage/appimagetool/releases/download/${APPIMAGETOOL_VERSION}/appimagetool-${ARCH}.AppImage"
            if [ "$ARCH" = "x86_64" ]; then
                echo "${APPIMAGETOOL_SHA256_X86_64}  ${TOOL}" | sha256sum -c -
            fi
            chmod +x "$TOOL"
        fi
    fi
fi

OUT="$DIST/osm2rnse-gui-linux-${ARCH}.AppImage"
rm -f "$OUT"
ARCH="$ARCH" "$TOOL" --appimage-extract-and-run "$APPDIR" "$OUT"
chmod +x "$OUT"

# Smoke-check extracted AppRun/binary (works even in containers without FUSE)
"$OUT" --appimage-extract-and-run --help >/dev/null
echo "Built $OUT"
