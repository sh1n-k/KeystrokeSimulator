"""실행 엔진용 이벤트 컴파일과 캡처 그룹 병합.

`EventModel` 목록을 `KeystrokeProcessor`·`cycle_decision`이 쓰는 `EventData`로
변환하고, 가까운 영역끼리 `CaptureGroup`으로 묶는다.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NotRequired, TypedDict

from loguru import logger

from app.domain.gauge import gauge_cell_points, gauge_start_position
from app.domain.glance_strip import (
    GlanceStripCondition,
    glance_strip_capture_bounds,
)
from app.domain.hexparty import (
    HEXPARTY_UNITS,
    HexPartyAction,
    HexPartyCondition,
    HexPartySnapshot,
    Position,
    hexparty_capture_bounds,
)
from app.domain.models import EventModel, GaugeCondition
from app.engine.image_frame import ImageFrame, Pixel
from app.engine.modification_keys import normalize_key_name
from app.platform.system import MonitorUtils

Rect = dict[str, int]


class CheckPoint(TypedDict):
    pos: tuple[int, int]
    color: Pixel


class EventData(TypedDict):
    name: str
    mode: str
    invert: bool
    key: str | None
    center_x: int
    center_y: int
    dur: float | None
    rand: float | None
    # 키를 뗀 뒤 다시 누르지 않는 시간(초). 0이면 없음.
    cooldown_s: NotRequired[float]
    exec: bool
    group: str | None
    priority: int
    conds: dict[str, bool]
    gconds: NotRequired[dict[str, GaugeCondition]]
    runtime_toggle_member: bool
    region_w: int
    region_h: int
    rel_x: int
    rel_y: int
    screenless: NotRequired[bool]
    wait: NotRequired[bool]
    check_points: NotRequired[list[CheckPoint]]
    ref_bgr: NotRequired[Pixel]
    capture_rect: NotRequired[Rect]
    # 게이지: 칸 중심 좌표(center 기준 상대), 채움 색, 칸 수, 급감 기준
    gauge_points: NotRequired[list[tuple[int, int]]]
    gauge_bgr: NotRequired[Pixel]
    gauge_empty_bgr: NotRequired[Pixel]
    gauge_cells: NotRequired[int]
    gauge_window_s: NotRequired[float]
    gauge_drop_cells: NotRequired[int]
    # HexParty 소스 및 조건/동적 대상 선택
    hp_top_left: NotRequired[Position | None]
    hp_bottom_right: NotRequired[Position | None]
    hp_target_keys: NotRequired[dict[str, str]]
    hp_target_delay_s: NotRequired[float]
    hp_conds: NotRequired[list[HexPartyCondition]]
    hp_action: NotRequired[HexPartyAction | None]
    hp_unit_keys: NotRequired[dict[str, str]]
    hp_selected_unit: NotRequired[str]
    target_key: NotRequired[str | None]
    target_delay_s: NotRequired[float]
    # Glance KS 전용 스트립 소스 및 조건
    gs_top_left: NotRequired[Position | None]
    gs_bottom_right: NotRequired[Position | None]
    gs_conds: NotRequired[list[GlanceStripCondition]]


# 실행 창 표시용 게이지 값: (이벤트 이름, 칸 수 또는 None, 전체 칸 수)
GaugeReading = tuple[str, int | None, int]
# 실행 창 표시용 HexParty 값: (이벤트 이름, HexPartySnapshot)
HexPartyReading = tuple[str, HexPartySnapshot]


class CaptureGroup(TypedDict):
    rect: Rect
    events: list[EventData]


def cooldown_seconds(e: EventModel) -> float:
    return max(0, int(e.cooldown_ms or 0)) / 1000.0


def normalize_unit_keys(
    e: EventModel,
    key_codes: dict[str, int],
    warn_unsupported: Callable[[str, str], None] | None = None,
) -> dict[str, str]:
    if e.hexparty_action is None:
        return {}
    out: dict[str, str] = {}
    for unit, raw_key in e.hexparty_action.unit_key_map().items():
        norm = normalize_key_name(key_codes, raw_key)
        if norm is not None:
            out[unit] = norm
        elif raw_key.strip() and warn_unsupported is not None:
            warn_unsupported(e.event_name or "Unknown", raw_key.strip())
    return out


def build_gauge_event_data(e: EventModel) -> EventData | None:
    """게이지는 상태 전용이다. 조건·키는 쓰지 않고 칸 수만 만든다.

    center는 칸 좌표를 감싸는 사각형의 왼쪽 위이고, region_w/h가 그 크기다.
    """
    start = gauge_start_position(e)
    end = e.gauge_end_position
    if start is None or end is None or e.ref_pixel_value is None:
        return None
    cells = int(e.gauge_cells)
    points = gauge_cell_points(start, end, cells)
    left = min(x for x, _ in points)
    top = min(y for _, y in points)
    ref_rgb = e.ref_pixel_value[:3]
    data: EventData = {
        "name": e.event_name or "Unknown",
        "mode": "gauge",
        "invert": False,
        "key": None,
        "center_x": left,
        "center_y": top,
        "dur": None,
        "rand": None,
        "exec": False,
        "group": None,
        "priority": e.priority,
        "conds": {},
        "gconds": {},
        "runtime_toggle_member": False,
        "wait": False,
        "region_w": max(x for x, _ in points) - left + 1,
        "region_h": max(y for _, y in points) - top + 1,
        "rel_x": 0,
        "rel_y": 0,
        "gauge_points": [(x - left, y - top) for x, y in points],
        "gauge_bgr": (int(ref_rgb[2]), int(ref_rgb[1]), int(ref_rgb[0])),
        "gauge_cells": cells,
        "gauge_window_s": max(0, int(e.gauge_drop_window_ms)) / 1000.0,
        "gauge_drop_cells": int(e.gauge_drop_cells),
    }
    empty = e.gauge_empty_value
    if empty is not None and len(empty) >= 3:
        data["gauge_empty_bgr"] = (int(empty[2]), int(empty[1]), int(empty[0]))
    return data


def build_hexparty_event_data(e: EventModel, key_codes: dict[str, int]) -> EventData:
    top_left: Position | None = None
    if e.latest_position is not None and e.clicked_position is not None:
        top_left = (
            e.latest_position[0] + e.clicked_position[0],
            e.latest_position[1] + e.clicked_position[1],
        )
    bottom_right = e.hexparty_end_position
    if top_left is not None and bottom_right is not None:
        left, top, width, height = hexparty_capture_bounds(
            top_left, bottom_right, include_power=True
        )
    else:
        left, top, width, height = 0, 0, 1, 1
    target_keys: dict[str, str] = {}
    for unit, raw_key in (e.hexparty_target_keys or {}).items():
        if unit not in HEXPARTY_UNITS or not raw_key:
            continue
        norm = normalize_key_name(key_codes, raw_key)
        if norm is not None:
            target_keys[unit] = norm
    return {
        "name": e.event_name or "Unknown",
        "mode": "hexparty",
        "invert": False,
        "key": None,
        "center_x": left,
        "center_y": top,
        "dur": None,
        "rand": None,
        "exec": False,
        "group": None,
        "priority": e.priority,
        "conds": {},
        "gconds": {},
        "runtime_toggle_member": False,
        "wait": False,
        "region_w": width,
        "region_h": height,
        "rel_x": 0,
        "rel_y": 0,
        "hp_top_left": top_left,
        "hp_bottom_right": bottom_right,
        "hp_target_keys": target_keys,
        "hp_target_delay_s": max(0, int(e.hexparty_target_delay_ms or 0)) / 1000.0,
    }


def build_glance_strip_event_data(e: EventModel) -> EventData:
    top_left: Position | None = None
    if e.latest_position is not None and e.clicked_position is not None:
        top_left = (
            e.latest_position[0] + e.clicked_position[0],
            e.latest_position[1] + e.clicked_position[1],
        )
    bottom_right = e.glance_strip_end_position
    if top_left is not None and bottom_right is not None:
        left, top, width, height = glance_strip_capture_bounds(top_left, bottom_right)
    else:
        left, top, width, height = 0, 0, 1, 1
    return {
        "name": e.event_name or "Unknown",
        "mode": "glance_strip",
        "invert": False,
        "key": None,
        "center_x": left,
        "center_y": top,
        "dur": None,
        "rand": None,
        "exec": False,
        "group": None,
        "priority": e.priority,
        "conds": {},
        "gconds": {},
        "runtime_toggle_member": False,
        "wait": False,
        "region_w": width,
        "region_h": height,
        "rel_x": 0,
        "rel_y": 0,
        "gs_top_left": top_left,
        "gs_bottom_right": bottom_right,
    }


def _resolve_event_key(
    e: EventModel,
    key_codes: dict[str, int],
    warn_unsupported: Callable[[str, str], None] | None,
) -> str | None:
    if e.wait_action:
        return None
    raw_key = e.key_to_enter
    key = normalize_key_name(key_codes, raw_key) if raw_key else None
    if raw_key and raw_key.strip() and key is None and warn_unsupported is not None:
        warn_unsupported(e.event_name or "Unknown", raw_key.strip())
    return key


def compile_events(
    raw_events: list[EventModel],
    key_codes: dict[str, int],
    *,
    warn_unsupported: Callable[[str, str], None] | None = None,
) -> list[EventData]:
    events_data: list[EventData] = []
    for e in raw_events:
        if not e.use_event or not e.has_processor_inputs():
            continue

        if e.is_glance_strip():
            events_data.append(build_glance_strip_event_data(e))
            continue

        if e.is_hexparty():
            events_data.append(build_hexparty_event_data(e, key_codes))
            continue

        if e.is_screenless_input():
            key = _resolve_event_key(e, key_codes, warn_unsupported)
            hp_unit_keys = normalize_unit_keys(e, key_codes, warn_unsupported)
            events_data.append(
                {
                    "name": e.event_name or "Unknown",
                    "mode": "none",
                    "invert": False,
                    "key": key,
                    "center_x": 0,
                    "center_y": 0,
                    "dur": e.press_duration_ms,
                    "rand": e.randomization_ms,
                    "cooldown_s": cooldown_seconds(e),
                    "exec": e.execute_action,
                    "group": e.group_id,
                    "priority": e.priority,
                    "conds": e.conditions,
                    "gconds": e.gauge_conditions,
                    "hp_conds": list(e.hexparty_conditions),
                    "hp_action": e.hexparty_action,
                    "hp_unit_keys": hp_unit_keys,
                    "gs_conds": list(e.glance_strip_conditions),
                    "runtime_toggle_member": bool(e.runtime_toggle_member),
                    "wait": bool(e.wait_action),
                    "region_w": 1,
                    "region_h": 1,
                    "rel_x": 0,
                    "rel_y": 0,
                    "screenless": True,
                }
            )
            continue

        mode = e.match_mode or "pixel"
        latest_position = e.latest_position
        clicked_position = e.clicked_position
        if latest_position is None or clicked_position is None:
            continue

        if e.is_gauge():
            if gauge := build_gauge_event_data(e):
                events_data.append(gauge)
            continue

        center_x = latest_position[0] + clicked_position[0]
        center_y = latest_position[1] + clicked_position[1]
        key = _resolve_event_key(e, key_codes, warn_unsupported)

        evt_data: EventData = {
            "name": e.event_name or "Unknown",
            "mode": mode,
            "invert": e.invert_match,
            "key": key,
            "center_x": center_x,
            "center_y": center_y,
            "dur": e.press_duration_ms,
            "rand": e.randomization_ms,
            "cooldown_s": cooldown_seconds(e),
            "exec": e.execute_action,
            "group": e.group_id,
            "priority": e.priority,
            "conds": e.conditions,
            "gconds": e.gauge_conditions,
            "hp_conds": list(e.hexparty_conditions),
            "hp_action": e.hexparty_action,
            "hp_unit_keys": normalize_unit_keys(e, key_codes, warn_unsupported),
            "gs_conds": list(e.glance_strip_conditions),
            "runtime_toggle_member": bool(e.runtime_toggle_member),
            "wait": bool(e.wait_action),
            "region_w": 1,
            "region_h": 1,
            "rel_x": 0,
            "rel_y": 0,
        }

        if evt_data["mode"] == "region":
            r_size = e.region_size
            w, h = r_size if r_size else (20, 20)
            evt_data["region_w"], evt_data["region_h"] = w, h

            if e.held_screenshot:
                full_img = ImageFrame.from_rgb_image(e.held_screenshot)
                cx, cy = clicked_position
                base_x, base_y = cx - w // 2, cy - h // 2
                y1, y2 = max(0, base_y), min(full_img.height, base_y + h)
                x1, x2 = max(0, base_x), min(full_img.width, base_x + w)
                ref_img = full_img.crop(x1, y1, x2 - x1, y2 - y1)
                rh, rw = ref_img.height, ref_img.width
                if rh > 0 and rw > 0:
                    dx, dy = x1 - base_x, y1 - base_y
                    n = max(5, min(25, (rw * rh) // 100))
                    cols = max(2, int(n**0.5))
                    rows = max(2, (n + cols - 1) // cols)
                    pts = list(
                        dict.fromkeys(
                            (
                                int((rw - 1) * c / (cols - 1)),
                                int((rh - 1) * r / (rows - 1)),
                            )
                            for r in range(rows)
                            for c in range(cols)
                        )
                    )
                    evt_data["check_points"] = [
                        {
                            "pos": (dx + px, dy + py),
                            "color": ref_img.pixel_bgr(px, py),
                        }
                        for px, py in pts
                    ]
            if "check_points" not in evt_data:
                continue
        else:
            if e.ref_pixel_value is None:
                continue
            ref_rgb = e.ref_pixel_value[:3]
            evt_data["ref_bgr"] = (
                int(ref_rgb[2]),
                int(ref_rgb[1]),
                int(ref_rgb[0]),
            )

        events_data.append(evt_data)

    return events_data


def build_capture_rect(evt: EventData) -> Rect:
    cx, cy = evt["center_x"], evt["center_y"]
    if evt["mode"] in ("gauge", "hexparty", "glance_strip"):
        return {
            "top": cy,
            "left": cx,
            "width": evt["region_w"],
            "height": evt["region_h"],
        }
    if evt["mode"] == "region":
        w, h = evt["region_w"], evt["region_h"]
        return {"top": cy - h // 2, "left": cx - w // 2, "width": w, "height": h}
    return {"top": cy, "left": cx, "width": 1, "height": 1}


def clamp_to_screen(rect: Rect, screen_w: int, screen_h: int) -> Rect | None:
    left = max(0, rect["left"])
    top = max(0, rect["top"])
    right = min(screen_w, rect["left"] + rect["width"])
    bottom = min(screen_h, rect["top"] + rect["height"])
    if right - left < 1 or bottom - top < 1:
        return None
    return {
        "left": left,
        "top": top,
        "width": right - left,
        "height": bottom - top,
    }


def _rect_area(rect: Rect) -> int:
    return max(1, rect["width"]) * max(1, rect["height"])


def _merge_rects(rect_a: Rect, rect_b: Rect) -> Rect:
    left = min(rect_a["left"], rect_b["left"])
    top = min(rect_a["top"], rect_b["top"])
    right = max(rect_a["left"] + rect_a["width"], rect_b["left"] + rect_b["width"])
    bottom = max(rect_a["top"] + rect_a["height"], rect_b["top"] + rect_b["height"])
    return {
        "left": left,
        "top": top,
        "width": max(1, right - left),
        "height": max(1, bottom - top),
    }


def _assign_group_relative_coords(group: CaptureGroup) -> None:
    rect = group["rect"]
    for evt in group["events"]:
        evt["rel_x"] = evt["center_x"] - rect["left"]
        evt["rel_y"] = evt["center_y"] - rect["top"]


def build_capture_groups(
    events_data: list[EventData],
    *,
    os_type: str,
    screen_size_fn: Callable[[], tuple[int, int]] = MonitorUtils.get_primary_size,
) -> list[CaptureGroup]:
    if not events_data:
        return []

    max_group_area = 250_000
    max_gap = 160
    sorted_events = sorted(
        events_data,
        key=lambda evt: (evt["center_x"], evt["center_y"], evt.get("name", "")),
    )
    groups: list[CaptureGroup] = []

    # 화면 밖 영역을 거부하는 것은 SCStream 제약이다. mss 는 전역 좌표를
    # 그대로 잡으므로 Windows 에서는 손대지 않는다.
    bounds = screen_size_fn() if os_type == "Darwin" else None
    for evt in sorted_events:
        if evt.get("screenless"):
            continue
        if evt.get("mode") == "hexparty" and (
            evt.get("hp_top_left") is None or evt.get("hp_bottom_right") is None
        ):
            continue
        if evt.get("mode") == "glance_strip" and (
            evt.get("gs_top_left") is None or evt.get("gs_bottom_right") is None
        ):
            continue
        evt_rect_raw = build_capture_rect(evt)
        clamped = clamp_to_screen(evt_rect_raw, *bounds) if bounds else evt_rect_raw
        if clamped is None:
            size = f"{bounds[0]}x{bounds[1]}" if bounds else "screen"
            logger.warning(
                f"Event '{evt.get('name', '?')}': capture point is outside the "
                f"screen ({size}); event will never match"
            )
            continue
        evt["capture_rect"] = clamped
        if not groups:
            groups.append({"rect": clamped.copy(), "events": [evt]})
            continue

        current = groups[-1]
        current_rect = current["rect"]
        merged = _merge_rects(current_rect, clamped)
        gap_x = max(
            clamped["left"] - (current_rect["left"] + current_rect["width"]),
            current_rect["left"] - (clamped["left"] + clamped["width"]),
            0,
        )
        gap_y = max(
            clamped["top"] - (current_rect["top"] + current_rect["height"]),
            current_rect["top"] - (clamped["top"] + clamped["height"]),
            0,
        )
        if _rect_area(merged) > max_group_area or gap_x > max_gap or gap_y > max_gap:
            groups.append({"rect": clamped.copy(), "events": [evt]})
            continue

        current["rect"] = merged
        current["events"].append(evt)

    for group in groups:
        _assign_group_relative_coords(group)
    return groups
