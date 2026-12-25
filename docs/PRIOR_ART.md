# Prior-Art-Recherche: `osm2rnse` (Phase 0)

Stand: 2026-12-24  
Ziel: Grundlagen- und Prior-Art-Dokumentation zu JIS D 0810 / KIWI-Format, existierenden KIWI-Tools, dem Audi RNS-E (192/193) Firmware-/Emulator-Ökosystem sowie dem `pcbbc`-SD-Karten-Mechanismus (`0x96`).

> **Hinweis zur Quellenlage:** Alle Aussagen in den Abschnitten 1–4 stützen sich ausschließlich auf öffentlich indexierte Web- und GitHub-Quellen. Nicht öffentlich dokumentierte oder nicht im Detail geprüfte Byte-Layouts sind explizit als **offen / noch zu verifizieren** markiert.

---

## 1. JIS D 0810 / Aisin KIWI-Format-Spezifikation

### 1.1 Standardisierung & Versionen
* **Kiwi-W Consortium & ISO/JIS:** Das KIWI-Format („KIWI-map format“) wurde vom **Kiwi-W Consortium** (gegründet Juli 2001; `https://kiwi-w.org/`) entwickelt und über **ISO TC204/WG3** international abgestimmt.
* **JIS D 0810:2004:** Die **KIWI-map Format Version 1.22** wurde im März 2004 als japanische Industrienorm **JIS D 0810:2004** (*Road vehicles — Map data physical storage format for car navigation systems*) verabschiedet (`https://kikakurui.com/d0/D0810-2004-01.html`).
* **ISO/TS 20452:2007:** Internationale technische Spezifikation zum logischen Datenmodell und Physical Storage Format (PSF) für ITS-Kartendatenbanken (entspricht dem KIWI-Standardisierungsstrang).
* **Versionen 1.22 / 1.24:** In Community-Analysen (u. a. ClubLexus, XDA, akademische Paper) werden insbesondere **KIWI 1.22** (Basis für JIS D 0810:2004) und **KIWI 1.24** als spätere Spezifikationsrevision auf älteren Aisin-/Denso-Systemen referenziert.
* **Namenskollisionen (Abgrenzung):** Auf GitHub existieren mehrere völlig fachfremde Projekte namens „Kiwi“ (`evanw/kiwi` = Schema-Serialisierung / Figma; `jks-prv/KiwiSDR` = Amateurfunk-SDR; `JAICHANGPARK/kiwi-rs` = Koreanisch-NLP). Für `osm2rnse` ist ausschließlich JIS D 0810 / ISO/TS 20452 relevant.

### 1.2 Dateilayout auf KIWI-Medien (JIS D 0810 Annex 2 / ISO 9660)
JIS D 0810 definiert für optische Datenträger eine Ablage unter **ISO 9660 Level 1** (8.3-Dateinamen) mit folgenden Kern- und Zusatzdateien im Root-Verzeichnis:
* **`ALLDATA.KWI`**: Hauptdatencontainer (oft mehrere GB groß); enthält die räumlichen Kartendaten (Vektorgeometrie, Hintergrundflächen, Straßennetz und Routing-Tabellen).
* **`METADATA.KWI`**: Metadatendatei in BNF-artiger Schlüssel-Wert-Syntax (u. a. unterstützte Sprachen `LANG::=...`, Zeichensatz `CHCD ::=ISO 8859-1`, Koordinatensystem `COOR::=WGS84`).
* **`LOADING.KWI`**: Lade-/Boot- und Firmware-Update-Container (ausführbare Systembinärdateien für das Zielgerät).
* **`SPEC.KWI`**: Spezifikations-/Versionsmetadaten der Datensätze (z. B. Region-Tags wie `SUPERMETA::=...`).
* **`COVERAGE.KWI`**: Geografische Abdeckungs- und Grenzzuordnung der enthaltenen Regionen/Länder.
* **`INDEX.KWI` / `INDEXDAT.KWI` & `IDX/`**: Suchindizes für Adressen, Straßennamen und Points of Interest (POIs).
* **Sprachdaten (z. B. `VOICEDAT.KWI`, `STDVCE.KWI`)**: Lokalisierte Sprachausgabe-/Navigationsansagen.

