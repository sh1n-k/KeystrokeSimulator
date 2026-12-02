"""게이지(칸 수 바) 판정. 화면·툴킷과 무관한 순수 계산이다.

칸은 첫 칸부터 연속으로 칠해진다고 가정한다. 칠해진 칸 수가 게이지 값이고,
중간이 빈 프레임은 값을 알 수 없는 것(`None`)으로 본다.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Literal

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


# 측정점 판정: 채움 색, 빈 칸 색(지정했을 때), 둘 다 아님, 캡처 밖
CellState = Literal["filled", "empty", "other", "outside"]

# 마지막 칸을 고를 때 칸 하나 간격이 이보다 좁으면(px) 잘못 찍었을 가능성이 크다.
GAUGE_MIN_CELL_SPACING = 3
# 마지막 칸 지정 순간의 측정 결과로 본 의심 사유
GaugePickIssue = Literal["unreadable", "gap", "spacing"]


def classify_cell(
    pixel: Sequence[int] | None,
    fill: Sequence[int],
    empty: Sequence[int] | None,
) -> CellState:
    """채움 색과 같으면 칠해짐. 빈 칸 색을 지정했으면 그 색일 때만 비어 있음이고,
    둘 다 아니면 알 수 없는 칸이다. 지정하지 않았으면 채움 색이 아닌 칸은 비어 있음.

    세 값은 같은 채널 순서여야 한다(processor는 BGR, 작업 공간 확인은 RGB).
    """
    if pixel is None:
        return "outside"
    px = tuple(pixel[:3])
    if px == tuple(fill[:3]):
        return "filled"
    if empty is None or px == tuple(empty[:3]):
        return "empty"
    return "other"


def gauge_pick_issues(
    states: Sequence[CellState], start: Position, end: Position, cells: int
) -> list[GaugePickIssue]:
    """마지막 칸을 고른 순간 측정점이 게이지처럼 보이지 않는 이유들(없으면 빈 목록).

    막지는 않는다: 게이지가 일부 가려진 순간에 지정해야 할 수도 있다.
    """
    issues: list[GaugePickIssue] = []
    if any(state in ("other", "outside") for state in states):
        issues.append("unreadable")
    filled = [state == "filled" for state in states]
    leading = next((i for i, f in enumerate(filled) if not f), len(filled))
    if any(filled[leading:]):
        issues.append("gap")
    if cells >= 2:
        spacing = math.hypot(end[0] - start[0], end[1] - start[1]) / (cells - 1)
        if spacing < GAUGE_MIN_CELL_SPACING:
            issues.append("spacing")
    return issues


def gauge_value_from_states(states: Sequence[CellState]) -> int | None:
    """칸 판정에서 게이지 값. 캡처 밖이거나 알 수 없는 칸이 있으면 None."""
    if any(state in ("other", "outside") for state in states):
        return None
    return count_filled_cells([state == "filled" for state in states])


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


def true_when_hidden(condition: GaugeCondition) -> bool:
    """빈 칸 색이 없을 때 바가 사라지면(0으로 읽힘) 참이 되는 조건인지.

    사라진 직후는 급감이 참이고 창 시간이 지나면 거짓이므로 둘 다 본다.
    """
    return gauge_condition_matches(condition, 0, True) or gauge_condition_matches(
        condition, 0, False
    )


def hidden_gauge_risks(gauge: EventModel, events: Iterable[EventModel]) -> list[str]:
    """빈 칸 색이 없는 게이지가 사라지면 켜지는 게이지 조건을 가진 이벤트 이름들.

    빈 칸 색이 없으면 '진짜 0'과 '바가 안 보임'을 구별할 수 없다. 사용 여부는
    보지 않는다(나중에 켜면 바로 위험해진다).
    """
    if gauge.gauge_empty_value is not None or not gauge.event_name:
        return []
    names: list[str] = []
    for event in events:
        condition = event.gauge_conditions.get(gauge.event_name)
        if event is not gauge and condition is not None and true_when_hidden(condition):
            names.append(event.event_name or "")
    return names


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


def rescale_gauge_condition(
    condition: GaugeCondition, old_cells: int, new_cells: int
) -> GaugeCondition:
    """칸 수가 바뀌어도 같은 비율(전체 = 100%)을 가리키도록 범위를 옮긴다.

    범위가 넓어지지 않는 쪽으로 맞춘다(최소 올림, 최대 내림). 그래서 최소 > 최대가
    되면 둘 다 가까운 값으로 반올림한다. 급감 여부는 그대로 둔다.
    """
    if old_cells <= 0 or old_cells == new_cells:
        return condition

    def scaled(value: int | None, rounding: str) -> int | None:
        if value is None:
            return None
        exact = value * new_cells / old_cells
        if rounding == "up":
            result = math.ceil(exact - 1e-9)
        elif rounding == "down":
            result = math.floor(exact + 1e-9)
        else:
            result = math.floor(exact + 0.5)
        return max(0, min(new_cells, result))

    lo = scaled(condition.min_cells, "up")
    hi = scaled(condition.max_cells, "down")
    if lo is not None and hi is not None and lo > hi:
        lo = scaled(condition.min_cells, "nearest")
        hi = scaled(condition.max_cells, "nearest")
    return replace(condition, min_cells=lo, max_cells=hi)


def rescale_gauge_conditions(
    events: Iterable[EventModel],
    gauge_name: str,
    old_cells: int,
    new_cells: int,
    base: Mapping[int, GaugeCondition] | None = None,
) -> int:
    """`gauge_name`을 쓰는 이벤트의 게이지 조건을 새 칸 수에 맞춘다. 바뀐 수.

    `base`(id(event) → 조건)가 있으면 그 값에서 다시 계산한다. 칸 수를 여러 번
    연달아 바꿀 때 반올림 오차가 쌓이지 않게 하기 위해서다.
    """
    changed = 0
    for event in events:
        current = event.gauge_conditions.get(gauge_name)
        if current is None:
            continue
        source = base.get(id(event), current) if base is not None else current
        updated = rescale_gauge_condition(source, old_cells, new_cells)
        if updated != current:
            event.gauge_conditions[gauge_name] = updated
            changed += 1
    return changed


def _percent(value: int, cells: int) -> int:
    """칸 수를 퍼센트로. 조건 범위와 현재 값이 같은 반올림(0.5 올림)을 쓴다."""
    return math.floor(value * 100 / cells + 0.5)


def gauge_percent_text(condition: GaugeCondition, cells: int | None) -> str:
    """칸 범위를 퍼센트로: '≤30%', '40~60%', '≥70%'. 범위가 없으면 빈 문자열."""
    if not cells:
        return ""

    def pct(value: int) -> str:
        return f"{_percent(value, cells)}"

    lo, hi = condition.min_cells, condition.max_cells
    if lo is None and hi is None:
        return ""
    if lo is None:
        return f"≤{pct(hi or 0)}%"
    if hi is None:
        return f"≥{pct(lo)}%"
    if lo == hi:
        return f"={pct(lo)}%"
    return f"{pct(lo)}~{pct(hi)}%"


def gauge_value_text(name: str, value: int | None, cells: int) -> str:
    """실행 창 표시: 'HP 7/10 (70%)', 모르면 'HP ?/10'."""
    if value is None or cells <= 0:
        return f"{name} ?/{cells}"
    return f"{name} {value}/{cells} ({_percent(value, cells)}%)"
