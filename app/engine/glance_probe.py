"""작업 공간 'Glance에서 게이지 가져오기'의 화면 1회 캡처 및 스캔."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from PIL import Image

from app.domain.glance import DetectedGlanceGauge, find_glance_gauges_in_image
from app.domain.models import Position
from app.engine.gauge_probe import grab_rect
from app.engine.image_frame import ImageFrame
from app.engine.screen_backend import ScreenBackend, open_screen_backend

THUMB_PAD_X = 8
THUMB_PAD_Y = 8


@dataclass(frozen=True)
class GlanceScanItem:
    """감지된 게이지 1건과 확인 다이얼로그용 크롭 썸네일."""

    gauge: DetectedGlanceGauge
    thumbnail: Image.Image
    thumb_origin: Position


@dataclass(frozen=True)
class GlanceScanResult:
    items: tuple[GlanceScanItem, ...] = field(default_factory=tuple)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and bool(self.items)


def _frame_sampler(
    frame: ImageFrame,
) -> Callable[[int, int], tuple[int, int, int] | None]:
    w, h = frame.width, frame.height

    def sample(x: int, y: int) -> tuple[int, int, int] | None:
        if not (0 <= x < w and 0 <= y < h):
            return None
        b, g, r = frame.pixel_bgr(x, y)
        return (r, g, b)

    return sample


def scan_glance_on_screen(
    screen_bounds: Position,
    *,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> GlanceScanResult:
    """주 화면 전체를 1회 캡처해 Glance `/gl sync` 마커가 붙은 게이지를 찾는다."""
    rect = {
        "left": 0,
        "top": 0,
        "width": max(1, int(screen_bounds[0])),
        "height": max(1, int(screen_bounds[1])),
    }
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return GlanceScanResult(error="capture")
    sampler = _frame_sampler(frame)
    detected = find_glance_gauges_in_image(frame.width, frame.height, sampler)
    if not detected:
        return GlanceScanResult(error="not_found")
    full_img = frame.to_rgb_image()
    items: list[GlanceScanItem] = []
    for g in detected:
        rx, ry, rw, rh = g.row_rect
        x0 = max(0, rx - THUMB_PAD_X)
        y0 = max(0, ry - THUMB_PAD_Y)
        x1 = min(frame.width, rx + rw + THUMB_PAD_X)
        y1 = min(frame.height, ry + rh + THUMB_PAD_Y)
        crop = full_img.crop((x0, y0, x1, y1))
        items.append(GlanceScanItem(gauge=g, thumbnail=crop, thumb_origin=(x0, y0)))
    return GlanceScanResult(items=tuple(items))
