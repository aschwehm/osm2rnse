"""Geofabrik downloader: catalog, URL safety, MD5, resume, CLI and GUI endpoints. The network is always faked."""

from __future__ import annotations

import email.message
import hashlib
import io
import json
import threading
import time
import urllib.error
from pathlib import Path

import pytest
from test_gui_bbox import _get, _post, base_url  # noqa: F401 - fixture
from test_osm2rnse import _make_synthetic_pbf

from osm2rnse import geofabrik as geo
from osm2rnse.cli import main

LI_URL = "https://download.geofabrik.de/europe/liechtenstein/liechtenstein-latest.osm.pbf"
LI_DATED = LI_URL.replace("latest", "261226")
JSON = {"Content-Type": "application/json"}


def _feature(rid: str, url: str, name: str = "X", parent: str | None = "europe") -> dict:
    return {"properties": {"id": rid, "name": name, "parent": parent, "urls": {"pbf": url}}}


INDEX = json.dumps(
    {
        "features": [
            _feature("europe", "https://download.geofabrik.de/europe/europe-latest.osm.pbf", "Europe", None),
            _feature("liechtenstein", LI_URL, "Liechtenstein"),
            _feature("georgia", "https://download.geofabrik.de/europe/georgia/georgia-latest.osm.pbf", "Georgia"),
            _feature("us/georgia", "https://download.geofabrik.de/north-america/us/georgia/georgia-latest.osm.pbf",
                     "Georgia", "us"),
            _feature("evil", "https://example.org/x-latest.osm.pbf"),
            _feature("../../etc", LI_URL),
        ]
    }
).encode()


