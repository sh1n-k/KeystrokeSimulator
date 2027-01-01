import base64
import io
import json
import os
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from loguru import logger
from PIL import Image

from app.domain.models import (
    MAX_GAUGE_CELLS,
    MIN_GAUGE_CELLS,
    EventModel,
    GaugeCondition,
    ProfileModel,
)
from app.domain.gauge import (
    GAUGE_DROP_WINDOW_MAX_MS,
    GAUGE_DROP_WINDOW_MIN_MS,
    gauge_condition_valid,
)
from app.domain.hexparty import (
    HEXPARTY_DEFAULT_TARGET_DELAY_MS,
    HEXPARTY_DELTA_WINDOW_MAX_MS,
    HEXPARTY_DELTA_WINDOW_MIN_MS,
    HEXPARTY_MAX_TANK_WEIGHT_PCT,
    HEXPARTY_UNITS,
    HexPartyAction,
    HexPartyCondition,
    hexparty_condition_valid,
)
from app.domain.profile_events import next_available_event_name
from app.domain.validation import MAX_COOLDOWN_MS, normalized_event_name
from app.domain.runtime_toggle import normalize_runtime_toggle_trigger
from app.storage.json_objects import as_object_dict, write_text_atomic
from app.utils.i18n import txt


PROFILE_SCHEMA_VERSION = 1
_PNG_B64_ATTR = "_ks_png_b64"
_PNG_IDENTITY_ATTR = "_ks_png_identity"
_PROFILE_META_CACHE: dict[Path, tuple[tuple[int, int], bool]] = {}

# Canonical keys written by profile_to_dict / event_to_dict. Anything else is legacy.
_PROFILE_ROOT_KEYS = frozenset({"schema_version", "profile", "events"})
_PROFILE_META_KEYS = frozenset(
    {"name", "favorite", "runtime_toggle_enabled", "runtime_toggle_key"}
)
_EVENT_KEYS = frozenset(
    {
        "event_name",
        "use_event",
        "capture_size",
        "latest_position",
        "clicked_position",
        "ref_pixel_value",
        "key_to_enter",
        "press_duration_ms",
        "randomization_ms",
        "match_mode",
        "invert_match",
        "region_size",
        "execute_action",
        "group_id",
        "priority",
        "conditions",
        "runtime_toggle_member",
        "wait_action",
        "cooldown_ms",
        "held_screenshot",
        "gauge_end_position",
        "gauge_empty_value",
        "gauge_cells",
        "gauge_drop_window_ms",
        "gauge_drop_cells",
        "gauge_conditions",
        "hexparty_end_position",
        "hexparty_target_keys",
        "hexparty_target_delay_ms",
        "hexparty_conditions",
        "hexparty_action",
    }
)
_HELD_SCREENSHOT_KEYS = frozenset({"format", "data_b64"})


def _perf_enabled() -> bool:
    return os.getenv("KEYSIM_PROFILE_PERF") == "1"


def _log_perf(label: str, start: float) -> None:
    if _perf_enabled():
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        print(f"[perf] {label}: {elapsed_ms:.3f}ms")


def _json_path(profiles_dir: Path, name: str) -> Path:
    return profiles_dir / f"{name}.json"


def _image_identity(img: Image.Image) -> tuple[int, tuple[int, int], str]:
    return (id(img), img.size, img.mode)


def _cache_png_b64(img: Image.Image, data_b64: str) -> None:
    setattr(img, _PNG_B64_ATTR, data_b64)
    setattr(img, _PNG_IDENTITY_ATTR, _image_identity(img))


def _get_cached_png_b64(img: Image.Image) -> str | None:
    cached_b64 = getattr(img, _PNG_B64_ATTR, None)
    cached_identity = getattr(img, _PNG_IDENTITY_ATTR, None)
    if cached_b64 and cached_identity == _image_identity(img):
        return cached_b64
    return None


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


