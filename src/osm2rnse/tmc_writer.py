"""TMC database inside ALLDATA.KWI: what the RNS-E shows for the location and event codes of RDS-TMC messages.

The radio only sends numbers (ISO 14819-1: event, location, extent). This module writes the tables that turn them
into places and texts. Locations come from OpenStreetMap ``TMC:*`` tags and, if given, from a location code list
(ISO 14819-3) of the user. Event attributes are those of the public Alert-C event list, all wording is our own.
Layout: docs/formats/TMC.md.
"""

from __future__ import annotations

import bisect
import csv
import heapq
import io
import math
import re
import struct
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from osm2rnse.countries import COUNTRIES
from osm2rnse.kiwi_geo import KIWI_LAT_MIN, KIWI_LON_MIN, LEVEL_BY_ID, LINK_RAMP
from osm2rnse.osm_reader import MAX_TMC_CODE, OsmDataset, RoadFeature, TmcLocation
from osm2rnse.region_writer import RoutableLink, l0_metric_scales
from osm2rnse.verpara_writer import shield_code

SECTOR = 2048
WINDOW_BYTES = 8192  # header, countries and location blocks; the unit loads this part at once
MHR_INDEX = 27  # management record of ALLDATA.KWI that points to the database
NONE32 = 0xFFFFFFFF
BLOCK_LOCATIONS = 1000
DETAIL_WORDS = 26
# Codes above MAX_TMC_CODE are never sent for a place of the own table, 0xFC00 and up refer to other tables
OWN_ROAD_CODES = range(0xF800, 0xFC00)

# Country ID of the location tables (cid) -> (ISO code, RDS country code, RDS extended country code).
# The table number (tabcd) is what the radio sends as location table number (LTN).
TMC_COUNTRIES: dict[int, tuple[str, int, int]] = {
    58: ("DE", 0xD, 0xE0),
    4: ("AT", 0xA, 0xE0),
    51: ("CH", 0x4, 0xE1),
    30: ("LI", 0x9, 0xE2),
    16: ("FR", 0xF, 0xE1),
    39: ("NL", 0x8, 0xE3),
    6: ("BE", 0x6, 0xE0),
    32: ("LU", 0x7, 0xE1),
    25: ("IT", 0x5, 0xE0),
    17: ("ES", 0xE, 0xE2),
    43: ("PT", 0x8, 0xE4),
    9: ("DK", 0x9, 0xE2),
    50: ("SE", 0xE, 0xE3),
    41: ("NO", 0xF, 0xE2),
    15: ("FI", 0x6, 0xE1),
    55: ("GB", 0xC, 0xE1),
    24: ("IE", 0x2, 0xE3),
    42: ("PL", 0x3, 0xE2),
    8: ("CZ", 0x2, 0xE2),
    47: ("SK", 0x5, 0xE2),
    22: ("HU", 0xB, 0xE0),
    48: ("SI", 0x9, 0xE4),
    19: ("HR", 0xC, 0xE3),
    20: ("GR", 0x1, 0xE1),
}

# ---------------------------------------------------------------------------
# Events. A phrase is "German|English". The unit replaces Q by the quantifier of a message, drops a bracket with Q
# when there is none, and picks the first or second half of (a/b) for one or several; (n) is for several only.
# ---------------------------------------------------------------------------

_CLASS_PHRASES = {  # update class -> text of the events without a phrase of their own
    1: "Verkehrsbehinderung|Traffic disruption",
    2: "Verkehrsbehinderung möglich|Traffic disruption possible",
    3: "Unfall|Accident",
    4: "Zwischenfall|Incident",
    5: "Fahrbahn eingeschränkt|Carriageway restricted",
    6: "Fahrbahnen getrennt geregelt|Restrictions on part of the carriageways",
    7: "Ausfahrt eingeschränkt|Exit restricted",
    8: "Einfahrt eingeschränkt|Entry restricted",
    9: "Verkehrsbeschränkung|Traffic restriction",
    10: "Sonderregelung für Fahrgemeinschaften|Carpool lane information",
    11: "Bauarbeiten|Roadworks",
    12: "Hindernis auf der Fahrbahn|Obstruction on the road",
    13: "Gefahr auf der Fahrbahn|Danger on the road",
    14: "Schlechter Straßenzustand|Poor road conditions",
    15: "Temperaturhinweis|Temperature information",
    16: "Niederschlag|Precipitation",
    17: "Wind oder schlechte Luft|Wind or poor air quality",
    18: "Veranstaltung|Event",
    19: "Sicherheitslage|Security situation",
    20: "Zeitverlust|Delay",
    21: "Verkehrsangebot eingeschränkt|Transport service restricted",
    22: "Fahrplanauskunft|Timetable information",
    23: "Gefährliches Fahrzeug|Dangerous vehicle",
    24: "Sondertransport|Exceptional load",
    25: "Verkehrstechnik gestört|Traffic equipment fault",
    26: "Beschränkung von Maß oder Gewicht|Size or weight limit",
    27: "Parkregelung|Parking restriction",
    28: "Parkplatzauskunft|Parking information",
    29: "Rundfunkhinweis|Radio announcement",
    30: "Hinweis des Verkehrsdienstes|Traffic service information",
    31: "Sonstiger Hinweis|Other information",
    32: "Verkehrsbehinderung erwartet|Traffic disruption expected",
    33: "Wetterhinweis|Weather information",
    34: "Schlechter Straßenzustand erwartet|Poor road conditions expected",
    35: "Luftqualität|Air quality",
    36: "Windhinweis|Wind information",
    37: "Temperaturvorhersage|Temperature forecast",
    38: "Zeitverlust erwartet|Delay expected",
    39: "Einschränkung im Verkehrsangebot erwartet|Transport restrictions expected",
}

_CAUSES = {
    "A2": "Stockender Verkehr(, Tempo Q)|Queues(, speed Q)",
    "B1": "(Q) Unf(a/ä)ll(e)|(Q) accident(s)",
    "B8": "Gaffer bei Unfall|Drivers slow to look at an accident",
    "B10": "Ladung verloren|Lost load on the road",
    "B11": "(Q) Pannenfahrzeug(e)|(Q) vehicle(s) broken down",
    "B16": "(Q) Fahrzeug(e) umgekippt|(Q) vehicle(s) overturned",
    "B22": "Früherer Unfall|Earlier accident",
    "C1": "Gesperrt|Road closed",
    "C3": "Sperrung voraus|Road closed ahead",
    "C4": "Blockierung voraus|Road blocked ahead",
    "C31": "Für Kraftfahrzeuge gesperrt|Closed to motor vehicles",
    "D1": "(Q) Fahrspur(en) gesperrt|(Q) lane(s) shut",
    "D15": "Nur eine Spur frei|Only one lane open",
    "D16": "Nur zwei Spuren frei|Only two lanes open",
    "D17": "Nur drei Spuren frei|Only three lanes open",
    "D18": "Gegenverkehr auf einer Fahrbahn|Two-way traffic on one carriageway",
    "D19": "Verengte Spuren|Narrowed lanes",
    "E1": "Bauarbeiten|Road works",
    "E4": "Belagsarbeiten|Surface being renewed",
    "E6": "Markierungsarbeiten|Line painting",
    "E11": "Bautätigkeit|Building work",
    "E12": "Wanderbaustelle|Moving road works",
    "E15": "Arbeiten an der Wasserleitung|Work on a water pipe",
    "E16": "Arbeiten an der Gasleitung|Work on a gas pipe",
    "E17": "Kabelarbeiten|Cable work",
    "E18": "Leitungsarbeiten|Work on underground pipes",
    "F1": "Fahrbahn versperrt|Obstacle blocking the road",
    "F2": "Fahrbahn verschmutzt|Spill on the road surface",
    "F3": "Sturmschäden|Damage by a storm",
    "F4": "Umgestürzte Bäume|Trees on the road",
    "F5": "Überschwemmung|Road under water",
    "F7": "Lawinenabgang|Avalanche",
    "F7D": "Lawinengefahr|Risk of avalanches",
    "F8": "Steinschlag|Falling rocks",
    "F9": "Erdrutsch|Landslide",
    "F12": "Fahrbahn abgesackt|Road surface has sunk",
    "F13": "Kanal eingebrochen|Sewer has collapsed",
    "F14": "Wasserrohrbruch|Broken water main",
    "F15": "Gasaustritt|Escaping gas",
    "F16": "Großbrand|Major fire",
    "F18": "Aufräumarbeiten|Road being cleared",
    "F19": "Stromleitung auf der Straße|Power line on the road",
    "F21": "Eisbildung|Ice forming",
    "G3": "Rutschgefahr(, ab Q00 m Höhe)|Slippery(, above Q00 m)",
    "G11": "Schneefahrbahn(, ab Q00 m Höhe)|Snow-covered road(, above Q00 m)",
    "G16": "Unpassierbar(, ab Q00 m Höhe)|Road impassable(, above Q00 m)",
    "G28": "Stellenweise Glätte(, ab Q00 m Höhe)|Icy in places(, above Q00 m)",
    "H1": "Starker Schneefall(, Q)|Heavy snow(, Q)",
    "H6": "Starkregen(, Q)|Heavy rainfall(, Q)",
    "H7": "Regen(, Q)|Rainfall(, Q)",
    "J5": "Starker Wind(, Q)|High wind(, Q)",
    "L1": "Dichter Nebel(, Sicht Q)|Thick fog(, visibility Q)",
    "L2": "Nebel(, Sicht Q)|Fog(, visibility Q)",
    "P1": "Großveranstaltung|Large public event",
    "P2": "Sportveranstaltung|Sports event",
    "P6": "Jahrmarkt|Fairground event",
    "P10": "Umzug|Street parade",
    "P13": "Kundgebung|Public demonstration",
    "P15": "Sicherheitswarnung|Security warning",
    "P42": "Streik|Industrial action",
    "P43": "Sicherheitsvorfall|Security problem",
    "P44": "Polizeikontrolle|Police check",
    "P49": "Evakuierung|Area being evacuated",
    "Q1": "Zeitverlust(, Q)|Delay(, Q)",
    "S1": "(Q) Schwertransport(e)|(Q) oversize load(s)",
    "S5": "(Q) Kolonne(n) unterwegs|(Q) convoy(s) on the move",
    "S7": "(Q) Gefahrguttransport(e)|(Q) dangerous goods vehicle(s)",
    "T4": "Ampelausfall|Traffic lights out",
    "T5": "Ampelstörung|Traffic lights faulty",
    "T6": "Bahnübergang gestört|Fault at a level crossing",
    "T14": "Baustellenampel ausgefallen|Temporary lights out",
    "T16": "Ampelsteuerung ausgefallen|Traffic light control out",
}

_STATES = {
    "A1": "Stau|stationary",
    "A1D": "Staugefahr|may come to a stop",
    "A2": "stockender Verkehr|queues",
    "A2D": "stockender Verkehr möglich|queues possible",
    "A3": "zähfließender Verkehr|slow traffic",
    "A3E": "zähfließender Verkehr erwartet|slow traffic likely",
    "A4": "dichter Verkehr|heavy traffic",
    "A4E": "dichter Verkehr erwartet|heavy traffic likely",
    "A4F": "dichter Verkehr absehbar|heavy traffic forecast",
    "A5": "Verkehr fließt|traffic moving well",
    "A6": "Verkehr nimmt zu|traffic increasing",
    "C1": "Straße gesperrt|road closed",
    "C2": "Straße blockiert|road blocked",
    "D2": "rechte Spur gesperrt|right lane shut",
    "D3": "mittlere Spur gesperrt|middle lane shut",
    "D4": "linke Spur gesperrt|left lane shut",
    "D5": "Standstreifen gesperrt|hard shoulder shut",
    "D6": "zwei Spuren gesperrt|two lanes shut",
    "D7": "drei Spuren gesperrt|three lanes shut",
    "D8": "rechte Spur blockiert|right lane obstructed",
    "D9": "mittlere Spur blockiert|middle lane obstructed",
    "D10": "linke Spur blockiert|left lane obstructed",
    "D11": "Standstreifen blockiert|hard shoulder obstructed",
    "D12": "zwei Spuren blockiert|two lanes obstructed",
    "D13": "drei Spuren blockiert|three lanes obstructed",
    "D15": "nur eine Spur frei|one lane open",
    "D16": "nur zwei Spuren frei|two lanes open",
    "D17": "nur drei Spuren frei|three lanes open",
    "D18": "Gegenverkehr|two-way traffic",
    "E14": "wechselseitig einspurig|traffic takes turns on one lane",
    "F2": "Fahrbahn verschmutzt|spill on the road",
    "G11": "Schnee|snow",
    "G20": "vorsichtig passierbar|drive past with care",
    "G23": "loser Sand|loose sand",
    "H2": "Schneefall|snow",
    "H2F": "Schneefall erwartet|snow likely",
    "H10": "Frost|frost",
    "L8": "schlechte Sicht|poor visibility",
    "L803": "Sicht unter 30 m|visibility below 30 m",
    "L805": "Sicht unter 50 m|visibility below 50 m",
    "L810": "Sicht unter 100 m|visibility below 100 m",
    "Q1": "Zeitverlust(, Q)|delay(, Q)",
    "Q1E": "Zeitverlust erwartet(, Q)|delay likely(, Q)",
    "Q1F": "Zeitverlust absehbar(, Q)|delay forecast(, Q)",
    "Q2": "großer Zeitverlust(, Q)|serious delay(, Q)",
    "Z8": "für schwere Fahrzeuge(, über Q)|for heavy vehicles(, over Q)",
    "Z17": "nicht überholen|do not overtake",
    "Z48": "auf Brücken|on bridges",
    "Z71": "für Pkw|for cars",
    "Z77": "für Gespanne|for vehicles with a trailer",
    "Z78": "für Lkw(, über Q)|for lorries(, over Q)",
    "Z79": "für Busse|for buses",
    "Z81": "für hohe Fahrzeuge|for high vehicles",
    "Z84": "gerade Kennzeichen|even number plates",
    "Z85": "ungerade Kennzeichen|odd number plates",
    "Z91": "Gefahr|danger",
    "Z112": "vorsichtig heranfahren|approach carefully",
    "Z146": "auf dem Standstreifen|on the hard shoulder",
    "Z147": "auf dem Seitenstreifen|on the emergency lane",
    "Z165": "hinter einer Kurve|beyond a bend",
    "Z166": "hinter einer Kuppe|beyond a hilltop",
    "Z214": "tagsüber|by day",
    "Z215": "in verkehrsarmen Zeiten|at quiet times",
    "Z216": "nachts|at night",
}

# Traffic states with a length: A102 = stationary for 2 km, A2xx queues, A3xx slow traffic
_STATES.update(
    (f"A{state}{km:02d}", f"{km} km {de}|{en} for {km} km")
    for state, de, en in ((1, "Stau", "stationary"), (2, "stockend", "queues"), (3, "zähfließend", "slow"))
    for km in (1, 2, 3, 4, 6, 10)
)

