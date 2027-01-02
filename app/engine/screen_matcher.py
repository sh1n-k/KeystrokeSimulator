"""캡처 프레임에 대한 픽셀·영역·게이지·HexParty 매칭 순수 함수 모음."""

from __future__ import annotations

from typing import Any

from loguru import logger

from app.domain.gauge import CellState, classify_cell, gauge_value_from_states
from app.domain.glance_strip import GlanceStripSnapshot, decode_glance_strip_grid
from app.domain.hexparty import HexPartySnapshot, decode_hexparty_grid
from app.engine.event_compiler import EventData
from app.engine.image_frame import ImageFrame
from app.engine.screen_probe import frame_rgb_sampler


def extract_roi(
    img: ImageFrame,
    evt: EventData,
    warn_logged: set[str] | None = None,
    *,
    log: Any = logger,
) -> ImageFrame | None:
    """이미지에서 관심 영역(ROI) 추출."""
    w, h = evt["region_w"], evt["region_h"]
    x, y = evt["rel_x"] - w // 2, evt["rel_y"] - h // 2

    if x < 0 or y < 0 or x + w > img.width or y + h > img.height:
        name = evt.get("name", "?")
        if warn_logged is not None and name not in warn_logged:
            warn_logged.add(name)
            log.warning(
                f"Event '{name}': ROI extraction failed — "
                f"region_size({w}×{h}) exceeds capture area "
                f"({img.width}×{img.height}). Matching will always return False."
            )
        return None

    return img.crop(x, y, w, h)


def check_event_match(
    img: ImageFrame,
    evt: EventData,
    warn_logged: set[str] | None = None,
    *,
    log: Any = logger,
) -> bool:
    if evt.get("screenless"):
        return True
    matched = False
    evaluated = False
    try:
        if evt["mode"] == "region":
            check_points = evt.get("check_points")
            if not check_points:
                return False
            roi = extract_roi(img, evt, warn_logged, log=log)
            if roi is None:
                return False

            for pt in check_points:
                px, py = pt["pos"]
                if px < 0 or py < 0 or py >= roi.height or px >= roi.width:
                    continue
                if roi.pixel_bgr(px, py) != pt["color"]:
                    matched = False
                    evaluated = True
                    break
            else:
                matched = True
                evaluated = True
        else:
            ref_bgr = evt.get("ref_bgr")
            if ref_bgr is None:
                return False
            py, px = evt["rel_y"], evt["rel_x"]
            if px < 0 or py < 0 or py >= img.height or px >= img.width:
                return False
            matched = img.pixel_bgr(px, py) == ref_bgr
            evaluated = True
    except Exception:
        return False
    if evt.get("invert") and evaluated:
        return not matched
    return matched


def read_gauge_frame(img: ImageFrame, evt: EventData) -> int | None:
    """칠해진 칸 수. 좌표가 밖이거나 빈 칸 색 지정 시 둘 다 아닌 칸이 있으면 None."""
    bgr = evt.get("gauge_bgr")
    points = evt.get("gauge_points")
    if bgr is None or not points:
        return None
    empty = evt.get("gauge_empty_bgr")
    states: list[CellState] = []
    for dx, dy in points:
        x, y = evt["rel_x"] + dx, evt["rel_y"] + dy
        if not (0 <= x < img.width and 0 <= y < img.height):
            return None
        states.append(classify_cell(img.pixel_bgr(x, y), bgr, empty))
    return gauge_value_from_states(states)


def read_hexparty_frame(img: ImageFrame, evt: EventData) -> HexPartySnapshot:
    tl = evt.get("hp_top_left")
    br = evt.get("hp_bottom_right")
    if tl is None or br is None:
        return HexPartySnapshot(valid=False)
    origin_x = evt["center_x"] - evt["rel_x"]
    origin_y = evt["center_y"] - evt["rel_y"]
    return decode_hexparty_grid(frame_rgb_sampler(img, origin_x, origin_y), tl, br)


def read_glance_strip_frame(img: ImageFrame, evt: EventData) -> GlanceStripSnapshot:
    tl = evt.get("gs_top_left")
    br = evt.get("gs_bottom_right")
    if tl is None or br is None:
        return GlanceStripSnapshot(valid=False)
    origin_x = evt["center_x"] - evt["rel_x"]
    origin_y = evt["center_y"] - evt["rel_y"]
    return decode_glance_strip_grid(frame_rgb_sampler(img, origin_x, origin_y), tl, br)