def _img_to_png_b64(img: Image.Image) -> str:
    if cached := _get_cached_png_b64(img):
        return cached

    buf = io.BytesIO()
    # PNG is lossless (important for pixel/region matching reproducibility).
    img.save(buf, format="PNG")
    data_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    _cache_png_b64(img, data_b64)
    return data_b64


def _png_b64_to_img(data_b64: str) -> Image.Image:
    raw = base64.b64decode(data_b64.encode("ascii"))
    with Image.open(io.BytesIO(raw)) as im:
        img = im.copy()
    _cache_png_b64(img, data_b64)
    return img


def _to_xy(v: object) -> tuple[int, int] | None:
    if v is None:
        return None
    if isinstance(v, Sequence) and not isinstance(v, (str, bytes, bytearray)):
        seq = cast(Sequence[object], v)
        if len(seq) < 2:
            return None
        x = seq[0]
        y = seq[1]
        if not isinstance(x, (int, float, str)) or not isinstance(y, (int, float, str)):
            return None
        try:
            return (int(x), int(y))
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _to_rgba(v: object) -> tuple[int, ...] | None:
    if v is None:
        return None
    if isinstance(v, Sequence) and not isinstance(v, (str, bytes, bytearray)):
        seq = cast(Sequence[object], v)
        if len(seq) < 3:
            return None
        values: list[int] = []
        for item in seq:
            if not isinstance(item, (int, float, str)):
                return None
            try:
                values.append(int(item))
            except (TypeError, ValueError, OverflowError):
                return None
        return tuple(values)
    return None


def _to_int(v: object, default: int = 0) -> int:
    if isinstance(v, bool):
        return default
    if not isinstance(v, (int, float, str)):
        return default
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _to_float_or_none(v: object) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if not isinstance(v, (int, float, str)):
        return None
    try:
        return float(v)
    except (TypeError, ValueError, OverflowError):
        return None


def _to_str_or_none(v: object) -> str | None:
    if v is None:
        return None
    return str(v)


def _to_conditions(v: object) -> dict[str, bool]:
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ValueError("conditions must be an object")
    raw_conditions = cast(Mapping[object, object], v)
    conditions: dict[str, bool] = {}
    for key, value in raw_conditions.items():
        if not isinstance(value, bool):
            raise ValueError(f"condition '{key}' must be a boolean")
        conditions[str(key)] = value
    return conditions


def _to_optional_cells(v: object, label: str) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_GAUGE_CELLS:
        raise ValueError(f"{label} must be an integer in 0..{MAX_GAUGE_CELLS} or null")
    return v


def _clamped_int(v: object, default: int, lo: int, hi: int) -> int:
    """손으로 고친 파일의 범위 밖 값은 편집 UI가 보일 수 있는 범위로 줄인다."""
    return max(lo, min(hi, _to_int(v, default=default)))


def _to_gauge_conditions(v: object) -> dict[str, GaugeCondition]:
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ValueError("gauge_conditions must be an object")
    raw_conditions = cast(Mapping[object, object], v)
    conditions: dict[str, GaugeCondition] = {}
    for key, value in raw_conditions.items():
        raw = as_object_dict(value)
        if raw is None:
            raise ValueError(f"gauge condition '{key}' must be an object")
        drop = raw.get("drop")
        if drop is not None and not isinstance(drop, bool):
            raise ValueError(f"gauge condition '{key}' drop must be a boolean or null")
        condition = GaugeCondition(
            min_cells=_to_optional_cells(raw.get("min"), f"gauge condition '{key}' min"),
            max_cells=_to_optional_cells(raw.get("max"), f"gauge condition '{key}' max"),
            drop=drop,
        )
        if not gauge_condition_valid(condition):
            # 빈 조건은 게이지가 읽히기만 하면 참이 되므로 받지 않는다.
            raise ValueError(f"gauge condition '{key}' is empty or has min > max")
        conditions[str(key)] = condition
    return conditions


def _gauge_conditions_to_dict(
    conditions: Mapping[str, GaugeCondition],
) -> dict[str, dict[str, object]]:
    return {
        name: {"min": cond.min_cells, "max": cond.max_cells, "drop": cond.drop}
        for name, cond in conditions.items()
    }


