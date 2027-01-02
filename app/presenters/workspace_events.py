"""작업 공간 이벤트 목록 동작: 추가·복사·삭제, 일괄 변경·일괄 조건, 순서·정렬,
그룹, 다른 프로필로 복사, 대상 적용."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from app.domain.capture_geometry import CaptureResult
from app.domain.event_editing import apply_capture
from app.domain.models import EventModel
from app.domain.profile_events import (
    apply_target_to_same_area,
    build_event_sections,
    clone_event,
    copy_event_name,
    event_needs_attention,
    move_in_section,
    next_available_event_name,
    next_numbered_event_name,
    remove_condition_references,
    rename_colliding_events,
    sort_conditions_by_display_order,
    sort_sections_by_name,
    write_section_order,
)
from app.domain.validation import (
    MAX_COOLDOWN_MS,
    condition_cycle_if_added,
    cooldown_seconds_text,
    event_name_taken,
    timing_is_valid,
)
from app.presenters.quick_capture import quick_event
from app.presenters.workspace_state import (
    WorkspaceError,
    WorkspaceState,
)
from app.storage.profile_display import QUICK_PROFILE_NAME
from app.storage.profile_storage import (
    load_profile_for_rewrite,
    save_profile,
)
from app.utils.i18n import txt

BulkAction = Literal["use", "toggle", "group"]
# 일괄 타이밍에서 이벤트마다 다른 값을 그대로 두는 칸("여러 값"을 비워 둔 칸).
KEEP: Literal["keep"] = "keep"


def actions_only(events: Sequence[EventModel]) -> bool:
    """동작 전용 일괄 항목(그룹·타이밍·쿨다운)은 선택이 모두 동작일 때만 쓴다."""
    return bool(events) and all(e.execute_action for e in events)


def bulk_action_texts(
    events: Sequence[EventModel],
) -> tuple[str | None, str | None, str | None]:
    """일괄 누름 시간·랜덤·쿨다운 칸 표시. 선택한 이벤트끼리 값이 다르면 None."""

    def shared(texts: list[str]) -> str | None:
        return texts[0] if texts and len(set(texts)) == 1 else None

    def ms_text(value: float | None) -> str:
        return "" if value is None else str(int(value))

    return (
        shared([ms_text(e.press_duration_ms) for e in events]),
        shared([ms_text(e.randomization_ms) for e in events]),
        shared([cooldown_seconds_text(int(e.cooldown_ms or 0)) for e in events]),
    )


class WorkspaceEvents(WorkspaceState):
    # ── list actions ───────────────────────────────────────────────────

    def counts_text(self) -> str:
        events = self.profile.event_list
        rules = sum(1 for e in events if e.execute_action)
        parts = [
            txt("Actions {n}", "동작 {n}", n=rules),
            txt("States {n}", "상태 {n}", n=len(events) - rules),
        ]
        missing = sum(1 for e in events if event_needs_attention(e))
        if missing:
            parts.append(txt("No key {n}", "키 없음 {n}", n=missing))
        return " · ".join(parts)

    def names(self) -> set[str]:
        return {e.event_name or "" for e in self.profile.event_list}

    def group_names(self) -> list[str]:
        return sorted(
            {(e.group_id or "").strip() for e in self.profile.event_list} - {""}
        )

    def _append(self, events: list[EventModel], label: str) -> None:
        self.push_undo(label)
        self.profile.event_list.extend(events)
        self.view.on_events_changed(list(events))
        self._changed()

    def add_rule(self) -> EventModel:
        name = next_available_event_name(txt("Action", "동작"), self.names())
        event = EventModel(event_name=name, execute_action=True)
        self._append([event], txt("add action", "동작 추가"))
        return event

    def append_quick_event(self, result: CaptureResult) -> str | None:
        """Quick을 열어 둔 동안의 빠른 캡처는 여기에 붙인다. 디스크에 따로 쓰면
        이 모델의 자동 저장이 덮어쓴다. Quick이 열려 있지 않으면 None."""
        if not self._is_current_profile(QUICK_PROFILE_NAME):
            return None
        name = next_numbered_event_name(self.names())
        self._append([quick_event(name, result)], txt("quick event", "빠른 이벤트"))
        return name

    def next_signal_name(self) -> str:
        return next_available_event_name(txt("State", "상태"), self.names())

    def add_signal(
        self, name: str, result: CaptureResult, fallback: str = ""
    ) -> EventModel:
        final = name.strip() or fallback or self.next_signal_name()
        if event_name_taken(self.profile.event_list, final):
            final = next_available_event_name(final, self.names())
        event = EventModel(event_name=final, execute_action=False)
        apply_capture(event, result)
        self._append([event], txt("add state", "상태 추가"))
        return event

    def next_gauge_name(self) -> str:
        return next_available_event_name(txt("Gauge", "게이지"), self.names())

    def add_gauge(
        self, name: str, result: CaptureResult, fallback: str = ""
    ) -> EventModel:
        """첫 칸 캡처로 게이지를 만든다. 캡처한 픽셀 색이 채움 색이다."""
        final = name.strip() or fallback or self.next_gauge_name()
        if event_name_taken(self.profile.event_list, final):
            final = next_available_event_name(final, self.names())
        event = EventModel(event_name=final, execute_action=False, match_mode="gauge")
        apply_capture(event, result)
        self._append([event], txt("add gauge", "게이지 추가"))
        return event

    def copy_events(self, events: Sequence[EventModel]) -> list[EventModel]:
        if not events:
            return []
        copies: list[EventModel] = []
        for event in events:
            name = copy_event_name(
                event.event_name or "", [*self.profile.event_list, *copies]
            )
            copies.append(clone_event(event, event_name=name))
        self._append(copies, txt("copy", "복사"))
        self.view.on_status(
            txt("Copied {n} event(s)", "이벤트 {n}개를 복사했습니다", n=len(copies))
        )
        return copies

    def delete_events(self, events: Sequence[EventModel]) -> None:
        if not events:
            return
        self.push_undo(txt("delete", "삭제"))
        doomed = {id(e) for e in events}
        self.profile.event_list[:] = [
            e for e in self.profile.event_list if id(e) not in doomed
        ]
        for event in events:
            name = event.event_name or ""
            if name and not event_name_taken(self.profile.event_list, name):
                remove_condition_references(self.profile.event_list, name)
        self.view.on_events_changed([])
        self._changed()
        self.view.on_status(
            txt(
                "Deleted {n} event(s). Undo with ⌘Z.",
                "이벤트 {n}개를 삭제했습니다. ⌘Z로 되돌립니다.",
                n=len(events),
            )
        )

    def bulk(
        self, action: BulkAction, value: object, events: Sequence[EventModel]
    ) -> None:
        if not events:
            return
        self.push_undo(txt("bulk change", "일괄 변경"))
        for event in events:
            if action == "use":
                event.use_event = bool(value)
            elif action == "toggle":
                # 게이지는 상태 전용이라 단축키 묶음에 넣지 않는다.
                event.runtime_toggle_member = (
                    bool(value)
                    and not event.is_gauge()
                    and not event.is_hexparty()
                    and not event.is_glance_strip()
                )
            elif event.execute_action:
                event.group_id = (
                    value.strip() or None if isinstance(value, str) else None
                )
        self.view.on_events_changed(None)
        self._changed()

    def bulk_set_timing(
        self,
        duration_ms: int | None | Literal["keep"],
        randomization_ms: int | None | Literal["keep"],
        events: Sequence[EventModel],
    ) -> bool:
        """동작의 누름 시간·랜덤을 한 번에 바꾼다. `KEEP`인 칸은 이벤트마다 그대로
        둔다. 바뀐 뒤 규칙에 맞지 않는 이벤트가 하나라도 있으면 바꾸지 않고 False."""
        planned: list[tuple[EventModel, float | None, float | None]] = []
        for event in events:
            if not (self._owns(event) and event.execute_action):
                continue
            dur = event.press_duration_ms if duration_ms == KEEP else duration_ms
            rand = event.randomization_ms if randomization_ms == KEEP else randomization_ms
            if not timing_is_valid(
                None if dur is None else int(dur), None if rand is None else int(rand)
            ):
                return False
            if (dur, rand) != (event.press_duration_ms, event.randomization_ms):
                planned.append((event, dur, rand))
        changed = [event for event, _, _ in planned]
        if planned:
            self.push_undo(txt("bulk timing", "일괄 타이밍"))
            for event, dur, rand in planned:
                event.press_duration_ms = dur
                event.randomization_ms = rand
            self.view.on_events_changed(None)
            self._changed()
        self.view.on_status(
            txt(
                "Timing changed on {n} action(s)",
                "동작 {n}개의 타이밍을 바꿨습니다",
                n=len(changed),
            )
        )
        return True

    def bulk_set_cooldown(
        self, cooldown_ms: int | None, events: Sequence[EventModel]
    ) -> None:
        """동작의 쿨다운을 한 번에 바꾼다. 비우면 없음(0), 범위 밖은 줄인다."""
        value = max(0, min(MAX_COOLDOWN_MS, int(cooldown_ms or 0)))
        changed = [
            e
            for e in events
            if self._owns(e) and e.execute_action and int(e.cooldown_ms or 0) != value
        ]
        if changed:
            self.push_undo(txt("bulk cooldown", "일괄 쿨다운"))
            for event in changed:
                event.cooldown_ms = value
            self.view.on_events_changed(None)
            self._changed()
        self.view.on_status(
            txt(
                "Cooldown changed on {n} action(s)",
                "동작 {n}개의 쿨다운을 바꿨습니다",
                n=len(changed),
            )
        )

    def bulk_condition_candidates(self, events: Sequence[EventModel]) -> list[str]:
        """일괄 조건 후보 이름. 목록 표시 순서(상태 먼저) 뒤에, 선택한 이벤트가
        참조하지만 목록에 없는 이름(제거용)을 붙인다."""
        names = [
            event.event_name
            for section in build_event_sections(self.profile.event_list)
            for event in section.events
            if event.event_name
            and not event.is_gauge()
            and not event.is_hexparty()
            and not event.is_glance_strip()
        ]
        known = set(names)
        for event in events:
            for name in event.conditions:
                if name not in known:
                    known.add(name)
                    names.append(name)
        return names

    def bulk_set_condition(
        self, name: str, state: bool, events: Sequence[EventModel]
    ) -> None:
        """선택한 이벤트에 조건을 넣거나 값을 바꾼다. 자기 자신이거나 순환이
        생기는 이벤트는 건너뛴다."""
        targets = [e for e in events if self._owns(e)]
        if not name or not targets:
            return
        if (
            name not in {e.event_name for e in self.profile.event_list}
            or self._gauge_named(name) is not None
            or self._hexparty_named(name) is not None
            or self._glance_strip_named(name) is not None
        ):
            self.view.on_status(
                txt(
                    "'{n}' is not in this profile, so it can only be removed.",
                    "'{n}'은(는) 이 프로필에 없어 제거만 할 수 있습니다.",
                    n=name,
                )
            )
            return
        self.push_undo(txt("bulk condition", "일괄 조건"))
        changed = skipped = derived = 0
        for event in targets:
            if (
                event.is_gauge()
                or event.is_hexparty()
                or event.is_glance_strip()
                or event.event_name == name
                or condition_cycle_if_added(self.profile.event_list, event, name)
            ):
                skipped += 1
                continue
            if event.conditions.get(name) is state:
                continue
            was_derived = event.is_derived_state()
            event.conditions[name] = state
            changed += 1
            if event.is_derived_state() and not was_derived:
                derived += 1
        self._finish_bulk_condition(changed, skipped, derived)

    def bulk_remove_condition(self, name: str, events: Sequence[EventModel]) -> None:
        targets = [e for e in events if self._owns(e)]
        if not name or not targets:
            return
        self.push_undo(txt("bulk condition", "일괄 조건"))
        changed = 0
        for event in targets:
            if name in event.conditions:
                event.conditions.pop(name)
                changed += 1
        self._finish_bulk_condition(changed, 0)

    def _finish_bulk_condition(
        self, changed: int, skipped: int, derived: int = 0
    ) -> None:
        if not changed:
            self._undo.pop()
        else:
            self.view.on_events_changed(None)
            self._changed()
        message = txt(
            "Conditions changed on {n} event(s)",
            "이벤트 {n}개의 조건을 바꿨습니다",
            n=changed,
        )
        if skipped:
            message += txt(
                " ({n} skipped: self or cycle)",
                " (건너뜀 {n}개: 자기 자신 또는 순환)",
                n=skipped,
            )
        if derived:
            # 화면 없는 상태가 조건을 얻으면 파생 상태가 되어 실행에 로드된다.
            message += txt(
                " — {n} screenless state(s) are now derived (on when conditions match)",
                " — 화면 없는 상태 {n}개가 파생 상태가 됐습니다(조건이 맞으면 켜짐)",
                n=derived,
            )
        self.view.on_status(message)

    def move_event(self, moved: EventModel, target: EventModel) -> bool:
        """`moved`를 `target` 자리로 옮긴다. 같은 묶음 안에서만 된다."""
        if moved is target:
            return False
        for section in build_event_sections(self.profile.event_list):
            members = [id(e) for e in section.events]
            if id(moved) in members and id(target) in members:
                index = members.index(id(target))
                return self.reorder(move_in_section(section.events, moved, index))
        return False

    def reorder(self, ordered: list[EventModel]) -> bool:
        self.push_undo(txt("reorder", "순서 변경"))
        if not write_section_order(ordered):
            self._undo.pop()
            return False
        self.view.on_events_changed(None)
        self._changed()
        return True

    def sort_by_name(self) -> None:
        self.push_undo(txt("sort by name", "이름순 정렬"))
        if not sort_sections_by_name(self.profile.event_list):
            self._undo.pop()
            self.view.on_status(txt("Already in name order.", "이미 이름순입니다."))
            return
        self.view.on_events_changed(None)
        self._changed()
        self.view.on_status(
            txt("Sorted each section by name.", "묶음마다 이름순으로 정렬했습니다.")
        )

    def rename_group(self, old: str, new: str) -> None:
        new = new.strip()
        if not new or new == old:
            return
        existing = {
            (e.group_id or "").strip().casefold() for e in self.profile.event_list
        }
        if new.casefold() != old.casefold() and new.casefold() in existing:
            raise self._exists_error(new)
        self.push_undo(txt("rename group", "그룹 이름 변경"))
        for event in self.profile.event_list:
            if (event.group_id or "").strip() == old:
                event.group_id = new
        self.view.on_events_changed(None)
        self._changed()

    def clear_group(self, group: str) -> None:
        self.push_undo(txt("ungroup", "그룹 해제"))
        for event in self.profile.event_list:
            if (event.group_id or "").strip() == group:
                event.group_id = None
        self.view.on_events_changed(None)
        self._changed()

    def copy_to_profile(self, target: str, events: Sequence[EventModel]) -> None:
        if not events:
            return
        try:
            profile = load_profile_for_rewrite(self.profiles_dir, target)
            copies = [clone_event(e) for e in events]
            renamed = rename_colliding_events(
                copies, (e.event_name or "" for e in profile.event_list)
            )
            profile.event_list.extend(copies)
            sort_conditions_by_display_order(profile.event_list)
            save_profile(self.profiles_dir, profile, name=target)
        except Exception as exc:
            raise WorkspaceError(
                txt("Copy failed: {e}", "복사 실패: {e}", e=exc)
            ) from exc
        message = txt(
            "Copied {n} event(s) to '{p}'",
            "'{p}'에 이벤트 {n}개를 복사했습니다",
            n=len(copies),
            p=target,
        )
        if renamed:
            message += txt(" ({n} renamed)", " (이름 {n}개 변경)", n=len(renamed))
        self.view.on_status(message)

    def apply_target(self, source: EventModel) -> int:
        self.push_undo(txt("apply target", "대상 적용"))
        count = apply_target_to_same_area(self.profile.event_list, source)
        if not count:
            self._undo.pop()
            self.view.on_status(
                txt(
                    "No other events at that area.",
                    "같은 위치의 다른 이벤트가 없습니다.",
                )
            )
            return 0
        self.view.on_events_changed(None)
        self._changed()
        self.view.on_status(
            txt("Updated {n} event(s)", "이벤트 {n}개를 바꿨습니다", n=count)
        )
        return count