_SINGLES = {  # events that are no combination of cause and state
    1: "Verkehrsstörung|Traffic problem",
    11: "Höhenkontrolle ausgelöst|Height detector triggered",
    12: "Unfall, Verkehr wird vorbeigeleitet|Accident, traffic guided past",
    16: "Gesperrt, Bergungsarbeiten|Closed, recovery under way",
    20: "Rastanlage überfüllt|Service area too busy",
    22: "Tankstelle geschlossen|Filling station shut",
    23: "Raststätte geschlossen|Restaurant shut",
    24: "Brücke gesperrt|Bridge shut",
    25: "Tunnel gesperrt|Tunnel shut",
    26: "Brücke blockiert|Bridge obstructed",
    27: "Tunnel blockiert|Tunnel obstructed",
    28: "Zeitweise gesperrt|Closed at times",
    41: "Überholspur gesperrt|Overtaking lane shut",
    42: "Überholspur blockiert|Overtaking lane obstructed",
    51: "Bauarbeiten, Überholspur gesperrt|Road works, overtaking lane shut",
    55: "Verkehrsstörung erwartet|Traffic problem likely",
    56: "Staugefahr|Congestion likely",
    57: "Normaler Verkehr erwartet|Usual traffic likely",
    61: "Gegenstände auf der Fahrbahn|Objects on the road",
    62: "Rohrbruch|Broken pipe",
    63: "Gefahr durch Gegenstände auf der Fahrbahn|Danger from objects on the road",
    64: "Gefahr durch Rohrbruch|Danger from a broken pipe",
    70: "Stau, Tempo 10 km/h|Congestion, 10 km/h",
    71: "Stau, Tempo 20 km/h|Congestion, 20 km/h",
    72: "Stau, Tempo 30 km/h|Congestion, 30 km/h",
    73: "Stau, Tempo 40 km/h|Congestion, 40 km/h",
    74: "Dichter Verkehr, Tempo 50 km/h|Congestion, 50 km/h",
    75: "Dichter Verkehr, Tempo 60 km/h|Congestion, 60 km/h",
    76: "Dichter Verkehr, Tempo 70 km/h|Congestion, 70 km/h",
    80: "Dichter Verkehr absehbar|Heavy traffic forecast",
    81: "Stau absehbar|Congestion forecast",
    88: "Stauwarnung aufgehoben|Congestion forecast cancelled",
    101: "Stau|Stationary traffic",
    102: "1 km Stau|Stationary for 1 km",
    103: "2 km Stau|Stationary for 2 km",
    104: "4 km Stau|Stationary for 4 km",
    105: "6 km Stau|Stationary for 6 km",
    106: "10 km Stau|Stationary for 10 km",
    107: "Stau erwartet|Stationary traffic likely",
    109: "1 km stockender Verkehr(, Tempo Q)|Queues for 1 km(, speed Q)",
    110: "2 km stockender Verkehr(, Tempo Q)|Queues for 2 km(, speed Q)",
    111: "4 km stockender Verkehr(, Tempo Q)|Queues for 4 km(, speed Q)",
    112: "6 km stockender Verkehr(, Tempo Q)|Queues for 6 km(, speed Q)",
    113: "10 km stockender Verkehr(, Tempo Q)|Queues for 10 km(, speed Q)",
    114: "Stockender Verkehr erwartet|Queues likely",
    115: "Zähfließender Verkehr(, Tempo Q)|Slow traffic(, speed Q)",
    116: "1 km zähfließender Verkehr(, Tempo Q)|Slow for 1 km(, speed Q)",
    117: "2 km zähfließender Verkehr(, Tempo Q)|Slow for 2 km(, speed Q)",
    118: "4 km zähfließender Verkehr(, Tempo Q)|Slow for 4 km(, speed Q)",
    119: "6 km zähfließender Verkehr(, Tempo Q)|Slow for 6 km(, speed Q)",
    120: "10 km zähfließender Verkehr(, Tempo Q)|Slow for 10 km(, speed Q)",
    121: "Zähfließender Verkehr erwartet|Slow traffic likely",
    122: "Dichter Verkehr(, Tempo Q)|Heavy traffic(, speed Q)",
    123: "Dichter Verkehr erwartet|Heavy traffic likely",
    124: "Verkehr fließt(, Tempo Q)|Traffic moving well(, speed Q)",
    125: "Verkehr nimmt zu(, Tempo Q)|Traffic increasing(, speed Q)",
    126: "Keine Störungen|No disruptions",
    127: "Stau aufgelöst|Congestion over",
    129: "3 km Stau|Stationary for 3 km",
    130: "Staugefahr|Traffic may come to a stop",
    131: "3 km stockender Verkehr(, Tempo Q)|Queues for 3 km(, speed Q)",
    132: "Stockender Verkehr möglich(, Tempo Q)|Queues possible(, speed Q)",
    133: "Lange Schlangen(, Tempo Q)|Long tailbacks(, speed Q)",
    134: "3 km zähfließender Verkehr(, Tempo Q)|Slow for 3 km(, speed Q)",
    135: "Verkehr lässt nach|Traffic getting lighter",
    136: "Verkehrsüberlastung(, Tempo Q)|Congestion(, speed Q)",
    137: "Weniger Verkehr als üblich|Less traffic than usual",
    142: "Mehr Verkehr als üblich|More traffic than usual",
    143: "Viel mehr Verkehr als üblich|Much more traffic than usual",
    200: "Massenkarambolage, Zeitverlust(, Q)|Pile-up, delay(, Q)",
    202: "(Q) schwere(r) Unf(a/ä)ll(e)|(Q) serious crash(es)",
    203: "Unfall mit mehreren Fahrzeugen|Crash with several vehicles",
    204: "Unfall mit Lkw|Crash with a lorry",
    205: "Unfall mit Gefahrgut|Crash with dangerous goods",
    206: "Unfall, Kraftstoff läuft aus|Crash, fuel leaking",
    207: "Unfall, Chemikalien laufen aus|Crash, chemicals leaking",
    209: "Unfall auf der Gegenfahrbahn|Accident on the other carriageway",
    212: "Lkw-Panne|Lorry broken down",
    213: "Fahrzeugbrand|Vehicle on fire",
    214: "Zwischenfall|Incident",
    333: "Unfallstelle geräumt|Accident dealt with",
    335: "Unfall mit Bus|Crash with a bus",
    336: "Unfall, Öl läuft aus|Crash, oil leaking",
    338: "Lkw umgekippt|Lorry overturned",
    339: "Anhänger quer|Trailer across the road",
    340: "Wohnwagen quer|Caravan across the road",
    341: "Sattelzug quer|Articulated lorry across the road",
    342: "Fahrzeug ins Schleudern geraten|Vehicle has skidded",
    344: "Unfallaufnahme|Police recording an accident",
    345: "Folgeunfall|Follow-on accident",
    346: "Bus-Panne|Bus broken down",
    347: "Zu hohes Fahrzeug|Vehicle too high",
    351: "Unfall in der Baustelle|Accident in road works",
    395: "Straße geräumt|Road is clear",
    396: "Zwischenfall beendet|Incident over",
    397: "Bergungsarbeiten|Recovery under way",
    402: "Blockiert|Road blocked",
    405: "Kein Durchgangsverkehr|No through road",
    406: "Einfahrt gesperrt|Entry shut",
    407: "Ausfahrt gesperrt|Exit shut",
    408: "Ein- und Ausfahrten gesperrt|Entries and exits shut",
    409: "Ein- und Ausfahrten eingeschränkt|Entries and exits restricted",
    466: "Ein- und Ausfahrten wieder frei|Entries and exits open again",
    467: "Wieder geöffnet|Open again",
    471: "Einfahrt gesperrt|Entry shut",
    472: "Einfahrt blockiert|Entry obstructed",
    474: "Ausfahrt gesperrt|Exit shut",
    475: "Ausfahrt blockiert|Exit obstructed",
    476: "Ausfahrt blockiert|Exit obstructed",
    477: "Ein- und Ausfahrten blockiert|Entries and exits obstructed",
    478: "Verbindungsfahrbahn gesperrt|Link carriageway shut",
    479: "Parallelfahrbahn gesperrt|Side carriageway shut",
    493: "Einschränkungen|Restrictions apply",
    501: "Rechte Spur gesperrt|Right lane shut",
    502: "Mittlere Spur gesperrt|Middle lane shut",
    503: "Linke Spur gesperrt|Left lane shut",
    504: "Standstreifen gesperrt|Hard shoulder shut",
    505: "Zwei Spuren gesperrt|Two lanes shut",
    506: "Drei Spuren gesperrt|Three lanes shut",
    507: "Rechte Spur blockiert|Right lane obstructed",
    508: "Mittlere Spur blockiert|Middle lane obstructed",
    509: "Linke Spur blockiert|Left lane obstructed",
    510: "Standstreifen blockiert|Hard shoulder obstructed",
    511: "Zwei Spuren blockiert|Two lanes obstructed",
    512: "Drei Spuren blockiert|Three lanes obstructed",
    513: "Wechselseitig einspurig|Traffic takes turns on one lane",
    520: "(Q) Fahrspur(en) blockiert|(Q) lane(s) obstructed",
    624: "Spuren wieder frei|Lanes open again",
    630: "Frei|Road open",
    631: "Straße geräumt|Road is clear",
    633: "Ausfahrt wieder frei|Exit open again",
    634: "Alle Fahrbahnen wieder frei|All carriageways open again",
    636: "Beschränkungen aufgehoben|Restrictions over",
    637: "Seitenstreifen gesperrt|Emergency lane shut",
    638: "Abbiegespur gesperrt|Turning lane shut",
    641: "Eine Spur gesperrt|One lane shut",
    646: "Eine Spur blockiert|One lane obstructed",
    657: "Spuren wieder frei|Lanes clear again",
    658: "Kein Gegenverkehr mehr|Two-way traffic over",
    661: "Standstreifen befahrbar|Hard shoulder open to traffic",
    664: "Fahrbahn gesperrt|Carriageway shut",
    665: "Beide Richtungen gesperrt|Shut in both directions",
    675: "Streufahrzeuge im Einsatz|Gritting lorries at work",
    680: "Durchgangsverkehr wieder frei|Open to through traffic again",
    681: "Schneepflüge im Einsatz|Snow ploughs at work",
    702: "Großbaustelle|Large road works",
    703: "Instandhaltungsarbeiten|Repair work",
    705: "Arbeiten am Mittelstreifen|Work on the central strip",
    707: "Brückenarbeiten|Work on a bridge",
    708: "Baustellenampel|Temporary signals",
    709: "Sprengarbeiten|Blasting",
    799: "Gesperrt, Brückenabbruch|Closed, bridge being pulled down",
    800: "Baustelle aufgehoben|Road works finished",
    802: "Dauerbaustelle|Long-running road works",
    805: "Brückenabbruch|Bridge being pulled down",
    810: "Geänderte Verkehrsführung in der Baustelle|Road works layout changed",
    811: "Geänderte Verkehrsführung|Road layout changed",
    852: "Baustellenverkehr fädelt ein|Works vehicles joining",
    857: "Ungesicherte Unfallstelle|Accident not yet secured",
    859: "Unbeleuchtetes Fahrzeug|Vehicle without lights",
    861: "Schnee- und Eisbrocken|Lumps of snow and ice",
    897: "Gefahr durch Steinewerfer|Danger, objects thrown onto the road",
    898: "Hinderniswarnung aufgehoben|Obstacle warning over",
    899: "Straße frei, Aufräumarbeiten|Road open, being cleared up",
    900: "Überschwemmung erwartet|Flooding likely",
    909: "Sturzflut|Sudden flood",
    910: "Gefahr von Sturzfluten|Risk of sudden floods",
    915: "Erdbebenschäden|Damage by an earthquake",
    916: "Schlechte Fahrbahn|Damaged road surface",
    922: "Tiere auf der Fahrbahn|Animals on the road",
    923: "Gefahr durch Tiere auf der Fahrbahn|Danger from animals on the road",
    925: "Durch Sturmschäden blockiert|Blocked after a storm",
    970: "Straße wieder frei|Road is free again",
    974: "Kanal läuft über|Sewer flooding the road",
    976: "Schlammlawine|Mud flow",
    977: "Flächenbrand|Grass on fire",
    978: "Flugzeugunglück|Aircraft accident",
    979: "Zugunglück|Train accident",
    1001: "Gefährliche Straßenverhältnisse(, ab Q00 m Höhe)|Dangerous driving conditions(, above Q00 m)",
    1002: "Aquaplaning-Gefahr|Risk of aquaplaning",
    1004: "Schlamm auf der Straße|Muddy road",
    1005: "Laub auf der Straße|Fallen leaves",
    1006: "Eisglätte(, ab Q00 m Höhe)|Icy road(, above Q00 m)",
    1007: "Gefahr von Eisglätte(, ab Q00 m Höhe)|Road may be icy(, above Q00 m)",
    1008: "Glatteis(, ab Q00 m Höhe)|Invisible ice(, above Q00 m)",
    1009: "Eisregen(, ab Q00 m Höhe)|Rain turning to ice(, above Q00 m)",
    1010: "Nass und glatt(, ab Q00 m Höhe)|Wet with ice(, above Q00 m)",
    1011: "Schneematsch(, ab Q00 m Höhe)|Melting snow(, above Q00 m)",
    1013: "Festgefahrener Schnee(, ab Q00 m Höhe)|Compacted snow(, above Q00 m)",
    1014: "Neuschnee(, ab Q00 m Höhe)|New snow(, above Q00 m)",
    1015: "Tiefer Schnee(, ab Q00 m Höhe)|Thick snow(, above Q00 m)",
    1016: "Schneeverwehungen(, ab Q00 m Höhe)|Drifting snow(, above Q00 m)",
    1024: "Fahrbahn wieder besser|Road surface better again",
    1041: "Wasser auf der Fahrbahn|Water on the road",
    1042: "Sand auf der Fahrbahn|Sand on the road",
    1043: "Rollsplitt|Loose stones",
    1044: "Ölspur|Oil on the surface",
    1045: "Kraftstoff auf der Fahrbahn|Fuel on the road",
    1050: "Gefahr von Glatteis(, ab Q00 m Höhe)|Risk of invisible ice(, above Q00 m)",
    1065: "Straßenverhältnisse wieder besser|Driving conditions better again",
    1067: "Große Tiere auf der Fahrbahn|Big animals on the road",
    1068: "Tierherde auf der Fahrbahn|Herd on the road",
    1070: "Schnee geräumt|Road free of snow",
    1079: "Temperatur fällt schnell(, auf Q)|Temperature dropping fast(, to Q)",
    1080: "Große Hitze(, bis Q)|Very hot(, up to Q)",
    1081: "Strenge Kälte(, Q)|Very cold(, Q)",
    1083: "Temperatur(, Q)|Temperature(, Q)",
    1084: "Hausbrand|Building on fire",
    1085: "Waldbrand|Woodland on fire",
    1086: "Fahrzeug steckt unter Brücke fest|Vehicle wedged under a bridge",
    1104: "Schneefall(, Q)|Snow(, Q)",
    1106: "Hagel(, Sicht Q)|Hailstones(, visibility Q)",
    1107: "Schneeregen(, Sicht Q)|Snow and rain(, visibility Q)",
    1108: "Gewitter(, Sicht Q)|Thunder and lightning(, visibility Q)",
    1114: "Schauer(, Sicht Q)|Rain showers(, visibility Q)",
    1115: "Strenger Frost|Hard frost",
    1116: "Frost|Frosty",
    1126: "Wetter wieder besser|Weather better again",
    1128: "Wintersturm(, Sicht Q)|Snow and storm(, visibility Q)",
    1130: "Schneesturm(, Sicht Q)|Snowstorm(, visibility Q)",
    1190: "Starker Smog|Heavy smog",
    1201: "Tornados|Whirlwinds",
    1202: "Orkan(, Q)|Hurricane winds(, Q)",
    1203: "Stürmischer Wind(, Q)|Gale(, Q)",
    1204: "Sturm(, Q)|Storm(, Q)",
    1209: "Windböen(, Q)|Gusts of wind(, Q)",
    1210: "Seitenwind(, Q)|Wind from the side(, Q)",
    1213: "Wind lässt nach|Wind dropping",
    1307: "Nebelfelder(, Sicht Q)|Fog in places(, visibility Q)",
    1308: "Gefrierender Nebel(, Sicht Q)|Fog and ice(, visibility Q)",
    1309: "Rauch(, Sicht Q)|Smoke(, visibility Q)",
    1310: "Staub in der Luft(, Sicht Q)|Dust in the air(, visibility Q)",
    1313: "Sicht wieder besser|Visibility better again",
    1318: "Schlechte Sicht(, Q)|Poor visibility(, Q)",
    1319: "Sicht unter 30 m|Visibility below 30 m",
    1320: "Sicht unter 50 m|Visibility below 50 m",
    1321: "Sicht unter 100 m|Visibility below 100 m",
    1325: "Blendgefahr durch tiefe Sonne|Dazzling low sun",
    1332: "Smogalarm|Smog alarm",
    1345: "Nebel löst sich auf|Fog lifting",
    1458: "Radrennen|Cycling race",
    1459: "Fußballspiel|Football game",
    1461: "Marathonlauf|Marathon run",
    1469: "Messe|Trade show",
    1472: "Personen auf der Fahrbahn|People on the road",
    1473: "Kinder auf der Fahrbahn|Children on the road",
    1474: "Radfahrer auf der Fahrbahn|Cyclists on the road",
    1482: "Gefahr durch Personen auf der Fahrbahn|Danger, people on the road",
    1483: "Gefahr durch Kinder auf der Fahrbahn|Danger, children on the road",
    1484: "Gefahr durch Radfahrer auf der Fahrbahn|Danger, cyclists on the road",
    1496: "Verkehrsstörung beendet|Disruption over",
    1498: "Polizeieinsatz|Police operation",
    1516: "Bombendrohung|Bomb threat",
    1584: "Verkehr wieder normal|Traffic back to normal",
    1596: "Konzert|Music event",
    1602: "Bis 15 Minuten Zeitverlust|Delay up to 15 min",
    1603: "Bis 30 Minuten Zeitverlust|Delay up to 30 min",
    1604: "Bis 1 Stunde Zeitverlust|Delay up to 1 h",
    1605: "Bis 2 Stunden Zeitverlust|Delay up to 2 h",
    1606: "Mehrere Stunden Zeitverlust|Delay of several hours",
    1607: "Zeitverlust erwartet(, Q)|Delay likely(, Q)",
    1608: "Großer Zeitverlust(, Q)|Serious delay(, Q)",
    1621: "Bis 5 Minuten Zeitverlust|Delay up to 5 min",
    1622: "Bis 10 Minuten Zeitverlust|Delay up to 10 min",
    1623: "Bis 20 Minuten Zeitverlust|Delay up to 20 min",
    1624: "Bis 25 Minuten Zeitverlust|Delay up to 25 min",
    1625: "Bis 40 Minuten Zeitverlust|Delay up to 40 min",
    1626: "Bis 50 Minuten Zeitverlust|Delay up to 50 min",
    1627: "Bis 90 Minuten Zeitverlust|Delay up to 90 min",
    1628: "Bis 3 Stunden Zeitverlust|Delay up to 3 h",
    1629: "Bis 4 Stunden Zeitverlust|Delay up to 4 h",
    1630: "Bis 5 Stunden Zeitverlust|Delay up to 5 h",
    1631: "Sehr großer Zeitverlust(, Q)|Very serious delay(, Q)",
    1632: "Zeitverlust unbekannter Dauer|Delay of unknown length",
    1648: "Kein Zeitverlust mehr|Delay over",
    1650: "Zeitverlust möglich(, Q)|Delay possible(, Q)",
    1701: "Falschfahrer|Wrong-way driver",
    1702: "Warnung vor Fahrzeug aufgehoben|Vehicle warning over",
    1704: "Rücksichtsloser Fahrer|Dangerous driver",
    1706: "Einsatzfahrzeuge unterwegs|Emergency vehicles on the move",
    1710: "Fahrzeug verliert Gegenstände|Vehicle losing objects",
    1712: "Straße geräumt|Road is clear",
    1731: "Gefahr durch Schwertransport|Danger, oversize load",
    1732: "Gefahr durch überbreites Fahrzeug|Danger, very wide load",
    1734: "Gefahr durch langsames Fahrzeug|Danger, slow vehicle",
    1752: "Überbreites Fahrzeug|Very wide load",
    1753: "Überlanges Fahrzeug|Very long load",
    1754: "Langsames Fahrzeug|Slow-moving vehicle",
    1762: "Schwertransport beendet|Oversize load has gone",
    1766: "Militärkolonne|Military convoy on the move",
    1802: "Notrufsäulen ausgefallen|Emergency phones out",
    1840: "Wechselanzeigen ausgefallen|Message signs out",
    1849: "Tunnellüftung ausgefallen|Tunnel ventilation out",
    1851: "Breite begrenzt(, Q)|Width limited(, Q)",
    1861: "Höhe begrenzt(, Q)|Height limited(, Q)",
    1871: "Achslast begrenzt(, Q)|Axle load limited(, Q)",
    1872: "Gesamtgewicht begrenzt(, Q)|Total weight limited(, Q)",
    1881: "Länge begrenzt(, Q)|Length limited(, Q)",
    1903: "Parkhaus voll|Car park has no spaces",
    1904: "Alle Parkhäuser voll|All car parks have no spaces",
    1915: "Testmeldung|Test message",
    1918: "Parkplatz voll|No spaces left",
    1971: "Polizei regelt den Verkehr|Police controlling traffic",
    1974: "Einsatzfahrzeuge durchlassen|Let emergency vehicles through",
    1976: "Überholverbot|Overtaking not allowed",
    1983: "Stromausfall|Power cut",
    1998: "Gefahr an der Ausfahrt|Danger at the exit",
    2030: "Meldung aufgehoben|Message withdrawn",
    2041: "Keine Meldungen|No messages",
    2043: "Straße gestreut|Road has been gritted",
    2045: "Stellenweise Schnee|Snow in places",
}

