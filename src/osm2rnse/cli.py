"""CLI entry point for osm2rnse."""

from __future__ import annotations

import argparse
import multiprocessing
import time
from pathlib import Path

from osm2rnse import voice_tts
from osm2rnse.countries import COUNTRIES
from osm2rnse.iso_builder import MIN_DVD_SECTORS, build_iso, compress_disc_files
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import BBox, read_osm
from osm2rnse.parallel import WorkerPool
from osm2rnse.sd_builder import CARD_GB_CHOICES, build_sd_image, check_sd_options
from osm2rnse.workdir import work_dir


def parse_bbox(raw: str) -> BBox:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("Expected --bbox min_lon,min_lat,max_lon,max_lat")
    min_lon, min_lat, max_lon, max_lat = (float(x) for x in parts)
    if min_lon >= max_lon or min_lat >= max_lat:
        raise argparse.ArgumentTypeError("Invalid --bbox: min must be < max")
    return (min_lon, min_lat, max_lon, max_lat)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()  # a frozen Windows .exe starts itself again for every worker process
    parser = argparse.ArgumentParser(
        prog="osm2rnse",
        description="Compile OpenStreetMap (.osm.pbf or .gpkg) into an Audi RNS-E 193 KIWI DVD-ISO.",
    )
    parser.add_argument("input", type=Path, nargs="?", help="Input .osm.pbf or .gpkg file")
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
        "--compress",
        action="store_true",
        help="Enable 05.CMP EXPBPE block compression for ALLDATA.KWI, REGION.KWI, INDEXDAT.KWI, and IDX/*.IDX",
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
    args = parser.parse_args(argv)

    if args.voice_setup:
        try:
            piper_voice = None
            if args.voice_setup == "piper":
                piper_voice = voice_tts.VoiceConfig("piper", lang=args.voice_lang, model=args.voice_model).voice_name()
            voice_tts.install_voice_engine(args.voice_setup, print, voice=piper_voice)
        except voice_tts.VoiceError as exc:
            parser.exit(1, f"osm2rnse: voice setup failed: {exc}\n")
        return 0
    if args.input is None or args.output is None:
        parser.error("the following arguments are required: input, -o/--output")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")
    try:
        check_sd_options(args.sd_fat_mb, args.sd_fs, args.sd_card_gb)
    except ValueError as exc:
        parser.error(str(exc))

    voicedat: bytes | None = None
    engine = args.voice_tts or ("wav-dir" if args.voice_dir else "prebuilt" if args.voice_pack else None)
    if engine:
        config = voice_tts.VoiceConfig(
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
            pack = voice_tts.build_voice_pack(config)
        except voice_tts.VoiceError as exc:
            parser.exit(1, f"osm2rnse: voice failed: {exc}\n")
        voicedat = pack.data
        print(f"[voice] {pack.path.name}: {pack.info['phrase_count']} clips, {len(voicedat):,} B")

    input_bytes = args.input.stat().st_size if args.input.is_file() else None
    with WorkerPool(args.workers, input_bytes) as pool:
        return _build(args, pool, voicedat)


def _build(args: argparse.Namespace, pool: WorkerPool, voicedat: bytes | None) -> int:
    t0 = time.perf_counter()
    dataset = read_osm(args.input, bbox=args.bbox, pool=pool)
    t1 = time.perf_counter()
    print(
        f"[1/4] Read {args.input.name} in {t1 - t0:.2f}s: "
        f"roads={len(dataset.roads)}, bg_lines={len(dataset.bg_lines)}, "
        f"polygons={len(dataset.polygons)}, places={len(dataset.places)}, pois={len(dataset.pois)}"
    )

    routing = not args.no_routing
    pois = not args.no_pois
    tiled = tile_dataset(dataset, split_junctions=routing, pool=pool)
    dataset.bg_lines, dataset.polygons = [], []  # the parcels have their own copies
    t2 = time.perf_counter()
    lvl_summary = ", ".join(f"L{lvl}={len(pmap)}" for lvl, pmap in sorted(tiled.items()))
    print(f"[2/4] Tiled parcels in {t2 - t1:.2f}s: {lvl_summary}")

    alldata, extra_files, stats = build_kiwi_disc_files(
        tiled,
        title=args.title,
        bbox=dataset.bbox,
        routing=routing,
        country=args.country,
        dataset=dataset if routing else None,
        pois=pois,
        pool=pool,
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
        out_fmt = "sd" if args.output.suffix.lower() == ".img" else "iso"

    sd_min_sectors = 0 if args.sd_fit_data else MIN_DVD_SECTORS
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
    else:
        iso_path = build_iso(
            alldata,
            args.output,
            keep_dir=args.keep_dir,
            extra_files=extra_files or None,
            backend=args.iso_backend,
            voicedat_bytes=voicedat,
        )
        t4 = time.perf_counter()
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
        else:
            print(f"[4/4] Built ISO {iso_path} in {t4 - t3:.2f}s (total {t4 - t0:.2f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
