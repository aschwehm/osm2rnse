"""CLI entry point for osm2rnse."""

from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
import time
from collections.abc import Callable
from pathlib import Path

from osm2rnse import geofabrik, profiles, sd_updater, verifier, voice_tts
from osm2rnse.countries import COUNTRIES
from osm2rnse.custom_pois import (
    ALL_ICON_PRESETS,
    CustomPoiSet,
    merge_custom_pois,
    parse_custom_poi_cli_specs,
)
from osm2rnse.highway_writer import collect_signpost_names
from osm2rnse.iso_builder import MIN_DVD_SECTORS, build_iso, compress_disc_files
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import BBox, read_osm, read_osm_multi
from osm2rnse.parallel import WorkerPool
from osm2rnse.sd_builder import CARD_GB_CHOICES, build_sd_image, check_sd_options
from osm2rnse.tmc_writer import read_location_list
from osm2rnse.voice_writer import append_signpost_clips
from osm2rnse.workdir import work_dir


def parse_bbox(raw: str) -> BBox:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("Expected --bbox min_lon,min_lat,max_lon,max_lat")
    min_lon, min_lat, max_lon, max_lat = (float(x) for x in parts)
    if min_lon >= max_lon or min_lat >= max_lat:
        raise argparse.ArgumentTypeError("Invalid --bbox: min must be < max")
    return (min_lon, min_lat, max_lon, max_lat)