### 1.3 Logische & physische Datenstruktur (Parcel-/Mesh-System)
* **Räumliche Partitionierung:** Kartenflächen sind hierarchisch über mehrere **Zoom-Levels** (Maßstabsstufen) in ein **Mesh-/Parcel-Raster** unterteilt. **Parcels** bilden die kleinsten ladefähigen räumlichen Zugriffseinheiten für Embedded-Hardware.
* **Frame-Struktur:** Innerhalb der Datenbanken (insbesondere `ALLDATA.KWI`) werden logische Verwaltungsrahmen wie das **Parcel Data Management Frame (PDMF)** (Kartenblöcke/Parcels) und das **Region Data Management Frame (RDMF)** (übergeordnete Routing-Regionen) verwendet.
* **Datenkategorien:**
  * *Background Data:* Landnutzung, Gewässer, administrative Grenzen und Landmarken für Übersichts-Zoom-Levels.
  * *Road Network:* Gerichteter Graph aus **Nodes** (Kreuzungen, Endpunkte, Stützpunkte) und **Links** (Straßensegmente mit Fahrtrichtung, Straßenklasse, Kosten-/Geschwindigkeitsfaktoren und Namen).
  * *Routing & Guidance:* Einbahnstraßen, Abbiegebeschränkungen, Spurinformationen und Wegweiser-Attribute.
* **Blockgröße & Byte-Order:** Optische Medien (ISO 9660) nutzen **2048-Byte-Sektoren**, an denen logische Blöcke/Frames ausgerichtet sind. Binäre Header und Datenfelder in SH-4-/Aisin-KIWI-Implementierungen sind typischerweise **Big-Endian**.

### 1.4 Offen / noch zu verifizieren
* Exakte Byte-Offsets der Datei- und Frame-Header (`ALLDATA.KWI`, `METADATA.KWI`, `SPEC.KWI`, `COVERAGE.KWI`, `INDEX.KWI`) aus JIS D 0810 bzw. ISO/TS 20452 (Normtexte sind hinter Paywalls/japanischem Volltext).
* Exakte KIWI-Formatrevision (1.22 vs. 1.24 vs. herstellerspezifische Aisin/Audi-Erweiterung) auf Audi RNS-E 193-Kartenmedien.
* Exaktes Mapping der Zoom-Levels (Level-Nummern, Mesh-Größen in Bogensekunden/-minuten) für Europa-Karten auf dem RNS-E.

---

## 2. `kiwiread` & existierende KIWI-Parser/-Writer / Open-Source-Tools

