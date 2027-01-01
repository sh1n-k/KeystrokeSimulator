"""작업 공간 '자동 찾기' / '위치 확인'과 실행 시작 시 1회 자동 탐색.

실행 엔진과 같은 화면 백엔드(`grab_rect`)와 `app.domain.hexparty` 순수 디코더를 쓴다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from app.domain.hexparty import (
    HEXPARTY_DEFAULT_TOLERANCE,
    HexPartySnapshot,
    Position,
    decode_hexparty_grid,
    find_hexparty_in_image,
    hexparty_capture_bounds,
)
from app.engine.gauge_probe import grab_rect
from app.engine.image_frame import ImageFrame
from app.engine.screen_backend import ScreenBackend, open_screen_backend


@dataclass(frozen=True)
class HexPartyProbeResult:
    top_left: Position | None = None
    bottom_right: Position | None = None
    snapshot: HexPartySnapshot | None = None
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


def _frame_sampler(
    frame: ImageFrame, origin_x: int = 0, origin_y: int = 0
) -> Callable[[int, int], tuple[int, int, int] | None]:
    w, h = frame.width, frame.height

    def sample(x: int, y: int) -> tuple[int, int, int] | None:
        rx, ry = x - origin_x, y - origin_y
        if not (0 <= rx < w and 0 <= ry < h):
            return None
        b, g, r = frame.pixel_bgr(rx, ry)
        return (r, g, b)

    return sample


def locate_hexparty_on_screen(
    screen_bounds: Position,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> HexPartyProbeResult:
    """주 화면 전체를 1회 캡처해 HexParty 시그니처 마커로 위치와 배율을 자동 탐색한다."""
    rect = {
        "left": 0,
        "top": 0,
        "width": max(1, int(screen_bounds[0])),
        "height": max(1, int(screen_bounds[1])),
    }
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return HexPartyProbeResult(error="capture")
    sampler = _frame_sampler(frame)
    found = find_hexparty_in_image(
        frame.width, frame.height, sampler, tolerance=tolerance
    )
    if found is None:
        return HexPartyProbeResult(error="not_found")
    tl, br, _ = found
    snap = decode_hexparty_grid(sampler, tl, br, tolerance=tolerance)
    if not snap.valid:
        return HexPartyProbeResult(error="not_found")
    return HexPartyProbeResult(top_left=tl, bottom_right=br, snapshot=snap)


def probe_hexparty_at(
    top_left: Position,
    bottom_right: Position,
    screen_bounds: Position | None = None,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
    timeout_s: float = 2.0,
    opener: Callable[[list[dict[str, object]]], ScreenBackend] = open_screen_backend,
) -> HexPartyProbeResult:
    """지정된 HP 핵심 영역 좌표에서 HexParty 상태를 1회 읽는다."""
    left, top, width, height = hexparty_capture_bounds(
        top_left, bottom_right, include_power=True
    )
    if screen_bounds is not None:
        right = min(screen_bounds[0], left + width)
        bottom = min(screen_bounds[1], top + height)
        left, top = max(0, left), max(0, top)
        width, height = right - left, bottom - top
    if width < 1 or height < 1:
        return HexPartyProbeResult(error="outside")
    rect = {"left": left, "top": top, "width": width, "height": height}
    frame = grab_rect(rect, timeout_s=timeout_s, opener=opener)
    if frame is None:
        return HexPartyProbeResult(error="capture")
    sampler = _frame_sampler(frame, left, top)
    snap = decode_hexparty_grid(sampler, top_left, bottom_right, tolerance=tolerance)
    if not snap.valid:
        return HexPartyProbeResult(
            top_left=top_left, bottom_right=bottom_right, snapshot=snap, error="invalid"
        )
    return HexPartyProbeResult(top_left=top_left, bottom_right=bottom_right, snapshot=snap)
