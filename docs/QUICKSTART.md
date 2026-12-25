# Quickstart

[README](../README.md) · [Gallery](GALLERY.md) · [Architecture](ARCHITECTURE.md) · [Hardware testing](HARDWARE_TESTING.md)

Read the [emulator-only safety note](HARDWARE_TESTING.md) before putting a disc into a car.

## Windows: standalone `.exe`

Download `osm2rnse-gui-windows-x64.exe` from [Releases](https://github.com/aschwehm/osm2rnse/releases) and run it.
No Python installation is needed. `SHA256SUMS.txt` in the same release lets you verify the download:

```powershell
Get-FileHash .\osm2rnse-gui-windows-x64.exe -Algorithm SHA256
```

## Install from source

Requires Python 3.11 or newer. `xorriso` is optional.

Linux:

```bash
git clone https://github.com/aschwehm/osm2rnse.git && cd osm2rnse
python3 -m venv .venv
.venv/bin/pip install -e .
```

Windows:

```bat
git clone https://github.com/aschwehm/osm2rnse.git
cd osm2rnse
py -m venv .venv
.venv\Scripts\pip install -e .
```

## Browser GUI

The GUI listens on `127.0.0.1:8765` by default. `--port` and `--no-browser` are available.

```bash
./scripts/osm2rnse-gui
```

```bat
scripts\osm2rnse-gui.bat
```

To build the Windows `.exe` yourself (needs PyInstaller):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows_exe.ps1
```

## Command line

Get an extract from [Geofabrik](https://download.geofabrik.de/). On Windows use `.venv\Scripts\osm2rnse`.

```bash
# PBF to compressed DVD-ISO
.venv/bin/osm2rnse liechtenstein.osm.pbf -o out/li.iso --compress --iso-backend pure

# One country, one bounding box (min_lon,min_lat,max_lon,max_lat)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --country DE --bbox 7.747,49.755,8.045,49.928

# SD card image (0x96)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.img

# DVD-ISO plus SD card image in one run
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --sd-image out/bk.img
```

`osm2rnse --help` lists all options.