class Response(io.BytesIO):
    def __init__(self, data: bytes, url: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
        super().__init__(data)
        self.url, self.status = url, status
        self.headers = {"Content-Length": str(len(data)), **(headers or {})}

    def geturl(self) -> str:
        return self.url


class Server:
    """download.geofabrik.de with one file, behind _open_url."""

    def __init__(self) -> None:
        self.data = bytes(range(256)) * 12_000  # 3 chunks of 1 MiB
        self.etag = '"v1"'
        self.md5: str | None = None
        self.online = True
        self.cut_after: int | None = None
        self.has_md5 = True
        self.requests: list[tuple[str, dict[str, str]]] = []

    def open(self, url: str, headers: dict[str, str] | None = None) -> Response:
        headers = headers or {}
        self.requests.append((url, headers))
        if not self.online:
            raise urllib.error.URLError("offline")
        if url == geo.INDEX_URL:
            return Response(INDEX, url)
        if url.endswith(".md5"):
            if not self.has_md5:
                raise urllib.error.HTTPError(url, 404, "Not Found", email.message.Message(), None)
            return Response(f"{self.md5 or hashlib.md5(self.data).hexdigest()}  x.osm.pbf\n".encode(), url)
        start = int(headers["Range"][6:-1]) if headers.get("If-Range") == self.etag else 0
        body = self.data[start:]
        length = {"Content-Length": str(len(body)), "ETag": self.etag}
        if self.cut_after is not None:
            body = body[: self.cut_after]
        return Response(body, LI_DATED, 206 if start else 200, length)

    def downloads(self) -> list[dict[str, str]]:
        return [headers for url, headers in self.requests if url.endswith(".osm.pbf")]


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Server:
    fake = Server()
    monkeypatch.setattr(geo, "_open_url", fake.open)
    monkeypatch.setattr(geo, "_memory", {})
    monkeypatch.setattr(geo, "default_cache_dir", lambda: tmp_path / "cache")
    return fake


# ── Catalog ──


def test_catalog_live_then_cache_then_old_copy(server: Server, tmp_path: Path, monkeypatch) -> None:
    live = geo.load_catalog()
    assert live.source == "live"
    assert set(live.regions) == {"europe", "liechtenstein", "georgia", "us/georgia"}  # unsafe entries dropped
    assert live.regions["liechtenstein"] == geo.Region("liechtenstein", "Liechtenstein", "europe", LI_URL)
    assert live.regions["georgia"].filename != live.regions["us/georgia"].filename

    assert geo.load_catalog() is live
    monkeypatch.setattr(geo, "_memory", {})
    assert geo.load_catalog().source == "cache"
    assert len(server.requests) == 1

    monkeypatch.setattr(geo, "_memory", {})
    monkeypatch.setattr(geo, "CATALOG_MAX_AGE_SEC", -1)  # too old, but better than the built-in list
    server.online = False
    old = geo.load_catalog()
    assert old.source == "cache" and "us/georgia" in old.regions


def test_builtin_catalog_when_offline(server: Server) -> None:
    server.online = False
    catalog = geo.load_catalog()
    assert catalog.source == "builtin"
    states = [r for r in catalog.regions.values() if r.parent == "germany"]
    assert len(states) == 16
    assert {
        "germany", "austria", "switzerland", "liechtenstein", "dach", "france", "netherlands", "belgium", "luxembourg",
        "italy", "spain", "poland", "czech-republic", "denmark", "great-britain",
    } <= set(catalog.regions)
    for region in catalog.regions.values():
        assert geo.check_url(region.url) and (region.parent is None or region.parent in catalog.regions)
    server.online = True
    assert geo.load_catalog().source == "live"  # the fallback does not stick


@pytest.mark.parametrize("raw", [b"", b"[]", b'{"features": []}', b'{"features": [{}]}', b"<html>"])
def test_unreadable_catalog(raw: bytes) -> None:
    with pytest.raises(geo.GeofabrikError):
        geo.parse_catalog(raw)


def test_find_regions() -> None:
    regions = geo.BUILTIN_REGIONS.values()
    assert [r.id for r in geo.find_regions(regions, "Rheinland")] == ["rheinland-pfalz"]
    assert [r.id for r in geo.find_regions(regions, "THÜR germany")] == ["thueringen"]
    assert len(geo.find_regions(regions)) == len(regions)


# ── Security ──


@pytest.mark.parametrize(
    "url",
    [
        LI_URL.replace("https", "http"),
        "https://example.org/europe/x-latest.osm.pbf",
        "https://download.geofabrik.de.example.org/x.osm.pbf",
        "https://download.geofabrik.de@example.org/x.osm.pbf",
        "https://download.geofabrik.de/../x.osm.pbf",
        "https://download.geofabrik.de/europe/%2e%2e/x.osm.pbf",
        "https://download.geofabrik.de/europe/x.zip",
        LI_URL + "?a=1",
        LI_URL + "\n",
        "file:///etc/passwd",
    ],
)
def test_foreign_urls_are_refused(url: str) -> None:
    with pytest.raises(geo.GeofabrikError):
        geo.check_url(url)


def test_network_layer_refuses_other_hosts_and_redirects() -> None:
    for url in ("http://download.geofabrik.de/x", "https://example.org/", "file:///etc/passwd"):
        with pytest.raises(geo.GeofabrikError, match="outside"):
            geo._open_url(url)
    handler = geo._SameHostRedirects()
    request = geo.urllib.request.Request(LI_URL)
    for bad in ("https://example.org/x.osm.pbf", LI_URL.replace("https", "http")):
        with pytest.raises(geo.GeofabrikError, match="redirect"):
            handler.redirect_request(request, None, 307, "", email.message.Message(), bad)
    followed = handler.redirect_request(request, None, 307, "", email.message.Message(), LI_DATED)
    assert followed.full_url == LI_DATED


@pytest.mark.parametrize("rid", ["../etc", "/etc/passwd", "a//b", "a/../b", "A", "x\\y", "", "x\n", "nowhere"])
def test_bad_region_ids(rid: str, server: Server, tmp_path: Path) -> None:
    with pytest.raises(geo.GeofabrikError):
        geo.download_region(rid, tmp_path / "dl")
    assert not (tmp_path / "dl").exists() and not server.downloads()


# ── Download ──


def test_download_verify_and_reuse(server: Server, tmp_path: Path) -> None:
    seen: list[tuple[int, int]] = []
    result = geo.download_region("liechtenstein", tmp_path / "dl", progress=lambda *p: seen.append(p))
    assert result.path == tmp_path / "dl/liechtenstein-latest.osm.pbf"
    assert result.path.read_bytes() == server.data
    assert result.verified and not result.reused and result.md5 == hashlib.md5(server.data).hexdigest()
    assert seen[-1] == (len(server.data), len(server.data)) and len(seen) == 3
    assert LI_DATED + ".md5" in [url for url, _ in server.requests]  # checksum of exactly this release
    assert sorted(p.name for p in result.path.parent.iterdir()) == [result.path.name, result.path.name + ".md5"]

    assert geo.download_region("liechtenstein", tmp_path / "dl").reused
    server.online = False
    assert geo.download_region("liechtenstein", tmp_path / "dl").reused  # verified earlier
    assert len(server.downloads()) == 1

    server.online = True
    server.data, server.etag = b"new release" * 1000, '"v2"'
    newer = geo.download_region("liechtenstein", tmp_path / "dl")
    assert not newer.reused and newer.path.read_bytes() == server.data


def test_damaged_local_copy_is_not_reused(server: Server, tmp_path: Path) -> None:
    path = geo.download_region("liechtenstein", tmp_path).path
    path.write_bytes(b"damaged")
    server.online = False
    with pytest.raises(geo.GeofabrikError, match="failed"):
        geo.download_region("liechtenstein", tmp_path)
    server.online = True
    assert not geo.download_region("liechtenstein", tmp_path).reused
    assert path.read_bytes() == server.data


def test_md5_mismatch_leaves_no_file(server: Server, tmp_path: Path) -> None:
    server.md5 = "0" * 32
    with pytest.raises(geo.GeofabrikError, match="MD5 mismatch"):
        geo.download_region("liechtenstein", tmp_path / "dl")
    assert not list((tmp_path / "dl").glob("*.pbf")) and not list((tmp_path / "dl").glob("*.part"))


def test_missing_md5_is_reported_as_unverified(server: Server, tmp_path: Path) -> None:
    server.has_md5 = False
    result = geo.download_region("liechtenstein", tmp_path)
    assert not result.verified and result.path.read_bytes() == server.data


def test_cancel_and_resume(server: Server, tmp_path: Path) -> None:
    seen: list[int] = []
    with pytest.raises(geo.DownloadCancelled):
        geo.download_region(
            "liechtenstein", tmp_path, progress=lambda done, _t: seen.append(done), cancel=lambda: bool(seen)
        )
    part = tmp_path / "liechtenstein-latest.osm.pbf.part"
    assert part.stat().st_size == geo.CHUNK_BYTES and not list(tmp_path.glob("*.pbf"))

    result = geo.download_region("liechtenstein", tmp_path)
    assert server.downloads()[-1] == {"Range": f"bytes={geo.CHUNK_BYTES}-", "If-Range": '"v1"'}
    assert result.verified and result.path.read_bytes() == server.data
    assert not part.exists()


def test_resume_after_a_new_release_or_damage_starts_over(server: Server, tmp_path: Path) -> None:
    server.cut_after = 1000
    with pytest.raises(geo.GeofabrikError, match="connection closed after 1,000"):
        geo.download_region("liechtenstein", tmp_path)
    server.cut_after = None
    server.data, server.etag = b"other" * 9000, '"v2"'
    assert geo.download_region("liechtenstein", tmp_path).path.read_bytes() == server.data

    part = tmp_path / "liechtenstein-latest.osm.pbf.part"
    part.write_bytes(b"garbage")
    part.with_name(part.name + ".etag").write_text(server.etag)
    (tmp_path / "liechtenstein-latest.osm.pbf").unlink()
    result = geo.download_region("liechtenstein", tmp_path)
    assert result.verified and result.path.read_bytes() == server.data


def test_disk_full_is_seen_before_the_download(server: Server, tmp_path: Path, monkeypatch) -> None:
    usage = geo.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(geo.shutil, "disk_usage", lambda _p: usage._replace(free=10))
    with pytest.raises(geo.GeofabrikError, match="Not enough disk space"):
        geo.download_region("liechtenstein", tmp_path)


# ── CLI ──


def test_cli_list_regions(server: Server, capsys) -> None:
    assert main(["--list-regions", "liecht"]) == 0
    header, row = capsys.readouterr().out.splitlines()
    assert header.split() == ["ID", "NAME", "PARENT", "URL"]
    assert row.split() == ["liechtenstein", "Liechtenstein", "europe", LI_URL]
    assert main(["--list-regions"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 5
    assert main(["--list-regions", "atlantis"]) == 1


def test_cli_download_alone_and_with_build(server: Server, tmp_path: Path, capsys) -> None:
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    server.data = pbf.read_bytes()
    dl = tmp_path / "dl"
    assert main(["--download", "liechtenstein", "--download-dir", str(dl)]) == 0
    out = capsys.readouterr().out
    assert "liechtenstein-latest.osm.pbf" in out and "verified" in out

    iso = tmp_path / "li.iso"
    args = ["--download", "liechtenstein", "--download-dir", str(dl), "-o", str(iso), "--iso-backend", "pure"]
    assert main([*args, "--workers", "1"]) == 0
    assert "Reusing" in capsys.readouterr().out
    assert iso.read_bytes()[0x8001:0x8006] == b"CD001"


def test_cli_download_errors(server: Server, tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as err:
        main(["--download", "../x"])
    assert err.value.code == 1 and "Invalid region id" in capsys.readouterr().err
    with pytest.raises(SystemExit) as err:
        main([str(tmp_path / "a.osm.pbf"), "--download", "liechtenstein"])
    assert err.value.code == 2


# ── GUI ──


def _wait_geo(base: str) -> dict:
    for _ in range(200):
        status = json.loads(_get(f"{base}/api/geofabrik/status"))
        if status["status"] != "running":
            return status
        time.sleep(0.02)
    raise AssertionError("download did not end")


def test_gui_download(server: Server, base_url: str, tmp_path: Path) -> None:  # noqa: F811
    data = json.loads(_get(f"{base_url}/api/geofabrik/regions"))
    assert data["source"] == "live" and {"id", "name", "parent", "url"} == set(data["regions"][0])
    assert json.loads(_get(f"{base_url}/api/geofabrik/status")) == {"status": "idle"}
    body = json.dumps({"region_id": "liechtenstein", "download_dir": str(tmp_path / "dl")}).encode()
    assert _post(f"{base_url}/api/geofabrik/download", body, JSON)["status"] == "running"
    status = _wait_geo(base_url)
    assert status["status"] == "completed" and status["verified"]
    assert Path(status["path"]).read_bytes() == server.data


def test_gui_cancel(server: Server, base_url: str, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    started, go_on = threading.Event(), threading.Event()

    class SlowResponse(Response):
        def read(self, size: int = -1) -> bytes:
            started.set()
            assert go_on.wait(10)
            return super().read(size)

    def slow_open(url: str, headers: dict[str, str] | None = None) -> Response:
        resp = server.open(url, headers)
        return SlowResponse(resp.getvalue(), LI_DATED) if url.endswith(".osm.pbf") else resp

    monkeypatch.setattr(geo, "_open_url", slow_open)
    body = json.dumps({"region_id": "liechtenstein", "download_dir": str(tmp_path)}).encode()
    _post(f"{base_url}/api/geofabrik/download", body, JSON)
    assert started.wait(10)
    with pytest.raises(urllib.error.HTTPError) as err:
        _post(f"{base_url}/api/geofabrik/download", body, JSON)
    assert err.value.code == 400 and b"already running" in err.value.read()
    assert _post(f"{base_url}/api/geofabrik/cancel", b"{}", JSON) == {"cancel_requested": True}
    go_on.set()
    assert _wait_geo(base_url)["status"] == "cancelled"


def test_gui_rejects_bad_requests(server: Server, base_url: str) -> None:  # noqa: F811
    url = f"{base_url}/api/geofabrik/download"
    for body, headers, code in (
        (b'{"region_id": "../x"}', JSON, 400),
        (b'{"region_id": "liechtenstein"}', {"Content-Type": "text/plain"}, 415),
    ):
        with pytest.raises(urllib.error.HTTPError) as err:
            _post(url, body, headers)
        assert err.value.code == code
    assert not server.downloads()