def _run_verify_cli(argv: list[str]) -> int:
    vparser = argparse.ArgumentParser(
        prog="osm2rnse verify",
        description="Run pre-flash quality & KIWI invariant checks on a built RNS-E .iso or SD .img.",
    )
    vparser.add_argument("image", type=Path, help="Path to the .iso or SD .img file to verify")
    vparser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON report")
    vargs = vparser.parse_args(argv)
    report = verifier.verify_disc(vargs.image)
    if vargs.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_text())
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()  # a frozen Windows .exe starts itself again for every worker process
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "verify":
        return _run_verify_cli(raw_argv[1:])
    parser = argparse.ArgumentParser(
        prog="osm2rnse",
        description=(
            "Compile OpenStreetMap (.osm.pbf or .gpkg) into an Audi RNS-E 193 KIWI DVD-ISO "
            "(or run `osm2rnse verify <file.iso|file.img>` to check a built image before flashing)."
        ),
    )
    parser.add_argument(
        "input",
        type=Path,
        nargs="*",
        help="Input .osm.pbf or .gpkg file(s) — pass multiple extracts for seamless cross-border multi-country maps",
    )
    parser.add_argument("-o", "--output", type=Path, help="Output .iso or .img path")
    parser.add_argument(
        "--format",
        choices=("auto", "iso", "sd"),
        default="auto",
        help="Output container format: iso, sd (MBR + FAT16/FAT32 + 0x96), or auto from extension (default: auto)",
    )
    parser.add_argument(
        "--sd-image",
        type=Path,
        default=None,
        help="Optional additional SD card .img path (MBR + FAT16/FAT32 + 0x96) when -o writes an .iso",
    )
    parser.add_argument(
        "--sd-fat-mb",
        type=int,
        default=16,
        help="FAT Partition 1 size in MiB for SD card images (16..30000, default: 16; FAT32 from 512 with --sd-fs auto)",
    )
    parser.add_argument(
        "--sd-fs",
        choices=("auto", "fat16", "fat32"),
        default="auto",
        help="Filesystem of SD Partition 1: auto (FAT16 below 512 MiB, else FAT32), fat16 (max 2000 MiB) or fat32",
    )
    parser.add_argument(
        "--sd-card-gb",
        type=int,
        choices=CARD_GB_CHOICES,
        default=None,
        help="Size Partition 1 so the image fills an SD card of this size (overrides --sd-fat-mb)",
    )
    parser.add_argument(
        "--sd-fit-data",
        action="store_true",
        help="Size SD Partition 2 (0x96) strictly to the generated navigation files (omit ~883 MiB DVD PAD.BIN)",
    )
    parser.add_argument(
        "--bbox",
        type=parse_bbox,
        default=None,
        help="Optional WGS84 bounding box: min_lon,min_lat,max_lon,max_lat",
    )
    parser.add_argument("--title", default="OSM2RNSE", help="KIWI disc title (default: OSM2RNSE)")
    parser.add_argument(
        "--country",
        choices=("auto", *COUNTRIES),
        default="auto",
        help="Country of the whole map, or auto to tell every place's country from its position (default: auto)",
    )
    parser.add_argument(
        "--no-routing",
        action="store_true",
        help="Build map-only disc without REGION.KWI / INDEXDAT.KWI / IDX/ZONESEL.IDX routing data",
    )
    parser.add_argument(
        "--no-pois",
        action="store_true",
        help="Disable VERPARA.KWI road shields and POI search indices (ARGSR/ARSSR/POIDT)",
    )
    parser.add_argument(
        "--no-tmc",
        action="store_true",
        help="Disable the clean-room RDS-TMC traffic database in ALLDATA.KWI",
    )
    parser.add_argument(
        "--no-sds",
        action="store_true",
        help="Disable clean-room SDS speech spelling lists (/SDS/SML/)",
    )
    parser.add_argument(
        "--tmc-lcl",
        type=Path,
        default=None,
        metavar="PATH",
        help="Optional TMC Location Code List (ISO 14819-3 folder/ZIP or delimited CSV/TSV) merged with OSM TMC tags",
    )
    cpoi = parser.add_argument_group("custom POIs (CSV, GPX, GeoJSON with custom coloured icons)")
    cpoi.add_argument(
        "--custom-poi",
        action="append",
        default=[],
        metavar="PATH[:NAME[:ICON]]",
        help=(
            "Repeatable custom POI set (.csv, .gpx, .geojson) with optional category name and icon "
            f"(preset: {', '.join(ALL_ICON_PRESETS[:6])}, ..., circle:#RRGGBB, or .png/.bmp path)"
        ),
    )
    cpoi.add_argument(
        "--custom-pois",
        type=Path,
        default=None,
        metavar="PATH",
        help="Single custom POI file (.csv, .gpx, .geojson); pair with --custom-poi-name and --custom-poi-icon",
    )
    cpoi.add_argument(
        "--custom-poi-name",
        default=None,
        metavar="NAME",
        help="Category name shown in RNS-E Sonderziele for --custom-pois",
    )
    cpoi.add_argument(
        "--custom-poi-icon",
        default=None,
        metavar="ICON",
        help="Icon preset (e.g. purple-circle, preset:blue-circle, circle:#8A2BE2) or .png/.bmp path for --custom-pois",
    )
    parser.add_argument(
        "--compress",
        action="store_true",
        help="Enable 05.CMP EXPBPE block compression for ALLDATA.KWI, REGION.KWI, INDEXDAT.KWI, VOICEDAT.KWI, and IDX/*.IDX",
    )
    parser.add_argument(
        "--iso-backend",
        choices=("auto", "xorriso", "pure"),
        default="auto",
        help="ISO-9660 writer backend: auto (xorriso if available, else pure Python), xorriso, or pure (default: auto)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        metavar="N",
        help="Number of worker processes, 1 = none (default: one per CPU thread, at most 16; 1 for small files)",
    )
    parser.add_argument("--keep-dir", type=Path, default=None, help="Optional directory to keep staging files")
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run pre-flash quality & KIWI invariant checks on the built .iso / SD .img immediately after building",
    )
    geo = parser.add_argument_group("Geofabrik download (OpenStreetMap extracts)")
    geo.add_argument(
        "--list-regions", nargs="?", const="", metavar="QUERY", help="List all or the matching regions, and exit"
    )
    geo.add_argument(
        "--download",
        action="append",
        default=None,
        metavar="REGION",
        help=(
            "Download one or more Geofabrik regions (repeatable or comma-separated, e.g. "
            "--download austria --download switzerland or --download austria,switzerland,liechtenstein); "
            "with -o or --update-sd they are merged and built"
        ),
    )
    geo.add_argument("--download-dir", type=Path, metavar="DIR", help="Folder for downloads (default: user cache)")
    prof = parser.add_argument_group("saved build profiles (repeatable builds & 1-click SD refresh)")
    prof.add_argument("--list-profiles", action="store_true", help="List saved build profiles and exit")
    prof.add_argument("--profile", metavar="NAME", help="Load a saved build profile (explicit CLI flags override)")
    prof.add_argument("--save-profile", metavar="NAME", help="Save the current build configuration under NAME")
    card = parser.add_argument_group("update an existing SD card (partition 1 with your music stays untouched)")
    card.add_argument("--list-sd-devices", action="store_true", help="List removable SD cards and USB sticks, and exit")
    card.add_argument(
        "--update-sd",
        metavar="TARGET",
        help="Replace only the map partition (0x96) of an SD card device or .img file with --iso or with the new build",
    )
    card.add_argument("--iso", type=Path, help="Existing .iso for --update-sd instead of a new build")
    card.add_argument("--dry-run", action="store_true", help="With --update-sd: check and show the plan, write nothing")
    card.add_argument("--yes", action="store_true", help="With --update-sd: write without asking")
    voice = parser.add_argument_group("voice guidance (VOICEDAT.KWI)")
    source = voice.add_mutually_exclusive_group()
    source.add_argument("--voice-pack", metavar="PATH", help="Use an existing or cached VOICEDAT.KWI")
    source.add_argument("--voice-dir", metavar="DIR", help="Build VOICEDAT.KWI from WAV files named by hex phrase ID")
    source.add_argument("--voice-tts", choices=voice_tts.TTS_ENGINES, help="Synthesise VOICEDAT.KWI locally")
    voice.add_argument("--voice-lang", choices=("de", "en"), default="de", help="Voice language (default: de)")
    voice.add_argument("--voice-model", metavar="NAME", help="Piper voice name or Qwen3 mode/model")
    voice.add_argument("--voice-preset", choices=voice_tts.PRESETS, default="core", help="Phrase set (default: core)")
    voice.add_argument("--voice-speed", type=float, default=1.0, help="Piper speaking speed, 0.75..1.35 (default: 1.0)")
    voice.add_argument("--voice-prompt", metavar="TEXT", default="", help="Qwen3 Voice Design description")
    voice.add_argument("--voice-clone-wav", metavar="PATH", help="Qwen3 voice clone reference WAV (3-10 s)")
    voice.add_argument(
        "--voice-setup", choices=voice_tts.TTS_ENGINES, help="Install a voice engine into its own venv and exit"
    )
    args = parser.parse_args(raw_argv)

    if args.voice_setup:
        try:
            piper_voice = None
            if args.voice_setup == "piper":
                piper_voice = voice_tts.VoiceConfig("piper", lang=args.voice_lang, model=args.voice_model).voice_name()
            voice_tts.install_voice_engine(args.voice_setup, print, voice=piper_voice)
        except voice_tts.VoiceError as exc:
            parser.exit(1, f"osm2rnse: voice setup failed: {exc}\n")
        return 0
    if args.list_regions is not None:
        return _list_regions(args.list_regions)
    if args.list_profiles:
        return _list_profiles()
    if args.list_sd_devices:
        try:
            return _list_sd_devices()
        except sd_updater.SdUpdateError as exc:
            parser.exit(1, f"osm2rnse: {exc}\n")

    # Apply saved profile defaults if --profile NAME was requested
    if args.profile:
        loaded = profiles.get_profile(args.profile)
        if loaded is None:
            parser.exit(1, f"osm2rnse: saved profile not found: {args.profile!r}\n")
        _apply_profile_to_args(args, loaded)

    # Expand repeatable / comma-separated --download regions
    download_regions: list[str] = []
    for raw_r in args.download or []:
        for part in str(raw_r).split(","):
            part = part.strip()
            if part and part not in download_regions:
                download_regions.append(part)

    # Save profile if requested
    if args.save_profile:
        try:
            saved = profiles.save_profile(args.save_profile, _args_to_profile_dict(args, download_regions))
            print(f"[profile] Saved {saved['name']!r}")
        except ValueError as exc:
            parser.exit(1, f"osm2rnse: {exc}\n")
        if not args.input and not download_regions and args.output is None and args.update_sd is None:
            return 0

    if args.update_sd is None and (args.iso or args.dry_run or args.yes):
        parser.error("--iso, --dry-run and --yes need --update-sd")
    if args.input and download_regions:
        parser.error("give either input file(s) or --download, not both")
    if args.iso is not None:
        if args.input or download_regions or args.output is not None:
            parser.error("--iso updates the card from an existing ISO; drop the input, --download and -o")
        card_info = _card_ready(args)
        return _update_sd(args, args.iso, card_info.mbr_fingerprint) if card_info is not None else 1
    build = args.output is not None or args.update_sd is not None
    if (not args.input and not download_regions) or (args.input and not build):
        parser.error("the following arguments are required: input, -o/--output")
    if args.update_sd is not None:
        if args.format == "sd" or (args.output is not None and args.output.suffix.lower() == ".img"):
            parser.error("--update-sd writes to the existing card; -o can only keep the .iso next to it")
        if args.sd_image is not None and args.output is None:
            parser.error("--sd-image needs -o")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.tmc_lcl is not None and args.no_tmc:
        parser.error("--tmc-lcl cannot be combined with --no-tmc")
    if args.tmc_lcl is not None:
        try:
            read_location_list(args.tmc_lcl)
        except (FileNotFoundError, ValueError, OSError) as exc:
            parser.exit(1, f"osm2rnse: invalid --tmc-lcl: {exc}\n")
    if (args.custom_poi or args.custom_pois is not None) and args.no_pois:
        parser.error("--custom-poi / --custom-pois cannot be combined with --no-pois")
    if (args.custom_poi_name or args.custom_poi_icon) and args.custom_pois is None:
        parser.error("--custom-poi-name and --custom-poi-icon require --custom-pois")
    custom_sets: list[CustomPoiSet] = []
    if args.custom_poi or args.custom_pois is not None:
        try:
            custom_sets = parse_custom_poi_cli_specs(
                args.custom_poi,
                single_path=args.custom_pois,
                single_name=args.custom_poi_name,
                single_icon=args.custom_poi_icon,
            )
        except (FileNotFoundError, ValueError, OSError) as exc:
            parser.exit(1, f"osm2rnse: invalid custom POI option: {exc}\n")
    try:
        check_sd_options(args.sd_fat_mb, args.sd_fs, args.sd_card_gb)
    except ValueError as exc:
        parser.error(str(exc))

    card_info: sd_updater.SdTargetInfo | None = None
    if args.update_sd is not None:  # before the long part, not after it
        card_info = _card_ready(args)
        if card_info is None:
            return 1
    if download_regions:
        try:
            args.input = [_download(reg, args.download_dir) for reg in download_regions]
        except geofabrik.GeofabrikError as exc:
            parser.exit(1, f"osm2rnse: {exc}\n")
        if not build:
            return 0

    voicedat: bytes | None = None
    voice_cfg: voice_tts.VoiceConfig | None = None
    engine = args.voice_tts or ("wav-dir" if args.voice_dir else "prebuilt" if args.voice_pack else None)
    if engine:
        voice_cfg = voice_tts.VoiceConfig(
            engine,
            lang=args.voice_lang,
            model=args.voice_model,
            preset=args.voice_preset,
            speed=args.voice_speed,
            prompt=args.voice_prompt,
            clone_wav=args.voice_clone_wav,
            wav_dir=args.voice_dir,
            pack=args.voice_pack,
        )
        # Before the map build, so a voice problem shows up at once.
        try:
            pack = voice_tts.build_voice_pack(voice_cfg)
        except voice_tts.VoiceError as exc:
            parser.exit(1, f"osm2rnse: voice failed: {exc}\n")
        voicedat = pack.data
        print(f"[voice] {pack.path.name}: {pack.info['phrase_count']} clips, {len(voicedat):,} B")

    input_bytes = sum(p.stat().st_size for p in args.input if p.is_file()) or None
    if args.update_sd is None:
        with WorkerPool(args.workers, input_bytes) as pool:
            return _build(args, pool, voicedat, custom_sets=custom_sets, voice_cfg=voice_cfg)
    with work_dir((args.output or args.input[0]).parent) as tmpdir:
        card_iso = tmpdir / "map.iso" if args.output is None or args.sd_fit_data else args.output
        with WorkerPool(args.workers, input_bytes) as pool:
            rc = _build(args, pool, voicedat, card_iso, custom_sets=custom_sets, voice_cfg=voice_cfg)
        if rc != 0:
            return rc
        return _update_sd(args, card_iso, card_info.mbr_fingerprint if card_info else None)


