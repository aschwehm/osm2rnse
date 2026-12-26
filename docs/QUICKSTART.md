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

# SD card image (0x96): compact 16 MiB FAT16, or full FAT32 card preset (4/8/16/32 GB)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.img
.venv/bin/osm2rnse region.osm.pbf -o out/bk_32gb.img --sd-card-gb 32

# Auto-size Partition 2 strictly to the generated nav data (omit ~883 MiB DVD PAD.BIN)
.venv/bin/osm2rnse region.osm.pbf -o out/bk_32gb.img --sd-card-gb 32 --sd-fit-data

# DVD-ISO plus SD card image in one run
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --sd-image out/bk.img --sd-card-gb 32
```

`osm2rnse --help` lists all options.

## Voice guidance (Voice Studio)

Without a voice the unit navigates silently. In the GUI, switch on **Voice Guidance**. On the command line,
pick one source:

```bash
# Piper (CPU): install once, then build
.venv/bin/osm2rnse --voice-setup piper
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-tts piper --voice-lang de

# Qwen3-TTS (GPU, several GB of downloads): designed or cloned voice
.venv/bin/osm2rnse --voice-setup qwen3
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-tts qwen3 --voice-prompt "Calm, clear German voice"
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-tts qwen3 --voice-clone-wav me.wav

# Your own recordings (16-bit mono WAV, named by phrase ID, e.g. 140001.wav), or an existing VOICEDAT.KWI
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-dir my-voice/
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --voice-pack out/voice-packs/name.kwi
```

| Flag | Meaning |
|---|---|
| `--voice-preset core\|full` | Essential metric turn-by-turn phrases (default) or all 597 |
| `--voice-model NAME` | Piper voice, or `voice-design`, `voice-clone`, `custom-voice` (0.6B, 4 GB VRAM) |
| `--voice-speed 0.75..1.35` | Speaking speed, Piper only |

Engines are installed into `out/voice-venv` (`OSM2RNSE_VOICE_VENV` overrides it); clips and finished packs are
cached in `out/voice-packs`, so an interrupted run resumes. `OSM2RNSE_TORCH_INDEX` overrides the PyTorch wheel index.

Licenses: the `piper-tts` package is GPL-3.0 and runs as a separate program; every Piper voice has its own
license (Thorsten and Kerstin are CC0, `en_US-lessac` is limited to research use), see the voice's model card.
Qwen3-TTS is Apache-2.0. Only clone voices you have permission to use.
