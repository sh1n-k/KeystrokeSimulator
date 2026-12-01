"""게이지(칸 수 바) 판정. 화면·툴킷과 무관한 순수 계산이다.

칸은 첫 칸부터 연속으로 칠해진다고 가정한다. 칠해진 칸 수가 게이지 값이고,
중간이 빈 프레임은 값을 알 수 없는 것(`None`)으로 본다.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from app.domain.models import (
    MAX_GAUGE_CELLS,
    MIN_GAUGE_CELLS,
    EventModel,
    GaugeCondition,
    Position,
)
from app.utils.i18n import txt

__all__ = ["MAX_GAUGE_CELLS", "MIN_GAUGE_CELLS"]
GAUGE_DROP_WINDOW_MIN_MS = 100
GAUGE_DROP_WINDOW_MAX_MS = 10_000


def gauge_start_position(event: EventModel) -> Position | None:
    """첫 칸 중심의 화면 절대 좌표."""
    if event.latest_position is None or event.clicked_position is None:
        return None
    return (
        event.latest_position[0] + event.clicked_position[0],
        event.latest_position[1] + event.clicked_position[1],
    )


def gauge_cell_points(start: Position, end: Position, cells: int) -> list[Position]:
    """첫 칸부터 마지막 칸까지 균등 간격의 칸 중심 좌표."""
    if cells < 2:
        return [start]
    sx, sy = start
    ex, ey = end
    step = cells - 1
    return [
        (round(sx + (ex - sx) * i / step), round(sy + (ey - sy) * i / step))
        for i in range(cells)
    ]


def count_filled_cells(filled: Sequence[bool]) -> int | None:
    """첫 칸부터 연속으로 칠해진 칸 수. 연속이 깨지면 None."""
    count = 0
    for flag in filled:
        if not flag:
            break
        count += 1
    if any(filled[count:]):
        return None
    return count


def drop_detected(window_values: Iterable[int], current: int, cells: int) -> bool:
    """최근 값들(현재 포함)의 최고값 - 현재값 >= cells이면 급감이다."""
    peak = max(window_values, default=current)
    return cells > 0 and max(peak, current) - current >= cells


def gauge_condition_matches(
    condition: GaugeCondition, value: int | None, dropping: bool
) -> bool:
    """값을 모르면 어떤 조건도 거짓이다."""
    if value is None:
        return False
    if condition.min_cells is not None and value < condition.min_cells:
        return False
    if condition.max_cells is not None and value > condition.max_cells:
        return False
    if condition.drop is not None and dropping != condition.drop:
        return False
    return True


def gauge_condition_valid(condition: GaugeCondition) -> bool:
    if condition.min_cells is None and condition.max_cells is None and condition.drop is None:
        return False
    for bound in (condition.min_cells, condition.max_cells):
        if bound is not None and bound < 0:
            return False
    if (
        condition.min_cells is not None
        and condition.max_cells is not None
        and condition.min_cells > condition.max_cells
    ):
        return False
    return True


def gauge_range_text(condition: GaugeCondition) -> str:
    """'≤3', '4~6', '≥7', '=5'. 범위가 없으면 빈 문자열."""
    lo, hi = condition.min_cells, condition.max_cells
    if lo is None and hi is None:
        return ""
    if lo is None:
        return f"≤{hi}"
    if hi is None:
        return f"≥{lo}"
    if lo == hi:
        return f"={lo}"
    return f"{lo}~{hi}"


def gauge_condition_text(name: str, condition: GaugeCondition) -> str:
    parts = [name]
    if range_text := gauge_range_text(condition):
        parts.append(range_text)
    if condition.drop is True:
        parts.append(txt("drop", "급감"))
    elif condition.drop is False:
        parts.append(txt("no drop", "급감 아님"))
    return " ".join(parts)


def gauge_value_text(name: str, value: int | None, cells: int) -> str:
    """실행 창 표시: 'HP 7/10 (70%)', 모르면 'HP ?/10'."""
    if value is None or cells <= 0:
        return f"{name} ?/{cells}"
    return f"{name} {value}/{cells} ({round(value * 100 / cells)}%)"