_SUPPLEMENTS = {  # supplementary information of longer messages
    2: "Beschilderung folgen|Follow the signs",
    3: "Umleitung folgen|Follow the diversion",
    4: "Umleitung eingerichtet|Diversion set up",
    5: "Keine Umleitung möglich|No diversion possible",
    12: "Vorsichtig fahren|Drive with care",
    13: "Abstand halten|Keep your distance",
    17: "Nicht überholen|Do not overtake",
    18: "Licht einschalten|Switch on your lights",
    24: "Winterausrüstung empfohlen|Winter equipment advised",
    25: "Schneeketten empfohlen|Snow chains advised",
    26: "Schneekettenpflicht|Snow chains required",
    27: "Links halten|Keep left",
    28: "Rechts halten|Keep right",
    30: "Standstreifen nicht befahren|Keep off the hard shoulder",
    31: "In der Gegenrichtung|In the other direction",
    33: "Auf der Überholspur|On the overtaking lane",
    35: "Auf der rechten Spur|On the right lane",
    36: "Auf der mittleren Spur|On the middle lane",
    37: "Auf der linken Spur|On the left lane",
    39: "Polizei regelt den Verkehr|Police controlling traffic",
    40: "Polizei vor Ort|Police on site",
    42: "Bergungsarbeiten|Recovery under way",
    47: "Erhöhte Unfallgefahr|Higher risk of accidents",
    48: "Auf Brücken|On bridges",
    91: "Gefahr|Danger",
    94: "Rettungskräfte vor Ort|Emergency services on site",
    95: "Verkehr wird vorbeigeleitet|Traffic guided past",
    104: "Langsamer fahren|Slow down",
    105: "Tempolimit beachten|Keep to the speed limit",
    111: "Äußerst vorsichtig fahren|Drive with great care",
    112: "Vorsichtig heranfahren|Approach carefully",
    118: "Warnblinker einschalten|Switch on hazard lights",
    122: "Einsatzfahrzeuge durchlassen|Let emergency vehicles through",
    123: "Rettungsgasse bilden|Form an emergency corridor",
    131: "Rechte Spur benutzen|Take the right lane",
    132: "Linke Spur benutzen|Take the left lane",
    146: "Auf dem Standstreifen|On the hard shoulder",
    148: "Auf der Gegenfahrbahn|On the other carriageway",
    161: "In Tunneln|In tunnels",
    165: "Hinter einer Kurve|Beyond a bend",
    166: "Hinter einer Kuppe|Beyond a hilltop",
    174: "Wegen Ferienverkehr|Because of holiday traffic",
    214: "Tagsüber|By day",
    216: "Nachts|At night",
    217: "Bis auf Weiteres|Until further notice",
    241: "Im Baustellenbereich|Within the road works",
}

_ICON_CLASSES = {  # id (high byte: warning sign shown by the unit) -> headline in the message list
    0x100: "Unfall|Accident",
    0x101: "Gefahr auf der Fahrbahn|Danger on the road",
    0x102: "Gefährliches Fahrzeug|Dangerous vehicle",
    0x103: "Zwischenfall|Incident",
    0x104: "Gefahr|Danger",
    0x105: "Sicherheitslage|Security situation",
    0x106: "Überschwemmung|Flooding",
    0x107: "Schlechte Fahrbahn|Damaged road",
    0x108: "Eingeschränkt befahrbar|Restricted road",
    0x109: "Sondertransport|Exceptional load",
    0x200: "Bauarbeiten|Road works",
    0x300: "Stockender Verkehr|Queues",
    0x301: "Stau|Stationary traffic",
    0x400: "Dichter Verkehr|Heavy traffic",
    0x500: "Weniger Fahrspuren|Fewer lanes",
    0x600: "Niederschlag|Rain or snow",
    0x700: "Glätte|Slippery road",
    0x701: "Temperatur|Temperature",
    0x800: "Sturm|Strong wind",
    0xE00: "Gesperrt|Road closed",
    0xE01: "Ausfahrt gesperrt|Exit closed",
    0xE02: "Einfahrt gesperrt|Entry closed",
    0xE03: "Unpassierbar|Impassable",
    0x1000: "Falschfahrer|Wrong-way driver",
    0x1100: "Meldung aufgehoben|Message withdrawn",
    0x1400: "Zeitverlust|Delay",
    0x1402: "Zeitverlust erwartet|Delay likely",
}

_CLASS_ICONS = {  # update class -> icon class, unless the kind of event says more
    1: 0x400, 3: 0x100, 4: 0x103, 5: 0x500, 6: 0x108, 7: 0xE01, 8: 0xE02, 11: 0x200, 12: 0x104, 13: 0x101,
    14: 0x700, 15: 0x701, 16: 0x600, 17: 0x800, 19: 0x105, 20: 0x1400, 23: 0x102, 24: 0x109, 25: 0x104, 34: 0x700,
    36: 0x800, 38: 0x1402,
}  # fmt: skip
_CLOSED_EVENTS = frozenset({16, 24, 25, 26, 27, 28, 401, 402, 405, 469, 470, 664, 665, 799, 925})
_CLEARED_EVENTS = frozenset(
    {40, 88, 126, 127, 135, 141, 333, 395, 396, 466, 467, 624, 630, 631, 633, 634, 635, 636, 657, 658, 659, 660, 662,
     663, 680, 800, 854, 898, 970, 1024, 1065, 1069, 1070, 1071, 1126, 1213, 1313, 1345, 1496, 1584, 1648, 1702,
     1711, 1712, 1762, 1769, 1770, 1771}
)  # fmt: skip

