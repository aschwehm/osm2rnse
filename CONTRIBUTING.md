# Contributing

Issues and pull requests are welcome.

## Content policy (hard rule)

Never commit or attach:

- firmware images, update discs, flash dumps or any part of them,
- commercial or OEM map data (DVD/SD images, `*.KWI`, `*.IDX`, `05.CMP`), or excerpts of it,
- OEM reference screenshots, logos or other brand assets,
- decompiled or copied OEM code.

Test data must be synthetic or derived from OpenStreetMap (keep the ODbL attribution).
Screenshots must show maps built by osm2rnse. Check them for personal paths before adding them.

## Setup and tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e . pytest
.venv/bin/pytest -q
```

Add or update a test in `tests/` for every change in behaviour.

## Code style

- Python 3.11+, standard library only (no runtime dependencies).
- Type hints, small functions, 120-character lines; follow the surrounding code.
- Comments in English, explaining why. Document binary format assumptions and test coverage directly in pull requests and unit tests.