def _to_optional_pct(v: object, label: str) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100:
        raise ValueError(f"{label} must be an integer in 0..100 or null")
    return v


def _to_unit_key_dict(v: object) -> dict[str, str]:
    if v is None:
        return {}
    raw = as_object_dict(v)
    if raw is None:
        raise ValueError("unit keys must be an object")
    out: dict[str, str] = {}
    for k, val in raw.items():
        if k in HEXPARTY_UNITS and isinstance(val, str) and val.strip():
            out[k] = val.strip()
    return out


def _to_hexparty_conditions(v: object) -> list[HexPartyCondition]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError("hexparty_conditions must be a list")
    out: list[HexPartyCondition] = []
    for idx, item in enumerate(cast(list[object], v)):
        raw = as_object_dict(item)
        if raw is None:
            raise ValueError(f"hexparty condition #{idx} must be an object")
        source = str(raw.get("source") or "").strip()
        target = str(raw.get("target") or "player")
        metric = str(raw.get("metric") or "health")
        if metric not in ("health", "power"):
            raise ValueError(f"hexparty condition #{idx} invalid metric")
        delta_mode_raw = raw.get("delta_mode")
        delta_mode = (
            str(delta_mode_raw)
            if delta_mode_raw in ("drop", "rise")
            else None
        )
        cond = HexPartyCondition(
            source=source,
            target=target,
            metric="power" if metric == "power" else "health",
            min_pct=_to_optional_pct(raw.get("min_pct"), f"hexparty cond #{idx} min_pct"),
            max_pct=_to_optional_pct(raw.get("max_pct"), f"hexparty cond #{idx} max_pct"),
            delta_mode="drop" if delta_mode == "drop" else ("rise" if delta_mode == "rise" else None),
            delta_pct=_to_optional_pct(raw.get("delta_pct"), f"hexparty cond #{idx} delta_pct"),
            delta_window_ms=_clamped_int(
                raw.get("delta_window_ms", 1000),
                1000,
                HEXPARTY_DELTA_WINDOW_MIN_MS,
                HEXPARTY_DELTA_WINDOW_MAX_MS,
            ),
            min_count=_clamped_int(raw.get("min_count", 1), 1, 1, len(HEXPARTY_UNITS)),
        )
        if not hexparty_condition_valid(cond):
            raise ValueError(f"hexparty condition #{idx} is invalid")
        out.append(cond)
    return out


def _hexparty_conditions_to_list(
    conditions: Sequence[HexPartyCondition],
) -> list[dict[str, object]]:
    return [
        {
            "source": c.source,
            "target": c.target,
            "metric": c.metric,
            "min_pct": c.min_pct,
            "max_pct": c.max_pct,
            "delta_mode": c.delta_mode,
            "delta_pct": c.delta_pct,
            "delta_window_ms": int(c.delta_window_ms),
            "min_count": int(c.min_count),
        }
        for c in conditions
    ]


