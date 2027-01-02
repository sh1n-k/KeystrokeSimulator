"""작업 공간 Glance KS 전용 스트립 편집: 소스 추가, 자동 찾기/위치 확인, 조건 편집."""

from __future__ import annotations

import threading
from collections.abc import Callable

from loguru import logger

from app.domain.glance_strip import (
    GlanceStripCondition,
    Position,
    glance_strip_condition_valid,
)
from app.domain.models import EventModel
from app.domain.profile_events import next_available_event_name
from app.engine.glance_strip_probe import (
    GlanceStripProbeResult,
    locate_glance_strip_on_screen,
    probe_glance_strip_at,
)
from app.platform.system import MonitorUtils
from app.presenters.workspace_state import WorkspaceState
from app.utils.i18n import txt


class WorkspaceGlanceStrip(WorkspaceState):
    def add_glance_strip(self) -> EventModel:
        names = {e.event_name or "" for e in self.profile.event_list}
        name = next_available_event_name("Glance Strip", names)
        event = EventModel(
            event_name=name,
            execute_action=False,
            match_mode="glance_strip",
        )
        self.push_undo(txt("add Glance Strip", "Glance 스트립 추가"))
        self.profile.event_list.append(event)
        self.view.on_events_changed([event])
        self._changed()
        return event

    def glance_strip_sources(self) -> list[str]:
        return [
            e.event_name or ""
            for e in self.profile.event_list
            if e.is_glance_strip() and (e.event_name or "").strip()
        ]

    def apply_glance_strip_bounds(
        self, event: EventModel, top_left: Position, bottom_right: Position
    ) -> None:
        if not self._owns(event) or not event.is_glance_strip():
            return
        cur_tl = (
            (
                event.latest_position[0] + event.clicked_position[0],
                event.latest_position[1] + event.clicked_position[1],
            )
            if event.latest_position is not None and event.clicked_position is not None
            else None
        )
        if cur_tl == top_left and event.glance_strip_end_position == bottom_right:
            return
        self.push_undo(txt("Glance Strip bounds", "Glance 스트립 위치"))
        event.latest_position = top_left
        event.clicked_position = (0, 0)
        event.glance_strip_end_position = bottom_right
        self._event_changed()

    def locate_glance_strip(
        self,
        event: EventModel,
        on_done: Callable[[GlanceStripProbeResult], None],
    ) -> bool:
        if not self._owns(event) or not event.is_glance_strip():
            return False
        bounds = MonitorUtils.get_primary_size()

        def worker() -> None:
            try:
                res = locate_glance_strip_on_screen(bounds)
            except Exception as exc:
                logger.warning(f"Glance Strip auto-locate failed: {exc}")
                res = GlanceStripProbeResult(error="capture")
            on_done(res)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def probe_glance_strip(
        self,
        event: EventModel,
        on_done: Callable[[GlanceStripProbeResult], None],
    ) -> bool:
        if (
            not self._owns(event)
            or not event.is_glance_strip()
            or event.latest_position is None
            or event.clicked_position is None
            or event.glance_strip_end_position is None
        ):
            return False
        tl = (
            event.latest_position[0] + event.clicked_position[0],
            event.latest_position[1] + event.clicked_position[1],
        )
        br = event.glance_strip_end_position
        bounds = MonitorUtils.get_primary_size()

        def worker() -> None:
            try:
                res = probe_glance_strip_at(tl, br, bounds)
            except Exception as exc:
                logger.warning(f"Glance Strip probe failed: {exc}")
                res = GlanceStripProbeResult(error="capture")
            on_done(res)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def add_glance_strip_condition(
        self, event: EventModel, condition: GlanceStripCondition
    ) -> bool:
        if (
            not self._owns(event)
            or event.is_gauge()
            or event.is_hexparty()
            or event.is_glance_strip()
            or not glance_strip_condition_valid(condition)
        ):
            return False
        self.push_undo(txt("add Glance condition", "Glance 조건 추가"))
        event.glance_strip_conditions.append(condition)
        self._event_changed()
        return True

    def remove_glance_strip_condition(self, event: EventModel, index: int) -> None:
        if not self._owns(event) or not (0 <= index < len(event.glance_strip_conditions)):
            return
        self.push_undo(txt("remove Glance condition", "Glance 조건 제거"))
        event.glance_strip_conditions.pop(index)
        self._event_changed()
