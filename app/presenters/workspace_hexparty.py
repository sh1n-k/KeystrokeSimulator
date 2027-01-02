"""작업 공간 HexParty 편집: 소스 추가, 자동 찾기/위치 확인, 공용 타겟 키,
HexParty 조건 및 동적 대상 선택 동작 편집."""

from __future__ import annotations

import threading
from collections.abc import Callable

from loguru import logger

from app.domain.hexparty import (
    HEXPARTY_DEFAULT_TARGET_DELAY_MS,
    HEXPARTY_DEFAULT_TARGET_KEYS,
    HEXPARTY_UNITS,
    HexPartyAction,
    HexPartyCondition,
    Position,
    hexparty_condition_valid,
)
from app.domain.models import EventModel
from app.domain.profile_events import next_available_event_name
from app.engine.hexparty_probe import (
    HexPartyProbeResult,
    locate_hexparty_on_screen,
    probe_hexparty_at,
)
from app.platform.system import MonitorUtils
from app.presenters.workspace_state import WorkspaceState
from app.utils.i18n import txt


class WorkspaceHexParty(WorkspaceState):
    def add_hexparty(self) -> EventModel:
        names = {e.event_name or "" for e in self.profile.event_list}
        name = next_available_event_name("HexParty", names)
        event = EventModel(
            event_name=name,
            execute_action=False,
            match_mode="hexparty",
            hexparty_target_keys=dict(HEXPARTY_DEFAULT_TARGET_KEYS),
            hexparty_target_delay_ms=HEXPARTY_DEFAULT_TARGET_DELAY_MS,
        )
        self.push_undo(txt("add HexParty", "HexParty 추가"))
        self.profile.event_list.append(event)
        self.view.on_events_changed([event])
        self._changed()
        return event

    def hexparty_sources(self) -> list[str]:
        return [
            e.event_name or ""
            for e in self.profile.event_list
            if e.is_hexparty() and (e.event_name or "").strip()
        ]

    def apply_hexparty_bounds(
        self, event: EventModel, top_left: Position, bottom_right: Position
    ) -> None:
        if not self._owns(event) or not event.is_hexparty():
            return
        cur_tl = (
            (
                event.latest_position[0] + event.clicked_position[0],
                event.latest_position[1] + event.clicked_position[1],
            )
            if event.latest_position is not None and event.clicked_position is not None
            else None
        )
        if cur_tl == top_left and event.hexparty_end_position == bottom_right:
            return
        self.push_undo(txt("HexParty bounds", "HexParty 위치"))
        event.latest_position = top_left
        event.clicked_position = (0, 0)
        event.hexparty_end_position = bottom_right
        self._event_changed()

    def set_hexparty_target_key(
        self, event: EventModel, unit: str, key: str
    ) -> None:
        if not self._owns(event) or not event.is_hexparty() or unit not in HEXPARTY_UNITS:
            return
        cleaned = key.strip()
        cur = event.hexparty_target_keys.get(unit, "")
        if cleaned == cur:
            return
        self.push_undo(txt("HexParty target key", "HexParty 타겟 키"))
        if cleaned:
            event.hexparty_target_keys[unit] = cleaned
        else:
            event.hexparty_target_keys.pop(unit, None)
        self._event_changed()

    def set_hexparty_target_delay(self, event: EventModel, delay_ms: int) -> None:
        if not self._owns(event) or not event.is_hexparty():
            return
        clamped = max(0, min(1000, int(delay_ms)))
        if clamped == event.hexparty_target_delay_ms:
            return
        self.push_undo(txt("HexParty target delay", "HexParty 타겟 지연"))
        event.hexparty_target_delay_ms = clamped
        self._event_changed()

    def locate_hexparty(
        self,
        event: EventModel,
        on_done: Callable[[HexPartyProbeResult], None],
    ) -> bool:
        if not self._owns(event) or not event.is_hexparty():
            return False
        bounds = MonitorUtils.get_primary_size()

        def worker() -> None:
            try:
                res = locate_hexparty_on_screen(bounds)
            except Exception as exc:
                logger.warning(f"HexParty auto-locate failed: {exc}")
                res = HexPartyProbeResult(error="capture")
            on_done(res)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def probe_hexparty(
        self,
        event: EventModel,
        on_done: Callable[[HexPartyProbeResult], None],
    ) -> bool:
        if (
            not self._owns(event)
            or not event.is_hexparty()
            or event.latest_position is None
            or event.clicked_position is None
            or event.hexparty_end_position is None
        ):
            return False
        tl = (
            event.latest_position[0] + event.clicked_position[0],
            event.latest_position[1] + event.clicked_position[1],
        )
        br = event.hexparty_end_position
        bounds = MonitorUtils.get_primary_size()

        def worker() -> None:
            try:
                res = probe_hexparty_at(tl, br, bounds)
            except Exception as exc:
                logger.warning(f"HexParty probe failed: {exc}")
                res = HexPartyProbeResult(error="capture")
            on_done(res)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def add_hexparty_condition(
        self, event: EventModel, condition: HexPartyCondition
    ) -> bool:
        if (
            not self._owns(event)
            or event.is_gauge()
            or event.is_hexparty()
            or event.is_glance_strip()
            or not hexparty_condition_valid(condition)
        ):
            return False
        self.push_undo(txt("add HexParty condition", "HexParty 조건 추가"))
        event.hexparty_conditions.append(condition)
        self._event_changed()
        return True

    def remove_hexparty_condition(self, event: EventModel, index: int) -> None:
        if not self._owns(event) or not (0 <= index < len(event.hexparty_conditions)):
            return
        self.push_undo(txt("remove HexParty condition", "HexParty 조건 제거"))
        event.hexparty_conditions.pop(index)
        self._event_changed()

    def set_hexparty_action(
        self, event: EventModel, action: HexPartyAction | None
    ) -> None:
        if not self._owns(event) or not event.execute_action:
            return
        if event.hexparty_action == action:
            return
        self.push_undo(txt("HexParty target action", "HexParty 동적 동작"))
        event.hexparty_action = action
        self._event_changed()