def _list_profiles() -> int:
    saved = profiles.list_profiles()
    if not saved:
        print("No saved profiles yet. Save one with --save-profile NAME or in the GUI.")
        return 0
    for prof in saved:
        src = ", ".join(prof.get("geofabrik_regions") or prof.get("input_paths") or ["-"])
        sd = prof.get("sd_target") or "-"
        print(f"{prof['name']}  sources=[{src}]  country={prof.get('country', 'auto')}  sd={sd}  updated={prof.get('updated_at', '')}")
    return 0


def _apply_profile_to_args(args: argparse.Namespace, prof: dict) -> None:
    if args.iso is not None:
        if args.update_sd is None and prof.get("sd_target"):
            args.update_sd = str(prof["sd_target"])
        return
    if not args.input and not args.download:
        if prof.get("geofabrik_regions"):
            args.download = list(prof["geofabrik_regions"])
        elif prof.get("input_paths"):
            args.input = [Path(p).expanduser() for p in prof["input_paths"]]
    if args.output is None and prof.get("output_path"):
        args.output = Path(prof["output_path"]).expanduser()
    # Only inherit sd_target when the user did not explicitly request a file output (-o)
    if args.update_sd is None and args.output is None and prof.get("sd_target"):
        args.update_sd = str(prof["sd_target"])
    if args.format == "auto" and prof.get("output_format") in ("iso", "sd"):
        args.format = str(prof["output_format"])
    if args.title == "OSM2RNSE" and prof.get("title"):
        args.title = str(prof["title"])
    if args.country == "auto" and prof.get("country"):
        args.country = str(prof["country"])
    if args.bbox is None and prof.get("bbox"):
        args.bbox = tuple(float(x) for x in prof["bbox"])
    if not args.no_routing and prof.get("routing") is False:
        args.no_routing = True
    if not args.no_pois and prof.get("pois") is False:
        args.no_pois = True
    if not args.no_tmc and prof.get("tmc") is False:
        args.no_tmc = True
    if args.tmc_lcl is None and prof.get("tmc_lcl_path"):
        args.tmc_lcl = Path(prof["tmc_lcl_path"]).expanduser()
    if not args.no_sds and prof.get("sds") is False:
        args.no_sds = True
    if not args.compress and prof.get("compress"):
        args.compress = True
    if not args.sd_fit_data and prof.get("sd_fit_data"):
        args.sd_fit_data = True
    if args.sd_fat_mb == 16 and prof.get("sd_fat_mb") not in (None, 16):
        args.sd_fat_mb = int(prof["sd_fat_mb"])
    if args.sd_fs == "auto" and prof.get("sd_fs") in ("fat16", "fat32"):
        args.sd_fs = str(prof["sd_fs"])
    if args.sd_card_gb is None and prof.get("sd_card_gb"):
        args.sd_card_gb = int(prof["sd_card_gb"])
    if not args.custom_poi and prof.get("custom_pois"):
        for cp in prof["custom_pois"]:
            spec = str(cp.get("path", "")).strip()
            if spec:
                if cp.get("name"):
                    spec += f":{cp['name']}"
                    if cp.get("icon"):
                        spec += f":{cp['icon']}"
                elif cp.get("icon"):
                    spec += f"::{cp['icon']}"
                args.custom_poi.append(spec)


