"""작업 공간 Glance 게이지 가져오기: 화면 스캔, 기존 게이지 매칭, 일괄 생성·갱신."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from loguru import logger

from app.domain.gauge import rescale_gauge_conditions
from app.domain.glance import GLANCE_ROW_SPECS, DetectedGlanceGauge
from app.domain.models import EventModel
from app.domain.profile_events import next_available_event_name
from app.engine.glance_probe import GlanceScanResult, scan_glance_on_screen
from app.platform.system import MonitorUtils
from app.presenters.workspace_state import WorkspaceState
from app.utils.i18n import txt


@dataclass(frozen=True)
class GlanceImportPlan:
    """확인 다이얼로그에서 사용자가 확정한 게이지 1건의 반영 계획.

    `target_name`이 있으면 그 이름의 기존 게이지를 찾아 좌표·칸 수·색상만 갱신해
    기존 이벤트들의 `gauge_conditions`를 그대로 보존한다. `None`이면 새 게이지를 만든다.
    """

    detected: DetectedGlanceGauge
    target_name: str | None = None
    new_name: str = ""


class WorkspaceGlance(WorkspaceState):
    def existing_gauge_names(self) -> list[str]:
        return [
            e.event_name or ""
            for e in self.profile.event_list
            if e.is_gauge() and (e.event_name or "").strip()
        ]

    def suggest_glance_target_name(self, detected: DetectedGlanceGauge) -> str | None:
        """감지된 Glance 행과 이름이 일치하는 기존 게이지가 있으면 그 이름을 반환한다."""
        spec = GLANCE_ROW_SPECS.get(detected.sync_id)
        candidates = {detected.default_name.strip().lower()}
        if spec is not None:
            candidates.add(spec.en_name.strip().lower())
            candidates.add(spec.ko_name.strip().lower())
        for event in self.profile.event_list:
            if not event.is_gauge() or not event.event_name:
                continue
            if event.event_name.strip().lower() in candidates:
                return event.event_name
        return None

    def scan_glance(self, on_done: Callable[[GlanceScanResult], None]) -> bool:
        """주 화면을 1회 캡처해 Glance `/gl sync` 게이지를 찾는다.
        `on_done`은 작업 스레드에서 호출되므로 받는 쪽이 메인 스레드로 넘긴다."""
        bounds = MonitorUtils.get_primary_size()

        def worker() -> None:
            try:
                result = scan_glance_on_screen(bounds)
            except Exception as exc:
                logger.warning(f"Glance screen scan failed: {exc}")
                result = GlanceScanResult(error="capture")
            on_done(result)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def apply_glance_import(
        self, plans: Sequence[GlanceImportPlan]
    ) -> list[EventModel]:
        """선택된 Glance 게이지들을 일괄 생성·갱신하고 한 번의 되돌리기 단위로 묶는다."""
        if not plans:
            return []
        self.push_undo(txt("import Glance gauges", "Glance 게이지 가져오기"))
        used_names = {e.event_name or "" for e in self.profile.event_list}
        touched: list[EventModel] = []
        created = 0
        updated = 0
        rescaled = 0

        for plan in plans:
            det = plan.detected
            existing = (
                self._gauge_named(plan.target_name)
                if plan.target_name is not None
                else None
            )
            if existing is not None:
                old_cells = int(existing.gauge_cells)
                existing.latest_position = det.start_position
                existing.clicked_position = (0, 0)
                existing.held_screenshot = None
                existing.gauge_end_position = det.end_position
                existing.ref_pixel_value = det.fill_rgb
                existing.gauge_empty_value = det.empty_rgb
                existing.gauge_cells = det.cells
                existing.gauge_drop_cells = min(
                    int(existing.gauge_drop_cells), det.cells
                )
                if old_cells != det.cells and existing.event_name:
                    rescaled += rescale_gauge_conditions(
                        self.profile.event_list,
                        existing.event_name,
                        old_cells,
                        det.cells,
                    )
                touched.append(existing)
                updated += 1
            else:
                base = (plan.new_name or det.default_name).strip() or det.default_name
                name = next_available_event_name(base, used_names)
                used_names.add(name)
                event = EventModel(
                    event_name=name,
                    execute_action=False,
                    match_mode="gauge",
                    latest_position=det.start_position,
                    clicked_position=(0, 0),
                    gauge_end_position=det.end_position,
                    ref_pixel_value=det.fill_rgb,
                    gauge_empty_value=det.empty_rgb,
                    gauge_cells=det.cells,
                    gauge_drop_cells=min(3, det.cells),
                )
                self.profile.event_list.append(event)
                touched.append(event)
                created += 1

        self.view.on_events_changed(touched)
        self._changed()

        parts: list[str] = []
        if created:
            parts.append(txt("created {n}", "{n}개 생성", n=created))
        if updated:
            parts.append(txt("updated {n}", "{n}개 갱신", n=updated))
        if rescaled:
            parts.append(
                txt(
                    "rescaled {n} condition(s)",
                    "조건 {n}개 비율 조정",
                    n=rescaled,
                )
            )
        if parts:
            self.view.on_status(
                txt(
                    "Glance gauges: {summary}. Undo with ⌘Z.",
                    "Glance 게이지: {summary}. ⌘Z로 되돌립니다.",
                    summary=", ".join(parts),
                )
            )
        return touched