# Attributes of the public Alert-C event list, one group per line:
# quantifier type (- = none)/directions, duration (1 = D, 2 = (D), 3 = L, 4 = (L)), urgency, nature/update class
_EVENT_ATTRIBUTES = """\
-/111-/1 1 70-73 101-106 129-130 139-140 410-416 423-429 431 434 438-444 451-457 459 462 495 497-498 576-582 589-595
  604-605 607-608 614-615 617-618 626 654 656 928-929 931-932 1517-1518 1520-1521 1531-1532 1534-1535 1545-1546
  1548-1549 1571-1572 1574-1575 1820-1821 1823-1824
4/111-/1 2 108-113 115-120 131-134 138
-/121-/4 11
0/111-/3 12
-/111-/5 16 402 511-512 646 679 925 957 969 982
-/110-/9 20 661 1976 1985 2013
-/130-/9 22-23 493 1972 1978
-/131-/9 24-25 405 469 949
-/111-/6 26-27 486-491 676
-/111-/9 28 470 1527 1541 1555 1559 1563 1567 1580
-/120-/9 36-37 662 1971 1979
7/230F/39 39
-/240-/9 40 635-636 1854
0/130-/5 41 51 500-503 514-516 601-603 736-741 743-745 776-778 951-953
0/111-/5 42 240-246 303-309 323-329 369-374 507-509 520 835-839 926 980 1021
0/130-/11 52-53 701-702 704-705 707 802-803 815-817 821-823
-/110F/2 55 57 123 598 611 621 935 1524 1538 1552 1578 1827
-/111F/2 56 107 114 121 430 432 458 460 596 609 619 933 1522 1536 1550 1576 1825
0/111-/12 61 63 359 901-902 906 927 981 1700
0/210-/12 62
-/211-/12 64 909-910 979 985-986 989 991 1031-1033
-/110-/1 74-76 597 600 610 613 620 623 934 937 1495 1523 1526 1537 1540 1551 1554 1577 1579 1826 1829
-/130F/32 80 84-87
-/131F/32 81 83
0/130F/32 82
-/140F/32 88
-/000S/32 89
5/110-/20 91 247 310 330 375 388 747 780 840 843 846 849 939 958 962 966 1027 1489 1528 1542 1556 1560 1568 1581 1601
  1609 1642-1643 1759 1817 1830 1858 1868 1876 1880
4/110-/1 122 125 136-137 142-143
4/120-/1 124
-/120-/1 126-127 135 599 612 622 936 1525 1539 1553 1584 1586 1828
-/000S/1 128
-/120-/3 141 333
5/111-/20 200 249 275 277 312 332 377 390 435 437 463 465 749 782 842 845 848 851 960 964 968 1029 1486 1544 1558 1562
  1564 1570 1583 1608 1740-1741 1756 1758 1761 1819 1832 1870 1878 1885
0/120-/3 201 209 213 337 342-343 345
0/121-/3 202-207 335-336 338-341 351 378 392
0/120-/1 208 238 301 321 544 554 564 574 733 773 791 1815
0/110-/12 210 905
0/120-/4 211-212 214 346
0/111-/1 215-234 250-269 278-297 313-317 348-350 352-354 356-358 360-364 379-383 417-422 445-450 496 499 521-540
  546-550 556-560 566-570 583-588 606 616 651-653 655 710-729 750-769 783-787 812-814 818-820 825-829 831 834 930 1519
  1533 1547 1573 1807-1811 1822
0/111F/2 235 270 298 318 365 541 551 561 571 730 770 788 830 832 1812
0/110-/1 236 239 271 274 299 302 319 322 366 368 385 387 542 545 552 555 562 565 572 575 731 734 771 774 789 792 1813
  1816
0/110F/2 237 272 300 320 367 543 553 563 573 732 772 790 1814
5/110F/20 248 311 331 376 748 781 841 844 847 850 959 963 1028 1490 1543 1557 1582 1607 1650 1757 1760 1818 1831 1869
  1877 1884
5/111F/20 276 436 464 940 967 1487 1529 1561 1565 1569
-/000S/3 334
-/110-/3 344
0/110-/24 347 1751-1755 1764 1766
0/121-/1 355 833
-/111-/3 391
0/121-/4 393-394
-/120-/4 395-396
-/111-/4 397 1034 1066
-/000S/8 399
-/131-/5 401 956
8/131-/9 403-404 494
0/131-/8 406 471
0/131-/7 407 474
-/131-/7 408 478
-/130-/7 409
-/121-/1 433 461
-/140-/7 466 633
-/120-/5 467 631 657
-/000S/9 468
0/111-/8 472
-/111-/8 473 1999
0/111-/7 475
-/111-/7 476-477 485 1998
-/131-/6 479-484
-/231-/9 492 627-629 938 943 945 993 995 1338
-/130-/5 504-506 518 630 637-641 664 678
-/110-/5 510 642-645
-/230-/5 513 517 519 665 954
-/140-/5 624 658
-/000S/5 625
-/140-/8 632
-/140-/6 634 663
0/130-/10 647 671
0/131-/10 648 650
0/111-/10 649
0/110-/10 659
-/140-/9 660 680
-/211-/5 666 961 965 987
-/000S/6 672
-/000S/7 673
0/110-/23 675 1765
0/111F/23 681
0/110-/11 703
0/110-/13 706 857 859
0/230-/11 708-709 806-809
0/131-/5 735
0/230-/5 742 746 775 779
0/110-/5 793-798 1022-1023
0/231-/5 799
-/140-/11 800 853
-/000S/11 801
0/111-/23 804 1705-1706 1736
0/131-/11 805
-/240-/11 810-811 855
0/111-/13 824 858 860
-/111-/13 852 856 1498-1499 1991
-/120-/11 854
-/230-/13 861
-/231-/13 862
-/212-/13 897
-/240-/12 898 970
-/220-/12 899
-/211F/12 900
-/120-/12 903 1712
-/210-/12 904 919-921 973 977 1084 1086
-/230-/12 907 911-915 942 946 948 950 974-976
-/231-/12 908 978 990 992 994 997-1000 1030 1085 1090
-/230-/14 916 1004-1005 1042-1043 1054 1165-1166
-/130-/12 917 955
0/230-/12 918 944
-/010-/13 922
-/221-/13 923
-/110-/4 924
5/131-/20 941 1488 1491 1530 1566 1631
-/231-/5 947
-/000S/12 971
-/210F/12 972
-/111-/12 983 988 1709
-/121-/12 984
0/231-/12 996
0/211-/14 1001 1009 1019 1035-1038 1064
-/211-/14 1002 2044-2045
0/231-/14 1003 1008 1010 1014 1020 1047-1048 1050 1060-1062
0/230-/14 1006-1007 1012-1013 1015-1016 1018
0/210-/14 1011 1039-1040
-/130-/14 1017 1044
-/120-/14 1024
-/000S/14 1025
-/131-/12 1026
-/210-/14 1041
-/110-/14 1045 2043
0/230F/34 1046 1053 1143
0/231F/34 1049 1051-1052
-/231-/14 1055-1056 1059
-/131-/14 1057
-/111-/14 1058
8/211-/14 1063
-/240-/14 1065 1069-1070
-/210-/13 1067-1068 1472-1474
-/240F/34 1071
-/000S/34 1072
0/211F/14 1073-1074
0/231F/14 1075
6/230-/15 1079-1081 1083
-/230-/15 1082 1115-1116
10/211-/16 1101-1104 1110
10/210-/16 1105 1109 1111-1113
2/210-/16 1106-1108 1114 1135-1137 1309-1310 1318 1323-1324 1340
3/230F/33 1117-1125 1152-1160 1306 1316
-/220-/16 1126 1345-1346
-/000S/15 1127
2/211-/16 1128 1130 1132 1134 1301 1304 1307-1308 1312 1322 1326 1337
3/231F/33 1129 1131 1133 1151 1315 1317 1327
-/240F/33 1138 1140-1141
-/000S/33 1139
10/211F/16 1170-1171
-/210F/16 1172 1179
2/211F/16 1173-1174 1176-1178
2/210F/16 1175
-/240-/16 1180 1313
-/230-/17 1190-1191
-/211-/17 1201
4/231-/17 1202-1204
4/230-/17 1205 1209-1211
4/230F/36 1206-1207 1254-1255
-/230F/36 1208
4/231-/9 1212
-/240-/17 1213
-/000S/17 1214
-/241-/9 1215
-/240F/36 1216 1218 1256
-/221-/17 1217
-/000S/36 1219
3/231F/36 1251
4/231F/36 1252-1253
2/231F/33 1300
-/211-/16 1302-1303 1319-1320
-/210-/16 1305 1321
3/230F/35 1311 1328-1331 1333-1336
-/000S/16 1314
-/110-/16 1325
-/230-/9 1332 1986
-/240F/35 1339
6/230F/37 1351-1357 1359-1362 1364-1365 1401-1407
-/000S/37 1358
-/230F/37 1408
-/210-/18 1449 1451 1453-1468 1470 1497 1502-1504 1506-1513 1592-1597
-/230-/18 1450 1452 1469 1501 1505 1590
-/211-/13 1471 1482-1484 2042
-/231-/18 1475
-/211-/19 1476 1480 1494 1516
-/230-/19 1477
-/231-/19 1478
-/222-/19 1479 1481
-/211-/9 1485 2046
-/220-/19 1492 1587
-/220-/18 1493 1496
-/212-/19 1500
-/211-/18 1514
-/210-/19 1515
-/000S/18 1585
-/240-/19 1588
-/000S/2 1589
-/240-/18 1591
-/110-/20 1602-1604 1610-1612 1621-1626 1632
-/111-/20 1605-1606 1613-1614 1627-1628
7/131-/21 1615 1655
7/130-/21 1616-1618 1644-1645
-/240-/21 1619 1660
-/000S/20 1620
-/131-/20 1629-1630
-/120-/21 1633
-/110-/21 1634
7/211-/21 1635 1637-1639 1649 1651 1661
7/210-/21 1636 1640-1641 1906
7/110F/22 1646-1647 1656 1901-1902
-/120-/20 1648
-/110F/21 1652
-/111F/20 1653
-/131F/20 1654
5/210-/21 1657-1658
-/210-/21 1659 1720 2021
5/110-/22 1662 1695
-/110F/20 1663
-/110-/18 1664
5/130F/38 1680 1683
-/131F/38 1681 1687-1689
5/131F/38 1682 1684-1686
-/240F/38 1690
-/000S/38 1691
5/110F/22 1696
0/222-/23 1701
-/221-/23 1702
-/000S/23 1703
0/121-/23 1704
0/112-/23 1707
0/122-/23 1708
-/121-/23 1710-1711
-/211-/21 1721 2022
0/111-/24 1731-1735 1737-1739 1767
-/120-/24 1762 1770
-/000S/24 1763
-/111-/23 1768
-/120-/23 1769
-/120-/13 1771
-/130F/39 1780
7/131F/39 1781
7/231F/39 1782-1786 1788
-/231F/39 1787
-/230F/39 1789
-/000S/39 1790
-/111-/25 1801 1838 1841 1850 1864
-/210-/25 1802-1803 1806 1847 1865 1983
0/210-/25 1804 1845
0/211-/25 1805 1846 1867 1875 1879
-/220-/25 1833-1836
-/000S/25 1837
-/110-/25 1839-1840 1842 1917
0/110-/25 1843-1844 1863
-/231-/25 1848
-/211-/25 1849 1866
9/140-/26 1851 1861
-/140-/26 1852 1862
-/220-/28 1855 1888-1900 1920 1925 1938
7/220-/28 1856
-/000S/26 1857
8/240-/26 1871-1872
-/240-/26 1873-1874 1882
9/240-/26 1881
-/000S/27 1883
-/210-/27 1886
-/230-/27 1887
3/211-/28 1903
3/221-/28 1904
1/220-/28 1905 1921
-/110-/31 1907
11/221-/29 1908
-/120S/29 1909
-/140S/29 1910
-/000S/29 1911
12/221-/29 1913
7/210-/30 1914 1916 1930 1951 1953
0/120-/31 1915
-/221-/28 1918
-/210F/28 1922
-/211F/28 1923
-/210-/28 1924 1993-1995
-/211-/28 1926
7/210-/27 1927
-/240-/27 1928
7/211F/29 1929 1931
-/211-/30 1932
7/210-/28 1934 1990
-/210-/30 1939 1952 1964-1967
-/240-/30 1940-1946
-/230-/30 1947-1950
7/210F/30 1954
-/220-/29 1955
-/220-/30 1956-1957
-/121-/9 1961 1973-1974 1977
-/130-/10 1962
-/120-/10 1963
8/111-/9 1975
8/110-/9 1980
8/211-/9 1981
-/130-/6 1982
7/231-/9 2000
-/131-/10 2006-2007
-/000S/4 2028
-/000S/10 2029
-/000S/13 2030
-/000S/35 2032
-/000S/19 2033
-/000S/21 2034
-/000S/22 2035
-/000S/28 2038
-/000S/30 2039
-/000S/31 2040
-/220S/31 2041 2047
"""

# Events that combine a cause with a traffic state: cause code, =event of the cause alone, state=event ...
_EVENT_COMPOSITES = """\
A2 =108 A1D=2 Z112=138 Z165=139 Z166=140
B1 =201 Z95=12 Z32=209 A1=215 A101=216 A102=217 A104=218 A106=219 A110=220 A1D=221 A2=222 A201=223 A202=224 A204=225
  A206=226 A210=227 A2D=228 A3=229 A301=230 A302=231 A304=232 A306=233 A310=234 A3E=235 A4=236 A4E=237 A5=238 A6=239
  C1=240 D8=241 D9=242 D10=243 D11=244 D12=245 D13=246 Q1=247 Q1E=248 Q2=249 A103=348 A203=349 A303=350 Z241=351
C1 =401 Z42=16 Z8=403 Z78=494
E1 =701 D50=51 A4F=82 A1=710 A101=711 A102=712 A104=713 A106=714 A110=715 A1D=716 A2=717 A201=718 A202=719 A204=720
  A206=721 A210=722 A2D=723 A3=724 A301=725 A302=726 A304=727 A306=728 A310=729 A3E=730 A4=731 A4E=732 A5=733 A6=734
  C1=735 D2=736 D3=737 D4=738 D5=739 D6=740 D7=741 E14=742 D15=743 D16=744 D17=745 D18=746 Q1=747 Q1E=748 Q2=749
  A103=812 A203=813 A303=814 Z214=815 Z215=816 Z216=817 Q1F=1683
E11 =803 Z146=52 Z147=53
C3 =469 A4F=83 A1=410 A101=411 A102=412 A104=413 A106=414 A110=415 A1D=416 A2=417 A201=418 A202=419 A204=420 A206=421
  A210=422 A2D=423 A3=424 A301=425 A302=426 A304=427 A306=428 A310=429 A3E=430 A4=431 A4E=432 A5=433 A6=434 Q1=435
  Q1E=436 Q2=437 A103=495 A203=496 A303=497 Q1F=1682
P1 =1501 A4F=84 A1=1517 A1D=1518 A2=1519 A2D=1520 A3=1521 A3E=1522 A4=1523 A4E=1524 A5=1525 A6=1526 C1=1527 Q1=1528
  Q1E=1529 Q2=1530 Q1F=1685
P2 =1502 A4F=85 A1=1531 A1D=1532 A2=1533 A2D=1534 A3=1535 A3E=1536 A4=1537 A4E=1538 A5=1539 A6=1540 C1=1541 Q1=1542
  Q1E=1543 Q2=1544
P6 =1506 A4F=86 A1=1545 A1D=1546 A2=1547 A2D=1548 A3=1549 A3E=1550 A4=1551 A4E=1552 A5=1553 A6=1554 C1=1555 Q1=1556
  Q1E=1557 Q2=1558
P49 =1494 A4F=87 A4=1495
Q1 =1601 Z71=91 Z8=1609 Z78=1642 Z79=1643
B8 =208 A1=250 A101=251 A102=252 A104=253 A106=254 A110=255 A1D=256 A2=257 A201=258 A202=259 A204=260 A206=261
  A210=262 A2D=263 A3=264 A301=265 A302=266 A304=267 A306=268 A310=269 A3E=270 A4=271 A4E=272 A6=274 Q1=275 Q1E=276
  Q2=277 A103=352 A203=353 A303=354 Z91=355
B10 =210 A1=278 A101=279 A102=280 A104=281 A106=282 A110=283 A1D=284 A2=285 A201=286 A202=287 A204=288 A206=289
  A210=290 A2D=291 A3=292 A301=293 A302=294 A304=295 A306=296 A310=297 A3E=298 A4=299 A4E=300 A5=301 A6=302 C2=303
  D8=304 D9=305 D10=306 D11=307 D12=308 D13=309 Q1=310 Q1E=311 Q2=312 A103=356 A203=357 A303=358 Z91=359
B11 =211 A1=313 A1D=314 A2=315 A2D=316 A3=317 A3E=318 A4=319 A4E=320 A5=321 A6=322 C2=323 D8=324 D9=325 D10=326
  D11=327 D12=328 D13=329 Q1=330 Q1E=331 Q2=332 Z91=393
B16 =337 A1=360 A1D=361 A2=362 A2D=363 A3=364 A3E=365 A4=366 A4E=367 A6=368 C2=369 D8=370 D9=371 D10=372 D12=373
  D13=374 Q1=375 Q1E=376 Q2=377 Z91=378
B22 =343 A1=379 A1D=380 A2=381 A2D=382 A3=383 A4=385 A6=387 Q1=388 Q2=390
C4 =470 A1=438 A101=439 A102=440 A104=441 A106=442 A110=443 A1D=444 A2=445 A201=446 A202=447 A206=449 A210=450 A2D=451
  A3=452 A301=453 A302=454 A304=455 A306=456 A310=457 A3E=458 A4=459 A4E=460 A5=461 A6=462 Q1=463 Q1E=464 Q2=465
  A103=498 A203=499 A303=626
D18 =517 D19=519 A1=576 A101=577 A102=578 A104=579 A106=580 A110=581 A1D=582 A2=583 A201=584 A202=585 A204=586
  A206=587 A210=588 A2D=589 A3=590 A301=591 A302=592 A304=593 A306=594 A310=595 A3E=596 A4=597 A4E=598 A5=599 A6=600
  D15=601 D16=602 D17=603 A103=654 A203=655 A303=656
D1 =500 A1=521 A101=522 A102=523 A104=524 A106=525 A110=526 A1D=527 A2=528 A201=529 A202=530 A204=531 A206=532
  A210=533 A2D=534 A3=535 A301=536 A302=537 A304=538 A306=539 A310=540 A3E=541 A4=542 A4E=543 A5=544 A6=545 A103=651
  A203=652 A303=653
D15 =514 A1=546 A1D=547 A2=548 A2D=549 A3=550 A3E=551 A4=552 A4E=553 A5=554 A6=555
D16 =515 A1=556 A1D=557 A2=558 A2D=559 A3=560 A3E=561 A4=562 A4E=563 A5=564 A6=565
D17 =516 A1=566 A1D=567 A2=568 A2D=569 A3=570 A3E=571 A4=572 A4E=573 A5=574 A6=575
D19 =518 A1=604 A1D=605 A2=606 A2D=607 A3=608 A3E=609 A4=610 A4E=611 A5=612 A6=613
C31 =492 Z84=628 Z85=629
E4 =704 A1=750 A101=751 A102=752 A104=753 A106=754 A110=755 A1D=756 A2=757 A201=758 A202=759 A204=760 A206=761
  A210=762 A2D=763 A3=764 A301=765 A302=766 A304=767 A306=768 A310=769 A3E=770 A4=771 A4E=772 A5=773 A6=774 E14=775
  D15=776 D16=777 D17=778 D18=779 Q1=780 Q1E=781 Q2=782 A103=818 A203=819 A303=820 Z214=821 Z215=822 Z216=823
E6 =706 A1=783 A1D=784 A2=785 A2D=786 A3=787 A3E=788 A4=789 A4E=790 A5=791 A6=792 D2=793 D3=794 D4=795 D5=796 D6=797
  D7=798 Z91=824
E12 =804 A1=825 A1D=826 A2=827 A2D=828 A3=829 A3E=830 A4=831 A4E=832 A5=833 A6=834 D2=835 D3=836 D4=837 D6=838 D7=839
E15 =806 Q1=840 Q1E=841 Q2=842
E16 =807 Q1=843 Q1E=844 Q2=845
E17 =808 Q1=846 Q1E=847 Q2=848
E18 =809 Q1=849 Q1E=850 Q2=851
F1 =901 Z91=902 C2=980 G20=981
F4 =905 Z91=906 C2=926 G20=927
F5 =907 Z91=908 A1=928 A1D=929 A2=930 A2D=931 A3=932 A3E=933 A4=934 A4E=935 A5=936 A6=937 C1=938 Q1=939 Q1E=940 Q2=941
  G20=942 Q1F=1684
F7 =911 C1=943 G20=944 Z91=992
F8 =913 C1=945 G20=946 Z91=998
F9 =914 C1=947 G20=948 Z91=999
F12 =917 C1=949 E14=950 D15=951 D16=952 D17=953 D18=954 G20=955 Z91=1026
F13 =918 C1=956 Q1=1027 Q1E=1028 Q2=1029 Z91=1030
F14 =919 C1=957 Q1=958 Q1E=959 Q2=960 Z91=1031
F15 =920 C1=961 Q1=962 Q1E=963 Q2=964 Z91=1032
F16 =921 C1=965 Q1=966 Q1E=967 Q2=968 Z91=1033
F18 =924 C1=969 Z91=1034
F2 =903 C2=982 G20=983 Z91=984
F3 =904 G20=985 Z91=986
F19 =973 C2=987 G20=988 Z91=989
F7D =912 C1=993 Z91=994
F21 =975 C1=995 G20=996 E14=997
G3 =1003 F2=1017 G11=1018 H10=1019 G23=1054
G11 =1012 C2=1020 D15=1021 D16=1022 D17=1023 C2E=1075
G28 =1047 Z48=1060
G16 =1035 Z8=1063 Z77=1064
H1 =1101 L803=1102 L805=1103 L8=1134
H6 =1109 L803=1110 L805=1111 L8=1136
H7 =1112 L810=1113 L8=1137
J5 =1205 Z81=1211
L2 =1304 H2F=1300 L810=1305 H2=1312
L1 =1301 L803=1302 L805=1303
P43 =1476 C1=1485 Q1=1486 Q1E=1487 Q2=1488
P44 =1477 Q1=1489 Q1E=1490 Q2=1491
P10 =1510 C1=1559 Q1=1560 Q1E=1561 Q2=1562
P42 =1475 C1=1563 Q1=1564 Q1E=1565 Q2=1566 Q1F=1686
P13 =1513 C1=1567 Q1=1568 Q1E=1569 Q2=1570
P15 =1515 A1=1571 A1D=1572 A2=1573 A2D=1574 A3=1575 A3E=1576 A4=1577 A4E=1578 A6=1579 C1=1580 Q1=1581 Q1E=1582 Q2=1583
  A5=1586
Q199 =1606 Z78=1614 Z78F=1687
Q6 =1617 Z8=1618 Z78=1644 Z79=1645
Q10 Z78=1646 Z79=1647 Z8=1902
S7 =1765 Z91=1736 Z128=1768
S1 =1751 Q1=1756 Q1E=1757 Q2=1758 Z17=1767
S5 =1755 Q1=1759 Q1E=1760 Q2=1761
T4 =1804 A1=1807 A1D=1808 A2=1809 A2D=1810 A3=1811 A3E=1812 A4=1813 A4E=1814 A5=1815 A6=1816 Q1=1817 Q1E=1818 Q2=1819
  Z91=1867
T6 =1806 A1=1820 A1D=1821 A2=1822 A2D=1823 A3=1824 A3E=1825 A4=1826 A4E=1827 A5=1828 A6=1829 Q1=1830 Q1E=1831 Q2=1832
T2 =1802 Z41=1865 Z126=1866
T5 =1805 Q1=1868 Q1E=1869 Q2=1870 Z91=1875
T14 =1845 Q1=1876 Q1E=1877 Q2=1878 Z91=1879
T16 =1847 Q1=1880 Q1E=1884 Q2=1885
"""