def _args_to_profile_dict(args: argparse.Namespace, download_regions: list[str]) -> dict:
    cpois: list[dict[str, str]] = []
    for raw in args.custom_poi or []:
        parts = str(raw).split(":")
        if parts and parts[0].strip():
            cpois.append(
                {
                    "path": parts[0].strip(),
                    "name": parts[1].strip() if len(parts) > 1 else "",
                    "icon": ":".join(parts[2:]).strip() if len(parts) > 2 else "",
                }
            )
    if args.custom_pois is not None:
        cpois.append(
            {
                "path": str(args.custom_pois),
                "name": str(args.custom_poi_name or ""),
                "icon": str(args.custom_poi_icon or ""),
            }
        )
    return {
        "input_paths": [str(p) for p in (args.input or [])],
        "geofabrik_regions": list(download_regions),
        "output_path": str(args.output) if args.output else "",
        "output_format": args.format if args.format != "auto" else ("sd" if args.output and args.output.suffix.lower() == ".img" else "iso"),
        "title": args.title,
        "country": args.country,
        "bbox": list(args.bbox) if args.bbox else None,
        "routing": not args.no_routing,
        "pois": not args.no_pois,
        "tmc": not args.no_tmc,
        "tmc_lcl_path": str(args.tmc_lcl) if args.tmc_lcl else "",
        "sds": not args.no_sds,
        "compress": bool(args.compress),
        "sd_fat_mb": args.sd_fat_mb,
        "sd_fs": args.sd_fs,
        "sd_card_gb": args.sd_card_gb,
        "sd_fit_data": bool(args.sd_fit_data),
        "sd_target": str(args.update_sd) if args.update_sd else "",
        "custom_pois": cpois,
    }


