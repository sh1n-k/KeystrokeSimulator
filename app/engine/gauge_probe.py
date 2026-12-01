"""작업 공간의 '점 위치 확인': 지금 화면에서 게이지 측정점을 한 번 읽는다.

실행 엔진과 같은 화면 백엔드(macOS SCStream, Windows mss)와 같은 칸 판정을 쓴다.
그래서 여기서 보이는 판정이 실행 중 판정과 같다. 화면을 여는 데 시간이 걸릴 수
있으므로 호출하는 쪽이 메인 스레드 밖에서 부른다.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from loguru import logger
from PIL import Image

from app.domain.gauge import CellState, classify_cell, gauge_value_from_states
from app.domain.models import Position
from app.engine.screen_backend import ScreenBackend, open_screen_backend

if TYPE_CHECKING:
    from app.engine.image_frame import ImageFrame

# 측정점 둘레 여백(px). 칸 모양이 보이도록 조금 넓게 찍는다.
PROBE_PADDING = 12


@dataclass(frozen=True)
class GaugeProbeRequest:
    """메인 스레드에서 이벤트 값으로 만든다(스레드에서 이벤트를 읽지 않는다)."""

    points: tuple[Position, ...]  # 화면 절대 좌표
    fill_rgb: tuple[int, int, int]
    empty_rgb: tuple[int, int, int] | None
    # macOS 주 화면 크기(SCStream이 화면 밖 영역을 거부한다). NSScreen은 메인
    # 스레드에서 읽어 넣는다. Windows는 None.
    screen_bounds: Position | None = None


@dataclass(frozen=True)
class GaugeProbe:
    image: Image.Image | None = None
    origin: Position = (0, 0)  # image 왼쪽 위의 화면 좌표
    states: tuple[CellState, ...] = field(default_factory=tuple)
    value: int | None = None
    error: str = ""

    def relative_points(self, points: Sequence[Position]) -> list[Position]:
        ox, oy = self.origin
        return [(x - ox, y - oy) for x, y in points]


def probe_rect(points: Sequence[Position], bounds: Position | None) -> dict[str, int] | None:
    left = min(x for x, _ in points) - PROBE_PADDING
    top = min(y for _, y in points) - PROBE_PADDING
    right = max(x for x, _ in points) + PROBE_PADDING + 1
    bottom = max(y for _, y in points) + PROBE_PADDING + 1
    if bounds is not None:
        # SCStream은 화면 밖 영역을 거부한다(processor와 같은 처리).
        left, top = max(0, left), max(0, top)
        right, bottom = min(bounds[0], right), min(bounds[1], bottom)
    if right - left < 1 or bottom - top < 1:
        return None
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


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
        while time.monotonic() < deadline:
            frames = backend.grab([group])
            if frames and frames[0] is not None:
                return frames[0]
            time.sleep(0.05)
    except Exception as exc:
        logger.warning(f"Screen grab could not read the screen: {exc}")
    finally:
        backend.close()
    return None


def run_gauge_probe(
    request: GaugeProbeRequest,
    *,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> GaugeProbe:
    rect = probe_rect(request.points, request.screen_bounds)
    if rect is None:
        return GaugeProbe(error="outside")
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return GaugeProbe(error="capture")
    origin = (rect["left"], rect["top"])
    fill_bgr = request.fill_rgb[::-1]
    empty_bgr = request.empty_rgb[::-1] if request.empty_rgb is not None else None
    states: list[CellState] = []
    for x, y in request.points:
        rx, ry = x - origin[0], y - origin[1]
        inside = 0 <= rx < frame.width and 0 <= ry < frame.height
        pixel = frame.pixel_bgr(rx, ry) if inside else None
        states.append(classify_cell(pixel, fill_bgr, empty_bgr))
    return GaugeProbe(
        image=frame.to_rgb_image(),
        origin=origin,
        states=tuple(states),
        value=gauge_value_from_states(states),
    )