def _to_hexparty_action(v: object) -> HexPartyAction | None:
    if v is None:
        return None
    raw = as_object_dict(v)
    if raw is None:
        raise ValueError("hexparty_action must be an object")
    source = str(raw.get("source") or "").strip()
    if not source:
        raise ValueError("hexparty_action requires source")
    scope_raw = str(raw.get("scope") or "all")
    scope = scope_raw if scope_raw in ("all", "tank", "non_self") else "all"
    metric = "power" if str(raw.get("metric") or "health") == "power" else "health"
    delta_mode_raw = raw.get("delta_mode")
    delta_mode = (
        "drop"
        if delta_mode_raw == "drop"
        else ("rise" if delta_mode_raw == "rise" else None)
    )
    select_by = (
        "largest_drop"
        if str(raw.get("select_by") or "lowest_pct") == "largest_drop"
        else "lowest_pct"
    )
    binding_mode = (
        "target_then_skill"
        if str(raw.get("binding_mode") or "unit_keys") == "target_then_skill"
        else "unit_keys"
    )
    unit_keys_dict = _to_unit_key_dict(raw.get("unit_keys"))
    return HexPartyAction(
        source=source,
        scope=scope,  # type: ignore[arg-type]
        metric=metric,  # type: ignore[arg-type]
        min_pct=_to_optional_pct(raw.get("min_pct"), "hexparty_action min_pct"),
        max_pct=_to_optional_pct(raw.get("max_pct"), "hexparty_action max_pct"),
        delta_mode=delta_mode,  # type: ignore[arg-type]
        delta_pct=_to_optional_pct(raw.get("delta_pct"), "hexparty_action delta_pct"),
        delta_window_ms=_clamped_int(
            raw.get("delta_window_ms", 1000),
            1000,
            HEXPARTY_DELTA_WINDOW_MIN_MS,
            HEXPARTY_DELTA_WINDOW_MAX_MS,
        ),
        select_by=select_by,  # type: ignore[arg-type]
        tank_weight_pct=_clamped_int(
            raw.get("tank_weight_pct", 0), 0, 0, HEXPARTY_MAX_TANK_WEIGHT_PCT
        ),
        binding_mode=binding_mode,  # type: ignore[arg-type]
        unit_keys=tuple(sorted(unit_keys_dict.items())),
        unit_cooldown_ms=_clamped_int(
            raw.get("unit_cooldown_ms", 0), 0, 0, MAX_COOLDOWN_MS
        ),
    )


def _hexparty_action_to_dict(action: HexPartyAction | None) -> dict[str, object] | None:
    if action is None:
        return None
    return {
        "source": action.source,
        "scope": action.scope,
        "metric": action.metric,
        "min_pct": action.min_pct,
        "max_pct": action.max_pct,
        "delta_mode": action.delta_mode,
        "delta_pct": action.delta_pct,
        "delta_window_ms": int(action.delta_window_ms),
        "select_by": action.select_by,
        "tank_weight_pct": int(action.tank_weight_pct),
        "binding_mode": action.binding_mode,
        "unit_keys": action.unit_key_map(),
        "unit_cooldown_ms": int(action.unit_cooldown_ms),
    }


def _normalize_loaded_event_names(profile: ProfileModel) -> bool:
    events = list(profile.event_list or [])
    if not events:
        return False

    raw_names = [
        normalized_event_name(evt.event_name) for evt in events
    ]
    duplicates = {
        name
        for name, count in Counter(name for name in raw_names if name).items()
        if count > 1
    }

    used_names: set[str] = set()
    changed = False
    for index, evt in enumerate(events, start=1):
        current_name = normalized_event_name(evt.event_name)
        base_name = current_name or f"Event {index}"
        if current_name in duplicates or not current_name:
            final_name = next_available_event_name(base_name, used_names)
        else:
            final_name = base_name

        if evt.event_name != final_name:
            evt.event_name = final_name
            changed = True
        used_names.add(final_name)

    return changed


