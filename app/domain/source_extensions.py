"""순수 도메인 정적 소스 확장 레지스트리(`glance_strip`, `hexparty`).

코어 도메인 모듈(`profile_events`, `run_composition`, `display_text`)이
특정 게임 연동의 `match_mode`·필드 분기를 직접 알지 않고 이 레지스트리를
조회·순회하도록 수렴한다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from app.domain.glance_strip import (
    GlanceStripCondition,
    glance_strip_condition_text,
)
from app.domain.hexparty import (
    HexPartyCondition,
    hexparty_action_text,
    hexparty_condition_text,
)
from app.domain.models import EventModel
from app.utils.i18n import txt

ExtensionMode = Literal["glance_strip", "hexparty"]


@dataclass(frozen=True)
class ExtensionConditionItem:
    """확장 조건 1건의 통합 표시 항목."""

    summary: str
    ref_name: str
    index: int


class DomainSourceExtension(Protocol):
    """도메인 계층에서 한 소스 확장이 제공하는 메타데이터·순수 연산."""

    mode: ExtensionMode
    badge: str
    dirty_field_names: frozenset[str]

    def detach_mutable_fields(self, event: EventModel) -> None: ...

    def fingerprint_part(self, event: EventModel) -> tuple[object, ...]: ...

    def map_references(
        self, event: EventModel, mapper: Callable[[str], str | None]
    ) -> None: ...

    def referenced_names(self, event: EventModel) -> set[str]: ...

    def has_trigger(self, event: EventModel) -> bool: ...

    def missing_action_key(self, event: EventModel) -> bool | None: ...

    def search_tokens(self, event: EventModel) -> Iterable[str]: ...

    def condition_rows(self, event: EventModel) -> list[ExtensionConditionItem]: ...

    def condition_count(self, event: EventModel) -> int: ...

    def condition_summaries(self, event: EventModel) -> list[str]: ...

    def usage_details(self, event: EventModel, source_name: str) -> list[str]: ...

    def row_detail(self, event: EventModel) -> str: ...


def _event_screen_position(event: EventModel) -> tuple[int, int] | None:
    if event.latest_position is None or event.clicked_position is None:
        return None
    return (
        event.latest_position[0] + event.clicked_position[0],
        event.latest_position[1] + event.clicked_position[1],
    )


class _GlanceStripDomainExtension:
    mode: ExtensionMode = "glance_strip"
    badge: str = "Glance"
    dirty_field_names: frozenset[str] = frozenset(
        {"glance_strip_end_position", "glance_strip_conditions"}
    )

    def detach_mutable_fields(self, event: EventModel) -> None:
        event.glance_strip_conditions = list(event.glance_strip_conditions)

    def fingerprint_part(self, event: EventModel) -> tuple[object, ...]:
        return (
            event.glance_strip_end_position,
            tuple(event.glance_strip_conditions or ()),
        )

    def map_references(
        self, event: EventModel, mapper: Callable[[str], str | None]
    ) -> None:
        if not event.glance_strip_conditions:
            return
        updated: list[GlanceStripCondition] = []
        for cond in event.glance_strip_conditions:
            mapped = mapper(cond.source)
            if mapped is None:
                continue
            updated.append(
                replace(cond, source=mapped) if mapped != cond.source else cond
            )
        event.glance_strip_conditions = updated

    def referenced_names(self, event: EventModel) -> set[str]:
        return {cond.source for cond in event.glance_strip_conditions}

    def has_trigger(self, event: EventModel) -> bool:
        return bool(event.glance_strip_conditions)

    def missing_action_key(self, event: EventModel) -> bool | None:
        return None

    def search_tokens(self, event: EventModel) -> Iterable[str]:
        return ()

    def condition_rows(self, event: EventModel) -> list[ExtensionConditionItem]:
        return [
            ExtensionConditionItem(
                summary=f"{cond.source}: {glance_strip_condition_text(cond)}",
                ref_name=cond.source,
                index=idx,
            )
            for idx, cond in enumerate(event.glance_strip_conditions)
        ]

    def condition_count(self, event: EventModel) -> int:
        return len(event.glance_strip_conditions)

    def condition_summaries(self, event: EventModel) -> list[str]:
        return [
            glance_strip_condition_text(cond)
            for cond in event.glance_strip_conditions
        ]

    def usage_details(self, event: EventModel, source_name: str) -> list[str]:
        return [
            glance_strip_condition_text(cond)
            for cond in event.glance_strip_conditions
            if cond.source == source_name
        ]

    def row_detail(self, event: EventModel) -> str:
        pos = _event_screen_position(event)
        if pos is not None:
            return f"Glance Strip ({pos[0]}, {pos[1]})"
        return txt("Glance Strip (auto)", "Glance 스트립 (자동 탐색)")


class _HexPartyDomainExtension:
    mode: ExtensionMode = "hexparty"
    badge: str = "HexParty"
    dirty_field_names: frozenset[str] = frozenset(
        {
            "hexparty_end_position",
            "hexparty_target_keys",
            "hexparty_target_delay_ms",
            "hexparty_conditions",
            "hexparty_action",
        }
    )

    def detach_mutable_fields(self, event: EventModel) -> None:
        event.hexparty_target_keys = dict(event.hexparty_target_keys)
        event.hexparty_conditions = list(event.hexparty_conditions)

    def fingerprint_part(self, event: EventModel) -> tuple[object, ...]:
        return (
            event.hexparty_end_position,
            tuple(sorted(dict(event.hexparty_target_keys or {}).items())),
            int(event.hexparty_target_delay_ms),
            tuple(event.hexparty_conditions or ()),
            event.hexparty_action,
        )

    def map_references(
        self, event: EventModel, mapper: Callable[[str], str | None]
    ) -> None:
        if event.hexparty_conditions:
            updated: list[HexPartyCondition] = []
            for cond in event.hexparty_conditions:
                mapped = mapper(cond.source)
                if mapped is None:
                    continue
                updated.append(
                    replace(cond, source=mapped) if mapped != cond.source else cond
                )
            event.hexparty_conditions = updated
        if event.hexparty_action is not None:
            mapped = mapper(event.hexparty_action.source)
            if mapped is None:
                event.hexparty_action = None
            elif mapped != event.hexparty_action.source:
                event.hexparty_action = replace(event.hexparty_action, source=mapped)

    def referenced_names(self, event: EventModel) -> set[str]:
        names = {cond.source for cond in event.hexparty_conditions}
        if event.hexparty_action is not None:
            names.add(event.hexparty_action.source)
        return names

    def has_trigger(self, event: EventModel) -> bool:
        return bool(event.hexparty_conditions) or event.hexparty_action is not None

    def missing_action_key(self, event: EventModel) -> bool | None:
        if (
            event.hexparty_action is not None
            and event.hexparty_action.binding_mode == "unit_keys"
        ):
            return not bool(event.hexparty_action.unit_key_map())
        return None

    def search_tokens(self, event: EventModel) -> Iterable[str]:
        tokens = list(event.hexparty_target_keys.values())
        if event.hexparty_action is not None:
            tokens.extend(event.hexparty_action.unit_key_map().values())
        return tokens

    def condition_rows(self, event: EventModel) -> list[ExtensionConditionItem]:
        return [
            ExtensionConditionItem(
                summary=f"{cond.source}: {hexparty_condition_text(cond)}",
                ref_name=cond.source,
                index=idx,
            )
            for idx, cond in enumerate(event.hexparty_conditions)
        ]

    def condition_count(self, event: EventModel) -> int:
        return len(event.hexparty_conditions)

    def condition_summaries(self, event: EventModel) -> list[str]:
        parts = [hexparty_condition_text(cond) for cond in event.hexparty_conditions]
        if event.hexparty_action is not None:
            parts.append(hexparty_action_text(event.hexparty_action))
        return parts

    def usage_details(self, event: EventModel, source_name: str) -> list[str]:
        details = [
            hexparty_condition_text(cond)
            for cond in event.hexparty_conditions
            if cond.source == source_name
        ]
        if event.hexparty_action is not None and event.hexparty_action.source == source_name:
            details.append(hexparty_action_text(event.hexparty_action))
        return details

    def row_detail(self, event: EventModel) -> str:
        pos = _event_screen_position(event)
        if pos is not None:
            return f"HexParty ({pos[0]}, {pos[1]})"
        return txt("HexParty (auto)", "HexParty (자동 탐색)")


# 순서는 통합 조건 행(`non_bool_condition_rows`)의 기존 표시 순서를 보존한다.
SOURCE_EXTENSIONS: tuple[DomainSourceExtension, ...] = (
    _GlanceStripDomainExtension(),
    _HexPartyDomainExtension(),
)
SOURCE_EXTENSION_BY_MODE: dict[str, DomainSourceExtension] = {
    ext.mode: ext for ext in SOURCE_EXTENSIONS
}
SOURCE_EXTENSION_MODES: frozenset[str] = frozenset(SOURCE_EXTENSION_BY_MODE)


def get_source_extension(mode: str | None) -> DomainSourceExtension | None:
    if mode is None:
        return None
    return SOURCE_EXTENSION_BY_MODE.get(mode)


def is_source_extension_mode(mode: str | None) -> bool:
    return mode in SOURCE_EXTENSION_MODES


def is_source_extension_event(event: EventModel) -> bool:
    return is_source_extension_mode(event.match_mode)


def detach_extension_fields(event: EventModel) -> None:
    for ext in SOURCE_EXTENSIONS:
        ext.detach_mutable_fields(event)


def map_extension_references(
    event: EventModel, mapper: Callable[[str], str | None]
) -> None:
    for ext in SOURCE_EXTENSIONS:
        ext.map_references(event, mapper)


def extension_referenced_names(event: EventModel) -> set[str]:
    names: set[str] = set()
    for ext in SOURCE_EXTENSIONS:
        names.update(ext.referenced_names(event))
    return names


def event_has_extension_trigger(event: EventModel) -> bool:
    return any(ext.has_trigger(event) for ext in SOURCE_EXTENSIONS)