def _list_regions(query: str) -> int:
    catalog = geofabrik.load_catalog()
    if catalog.source == "builtin":
        print("Geofabrik is not reachable, showing the built-in list.", file=sys.stderr)
    regions = geofabrik.find_regions(catalog.regions.values(), query)
    if not regions:
        print(f"No region matches {query!r}.", file=sys.stderr)
        return 1
    rows = [("ID", "NAME", "PARENT", "URL"), *((r.id, r.name, r.parent or "-", r.url) for r in regions)]
    widths = [max(len(row[col]) for row in rows) for col in range(3)]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)), row[3], sep="  ")
    return 0


def _show_progress(label: str) -> Callable[[int, int], None] | None:
    """Progress on one terminal line; nothing when the output goes to a file."""
    if not sys.stdout.isatty():
        return None
    t0 = time.perf_counter()

    def show(done: int, total: int) -> None:
        speed = done / max(time.perf_counter() - t0, 0.001) / 1e6
        percent = f"{100 * done / total:5.1f}%" if total else ""
        line = f"\r{label}: {percent} {done / 1e6:,.1f} MB, {speed:.1f} MB/s "
        print(line, end="\n" if done == total else "", flush=True)

    return show


def _download(region: str, dest_dir: Path | None) -> Path:
    try:
        result = geofabrik.download_region(region, dest_dir, progress=_show_progress(f"[download] {region}"))
    except KeyboardInterrupt:
        raise geofabrik.DownloadCancelled("Download stopped. Start it again to resume.") from None
    check = f"MD5 {result.md5} verified" if result.verified else "no MD5 published, not verified"
    print(f"[download] {'Reusing' if result.reused else 'Saved'} {result.path} ({result.size_bytes:,} B, {check})")
    return result.path


