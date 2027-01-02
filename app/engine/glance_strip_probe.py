"""작업 공간 '자동 찾기' / '위치 확인'과 실행 시작 시 1회 자동 탐색 (Glance KsStrip)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.domain.glance_strip import (
    GlanceStripSnapshot,
    Position,
    decode_glance_strip_grid,
    find_glance_strip_in_image,
    glance_strip_capture_bounds,
)
from app.domain.hexparty import HEXPARTY_DEFAULT_TOLERANCE
from app.engine.screen_backend import ScreenBackend, open_screen_backend
from app.engine.screen_probe import (
    clamp_rect_to_bounds,
    frame_rgb_sampler,
    full_screen_rect,
    grab_rect,
)


@dataclass(frozen=True)
class GlanceStripProbeResult:
    top_left: Position | None = None
    bottom_right: Position | None = None
    snapshot: GlanceStripSnapshot | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return (
            not self.error
            and self.top_left is not None
            and self.bottom_right is not None
            and self.snapshot is not None
            and self.snapshot.valid
        )


def locate_glance_strip_on_screen(
    screen_bounds: Position,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> GlanceStripProbeResult:
    rect = full_screen_rect(screen_bounds)
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return GlanceStripProbeResult(error="capture")
    sampler = frame_rgb_sampler(frame)
    found = find_glance_strip_in_image(
        frame.width, frame.height, sampler, tolerance=tolerance
    )
    if found is None:
        return GlanceStripProbeResult(error="not_found")
    tl, br = found
    snap = decode_glance_strip_grid(sampler, tl, br, tolerance=tolerance)
    if not snap.valid:
        return GlanceStripProbeResult(error="not_found")
    return GlanceStripProbeResult(top_left=tl, bottom_right=br, snapshot=snap)


def probe_glance_strip_at(
    top_left: Position,
    bottom_right: Position,
    screen_bounds: Position | None = None,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> GlanceStripProbeResult:
    left, top, width, height = glance_strip_capture_bounds(top_left, bottom_right)
    rect = clamp_rect_to_bounds(left, top, left + width, top + height, screen_bounds)
    if rect is None:
        return GlanceStripProbeResult(error="outside")
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return GlanceStripProbeResult(error="capture")
    sampler = frame_rgb_sampler(frame, rect["left"], rect["top"])
    snap = decode_glance_strip_grid(sampler, top_left, bottom_right, tolerance=tolerance)
    if not snap.valid:
        return GlanceStripProbeResult(
            top_left=top_left, bottom_right=bottom_right, snapshot=snap, error="invalid"
        )
    return GlanceStripProbeResult(top_left=top_left, bottom_right=bottom_right, snapshot=snap)