def event_to_dict(evt: EventModel) -> dict[str, object]:
    held_img = evt.held_screenshot
    held_payload: dict[str, str] | None = None
    if held_img is not None:
        held_payload = {"format": "png", "data_b64": _img_to_png_b64(held_img)}

    return {
        "event_name": evt.event_name,
        "use_event": bool(evt.use_event),
        "capture_size": list(evt.capture_size or (100, 100)),
        "latest_position": list(evt.latest_position or []) or None,
        "clicked_position": list(evt.clicked_position or []) or None,
        "ref_pixel_value": list(evt.ref_pixel_value or []) or None,
        "key_to_enter": evt.key_to_enter,
        "press_duration_ms": evt.press_duration_ms,
        "randomization_ms": evt.randomization_ms,
        "match_mode": evt.match_mode,
        "invert_match": bool(evt.invert_match),
        "region_size": list(evt.region_size or []) or None,
        "execute_action": bool(evt.execute_action),
        "group_id": evt.group_id,
        "priority": int(evt.priority or 0),
        "conditions": dict(evt.conditions or {}),
        "runtime_toggle_member": bool(evt.runtime_toggle_member),
        "wait_action": bool(evt.wait_action),
        "cooldown_ms": int(evt.cooldown_ms or 0),
        "held_screenshot": held_payload,
        "gauge_end_position": list(evt.gauge_end_position or []) or None,
        "gauge_empty_value": list(evt.gauge_empty_value or []) or None,
        "gauge_cells": int(evt.gauge_cells),
        "gauge_drop_window_ms": int(evt.gauge_drop_window_ms),
        "gauge_drop_cells": int(evt.gauge_drop_cells),
        "gauge_conditions": _gauge_conditions_to_dict(evt.gauge_conditions or {}),
        "hexparty_end_position": list(evt.hexparty_end_position or []) or None,
        "hexparty_target_keys": dict(evt.hexparty_target_keys or {}),
        "hexparty_target_delay_ms": int(evt.hexparty_target_delay_ms),
        "hexparty_conditions": _hexparty_conditions_to_list(
            evt.hexparty_conditions or ()
        ),
        "hexparty_action": _hexparty_action_to_dict(evt.hexparty_action),
    }


def event_from_dict(d: Mapping[str, object]) -> EventModel:
    held_payload = d.get("held_screenshot")
    held_img = None
    if isinstance(held_payload, dict):
        payload = cast(dict[str, object], held_payload)
        data_b64 = payload.get("data_b64")
        fmt_raw = payload.get("format")
        fmt = fmt_raw.lower() if isinstance(fmt_raw, str) else "png"
        if fmt != "png":
            raise ValueError(f"Unsupported image format: {fmt}")
        if isinstance(data_b64, str) and data_b64:
            held_img = _png_b64_to_img(data_b64)

    latest_pos = _to_xy(d.get("latest_position"))
    clicked_pos = _to_xy(d.get("clicked_position"))
    ref_pixel = _to_rgba(d.get("ref_pixel_value"))
    region_size = _to_xy(d.get("region_size"))
    capture_size = _to_xy(d.get("capture_size")) or (100, 100)

    return EventModel(
        event_name=_to_str_or_none(d.get("event_name")),
        capture_size=capture_size,
        latest_position=latest_pos,
        clicked_position=clicked_pos,
        held_screenshot=held_img,
        ref_pixel_value=ref_pixel,
        key_to_enter=_to_str_or_none(d.get("key_to_enter")),
        press_duration_ms=_to_float_or_none(d.get("press_duration_ms")),
        randomization_ms=_to_float_or_none(d.get("randomization_ms")),
        use_event=bool(d.get("use_event", True)),
        match_mode=str(d.get("match_mode", "pixel") or "pixel"),
        invert_match=bool(d.get("invert_match", False)),
        region_size=region_size,
        execute_action=bool(d.get("execute_action", True)),
        group_id=_to_str_or_none(d.get("group_id")),
        priority=_to_int(d.get("priority", 0), default=0),
        conditions=_to_conditions(d.get("conditions")),
        runtime_toggle_member=bool(d.get("runtime_toggle_member", False)),
        wait_action=bool(d.get("wait_action", False)),
        cooldown_ms=_clamped_int(d.get("cooldown_ms", 0), 0, 0, MAX_COOLDOWN_MS),
        gauge_end_position=_to_xy(d.get("gauge_end_position")),
        gauge_empty_value=_to_rgba(d.get("gauge_empty_value")),
        gauge_cells=_clamped_int(
            d.get("gauge_cells", 10), 10, MIN_GAUGE_CELLS, MAX_GAUGE_CELLS
        ),
        gauge_drop_window_ms=_clamped_int(
            d.get("gauge_drop_window_ms", 1000),
            1000,
            GAUGE_DROP_WINDOW_MIN_MS,
            GAUGE_DROP_WINDOW_MAX_MS,
        ),
        gauge_drop_cells=_clamped_int(
            d.get("gauge_drop_cells", 3), 3, 1, MAX_GAUGE_CELLS
        ),
        gauge_conditions=_to_gauge_conditions(d.get("gauge_conditions")),
        hexparty_end_position=_to_xy(d.get("hexparty_end_position")),
        hexparty_target_keys=_to_unit_key_dict(d.get("hexparty_target_keys")),
        hexparty_target_delay_ms=_clamped_int(
            d.get("hexparty_target_delay_ms", HEXPARTY_DEFAULT_TARGET_DELAY_MS),
            HEXPARTY_DEFAULT_TARGET_DELAY_MS,
            0,
            1000,
        ),
        hexparty_conditions=_to_hexparty_conditions(d.get("hexparty_conditions")),
        hexparty_action=_to_hexparty_action(d.get("hexparty_action")),
    )


