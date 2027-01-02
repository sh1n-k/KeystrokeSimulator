"""작업 공간 상세 패널의 단일 이벤트 편집: 이름·종류·키·그룹·옵션, 조건,
타이밍·매칭 방식, 화면 캡처 적용·지우기."""

from __future__ import annotations

from app.domain.capture_geometry import CaptureResult
from app.domain.display_text import (
    ConditionSortColumn,
    natural_key,
    sorted_conditions,
    usage_text,
)
from app.domain.event_editing import apply_capture, clamp_region, clear_capture
from app.domain.models import EventModel
from app.domain.profile_events import (
    event_display_order,
    events_using,
    rename_condition_references,
)
from app.domain.validation import (
    MAX_COOLDOWN_MS,
    condition_cycle_if_added,
    event_name_taken,
    normalized_event_name,
    timing_is_valid,
)
from app.presenters.workspace_state import WorkspaceState
from app.utils.i18n import txt


class WorkspaceEventEditing(WorkspaceState):
    # ── single event (detail panel) ────────────────────────────────────

    def rename_event(self, event: EventModel, text: str) -> str:
        """이름을 바꾼다. 거부하면 그 이유, 받아들이면 빈 문자열."""
        if not self._owns(event):
            # 조건 참조를 바꾸면 지금 프로필이 오염되므로 무시한다.
            return ""
        new_name = normalized_event_name(text)
        old_name = event.event_name or ""
        if new_name == old_name:
            return ""
        if not new_name:
            return txt("Enter a name.", "이름을 입력하세요.")
        if event_name_taken(self.profile.event_list, new_name, ignore=event):
            return txt(
                "'{name}' already exists.",
                "'{name}' 이름이 이미 있습니다.",
                name=new_name,
            )
        event.event_name = new_name
        if old_name:
            rename_condition_references(self.profile.event_list, old_name, new_name)
        self._event_changed()
        return ""

    def set_event_kind(self, event: EventModel, is_rule: bool) -> None:
        if (
            event.is_gauge()
            or event.is_hexparty()
            or event.is_glance_strip()
            or bool(event.execute_action) == is_rule
        ):
            # 게이지·HexParty는 상태 전용이다.
            return
        event.execute_action = is_rule
        self._event_changed()

    def set_event_key(self, event: EventModel, key: str | None) -> None:
        """키를 고르면 대기 동작이 풀린다. 키와 대기는 둘 중 하나만 쓴다."""
        key = key or None
        if key == event.key_to_enter and not event.wait_action:
            return
        event.key_to_enter = key
        event.wait_action = False
        self._event_changed()

    def set_event_wait(self, event: EventModel) -> None:
        """대기 동작으로 바꾼다. 남은 키는 지워 둘 중 하나만 저장되게 한다."""
        if event.wait_action and event.key_to_enter is None:
            return
        event.wait_action = True
        event.key_to_enter = None
        self._event_changed()

    def set_event_group(self, event: EventModel, group: str | None) -> None:
        """그룹 변경은 실행 우선순위 묶음을 바꾸므로 되돌리기 대상이다."""
        value = (group or "").strip() or None
        if value == ((event.group_id or "").strip() or None):
            return
        self.push_undo(txt("group", "그룹"))
        event.group_id = value
        self._event_changed()

    def set_event_use(self, event: EventModel, value: bool) -> None:
        if bool(event.use_event) == value:
            return
        event.use_event = value
        self._event_changed()

    def set_event_toggle_member(self, event: EventModel, value: bool) -> None:
        value = (
            value
            and not event.is_gauge()
            and not event.is_hexparty()
            and not event.is_glance_strip()
        )
        if bool(event.runtime_toggle_member) == value:
            return
        event.runtime_toggle_member = value
        self._event_changed()

    def set_event_invert(self, event: EventModel, value: bool) -> None:
        if bool(event.invert_match) == value:
            return
        event.invert_match = value
        self._event_changed()

    def set_condition(self, event: EventModel, name: str, state: bool) -> None:
        if event.conditions.get(name) is state:
            return
        if name not in event.conditions and (
            event.is_gauge()
            or event.is_hexparty()
            or event.is_glance_strip()
            or self._gauge_named(name) is not None
            or any(
                (e.is_hexparty() or e.is_glance_strip()) and e.event_name == name
                for e in self.profile.event_list
            )
        ):
            # 게이지·HexParty는 bool 조건 대상이 아니고, bool 조건을 넣지 않는다.
            return
        event.conditions[name] = state
        self._event_changed()

    def remove_condition(self, event: EventModel, name: str) -> None:
        if name not in event.conditions:
            return
        event.conditions.pop(name)
        self._event_changed()

    def cycle_condition(self, event: EventModel, name: str) -> None:
        """일괄 행렬 칸: 켜짐 → 꺼짐 → 없음 → 켜짐. 되돌리기 한 단계.

        프로필에 없는 이름은 일괄 조건과 같이 제거만 한다. 꺼짐으로 바꾸면
        늘 맞는 조건이 되어 그동안 멈춰 있던 동작이 실행되기 때문이다.
        """
        if not self._owns(event) or not name:
            return
        state = event.conditions.get(name)
        known = name in {e.event_name for e in self.profile.event_list}
        if state is None:
            if not known:
                self.view.on_status(
                    txt(
                        "'{n}' is not in this profile, so it can only be removed.",
                        "'{n}'은(는) 이 프로필에 없어 제거만 할 수 있습니다.",
                        n=name,
                    )
                )
                return
            if (
                event.is_gauge()
                or event.is_hexparty()
                or event.is_glance_strip()
                or self._gauge_named(name) is not None
                or self._hexparty_named(name) is not None
                or self._glance_strip_named(name) is not None
                or event.event_name == name
                or condition_cycle_if_added(self.profile.event_list, event, name)
            ):
                self.view.on_status(
                    txt(
                        "'{n}' can't be added to '{e}': self or cycle.",
                        "'{e}'에 '{n}'을(를) 넣을 수 없습니다: 자기 자신 또는 순환",
                        n=name,
                        e=event.event_name or "",
                    )
                )
                return
        self.push_undo(txt("condition", "조건"))
        was_derived = event.is_derived_state()
        if state is None:
            event.conditions[name] = True
        elif state and known:
            event.conditions[name] = False
        else:
            event.conditions.pop(name)
        self._event_changed()
        if event.is_derived_state() and not was_derived:
            # 일괄 조건 추가와 같이, 화면 없는 상태가 파생 상태로 바뀐 것을 알린다.
            self.view.on_status(
                txt(
                    "'{e}' is now a derived state (on when conditions match).",
                    "'{e}'이(가) 파생 상태가 됐습니다(조건이 맞으면 켜짐).",
                    e=event.event_name or "",
                )
            )

    def cycle_condition_sort(self, column: ConditionSortColumn) -> None:
        """같은 열을 누를 때마다 오름차순 → 내림차순 → 저장된 순서."""
        if self.condition_sort != column:
            self.condition_sort, self.condition_sort_descending = column, False
        elif not self.condition_sort_descending:
            self.condition_sort_descending = True
        else:
            self.condition_sort, self.condition_sort_descending = None, False

    def condition_rows(self, event: EventModel) -> list[tuple[str, bool]]:
        return sorted_conditions(
            event.conditions,
            self.condition_sort,
            self.condition_sort_descending,
            order=event_display_order(self.profile.event_list),
        )

    def usage_rows(self, event: EventModel) -> list[tuple[EventModel, str]]:
        """`event`를 조건으로 쓰는 이벤트와 표시 문자열(목록 순서)."""
        name = event.event_name or ""
        return [
            (user, usage_text(user, name))
            for user in events_using(self.profile.event_list, name)
        ]

    def condition_candidates(
        self, target: EventModel
    ) -> list[tuple[EventModel, list[str] | None]]:
        """추가할 수 있는 조건 후보와, 순환이 생기면 그 경로. 상태가 먼저다."""
        events = self.profile.event_list
        if target.is_gauge() or target.is_hexparty() or target.is_glance_strip():
            return []
        candidates = [
            e
            for e in events
            if e is not target
            and e.event_name
            and not e.is_gauge()
            and not e.is_hexparty()
            and not e.is_glance_strip()
            and e.event_name not in target.conditions
        ]
        candidates.sort(
            key=lambda e: (bool(e.execute_action), natural_key(e.event_name or ""))
        )
        return [
            (e, condition_cycle_if_added(events, target, e.event_name or ""))
            for e in candidates
        ]

    def set_event_timing(
        self, event: EventModel, duration_ms: int | None, randomization_ms: int | None
    ) -> bool:
        """규칙에 맞지 않으면 False. 그대로면 저장하지 않는다."""
        if not timing_is_valid(duration_ms, randomization_ms):
            return False
        if (duration_ms, randomization_ms) == (
            event.press_duration_ms,
            event.randomization_ms,
        ):
            return True
        event.press_duration_ms = duration_ms
        event.randomization_ms = randomization_ms
        self._event_changed()
        return True

    def set_event_cooldown(self, event: EventModel, cooldown_ms: int | None) -> None:
        """비우면 쿨다운 없음(0). 범위 밖 값은 0~최대로 줄인다."""
        value = max(0, min(MAX_COOLDOWN_MS, int(cooldown_ms or 0)))
        if value == int(event.cooldown_ms or 0):
            return
        event.cooldown_ms = value
        self._event_changed()

    def set_match_mode(self, event: EventModel, mode: str) -> None:
        if (
            event.is_gauge()
            or event.is_hexparty()
            or event.is_glance_strip()
            or mode == (event.match_mode or "pixel")
        ):
            return
        event.match_mode = mode
        if mode == "region":
            clamp_region(event)
        self._event_changed()

    def set_region_size(self, event: EventModel, width: int, height: int) -> None:
        if event.match_mode != "region":
            return
        before = event.region_size
        event.region_size = (width, height)
        clamp_region(event)
        if event.region_size != before:
            self._event_changed()

    def clear_screen(self, event: EventModel) -> None:
        """캡처본은 다시 입력할 수 없으므로 바꾸기 전에 되돌리기 지점을 남긴다."""
        if not self._owns(event):
            return
        self.push_undo(txt("screen", "화면"))
        clear_capture(event)
        self._event_changed()
        if event.is_derived_state():
            # 화면을 지워도 조건이 남은 상태는 파생 상태로 실행에 로드된다.
            self.view.on_status(
                txt(
                    "Screen cleared. '{n}' still has conditions, so it now runs "
                    "as a derived state (on when conditions match).",
                    "화면을 지웠습니다. '{n}'에 조건이 남아 있어 이제 파생 "
                    "상태로 동작합니다(조건이 맞으면 켜짐).",
                    n=event.event_name or "",
                )
            )

    def apply_capture_to(self, event: EventModel, result: CaptureResult) -> None:
        if not self._owns(event):
            return
        self.push_undo(txt("screen", "화면"))
        apply_capture(event, result)
        self._event_changed()
