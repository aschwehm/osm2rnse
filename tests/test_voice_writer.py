"""VOICEDAT.KWI writer tests. All audio is synthesised here; no fixtures needed."""

from __future__ import annotations

import io
import math
import random
import struct
import wave

import pytest

from osm2rnse import voice_phrases as vp
from osm2rnse import voice_writer as vw
from osm2rnse.compress_bpe import decompress_bcmp_stream
from osm2rnse.iso_builder import build_iso, compress_disc_files
from osm2rnse.voice_tts import select_phrases


def _tone(freq: float, n: int, rate: int = vw.SAMPLE_RATE, amp: int = 12000) -> list[int]:
    return [round(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)]


def _quality(ref, got) -> tuple[float, float]:
    """(SNR in dB, correlation) over the length of ref."""
    got = list(got)[: len(ref)]
    e_ref, e_got = sum(a * a for a in ref), sum(b * b for b in got)
    noise = sum((a - b) ** 2 for a, b in zip(ref, got)) or 1
    corr = sum(a * b for a, b in zip(ref, got)) / math.sqrt(e_ref * e_got)
    return 10 * math.log10(e_ref / noise), corr


def _wav(pcm, rate: int, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(pcm)}h", *pcm))
    return buf.getvalue()


def _parse(data: bytes) -> list[dict[int, bytes]]:
    """Independent reader: {full key: clip} for each language group."""
    dir_words, n_lang = struct.unpack_from(">IH", data)
    pos, langs = 6, []
    for _ in range(n_lang):
        assert struct.unpack_from(">H", data, pos)[0] == 1
        mid, f1, f2, n, off, size = struct.unpack_from(">12sHHHII", data, pos + 2)
        assert (mid, f1, f2, size) == (vw.DEFAULT_MID, 0x10, 0x14, 6 * n)
        assert 2 * (off + size) <= 2 * dir_words
        clips, keys = {}, []
        for i in range(n):
            key, n_seg, at, words = struct.unpack_from(">IHIH", data, 2 * off + 12 * i)
            assert n_seg == 1
            assert 2 * at >= 2 * dir_words and 2 * (at + words) <= len(data)
            keys.append(key)
            clips[key] = data[2 * at : 2 * (at + words)]
        assert keys == sorted(keys)
        langs.append(clips)
        pos += 28
    return langs


@pytest.mark.parametrize("freq,min_snr", [(300, 40), (1000, 35), (3000, 25), (8000, 18)])
def test_adpcm_round_trip_tones(freq: int, min_snr: int) -> None:
    pcm = _tone(freq, 2 * vw.FRAME_SAMPLES)
    data = vw.encode_adpcm(pcm)
    assert len(data) == 2 * vw.FRAME_BYTES
    snr, corr = _quality(pcm, vw.decode_adpcm(data))
    assert snr > min_snr
    assert corr > 0.99


