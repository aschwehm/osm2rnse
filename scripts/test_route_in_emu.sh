#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF' >&2
Usage: test_route_in_emu.sh <disc.iso> <lat> <lon> [tag]

Automates map crosshair pan -> Als Ziel festlegen -> Zielführung starten in the
RNS-E 193 emulator and captures route + intermediate UI screenshots.

Environment variables (optional):
  TIMEOUT_SEC      Hard timeout in seconds (default: 300)
  RNSE_FLASH       193 NOR flash image (default: out/flash_193_0220.bin)
  RNSE_FW_ISO      Firmware ISO for boot (default: fixtures/firmware/RNSE_FW_0220_0650.iso)
  RNSE_VARIANT     Firmware variant (default: V574)
  RNSE_CYCLES      CPU cycles to run (default: 40000000000 = 100s)
  PAN_KNOB         Select knob detents to pan crosshair (default: -8)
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
    TAG="${base%.*}_route"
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
RNSE_CYCLES="${RNSE_CYCLES:-44000000000}"
PAN_KNOB="${PAN_KNOB:--8}"
TIMEOUT_SEC="${TIMEOUT_SEC:-300}"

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
SHOT_MAP="$SCREEN_DIR/${TAG}_1_map.png"
SHOT_KP="$SCREEN_DIR/${TAG}_2_kpos.png"
SHOT_READY="$SCREEN_DIR/${TAG}_3_ready.png"
SHOT_ROUTE="$SCREEN_DIR/${TAG}.png"

CMD=(
    "$RNSE_BIN" boot "$RNSE_FW_ISO"
    --variant "$RNSE_VARIANT"
    --flash "$RNSE_FLASH"
    --ignition
    --nav-disc "$DISC_ISO"
    --gps "${LAT},${LON}"
    --trace-atapi
    --cycles "$RNSE_CYCLES"
    --key "NAV@45000"
    --key "SOFT_BR@52000"
    --shot "58000:${SHOT_MAP}"
    --key "SELECT@59000"
    --knob "1:2@61000"
    --key "SELECT@62500"
    --knob "1:${PAN_KNOB}@64500"
    --key "RETURN@66500"
    --knob "1:-1@68000"
    --key "SELECT@69500"
    --shot "71000:${SHOT_KP}"
    --knob "1:1@71500"
    --key "SELECT@73000"
    --shot "76500:${SHOT_READY}"
    --key "SELECT@78000"
    --screenshot "$SHOT_ROUTE"
)

if [[ -n "${RNSE_EXTRA_ARGS:-}" ]]; then
    # shellcheck disable=SC2206
    EXTRA_ARR=($RNSE_EXTRA_ARGS)
    CMD+=("${EXTRA_ARR[@]}")
fi

echo "Running route emulator test (${TIMEOUT_SEC}s timeout) for tag '${TAG}'..."
echo "  disc:  $DISC_ISO"
echo "  gps:   ${LAT},${LON}"
echo "  pan:   knob 1:${PAN_KNOB}"
echo "  log:   $LOG_FILE"

set +e
timeout "$TIMEOUT_SEC" "${CMD[@]}" > "$LOG_FILE" 2>&1
RC=$?
set -e

DISCTYPE_LINES="$(grep -E 'DISCTYPE:|media judge' "$LOG_FILE" | head -n 10 || true)"
CDREAD_COUNT="$(grep -c 'CDREAD:' "$LOG_FILE" || true)"
FAULT_LINES="$(grep -E '^fault:|stopped:' "$LOG_FILE" || true)"

echo ""
echo "=== test_route_in_emu summary (${TAG}) ==="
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
echo "log: $LOG_FILE"
echo "route_screenshot: $SHOT_ROUTE"

exit "$RC"