def profile_to_dict(profile: ProfileModel) -> dict[str, object]:
    raw_runtime_toggle_key = profile.runtime_toggle_key
    normalized_runtime_toggle_key = normalize_runtime_toggle_trigger(
        raw_runtime_toggle_key
    )
    runtime_toggle_key = normalized_runtime_toggle_key or (
        str(raw_runtime_toggle_key).strip() if raw_runtime_toggle_key else None
    )
    return {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "profile": {
            "name": profile.name,
            "favorite": bool(profile.favorite),
            # modification_keys moved to modkey_sets.json; intentionally omitted.
            "runtime_toggle_enabled": bool(profile.runtime_toggle_enabled),
            "runtime_toggle_key": runtime_toggle_key,
        },
        "events": [event_to_dict(e) for e in (profile.event_list or [])],
    }


def raw_profile_has_unused_data(data: Mapping[str, object]) -> bool:
    """True when on-disk JSON contains keys no longer part of the save contract."""
    root_keys = {str(k) for k in data.keys()}
    if not root_keys.issubset(_PROFILE_ROOT_KEYS):
        return True
    if "schema_version" not in data:
        return True

    raw_meta = data.get("profile")
    if raw_meta is None:
        return False
    meta = as_object_dict(raw_meta)
    if meta is None:
        return True
    if not set(meta.keys()).issubset(_PROFILE_META_KEYS):
        return True

    events_raw = data.get("events")
    if events_raw is None:
        return False
    if not isinstance(events_raw, list):
        return True
    for event_data in cast(list[object], events_raw):
        event_dict = as_object_dict(event_data)
        if event_dict is None:
            return True
        if not set(event_dict.keys()).issubset(_EVENT_KEYS):
            return True
        held = event_dict.get("held_screenshot")
        if held is None:
            continue
        held_dict = as_object_dict(held)
        if held_dict is None:
            return True
        if not set(held_dict.keys()).issubset(_HELD_SCREENSHOT_KEYS):
            return True
    return False


def profile_from_dict(d: Mapping[str, object]) -> ProfileModel:
    if not isinstance(d, dict):
        raise ValueError(f"Profile root must be an object, got {type(d).__name__}")
    ignored_invalid_data = False
    raw_meta: object = d.get("profile") or {}
    meta = as_object_dict(raw_meta)
    if meta is None:
        logger.warning("Ignoring invalid profile metadata: profile must be an object")
        meta = {}
        ignored_invalid_data = True
    events_raw: object = d.get("events") or []
    if not isinstance(events_raw, list):
        logger.warning("Ignoring invalid profile events: events must be a list")
        events_raw = []
        ignored_invalid_data = True
    events: list[EventModel] = []
    for index, event_data in enumerate(cast(list[object], events_raw), start=1):
        event_dict = as_object_dict(event_data)
        if event_dict is None:
            logger.warning(f"Ignoring invalid event #{index}: event must be an object")
            ignored_invalid_data = True
            continue
        try:
            events.append(event_from_dict(event_dict))
        except Exception as exc:
            logger.warning(f"Ignoring invalid event #{index}: {exc}")
            ignored_invalid_data = True
    # Unknown/legacy fields (e.g. modification_keys, independent_thread) are ignored.
    # load_profile(migrate=True) rewrites the file to the canonical schema.
    p = ProfileModel(
        name=_to_str_or_none(meta.get("name")),
        event_list=events,
        modification_keys=None,
        favorite=bool(meta.get("favorite", False)),
        runtime_toggle_enabled=bool(meta.get("runtime_toggle_enabled", False)),
        runtime_toggle_key=_to_str_or_none(meta.get("runtime_toggle_key")),
    )
    p.load_ignored_invalid_data = ignored_invalid_data
    _ensure_profile_defaults(p)
    return p


