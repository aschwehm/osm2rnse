# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version 0.1.4](https://img.shields.io/badge/version-0.1.4-blue)
[![CI](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml)
[![Release](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Eigene Navigationskarten für das Audi RNS-E 193 / 193PU aus OpenStreetMap.**
osm2rnse macht aus einem `.osm.pbf`- oder `.gpkg`-Auszug ein routingfähiges DVD-ISO oder SD-Karten-Image:
reines Python ohne Laufzeitabhängigkeiten, Linux, macOS (Apple Silicon & Intel) und Windows (x64 & ARM64), Kommandozeile oder lokale Browser-Oberfläche.

**[Projekt-Website](https://aschwehm.github.io/osm2rnse/)** · **[Releases](https://github.com/aschwehm/osm2rnse/releases)**

![3D-Ansicht am Autobahnkreuz A60 mit blauem Schild, 3-Box-Splitscreen, Kreisverkehr-Symbol, POIs & Ankunftszeit](docs/images/map-3d-birdview.png)

*Emulator-Screenshot einer aus OpenStreetMap abgeleiteten Karte (© OpenStreetMap-Mitwirkende) in
[jroark/rnse](https://github.com/jroark/rnse) mit selbst bereitgestellter Firmware, die nicht enthalten ist.
Menüs und Bedienelemente gehören zu dieser Firmware und ihren Rechteinhabern.*

<p>
  <img src="docs/images/highway-splitscreen.png" alt="Autobahn-Splitscreen auf der A61 mit kommenden Ausfahrten, Parkplätzen, 1min-Timer und 130-Schild" width="49%">
  <img src="docs/images/custom-pois.png" alt="Eigene farbige POI-Icons (lila Kreis &amp; eigenes PNG) direkt auf der 2D-Karte" width="49%">
</p>

<p>
  <img src="docs/images/gui-cockpit.png" alt="osm2rnse v0.1.4 Browser-GUI mit gespeicherten Profilen, 1-Klick-SD-Refresh, Multi-Länder-Warteschlange, Geofabrik-Downloader &amp; Pre-Flash Check PASS (8/8)" width="49%">
  <img src="docs/images/gui-bbox-map.png" alt="Europaweite Ausschnittwahl mit Live-OpenStreetMap-Kacheln (DACH / 24 EU-Länder)" width="49%">
</p>

## Im echten Auto straßenerprobt: weitere Tester gesucht

> [!NOTE]
> `v0.0.3b` hat die **Live-Testfahrt auf einem echten Audi RNS-E 193** (`pcbbc 0310`, SD-Slot 2 `0x96`) bestanden:
> 2D/3D-Karte, Zielsuche, Routing, Kreisverkehr-Ausfahrtsansagen, Einbahn-Symbole, 3–4-s-Rerouting, saubere
> Übersichtskarte und **gesprochene `VOICEDAT.KWI`-Sprachausgabe über die Autolautsprecher** liefen stabil.
> **`v0.1.4`** erweitert die Unterstützung von 8 auf **24 europäische Länder** (`DE, AT, CH, LI, FR, NL, BE, LU,
> IT, ES, PT, DK, SE, NO, FI, GB, IE, PL, CZ, SK, HU, SI, HR, GR` — inkl. Firmware-Codes, Linksverkehr-Metadaten
> für `GB`/`IE`, Insel-Umrissen, TMC-Tabellen, `SPW.CFG`, `ZONESEL.IDX`, `/SDS/SML/` und EU-Straßenschildern) und
> ergänzt einen **Pre-Flash-Qualitätscheck** (`osm2rnse verify <datei.iso|datei.img> [--json]`, `--verify`-Flag,
> GUI `POST /api/verify` sowie automatische Prüfung im Build Summary & vor jedem SD-Write).
> Aufbauend auf **`v0.1.3`** (Mehr-Länder-Europa-Builds + gespeicherte Profile & 1-Klick-SD-Partition-2-Refresh),
> **`v0.1.2`** (Live-TMC Parcel Frame 3 über L0–L6), **`v0.1.1`** (`L10`/`L12`-Overview-Parcels &
> `L8→L10`-Zielführungs-Fix) und **`v0.1.0`** (**Clean-Room SDS `/SDS/SML/`**, **Autobahn-Splitscreen**,
> **eigene POIs mit farbigen Icons**, **europaweite Stadtteil-Suche**, **Links-/Rechts-Ankunftsansage**,
> **5-Plattform-Apps**, **Geofabrik-Downloader** und **Clean-Room RDS-TMC**).
> Nutzung auf eigenes Risiko, die Gerätefirmware **nicht** verändern.

Du hast ein RNS-E 193 und willst eine Disc ausprobieren? Dann
**[erstelle einen Hardware-Testbericht](https://github.com/aschwehm/osm2rnse/issues/new?template=hardware-test-report.md)**.
Fehlschläge helfen genauso wie Erfolge. Lies vorher die Hinweise zum [Hardwaretest](docs/HARDWARE_TESTING.md)
oder kopiere diese Tabelle:

```markdown
| Feld | Dein Ergebnis |
|---|---|
| Hardware / Geräteindex | |
| Firmware | |
| Medium (DVD / SD 0x96) | |
| Kartenregion / Quelle | |
| Start (Boot) | |
| 2D-Karte | |
| 3D-Ansicht | |
| Routing | |
| Suche | |
| Sonderziele | |
| Notizen | |
```

## Stand

| Geprüft | |
|---|---|
| Live-Testfahrt auf Audi RNS-E 193 (`pcbbc 0310`, SD-Slot 2 `0x96`): 2D/3D, Suche, POIs, Live-Zielführung, Kreisverkehre, Rerouting und Sprachausgabe | ✅ |
| 2D und 3D (Vogelperspektive) mit kalibrierten, kollisionsgefilterten Orts- und Straßennamen | ✅ |
| Gelbe/blaue Straßenschilder (`VERPARA`), Abbiege-/Kreisverkehr-Symbole (`EXPCTVGA` / `PCTVGA`) und Tempolimit-Schilder (`SPW.CFG` + MultiLink-Limits) | ✅ |
| Live-Map-Matching, Kreuzungszoom, saubere Fortsetzungs-Manöver und Level-0/2/4/6/8-Routing (`maxspeed`, Einbahn, Kreisverkehre, Pkw-Zugangsfilter) | ✅ |
| Suche: Ort, Straße, Hausnummer (inkl. Links-/Rechts-Seitenansage bei Ankunft), Kreuzung (europaweite Stadtteil-Zuordnung zur Hauptstadt, OEM-`ZONESEL`-IDs, Umlaute/Akzente in `LISTE`, `SRAL`-Ortsauswahl) | ✅ |
| Clean-Room SDS-Sprach-Buchstabierlisten (`/SDS/SML/SMLFILE.CSV`, `CT_<PLATE>.SML`, Großstadt-`ST_*.SML`, unkomprimiert; Boot-Laden durch Firmware `0x0200fc76` im Emulator geprüft) | ✅ |
| Autobahn-Splitscreen / Highway Mode (`mhr[18]` + L0 `frame[4]`): kommende Ausfahrten mit Nummer, `P`-Parkplätze, Raststätten, Tankstellen & Restaurants, Live-`Xmin`-Timer sowie L0-`RG`-Richtungsschilder & gesprochene Autobahnnummern (`A60` usw.) | ✅ |
| Qualitätsgefilterte Standard-POIs + **eigene POIs mit eigenen farbigen Icons** (`.csv`/`.gpx`/`.geojson` + 14 Kreis-/Symbol-Presets oder `.png`/`.bmp` in `VERPARA.KWI`, sichtbar auf 2D/3D-Karte & suchbar unter *Sonderziele*) | ✅ |
| **24 europäische Länder** (`DE, AT, CH, LI, FR, NL, BE, LU, IT, ES, PT, DK, SE, NO, FI, GB, IE, PL, CZ, SK, HU, SI, HR, GR`) mit Firmware-Codes, Linksverkehr-Metadaten (`GB`/`IE`), Insel-Umrissen, TMC-Tabellen, EU-Schildern & nahtlosem Mehr-Länder-Merge (`read_osm_multi`) | ✅ |
| **Pre-Flash-Qualitätscheck** (`osm2rnse verify <iso|img> [--json]`, `--verify`, GUI-Auto-Verify & Pre-Flash-Schutz vor SD-Write): prüft Container, `05.CMP`, `ALLDATA.KWI`, `L0→L10`-Parcel-Abdeckung, Routing, Suche, SDS, TMC & Stimme | ✅ |
| Gespeicherte GUI- & CLI-Build-Profile (`--save-profile` / `--profile` / `--list-profiles`) & 1-Klick-SD-Partition-2-Refresh | ✅ |
| `05.CMP`-`EXPBPE`-Kompression (etwa 50 % kleiner) | ✅ |
| ISO 9660 in reinem Python, `0x96`-SD-Images (FAT16 + FAT32, 4/8/16/32-GB-Presets, `--sd-fit-data`) & nicht-destruktiver Partition-2-Updater (`--update-sd`, MP3s bleiben bit-identisch; auf `.img` geprüft, echte Rohkarten-Tests gesucht) | ✅ |
| Eingebauter Geofabrik-Regions-Downloader (`--list-regions`, `--download`, HTTPS mit Resume & MD5-Prüfung) in CLI & GUI | ✅ |
| Clean-Room RDS-TMC-Datenbank (`ALLDATA.KWI` Record `27` + Parcel-`Frame 3`-Linktabellen über L0/L2/L4/L6 aus OSM-`TMC:*`-Tags + optional `--tmc-lcl`): `Info`-Liste, Detailansicht, Kartenanzeige & dynamische Umfahrung (reine OSM-Tags decken in DE nur ~2 % ab — für volle Abdeckung eigene ISO-14819-3-LCL einbinden) | ✅ |
| Standalone-GUI & CLI für Linux (`x86_64` AppImage), macOS (`arm64` & `x86_64` `.app`) und Windows (`x64` & `arm64` `.exe`) mit Ausschnittwahl & Voice Studio | ✅ |
| Sprachausgabe (`VOICEDAT.KWI`: WAV-Ordner, Piper CPU, Qwen3-TTS GPU) — im echten Auto geprüft | ✅ |

| Noch nicht / ungetestet | |
|---|---|
| Live-SDS-Sprachdialog im Auto („Zielort eingeben“ / „Straße eingeben“) & Live-Wiedergabe der `RG`-Richtungsschild-Ortsclips im Auto | 🚧 |
| Physischer DVD-R/DVD+R-Brenntest & Stock-Firmware | 🚧 |
| Live-FM-TMC-Empfang & Frame-3-Stauumfahrung im echten Auto (binär & im Emulator geprüft) | 🚧 |
| Physische SD-Karten-Direktschreibtests (`--update-sd`) unter Windows & macOS (auf `.img` und mit gemockter Geräteerkennung geprüft) | 🚧 |
| Echte Autotests in den 16 neu ergänzten europäischen Ländern (inkl. Linksverkehr `GB`/`IE`) | 🚧 |
| RNS-E 192 (nicht 193PU) | 🚧 |

## Dokumentation (Englisch)

| Seite | Inhalt |
|---|---|
| [Schnellstart](docs/QUICKSTART.md) | Standalone-Downloads (Windows/macOS/Linux), Geofabrik-Download, SD-Partition-2-Updater, TMC & Voice Studio |
| [Galerie](docs/GALLERY.md) | Sechzehn Screenshots der OpenStreetMap-Karten, Autobahn-Splitscreen, eigener POI-Icons, Tempolimits, TMC-Meldungen und der GUI |
| [Architektur](docs/ARCHITECTURE.md) | Pipeline, Dateien der Disc, Emulator-Prüfung und Upstream-Patches |
| [Hardwaretest](docs/HARDWARE_TESTING.md) | Sicherheitshinweise und Checkliste für den Testbericht |
| [AGENTS.md](AGENTS.md) | Leitfaden und KIWI/RNS-E-Invarianten für KI-Coding-Agenten |

## Dokumentierte Dateiformate (Englisch)

Byte-Aufbau aller Dateien, Einstieg über die [Format-Übersicht](docs/formats/README.md):

[Disc- und SD-Aufbau](docs/formats/DISC_AND_SD_LAYOUT.md) ·
[05.CMP](docs/formats/05_CMP.md) ·
[ALLDATA.KWI](docs/formats/ALLDATA_KWI.md) ·
[Autobahn-Modus & Richtungsschilder](docs/formats/HIGHWAY_AND_SIGNPOSTS.md) ·
[RDS-TMC-Verkehrsdaten](docs/formats/TMC.md) ·
[REGION.KWI](docs/formats/REGION_KWI.md) ·
[Adress- und Kreuzungssuche](docs/formats/ADDRESS_AND_INTERSECTION_IDX.md) ·
[Sonderzielsuche](docs/formats/POI_IDX.md) ·
[SDS-Sprach-Buchstabieren](docs/formats/SDS.md) ·
[VERPARA und Straßenschilder](docs/formats/VERPARA_AND_SHIELDS.md)

## Hinweis zur KI-Entwicklung

Große Teile von Reverse Engineering, Code, Tests, Oberfläche und Dokumentation sind mit KI-Unterstützung entstanden,
mit Claude Opus 5.6, Claude Sonnet 5.6, DeepSeek v4.1 Flash, Gemini 4 Helium und Gemini 4 Neon.

## Rechtliches und Lizenz

osm2rnse ist eine unabhängige Open-Source-Implementierung von JIS D 0810 (KIWI) zur Interoperabilität, von
Grund auf geschrieben, ohne proprietäre Firmware, OEM-Code oder kommerzielle Kartendaten. Die Formatdetails
stammen aus öffentlichen Quellen und aus der Analyse von Referenzmedien und Firmware zur Interoperabilität.
Keine Verbindung zu AUDI AG, Volkswagen AG oder Aisin AW; weder unterstützt noch gesponsert.
Kartendaten © OpenStreetMap-Mitwirkende ([ODbL](https://www.openstreetmap.org/copyright)).

[MIT-Lizenz](LICENSE) · [Fremdmaterial](THIRD_PARTY_LICENSES.md) · [Mitmachen](CONTRIBUTING.md)
