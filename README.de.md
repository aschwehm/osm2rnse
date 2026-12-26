# osm2rnse

[English](README.md) | [Deutsch](README.de.md)

![Version 0.0.6a (Alpha)](https://img.shields.io/badge/version-0.0.6a%20(Alpha)-red)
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

## Im echten Auto straßenerprobt: weitere Tester gesucht

> [!NOTE]
> `v0.0.3b` hat die **Live-Testfahrt auf einem echten Audi RNS-E 193** (`pcbbc 0310`, SD-Slot 2 `0x96`) bestanden:
> 2D/3D-Karte, Zielsuche, Routing, Kreisverkehr-Ausfahrtsansagen, Einbahn-Symbole, 3–4-s-Rerouting, saubere
> Übersichtskarte und **gesprochene `VOICEDAT.KWI`-Sprachausgabe über die Autolautsprecher** liefen stabil.
> **`v0.0.6a` (Alpha)** schließt ein komplettes Ground-Truth-QA-Audit ab (40 bidirektionale Strecken & 20
> Städtepaare gegen Live-OSRM und Emulator geprüft, 249 Tests): behebt Umlaute/Akzente/ß in allen `LISTE`-Ansichten
> (0 Leerzeilen), macht alle Orte ohne POI wieder suchbar (+2.127 Orte in RLP), ergänzt landesweite Ortsauswahl bei
> Straßensuche (`SRAL`), beseitigt „Route nicht gefunden“ & +65-%-Umwege auf Langstrecken, bringt Bundesstraßen,
> Schilder und Ortsnamen ab 7–15 km zurück, verbessert Hausnummern & Straßennamen in dichten Innenstädten und setzt
> eine eindeutige MBR-Signatur — zusätzlich zu Tempolimit-Schildern und inhaltsbasierter `DATA VERSION` für das Adressbuch.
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
| Suche: Ort, Straße, Hausnummer, Kreuzung (OEM-`ZONESEL`-IDs, Umlaute/Akzente in `LISTE`, `SRAL`-Ortsauswahl) | ✅ |
| Qualitätsgefilterte Sonderziele: Nähe, im Ort, per Name | ✅ |
| 8 europäische Länder: DE/AT/CH/LI geprüft; Codes für FR/NL/BE/LU abgeleitet | ✅ |
| `05.CMP`-`EXPBPE`-Kompression (etwa 50 % kleiner) | ✅ |
| ISO 9660 in reinem Python und `0x96`-SD-Images (FAT16 + FAT32, 4/8/16/32-GB-Presets, optional `--sd-fit-data`) | ✅ |
| Browser-GUI (Linux, Windows `.bat` / `.exe`) mit Ausschnittwahl & Voice Studio | ✅ |
| Sprachausgabe (`VOICEDAT.KWI`: WAV-Ordner, Piper CPU, Qwen3-TTS GPU) — im echten Auto geprüft | ✅ |

| Noch nicht / ungetestet | |
|---|---|
| Physischer DVD-R/DVD+R-Brenntest & Stock-Firmware | 🚧 |
| TMC / dynamische Verkehrsdaten | 🚧 |
| Grenzüberschreitende Builds aus Mehrländer-PBF | 🚧 |
| RNS-E 192 (nicht 193PU) | 🚧 |

## Dokumentation (Englisch)

| Seite | Inhalt |
|---|---|
| [Schnellstart](docs/QUICKSTART.md) | Installation unter Linux / Windows, Browser-GUI, Windows-`.exe`, Kommandozeile |
| [Galerie](docs/GALLERY.md) | Zwölf Screenshots der OpenStreetMap-Karten, Tempolimits und der GUI |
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