@dataclass(slots=True)
class TmcEvent:
    code: int
    quantifier: int | None
    directions: int
    duration: int
    urgency: int
    nature: str  # "-" information, "F" forecast, "S" silent
    update_class: int
    icon: int | None = None
    phrase: str = ""


def _composites() -> dict[int, tuple[str, str]]:
    """Return event -> (cause, traffic state)."""
    out: dict[int, tuple[str, str]] = {}
    cause = ""
    for word in _EVENT_COMPOSITES.split():
        state, equals, code = word.partition("=")
        if equals:
            out[int(code)] = cause, state
        else:
            cause = word
    return out


def _event_icon(event: TmcEvent, cause: str, state: str) -> int | None:
    if event.code == 1701:
        return 0x1000
    if event.nature == "S" or event.code in _CLEARED_EVENTS:
        return 0x1100
    if state in ("C1", "C2") or event.code in _CLOSED_EVENTS:
        return 0xE00
    if cause == "G16":
        return 0xE03
    if event.update_class == 1:
        if state.startswith("A1") or event.code in (*range(101, 107), 129, 130):
            return 0x301
        if state.startswith("A2") or cause == "A2" or event.code in (*range(109, 114), *range(131, 134)):
            return 0x300
    return _CLASS_ICONS.get(event.update_class)


def tmc_events() -> list[TmcEvent]:
    """Return all Alert-C events in the order of their codes."""
    events: dict[int, TmcEvent] = {}
    composites = _composites()
    rows = _EVENT_ATTRIBUTES.replace("\n  ", " ").splitlines()
    for attributes, *ranges in (row.split() for row in rows):
        quantifier, flags, update_class = attributes.split("/")
        for first, _, last in (r.partition("-") for r in ranges):
            for code in range(int(first), int(last or first) + 1):
                kind = None if quantifier == "-" else int(quantifier)
                event = TmcEvent(code, kind, *map(int, flags[:3]), flags[3], int(update_class))
                cause, state = composites.get(code, ("", ""))
                event.icon = _event_icon(event, cause, state)
                if code in _SINGLES:
                    event.phrase = _SINGLES[code]
                elif event.nature == "S":
                    event.phrase = "Meldung aufgehoben|Message withdrawn"
                elif cause in _CAUSES and (not state or state in _STATES):
                    texts = [_CAUSES[cause].split("|"), *([_STATES[state].split("|")] if state else [])]
                    event.phrase = "|".join(", ".join(words) for words in zip(*texts))
                else:
                    event.phrase = _CLASS_PHRASES[event.update_class]
                events[code] = event
    return [events[code] for code in sorted(events)]


def _quantifier_texts() -> list[dict[int, str]]:
    """Return the value texts of the 13 quantifier types of ISO 14819-1; 5-bit types send 0 for value 32."""
    minutes = {q: 5 * q for q in range(1, 11)}
    hours = {q: q - 10 if q <= 22 else 6 * (q - 20) for q in range(11, 33)}
    many = [1, 2, 3, 4, *range(10, 101, 10), *range(150, 1001, 50)]
    tenths = {q: q / 10 if q <= 100 else 10 + (q - 100) / 2 for q in range(1, 241)}
    numbers = {q: str(q if q <= 28 else 2 * q - 28) for q in range(1, 33)}
    durations = {q: f"bis {m} Min.|up to {m} min" for q, m in minutes.items()}
    durations.update((q, f"bis {h} Std.|up to {h} h") for q, h in hours.items())
    return [
        {q % 32: text for q, text in numbers.items()},
        {q % 32: str(value) for q, value in enumerate(many, 1)},
        {q: f"unter {10 * q} m|below {10 * q} m" for q in range(1, 31)},
        {q % 32: f"{5 * q} %" for q in range(21)},
        {q % 32: f"{5 * q} km/h" for q in range(1, 33)},
        {q % 32: text for q, text in durations.items()},
        {q: f"{q - 51} °C" for q in range(1, 102)},
        {q: f"{(q - 1) // 6:02d}:{(q - 1) % 6}0" for q in range(1, 145)},
        {q: f"{tenths[q]:.1f} t" for q in range(1, 201)},
        {q: f"{tenths[q]:.1f} m" for q in range(1, 241)},
        {q: f"{q} mm" for q in range(1, 256)},
        {q: f"{(875 + q) / 10:.1f} MHz" for q in range(1, 205)},
        {q: f"{144 + 9 * q if q <= 15 else 387 + 9 * q} kHz" for q in range(1, 136)},
    ]


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

