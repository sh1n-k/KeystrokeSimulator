"""작업 공간 'Glance 가져오기'의 화면 1회 캡처 및 스캔."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from PIL import Image

from app.domain.glance import (
    DetectedGlanceGauge,
    DetectedGlancePixel,
    find_glance_all_in_image,
)
from app.domain.models import Position
from app.engine.screen_backend import ScreenBackend, open_screen_backend
from app.engine.screen_probe import frame_rgb_sampler, full_screen_rect, grab_rect

THUMB_PAD_X = 8
THUMB_PAD_Y = 8


@dataclass(frozen=True)
class GlanceScanItem:
    """감지된 게이지 1건과 확인 다이얼로그용 크롭 썸네일."""

    gauge: DetectedGlanceGauge
    thumbnail: Image.Image
    thumb_origin: Position


@dataclass(frozen=True)
class GlancePixelScanItem:
    """감지된 상태 박스·주문 슬롯 1건과 확인 다이얼로그용 크롭 썸네일."""

    pixel: DetectedGlancePixel
    thumbnail: Image.Image
    thumb_origin: Position


@dataclass(frozen=True)
class GlanceScanResult:
    items: tuple[GlanceScanItem, ...] = field(default_factory=tuple)
    pixel_items: tuple[GlancePixelScanItem, ...] = field(default_factory=tuple)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and (bool(self.items) or bool(self.pixel_items))


def scan_glance_on_screen(
    screen_bounds: Position,
    *,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> GlanceScanResult:
    """주 화면 전체를 1회 캡처해 Glance `/gl sync` 게이지·상태 박스·주문 슬롯을 찾는다."""
    rect = full_screen_rect(screen_bounds)
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return GlanceScanResult(error="capture")
    sampler = frame_rgb_sampler(frame)
    detected = find_glance_all_in_image(frame.width, frame.height, sampler)
    if not detected.gauges and not detected.pixels:
        return GlanceScanResult(error="not_found")

    gauge_items: list[GlanceScanItem] = []
    for g in detected.gauges:
        rx, ry, rw, rh = g.row_rect
        x0 = max(0, rx - THUMB_PAD_X)
        y0 = max(0, ry - THUMB_PAD_Y)
        x1 = min(frame.width, rx + rw + THUMB_PAD_X)
        y1 = min(frame.height, ry + rh + THUMB_PAD_Y)
        crop = frame.crop(x0, y0, x1 - x0, y1 - y0).to_rgb_image()
        gauge_items.append(GlanceScanItem(gauge=g, thumbnail=crop, thumb_origin=(x0, y0)))

    pixel_items: list[GlancePixelScanItem] = []
    for p in detected.pixels:
        rx, ry, rw, rh = p.crop_rect
        pad_x = 4 if p.category == "slot" else THUMB_PAD_X
        pad_y = 4 if p.category == "slot" else THUMB_PAD_Y
        x0 = max(0, rx - pad_x)
        y0 = max(0, ry - pad_y)
        x1 = min(frame.width, rx + rw + pad_x)
        y1 = min(frame.height, ry + rh + pad_y)
        crop = frame.crop(x0, y0, x1 - x0, y1 - y0).to_rgb_image()
        pixel_items.append(
            GlancePixelScanItem(pixel=p, thumbnail=crop, thumb_origin=(x0, y0))
        )

    return GlanceScanResult(items=tuple(gauge_items), pixel_items=tuple(pixel_items))
