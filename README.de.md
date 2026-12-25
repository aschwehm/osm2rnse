# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version: 0.0.1c (Alpha)](https://img.shields.io/badge/version-0.0.1c%20(Alpha)-red)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Platform: Linux | Windows](https://img.shields.io/badge/platform-Linux%20%7C%20Windows-lightgrey)
![Format: JIS D 0810 (KIWI)](https://img.shields.io/badge/format-JIS%20D%200810%20(KIWI)-orange)

**Eigene Navigationskarten für das Audi RNS-E 193 / 193PU aus OpenStreetMap.**
osm2rnse macht aus einem `.osm.pbf`- oder `.gpkg`-Auszug ein routingfähiges DVD-ISO oder SD-Karten-Image
mit Karte, Straßenschildern, Routing und Zielsuche. Reines Python ohne Laufzeitabhängigkeiten, unter
Linux und Windows, per Kommandozeile oder lokaler Browser-Oberfläche.

![3D-Ansicht einer aus OpenStreetMap-Daten gebauten Karte](docs/images/map-3d-birdview.png)

*Die Emulator-Screenshots zeigen vollständig aus OpenStreetMap abgeleitete Karten (© OpenStreetMap-Mitwirkende),
dargestellt im Emulator [jroark/rnse](https://github.com/jroark/rnse) mit selbst bereitgestellter Firmware,
die nicht enthalten ist. Menüs und Bedienelemente gehören zu dieser Firmware und ihren Rechteinhabern.*

> [!WARNING]
> **Aktuelle Version: `v0.0.1c` (Alpha) — Experimentell.** Nur im Emulator geprüft; ein Test auf echter Hardware steht noch aus.
> Nutzung auf eigenes Risiko. Die Gerätefirmware **nicht** verändern.

## Funktionen

| Bereich | Was geht |
|---|---|
| Grundkarte | 2D und 3D (Vogelperspektive), Straßen- und Ortsnamen, Gewässer und Flächennutzung |
| Straßenschilder | Gelbe und blaue Schilder (`VERPARA` / `PCT2MNG`) |
| Routing | Hierarchie mit Level 0/2/4/6/8, straßenfolgende Übersichtslinie, `maxspeed`, Einbahnstraßen, Kreisverkehre, Fahrzeiten nach Tempolimit |
| Suche | Orte, Straßen, echte Hausnummernbereiche, Kreuzungen |
| Sonderziele | In der Nähe, im Ort, per Name; strenge Qualitätsfilter und Deduplizierung |
| Länder | DE, AT, CH, LI, FR, NL, BE, LU (Codes für FR, NL, BE, LU sind abgeleitet und weniger geprüft) |
| Kompression | `05.CMP` `EXPBPE` in reinem Python, Kartendaten etwa 50 % kleiner |
| Ausgabe | ISO 9660 in reinem Python (oder `xorriso`), optional SD-Image mit `0x96`-Partition |
| GUI | Lokale Browser-Oberfläche (EN/DE), Ausschnittwahl auf der Karte, Linux-Starter und Windows-`.bat` |

## Galerie

### 2D-Karte mit blauem A61-Autobahnschild

![2D-Karte mit blauem A61-Autobahnschild](docs/images/map-shields-2d.png)

### 2D-Karte mit gelbem B41-Bundesstraßenschild

![2D-Karte mit gelbem B41-Bundesstraßenschild](docs/images/map-shields-b41.png)

### Routenübersicht, 14 km und 30 km

![Routenübersicht, 14 km und 30 km](docs/images/routing-longrange.png)

### Routing durch Einbahn-Kreisverkehre

![Routing durch Einbahn-Kreisverkehre](docs/images/routing-roundabout.png)

### Zieleingabe per Kreuzung

![Zieleingabe per Kreuzung](docs/images/search-intersection.png)

### Sonderziel im Ort

![Sonderziel im Ort](docs/images/poi-in-city.png)

### Browser-GUI nach fertigem Build

![Browser-GUI nach fertigem Build](docs/images/gui-cockpit.png)

### Auswahl des Kartenausschnitts

![Auswahl des Kartenausschnitts](docs/images/gui-bbox-map.png)

## Schnellstart

Benötigt Python 3.11 oder neuer. `xorriso` ist optional.

### Installation (Linux, dann Windows)

```bash
git clone https://github.com/aschwehm/osm2rnse.git && cd osm2rnse
python3 -m venv .venv
.venv/bin/pip install -e .
```

```bat
py -m venv .venv
.venv\Scripts\pip install -e .
```

### Browser-GUI (Linux, Windows, optional Windows-`.exe` mit PyInstaller)

Die Oberfläche lauscht standardmäßig nur auf `127.0.0.1`.

```bash
./scripts/osm2rnse-gui
```

```bat
scripts\osm2rnse-gui.bat
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows_exe.ps1
```

### Kommandozeile

Kartenauszüge gibt es bei [Geofabrik](https://download.geofabrik.de/). Unter Windows `.venv\Scripts\osm2rnse` verwenden.

```bash
# PBF zu komprimiertem DVD-ISO
.venv/bin/osm2rnse liechtenstein.osm.pbf -o out/li.iso --compress --iso-backend pure

# Ein Land, ein Ausschnitt (min_lon,min_lat,max_lon,max_lat)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.iso --country DE --bbox 7.747,49.755,8.045,49.928

# SD-Karten-Image (0x96)
.venv/bin/osm2rnse region.osm.pbf -o out/bk.img
```

`osm2rnse --help` zeigt alle Optionen.

## Aufbau und Formate

`osm_reader` liest die Eingabe, `kiwi_geo` kachelt sie, die Writer-Module erzeugen die Dateien,
`iso_pure` / `sd_builder` verpacken sie.

| Datei | Inhalt |
|---|---|
| `ALLDATA.KWI` | Kartenparzellen, mehrere Zoomstufen |
| `REGION.KWI` | Routing-Graph |
| `INDEXDAT.KWI, IDX/*.IDX` | Suche: Orte, Straßen, Hausnummern, Kreuzungen, Sonderziele |
| `VERPARA.KWI` | Definitionen der Straßenschilder |
| `05.CMP` | Blocktabelle der komprimierten Dateien (`--compress`) |
| `PAD.BIN` | Fülldatei, damit das Gerät eine DVD erkennt |

## Emulator-Verifikation und Upstream-Patches

Geprüft wird mit dem Emulator [jroark/rnse](https://github.com/jroark/rnse) von John Roark und den Skripten
`scripts/test_*_in_emu.sh`. Die Firmware muss selbst bereitgestellt werden. Dabei gefundene Darstellungsfehler behebt
[scripts/rnse_q2_fixes.patch](scripts/rnse_q2_fixes.patch), beschrieben in
[docs/UPSTREAM_RNSE_PR.md](docs/UPSTREAM_RNSE_PR.md).

## Rechtliches

osm2rnse ist eine unabhängige Open-Source-Implementierung von JIS D 0810 (KIWI) zur Interoperabilität,
von Grund auf in Python geschrieben, ohne proprietäre Firmware, OEM-Code oder kommerzielle Kartendaten.
Die Formatdetails stammen aus öffentlichen Quellen sowie aus Beobachtung und Analyse von Referenzmedien
und Firmware zum Zweck der Interoperabilität.

Keine Verbindung zu AUDI AG, Volkswagen AG oder Aisin AW; weder unterstützt noch gesponsert.
Alle Produktnamen und Marken gehören ihren jeweiligen Inhabern.

Lizenz: [MIT](LICENSE). Fremdmaterial: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
Mitmachen: [CONTRIBUTING.md](CONTRIBUTING.md).
