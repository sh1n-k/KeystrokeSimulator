"""작업 공간 게이지 편집: 마지막 칸·칸 수·빈 칸 색, 측정점 확인, 급감, 게이지 조건."""

from __future__ import annotations

import platform
import threading
from collections.abc import Callable, Sequence

from loguru import logger

from app.domain.display_text import natural_key, sorted_gauge_conditions
from app.domain.profile_events import event_display_order
from app.domain.gauge import (
    GAUGE_DROP_WINDOW_MAX_MS,
    GAUGE_DROP_WINDOW_MIN_MS,
    MAX_GAUGE_CELLS,
    MIN_GAUGE_CELLS,
    gauge_cell_points,
    gauge_condition_valid,
    gauge_start_position,
    hidden_gauge_risks,
    rescale_gauge_conditions,
)
from app.engine.gauge_probe import GaugeProbe, GaugeProbeRequest, run_gauge_probe
from app.platform.system import MonitorUtils
from app.domain.models import EventModel, GaugeCondition
from app.presenters.workspace_state import (
    GaugeCellsStreak,
    WorkspaceState,
)
from app.utils.i18n import txt


class WorkspaceGauge(WorkspaceState):
    # ── gauge ──────────────────────────────────────────────────────────

    def set_gauge_end_point(
        self, event: EventModel, end: tuple[int, int], *, warning: str = ""
    ) -> None:
        """마지막 칸(화면 절대 좌표). 다시 입력할 수 없으므로 되돌리기 지점을 남긴다.
        `warning`: 고른 순간 게이지처럼 보이지 않았으면 적용한 뒤 상태 줄에 알린다."""
        if not self._owns(event) or not event.is_gauge():
            return
        if end == event.gauge_end_position:
            return
        self.push_undo(txt("last cell", "마지막 칸"))
        event.gauge_end_position = end
        self._event_changed()
        if warning:
            self.view.on_status(warning)

    def set_gauge_cells(self, event: EventModel, cells: int) -> None:
        """칸 수를 바꾸고, 이 게이지를 쓰는 게이지 조건을 같은 비율로 옮긴다.

        스핀박스로 연달아 바꾸면 처음 값에서 다시 계산해 반올림 오차가 쌓이지 않게
        하고, 되돌리기도 한 단계로 묶는다.
        """
        cells = max(MIN_GAUGE_CELLS, min(MAX_GAUGE_CELLS, int(cells)))
        if not self._owns(event) or not event.is_gauge() or cells == event.gauge_cells:
            return
        name = event.event_name or ""
        streak = self._gauge_cells_streak
        if (
            streak is None
            or streak.gauge is not event
            # 그 사이 다른 되돌리기 지점이 생겼으면(다른 편집) 연속 변경이 끝났다.
            or not self._undo
            or self._undo[-1] is not streak.undo_entry
            or streak.cells != event.gauge_cells
            or streak.drop_cells != event.gauge_drop_cells
            or streak.conditions != self._gauge_condition_snapshot(name)
        ):
            base_cells, base_drop = int(event.gauge_cells), int(event.gauge_drop_cells)
            base = self._gauge_condition_snapshot(name)
            self.push_undo(txt("cells", "칸 수"))
            streak = GaugeCellsStreak(
                gauge=event,
                base_cells=base_cells,
                base_drop_cells=base_drop,
                base=base,
                undo_entry=self._undo[-1],
            )
        event.gauge_cells = cells
        event.gauge_drop_cells = min(streak.base_drop_cells, cells)
        changed = rescale_gauge_conditions(
            self.profile.event_list, name, streak.base_cells, cells, base=streak.base
        )
        streak.cells = cells
        streak.drop_cells = event.gauge_drop_cells
        streak.conditions = self._gauge_condition_snapshot(name)
        self._gauge_cells_streak = streak
        self._event_changed()
        if changed:
            self.view.on_status(
                txt(
                    "Adjusted gauge conditions on {n} event(s) to {c} cells (same ratio). Undo with ⌘Z.",
                    "이벤트 {n}개의 게이지 조건을 {c}칸에 맞춰 같은 비율로 조정했습니다. ⌘Z로 되돌립니다.",
                    n=changed,
                    c=cells,
                )
            )

    def _gauge_condition_snapshot(self, name: str) -> dict[int, GaugeCondition]:
        return {
            id(e): e.gauge_conditions[name]
            for e in self.profile.event_list
            if name in e.gauge_conditions
        }

    def set_gauge_empty_color(self, event: EventModel, rgb: Sequence[int]) -> None:
        """빈 칸 색. 채움 색과 같으면 받지 않는다."""
        if not self._owns(event) or not event.is_gauge():
            return
        color = tuple(int(c) for c in rgb[:3])
        fill = tuple(int(c) for c in (event.ref_pixel_value or ())[:3])
        if color == fill:
            self.view.on_status(
                txt(
                    "The empty color can't be the fill color. Capture an empty cell.",
                    "빈 칸 색이 채움 색과 같습니다. 비어 있는 칸을 캡처하세요.",
                )
            )
            return
        if color == tuple(event.gauge_empty_value or ())[:3]:
            return
        self.push_undo(txt("empty color", "빈 칸 색"))
        event.gauge_empty_value = color
        self._event_changed()

    def clear_gauge_empty(self, event: EventModel) -> None:
        if not self._owns(event) or event.gauge_empty_value is None:
            return
        self.push_undo(txt("empty color", "빈 칸 색"))
        event.gauge_empty_value = None
        self._event_changed()

    def gauge_points(self, event: EventModel) -> list[tuple[int, int]]:
        """측정점의 화면 절대 좌표. 첫 칸이나 마지막 칸이 없으면 빈 목록."""
        start = gauge_start_position(event)
        end = event.gauge_end_position
        if start is None or end is None:
            return []
        return gauge_cell_points(start, end, int(event.gauge_cells))

    def probe_gauge(
        self, event: EventModel, on_done: Callable[[GaugeProbe], None]
    ) -> bool:
        """지금 화면에서 측정점을 읽는다. `on_done`은 작업 스레드에서 불린다
        (받는 쪽이 메인 스레드로 넘긴다). 측정할 수 없으면 False."""
        points = self.gauge_points(event)
        fill = event.ref_pixel_value
        if not points or fill is None or len(fill) < 3:
            return False
        empty = event.gauge_empty_value
        bounds = (
            MonitorUtils.get_primary_size() if platform.system() == "Darwin" else None
        )
        request = GaugeProbeRequest(
            points=tuple(points),
            fill_rgb=(int(fill[0]), int(fill[1]), int(fill[2])),
            empty_rgb=(int(empty[0]), int(empty[1]), int(empty[2]))
            if empty is not None and len(empty) >= 3
            else None,
            screen_bounds=bounds,
        )

        def work() -> None:
            try:
                result = run_gauge_probe(request)
            except Exception as exc:
                logger.warning(f"Gauge probe failed: {exc}")
                result = GaugeProbe(error="capture")
            on_done(result)

        threading.Thread(target=work, daemon=True).start()
        return True

    def set_gauge_drop(self, event: EventModel, window_ms: int, cells: int) -> None:
        window_ms = max(GAUGE_DROP_WINDOW_MIN_MS, min(GAUGE_DROP_WINDOW_MAX_MS, int(window_ms)))
        limit = max(1, min(int(event.gauge_cells), MAX_GAUGE_CELLS))
        cells = max(1, min(limit, int(cells)))
        if not event.is_gauge() or (window_ms, cells) == (
            event.gauge_drop_window_ms,
            event.gauge_drop_cells,
        ):
            return
        event.gauge_drop_window_ms = window_ms
        event.gauge_drop_cells = cells
        self._event_changed()

    def gauge_hidden_warning(self, event: EventModel) -> str:
        """빈 칸 색이 없어 게이지가 사라지면 0으로 읽혀 켜질 동작이 있을 때의 경고."""
        if not event.is_gauge():
            return ""
        names = sorted(
            hidden_gauge_risks(event, self.profile.event_list), key=natural_key
        )
        if not names:
            return ""
        shown = ", ".join(names[:2])
        if len(names) > 2:
            shown += txt(" and {n} more", " 외 {n}개", n=len(names) - 2)
        return txt(
            "No empty color: if the gauge disappears it reads 0, so these may run: "
            "{names}. Pick an empty cell.",
            "빈 칸 색이 없어 게이지가 사라지면 0으로 읽히고, 이때 다음이 실행될 수 "
            "있습니다: {names}. 빈 칸을 지정하세요.",
            names=shown,
        )

    def gauge_condition_rows(
        self, event: EventModel
    ) -> list[tuple[str, GaugeCondition, int | None]]:
        """(게이지 이름, 조건, 칸 수)를 상태 목록 순서로 반환한다. 없는 게이지는 맨 뒤 이름순."""
        order = event_display_order(self.profile.event_list)
        rows: list[tuple[str, GaugeCondition, int | None]] = []
        for name, cond in sorted_gauge_conditions(event.gauge_conditions, order=order):
            gauge = self._gauge_named(name)
            rows.append((name, cond, gauge.gauge_cells if gauge else None))
        return rows

    def gauge_condition_candidates(self, event: EventModel) -> list[EventModel]:
        if event.is_gauge() or event.is_hexparty() or event.is_glance_strip():
            return []
        gauges = [
            e
            for e in self.profile.event_list
            if e.is_gauge() and e.event_name and e.event_name not in event.gauge_conditions
        ]
        return sorted(gauges, key=lambda e: natural_key(e.event_name or ""))

    def add_gauge_condition(self, event: EventModel, name: str) -> None:
        """처음 값은 '전체의 1/3 이하'다. 범위·급감은 상세 패널에서 바꾼다."""
        gauge = self._gauge_named(name)
        if (
            gauge is None
            or event.is_gauge()
            or event.is_hexparty()
            or event.is_glance_strip()
            or name in event.gauge_conditions
        ):
            return
        event.gauge_conditions[name] = GaugeCondition(
            max_cells=max(1, int(gauge.gauge_cells) // 3)
        )
        self._event_changed()

    def set_gauge_condition(
        self, event: EventModel, name: str, condition: GaugeCondition
    ) -> bool:
        """규칙에 맞지 않으면(비었거나 최소 > 최대) 바꾸지 않고 False."""
        if name not in event.gauge_conditions or not gauge_condition_valid(condition):
            return False
        if event.gauge_conditions[name] == condition:
            return True
        event.gauge_conditions[name] = condition
        self._event_changed()
        return True

    def remove_gauge_condition(self, event: EventModel, name: str) -> None:
        if name not in event.gauge_conditions:
            return
        event.gauge_conditions.pop(name)
        self._event_changed()
