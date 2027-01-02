"""작업 공간 목록과 실행 창 콤보에 쓰는 표시 문자열. UI 툴킷과 무관하다."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from app.domain.gauge import gauge_condition_text
from app.domain.glance_strip import glance_strip_condition_text
from app.domain.hexparty import (
    hexparty_action_text,
    hexparty_condition_text,
)
from app.domain.models import EventModel, GaugeCondition
from app.domain.profile_events import (
    EventSection,
    event_has_screen,
    event_needs_attention,
    shared_conditions,
)
from app.utils.i18n import txt

COND_SUMMARY_CHARS = 40
TARGET_COMBO_CHARS = 24
# 오른쪽 패널 폭에서 이벤트 열이 읽히는 최대 개수. 넘으면 요약 표로 바꾼다.
BULK_MATRIX_MAX_EVENTS = 5

ConditionSortColumn = Literal["name", "state"]
BulkConditionView = Literal["matrix", "summary"]
ConditionKind = Literal["bool", "gauge", "glance_strip", "hexparty"]
_DIGITS = re.compile(r"([0-9]+)")


@dataclass(frozen=True)
class UnifiedConditionRow:
    """통합 조건 목록의 한 행. UI는 이 데이터만으로 종류 배지·요약·삭제를 그린다."""

    kind: ConditionKind
    badge: str
    summary: str
    ref_name: str
    index: int | None = None


def non_bool_condition_rows(
    event: EventModel, order: Mapping[str, int] | None = None
) -> list[UnifiedConditionRow]:
    """게이지·Glance 스트립·HexParty 조건을 한 목록으로 합친다(AND 순서)."""
    rows: list[UnifiedConditionRow] = []
    gauge_rows = (
        sorted_gauge_conditions(event.gauge_conditions, order=order)
        if order is not None
        else list(event.gauge_conditions.items())
    )
    for name, cond in gauge_rows:
        rows.append(
            UnifiedConditionRow(
                kind="gauge",
                badge=txt("Gauge", "게이지"),
                summary=gauge_condition_text(name, cond),
                ref_name=name,
            )
        )
    for idx, gs_cond in enumerate(event.glance_strip_conditions):
        rows.append(
            UnifiedConditionRow(
                kind="glance_strip",
                badge="Glance",
                summary=f"{gs_cond.source}: {glance_strip_condition_text(gs_cond)}",
                ref_name=gs_cond.source,
                index=idx,
            )
        )
    for idx, hp_cond in enumerate(event.hexparty_conditions):
        rows.append(
            UnifiedConditionRow(
                kind="hexparty",
                badge="HexParty",
                summary=f"{hp_cond.source}: {hexparty_condition_text(hp_cond)}",
                ref_name=hp_cond.source,
                index=idx,
            )
        )
    return rows


def total_condition_count(event: EventModel) -> int:
    return (
        len(event.conditions)
        + len(event.gauge_conditions)
        + len(event.glance_strip_conditions)
        + len(event.hexparty_conditions)
    )


def natural_key(text: str) -> tuple[tuple[tuple[int, int, str], ...], str]:
    """숫자 부분을 수로 비교하는 정렬 키: '사거리 5' < '사거리 30'."""
    parts = tuple(
        (0, int(part), "") if part.isascii() and part.isdigit() else (1, 0, part)
        for part in _DIGITS.split(text.casefold())
        if part
    )
    return parts, text


def _name_order_key(
    name: str, order: Mapping[str, int]
) -> tuple[int, int, tuple[tuple[tuple[int, int, str], ...], str]]:
    """목록에 있는 이름은 목록 순서(0, index), 없는 깨진 참조는 맨 뒤 이름순(1, 0, natural_key)."""
    index = order.get(name)
    if index is not None:
        return (0, index, ((), ""))
    return (1, 0, natural_key(name))


def sorted_conditions(
    conditions: Mapping[str, bool],
    column: ConditionSortColumn | None,
    descending: bool = False,
    order: Mapping[str, int] | None = None,
) -> list[tuple[str, bool]]:
    """조건 표의 행 순서.

    column이 None이면 order가 있을 때 목록 순서를 따르고, 없으면 저장된 순서 그대로다.
    상태 정렬은 오름차순에서 켜짐이 먼저이고, 같은 상태끼리는 늘 이름 오름차순이다.
    """
    rows = list(conditions.items())
    if column == "name":
        rows.sort(key=lambda row: natural_key(row[0]), reverse=descending)
    elif column == "state":
        rows.sort(key=lambda row: natural_key(row[0]))
        rows.sort(key=lambda row: not row[1], reverse=descending)
    elif order is not None:
        rows.sort(key=lambda row: _name_order_key(row[0], order))
    return rows


def sorted_gauge_conditions(
    gauge_conditions: Mapping[str, GaugeCondition],
    order: Mapping[str, int] | None = None,
) -> list[tuple[str, GaugeCondition]]:
    """게이지 조건 행 순서. order가 있으면 목록 순서, 없으면 이름순."""
    rows = list(gauge_conditions.items())
    if order is not None:
        rows.sort(key=lambda row: _name_order_key(row[0], order))
    else:
        rows.sort(key=lambda row: natural_key(row[0]))
    return rows


def section_title(section: EventSection) -> str:
    count = len(section.events)
    if section.kind == "signal":
        return txt("States ({count})", "상태 ({count})", count=count)
    if section.kind == "group":
        return txt(
            "Actions · group {group} ({count})",
            "동작 · 그룹 {group} ({count})",
            group=section.group,
            count=count,
        )
    return txt("Actions · no group ({count})", "동작 · 그룹 없음 ({count})", count=count)


def section_note(section: EventSection) -> str:
    """묶음 행의 설명 열. 제목은 이름 열에 들어가도록 짧게 두고 실행 방식은 여기 쓴다."""
    if section.kind == "signal":
        return txt("Conditions only", "조건에만 쓰임")
    if section.kind == "group":
        return txt("Top match runs", "맨 위 하나만 실행")
    return txt("All matches run", "맞는 것 모두 실행")


def condition_summary(
    event: EventModel,
    limit: int = COND_SUMMARY_CHARS,
    order: Mapping[str, int] | None = None,
) -> str:
    """조건 요약. 꺼짐이 필요한 조건은 앞에 !를 붙인다."""
    cond_rows = sorted_conditions(event.conditions, None, order=order)
    parts = [name if state else f"!{name}" for name, state in cond_rows]
    gauge_rows = (
        sorted_gauge_conditions(event.gauge_conditions, order=order)
        if order is not None
        else list(event.gauge_conditions.items())
    )
    parts.extend(gauge_condition_text(name, cond) for name, cond in gauge_rows)
    parts.extend(hexparty_condition_text(cond) for cond in event.hexparty_conditions)
    if event.hexparty_action is not None:
        parts.append(hexparty_action_text(event.hexparty_action))
    parts.extend(glance_strip_condition_text(cond) for cond in event.glance_strip_conditions)
    text = " · ".join(parts)
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True)
class BulkConditionRow:
    """일괄 선택의 조건 한 줄. `cells`는 선택 순서대로 켜짐/꺼짐/없음(None)."""

    name: str
    cells: tuple[bool | None, ...]
    on: int
    off: int
    missing: int

    @property
    def uniform(self) -> bool:
        """선택한 이벤트가 모두 같은 값으로 이 조건을 갖는지."""
        return self.missing == 0 and (self.on == 0 or self.off == 0)


def bulk_condition_rows(
    events: Sequence[EventModel], order: Sequence[str] = ()
) -> list[BulkConditionRow]:
    """일괄 선택의 조건 현황. 행 순서는 `order`(목록 표시 순서) 기준."""
    return [
        BulkConditionRow(
            name=name,
            cells=tuple(event.conditions.get(name) for event in events),
            on=on,
            off=off,
            missing=len(events) - on - off,
        )
        for name, on, off in shared_conditions(events, order)
    ]


BULK_COLUMN_MARKS = "①②③④⑤"


def bulk_column_legend(names: Sequence[str]) -> str:
    """행렬 열 번호와 이벤트 이름. 좁은 열 제목 대신 표 아래에 보인다."""
    return "   ".join(f"{mark} {name}" for mark, name in zip(BULK_COLUMN_MARKS, names, strict=False))


def bulk_condition_view(count: int) -> BulkConditionView:
    """선택이 적으면 이벤트별 행렬, 많으면 열 폭이 모자라므로 요약 표."""
    return "matrix" if count <= BULK_MATRIX_MAX_EVENTS else "summary"


def usage_text(user: EventModel, name: str) -> str:
    """사용처 한 항목: '응급', '응급 (꺼짐)', '응급 (≤3 급감)'."""
    label = user.event_name or ""
    details: list[str] = []
    if name in user.gauge_conditions:
        details.append(gauge_condition_text("", user.gauge_conditions[name]).strip())
    elif user.conditions.get(name) is False:
        details.append(txt("off", "꺼짐"))
    for cond in user.hexparty_conditions:
        if cond.source == name:
            details.append(hexparty_condition_text(cond))
    if user.hexparty_action is not None and user.hexparty_action.source == name:
        details.append(hexparty_action_text(user.hexparty_action))
    for cond in user.glance_strip_conditions:
        if cond.source == name:
            details.append(glance_strip_condition_text(cond))
    detail = " · ".join(d for d in details if d)
    return f"{label} ({detail})" if detail else label


def row_detail(
    event: EventModel, order: Mapping[str, int] | None = None
) -> str:
    if event.is_glance_strip():
        if event.latest_position is not None and event.clicked_position is not None:
            x = event.latest_position[0] + event.clicked_position[0]
            y = event.latest_position[1] + event.clicked_position[1]
            return f"Glance Strip ({x}, {y})"
        return txt("Glance Strip (auto)", "Glance 스트립 (자동 탐색)")
    if event.is_hexparty():
        if event.latest_position is not None and event.clicked_position is not None:
            x = event.latest_position[0] + event.clicked_position[0]
            y = event.latest_position[1] + event.clicked_position[1]
            return f"HexParty ({x}, {y})"
        return txt("HexParty (auto)", "HexParty (자동 탐색)")
    if event.is_gauge():
        return txt("{n} cells", "{n}칸", n=event.gauge_cells)
    if event.execute_action or event.is_derived_state():
        return condition_summary(event, order=order)
    if event.latest_position is not None and event.clicked_position is not None:
        x = event.latest_position[0] + event.clicked_position[0]
        y = event.latest_position[1] + event.clicked_position[1]
        return f"({x}, {y})"
    return ""


def row_badges(
    event: EventModel, *, referenced: bool, toggle_enabled: bool
) -> list[str]:
    badges: list[str] = []
    if not event.use_event:
        badges.append(txt("off", "꺼짐"))
    if event_needs_attention(event):
        badges.append(txt("no key", "키 없음"))
    if event.is_glance_strip():
        badges.append("Glance")
    if event.is_hexparty():
        badges.append("HexParty")
    if event.is_gauge():
        badges.append(txt("gauge", "게이지"))
    if event.is_derived_state():
        badges.append(txt("derived", "파생"))
    elif (
        not event.execute_action
        and not event.is_hexparty()
        and not event.is_glance_strip()
        and not event_has_screen(event)
    ):
        badges.append(txt("no screen", "화면 없음"))
    if (
        event.execute_action
        and not event_has_screen(event)
        and not event.conditions
        and not event.gauge_conditions
        and not event.hexparty_conditions
        and event.hexparty_action is None
        and not event.glance_strip_conditions
    ):
        badges.append(txt("no trigger", "조건·화면 없음"))
    if event.execute_action and referenced:
        badges.append(txt("referenced", "참조됨"))
    if toggle_enabled and event.runtime_toggle_member:
        badges.append(txt("hotkey", "단축키"))
    return badges


def ellipsize_display(text: str, max_chars: int = TARGET_COMBO_CHARS) -> str:
    """Keep combobox labels within a fixed character budget (stable window width)."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1] + "…"


def run_set_display(name: str) -> str:
    return ellipsize_display(f"{txt('Set', '세트')} · {name}")
