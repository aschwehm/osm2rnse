"""Download OpenStreetMap extracts from download.geofabrik.de: region catalog, resume, MD5 check."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any

BASE_URL = "https://download.geofabrik.de/"
INDEX_URL = BASE_URL + "index-v1-nogeom.json"
CATALOG_MAX_AGE_SEC = 24 * 3600
MAX_CATALOG_BYTES = 20_000_000
CHUNK_BYTES = 1 << 20
TIMEOUT_SEC = 30

_ID_RE = re.compile(r"[a-z0-9-]+(?:/[a-z0-9-]+)*")
_PBF_URL_RE = re.compile(re.escape(BASE_URL) + r"(?:[a-z0-9-]+/)*[a-z0-9-]+\.osm\.pbf")
_CA_FILES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt")

ProgressCb = Callable[[int, int], None]
CancelCb = Callable[[], bool]


class GeofabrikError(Exception):
    """A region, catalog or download problem with a message for the user."""


class DownloadCancelled(GeofabrikError):
    """The user stopped the download; the .part file stays for a later resume."""


@dataclass(frozen=True, slots=True)
class Region:
    id: str
    name: str
    parent: str | None
    url: str

    @property
    def filename(self) -> str:
        # From the id, not the URL: europe/georgia and us/georgia share one basename
        return self.id.replace("/", "_") + "-latest.osm.pbf"


@dataclass(frozen=True, slots=True)
class Catalog:
    regions: dict[str, Region]
    source: str  # live | cache | builtin


@dataclass(frozen=True, slots=True)
class DownloadResult:
    path: Path
    size_bytes: int
    md5: str
    verified: bool  # False only if the server has no .md5 for this file
    reused: bool


def _builtin_regions() -> dict[str, Region]:
    europe = {
        "germany": "Germany",
        "austria": "Austria",
        "switzerland": "Switzerland",
        "liechtenstein": "Liechtenstein",
        "dach": "Germany, Austria, Switzerland",
        "france": "France",
        "netherlands": "Netherlands",
        "belgium": "Belgium",
        "luxembourg": "Luxembourg",
        "italy": "Italy",
        "spain": "Spain",
        "poland": "Poland",
        "czech-republic": "Czech Republic",
        "denmark": "Denmark",
        "great-britain": "Great Britain",
    }
    states = {
        "baden-wuerttemberg": "Baden-Württemberg",
        "bayern": "Bayern",
        "berlin": "Berlin",
        "brandenburg": "Brandenburg (mit Berlin)",
        "bremen": "Bremen",
        "hamburg": "Hamburg",
        "hessen": "Hessen",
        "mecklenburg-vorpommern": "Mecklenburg-Vorpommern",
        "niedersachsen": "Niedersachsen (mit Bremen)",
        "nordrhein-westfalen": "Nordrhein-Westfalen",
        "rheinland-pfalz": "Rheinland-Pfalz",
        "saarland": "Saarland",
        "sachsen": "Sachsen",
        "sachsen-anhalt": "Sachsen-Anhalt",
        "schleswig-holstein": "Schleswig-Holstein",
        "thueringen": "Thüringen",
    }
    regions = {"europe": Region("europe", "Europe", None, f"{BASE_URL}europe/europe-latest.osm.pbf")}
    for parent, prefix, names in (("europe", "europe", europe), ("germany", "europe/germany", states)):
        for rid, name in names.items():
            regions[rid] = Region(rid, name, parent, f"{BASE_URL}{prefix}/{rid}/{rid}-latest.osm.pbf")
    return regions


BUILTIN_REGIONS = _builtin_regions()


def default_cache_dir() -> Path:
    """Per-user cache directory of this platform."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "osm2rnse" / "geofabrik"


