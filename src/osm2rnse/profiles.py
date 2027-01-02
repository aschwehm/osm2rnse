"""Saved build profiles for repeatable maps and 1-click SD Partition 2 refresh.

Profiles live as a single JSON file in ``user_data_dir("osm2rnse") / "profiles.json"``
(zero third-party dependencies, atomic writes).
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from osm2rnse.workdir import user_data_dir

PROFILES_FILENAME = "profiles.json"
MAX_PROFILE_NAME = 64
_STORE_LOCK = threading.Lock()

# Canonical profile keys and safe defaults
PROFILE_DEFAULTS: dict[str, Any] = {
    "input_paths": [],
    "geofabrik_regions": [],
    "output_path": "",
    "output_format": "iso",
    "title": "OSM2RNSE",
    "country": "auto",
    "bbox": None,
    "routing": True,
    "pois": True,
    "tmc": True,
    "tmc_lcl_path": "",
    "sds": True,
    "compress": False,
    "sd_fat_mb": 16,
    "sd_fs": "auto",
    "sd_card_gb": None,
    "sd_fit_data": False,
    "sd_target": "",
    "custom_pois": [],
    "voice": {"mode": "none"},
}


def default_profiles_path() -> Path:
    return user_data_dir("osm2rnse") / PROFILES_FILENAME


def _clean_name(name: str) -> str:
    cleaned = " ".join(str(name or "").strip().split())
    if not cleaned:
        raise ValueError("Profile name must not be empty.")
    if len(cleaned) > MAX_PROFILE_NAME:
        raise ValueError(f"Profile name must be at most {MAX_PROFILE_NAME} characters.")
    if any(ch in cleaned for ch in ("\x00", "/", "\\")):
        raise ValueError("Profile name cannot contain path separators.")
    return cleaned


def _normalize_profile(name: str, data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name}
    for key, default in PROFILE_DEFAULTS.items():
        val = data.get(key, default)
        if key == "input_paths":
            if isinstance(val, str):
                items = [val.strip()] if val.strip() else []
            elif isinstance(val, list):
                items = [str(x).strip() for x in val if str(x).strip()]
            else:
                items = []
            # Legacy single-path fallback
            if not items and isinstance(data.get("input_path"), str) and data["input_path"].strip():
                items = [data["input_path"].strip()]
            out[key] = items
        elif key == "geofabrik_regions":
            if isinstance(val, str):
                out[key] = [r.strip() for r in val.split(",") if r.strip()]
            elif isinstance(val, list):
                out[key] = [str(r).strip() for r in val if str(r).strip()]
            else:
                out[key] = []
        elif key == "bbox":
            if isinstance(val, (list, tuple)) and len(val) == 4:
                try:
                    nums = [float(x) for x in val]
                except (TypeError, ValueError):
                    nums = []
                out[key] = (
                    nums
                    if len(nums) == 4 and all(math.isfinite(n) for n in nums) and nums[0] < nums[2] and nums[1] < nums[3]
                    else None
                )
            else:
                out[key] = None
        elif key in ("routing", "pois", "tmc", "sds", "compress", "sd_fit_data"):
            out[key] = bool(val)
        elif key == "sd_fat_mb":
            try:
                out[key] = int(val) if val is not None else 16
            except (TypeError, ValueError):
                out[key] = 16
        elif key == "sd_card_gb":
            try:
                out[key] = int(val) if val not in (None, "", 0) else None
            except (TypeError, ValueError):
                out[key] = None
        elif key == "custom_pois":
            if isinstance(val, list):
                cleaned_pois = []
                for item in val:
                    if isinstance(item, Mapping) and str(item.get("path", "")).strip():
                        cleaned_pois.append(
                            {
                                "path": str(item.get("path", "")).strip(),
                                "name": str(item.get("name", "")).strip(),
                                "icon": str(item.get("icon", "")).strip(),
                            }
                        )
                out[key] = cleaned_pois
            else:
                out[key] = []
        elif key == "voice":
            out[key] = dict(val) if isinstance(val, Mapping) else {"mode": "none"}
        else:
            out[key] = str(val).strip() if val is not None else str(default)
    out["updated_at"] = str(data.get("updated_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return out


def _read_store(path: Path | None = None) -> dict[str, dict[str, Any]]:
    store_path = path or default_profiles_path()
    if not store_path.exists():
        return {}
    try:
        raw = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    profiles = raw.get("profiles", raw)
    if not isinstance(profiles, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in profiles.items():
        if isinstance(v, Mapping):
            try:
                cname = _clean_name(k)
                out[cname] = _normalize_profile(cname, v)
            except (ValueError, TypeError):
                continue
    return out


def _write_store(profiles: Mapping[str, Mapping[str, Any]], path: Path | None = None) -> None:
    store_path = path or default_profiles_path()
    store_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "profiles": {k: dict(v) for k, v in sorted(profiles.items())}}
    fd, tmp_name = tempfile.mkstemp(prefix=".profiles_", suffix=".tmp", dir=str(store_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, store_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def list_profiles(path: Path | None = None) -> list[dict[str, Any]]:
    """Return all saved profiles sorted by name."""
    store = _read_store(path)
    return [store[k] for k in sorted(store, key=str.casefold)]


def get_profile(name: str, path: Path | None = None) -> dict[str, Any] | None:
    """Return one profile by name (exact or case-insensitive match), or None."""
    cleaned = _clean_name(name)
    store = _read_store(path)
    if cleaned in store:
        return store[cleaned]
    low = cleaned.casefold()
    for k, v in store.items():
        if k.casefold() == low:
            return v
    return None


def save_profile(name: str, data: Mapping[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Save (create or overwrite) a named build profile and return the normalized record."""
    cleaned = _clean_name(name)
    with _STORE_LOCK:
        store = _read_store(path)
        for existing in list(store):
            if existing.casefold() == cleaned.casefold() and existing != cleaned:
                del store[existing]
        record = _normalize_profile(
            cleaned,
            {**dict(data), "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        )
        store[cleaned] = record
        _write_store(store, path)
        return record


def delete_profile(name: str, path: Path | None = None) -> bool:
    """Delete a saved profile by name; return True if removed."""
    cleaned = _clean_name(name)
    with _STORE_LOCK:
        store = _read_store(path)
        target = next((k for k in store if k.casefold() == cleaned.casefold()), None)
        if target is None:
            return False
        del store[target]
        _write_store(store, path)
        return True
