# Worklog (summary)

## Phase 0: Prior art and emulator audit
Surveyed KIWI / JIS D 0810 sources ([PRIOR_ART.md](PRIOR_ART.md)) and audited the jroark/rnse emulator.

## Phase 1: Emulator harness
Built a headless test harness (`scripts/test_in_emu.sh`) and recorded a baseline with user-supplied
firmware and reference media (neither is part of this repository).

## Phase 2: Format analysis and first disc
Analysed disc reads and the `05.CMP` / `ALLDATA.KWI` layout; a fully synthetic "Hello Road" disc rendered.

## Phase 3: Python pipeline
`.osm.pbf` / `.gpkg` to DVD-ISO with names, shields, multiple zoom levels and a driving test;
street label angles calibrated for 2D and 3D.

## Phase 4: Routing, search, SD image
Multi-region routing, city and street search, `0x96` SD card image.

## Phase 5: House numbers, compression, shields, GUI
House number ranges, `EXPBPE` compression, road shields and POIs, pure-Python ISO writer,
browser GUI, Windows launchers, emulator rendering fixes ([RNSE_Q2_PATCH.md](RNSE_Q2_PATCH.md)).

## Phase 6: Search suite, hierarchy, countries
POI search by city and name with quality filtering, intersections, Level 4/6/8 routing hierarchy,
one-way / roundabout / `maxspeed` handling, eight countries, map-based area selection.

All results are emulator-verified only; no real-hardware test yet.