def _ensure_profile_defaults(p: ProfileModel) -> None:
    p.favorite = bool(p.favorite)
    p.runtime_toggle_enabled = bool(p.runtime_toggle_enabled)
    runtime_toggle_key = p.runtime_toggle_key
    normalized_toggle_key = normalize_runtime_toggle_trigger(runtime_toggle_key)
    if normalized_toggle_key:
        p.runtime_toggle_key = normalized_toggle_key
    else:
        p.runtime_toggle_key = (
            str(runtime_toggle_key).strip() if runtime_toggle_key else None
        )

    # Profile no longer owns modification keys.
    p.modification_keys = None

    if getattr(p, "event_list", None) is None:
        p.event_list = []

    for evt in p.event_list:
        evt.runtime_toggle_member = bool(evt.runtime_toggle_member)

    for e in p.event_list:
        e.use_event = bool(e.use_event)
        if not e.capture_size:
            e.capture_size = (100, 100)
        if not e.match_mode:
            e.match_mode = "pixel"
        e.invert_match = bool(e.invert_match)
        e.execute_action = bool(e.execute_action)
        e.wait_action = bool(e.wait_action)
        e.priority = int(e.priority or 0)
        if not e.conditions:
            e.conditions = {}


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
    """프로필 파일이 있는데 JSON 객체로 읽히지 않으면 그 이유. 없거나 정상이면 None.

    `load_profile`은 이런 파일을 빈 프로필로 돌려주므로, 불러온 뒤 다시 쓰는
    쪽은 먼저 확인해야 원본을 덮어쓰지 않는다.
    """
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
    """다시 저장할 프로필을 불러온다. 손상됐거나 무효 항목을 버린 채 읽혔으면
    저장하는 순간 원본이 사라지므로 ValueError로 거부한다."""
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
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = src.with_name(f"{src.name}.broken-{stamp}")
    index = 2
    while dst.exists():
        dst = src.with_name(f"{src.name}.broken-{stamp}-{index}")
        index += 1
    src.rename(dst)
    return dst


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
            _ensure_profile_defaults(profile)
            _log_perf(f"load_profile[{name}]", started)
            return profile
        changed = _normalize_loaded_event_names(profile)
        # Rewrite once to drop unused/legacy keys and normalize event names.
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
    _ensure_profile_defaults(p)
    _log_perf(f"load_profile[{name}]", started)
    return p


def save_profile(
    profiles_dir: Path, profile: ProfileModel, name: str | None = None
) -> Path:
    started = time.perf_counter()
    profiles_dir.mkdir(exist_ok=True)
    prof_name = (
        name or profile.name or "Unnamed"
    ).strip() or "Unnamed"
    profile.name = prof_name
    _ensure_profile_defaults(profile)

    path = _json_path(profiles_dir, prof_name)
    write_text_atomic(
        path, json.dumps(profile_to_dict(profile), ensure_ascii=False, indent=2)
    )
    signature = _profile_file_signature(path)
    if signature is not None:
        _PROFILE_META_CACHE[path] = (
            signature,
            bool(profile.favorite),
        )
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

    dst = _json_path(profiles_dir, new_name)
    if dst.exists():
        raise FileExistsError(f"'{new_name}' exists.")

    src_json = _json_path(profiles_dir, old_name)
    if src_json.exists():
        src_json.rename(dst)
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