| Projekt / Tool | Quelle / URL | Sprache | Lizenz | Lesen / Schreiben | Status / Aktivität | Relevanz für `osm2rnse` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`jharg/kiwiread`** | `https://github.com/jharg/kiwiread` | C | Keine explizite (`LICENSE` fehlt) | **Nur Lesen** | Inaktiv (letzter Commit `74741c5`, ~12 Jahre alt) | Direkt auf KIWI-Navigations-Kartendaten (u. a. Audi/Denso) ausgelegt; guter Startpunkt zum Gegenchecken von Strukturannahmen. |
| **`KarpelesLab/kwi`** | `https://github.com/KarpelesLab/kwi` | Go | MIT | Lesen + Schreiben (`LOADING.KWI`) | Aktiv (Commits vor ~3 Monaten) | Deckt **nur** `LOADING.KWI` (Panasonic/Aisin OS-Container auf R-Car H1: `pmb`, `rootfs`/`PCRD`, `xipImage`, CRC32) ab; verweist für Kartendaten selbst auf `jharg/kiwiread`. |
| **Joshua King (`somehalflife`) – Prado OSM-to-KIWI** | `https://jking.id.au/` (Artikel: *Re-mapping a 2010 Prado's factory nav from OpenStreetMap*) | Python | Offen (im Blog auf GitHub-Skripte verwiesen, exakte Repo-URL nicht über Suche auffindbar) | **Lesen + Schreiben** (OSM -> DVD-Image) | Aktiv (Blogbeitrag Dez. 2026) | Konzeptuell engster bekannter Prior-Art-Fall: Zerlegt eine Toyota-Denso-KIWI-DVD, ersetzt Kartendaten aus OSM (Geofabrik) und erzeugt eine lesbare DVD-R (inkl. Erkenntnissen zu Boot-Loops bei zu hoher Datendichte). |
| **KIWI Format Explorer (KFE)** | Community-Tool (ClubLexus u. a.) | Windows-Binary | Proprietär / Community-Freeware | Lesen + begrenzte Inspektion/Modifikation | Historisch | Diente u. a. `jking.id.au` als Referenz zur Strukturuntersuchung (`ALLDATA.KWI`, `VOICEDAT.KWI`, `REGION.KWI`). |
| **NavPOInt** | `https://navpoint.co.uk/` / `https://pcbbc.co.uk/` | Windows-Binary | Proprietär / kommerziell (Lizenz an `pcbbc` Feature Pack gekoppelt) | Modifizieren existierender RNS-E-ISOs (POIs, Blitzer, UK-Postcodes) + SD-Schreiben | Gepflegt (Community-Standard für RNS-E) | Kein OSM-Compiler, aber das Referenzwerkzeug für das `0x96`-SD-Format und RNS-E-POI-Strukturen. |

* **Nicht gefundene / verworfene Suchkandidaten:**
  * Für die Bezeichnungen `aisinkwi`, `kiwi-parser`, `navidump` und `rnse-map` konnten keine eigenständigen öffentlichen GitHub-Repositories im Kontext JIS D 0810 / Audi RNS-E nachgewiesen werden.
  * Im **OpenStreetMap-Wiki** (`https://wiki.openstreetmap.org/`) existieren bei der Suche nach `RNS-E`, `JIS D 0810`, `ALLDATA.KWI` und `KIWI` keine technischen Format- oder Konverter-Artikel (Treffer für `KIWI` beziehen sich dort lediglich auf Benutzernamen/Neuseeland-Bezug).
  * Akademische Sekundärquelle zur KIWI-Klassen-/Geometriestruktur: u. a. Wuhan University / ICA-Paper *„Extraction Main Map Data from Kiwi Format of Navigation Electronic Map Data“* (`icaci.org`).

### 2.1 Offen / noch zu verifizieren
* Exakte Funktionen, unterstützte KWI-Tabellen und Codequalität von `jharg/kiwiread` (Code-Review des Repos erforderlich).
* Exakte GitHub-URL des Python-Projekts von Joshua King (`jking.id.au` / `somehalflife`) zur Prüfung auf übertragbare KIWI-Writer-Logik.

---

## 3. Audi RNS-E (192 / 193) Firmware & Emulator-Ökosystem

### 3.1 `jroark/rnse` (Rust-Emulator)
* **Repository & Projektseite:** `https://github.com/jroark/rnse` | `https://rns-e.com/`
* **Sprache & Lizenz:** Vollständig von Grund auf in **Rust** geschrieben (`Cargo.toml` mit nativem Binary `[[bin]]` und `cdylib` für WebAssembly-Browser-UI `rnse ui`); **MIT-Lizenz**.
* **Architektur & Ausführung:**
  * Enthält keine urheberrechtlich geschützten Firmware- oder Kartendaten; bootet **unmodifizierte Original-Firmware** aus benutzerbereitgestellten Audi/Aisin-Update-CD-Images (`LDM` Update Loader + `OSM` Hauptsoftware).
  * Emuliert Peripherie minimalinvasiv (CAN-Zündungszustand, Faceplate-Tasten/Drehregler, Display-Ausgabe im Browser, Audio-CDs, SD-MP3-Wiedergabe, GPS-Tracking und Kartenlesen).
  * Bietet Debugging via **`--gdb PORT`** sowie Ausführung eigener Binaries/Payloads im emulierten RAM bzw. Update-Kontext (`rnse custom`, `rnse firmware`).

### 3.2 `morluto/rea`
* **Repository:** `https://github.com/morluto/rea` (*„Reverse engineer anything, Reimagine everything“*)
* **Wichtige Klarstellung:** `rea` ist **kein** RNS-E-spezifischer Firmware-Unpacker, sondern ein allgemeiner **MCP-Server und CLI für KI-gestütztes Reverse Engineering** (`npx rea-agents setup`).
* **Funktionen & Inputs:** Bindet lokale Analyse-Engines (**Ghidra**, **Hopper**, **IDA Pro**, **Rizin/Kuna**) sowie statische/dynamische Scanner an und liefert strukturierte Evidenz (Funktionen, XRefs, Strings, Pseudocode, Assembly). Erwartet lokale Dateipfade (`input_path` auf Binaries, Firmware-Dumps, Archive) sowie gezielte Abfrageparameter (`procedure`, `address`, `pattern`).

### 3.3 Hardware- & Firmware-Besonderheiten (RNS-E 192 vs. 193)
Laut Hardware-/Firmware-Dokumentation auf `https://rns-e.com/` und `https://pcbbc.co.uk/`:

| Merkmal | RNS-E 192 (Gen 1, vor 2010) | RNS-E 193 / 193PU (Gen 2, ab 2010, LED) |
| :--- | :--- | :--- |
| **Hersteller / Plattform** | Aisin AW | Aisin AW |
| **Haupt-CPU / SoC** | Hitachi/Renesas **SH-4** (SH7750R-Familie, ~235 MHz) | Renesas **SH-Navi SoC (`R8A77730`)** mit **SH-4A**-Kern |
| **Display** | 400 × 240 LCD | 800 × 480 LED |
| **Bedientaste** | `CD/TV` | `MEDIA` |
| **SD-Hardware (ab Werk)** | 2× max. 4 GB (Non-SDHC) | 2× max. 32 GB SDHC |
| **Radio-Subprozessor** | Grundig-Board mit NEC V850 (`D70F3079AY`, seriell angebunden) | Abweichendes SoC-/Board-Layout |
| **Firmware-Stände (Beispiele)** | Letzte Stock-EU-FW: `0650` (Indexe u. a. `V220`/`V222`) | Letzte Stock-FW: `0220` (Indexe u. a. `V574`/`V575`; Seat `VB48`) |

* **Betriebssystem (RTOS):** Laut `vendor/rnse` (`docs/hardware-193.md`, `README.md`) nutzt die Firmware einen **uITRON-artigen Kernel** (TRAPA #32 / #42 / #49, uITRON-3-Calls) sowie `[Fugue]` für das Dateisystem (keine QNX/OS-9-Basis).
* **DVD-/Update-Layout des RNS-E:**
  * Dokumentierte Dateien auf RNS-E-Update-CDs (`vendor/rnse/docs/firmware-format.md`, `src/fw.rs`): **`00.VNS`** (Text-Tabelle mit `LDR`/`PRG` pro Variante), **`LOADING.KWI`** (Container aller Varianten/Module), **`INDEX.TXT` / `574INDEX.TXT` / `B48INDEX.TXT`** (`SOFIDX`, `NAVVER`, `AUDVER`, optional `TXTVER`), **`LDM.BIN` / `574/LDM.BIN` / `B48/LDM.BIN`**, **`A*.MOT`** (Motorola S-Records für den Radio-Subprozessor), **`SDS/`** (Sprachdialogdaten).
  * Dokumentierte Dateien auf RNS-E-193-Navigations-DVDs (`vendor/rnse/docs/hardware-193.md`): plain **ISO 9660** (2048-Byte-Sektoren), **`05.CMP`** (von `APM`/`DVC` beim Disc-Start gelesen; laut Web-Sekundärquellen Kompressions-/Steuertabelle für KIWI-Blöcke), **`ALLDATA.KWI`** (erste 15 Sektoren für `dvc_chksysmid`, `dvc_chkafmtver`, `dvc_chkmetadata` geprüft), **`IDX/`** (Adress-/Zielindizes), **`VOICEDAT.KWI`** sowie eine Kopie der Update-Software (`*INDEX.TXT`).
  * **Weiterhin offen / noch zu verifizieren:** Zusammenspiel von `VDT/` vs. `ALLDATA.KWI`, internes Format von `05.CMP` und `IDX/`, sowie ob Dateinamen wie `kN*.kwi` auf RNS-E-DVDs tatsächlich vorkommen (in `vendor/rnse` nicht belegt).

---

## 4. `pcbbc` Custom Firmware & SD-Karten-Partition `0x96`

Quelle: `https://pcbbc.co.uk/` (Releases u. a. *Dogwood*, *Fir*, *Guelder-Rose* [Stable März 2024]; Firmware-Versionen z. B. `0280` für 193PU und `0710` für 192 oberhalb von Stock `0220` / `0650`).

### 4.1 Funktionsweise & Lizenzmodell (`licence.key`)
* Die Basisfirmware von `pcbbc` ist frei verfügbar. Erweiterte Funktionen – insbesondere **SD Card Maps** (Kartenlesen von SD statt DVD), Video-in-Motion (VIM), Digital Speedo im Color DIS, MP3-Cover/Directory-Caching und akustische POI-Warnungen – erfordern den Erwerb eines **Feature Packs**.
* **Aktivierung über `licence.key`:** Nach Kauf (gebunden an Hardware-Daten aus `CAR > Version`) erhält der Nutzer die Datei `licence.key`, legt sie ins Root-Verzeichnis einer SD-Karte, steckt diese in den RNS-E (typisch Slot 1 / links), woraufhin die Firmware den Schlüssel verifiziert und persistent in den internen Flash schreibt (anschließend kann die Datei gelöscht werden).

### 4.2 SD-Karten-Aufbau & MBR-Partitionstyp `0x96`
* **Slot-Bindung:** Die Karten-SD-Karte muss zwingend in **SD-Slot 2 (rechter Slot)** stecken.
* **MBR-Partitionierung (`diskpart` / `NavPOInt`):** Für eine kombinierte 32-GB-Karte (MP3 + Karten) beschreibt `pcbbc.co.uk` explizit folgende `diskpart`-Struktur:
  ```diskpart
  LIST DISK
  SELECT DISK N
  CLEAN
  CREATE PART PRIMARY SIZE=21000 ID=0C
  CREATE PART PRIMARY ID=96
  SELECT PART 1
  FORMAT FS=FAT32 QUICK
  EXIT
  ```
  * **Partition 1 (`ID=0C` / FAT32):** ~21–22 GB Standard-FAT32 für MP3-Medien.
  * **Partition 2 (`ID=96` / MBR-Typ `0x96`):** Ca. **8 GB** große, unformatierte Rohpartition für das RNS-E-Kartenabbild. Standard-OS-Treiber ignorieren den Typ `0x96`, während der modifizierte Boot-/Laufwerkstreiber in der `pcbbc`-Firmware diese Partition als Kartenmedium einbindet.
* **SDHC-/SDXC-Limits & Geräteunterschiede:**
  * **RNS-E 192:** Mit `pcbbc`-Firmware SDHC-Support bis **32 GB**. Für SD-Karten-Maps wird beim 192 explizit eine **dedizierte 8-GB-SDHC-Karte** (ohne kombinierte FAT32-MP3-Partition) empfohlen; experimentelle SDXC-Unterstützung wurde in neueren Releases (*Dogwood*) erwähnt, bleibt aber nicht die Standardempfehlung.
  * **RNS-E 193 / 193PU:** Nativ SDHC bis **32 GB**; 32-GB-Karte mit kombinierter FAT32-Partition (~22 GB) + `0x96`-Kartenpartition (~8 GB) wird offiziell empfohlen.

### 4.3 Verifiziert vs. noch offen (`0x96`)
* **Verifiziert über `vendor/rnse` (`src/dev/atapi.rs`, `src/fat.rs`):** `rnse` erzeugt und liest SD-Images mit FAT16/FAT32-Partition 1 und MBR-Partitionstyp **`0x96`** (Partition 2), in der **ein 1:1-Raw-ISO-9660-Volume ab Sektor 0 der Partition** liegt (`atapi::locate` prüft `CD001` bei `partition_offset + 16 * 2048` und liest die Volume-Sektoranzahl aus dem PVD). Für die 193-Emulation (`--nav-disc card.img`) wird diese `0x96`-Partition direkt als DVD im ATAPI-Laufwerk gemountet.
* **Verifiziert über `vendor/rnse` (`docs/hardware-193.md`):** Bei serial-gebundenen `0x96`-Karten für modifizierte `0320`-Software (`V57510AA`) wird die 14-stellige Seriennummer im `ALLDATA.KWI`-Header vor dem Format-Tag (z. B. `AUZ...,AFUS:2.45`) gegen Flash `0x03ff401f` geprüft; `licence.key` in der FAT-Partition spielt für diesen Check keine Rolle.
* **Offen / noch zu verifizieren:** Wie die modifizierte `0320`-Software (`0x806a9400` nach Mount von `/affm/sd2`, notiert Start/Größe der `0x96`-Partition an `0x0e8cff3c`) die Karte im echten Gerät ohne ATAPI-Umweg einbindet, sowie exaktes Verhalten bei >32 GB SDXC (MBR-Limitierung, FAT32 vs. exFAT).

---

## 5. Lokale Repo-Auswertung: `vendor/rnse` (Phase-0-Audit)

Geprüft am lokalen Shallow-Clone `vendor/rnse` (`https://github.com/jroark/rnse`).
> **Hinweis zu `morluto/rea` / Ghidra / Rizin:** In Phase 0 bewusst **zurückgestellt** (kein Klonen/Installieren; nur bei späterem Reverse-Engineering-Bedarf unter Label `needs-rea`).

### 5.1 Build-Abhängigkeiten & Arch-Linux-Host-Status

| Kategorie | Befund (`vendor/rnse/Cargo.toml`, `web/build.sh`) | Status auf diesem Host (`pacman -Q` / Toolchain) |
| :--- | :--- | :--- |
| **Rust / Cargo** | `rnse` v0.1.0, Edition 2021, `crate-type = ["rlib", "cdylib"]` | **Vorhanden** via `rustup` unter `~/.cargo/bin/`: `rustc 1.97.1`, `cargo 1.97.1` (nicht als Arch-Pacman-Paket `rust`/`cargo`/`rustup`). |
| **Cargo-Crates** | `[dependencies]` ist **komplett leer** (reine Rust-Stdlib, keine `build.rs`) | **Keine externen Crates nötig** (`cargo check` läuft in ~2.1 s durch). |
| **C-/System-Libs** | Keine (`pkg-config` wird für `rnse` nicht benötigt) | `base-devel 1-2`, `gcc 16.2.1`, `clang 23.1.7`, `pkgconf 3.0.11`, `python 3.14.10`, `nodejs 26.15.1` **installiert**. |
| **WASM-Browser-Build** *(optional)* | `web/build.sh` braucht Target `wasm32-unknown-unknown` | **Fehlt** (`rustup target list --installed` zeigt nur `x86_64-unknown-linux-gnu` und `x86_64-pc-windows-msvc`; Arch-Paket `rust-wasm` nicht installiert). |
| **CPU-Fuzzer** *(optional)* | `tools/cpufuzz.py` / `cpudiff.py` brauchen `qemu-user-static` | **Fehlt** (`qemu-user` / `qemu-user-static` nicht installiert). |

### 5.2 CLI-Subcommands, Headless-Capture & UI-Automation (`src/bin/rnse.rs`, `src/dev/panel.rs`, `src/ui.rs`)

* **Subcommands:** `info`, `extract`, `repack`, `custom`, `reindex`, `staged`, `firmware`, `report`, `card`, `loader`, `boot`, `ui`.
* **Kernflags für Headless-Tests (`boot` / `loader`):**
  * `--variant <NAME>` (`V220`, `V222`, `V574`, `V575`, `VB48`; Default `V220`), `--cycles <N>` (Default `200_000_000`), `--cpu-ratio <N>`, `--ignition`, `--flash <FILE>`, `--save-flash <FILE>`, `--nvram <FILE>`, `--installed-index <NNNN>`, `--pin <NNNN>`, `--pin-lock`.
  * **Disc-/SD-/Navigations-Flags:** `--nav-disc <FILE>` (ISO-9660-Image oder SD-Image mit MBR-Partition `0x96`), `--no-disc`, `--disc-in <MS>`, `--disc-back <MS>`, `--spin-up <MS>`, `--settle <MS>`, `--eject-time <MS>`, `--drive-times`, `--sd-card <FILE>` (bis 2×; `"none"` lässt Slot leer), `--sd-in <MS>`, `--sd-out <MS>`, `--sd-undetected`, `--serial <AUZ...>` (14-stellig für serial-gebundene 193-Karten).
  * **GPS & Bewegung (193):** `--gps <LAT,LON[,COURSE]>` (`Gps::parse`, setzt Fix in `0x805436c4`/Getter via `Machine::find_gps_getter`), `--drive <KMH[,TURN][@MS]>` (Dead Reckoning über Speed-Pulses an Timer 2 TCLK + ADC1-Gyro + GPS-Fortschreibung; setzt automatisch `--car-type 5` falls nicht überschrieben), `--car-type <1..7>`.
  * **Screenshot- & Surface-Capture:** `--screenshot <FILE>` (PNG am Laufende via `rnse::png::encode_rgb`), `--shot <MS:FILE>` (Zwischen-Screenshots zu beliebigen ms-Zeitpunkten), `--only-layer <0..5>`, `--surface <ADDR,STRIDE,W,H,FILE>`, `--wav <FILE>`.
  * **Debugging & Traces:** `--trace-atapi`, `--trace-ge`, `--trace-coral`, `--trace-sd`, `--trace-can`, `--trace-serial`, `--trace-bios`, `--trace-exc`, `--trace-flash`, `--unmodelled`, `--strict`, `--no-printf` / `--printf <ADDR>`, `--gdb <PORT>` (GDB-Monitor kennt zusätzlich `time`, `screenshot FILE`, `console`).
* **UI- & Tasten-/Drehregler-Automation:**
  * **Headless-Scripting (`boot`/`loader`):**
    * `--key <KEY@MS[+HOLD]>` (Default-Hold `200` ms): Benannte Tasten (`src/dev/panel.rs`: `RADIO` [7], `MEDIA` [6], `NAME` [5], `TEL` [3], `NAV` [2], `INFO` [1], `CAR` [15], `SETUP` [14], `EJECT` [13], `RETURN` [11], `SOFT_TR` [10], `SOFT_TL` [9], `SOFT_BL` [23], `SOFT_BR` [22], `PREV` [21], `NEXT` [19], `CD_EJECT` [31], `SELECT` [44]) oder Bitnummer `0..47`.
    * `--knob <K:N@MS>`: `K=0` Volume-Regler, `K=1` Select-/Main-Regler, `N` Rastungen (positiv = im Uhrzeigersinn).
    * Typische 193-Nav-Sequenz laut `tests/disc.rs` (`navigation_shows_the_map`): `NAV` + `SOFT_BR` (oder bei Disclaimer/Menü je nach Screen `SELECT`/`RETURN`/`SOFT_*`, Zoom per `--knob 1:N@MS`).
  * **Browser-/HTTP-Front-End (`rnse ui <disc.iso>`):**
    * Flags: `--port <N>` (Default `8080`), `--bind <ADDR>` (Default `127.0.0.1`), `--loader`, `--no-ignition`, `--no-disc`, `--variant`, `--nav-disc`, `--gps` (Default in `ui`: San Francisco `37.7749, -122.4194`, sofern nicht `--no-gps`), `--no-gps`, `--drive`, `--car-type`, `--sd-card`, `--installed-index`, `--serial`, `--pin`, `--pin-lock`.
    * HTTP-API (`src/ui.rs`): `GET /frame?since=<seq>` (`RNSF`-RLE-Framebuffer), `GET /status`, `GET /log?from=<off>`, `POST /input?type=key&name=...&down=0|1`, `POST /input?type=knob&name=...&delta=...`, `POST /input?type=ignition&on=0|1`, `POST /input?type=disc&in=0|1`, `POST /input?type=reset`.

### 5.3 Erwartete Firmware- & Navigations-Disc-Formate (`src/fw.rs`, `src/dev/atapi.rs`, `src/fat.rs`)

* **Update-CD / Firmware-Input (`info`, `extract`, `repack`, `loader`, `boot`, `ui`):**
  * Akzeptiert entweder ein **plain ISO-9660-Image** (2048-Byte-Sektoren, PVD-Signatur `CD001` bei `0x8001`, ohne Joliet/Rock Ridge) mit `LOADING.KWI`, `00.VNS`, `LDM.BIN` (`574/LDM.BIN`, `B48/LDM.BIN`) und `*INDEX.TXT` (`SOFIDX`, `NAVVER`, `AUDVER`, optional `TXTVER`) – oder für `info`/`extract`/`repack` eine **bare `LOADING.KWI`**.
  * **`LOADING.KWI`:** Big-Endian; Variant-Anzahl bei `0x11` (`1..8`), je `0x40`-Byte-Summary ab `0x14`, je `0x100`-Byte-Variant-Block mit bis zu 11 Modul-Records (`name[8]`, `offset/2`, `size`, Startsektor `+0xf8` [5 B], Sektorzahl `+0xfd` [3 B]). Jedes Modul trägt einen `0x80`-Byte-Header (`.LDR`/`.OS `/`.APL`/`.FNT`/`.ETC`, `"AISIN AW co.LTD"`, Load-Addr `0x70`, Size `0x74`, 32-Bit-Big-Endian-Summe ab `0x80` in `0x78`, 4 Entry-Points ab `0x80`).
* **Flash-Image (`--flash` / `--save-flash`):**
  * Rohes NOR-Flash-Dump-Format (`193`: bis **64 MiB** für `0x00000000–0x03ffffff`, zwei 32-MiB-Banks). `rnse loader ... --save-flash flash.img` erzeugt es; beim Booten legt `install_boot_stub` den Boot-ROM-Stand-in (`0x000000–0x3fffff`) darüber, das Modulverzeichnis folgt ab `0x400000`, `OSM` ab `0x400200`, weitere Module bis `0x2f50000`, Parameterblock/Seriennummer bei `0x03ff4000`/`0x03ff401f`.
* **Navigations-Disc (`--nav-disc`):**
  * Akzeptiert entweder ein **plain ISO-9660-DVD-Image** (2048-Byte-Sektoren; ATAPI-Emulation meldet bei Größe > CD eine einschichtige DVD-ROM und beantwortet `READ SUB-CHANNEL` mit Sense `5/64`, worauf das OS `media judge = 1` loggt) oder ein **SD-Karten-Image mit MBR-Partitionstyp `0x96`**, in der ab Partitions-LBA-0 ein rohes ISO-9660-Volume liegt (`rnse card out.img folder --disc nav.iso` erzeugt genau ein solches FAT16 + `0x96`-Image).
  * Relevante Dateien auf 193-Navigations-DVDs: `05.CMP`, `ALLDATA.KWI` (erste 15 Sektoren bei Mount geprüft: `dvc_chksysmid`, `dvc_chkafmtver`, `dvc_chkmetadata` -> `DISCTYPE:CDDISC_MAP`), `IDX/`, `VOICEDAT.KWI`, `*INDEX.TXT`.
  * Bekannte Firmware-Eigenheit (`AUM`): 32-Bit-Byte-Offset-Bug bei Update-Dateisuche jenseits von 4 GB auf großen DVDs (harmlos für Navigation).
