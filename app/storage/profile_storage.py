"""프로필 파일(`profiles/*.json`) CRUD, 메타데이터 캐시, 정렬 및 백업."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import cast

from loguru import logger

from app.domain.models import ProfileModel
from app.storage.json_objects import (
    as_object_dict,
    backup_corrupt_file,
    write_text_atomic,
)
from app.storage.profile_codec import (
    PROFILE_SCHEMA_VERSION,
    ensure_profile_defaults,
    event_from_dict,
    event_to_dict,
    normalize_loaded_event_names,
    profile_from_dict,
    profile_to_dict,
    raw_profile_has_unused_data,
)
from app.utils.i18n import txt

__all__ = [
    "PROFILE_SCHEMA_VERSION",
    "backup_profile_file",
    "copy_profile",
    "delete_profile_files",
    "ensure_quick_profile",
    "event_from_dict",
    "event_to_dict",
    "list_profile_names",
    "load_profile",
    "load_profile_checked",
    "load_profile_favorites",
    "load_profile_for_rewrite",
    "ordered_profile_names",
    "profile_file_problem",
    "profile_from_dict",
    "profile_to_dict",
    "raw_profile_has_unused_data",
    "rename_profile_files",
    "save_profile",
]

_PROFILE_META_CACHE: dict[Path, tuple[tuple[int, int], bool]] = {}


def _perf_enabled() -> bool:
    return os.getenv("KEYSIM_PROFILE_PERF") == "1"


def _log_perf(label: str, start: float) -> None:
    if _perf_enabled():
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        print(f"[perf] {label}: {elapsed_ms:.3f}ms")


def _json_path(profiles_dir: Path, name: str) -> Path:
    return profiles_dir / f"{name}.json"


def _profile_file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _load_json_meta_favorite(path: Path) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw_data: object = json.load(f)
    except Exception as exc:
        logger.warning(f"Profile metadata load failed for {path}: {exc}")
        return False
    if not isinstance(raw_data, dict):
        logger.warning(
            f"Profile metadata ignored for {path}: expected object, got {type(raw_data).__name__}"
        )
        return False
    data = as_object_dict(cast(object, raw_data))
    if data is None:
        return False
    raw_meta: object = data.get("profile") or {}
    meta = as_object_dict(raw_meta)
    if meta is None:
        logger.warning(
            f"Profile metadata ignored for {path}: profile must be an object"
        )
        return False
    return bool(meta.get("favorite", False))


def _load_profile_meta_favorite_cached(profiles_dir: Path, name: str) -> bool:
    jpath = _json_path(profiles_dir, name)
    if jpath.exists():
        signature = _profile_file_signature(jpath)
        cached = _PROFILE_META_CACHE.get(jpath)
        if cached and cached[0] == signature:
            return cached[1]

        favorite = _load_json_meta_favorite(jpath)
        if signature is not None:
            _PROFILE_META_CACHE[jpath] = (signature, favorite)
        return favorite
    return False


def list_profile_names(profiles_dir: Path) -> list[str]:
    profiles_dir.mkdir(exist_ok=True)
    json_names = {p.stem for p in profiles_dir.glob("*.json")}
    names = sorted(json_names)
    if "Quick" in names:
        names.remove("Quick")
        names.insert(0, "Quick")
    return names


def ensure_quick_profile(profiles_dir: Path) -> None:
    profiles_dir.mkdir(exist_ok=True)
    if _json_path(profiles_dir, "Quick").exists():
        return
    save_profile(profiles_dir, ProfileModel(name="Quick", event_list=[]), name="Quick")


def load_profile_favorites(profiles_dir: Path, names: list[str]) -> dict[str, bool]:
    return {
        name: _load_profile_meta_favorite_cached(profiles_dir, name) for name in names
    }


def profile_file_problem(profiles_dir: Path, name: str) -> str | None:
    """프로필 파일이 있는데 JSON 객체로 읽히지 않으면 그 이유. 없거나 정상이면 None."""
    jpath = _json_path(profiles_dir, name)
    if not jpath.exists():
        return None
    try:
        with open(jpath, "r", encoding="utf-8") as f:
            data: object = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return str(exc)
    if not isinstance(data, dict):
        return f"Profile root must be an object, got {type(data).__name__}"
    return None


def load_profile_for_rewrite(
    profiles_dir: Path, name: str, migrate: bool = True
) -> ProfileModel:
    """다시 저장할 프로필을 불러온다. 손상됐거나 무효 항목을 버린 채 읽혔으면 거부."""
    if problem := profile_file_problem(profiles_dir, name):
        raise ValueError(
            txt(
                "'{p}' could not be read, so it was left unchanged ({e})",
                "'{p}' 파일을 읽을 수 없어 그대로 두었습니다 ({e})",
                p=name,
                e=problem,
            )
        )
    profile = load_profile(profiles_dir, name, migrate=migrate)
    if profile.load_ignored_invalid_data:
        raise ValueError(
            txt(
                "'{p}' has invalid entries, so it was left unchanged",
                "'{p}' 파일에 잘못된 항목이 있어 그대로 두었습니다",
                p=name,
            )
        )
    return profile


def backup_profile_file(profiles_dir: Path, name: str) -> Path:
    """프로필 파일을 목록에 잡히지 않는 이름으로 옮겨 보관하고 그 경로를 돌려준다."""
    src = _json_path(profiles_dir, name)
    dst = backup_corrupt_file(src)
    _PROFILE_META_CACHE.pop(src, None)
    return dst


def load_profile_checked(
    profiles_dir: Path, name: str, migrate: bool = True
) -> ProfileModel:
    """파일이 있으면 JSON을 한 번만 읽어 루트 객체 여부를 검사한 뒤 프로필로 변환한다."""
    started = time.perf_counter()
    profiles_dir.mkdir(exist_ok=True)
    jpath = _json_path(profiles_dir, name)
    if not jpath.exists():
        p = ProfileModel(name=name, event_list=[], favorite=False)
        ensure_profile_defaults(p)
        _log_perf(f"load_profile[{name}]", started)
        return p
    data: object = json.loads(jpath.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Profile root must be an object, got {type(data).__name__}")
    data_dict = cast(dict[str, object], data)
    has_unused_data = raw_profile_has_unused_data(data_dict)
    profile = profile_from_dict(data_dict)
    if not profile.name:
        profile.name = name
    changed = normalize_loaded_event_names(profile)
    needs_rewrite = bool(changed or has_unused_data)
    if migrate and needs_rewrite and not profile.load_ignored_invalid_data:
        save_profile(profiles_dir, profile, name=name)
    elif migrate and needs_rewrite:
        logger.warning(
            f"Skipped profile migration for {name}: invalid data was ignored"
        )
    _log_perf(f"load_profile[{name}]", started)
    return profile


def load_profile(profiles_dir: Path, name: str, migrate: bool = True) -> ProfileModel:
    started = time.perf_counter()
    profiles_dir.mkdir(exist_ok=True)
    jpath = _json_path(profiles_dir, name)
    if jpath.exists():
        try:
            with open(jpath, "r", encoding="utf-8") as f:
                data: object = json.load(f)
            has_unused_data = False
            if data is None:
                profile = profile_from_dict({})
            elif isinstance(data, dict):
                data_dict = cast(dict[str, object], data)
                has_unused_data = raw_profile_has_unused_data(data_dict)
                profile = profile_from_dict(data_dict)
            else:
                raise ValueError(
                    f"Profile root must be an object, got {type(data).__name__}"
                )
            if not profile.name:
                profile.name = name
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.error(f"Load profile failed for {name}: {exc}")
            profile = ProfileModel(name=name, event_list=[], favorite=False)
            ensure_profile_defaults(profile)
            _log_perf(f"load_profile[{name}]", started)
            return profile
        changed = normalize_loaded_event_names(profile)
        needs_rewrite = bool(changed or has_unused_data)
        if migrate and needs_rewrite and not profile.load_ignored_invalid_data:
            save_profile(profiles_dir, profile, name=name)
        elif migrate and needs_rewrite:
            logger.warning(
                f"Skipped profile migration for {name}: invalid data was ignored"
            )
        _log_perf(f"load_profile[{name}]", started)
        return profile

    p = ProfileModel(name=name, event_list=[], favorite=False)
    ensure_profile_defaults(p)
    _log_perf(f"load_profile[{name}]", started)
    return p


def save_profile(
    profiles_dir: Path, profile: ProfileModel, name: str | None = None
) -> Path:
    started = time.perf_counter()
    profiles_dir.mkdir(exist_ok=True)
    prof_name = (name or profile.name or "Unnamed").strip() or "Unnamed"
    profile.name = prof_name
    ensure_profile_defaults(profile)

    path = _json_path(profiles_dir, prof_name)
    write_text_atomic(
        path, json.dumps(profile_to_dict(profile), ensure_ascii=False, indent=2)
    )
    signature = _profile_file_signature(path)
    if signature is not None:
        _PROFILE_META_CACHE[path] = (signature, bool(profile.favorite))
    _log_perf(f"save_profile[{prof_name}]", started)
    return path


def delete_profile_files(profiles_dir: Path, name: str) -> None:
    path = _json_path(profiles_dir, name)
    path.unlink(missing_ok=True)
    _PROFILE_META_CACHE.pop(path, None)


def copy_profile(profiles_dir: Path, src_name: str, dst_name: str) -> None:
    dst_name = (dst_name or "").strip()
    if not dst_name:
        raise ValueError("dst_name is empty")
    if _json_path(profiles_dir, dst_name).exists():
        raise FileExistsError(f"'{dst_name}' exists.")
    prof = load_profile(profiles_dir, src_name, migrate=True)
    save_profile(profiles_dir, prof, name=dst_name)


def rename_profile_files(profiles_dir: Path, old_name: str, new_name: str) -> None:
    new_name = (new_name or "").strip()
    if not new_name:
        raise ValueError("new_name is empty")

    src_json = _json_path(profiles_dir, old_name)
    dst = _json_path(profiles_dir, new_name)
    case_only = old_name.casefold() == new_name.casefold()
    if not case_only and dst.exists():
        raise FileExistsError(f"'{new_name}' exists.")

    if src_json.exists():
        if case_only and src_json != dst:
            tmp = src_json.with_name(f".{src_json.name}.{os.getpid()}.rename-tmp")
            src_json.rename(tmp)
            tmp.rename(dst)
        elif src_json != dst:
            src_json.rename(dst)
        _PROFILE_META_CACHE.pop(src_json, None)
        try:
            raw: object = json.loads(dst.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw_dict = cast(dict[str, object], raw)
                meta = raw_dict.get("profile")
                if isinstance(meta, dict):
                    meta_dict = cast(dict[str, object], meta)
                    meta_dict["name"] = new_name
                    fav = bool(meta_dict.get("favorite", False))
                else:
                    raw_dict["profile"] = {"name": new_name}
                    fav = False
                write_text_atomic(
                    dst, json.dumps(raw_dict, ensure_ascii=False, indent=2)
                )
                sig = _profile_file_signature(dst)
                if sig is not None:
                    _PROFILE_META_CACHE[dst] = (sig, fav)
        except Exception as exc:
            logger.debug(
                f"Could not update renamed profile metadata for {new_name}: {exc}"
            )
        return

    prof = load_profile(profiles_dir, old_name, migrate=False)
    delete_profile_files(profiles_dir, old_name)
    save_profile(profiles_dir, prof, name=new_name)


def ordered_profile_names(profiles_dir: Path) -> tuple[list[str], set[str]]:
    """Quick, 즐겨찾기, 나머지 순서의 프로필 이름과 즐겨찾기 집합."""
    ensure_quick_profile(profiles_dir)
    quick = "Quick"
    names = [n for n in list_profile_names(profiles_dir) if n != quick]
    favorites_map = load_profile_favorites(profiles_dir, names)
    favorites = {n for n in names if favorites_map.get(n)}
    ordered = (
        [quick]
        + sorted(favorites, key=str.casefold)
        + sorted((n for n in names if n not in favorites), key=str.casefold)
    )
    return ordered, favorites