def check_url(url: str) -> str:
    """Accept only an https .osm.pbf file on download.geofabrik.de."""
    if not _PBF_URL_RE.fullmatch(url):
        raise GeofabrikError(f"Refusing a URL that is not a Geofabrik .osm.pbf download: {url!r}")
    return url


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """*-latest.osm.pbf redirects to a dated file; never follow a redirect to another host or to http."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not newurl.startswith(BASE_URL) or ".." in newurl:
            raise GeofabrikError(f"Refusing a redirect away from {BASE_URL}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if os.name != "nt" and not context.cert_store_stats()["x509_ca"]:
        # A frozen app looks for certificates where its build machine had them
        for ca_file in _CA_FILES:
            if os.path.isfile(ca_file):
                context.load_verify_locations(ca_file)
                break
    return context


def _open_url(url: str, headers: dict[str, str] | None = None) -> Any:
    """Open a Geofabrik URL (the only place in this module that touches the network)."""
    if not url.startswith(BASE_URL):
        raise GeofabrikError(f"Refusing a URL outside {BASE_URL}")
    opener = urllib.request.build_opener(_SameHostRedirects, urllib.request.HTTPSHandler(context=_ssl_context()))
    request = urllib.request.Request(url, headers={"User-Agent": "osm2rnse", **(headers or {})})
    return opener.open(request, timeout=TIMEOUT_SEC)


def parse_catalog(raw: bytes) -> dict[str, Region]:
    """Regions of an index-v1 document; entries with an unsafe id or URL are dropped."""
    regions: dict[str, Region] = {}
    try:
        for feature in json.loads(raw)["features"]:
            props = feature["properties"]
            rid, url, parent = props["id"], (props.get("urls") or {}).get("pbf"), props.get("parent")
            if isinstance(rid, str) and _ID_RE.fullmatch(rid) and isinstance(url, str) and _PBF_URL_RE.fullmatch(url):
                regions[rid] = Region(rid, str(props.get("name") or rid), parent and str(parent), url)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GeofabrikError(f"Unreadable Geofabrik catalog: {exc}") from exc
    if not regions:
        raise GeofabrikError("The Geofabrik catalog holds no regions")
    return regions


_memory: dict[Path, tuple[float, Catalog]] = {}


def load_catalog(cache_dir: Path | None = None) -> Catalog:
    """Region catalog: memory or disk copy up to a day old, else live, else an older copy, else the built-in list."""
    cache_dir = cache_dir or default_cache_dir()
    cache_file = cache_dir / "index-v1-nogeom.json"
    now = time.time()
    remembered = _memory.get(cache_dir)
    if remembered and now - remembered[0] < CATALOG_MAX_AGE_SEC:
        return remembered[1]

    cached: dict[str, Region] | None = None
    cached_at = 0.0
    with suppress(OSError, GeofabrikError):
        cached_at = cache_file.stat().st_mtime
        cached = parse_catalog(cache_file.read_bytes())
    if cached and -1.0 <= now - cached_at < CATALOG_MAX_AGE_SEC:
        catalog = Catalog(cached, "cache")
        _memory[cache_dir] = (cached_at, catalog)
        return catalog

    try:
        with _open_url(INDEX_URL) as resp:
            raw = resp.read(MAX_CATALOG_BYTES)
        catalog = Catalog(parse_catalog(raw), "live")
    except (OSError, HTTPException, GeofabrikError):
        # Not remembered, so the next call tries the network again
        return Catalog(cached, "cache") if cached else Catalog(BUILTIN_REGIONS, "builtin")
    _memory[cache_dir] = (now, catalog)
    with suppress(OSError):  # a read-only cache only costs the next start a request
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(cache_file)
    return catalog


def find_regions(regions: Iterable[Region], query: str = "") -> list[Region]:
    """Regions whose id, name or parent contains every word of the query, sorted by id."""
    words = query.casefold().split()
    return sorted(
        (r for r in regions if all(w in f"{r.id} {r.name} {r.parent or ''}".casefold() for w in words)),
        key=lambda r: r.id,
    )


def get_region(region_id: str, catalog: Catalog) -> Region:
    if not _ID_RE.fullmatch(region_id):
        raise GeofabrikError(f"Invalid region id: {region_id!r}")
    region = catalog.regions.get(region_id)
    if region is None:
        hits = ", ".join(r.id for r in find_regions(catalog.regions.values(), region_id.split("/")[-1])[:5])
        raise GeofabrikError(f"Unknown region {region_id!r}" + (f"; similar: {hits}" if hits else ""))
    return region


def _remote_md5(url: str) -> str | None:
    """MD5 that Geofabrik publishes next to a file, or None if it has none."""
    try:
        with _open_url(url + ".md5") as resp:
            words = resp.read(4096).decode("ascii", "replace").split()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if not words or not re.fullmatch(r"[0-9a-fA-F]{32}", words[0]):
        raise GeofabrikError("Geofabrik sent an unreadable .md5 file")
    return words[0].lower()


def _hash_file(path: Path, cancel: CancelCb | None) -> Any:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        while chunk := f.read(CHUNK_BYTES):
            if cancel and cancel():
                raise DownloadCancelled("Download cancelled")
            digest.update(chunk)
    return digest


def _saved_md5(path: Path) -> str | None:
    with suppress(OSError, IndexError, UnicodeDecodeError):
        return path.read_text(encoding="ascii").split()[0]
    return None


def download_region(
    region_id: str,
    dest_dir: Path | None = None,
    *,
    catalog: Catalog | None = None,
    progress: ProgressCb | None = None,
    cancel: CancelCb | None = None,
) -> DownloadResult:
    """Fetch the newest .osm.pbf of a region, or reuse the local copy if it is still the newest one.

    Without a connection an earlier verified copy is used. An interrupted download continues from its .part file.
    """
    region = get_region(region_id, catalog or load_catalog())
    url = check_url(region.url)
    dest_dir = (dest_dir or default_cache_dir()).expanduser()
    dest = dest_dir / region.filename
    md5_file = dest.with_name(dest.name + ".md5")
    try:
        if dest.is_file():
            try:
                wanted = _remote_md5(url)
            except (OSError, HTTPException):
                wanted = _saved_md5(md5_file)
            if wanted and _hash_file(dest, cancel).hexdigest() == wanted:
                size = dest.stat().st_size
                if progress:
                    progress(size, size)
                return DownloadResult(dest, size, wanted, True, True)

        dest_dir.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        etag_file = dest.with_name(dest.name + ".part.etag")
        resumed = part.is_file()
        while True:
            md5, wanted = _fetch(url, part, etag_file, progress, cancel)
            if wanted is None or md5 == wanted:
                break
            part.unlink()
            if not resumed:
                raise GeofabrikError(f"MD5 mismatch for {region.id}: expected {wanted}, got {md5}. Please try again.")
            resumed = False  # a damaged .part gets one clean attempt

        md5_file.unlink(missing_ok=True)  # never leave an old checksum next to a new file
        os.replace(part, dest)
        if wanted:
            md5_file.write_text(f"{md5}  {dest.name}\n", encoding="ascii")
        etag_file.unlink(missing_ok=True)
        return DownloadResult(dest, dest.stat().st_size, md5, wanted is not None, False)
    except (OSError, HTTPException) as exc:
        raise GeofabrikError(f"Download of {region.id} failed: {exc}. Start it again to resume.") from exc


def _fetch(
    url: str, part: Path, etag_file: Path, progress: ProgressCb | None, cancel: CancelCb | None
) -> tuple[str, str | None]:
    """Load url into part, continuing it if the server still has the same file. Return (md5, published md5)."""
    etag = _saved_md5(etag_file)
    have = part.stat().st_size if part.is_file() and etag else 0
    headers = {"Range": f"bytes={have}-", "If-Range": etag} if have and etag else {}
    try:
        resp = _open_url(url, headers)
    except urllib.error.HTTPError as exc:
        if exc.code != 416:  # the .part already holds the whole file (or more): start over
            raise
        have = 0
        resp = _open_url(url)
    with resp:
        if resp.status != 206:
            have = 0
        length = resp.headers.get("Content-Length")
        total = have + int(length) if length else 0
        free = shutil.disk_usage(part.parent).free
        if total - have > free:
            raise GeofabrikError(f"Not enough disk space in {part.parent}: need {total - have:,} B, free {free:,} B")
        # The dated file behind the redirect has its own .md5, so a release during the download does no harm
        wanted = _remote_md5(check_url(resp.geturl()))
        digest = _hash_file(part, cancel) if have else hashlib.md5(usedforsecurity=False)
        etag_file.write_text(resp.headers.get("ETag") or "", encoding="ascii")
        done = have
        with part.open("ab" if have else "wb") as out:
            while True:
                if cancel and cancel():
                    raise DownloadCancelled("Download cancelled")
                chunk = resp.read(CHUNK_BYTES)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if total and done != total:
            raise OSError(f"connection closed after {done:,} of {total:,} B")
    return digest.hexdigest(), wanted
