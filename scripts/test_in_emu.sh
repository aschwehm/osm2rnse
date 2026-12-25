#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF' >&2
Usage: test_in_emu.sh <disc.iso> <lat> <lon> [tag]

Environment variables (optional):
  TIMEOUT_SEC      Hard timeout in seconds (default: 240)
  RNSE_FLASH       193 NOR flash image (default: out/flash_193_0220.bin)
  RNSE_FW_ISO      Firmware ISO for boot (default: fixtures/firmware/RNSE_FW_0220_0650.iso)
  RNSE_VARIANT     Firmware variant (default: V574)
  RNSE_CYCLES      CPU cycles to run (default: 28000000000 = 70s, or 36000000000 = 90s when RNSE_3D=1)
  RNSE_3D          Set to 1 to switch Kartentyp -> Standort 3D after 2D 200m shot and capture *_3d.png
  RNSE_DRIVE       Optional --drive spec (e.g. "50@30000")
  RNSE_EXTRA_ARGS  Optional extra flags passed to `rnse boot`
  RNSE_BIN         Path to rnse binary (default: vendor/rnse/target/release/rnse)
EOF
    exit 2
}

if [[ $# -lt 3 || $# -gt 4 ]]; then
    usage
fi

DISC_ARG="$1"
LAT="$2"
LON="$3"
if [[ $# -ge 4 && -n "$4" ]]; then
    TAG="$4"
else
    base="$(basename "$DISC_ARG")"
    TAG="${base%.*}"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

resolve_path() {
    local p="$1"
    if [[ "$p" = /* ]]; then
        printf '%s\n' "$p"
    elif [[ -e "$p" ]]; then
        realpath "$p"
    else
        printf '%s/%s\n' "$PROJECT_DIR" "$p"
    fi
}

DISC_ISO="$(resolve_path "$DISC_ARG")"
RNSE_BIN="${RNSE_BIN:-$PROJECT_DIR/vendor/rnse/target/release/rnse}"
RNSE_BIN="$(resolve_path "$RNSE_BIN")"
RNSE_FW_ISO="${RNSE_FW_ISO:-$PROJECT_DIR/fixtures/firmware/RNSE_FW_0220_0650.iso}"
RNSE_FW_ISO="$(resolve_path "$RNSE_FW_ISO")"
RNSE_FLASH="${RNSE_FLASH:-$PROJECT_DIR/out/flash_193_0220.bin}"
RNSE_FLASH="$(resolve_path "$RNSE_FLASH")"
RNSE_VARIANT="${RNSE_VARIANT:-V574}"
RNSE_3D="${RNSE_3D:-0}"
if [[ -z "${RNSE_CYCLES:-}" ]]; then
    if [[ "$RNSE_3D" == "1" ]]; then
        RNSE_CYCLES="36000000000"
    else
        RNSE_CYCLES="28000000000"
    fi
fi
TIMEOUT_SEC="${TIMEOUT_SEC:-240}"

for req in "$DISC_ISO" "$RNSE_BIN" "$RNSE_FW_ISO" "$RNSE_FLASH"; do
    if [[ ! -f "$req" ]]; then
        echo "error: required file not found: $req" >&2
        exit 1
    fi
done

LOG_DIR="$PROJECT_DIR/out/logs"
SCREEN_DIR="$PROJECT_DIR/out/screens"
mkdir -p "$LOG_DIR" "$SCREEN_DIR"

LOG_FILE="$LOG_DIR/${TAG}.log"
SHOT_BOOT="$SCREEN_DIR/${TAG}_boot.png"
SHOT_NAV="$SCREEN_DIR/${TAG}_nav.png"
SHOT_MAP="$SCREEN_DIR/${TAG}_map.png"
SHOT_ZOOM="$SCREEN_DIR/${TAG}_zoom.png"
SHOT_3D="$SCREEN_DIR/${TAG}_3d.png"
SHOT_FINAL="$SCREEN_DIR/${TAG}_final.png"

CMD=(
    "$RNSE_BIN" boot "$RNSE_FW_ISO"
    --variant "$RNSE_VARIANT"
    --flash "$RNSE_FLASH"
    --ignition
    --nav-disc "$DISC_ISO"
    --gps "${LAT},${LON}"
    --trace-atapi
    --cycles "$RNSE_CYCLES"
    --shot "35000:${SHOT_BOOT}"
    --key "NAV@45000"
    --shot "51000:${SHOT_NAV}"
    --key "SOFT_BR@52000"
    --shot "62000:${SHOT_MAP}"
    --knob "1:2@63000"
    --shot "69000:${SHOT_ZOOM}"
)

if [[ "$RNSE_3D" == "1" ]]; then
    CMD+=(
        --key "SETUP@70000"
        --knob "1:2@72000"
        --key "SELECT@73500"
        --knob "1:2@75000"
        --key "SELECT@76500"
        --key "NAV@78500"
        --shot "86000:${SHOT_3D}"
    )
fi

CMD+=(--screenshot "$SHOT_FINAL")

if [[ -n "${RNSE_DRIVE:-}" ]]; then
    CMD+=(--drive "$RNSE_DRIVE")
fi

if [[ -n "${RNSE_EXTRA_ARGS:-}" ]]; then
    # shellcheck disable=SC2206
    EXTRA_ARR=($RNSE_EXTRA_ARGS)
    CMD+=("${EXTRA_ARR[@]}")
fi

echo "Running emulator (${TIMEOUT_SEC}s timeout) for tag '${TAG}'..."
echo "  disc:  $DISC_ISO"
echo "  gps:   ${LAT},${LON}"
echo "  flash: $RNSE_FLASH"
echo "  log:   $LOG_FILE"

set +e
timeout "$TIMEOUT_SEC" "${CMD[@]}" > "$LOG_FILE" 2>&1
RC=$?
set -e

DISCTYPE_LINES="$(grep -E 'DISCTYPE:|media judge' "$LOG_FILE" | head -n 10 || true)"
CDREAD_COUNT="$(grep -c 'CDREAD:' "$LOG_FILE" || true)"
ATAPI_COUNT="$(grep -c '^\[atapi\] ATA command' "$LOG_FILE" || true)"
FAULT_LINES="$(grep -E '^fault:|stopped:' "$LOG_FILE" || true)"

echo ""
echo "=== test_in_emu summary (${TAG}) ==="
echo "exit_code: $RC"
if [[ -n "$FAULT_LINES" ]]; then
    echo "$FAULT_LINES" | sed 's/^/  /'
fi
echo "disctype:"
if [[ -n "$DISCTYPE_LINES" ]]; then
    echo "$DISCTYPE_LINES" | sed 's/^/  /'
else
    echo "  (none)"
fi
echo "cdread_count: $CDREAD_COUNT"
echo "atapi_cmd_count: $ATAPI_COUNT"
echo "log: $LOG_FILE"
echo "screenshots:"
SHOT_LIST=("$SHOT_BOOT" "$SHOT_NAV" "$SHOT_MAP" "$SHOT_ZOOM")
if [[ "$RNSE_3D" == "1" ]]; then
    SHOT_LIST+=("$SHOT_3D")
fi
SHOT_LIST+=("$SHOT_FINAL")
for s in "${SHOT_LIST[@]}"; do
    if [[ -f "$s" ]]; then
        echo "  $s ($(stat -c%s "$s") bytes)"
    else
        echo "  $s (MISSING)"
    fi
done

exit "$RC"