def _list_sd_devices() -> int:
    devices = sd_updater.list_sd_devices()
    if not devices:
        print("No removable SD card or USB stick found.")
    for device in devices:
        layout = {True: "RNS-E card (FAT + 0x96)", False: "not an RNS-E card", None: "needs administrator rights"}
        mounted = ", ".join(device.mountpoints) or "not mounted"
        size = f"{device.size_bytes / 1e9:.1f} GB"
        print(f"{device.path}  {size}  {device.model}  [{layout[device.rnse_layout]}]  {mounted}")
    return 0


def _card_ready(args: argparse.Namespace) -> sd_updater.SdTargetInfo | None:
    """Show the card and get the confirmation once, before anything is built or written."""
    try:
        info = sd_updater.inspect_sd_target(args.update_sd)
    except (sd_updater.SdUpdateError, OSError) as exc:
        print(f"osm2rnse: {exc}", file=sys.stderr)
        return None
    print(f"[card] {info.target} ({info.size_bytes:,} B)")
    print(f"[card] Partition 1: FAT{info.fat_bits}, {info.part1_sectors * 512:,} B: UNTOUCHED, your music stays")
    print(
        f"[card] Partition 2: 0x96 at sector {info.part2_start_lba}, {info.part2_sectors * 512:,} B now, "
        f"{info.max_part2_sectors * 512:,} B possible: will be REPLACED"
    )
    if args.dry_run or args.yes:
        return info
    if not sys.stdin.isatty():
        print("osm2rnse: writing needs --yes when there is no terminal to ask (or use --dry-run)", file=sys.stderr)
        return None
    return info if input('Replace the map in partition 2? Type "yes": ').strip().lower() == "yes" else None


def _update_sd(args: argparse.Namespace, iso: Path, expected_fingerprint: str | None = None) -> int:
    try:
        result = sd_updater.update_sd_partition2(
            args.update_sd,
            iso,
            dry_run=args.dry_run,
            progress_cb=_show_progress("[card] Writing"),
            expected_fingerprint=expected_fingerprint,
        )
    except (sd_updater.SdUpdateError, OSError) as exc:
        print(f"osm2rnse: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "\nosm2rnse: stopped. Partition 1 was not touched, but the map is incomplete: run the update again.",
            file=sys.stderr,
        )
        return 130
    if result.dry_run:
        print(f"[card] Dry run: the ISO fits ({result.iso_bytes:,} B). Nothing was written.")
    else:
        print(f"[card] Wrote and verified {result.bytes_written:,} B in partition 2. Partition 1 is unchanged.")
    return 0


