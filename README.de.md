# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version 0.0.2b (Alpha)](https://img.shields.io/badge/version-0.0.2b%20(Alpha)-red)
[![CI](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/ci.yml)
[![Release](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml/badge.svg)](https://github.com/aschwehm/osm2rnse/actions/workflows/release.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**Eigene Navigationskarten für das Audi RNS-E 193 / 193PU aus OpenStreetMap.**
osm2rnse macht aus einem `.osm.pbf`- oder `.gpkg`-Auszug ein routingfähiges DVD-ISO oder SD-Karten-Image:
reines Python ohne Laufzeitabhängigkeiten, Linux und Windows, Kommandozeile oder lokale Browser-Oberfläche.

**[Projekt-Website](https://aschwehm.github.io/osm2rnse/)** · **[Releases](https://github.com/aschwehm/osm2rnse/releases)**

![3D-Ansicht einer aus OpenStreetMap-Daten gebauten Karte](docs/images/map-3d-birdview.png)

*Emulator-Screenshot einer aus OpenStreetMap abgeleiteten Karte (© OpenStreetMap-Mitwirkende) in
[jroark/rnse](https://github.com/jroark/rnse) mit selbst bereitgestellter Firmware, die nicht enthalten ist.
Menüs und Bedienelemente gehören zu dieser Firmware und ihren Rechteinhabern.*

## Nur im Emulator geprüft: Tester mit echter Hardware gesucht

> [!WARNING]
> `v0.0.2b` (Alpha) ist bisher **nur im Emulator [jroark/rnse](https://github.com/jroark/rnse)** geprüft.
> Ein Test auf echter Hardware steht **noch aus**. Nutzung auf eigenes Risiko, die Gerätefirmware **nicht** verändern.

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

| Im Emulator geprüft | |
|---|---|
| 2D und 3D (Vogelperspektive) mit kalibrierten Straßennamen | ✅ |
| Gelbe und blaue Straßenschilder (`VERPARA` / `PCT2MNG`) | ✅ |
| Routing mit Level 0/2/4/6/8 über Regionen, Übersichtslinie, `maxspeed`, Einbahn, Kreisverkehre | ✅ |
| Suche: Ort, Straße, Hausnummer, Kreuzung | ✅ |
| Qualitätsgefilterte Sonderziele: Nähe, im Ort, per Name | ✅ |
| 8 europäische Länder: DE/AT/CH/LI geprüft; Codes für FR/NL/BE/LU abgeleitet | ✅ |
| `05.CMP`-`EXPBPE`-Kompression (etwa 50 % kleiner) | ✅ |
| ISO 9660 in reinem Python und `0x96`-SD-Image | ✅ |
| Browser-GUI (Linux, Windows `.bat` / `.exe`) mit Ausschnittwahl auf der Karte | ✅ |
| Sprachausgabe: `VOICEDAT.KWI` aus dem Voice Studio (WAV-Ordner, Piper, Qwen3-TTS); Ton im echten Auto ungetestet | ✅ |

| Noch nicht / ungetestet | |
|---|---|
| Echte Hardware: physisches RNS-E 193 | 🚧 |
| TMC / dynamische Verkehrsdaten | 🚧 |
| Grenzüberschreitende Builds aus Mehrländer-PBF | 🚧 |
| RNS-E 192 (nicht 193PU) | 🚧 |

## Dokumentation (Englisch)

| Seite | Inhalt |
|---|---|
| [Schnellstart](docs/QUICKSTART.md) | Installation unter Linux / Windows, Browser-GUI, Windows-`.exe`, Kommandozeile |
| [Galerie](docs/GALLERY.md) | Neun Screenshots der OpenStreetMap-Karten und der GUI |
| [Architektur](docs/ARCHITECTURE.md) | Pipeline, Dateien der Disc, Emulator-Prüfung und Upstream-Patches |
| [Hardwaretest](docs/HARDWARE_TESTING.md) | Sicherheitshinweise und Checkliste für den Testbericht |

## Dokumentierte Dateiformate (Englisch)

Byte-Aufbau aller Dateien, Einstieg über die [Format-Übersicht](docs/formats/README.md):

[Disc- und SD-Aufbau](docs/formats/DISC_AND_SD_LAYOUT.md) ·
[05.CMP](docs/formats/05_CMP.md) ·
[ALLDATA.KWI](docs/formats/ALLDATA_KWI.md) ·
[REGION.KWI](docs/formats/REGION_KWI.md) ·
[Adress- und Kreuzungssuche](docs/formats/ADDRESS_AND_INTERSECTION_IDX.md) ·
[Sonderzielsuche](docs/formats/POI_IDX.md) ·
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
