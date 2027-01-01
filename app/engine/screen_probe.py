"""공용 화면 1회 캡처(probe) 유틸리티.

게이지 점 위치 확인, HexParty 자동 탐색·위치 확인, Glance 마커 스캔이 같은
화면 백엔드와 좌표 클램핑·샘플링 헬퍼를 공유한다.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from loguru import logger

from app.domain.models import Position
from app.engine.image_frame import ImageFrame
from app.engine.screen_backend import ScreenBackend, open_screen_backend


def full_screen_rect(screen_bounds: Position) -> dict[str, int]:
    return {
        "left": 0,
        "top": 0,
        "width": max(1, int(screen_bounds[0])),
        "height": max(1, int(screen_bounds[1])),
    }


def clamp_rect_to_bounds(
    left: int, top: int, right: int, bottom: int, bounds: Position | None
) -> dict[str, int] | None:
    """화면 경계 안으로 잘라낸 사각형. 완전히 벗어나면 None."""
    if bounds is not None:
        left, top = max(0, left), max(0, top)
        right, bottom = min(bounds[0], right), min(bounds[1], bottom)
    if right - left < 1 or bottom - top < 1:
        return None
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


def frame_rgb_sampler(
    frame: ImageFrame, origin_x: int = 0, origin_y: int = 0
) -> Callable[[int, int], tuple[int, int, int] | None]:
    """`ImageFrame`(BGR/BGRX)에서 화면 절대 좌표로 RGB를 읽는 경계 안전 샘플러."""
    w, h = frame.width, frame.height

    def sample(x: int, y: int) -> tuple[int, int, int] | None:
        rx, ry = x - origin_x, y - origin_y
        if not (0 <= rx < w and 0 <= ry < h):
            return None
        b, g, r = frame.pixel_bgr(rx, ry)
        return (r, g, b)

    return sample


def grab_rect(
    rect: dict[str, int],
    *,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> ImageFrame | None:
    """`rect`(캡처 좌표)를 실행과 같은 화면 백엔드로 한 번 찍는다. 실패하면 None."""
    group: dict[str, object] = {"rect": rect, "events": []}
    try:
        backend = opener([group])
    except Exception as exc:
        logger.warning(f"Screen grab could not open the screen: {exc}")
        return None
    try:
        deadline = time.monotonic() + timeout_s
        is_dead = getattr(backend, "is_dead", None)
        while time.monotonic() < deadline:
            if callable(is_dead) and is_dead() is True:
                break
            frames = backend.grab([group])
            if frames and frames[0] is not None:
                return frames[0]
            time.sleep(0.05)
    except Exception as exc:
        logger.warning(f"Screen grab could not read the screen: {exc}")
    finally:
        backend.close()
    return None
