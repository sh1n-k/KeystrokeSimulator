"""게이지 마지막 칸·빈 칸 고르기: 멈춘 화면에서 한 번 클릭한다.

첫 칸 캡처는 화면 어디든 고르는 일이라 캡처 HUD(박스 이동·고정)를 쓴다. 마지막
칸과 빈 칸은 게이지가 이미 보이는 화면에서 점 하나만 찍으면 되므로, 주 화면을
한 번 찍어 멈춘 화면 위에서 클릭으로 끝낸다. 위젯은 `app/ui/point_picker.py`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from PIL import Image

from app.domain.capture_render import render_magnifier
from app.domain.gauge import CellState, classify_cell, gauge_cell_points
from app.domain.models import ColorTuple, Position
from app.engine.gauge_probe import grab_rect
from app.platform.system import MonitorUtils
from app.utils.i18n import txt

PickMode = Literal["end", "empty"]


@dataclass(frozen=True)
class GaugePointPicker:
    """멈춘 주 화면(캡처 좌표)에서의 미리보기 계산. 툴킷과 무관하다."""

    image: Image.Image
    mode: PickMode
    start: Position | None
    cells: int
    fill: ColorTuple | None
    empty: ColorTuple | None

    def color_at(self, pos: Position) -> tuple[int, int, int] | None:
        x, y = pos
        if not (0 <= x < self.image.width and 0 <= y < self.image.height):
            return None
        pixel = self.image.getpixel((x, y))
        if not isinstance(pixel, tuple):
            return None
        r, g, b = (int(c) for c in pixel[:3])
        return (r, g, b)

    def preview(self, pos: Position) -> list[tuple[Position, CellState]]:
        """마지막 칸 고르기: 커서를 끝으로 가정한 측정점과 그 자리의 칸 판정."""
        if self.mode != "end" or self.start is None or self.fill is None:
            return []
        return [
            (point, classify_cell(self.color_at(point), self.fill, self.empty))
            for point in gauge_cell_points(self.start, pos, self.cells)
        ]

    def magnifier(self, pos: Position) -> Image.Image:
        return render_magnifier(self.image, pos, pos, pad_color="black")

    def instruction(self) -> str:
        if self.mode == "end":
            return txt(
                "Click the center of the last cell (the end that empties first). Esc cancels.",
                "마지막 칸(가장 먼저 비는 쪽 끝)의 한가운데를 클릭하세요. Esc로 취소합니다.",
            )
        return txt(
            "Click the center of an empty cell. Esc cancels.",
            "비어 있는 칸의 한가운데를 클릭하세요. Esc로 취소합니다.",
        )


def capture_primary_screen(on_done: Callable[[Image.Image | None], None]) -> None:
    """주 화면을 실행과 같은 화면 백엔드로 찍는다. `on_done`은 작업 스레드에서
    불린다(받는 쪽이 메인 스레드로 넘긴다). 화면 크기는 메인 스레드에서 읽는다."""
    width, height = MonitorUtils.get_primary_size()
    rect = {"left": 0, "top": 0, "width": width, "height": height}

    def work() -> None:
        image: Image.Image | None = None
        try:
            frame = grab_rect(rect)
            image = frame.to_rgb_image() if frame is not None else None
        except Exception:
            image = None
        on_done(image)

    threading.Thread(target=work, daemon=True).start()