_ROAD_RANK = {"motorway": 0, "trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4}


_TEXT_FIELDS = ("name", "second", "ref", "exit_ref", "street")
_CODE_FIELDS = ("negative", "positive", "linear", "area")


def _merged(locations: Iterable[TmcLocation]) -> dict[tuple[int, int, int], TmcLocation]:
    """Join the entries of one code: OSM tags a junction on both carriageways, a list knows all names."""
    out: dict[tuple[int, int, int], TmcLocation] = {}
    spots: dict[tuple[int, int, int], list[tuple[float, float]]] = {}
    for loc in locations:
        key = (loc.cid, loc.table, loc.code)
        known = out.get(key)
        if known is None:
            known = out[key] = replace(loc)
        elif known.kind == loc.kind:
            for attr in (*_TEXT_FIELDS, *_CODE_FIELDS, "urban"):
                setattr(known, attr, getattr(known, attr) or getattr(loc, attr))
            if not known.type:
                known.type, known.subtype = loc.type, loc.subtype
        else:  # contradicting tags, the first one stays
            continue
        if loc.kind == "P" and loc.lon is not None and loc.lat is not None:
            spots.setdefault(key, []).append((loc.lon, loc.lat))
    for key, points in spots.items():
        out[key].lon, out[key].lat = (sum(axis) / len(points) for axis in zip(*points))
    return out


def _add_roads(points: list[TmcLocation], roads: Iterable[RoadFeature]) -> None:
    """Set the road number, or else the street, of OSM points from the road they lie on."""
    wanted: dict[tuple[int, int], list[TmcLocation]] = {}
    for loc in points:
        if loc.lon is not None and loc.lat is not None and not loc.ref:
            wanted.setdefault((round(loc.lon * 1e6), round(loc.lat * 1e6)), []).append(loc)
    best: dict[int, tuple[int, RoadFeature]] = {}
    for road in roads if wanted else ():
        if not (road.ref or road.name) or road.highway.endswith("_link"):
            continue
        rank = _ROAD_RANK.get(road.highway, 5) + (0 if road.ref else 10)
        for lon, lat in road.coords:
            for loc in wanted.get((round(lon * 1e6), round(lat * 1e6)), ()):
                if rank < best.get(id(loc), (99, road))[0]:
                    best[id(loc)] = rank, road
    for loc in points:
        if id(loc) in best:
            road = best[id(loc)][1]
            loc.ref = road.ref
            if not road.ref:
                loc.street = loc.street or road.name


def _road_key(ref: str | None) -> str:
    return (ref or "").split(";")[0].replace(" ", "").upper()


def osm_locations(dataset: OsmDataset) -> list[TmcLocation]:
    """Return the locations of the OSM tags, one per code, with the roads they belong to."""
    raw = [replace(loc) for loc in dataset.tmc]
    _add_roads([loc for loc in raw if loc.kind == "P"], dataset.roads)
    locations = _merged(raw)
    by_ref: dict[tuple[int, int, str], set[int]] = {}
    for (cid, table, code), loc in locations.items():
        if loc.kind == "L" and loc.ref:
            by_ref.setdefault((cid, table, _road_key(loc.ref)), set()).add(code)
    for loc in locations.values():
        if loc.kind == "P" and not loc.linear:
            codes = by_ref.get((loc.cid, loc.table, _road_key(loc.ref)), set())
            if len(codes) == 1:  # several segments: the tags do not say which one
                (loc.linear,) = codes
    refs: dict[tuple[int, int, int], set[str]] = {}
    for loc in locations.values():
        if loc.kind == "P" and loc.linear and loc.ref:
            refs.setdefault((loc.cid, loc.table, loc.linear), set()).add(loc.ref)
    for key, found in refs.items():  # many segments have no number of their own, but their points lie on a road
        if key in locations and not locations[key].ref and len(found) == 1:
            (locations[key].ref,) = found
    _add_own_roads(locations)
    return list(locations.values())


def _add_own_roads(locations: dict[tuple[int, int, int], TmcLocation]) -> None:
    """Add a road for the points whose road has no code: the unit heads a message with the road of its point."""
    codes: dict[tuple[int, int, str], int] = {}
    for loc in [x for x in locations.values() if x.kind == "P" and x.linear == 0 and (x.ref or x.street)]:
        key = (loc.cid, loc.table, _road_key(loc.ref) or loc.street or "")
        if key not in codes:
            if len(codes) == len(OWN_ROAD_CODES):
                continue  # points on already-assigned roads still get linked; further distinct roads omit road header
            codes[key] = OWN_ROAD_CODES[len(codes)]
            road = TmcLocation(loc.cid, loc.table, codes[key], "L", ref=loc.ref, street=loc.street)
            road.type = 1
            locations[loc.cid, loc.table, road.code] = road
        loc.linear = codes[key]


# ---------------------------------------------------------------------------
# Location code lists (ISO 14819-3), supplied by the user
# ---------------------------------------------------------------------------

_LIST_COLUMNS = {  # attribute -> column names without case and punctuation
    "code": ("LCD", "LOCATIONCODE", "LOCCODE", "LCODE"),
    "class": ("CLASS",),
    "type": ("TCD", "TYPE", "LOCTYPE"),
    "subtype": ("STCD", "SUBTYPE", "LOCSUBTYPE"),
    "ref": ("ROADNUMBER", "ROADNO"),
    "street": ("ROADNAME", "RNID"),
    "name": ("N1ID", "NID", "FIRSTNAME", "NAME1", "NAME"),
    "second": ("N2ID", "SECONDNAME", "NAME2"),
    "area": ("POLLCD", "AREAREFERENCE", "AREAREF"),
    "road": ("ROALCD",),
    "linear": ("SEGLCD", "LINEARREFERENCE", "LINEARREF"),
    "negative": ("NEGOFFLCD", "NEGATIVEOFFSET", "NEGOFFSET"),
    "positive": ("POSOFFLCD", "POSITIVEOFFSET", "POSOFFSET"),
    "exit_ref": ("JUNCTIONNUMBER", "EXITNUMBER"),
    "urban": ("URBAN",),
    "lon": ("XCOORD", "XKOORD", "LONGITUDE", "LON"),
    "lat": ("YCOORD", "YKOORD", "LATITUDE", "LAT"),
    "cid": ("CID", "COUNTRYID"),
    "table": ("TABCD", "TABLECODE", "TABLE"),
}


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _list_rows(raw: bytes) -> Iterator[dict[str, str]]:
    """Yield the rows of one file of a list, keyed by the attributes of _LIST_COLUMNS."""
    text = _decode(raw)
    head = text.partition("\n")[0]
    delimiter = max(";\t,", key=head.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header = [re.sub(r"[^A-Z0-9]", "", column.upper()) for column in next(reader, [])]
    columns = {}
    for attr, names in _LIST_COLUMNS.items():
        found = next((header.index(name) for name in names if name in header), None)
        if found is not None:
            columns[attr] = found
    for row in reader:
        yield {attr: row[i].strip() for attr, i in columns.items() if i < len(row)}


def _number(text: str | None) -> int:
    found = re.match(r"[+-]?\d+", text or "")
    return int(found[0]) if found else 0


def _degrees(text: str | None) -> float | None:
    """Return a finite WGS84 coordinate in degrees or, as usual in lists, in 1e-5 degrees."""
    try:
        value = float((text or "").replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    if abs(value) > 180:
        value /= 1e5
    return value if abs(value) <= 180 else None


def _list_location(row: dict[str, str], cid: int, table: int, kind: str = "") -> TmcLocation | None:
    """Convert one row; the class may be a column of its own or part of a type such as P1.3."""
    typed = re.match(r"([PLA]?)(\d*)(?:\.(\d+))?", row.get("type", "").upper())
    kind = (typed[1] if typed else "") or row.get("class", "").upper()[:1] or kind
    code = _number(row.get("code"))
    loc_cid = _number(row.get("cid")) or cid
    loc_table = _number(row.get("table")) or table
    if kind not in ("P", "L", "A") or not 0 < code <= MAX_TMC_CODE or not 1 <= loc_table <= 63 or loc_cid <= 0:
        return None
    loc = TmcLocation(loc_cid, loc_table, code, kind)
    if typed:
        loc.type = int(typed[2] or 0) & 0xFF
        loc.subtype = (int(typed[3]) if typed[3] else _number(row.get("subtype"))) & 0xFF
    for attr in _TEXT_FIELDS:
        setattr(loc, attr, row.get(attr) or None)
    for attr in _CODE_FIELDS:
        value = _number(row.get(attr)) or (_number(row.get("road")) if attr == "linear" else 0)
        setattr(loc, attr, value if 0 < value <= MAX_TMC_CODE else 0)
    loc.urban = _number(row.get("urban")) == 1
    if kind == "P":
        loc.lon, loc.lat = _degrees(row.get("lon")), _degrees(row.get("lat"))
        if loc.lon is None or loc.lat is None or (loc.lon == 0 and loc.lat == 0) or abs(loc.lat) > 90 or abs(loc.lon) > 180:
            loc.lon = loc.lat = None
    return loc


def _list_files(path: Path) -> dict[str, bytes]:
    suffixes = (".dat", ".csv", ".txt")
    if path.is_dir():
        return {p.name.upper(): p.read_bytes() for p in sorted(path.iterdir()) if p.suffix.lower() in suffixes}
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(suffixes)]
            return {n.rpartition("/")[2].upper(): archive.read(n) for n in names}
    return {path.name.upper(): path.read_bytes()}


def read_location_list(path: str | Path, cid: int = 58, table: int = 1) -> list[TmcLocation]:
    """Read a location code list: the exchange format (folder or ZIP with POINTS.DAT, ...) or one delimited table.

    Columns are found by their header, ``cid`` and ``table`` apply where a table has no such columns.
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"TMC location list not found: {path}")
    try:
        files = _list_files(path)
        out: list[TmcLocation] = []
        if "POINTS.DAT" in files:
            names: dict[tuple[int, str], str] = {}
            name_rows = csv.DictReader(io.StringIO(_decode(files.get("NAMES.DAT", b"")), newline=""), delimiter=";")
            for row in name_rows:
                names[_number(row.get("CID")), (row.get("NID") or "").strip()] = (row.get("NAME") or "").strip()
            offsets = {
                (_number(r.get("cid")), _number(r.get("table")), _number(r.get("code"))): r
                for file in ("POFFSETS.DAT", "SOFFSETS.DAT")
                for r in _list_rows(files.get(file, b""))
            }
            kinds = {"POINTS": "P", "ROADS": "L", "SEGMENTS": "L", "ADMINISTRATIVEAREA": "A", "OTHERAREAS": "A"}
            for file, kind in kinds.items():
                for row in _list_rows(files.get(f"{file}.DAT", b"")):
                    key = (_number(row.get("cid")), _number(row.get("table")), _number(row.get("code")))
                    row.update((k, v) for k, v in offsets.get(key, {}).items() if k in ("negative", "positive"))
                    for attr in ("name", "second", "street"):
                        if row.get(attr):
                            row[attr] = names.get((key[0], row[attr]), "")
                    if (loc := _list_location(row, cid, table, kind)) is not None:
                        out.append(loc)
        else:
            for raw in files.values():
                out.extend(loc for row in _list_rows(raw) if (loc := _list_location(row, cid, table)) is not None)
    except (zipfile.BadZipFile, zlib.error, csv.Error, RuntimeError, NotImplementedError) as exc:
        raise ValueError(f"Invalid TMC location list {path.name}: {exc}") from exc
    if not out:
        raise ValueError(
            f"No TMC locations found in {path.name}: expected POINTS.DAT, ... or a table with a header line"
        )
    roads = {(loc.cid, loc.table, loc.code): loc for loc in out if loc.kind == "L"}
    for loc in out:  # points and segments only refer to the road that has the number
        parent, depth = loc, 0
        while not loc.ref and loc.kind != "A" and depth < 4 and parent.linear:
            parent, depth = roads.get((loc.cid, loc.table, parent.linear), TmcLocation(0, 0, 0, "L")), depth + 1
            loc.ref = parent.ref
    return out


# ---------------------------------------------------------------------------
# Binary tables
# ---------------------------------------------------------------------------


@dataclass
class TmcBuildStats:
    locations: int = 0
    points: int = 0
    linears: int = 0  # roads and segments with a code
    own_roads: int = 0  # roads without a code that only name the road of a point, not part of the counts above
    areas: int = 0
    locations_by_table: dict[str, int] = field(default_factory=dict)  # "58:1" -> number of codes
    skipped: int = 0  # codes of unknown countries, or without a place or any text
    from_list: int = 0  # locations that a location code list supplied
    events: int = 0
    bytes: int = 0
    stretches: int = 0  # traced directed stretches for parcel frame 3 (map overlay & detours)
    frame3_parcels: int = 0  # number of map parcels (L0/L2/L4/L6) carrying TMC frame 3
    frame3_bytes: int = 0  # total bytes of TMC frame 3 across all map parcels


def _latin1(text: str) -> bytes:
    return " ".join(text.replace("\\", "/").split()).encode("latin-1", errors="replace")[:96]


class _Texts:
    """Text frame: every text once, with one variant per language of the unit."""

    LANGUAGES = 8  # English, German, French, Spanish, Italian, Dutch, Danish, Portuguese

    def __init__(self) -> None:
        self.data = bytearray()
        self.known: dict[tuple[bytes, ...], int] = {}

    def add(self, *variants: bytes) -> int:
        """Store a text (one variant, or one per language) and return its word offset."""
        if variants in self.known:
            return self.known[variants]
        offsets: dict[bytes, int] = {}
        body = bytearray()
        for text in variants:
            if text not in offsets:
                offsets[text] = 1 + self.LANGUAGES + len(body) // 2
                both = text + b"\\" + text + b"\0"  # for metric and for imperial units
                both += b"\0" * (len(both) % 2)
                body += struct.pack(">HH", len(both) // 2, 0) + both
        slots = [offsets[t] for t in (variants if len(variants) > 1 else variants * self.LANGUAGES)]
        at = self.known[variants] = len(self.data) // 2
        self.data += struct.pack(">9H", 1 + self.LANGUAGES + len(body) // 2, *slots) + body
        return at

    def name(self, text: str | None) -> int:
        return self.add(_latin1(text)) if text and text.strip() else NONE32

    def phrase(self, text: str) -> int:
        """Store "German|English"; the other languages show the English text."""
        german, _, english = text.partition("|")
        de, en = _latin1(german), _latin1(english or german)
        return self.add(en, de, *[en] * 6)

    def road(self, ref: str | None) -> int:
        """Store a road number, with the code of its sign where the unit has one."""
        ref = (ref or "").split(";")[0].strip()
        if ref.isascii() and (code := shield_code(ref)) is not None:
            return self.add(f"{code}\t{ref.replace(' ', '')}".encode("latin-1", errors="replace"))
        return self.name(ref)


def _geonum(deg: float) -> int:
    """Return degrees in 1/8 arc second in the upper 24 bits, bit 31 is the sign."""
    return (round(abs(deg) * 28800) | (deg < 0) << 23) << 8


def _road_type(loc: TmcLocation, linears: dict[int, TmcLocation]) -> int:
    if loc.kind == "A":
        return 0xFFFF
    letter = _road_key(loc.ref or (linears[loc.linear].ref if loc.linear in linears else None))[:1]
    return {"A": 0x0101, "B": 0x0102}.get(letter, 0x0500 if loc.urban or not letter else 0x0103)


_CLASS_NIBBLE = {"P": 4, "L": 8, "A": 0xC}
_DEFAULT_TYPES = {"P": (1, 11), "L": (3, 0), "A": (12, 0)}  # crossroads, segment, other area


def _location_tables(locations: list[TmcLocation], texts: _Texts) -> tuple[bytes, bytes, bytes, int]:
    """Return (blocks, records, details, number of blocks) of one country; locations are sorted by code."""
    codes = {loc.code for loc in locations}
    linears = {loc.code: loc for loc in locations if loc.kind == "L"}
    blocks, records, details = bytearray(), bytearray(), bytearray()
    for first in range(0, len(locations), BLOCK_LOCATIONS):
        block = locations[first : first + BLOCK_LOCATIONS]
        blocks += struct.pack(">HHHI", block[0].code, block[-1].code, len(block), 5 * first)
    for index, loc in enumerate(locations):
        kind, subtype = (loc.type, loc.subtype) if loc.type else _DEFAULT_TYPES[loc.kind]
        records += struct.pack(
            ">HBBHI", loc.code, kind, subtype, _CLASS_NIBBLE[loc.kind] << 12 | DETAIL_WORDS, DETAIL_WORDS * index
        )
        name = loc.name
        if loc.kind == "L" and not name and shield_code(loc.ref) is None:
            name = loc.ref or loc.street  # the list shows the ends of a road, but no number without a sign
        placed = loc.lon is not None and loc.lat is not None
        details += struct.pack(
            ">HHHIIHHIIHHIIIIIH",
            0 if loc.kind != "P" else 0x4000 if loc.urban else 0x8000,
            loc.area if loc.area in codes else 0,
            0xCCCC,
            texts.name(name),
            texts.name(loc.second),
            loc.linear if loc.linear in linears and loc.linear != loc.code else 0,
            0xCCCC,
            texts.road(loc.ref),
            texts.name(loc.street),
            loc.negative if loc.negative in codes else 0,
            loc.positive if loc.positive in codes else 0,
            texts.name(loc.exit_ref),
            NONE32,
            NONE32,
            _geonum(loc.lat) if placed else NONE32,  # type: ignore[arg-type]
            _geonum(loc.lon) if placed else NONE32,  # type: ignore[arg-type]
            _road_type(loc, linears),
        )
    return bytes(blocks), bytes(records), bytes(details), -(-len(locations) // BLOCK_LOCATIONS)


def _location_frame(tables: dict[tuple[int, int], list[TmcLocation]], texts: _Texts) -> bytes:
    """Build the frame with the countries, blocks, records and details of all location tables."""
    countries, blocks, records, details = bytearray(), bytearray(), bytearray(), bytearray()
    rds = {key: (TMC_COUNTRIES[key[0]][1], key[1]) for key in tables}
    for key in sorted(tables, key=rds.__getitem__):
        iso, cc, ecc = TMC_COUNTRIES[key[0]]
        part = _location_tables(tables[key], texts)
        name = texts.add(*(_latin1(n) for n in COUNTRIES[iso].names))
        countries += struct.pack(">BBBBI", cc, key[1], COUNTRIES[iso].code, ecc, len(blocks) // 2)
        countries += struct.pack(">HHI", part[3], 5, len(records) // 2)
        countries += struct.pack(">HHIII", len(tables[key]), 5, len(details) // 2, len(part[2]) // 2, name)
        blocks += part[0]
        records += part[1]
        details += part[2]
    at = 0x13 + len(countries) // 2
    head = struct.pack(">HIII", 0x26, 0x13, len(tables), 0x10)
    for part_bytes in (blocks, records, details):
        head += struct.pack(">II", at, len(part_bytes) // 2)
        at += len(part_bytes) // 2
    return b"".join((head, countries, blocks, records, details))


def _event_frame(events: list[TmcEvent], texts: _Texts) -> bytes:
    """Build the frame with the events, the supplementary information and the quantifiers."""
    rows = bytearray()
    for event in events:
        code = event.directions | (event.nature == "F") << 2 | (event.nature == "S") << 3
        kind = 0xF if event.quantifier is None else event.quantifier
        flags = kind << 12 | event.duration << 8 | event.urgency << 6 | event.update_class
        icon = (0xFFFF, 0xFFFF) if event.icon is None else (event.icon >> 8, event.icon)
        rows += struct.pack(">HHHIHH", code << 12 | event.code, flags, 2, texts.phrase(event.phrase), *icon)
    signs = sorted({icon >> 8 for icon in _ICON_CLASSES})
    at = 0x18 + len(rows) // 2
    icon_words = 4 * (len(signs) + len(_ICON_CLASSES))
    part1 = struct.pack(">HIHHIIHIHHIIH", 0x26, 0x13, 1, 5, 0x18, len(rows) // 2, 7, at, 2, 4, at + 8, icon_words, 4)
    part1 += struct.pack(">HHIH", 1, 0x7FF, 0, len(events)) + rows
    part1 += struct.pack(">HIHHIH", 0, 0, len(signs), 1, 4 * len(signs), len(_ICON_CLASSES))
    part1 += b"".join(struct.pack(">HHI", sign, sign, NONE32) for sign in signs)
    part1 += b"".join(struct.pack(">HHI", icon, 0xFFFF, texts.phrase(p)) for icon, p in sorted(_ICON_CLASSES.items()))

    notes = b"".join(struct.pack(">HIH", c, texts.phrase(p), 0xFFFF) for c, p in sorted(_SUPPLEMENTS.items()))
    part2 = struct.pack(">HIHHIHH", 0x12, 9, 1, 5, 0x0E, len(notes) // 2, 4)
    part2 += struct.pack(">HHIH", 1, 0xFD, 0, len(_SUPPLEMENTS)) + notes

    index, values = bytearray(), bytearray()
    quantifiers = _quantifier_texts()
    for kind, table in enumerate(quantifiers):
        ident = 0x190 + kind if kind < 6 else 0x1FA + kind - 6
        index += struct.pack(">HIH", ident, 9 + 4 * len(quantifiers) + len(values) // 2, 2 + 3 * len(table))
        values += struct.pack(">HH", kind, len(table))
        for value, text in sorted(table.items()):
            values += struct.pack(">HI", value, texts.phrase(text))
    part3 = struct.pack(">HIHHIHH", 0x12, 9, len(quantifiers), 4, 9 + 4 * len(quantifiers), len(values) // 2, 3)
    part3 += index + values

    at, head = 0x0D, struct.pack(">H", 0x1A)
    for part in (part1, part2, part3):
        head += struct.pack(">II", at, len(part) // 2)
        at += len(part) // 2
    return b"".join((head, part1, part2, part3))


def build_tmc_database_with_tables(
    dataset: OsmDataset | None, extra: Iterable[TmcLocation] = ()
) -> tuple[bytes, TmcBuildStats, dict[tuple[int, int], list[TmcLocation]]]:
    """Build the TMC database and also return the merged location tables for parcel frame 3."""
    stats = TmcBuildStats()
    listed = [replace(loc) for loc in extra]
    from_list = {(loc.cid, loc.table, loc.code) for loc in listed}
    # OSM only adds codes that the list lacks, its tags often follow an older version of the table
    tagged = osm_locations(dataset) if dataset else []
    tagged = [loc for loc in tagged if (loc.cid, loc.table, loc.code) not in from_list]
    merged = _merged([*listed, *tagged])
    linears = {key for key, loc in merged.items() if loc.kind == "L" and (loc.ref or loc.name or loc.street)}
    tables: dict[tuple[int, int], list[TmcLocation]] = {}
    for key in sorted(merged):
        loc = merged[key]
        named = bool(loc.name or loc.ref or loc.street) or (*key[:2], loc.linear) in linears
        if key[0] not in TMC_COUNTRIES or not named or (loc.kind == "P" and loc.lon is None):
            stats.skipped += 1
            continue
        tables.setdefault(key[:2], []).append(loc)
        stats.from_list += key in from_list
    if not tables:
        return b"", stats, {}
    kinds = Counter(loc.kind if loc.code not in OWN_ROAD_CODES else "own" for rows in tables.values() for loc in rows)
    stats.points, stats.linears, stats.areas = kinds["P"], kinds["L"], kinds["A"]
    stats.own_roads = kinds.pop("own", 0)
    stats.locations = sum(kinds.values())
    stats.locations_by_table = {
        f"{cid}:{table}": sum(loc.code not in OWN_ROAD_CODES for loc in rows) for (cid, table), rows in tables.items()
    }

    texts = _Texts()
    events = tmc_events()
    stats.events = len(events)
    frames = [_location_frame(tables, texts), _event_frame(events, texts)]
    frames.append(bytes(texts.data))
    head, at = struct.pack(">H", 0x0D), 0x0D
    for frame in frames:
        head += struct.pack(">II", at, len(frame) // 2)
        at += len(frame) // 2
    media_id = _geonum(0.0).to_bytes(4, "big") * 2 + b"\0" * 4
    out = b"".join((media_id, struct.pack(">HH", 0xAF50, 0), head, *frames))
    out += b"\0" * (max(WINDOW_BYTES, -(-len(out) // SECTOR) * SECTOR) - len(out))
    stats.bytes = len(out)
    return out, stats, tables


def build_tmc_database(dataset: OsmDataset | None, extra: Iterable[TmcLocation] = ()) -> tuple[bytes, TmcBuildStats]:
    """Build the TMC database from the tags of a dataset and the locations of a list, which come first.

    Returns b"" when there is no usable location: the unit then runs without TMC.
    """
    out, stats, _tables = build_tmc_database_with_tables(dataset, extra)
    return out, stats


# ---------------------------------------------------------------------------
# Parcel Frame 3: TMC location-to-road link table (L0, L2, L4, L6)
# Enables "Show message on map" and dynamic TMC route detours.
# Layout: docs/formats/TMC.md#link-table-of-the-map-frame-3
# ---------------------------------------------------------------------------

TMC_FRAME3_LEVELS = (0, 2, 4, 6)
_TMC_SNAP_RADIUS_M = 350.0
_TMC_MAX_STRETCH_M = 40_000.0
_TMC_MAX_ASTAR_POP = 6000


@dataclass(frozen=True)
class TmcStretch:
    """One directed TMC stretch traced onto L0 routable link IDs."""

    cc: int  # RDS country code (e.g. 0x0D for Germany)
    ltn: int  # Location table number
    group: int  # 0=pos (neg->P), 1=neg (pos->P), 2=pos at P, 3=neg at P
    lcd: int  # TMC location code
    total_len_10m: int  # stretch length in 10 m units (1..65535)
    steps: tuple[tuple[int, bool, float], ...]  # (link_id, forward_along_points, length_m)
    l0_parcels: frozenset[tuple[int, int]]  # L0 parcels touched by this stretch


def _lonlat_to_l0_units(lon: float, lat: float) -> tuple[float, float]:
    spec = LEVEL_BY_ID[0]
    return (lon - KIWI_LON_MIN) / spec.dlon * 4096.0, (lat - KIWI_LAT_MIN) / spec.dlat * 4096.0


def _preferred_rtypes(road_type_code: int) -> frozenset[int]:
    if road_type_code == 0x0101:
        return frozenset({0})  # motorway
    if road_type_code == 0x0102:
        return frozenset({1, 2})  # trunk / primary
    if road_type_code == 0x0103:
        return frozenset({1, 2, 3, 4})  # numbered regional roads
    return frozenset({0, 1, 2, 3, 4, 6})


def _point_to_polyline(
    ux: float, uy: float, pts: Sequence[tuple[int, int]], mx: float, my: float
) -> tuple[float, float, float]:
    """Return (perp_dist_m, along_m, total_m) projecting (ux, uy) onto polyline ``pts``."""
    best_d2 = math.inf
    best_along = 0.0
    acc = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        dx = (x1 - x0) * mx
        dy = (y1 - y0) * my
        seg2 = dx * dx + dy * dy
        seg_len = math.sqrt(seg2)
        if seg2 > 0.0:
            t = ((ux - x0) * mx * dx + (uy - y0) * my * dy) / seg2
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        else:
            t = 0.0
        px = (x0 - ux) * mx + t * dx
        py = (y0 - uy) * my + t * dy
        d2 = px * px + py * py
        if d2 < best_d2:
            best_d2 = d2
            best_along = acc + t * seg_len
        acc += seg_len
    return math.sqrt(best_d2), best_along, max(acc, 1.0)


def trace_tmc_stretches(
    tables: Mapping[tuple[int, int], Sequence[TmcLocation]],
    links_by_region: Mapping[int, Sequence[RoutableLink]],
    lat_center: float,
) -> list[TmcStretch]:
    """Trace directed TMC location stretches onto the numbered L0 routing graph.

    For each TMC point P:
      - group 0: shortest directed path from P.negative -> P (positive direction)
      - group 1: shortest directed path from P.positive -> P (negative direction)
      - group 2 / 3: single road link at P itself (for extent-0 / point messages)
    """
    if not tables or not links_by_region:
        return []

    mx, my = l0_metric_scales(lat_center)

    # Directed adjacency: node (x, y) -> list[(far_node, link_id, forward, len_m, rtype, is_ramp, link_parcels)]
    adj: dict[tuple[int, int], list[tuple[tuple[int, int], int, bool, float, int, bool, tuple[tuple[int, int], ...]]]] = (
        defaultdict(list)
    )
    # Spatial buckets of links by L0 parcel for accurate point-to-polyline snapping (even on long unsplit motorways)
    # Entry: (link_id, a, b, pts, seg_m, oneway, rtype, is_ramp, p_set)
    LinkRec = tuple[int, tuple[int, int], tuple[int, int], Sequence[tuple[int, int]], float, int, int, bool, tuple[tuple[int, int], ...]]
    parcel_links: dict[tuple[int, int], list[LinkRec]] = defaultdict(list)

    for lnks in links_by_region.values():
        for lnk in lnks:
            if lnk.rtype > 6:
                continue
            pts = lnk.points
            if len(pts) < 2:
                continue
            a = (int(pts[0][0]), int(pts[0][1]))
            b = (int(pts[-1][0]), int(pts[-1][1]))
            if a == b:
                continue
            seg_m = sum(
                math.hypot((q[0] - p[0]) * mx, (q[1] - p[1]) * my) for p, q in zip(pts, pts[1:])
            )
            seg_m = max(seg_m, 1.0)
            is_ramp = lnk.link_type == LINK_RAMP
            p_set = tuple(
                {
                    (
                        max(0, (int(p[0]) - (1 if int(p[0]) % 4096 == 0 and int(p[0]) > 0 else 0)) >> 12),
                        max(0, (int(p[1]) - (1 if int(p[1]) % 4096 == 0 and int(p[1]) > 0 else 0)) >> 12),
                    )
                    for p in (a, b)
                }
                | {(int(a[0]) >> 12, int(a[1]) >> 12), (int(b[0]) >> 12, int(b[1]) >> 12)}
            )
            if lnk.oneway >= 0:
                adj[a].append((b, lnk.link_id, True, seg_m, lnk.rtype, is_ramp, p_set))
            if lnk.oneway <= 0:
                adj[b].append((a, lnk.link_id, False, seg_m, lnk.rtype, is_ramp, p_set))
            lrec: LinkRec = (lnk.link_id, a, b, pts, seg_m, lnk.oneway, lnk.rtype, is_ramp, p_set)
            for pk in p_set:
                parcel_links[pk].append(lrec)

    if not adj:
        return []

    def snap_links(
        ux: float, uy: float, pref_rtypes: frozenset[int], radius_m: float = _TMC_SNAP_RADIUS_M
    ) -> list[tuple[float, float, LinkRec]]:
        """Return up to 8 closest links (perp_m, along_m, LinkRec) whose polyline passes within radius_m."""
        gx, gy = int(ux) >> 12, int(uy) >> 12
        seen_lids: set[int] = set()
        cands: list[tuple[float, float, float, LinkRec]] = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for lrec in parcel_links.get((gx + dx, gy + dy), ()):
                    lid = lrec[0]
                    if lid in seen_lids:
                        continue
                    seen_lids.add(lid)
                    perp_m, along_m, _tot_m = _point_to_polyline(ux, uy, lrec[3], mx, my)
                    if perp_m <= radius_m:
                        rtype, is_ramp = lrec[6], lrec[7]
                        penalty = (0.0 if rtype in pref_rtypes else (80.0 if rtype <= 4 else 220.0)) + (
                            60.0 if is_ramp else 0.0
                        )
                        cands.append((perp_m + penalty, perp_m, along_m, lrec))
        cands.sort(key=lambda c: (c[0], c[1], c[3][0]))
        return [(perp_m, along_m, lrec) for _sc, perp_m, along_m, lrec in cands[:8]]

    def astar_trace(
        start_snaps: list[tuple[float, float, LinkRec]],
        goal_snaps: list[tuple[float, float, LinkRec]],
        goal_xy: tuple[float, float],
        pref_rtypes: frozenset[int],
        max_cost: float,
    ) -> tuple[list[tuple[int, bool, float]], set[tuple[int, int]], tuple[int, int]] | None:
        """Bounded directed A* over snapped links returning (steps, touched_l0_parcels, end_node)."""
        if not start_snaps or not goal_snaps:
            return None

        # Fast-path: both points snap onto the same link in a valid driving direction
        goal_by_lid = {lrec[0]: (perp_m, along_m, lrec) for perp_m, along_m, lrec in goal_snaps}
        for s_perp, s_along, lrec in start_snaps:
            lid, a, b, _pts, seg_m, oneway, _rt, _ramp, p_set = lrec
            if lid in goal_by_lid:
                _g_perp, g_along, _ = goal_by_lid[lid]
                if g_along > s_along and oneway >= 0:
                    return [(lid, True, seg_m)], set(p_set), b
                if g_along < s_along and oneway <= 0:
                    return [(lid, False, seg_m)], set(p_set), a

        # Build start node seeds: node -> (initial_cost, optional_init_step_tuple)
        StepOpt = tuple[int, bool, float, tuple[tuple[int, int], ...]] | None
        init_steps: dict[tuple[int, int], StepOpt] = {}
        best_g: dict[tuple[int, int], float] = {}
        parent: dict[tuple[int, int], tuple[tuple[int, int], int, bool, float, tuple[tuple[int, int], ...]]] = {}
        heap: list[tuple[float, float, tuple[int, int]]] = []
        gux, guy = goal_xy

        def seed_start(node: tuple[int, int], cost: float, step: StepOpt) -> None:
            if cost < best_g.get(node, math.inf):
                best_g[node] = cost
                init_steps[node] = step
                h = math.hypot((node[0] - gux) * mx, (node[1] - guy) * my)
                heapq.heappush(heap, (cost + h, cost, node))

        for perp_m, along_m, (lid, a, b, _pts, seg_m, oneway, _rt, _ramp, p_set) in start_snaps:
            if oneway >= 0:
                seed_start(b, perp_m + (seg_m - along_m), (lid, True, seg_m, p_set))
                if along_m <= 120.0:
                    seed_start(a, perp_m + along_m, None)
            if oneway <= 0:
                seed_start(a, perp_m + along_m, (lid, False, seg_m, p_set))
                if seg_m - along_m <= 120.0:
                    seed_start(b, perp_m + (seg_m - along_m), None)

        # Build goal node penalties: node -> (extra_cost, optional_end_step_tuple, final_node)
        goal_opts: dict[tuple[int, int], tuple[float, StepOpt, tuple[int, int]]] = {}

        def seed_goal(node: tuple[int, int], cost: float, step: StepOpt, end_node: tuple[int, int]) -> None:
            prev = goal_opts.get(node)
            if prev is None or cost < prev[0]:
                goal_opts[node] = (cost, step, end_node)

        for perp_m, along_m, (lid, a, b, _pts, seg_m, oneway, _rt, _ramp, p_set) in goal_snaps:
            if oneway >= 0:
                seed_goal(a, perp_m + along_m, (lid, True, seg_m, p_set), b)
                if seg_m - along_m <= 120.0:
                    seed_goal(b, perp_m + (seg_m - along_m), None, b)
            if oneway <= 0:
                seed_goal(b, perp_m + (seg_m - along_m), (lid, False, seg_m, p_set), a)
                if along_m <= 120.0:
                    seed_goal(a, perp_m + along_m, None, a)

        pops = 0
        best_goal: tuple[float, tuple[int, int]] | None = None
        while heap and pops < _TMC_MAX_ASTAR_POP:
            f_val, g_val, u = heapq.heappop(heap)
            if f_val > max_cost:
                break
            if best_goal is not None and f_val >= best_goal[0]:
                break
            if g_val > best_g.get(u, math.inf):
                continue
            pops += 1
            if u in goal_opts and (u in parent or init_steps.get(u) is not None or goal_opts[u][1] is not None):
                tot = g_val + goal_opts[u][0]
                if best_goal is None or tot < best_goal[0]:
                    best_goal = (tot, u)
                continue
            for v, lid, fwd, seg_m, rtype, is_ramp, p_set in adj.get(u, ()):
                mult = (
                    1.0
                    if (rtype in pref_rtypes and not is_ramp)
                    else (1.35 if is_ramp else (1.25 if rtype <= 4 else 2.2))
                )
                ng = g_val + seg_m * mult
                if ng >= max_cost or ng >= best_g.get(v, math.inf):
                    continue
                best_g[v] = ng
                parent[v] = (u, lid, fwd, seg_m, p_set)
                h = math.hypot((v[0] - gux) * mx, (v[1] - guy) * my)
                if ng + h <= max_cost:
                    heapq.heappush(heap, (ng + h, ng, v))

        if best_goal is None:
            return None
        hit_node = best_goal[1]
        steps: list[tuple[int, bool, float]] = []
        parcels: set[tuple[int, int]] = set()
        cur = hit_node
        seen = {cur}
        while cur in parent:
            prev, lid, fwd, seg_m, p_set = parent[cur]
            steps.append((lid, fwd, seg_m))
            parcels.update(p_set)
            if prev in seen:
                break
            seen.add(prev)
            cur = prev
        steps.reverse()
        init_opt = init_steps.get(cur)
        if init_opt is not None and (not steps or steps[0][0] != init_opt[0]):
            steps.insert(0, (init_opt[0], init_opt[1], init_opt[2]))
            parcels.update(init_opt[3])
        _gcost, end_opt, final_node = goal_opts[hit_node]
        if end_opt is not None and (not steps or steps[-1][0] != end_opt[0]):
            steps.append((end_opt[0], end_opt[1], end_opt[2]))
            parcels.update(end_opt[3])
        if not steps:
            return None
        return steps, parcels, final_node

    def continuation_step(
        node: tuple[int, int],
        used_lids: set[int],
        pref_rtypes: frozenset[int],
    ) -> tuple[list[tuple[int, bool, float]], set[tuple[int, int]]] | None:
        """Pick one outgoing link at ``node`` continuing the carriageway (for group 2/3 at point P)."""
        cands = []
        for _v, lid, fwd, seg_m, rtype, is_ramp, p_set in adj.get(node, ()):
            if lid in used_lids:
                continue
            rank = (0 if (rtype in pref_rtypes and not is_ramp) else 1, is_ramp, rtype, seg_m)
            cands.append((rank, lid, fwd, seg_m, p_set))
        if not cands:
            return None
        cands.sort()
        _rank, lid, fwd, seg_m, p_set = cands[0]
        return [(lid, fwd, seg_m)], set(p_set)

    out: list[TmcStretch] = []
    for (cid, table), locs in sorted(tables.items()):
        if cid not in TMC_COUNTRIES:
            continue
        cc = TMC_COUNTRIES[cid][1]
        linears = {loc.code: loc for loc in locs if loc.kind == "L"}
        pts_by_code = {loc.code: loc for loc in locs if loc.kind == "P" and loc.lon is not None and loc.lat is not None}
        if not pts_by_code:
            continue
        coords_by_code = {code: _lonlat_to_l0_units(loc.lon, loc.lat) for code, loc in pts_by_code.items()}  # type: ignore[arg-type]
        snaps_cache: dict[tuple[int, frozenset[int]], list[tuple[float, float, LinkRec]]] = {}

        def get_snaps(code: int, pref: frozenset[int]) -> list[tuple[float, float, LinkRec]]:
            k = (code, pref)
            if k not in snaps_cache:
                ux, uy = coords_by_code[code]
                snaps_cache[k] = snap_links(ux, uy, pref)
            return snaps_cache[k]

        for code, loc in sorted(pts_by_code.items()):
            pref = _preferred_rtypes(_road_type(loc, linears))
            g_xy = coords_by_code[code]
            g_snaps = get_snaps(code, pref)
            if not g_snaps:
                continue

            # Group 0: negative -> P (positive direction); Group 1: positive -> P (negative direction)
            for group, nbr_code in ((0, loc.negative), (1, loc.positive)):
                traced = None
                if nbr_code and nbr_code in pts_by_code and nbr_code != code:
                    s_xy = coords_by_code[nbr_code]
                    d_direct = math.hypot((g_xy[0] - s_xy[0]) * mx, (g_xy[1] - s_xy[1]) * my)
                    if 10.0 <= d_direct <= _TMC_MAX_STRETCH_M:
                        s_snaps = get_snaps(nbr_code, pref)
                        max_cost = max(2.5 * d_direct + 1500.0, 4000.0)
                        traced = astar_trace(s_snaps, g_snaps, g_xy, pref, max_cost)
                if traced is not None:
                    steps, parcels, end_node = traced
                    tot_m = sum(s[2] for s in steps)
                    out.append(
                        TmcStretch(
                            cc=cc,
                            ltn=table,
                            group=group,
                            lcd=code,
                            total_len_10m=max(1, min(65535, round(tot_m / 10.0))),
                            steps=tuple(steps),
                            l0_parcels=frozenset(parcels),
                        )
                    )
                    # Group 2 (pos) / Group 3 (neg): inside/at P itself
                    at_p = continuation_step(end_node, {s[0] for s in steps}, pref)
                    if at_p is not None:
                        p_steps, p_parcels = at_p
                        p_len = max(1, min(65535, round(sum(s[2] for s in p_steps) / 10.0)))
                        out.append(
                            TmcStretch(
                                cc=cc,
                                ltn=table,
                                group=group + 2,
                                lcd=code,
                                total_len_10m=p_len,
                                steps=tuple(p_steps),
                                l0_parcels=frozenset(p_parcels),
                            )
                        )
            # Isolated point (neither negative nor positive): emit group 2 (and 3 if bidirectional) on nearest link
            if not loc.negative and not loc.positive:
                lid, _a, _b, _pts, seg_m, oneway, _rt, _ramp, p_set = g_snaps[0][2]
                p_len = max(1, min(65535, round(seg_m / 10.0)))
                if oneway >= 0:
                    out.append(
                        TmcStretch(
                            cc=cc,
                            ltn=table,
                            group=2,
                            lcd=code,
                            total_len_10m=p_len,
                            steps=((lid, True, seg_m),),
                            l0_parcels=frozenset(p_set),
                        )
                    )
                if oneway <= 0:
                    out.append(
                        TmcStretch(
                            cc=cc,
                            ltn=table,
                            group=3 if oneway == 0 else 2,
                            lcd=code,
                            total_len_10m=p_len,
                            steps=((lid, False, seg_m),),
                            l0_parcels=frozenset(p_set),
                        )
                    )
    return out


def _road_frame_segments(road_frame: bytes) -> tuple[list[tuple[int, int, int, int]], dict[int, list[tuple[int, int]]]]:
    """Index every link-ID-bearing MultiLink segment in a parcel's road frame.

    Returns:
      - sorted intervals ``[(start_lid, end_lid, ml_w, seg_idx), ...]`` for fast L0 link-ID lookup
      - ``ml_segs[ml_w] = [(seg_lid, seg_span), ...]`` indexed by ``seg_idx``
    """
    if len(road_frame) < 100:
        return [], {}
    ndc = road_frame[4]
    intervals: list[tuple[int, int, int, int]] = []
    ml_segs: dict[int, list[tuple[int, int]]] = {}
    for dc in range(min(ndc, 16)):
        dc_off_w, n_mls = struct.unpack_from(">HH", road_frame, 8 + 4 * dc)
        if dc_off_w == 0xFFFF or n_mls == 0:
            continue
        ml_w = dc_off_w + 1  # skip 0xF000 display-class flags
        for _ in range(n_mls & 0x0FFF):
            pos = ml_w * 2
            if pos + 22 > len(road_frame):
                break
            hdr, nn, shw, adw = struct.unpack_from(">IHHH", road_frame, pos)
            ml_words = (hdr >> 16) & 0x0FFF
            if ml_words == 0 or pos + ml_words * 2 > len(road_frame):
                break
            ml_lid = struct.unpack_from(">I", road_frame, pos + 16)[0]
            if ml_lid:
                n_nodes = nn & 0x0FFF
                n_segs = max(n_nodes - 1, 1)
                if road_frame[pos + 2]:  # routable L0 MultiLink
                    segs = [(ml_lid + j, 0) for j in range(n_segs)]
                else:  # map-only L2/L4/L6 MultiLink
                    ml_span = struct.unpack_from(">H", road_frame, pos + 20)[0]
                    addl_pos = pos + 22 + shw * 2 + n_nodes * 8
                    if n_segs == 1 or adw < 2 * n_segs + 1 or addl_pos + 4 * n_segs > pos + ml_words * 2:
                        segs = [(ml_lid, ml_span)]
                    else:
                        offs = [0]
                        for i in range(1, n_segs):
                            offs.append(struct.unpack_from(">H", road_frame, addl_pos + (2 * i + 1) * 2)[0])
                        offs.append(ml_span + 1)
                        segs = [(ml_lid + a, max(b - a - 1, 0)) for a, b in zip(offs, offs[1:])]
                ml_segs[ml_w] = segs
                for j, (s_lid, s_span) in enumerate(segs):
                    intervals.append((s_lid, s_lid + s_span, ml_w, j))
            ml_w += ml_words
    intervals.sort()
    return intervals, ml_segs


def build_parcel_frame3(road_frame: bytes, stretches: Sequence[TmcStretch]) -> bytes:
    """Build ALLDATA.KWI parcel Frame 3 (TMC location-to-road link table) for one parcel.

    Matches every ``TmcStretch`` against the MultiLink segments encoded in ``road_frame`` (L0, L2, L4, or L6).
    Returns ``b""`` if no stretch overlaps any road in this parcel.
    """
    if not road_frame or not stretches:
        return b""
    intervals, ml_segs = _road_frame_segments(road_frame)
    if not intervals:
        return b""
    starts = [iv[0] for iv in intervals]

    def find_seg(lid: int) -> tuple[int, int] | None:
        i = bisect.bisect_right(starts, lid) - 1
        if i >= 0 and intervals[i][0] <= lid <= intervals[i][1]:
            return intervals[i][2], intervals[i][3]
        return None

    # Deduplicate by (cc, ltn, group, lcd)
    entries_by_ctry: dict[tuple[int, int], dict[tuple[int, int], list[tuple[int, int, tuple[int, ...], list[tuple[int, int, int, int, int]]]]]] = {}
    seen_keys: set[tuple[int, int, int, int]] = set()

    for st in stretches:
        ekey = (st.cc, st.ltn, st.group, st.lcd)
        if ekey in seen_keys:
            continue
        matched_idx: list[int] = []
        matched_segs: list[tuple[int, int, bool]] = []  # (ml_w, seg_idx, fwd)
        for idx, (lid, fwd, _len_m) in enumerate(st.steps):
            hit = find_seg(lid)
            if hit is not None:
                ml_w, seg_idx = hit
                matched_idx.append(idx)
                # Deduplicate consecutive L0 steps that collapse into the same upper-level segment
                if not matched_segs or matched_segs[-1] != (ml_w, seg_idx, fwd):
                    matched_segs.append((ml_w, seg_idx, fwd))
        if not matched_segs:
            continue
        seen_keys.add(ekey)

        first_i, last_i = matched_idx[0], matched_idx[-1]
        d_before_m = sum(st.steps[i][2] for i in range(first_i))
        d_after_m = sum(st.steps[i][2] for i in range(last_i + 1, len(st.steps)))
        if d_before_m == 0.0 and d_after_m == 0.0:
            kind, dists = 0, ()
        elif d_before_m > 0.0 and d_after_m == 0.0:
            kind, dists = 1, (max(1, min(65535, round(d_before_m / 10.0))),)
        elif d_before_m == 0.0 and d_after_m > 0.0:
            kind, dists = 2, (max(1, min(65535, round(d_after_m / 10.0))),)
        else:
            kind = 3
            dists = (
                max(1, min(65535, round(d_before_m / 10.0))),
                max(1, min(65535, round(d_after_m / 10.0))),
            )

        # Collapse consecutive segments of the same MultiLink in the same direction into 12-byte link records
        runs: list[tuple[int, int, int, int, int]] = []  # (ml_w, dir_idx, n1, lid, n2)
        r_ml, r_s0, r_s1, r_fwd = matched_segs[0][0], matched_segs[0][1], matched_segs[0][1], matched_segs[0][2]

        def flush_run(ml_w: int, s0: int, s1: int, fwd: bool) -> None:
            j0 = min(s0, s1)
            j1 = max(s0, s1)
            count = j1 - j0 + 1
            dir_idx = j0 if fwd else (0x8000 | (j0 + count))
            segs = ml_segs[ml_w]
            lid0 = segs[j0][0]
            end_lid = segs[j1][0] + segs[j1][1]
            runs.append((ml_w, dir_idx, count - 1, lid0, max(end_lid - lid0, 0)))

        for ml_w, seg_idx, fwd in matched_segs[1:]:
            expected = r_s1 + 1 if r_fwd else r_s1 - 1
            if ml_w == r_ml and fwd == r_fwd and seg_idx == expected:
                r_s1 = seg_idx
            else:
                flush_run(r_ml, r_s0, r_s1, r_fwd)
                r_ml, r_s0, r_s1, r_fwd = ml_w, seg_idx, seg_idx, fwd
        flush_run(r_ml, r_s0, r_s1, r_fwd)

        ctry_map = entries_by_ctry.setdefault((st.cc, st.ltn), defaultdict(list))
        ctry_map[(st.group, kind)].append((st.lcd, st.total_len_10m, dists, runs))

    if not entries_by_ctry:
        return b""

    countries = sorted(entries_by_ctry)
    nc = len(countries)
    sec_sz = 6 + nc * 66
    hw_bytes = 4 + 6 + 2 + 6 + 3 * sec_sz  # 234 (0x75 w) for nc=1, 432 (0xd8 w) for nc=2
    hw_words = hw_bytes // 2

    sec1_body = bytearray()
    link_list = bytearray()
    link_count = 0
    ctry_counts: list[list[int]] = []

    for ckey in countries:
        counts = [0] * 32
        ctry_map = entries_by_ctry[ckey]
        for group in range(8):
            for kind in range(4):
                rows = sorted(ctry_map.get((group, kind), ()), key=lambda r: r[0])
                counts[group * 4 + kind] = len(rows)
                for lcd, len_10m, dists, runs in rows:
                    first_rec = link_count
                    nrec = len(runs)
                    if nrec > 0xFFFF or first_rec + nrec > 0xFFFF:
                        return b""
                    for ml_w, dir_idx, n1, lid, n2 in runs:
                        link_list += struct.pack(">HHHIH", ml_w, dir_idx, n1, lid, n2)
                    link_count += nrec
                    ek = (kind & 0xF) << 12
                    if kind == 0:
                        sec1_body += struct.pack(">HHHHI", ek, len_10m, nrec, first_rec, lcd)
                    elif kind in (1, 2):
                        sec1_body += struct.pack(">HHHHHI", ek, len_10m, nrec, first_rec, dists[0], lcd)
                    else:
                        sec1_body += struct.pack(">HHHHHHI", ek, len_10m, nrec, first_rec, dists[0], dists[1], lcd)
        ctry_counts.append(counts)

    sec1_words = len(sec1_body) // 2
    ll_off_w = hw_words + sec1_words
    ll_sz_w = len(link_list) // 2
    if sec1_words > 0xFFFF or ll_sz_w > 0xFFFF or link_count > 0xFFFF or 8 + ll_off_w + ll_sz_w > 0xFFFF:
        return b""

    def pack_section(off_w: int, sz_w: int, with_counts: bool) -> bytes:
        buf = bytearray(struct.pack(">IH", off_w, sz_w))
        for (cc, ltn), counts in zip(countries, ctry_counts):
            buf += struct.pack(">BB", cc, ltn)
            buf += struct.pack(">32H", *(counts if with_counts else (0,) * 32))
        return bytes(buf)

    hdr = (
        b"\x00" * 12
        + struct.pack(">HHHHHHHHIH", 0x0031, 0x0108, hw_words, nc, 0x8000, 0x0021, 0x0006, 3, ll_off_w, ll_sz_w)
        + pack_section(NONE32, 0, False)
        + pack_section(hw_words, sec1_words, True)
        + pack_section(NONE32, 0, False)
    )
    return bytes(hdr + sec1_body + link_list)
