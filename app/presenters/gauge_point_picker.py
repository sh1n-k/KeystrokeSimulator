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
from app.domain.gauge import (
    CellState,
    classify_cell,
    gauge_cell_points,
    gauge_pick_issues,
)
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

    def pick_warning(self, pos: Position) -> str:
        """마지막 칸을 `pos`로 정하면 게이지처럼 보이지 않는 이유(없으면 빈 문자열)."""
        if self.mode != "end" or self.start is None:
            return ""
        issues = gauge_pick_issues(
            [state for _point, state in self.preview(pos)], self.start, pos, self.cells
        )
        reasons = {
            "unreadable": txt(
                "some points are on neither the fill nor the empty color",
                "일부 측정점이 채움 색도 빈 칸 색도 아닙니다",
            ),
            "gap": txt(
                "filled cells aren't contiguous from the first cell",
                "첫 칸부터 연속으로 채워져 있지 않습니다",
            ),
            "spacing": txt(
                "cells are too close together",
                "칸 사이 간격이 너무 좁습니다",
            ),
        }
        if not issues:
            return ""
        return txt(
            "Last cell set, but {why}. Check the points or undo with ⌘Z.",
            "마지막 칸을 지정했지만 {why}. 측정점을 확인하거나 ⌘Z로 되돌리세요.",
            why=", ".join(reasons[i] for i in issues),
        )

    def magnifier(self, pos: Position) -> Image.Image:
        return render_magnifier(self.image, pos, pos, pad_color="black")

    def instruction(self) -> str:
        if self.mode == "end":
            text = txt(
                "Click the center of the last cell (the end that empties first). Esc cancels.",
                "마지막 칸(가장 먼저 비는 쪽 끝)의 한가운데를 클릭하세요. Esc로 취소합니다.",
            )
            if self.empty is None:
                text += txt(
                    " Set the empty color first and misplaced points show red.",
                    " 빈 칸 색을 먼저 지정하면 잘못 놓인 측정점이 빨강으로 보입니다.",
                )
            return text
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