def _build(
    args: argparse.Namespace,
    pool: WorkerPool,
    voicedat: bytes | None,
    card_iso: Path | None = None,
    custom_sets: list[CustomPoiSet] | tuple[CustomPoiSet, ...] = (),
    voice_cfg: voice_tts.VoiceConfig | None = None,
) -> int:
    t0 = time.perf_counter()
    inputs = list(args.input) if isinstance(args.input, (list, tuple)) else [args.input]
    dataset = read_osm(inputs[0], bbox=args.bbox, pool=pool) if len(inputs) == 1 else read_osm_multi(inputs, bbox=args.bbox, pool=pool)
    assigned_custom: list[CustomPoiSet] = []
    if custom_sets:
        assigned_custom = merge_custom_pois(dataset, custom_sets)
    t1 = time.perf_counter()
    custom_msg = (
        f" (+{sum(len(s.pois) for s in assigned_custom)} custom in {len(assigned_custom)} set(s))"
        if assigned_custom
        else ""
    )
    src_label = inputs[0].name if len(inputs) == 1 else f"{len(inputs)} files ({', '.join(p.name for p in inputs)})"
    print(
        f"[1/4] Read {src_label} in {t1 - t0:.2f}s: "
        f"roads={len(dataset.roads)}, bg_lines={len(dataset.bg_lines)}, "
        f"polygons={len(dataset.polygons)}, places={len(dataset.places)}, pois={len(dataset.pois)}{custom_msg}"
    )

    routing = not args.no_routing
    pois = not args.no_pois
    enable_tmc = not args.no_tmc
    enable_sds = not args.no_sds
    tiled = tile_dataset(dataset, split_junctions=routing, pool=pool)
    dataset.bg_lines, dataset.polygons = [], []  # the parcels have their own copies
    t2 = time.perf_counter()
    lvl_summary = ", ".join(f"L{lvl}={len(pmap)}" for lvl, pmap in sorted(tiled.items()))
    print(f"[2/4] Tiled parcels in {t2 - t1:.2f}s: {lvl_summary}")

    signpost_voice_map: dict[str, tuple[int, int]] | None = None
    if routing and voicedat is not None and voice_cfg is not None and voice_cfg.engine in voice_tts.TTS_ENGINES:
        sp_names = collect_signpost_names(dataset)
        if sp_names:
            sp_clips = voice_tts.synthesize_signpost_clips(voice_cfg, sp_names, log=print)
            if sp_clips:
                voicedat, signpost_voice_map = append_signpost_clips(voicedat, sp_clips)
                print(f"[voice] appended {len(signpost_voice_map)} motorway signpost destination clips")

    alldata, extra_files, stats = build_kiwi_disc_files(
        tiled,
        title=args.title,
        bbox=dataset.bbox,
        routing=routing,
        country=args.country,
        dataset=dataset if (routing or enable_tmc) else None,
        pois=pois,
        pool=pool,
        enable_tmc=enable_tmc,
        tmc_lcl_path=args.tmc_lcl,
        enable_sds=enable_sds,
        signpost_voice_map=signpost_voice_map,
    )
    t3 = time.perf_counter()
    reg_info = ""
    if stats.region_stats is not None:
        rs = stats.region_stats
        reg_info = (
            f", routing={rs.num_regions} region(s), "
            f"nodes={rs.total_nodes} (boundary={rs.total_boundary_nodes}), "
            f"links={rs.total_links}, REGION.KWI={rs.region_bytes:,} B"
        )
    if stats.address_stats is not None:
        ads = stats.address_stats
        reg_info += f", search=cities:{ads.cities}/streets:{ads.streets}"
    if stats.poi_stats is not None:
        ps = stats.poi_stats
        reg_info += f", pois={ps.pois}/{ps.meshes} meshes"
    if stats.tmc_stats is not None and stats.tmc_stats.bytes:
        ts = stats.tmc_stats
        f3_info = f", {ts.stretches} stretches/{ts.frame3_parcels} parcels" if ts.frame3_parcels else ""
        reg_info += f", tmc={ts.locations} locs{f3_info} ({ts.bytes:,} B)"
    if stats.highway_stats is not None:
        hs = stats.highway_stats
        hwy_total = hs.n_exits + hs.n_rest_areas + hs.n_parking + hs.n_interchanges
        if hwy_total or hs.n_signposts:
            reg_info += (
                f", highway={hwy_total} facilities ({hs.n_exits} exits, "
                f"{hs.n_rest_areas} rest, {hs.n_parking} park), {hs.n_signposts} signposts"
            )
    if stats.sds_stats is not None:
        ss = stats.sds_stats
        reg_info += (
            f", sds={ss.countries} ctry/{ss.cities} cities"
            + (f"/{ss.street_files} st-lists" if ss.street_files else "")
            + f" ({ss.total_bytes:,} B)"
        )
    print(
        f"[3/4] Built KIWI binaries in {t3 - t2:.2f}s: "
        f"ALLDATA.KWI={stats.alldata_bytes:,} B across {stats.total_parcels} parcels "
        f"(max={stats.max_parcel_bytes:,} B, trimmed={stats.trimmed_parcels}{reg_info})"
    )

    if args.compress:
        tc0 = time.perf_counter()
        alldata, extra_files, cstats = compress_disc_files(
            alldata, extra_files or None, pool=pool, voicedat_bytes=voicedat
        )
        tc1 = time.perf_counter()
        idx_before = sum(s.before_bytes for s in cstats.files if s.name.upper().startswith("IDX/"))
        idx_after = sum(s.after_bytes for s in cstats.files if s.name.upper().startswith("IDX/"))
        parts = []
        for s in cstats.files:
            if not s.name.upper().startswith("IDX/"):
                pct = (100.0 * s.after_bytes / s.before_bytes) if s.before_bytes else 100.0
                parts.append(f"{s.name}: {s.before_bytes:,}->{s.after_bytes:,} B ({pct:.1f}%)")
        if idx_before:
            idx_pct = 100.0 * idx_after / idx_before
            parts.append(f"IDX/*.IDX: {idx_before:,}->{idx_after:,} B ({idx_pct:.1f}%)")
        total_pct = 100.0 * cstats.ratio
        print(
            f"[3b] Compressed 05.CMP EXPBPE in {tc1 - tc0:.2f}s: "
            f"{'; '.join(parts)}; 05.CMP={cstats.cmp_table_bytes:,} B; "
            f"total={cstats.total_before_bytes:,}->{cstats.total_after_with_cmp_bytes:,} B ({total_pct:.1f}%)"
        )
        t3 = tc1
        voicedat = None  # already linked into ALLDATA.KWI and listed in 05.CMP

    out_fmt = args.format
    if out_fmt == "auto":
        out_fmt = "sd" if args.output is not None and args.output.suffix.lower() == ".img" else "iso"

    sd_min_sectors = 0 if args.sd_fit_data else MIN_DVD_SECTORS
    verify_targets: list[Path] = []
    if out_fmt == "sd":
        with work_dir(args.output.parent) as tmpdir:
            iso_tmp = (args.keep_dir / "disc.iso") if args.keep_dir is not None else (tmpdir / "disc.iso")
            iso_path = build_iso(
                alldata,
                iso_tmp,
                keep_dir=args.keep_dir,
                extra_files=extra_files or None,
                backend=args.iso_backend,
                voicedat_bytes=voicedat,
                min_sectors=sd_min_sectors,
            )
            t4 = time.perf_counter()
            print(f"[4/5] Built staging ISO {iso_path} in {t4 - t3:.2f}s")
            sd_stats = build_sd_image(
                iso_path, args.output, fat_mb=args.sd_fat_mb, fs=args.sd_fs, card_gb=args.sd_card_gb
            )
            t5 = time.perf_counter()
            print(
                f"[5/5] Built SD image {sd_stats.image_path} ({sd_stats.image_bytes:,} B; "
                f"P1 FAT{32 if sd_stats.fat_type == 0x0C else 16}@{sd_stats.fat_start_lba} {sd_stats.fat_sectors}s, "
                f"P2 0x{sd_stats.part2_type:02x}@{sd_stats.part2_start_lba} {sd_stats.part2_sectors}s) "
                f"in {t5 - t4:.2f}s (total {t5 - t0:.2f}s)"
            )
            verify_targets.append(sd_stats.image_path)
    else:
        if card_iso is not None and card_iso != args.output:
            build_iso(
                alldata,
                card_iso,
                keep_dir=args.keep_dir if args.output is None else None,
                extra_files=extra_files or None,
                backend=args.iso_backend,
                voicedat_bytes=voicedat,
                min_sectors=sd_min_sectors,
            )
            print(f"[4/4] Built the map for the card ({card_iso.stat().st_size:,} B)")
            verify_targets.append(card_iso)
            if args.output is None:
                if args.verify:
                    rep = verifier.verify_disc(card_iso)
                    print(rep.format_text())
                    return 0 if rep.ok else 1
                return 0
        iso_path = build_iso(
            alldata,
            args.output,
            keep_dir=args.keep_dir,
            extra_files=extra_files or None,
            backend=args.iso_backend,
            voicedat_bytes=voicedat,
        )
        t4 = time.perf_counter()
        verify_targets.append(iso_path)
        if args.sd_image is not None:
            print(f"[4/5] Built ISO {iso_path} in {t4 - t3:.2f}s")
            if args.sd_fit_data:
                with work_dir(args.sd_image.parent) as tmpdir:
                    sd_iso = tmpdir / "sd_compact.iso"
                    build_iso(
                        alldata,
                        sd_iso,
                        extra_files=extra_files or None,
                        backend=args.iso_backend,
                        voicedat_bytes=voicedat,
                        min_sectors=0,
                    )
                    sd_stats = build_sd_image(
                        sd_iso, args.sd_image, fat_mb=args.sd_fat_mb, fs=args.sd_fs, card_gb=args.sd_card_gb
                    )
            else:
                sd_stats = build_sd_image(
                    iso_path, args.sd_image, fat_mb=args.sd_fat_mb, fs=args.sd_fs, card_gb=args.sd_card_gb
                )
            t5 = time.perf_counter()
            print(
                f"[5/5] Built SD image {sd_stats.image_path} ({sd_stats.image_bytes:,} B; "
                f"P1 FAT{32 if sd_stats.fat_type == 0x0C else 16}@{sd_stats.fat_start_lba} {sd_stats.fat_sectors}s, "
                f"P2 0x{sd_stats.part2_type:02x}@{sd_stats.part2_start_lba} {sd_stats.part2_sectors}s) "
                f"in {t5 - t4:.2f}s (total {t5 - t0:.2f}s)"
            )
            verify_targets.append(sd_stats.image_path)
        else:
            print(f"[4/4] Built ISO {iso_path} in {t4 - t3:.2f}s (total {t4 - t0:.2f}s)")

    if args.verify:
        all_ok = True
        for vt in verify_targets:
            rep = verifier.verify_disc(vt)
            print(rep.format_text())
            if not rep.ok:
                all_ok = False
        return 0 if all_ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
