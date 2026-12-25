# Hardware testing

[README](../README.md) · [Quickstart](QUICKSTART.md) · [Gallery](GALLERY.md) · [Architecture](ARCHITECTURE.md)

## Safety: emulator-verified only

osm2rnse is verified **only in the [jroark/rnse](https://github.com/jroark/rnse) emulator**. No disc or SD image
has been tested on a physical unit. A real unit may refuse the media, freeze or reboot.

- Testing is at your own risk.
- Do **not** modify or flash the unit's firmware.
- Test while parked. Never rely on the map for driving decisions, and never operate the unit while driving.
- Keep your original navigation media so you can switch back.
- Do not attach firmware, OEM map data or OEM disc images to reports. Hide VIN, licence plate and home address in photos.

## Report checklist

**[Open a Hardware Test Report](https://github.com/aschwehm/osm2rnse/issues/new?template=hardware-test-report.md)**,
or copy this:

```markdown
| Field | Your result |
|---|---|
| Unit model / index (e.g. 193 or 193PU) | |
| Firmware version | |
| Media (DVD type / SD 0x96) | |
| osm2rnse version and flags | |
| Map region / source | |

| Check | OK / fail / not tried | Details |
|---|---|---|
| Boot: media accepted | | |
| 2D map | | |
| 3D birdview | | |
| Routing | | |
| Search (city, street, house number, intersection) | | |
| POIs | | |
| Road shields | | |

**Observations / photos:**
```
