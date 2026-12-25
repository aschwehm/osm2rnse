#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF' >&2
Usage: test_search_in_emu.sh <disc.iso> [tag]

Automates address search -> route calculation in the RNS-E 193 emulator:
  NAV -> Ort/PLZ -> LISTE -> BAD KREUZNACH -> Straße -> LISTE -> HASENGASSE
  -> Eingabe beenden -> Zielführung starten

Environment variables (optional):
  TIMEOUT_SEC      Hard timeout in seconds (default: 360)
  RNSE_FLASH       193 NOR flash image (default: out/flash_193_0220.bin)
  RNSE_FW_ISO      Firmware ISO for boot (default: fixtures/firmware/RNSE_FW_0220_0650.iso)
  RNSE_VARIANT     Firmware variant (default: V574)
  RNSE_CYCLES      CPU cycles to run (default: 51000000000 = 127.5s)
  RNSE_GPS         GPS start position lat,lon (default: 49.8454,7.8662)
  RNSE_EXTRA_ARGS  Optional extra flags passed to `rnse boot`
  RNSE_BIN         Path to rnse binary (default: vendor/rnse/target/release/rnse)
EOF
    exit 2
}

if [[ $# -lt 1 || $# -gt 2 ]]; then
    usage
fi

DISC_ARG="$1"
if [[ $# -ge 2 && -n "$2" ]]; then
    TAG="$2"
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
RNSE_CYCLES="${RNSE_CYCLES:-51000000000}"
RNSE_GPS="${RNSE_GPS:-49.8454,7.8662}"
TIMEOUT_SEC="${TIMEOUT_SEC:-360}"

for req in "$DISC_ISO" "$RNSE_BIN" "$RNSE_FW_ISO" "$RNSE_FLASH"; do
    if [[ ! -f "$req" ]]; then
        echo "error: required file not found: $req" >&2
        exit 1
    fi
done

LOG_DIR="$PROJECT_DIR/out/logs"
SCREEN_DIR="$PROJECT_DIR/out/screens"
mkdir -p "$LOG_DIR" "$SCREEN_DIR"

LOG_FILE="$LOG_DIR/${TAG}_search.log"
SHOT_CITY_LIST="$SCREEN_DIR/${TAG}_city_list.png"
SHOT_CITY="$SCREEN_DIR/${TAG}_city.png"
SHOT_STREET_LIST="$SCREEN_DIR/${TAG}_street_list.png"
SHOT_STREET="$SCREEN_DIR/${TAG}_street.png"
SHOT_READY="$SCREEN_DIR/${TAG}_ready.png"
SHOT_ROUTE="$SCREEN_DIR/${TAG}_route.png"

CMD=(
    "$RNSE_BIN" boot "$RNSE_FW_ISO"
    --variant "$RNSE_VARIANT"
    --flash "$RNSE_FLASH"
    --ignition
    --nav-disc "$DISC_ISO"
    --gps "$RNSE_GPS"
    --trace-atapi
    --cycles "$RNSE_CYCLES"
    --key "NAV@45000"
    --key "SELECT@50000"
    --knob "1:1@53000"
    --key "SELECT@54000"
    --knob "1:2@56500"
    --shot "57200:${SHOT_CITY_LIST}"
    --key "SELECT@57500"
    --shot "59500:${SHOT_CITY}"
    --key "SELECT@60500"
    --knob "1:1@64000"
    --key "SELECT@65500"
    --knob "1:45@68500"
    --knob "1:45@70700"
    --knob "1:45@72900"
    --knob "1:45@75100"
    --knob "1:1@77300"
    --shot "78800:${SHOT_STREET_LIST}"
    --key "SELECT@79500"
    --shot "82000:${SHOT_STREET}"
    --key "SELECT@83000"
    --shot "85500:${SHOT_READY}"
    --key "SELECT@86500"
    --screenshot "$SHOT_ROUTE"
)

if [[ -n "${RNSE_EXTRA_ARGS:-}" ]]; then
    # shellcheck disable=SC2206
    EXTRA_ARR=($RNSE_EXTRA_ARGS)
    CMD+=("${EXTRA_ARR[@]}")
fi

echo "Running address search emulator test (${TIMEOUT_SEC}s timeout) for tag '${TAG}'..."
echo "  disc:  $DISC_ISO"
echo "  gps:   $RNSE_GPS"
echo "  log:   $LOG_FILE"

set +e
timeout "$TIMEOUT_SEC" "${CMD[@]}" > "$LOG_FILE" 2>&1
RC=$?
set -e

DISCTYPE_LINES="$(grep -E 'DISCTYPE:|media judge' "$LOG_FILE" | head -n 10 || true)"
CDREAD_COUNT="$(grep -c 'CDREAD:' "$LOG_FILE" || true)"
FAULT_LINES="$(grep -E '^fault:|stopped:' "$LOG_FILE" || true)"

echo ""
echo "=== test_search_in_emu summary (${TAG}) ==="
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
echo "screenshots: $SHOT_CITY, $SHOT_STREET, $SHOT_ROUTE"

exit "$RC"