def test_adpcm_full_scale_noise_and_step() -> None:
    rnd = random.Random(1)
    noise = [rnd.randint(-32768, 32767) for _ in range(vw.FRAME_SAMPLES)]
    assert _quality(noise, vw.decode_adpcm(vw.encode_adpcm(noise)))[1] > 0.95
    square = [32767 if i // 40 % 2 else -32768 for i in range(vw.FRAME_SAMPLES)]
    assert _quality(square, vw.decode_adpcm(vw.encode_adpcm(square)))[1] > 0.95


def test_adpcm_reencoding_is_stable() -> None:
    once = vw.decode_adpcm(vw.encode_adpcm(_tone(700, vw.FRAME_SAMPLES)))
    assert _quality(once, vw.decode_adpcm(vw.encode_adpcm(once)))[0] > 40


def test_sound_group_layout() -> None:
    """Hand-made group: unit 1 (high nibble of data byte 0) is a ramp of +1 steps."""
    group = bytearray(vw.GROUP_BYTES)
    group[4:12] = bytes([12] * 8)  # filter 0, shift 0
    for i in range(28):
        group[16 + 4 * i] = 0x70 | 0x0F  # unit 1: +7, unit 0: -1
    pcm = list(vw.decode_adpcm(bytes(group)))
    assert pcm == [-1] * 28 + [7] * 28 + [0] * 168


def test_parameters_are_mirrored_and_padded() -> None:
    data = vw.encode_adpcm(_tone(440, 100))
    assert len(data) == vw.FRAME_BYTES
    for g in range(0, len(data), vw.GROUP_BYTES):
        assert data[g : g + 4] == data[g + 4 : g + 8]
        assert data[g + 8 : g + 12] == data[g + 12 : g + 16]
    assert not any(vw.decode_adpcm(data)[224:])


def test_codec_input_errors() -> None:
    with pytest.raises(ValueError, match="too long"):
        vw.encode_adpcm([0] * (vw.MAX_CLIP_BYTES // vw.GROUP_BYTES * vw.GROUP_SAMPLES + 1))
    with pytest.raises(ValueError, match="128-byte"):
        vw.decode_adpcm(b"\0" * 100)


@pytest.mark.parametrize("rate", [8000, 16000, 22050, 44100, 48000])
def test_wav_any_rate(rate: int) -> None:
    data = vw.encode_wav(_wav(_tone(1000, rate // 5, rate), rate))
    ref = _tone(1000, vw.SAMPLE_RATE // 5)
    got = vw.decode_adpcm(data)
    snr, corr = _quality(ref[200:-200], got[200 : len(ref) - 200])
    assert snr > 30 and corr > 0.999


def test_resample_removes_aliases(tmp_path) -> None:
    out = vw.resample(_tone(15000, 8820, 44100), 44100)
    assert max(abs(v) for v in out[100:-100]) < 100
    path = tmp_path / "a.wav"
    path.write_bytes(_wav([0] * 100, 18900))
    assert vw.encode_wav(path) == vw.encode_adpcm([0] * 100)


def test_wav_must_be_mono_16_bit() -> None:
    with pytest.raises(ValueError, match="mono"):
        vw.encode_wav(_wav([0] * 100, 18900, channels=2))
    with pytest.raises(ValueError, match="16-bit"):
        vw.encode_wav(_wav([0] * 100, 18900, width=1))


def test_voicedat_structure_shared_by_all_languages() -> None:
    clips = {k: vw.encode_adpcm(_tone(300 + 50 * i, 2000 * (i + 1))) for i, k in enumerate((0x164001, 0x140002, 0x1D2011))}
    data = vw.build_voicedat_kwi(clips)
    langs = _parse(data)
    assert len(langs) == 8
    want = {vw.LANG_GERMAN << 24 | k: v for k, v in clips.items()}
    assert all(lang == want for lang in langs)
    assert len(data) % 2048 == 0 and not any(data[-2048:])


def test_sparse_table_is_compact() -> None:
    data = vw.build_voicedat_kwi({0x140001: vw.encode_adpcm([0])}, lang=vw.LANG_ENGLISH)
    assert len(data) <= 3 * 2048
    assert list(_parse(data)[0]) == [0x01140001]


@pytest.mark.parametrize(
    "clips,kwargs",
    [
        ({}, {}),
        ({1 << 24: b"\0" * vw.FRAME_BYTES}, {}),
        ({1: b"\0" * 100}, {}),
        ({1: b""}, {}),
        ({1: b"\0" * (vw.MAX_CLIP_BYTES + vw.FRAME_BYTES)}, {}),
        ({1: b"\0" * vw.FRAME_BYTES}, {"mid": b"x"}),
        ({1: b"\0" * vw.FRAME_BYTES}, {"lang": 0}),
    ],
)
def test_voicedat_rejects_bad_input(clips, kwargs) -> None:
    with pytest.raises(ValueError):
        vw.build_voicedat_kwi(clips, **kwargs)


def _alldata() -> bytes:
    return bytes(range(256)) * 32


def test_link_voicedat_touches_one_entry_only() -> None:
    voice = vw.build_voicedat_kwi({0x140001: vw.encode_adpcm([0])})
    old, new = _alldata(), vw.link_voicedat(_alldata(), voice)
    at = 2048 + 6 * 18
    dsa, size, name = struct.unpack_from(">IH12s", new, at)
    dir_bytes = 2 * struct.unpack_from(">I", voice)[0]
    assert (dsa, name) == (0, b"VOICEDAT.KWI")
    assert dir_bytes <= 32 * size < dir_bytes + 32
    assert new[:at] + old[at : at + 18] + new[at + 18 :] == old


def _unpack(cmp_table: bytes, name: bytes, packed: bytes) -> bytes:
    """Read a file back through its 05.CMP entry."""
    at = cmp_table.index(name) - 8
    chunk, compressed, name_len = struct.unpack_from(">IHH", cmp_table, at)
    assert (compressed, name_len) == (1, len(name))
    magic, n, _, last = struct.unpack_from(">4sIHH", cmp_table, chunk)
    assert magic == b"BCMP"
    offsets = struct.unpack_from(f">{n}I", cmp_table, chunk + 12)
    sizes = struct.unpack_from(f">{n}H", cmp_table, chunk + 12 + 4 * n)
    return decompress_bcmp_stream(packed, n, last, offsets, sizes)


def test_05_cmp_covers_voicedat() -> None:
    voice = vw.build_voicedat_kwi({0x140001 + i: vw.encode_adpcm(_tone(200 * (i + 1), 30000)) for i in range(8)})
    assert len(voice) > 65536
    ad, extra, stats = compress_disc_files(_alldata(), {"IDX/A.IDX": b"x" * 5000}, voicedat_bytes=voice)
    assert {s.name for s in stats.files} == {"ALLDATA.KWI", "IDX/A.IDX", "VOICEDAT.KWI"}
    assert _unpack(extra["05.CMP"], b"VOICEDAT.KWI", extra["VOICEDAT.KWI"]) == voice
    assert _unpack(extra["05.CMP"], b"ALLDATA.KWI", ad) == vw.link_voicedat(_alldata(), voice)


@pytest.mark.parametrize("compress", [False, True])
def test_build_iso_with_voice(tmp_path, compress: bool) -> None:
    voice = vw.build_voicedat_kwi({0x140001: vw.encode_adpcm(_tone(500, 4000))})
    keep = tmp_path / "disc"
    build_iso(_alldata(), tmp_path / "a.iso", keep_dir=keep, compress=compress, backend="pure", voicedat_bytes=voice)
    assert (keep / "VOICEDAT.KWI").is_file()
    assert (keep / "05.CMP").is_file() == compress
    if not compress:
        assert (keep / "VOICEDAT.KWI").read_bytes() == voice
        assert (keep / "ALLDATA.KWI").read_bytes() == vw.link_voicedat(_alldata(), voice)


def test_build_iso_refuses_voice_after_compression(tmp_path) -> None:
    voice = vw.build_voicedat_kwi({0x140001: vw.encode_adpcm([0])})
    with pytest.raises(ValueError, match="already compressed"):
        build_iso(b"", tmp_path / "a.iso", extra_files={"05.CMP": b""}, voicedat_bytes=voice)


def test_phrase_catalog() -> None:
    for catalog in (vp.GERMAN, vp.ENGLISH):
        assert all(0 < k < 1 << 24 and v.strip() for k, v in catalog.items())
    assert vp.GERMAN[0x140001] == "Links abbiegen."
    assert vp.GERMAN[0x164001] == "Nach 100 Metern"
    assert set(vp.ENGLISH) <= set(vp.GERMAN)


@pytest.mark.parametrize("lang", ["de", "en"])
def test_core_preset_tells_on_which_side_the_destination_is(lang: str) -> None:
    core = select_phrases("core", lang)
    left, right = ("links", "rechts") if lang == "de" else ("left", "right")
    assert right in core[0x1C20A9] and left in core[0x1C20AA]
    assert {0x1C2084, 0x1C20AB} <= set(core)  # "you will reach your destination" and "you have reached it"
