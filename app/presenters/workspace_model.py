"""작업 공간의 상태와 동작. UI 툴킷과 무관하다.

프로필·실행 세트 목록과 CRUD, 선택한 프로필의 이벤트 편집, 되돌리기 스택,
자동 저장(디바운스 타이머는 주입한 `Scheduler`)을 맡는다. 화면 갱신은
`WorkspaceView` 통지로 UI에 맡긴다.

실행은 시작 시점에 불러온 프로필을 쓰므로 실행 중 편집은 다음 시작부터
반영된다. 실행 중에는 프로필·실행 세트 이름 변경과 삭제를 막는다.
"""

from __future__ import annotations

import platform
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from loguru import logger

from app.domain.capture_geometry import CaptureResult
from app.domain.display_text import ConditionSortColumn, natural_key, sorted_conditions
from app.domain.event_editing import apply_capture, clamp_region, clear_capture
from app.domain.gauge import (
    GAUGE_DROP_WINDOW_MAX_MS,
    GAUGE_DROP_WINDOW_MIN_MS,
    MAX_GAUGE_CELLS,
    MIN_GAUGE_CELLS,
    gauge_cell_points,
    gauge_condition_valid,
    gauge_start_position,
    rescale_gauge_conditions,
)
from app.engine.gauge_probe import GaugeProbe, GaugeProbeRequest, run_gauge_probe
from app.platform.system import MonitorUtils
from app.domain.models import EventModel, GaugeCondition, ProfileModel
from app.domain.profile_events import (
    apply_target_to_same_area,
    build_event_sections,
    clone_event,
    copy_event_name,
    event_needs_attention,
    move_in_section,
    next_available_event_name,
    next_numbered_event_name,
    profile_fingerprint,
    remove_condition_references,
    rename_colliding_events,
    rename_condition_references,
    snapshot_events,
    sort_conditions_by_display_order,
    sort_sections_by_name,
    write_section_order,
)
from app.domain.runtime_toggle import (
    StartStopSettings,
    collect_runtime_toggle_validation_errors,
    normalize_runtime_toggle_trigger,
)
from app.domain.validation import (
    condition_cycle_if_added,
    event_name_taken,
    find_duplicate_event_names,
    normalized_event_name,
    timing_is_valid,
)
from app.presenters.quick_capture import quick_event
from app.presenters.workspace_sidebar import ItemKind
from app.storage.profile_display import QUICK_PROFILE_NAME
from app.storage.profile_storage import (
    backup_profile_file,
    copy_profile,
    delete_profile_files,
    ensure_quick_profile,
    list_profile_names,
    load_profile,
    ordered_profile_names,
    profile_file_problem,
    rename_profile_files,
    save_profile,
)
from app.storage.run_sets_storage import (
    copy_run_set,
    delete_run_set,
    get_run_set,
    list_run_set_names,
    rename_profile_in_run_sets,
    rename_run_set,
    upsert_run_set,
)
from app.utils.i18n import txt

@dataclass
class _GaugeCellsStreak:
    """칸 수를 연달아 바꾸는 동안의 기준값(처음 칸 수와 조건)."""

    gauge: EventModel
    base_cells: int
    base_drop_cells: int
    base: dict[int, GaugeCondition]
    undo_entry: object
    cells: int = 0
    drop_cells: int = 0
    conditions: dict[int, GaugeCondition] = field(default_factory=lambda: {})


AUTOSAVE_DELAY_MS = 250
UNDO_LIMIT = 30

CancelTimer = Callable[[], None]
# (지연 ms, 동작) → 취소 함수. UI가 자기 타이머로 구현한다.
Scheduler = Callable[[int, Callable[[], object]], CancelTimer]
SaveState = Literal["saved", "saving", "error"]
BulkAction = Literal["use", "toggle", "group"]


class WorkspaceError(ValueError):
    """사용자에게 그대로 보여 줄 거부 사유."""


class WorkspaceView(Protocol):
    """모델이 UI에 알리는 일."""

    def on_opened(self) -> None:
        """다른 프로필이나 실행 세트를 열었다. 화면 전체를 다시 그린다."""
        ...

    def on_events_changed(self, select: list[EventModel] | None) -> None:
        """이벤트 목록이 바뀌었다. `select`가 None이면 선택을 유지한다."""
        ...

    def on_catalog_changed(self) -> None:
        """프로필·실행 세트 목록이 바뀌었다."""
        ...

    def on_save_state_changed(self) -> None: ...

    def on_status(self, text: str) -> None:
        """잠깐 보여 줄 안내."""
        ...

    def show_error(self, message: str) -> None: ...

    def commit_pending_edits(self) -> None:
        """저장 직전에 입력 중인 값(이벤트 이름 등)을 확정한다."""
        ...


class WorkspaceModel:
    def __init__(
        self,
        view: WorkspaceView,
        *,
        profiles_dir: Path,
        run_sets_path: Path,
        scheduler: Scheduler,
        running_getter: Callable[[], bool],
        settings_getter: Callable[[], StartStopSettings | None] = lambda: None,
        on_catalog_changed: Callable[[str | None], object] | None = None,
        on_run_set_renamed: Callable[[str, str], object] | None = None,
    ) -> None:
        self.view = view
        self.profiles_dir = profiles_dir
        self.run_sets_path = run_sets_path
        self.scheduler = scheduler
        self.running_getter = running_getter
        self.settings_getter = settings_getter
        self.host_catalog_changed = on_catalog_changed
        self.host_run_set_renamed = on_run_set_renamed

        self.mode: ItemKind = "profile"
        self.prof_name = ""
        self.profile = ProfileModel(name="", event_list=[])
        # 헤더 입력값. 저장할 때 파일 이름·즐겨찾기에 반영한다.
        self.name_draft = ""
        self.favorite_draft = False
        self.run_set_name = ""
        self.run_set_members: list[str] = []
        self.profile_open = False

        self.save_state: SaveState = "saved"
        self.save_detail = ""
        self.saved_at = ""
        self._undo: list[tuple[str, list[EventModel]]] = []
        self._gauge_cells_streak: _GaugeCellsStreak | None = None
        self._last_saved_fingerprint: tuple[object, ...] | None = None
        self._cancel_autosave: CancelTimer | None = None
        # 조건 표 정렬(보기 전용, 저장하지 않음). None이면 저장된 순서.
        self.condition_sort: ConditionSortColumn | None = None
        self.condition_sort_descending = False

    # ── catalog ────────────────────────────────────────────────────────

    def catalog(self) -> tuple[list[str], set[str], list[str]]:
        """(프로필 표시 순서, 즐겨찾기, 실행 세트)."""
        profiles, favorites = ordered_profile_names(self.profiles_dir)
        return profiles, favorites, list_run_set_names(self.run_sets_path)

    def current_item(self) -> tuple[ItemKind, str]:
        if self.mode == "profile":
            return ("profile", self.prof_name)
        return ("run_set", self.run_set_name)

    def all_profiles(self) -> list[str]:
        return ordered_profile_names(self.profiles_dir)[0]

    def _notify_catalog(self, selected: str | None = None) -> None:
        if self.mode == "run_set" and self.run_set_name:
            # 프로필 이름 변경 등으로 세트 파일이 바뀌었을 수 있다. 화면의 옛
            # 구성으로 다시 저장하지 않도록 디스크에서 다시 읽는다.
            self.run_set_members = get_run_set(self.run_set_name, self.run_sets_path)
        self.view.on_catalog_changed()
        if self.host_catalog_changed is not None:
            self.host_catalog_changed(selected)

    def _is_current_profile(self, name: str) -> bool:
        return self.mode == "profile" and self.profile_open and name == self.prof_name

    def guard_running(self) -> None:
        """실행 중에는 이름 변경·삭제를 막는다(이름을 묻기 전에 확인한다)."""
        if self.running_getter():
            raise WorkspaceError(
                txt(
                    "Stop the run before renaming or deleting.",
                    "실행 중에는 이름을 바꾸거나 삭제할 수 없습니다.",
                )
            )

    @staticmethod
    def _guard_quick(name: str) -> None:
        if name == QUICK_PROFILE_NAME:
            raise WorkspaceError(
                txt(
                    "The Quick profile cannot be renamed or deleted.",
                    "Quick 프로필은 이름을 바꾸거나 삭제할 수 없습니다.",
                )
            )

    @staticmethod
    def _exists_error(name: str) -> WorkspaceError:
        return WorkspaceError(
            txt("'{n}' already exists.", "'{n}' 이미 있습니다.", n=name)
        )

    # ── opening ────────────────────────────────────────────────────────

    def open_profile(self, name: str) -> bool:
        if self._is_current_profile(name):
            return True
        if self.mode == "profile" and self.profile_open and not self.flush():
            self.view.on_catalog_changed()
            return False
        if name not in list_profile_names(self.profiles_dir):
            name = QUICK_PROFILE_NAME
        profile, problem = self._load_for_editing(name)
        if profile is None:
            # 손상된 파일을 빈 프로필로 열면 첫 자동 저장이 원본을 덮어쓴다.
            showing_other = (self.mode == "profile" and self.profile_open) or (
                self.mode == "run_set" and bool(self.run_set_name)
            )
            if name != QUICK_PROFILE_NAME:
                self.view.show_error(
                    txt(
                        "'{p}' could not be read, so it was not opened. "
                        "Fix or remove the file. ({e})",
                        "'{p}' 파일을 읽을 수 없어 열지 않았습니다. "
                        "파일을 고치거나 지우세요. ({e})",
                        p=name,
                        e=problem,
                    )
                )
                if showing_other:
                    self.view.on_catalog_changed()
                    return False
                return self.open_profile(QUICK_PROFILE_NAME)
            backup = backup_profile_file(self.profiles_dir, name)
            ensure_quick_profile(self.profiles_dir)
            self.view.show_error(
                txt(
                    "Quick could not be read. The file was moved to '{b}' "
                    "and an empty Quick was created. ({e})",
                    "Quick 파일을 읽을 수 없어 '{b}'(으)로 옮기고 "
                    "빈 Quick을 만들었습니다. ({e})",
                    b=backup.name,
                    e=problem,
                )
            )
            profile = load_profile(self.profiles_dir, name, migrate=True)
        self.mode = "profile"
        self.prof_name = name
        self.profile = profile
        self.profile_open = True
        self.name_draft = name
        self.favorite_draft = bool(self.profile.favorite)
        self._undo.clear()
        self._last_saved_fingerprint = profile_fingerprint(
            self.profile, self.prof_name, self.profile.favorite
        )
        self._set_save_state("saved")
        self.view.on_opened()
        return True

    def _load_for_editing(self, name: str) -> tuple[ProfileModel | None, str]:
        """편집해 다시 저장해도 되는 프로필, 아니면 (None, 이유)."""
        if problem := profile_file_problem(self.profiles_dir, name):
            return None, problem
        try:
            profile = load_profile(self.profiles_dir, name, migrate=True)
        except Exception as exc:
            logger.error(f"Workspace load failed for {name}: {exc}")
            return None, str(exc)
        if profile.load_ignored_invalid_data:
            return None, txt("invalid entries", "잘못된 항목")
        return profile, ""

    def open_run_set(self, name: str) -> bool:
        if self.mode == "run_set" and name == self.run_set_name:
            return True
        if self.mode == "profile" and self.profile_open and not self.flush():
            self.view.on_catalog_changed()
            return False
        self.mode = "run_set"
        self.run_set_name = name
        self.run_set_members = get_run_set(name, self.run_sets_path)
        # 같은 프로필로 돌아오면 디스크에서 다시 읽는다.
        self.profile_open = False
        self._set_save_state("saved")
        self.view.on_opened()
        return True

    def open_item(self, kind: ItemKind, name: str) -> bool:
        if kind == "run_set" and name in list_run_set_names(self.run_sets_path):
            return self.open_run_set(name)
        if kind == "run_set":
            return self.open_profile(self.prof_name or QUICK_PROFILE_NAME)
        return self.open_profile(name or QUICK_PROFILE_NAME)

    # ── sidebar: new / copy / rename / delete ──────────────────────────

    def default_new_name(self, kind: ItemKind) -> str:
        if kind == "profile":
            return next_available_event_name(
                txt("New profile", "새 프로필"),
                set(list_profile_names(self.profiles_dir)),
            )
        return next_available_event_name(
            txt("Run set", "실행 세트"), set(list_run_set_names(self.run_sets_path))
        )

    def new_profile(self, name: str) -> None:
        name = name.strip()
        if not name:
            raise WorkspaceError(txt("Enter profile name", "프로필 이름을 입력하세요"))
        if name in list_profile_names(self.profiles_dir):
            raise self._exists_error(name)
        save_profile(
            self.profiles_dir, ProfileModel(name=name, event_list=[]), name=name
        )
        self._notify_catalog()
        self.open_profile(name)

    def new_run_set(self, name: str) -> None:
        name = name.strip()
        if not name:
            raise WorkspaceError(txt("Enter a name.", "이름을 입력하세요."))
        if name in list_run_set_names(self.run_sets_path):
            raise self._exists_error(name)
        members = (
            [self.prof_name]
            if self.mode == "profile" and self.prof_name
            else [QUICK_PROFILE_NAME]
        )
        upsert_run_set(name, members, self.run_sets_path)
        self._notify_catalog()
        self.open_run_set(name)

    def copy_profile_item(self, name: str) -> str | None:
        """복사본 이름. 지금 편집 중인 프로필이 저장되지 않으면 None."""
        if self._is_current_profile(name) and not self.flush():
            return None
        dst = next_available_event_name(
            f"{name} - {txt('Copy', '복사본')}",
            set(list_profile_names(self.profiles_dir)),
        )
        copy_profile(self.profiles_dir, name, dst)
        self._notify_catalog()
        self.view.on_status(txt("Copied to '{n}'", "'{n}'(으)로 복사했습니다", n=dst))
        return dst

    def toggle_favorite(self, name: str) -> None:
        if self._is_current_profile(name):
            self.set_favorite(not self.favorite_draft)
            return
        profile = load_profile(self.profiles_dir, name, migrate=False)
        profile.favorite = not profile.favorite
        save_profile(self.profiles_dir, profile, name=name)
        self._notify_catalog()

    def rename_profile(self, name: str, new: str) -> None:
        self._guard_quick(name)
        self.guard_running()
        new = new.strip()
        if not new or new == name:
            return
        if self._is_current_profile(name):
            if not self.flush():
                return
            if new in list_profile_names(self.profiles_dir):
                raise self._exists_error(new)
            self.name_draft = new
            self._cancel_timer()
            if not self._run_autosave(check_name=True):
                self.name_draft = self.prof_name
                raise WorkspaceError(self.save_detail)
            self.view.on_opened()
            return
        if new in list_profile_names(self.profiles_dir):
            raise self._exists_error(new)
        rename_profile_files(self.profiles_dir, name, new)
        rename_profile_in_run_sets(name, new, self.run_sets_path)
        self._notify_catalog(new)

    def delete_profile(self, name: str) -> None:
        """확인은 UI가 먼저 받는다."""
        self._guard_quick(name)
        self.guard_running()
        if self._is_current_profile(name) and not self.open_profile(QUICK_PROFILE_NAME):
            return
        delete_profile_files(self.profiles_dir, name)
        self._notify_catalog()

    def copy_run_set_item(self, name: str) -> str:
        dst = next_available_event_name(
            f"{name} - {txt('Copy', '복사본')}",
            set(list_run_set_names(self.run_sets_path)),
        )
        copy_run_set(name, dst, self.run_sets_path)
        self._notify_catalog()
        return dst

    def rename_run_set_item(self, name: str, new: str) -> None:
        self.guard_running()
        new = new.strip()
        if not new or new == name:
            return
        try:
            rename_run_set(name, new, self.run_sets_path)
        except Exception as exc:
            raise WorkspaceError(str(exc)) from exc
        self._announce_run_set_rename(name, new)
        if self.mode == "run_set" and self.run_set_name == name:
            self.run_set_name = new
            self.run_set_members = get_run_set(new, self.run_sets_path)
            self.view.on_opened()
        self._notify_catalog()

    def delete_run_set_item(self, name: str) -> None:
        """확인은 UI가 먼저 받는다."""
        self.guard_running()
        delete_run_set(name, self.run_sets_path)
        if self.mode == "run_set" and self.run_set_name == name:
            self.open_profile(self.prof_name or QUICK_PROFILE_NAME)
        self._notify_catalog()

    def _announce_run_set_rename(self, old: str, new: str) -> None:
        """실행 창이 고른 세트를 따라가도록 카탈로그 갱신 전에 알린다."""
        if self.host_run_set_renamed is not None:
            self.host_run_set_renamed(old, new)

    # ── run set editor ─────────────────────────────────────────────────

    def set_run_set_members(self, members: list[str]) -> bool:
        """비우면 거부한다. 체크를 바꾸면 바로 저장한다."""
        if not members:
            return False
        upsert_run_set(self.run_set_name, members, self.run_sets_path)
        self.run_set_members = list(members)
        self._set_save_state("saved")
        if self.host_catalog_changed is not None:
            self.host_catalog_changed(None)
        return True

    def rename_current_run_set(self, new: str) -> None:
        self.rename_run_set_item(self.run_set_name, new)

    # ── profile header / run options ───────────────────────────────────

    @property
    def name_locked(self) -> bool:
        """Quick과 실행 중에는 프로필 이름을 바꾸지 않는다."""
        return self.prof_name == QUICK_PROFILE_NAME or self.running_getter()

    def profile_name_problem(self, text: str) -> str:
        name = text.strip()
        if not name:
            return txt("Enter profile name", "프로필 이름을 입력하세요")
        if name != self.prof_name and (self.profiles_dir / f"{name}.json").exists():
            return txt("'{n}' already exists", "'{n}' 이미 존재합니다", n=name)
        return ""

    def set_profile_name(self, text: str) -> None:
        if text == self.name_draft:
            return
        self.name_draft = text
        self._changed()

    def set_favorite(self, value: bool) -> None:
        if bool(value) == self.favorite_draft:
            return
        self.favorite_draft = bool(value)
        self._changed()

    def set_runtime_toggle(self, enabled: bool, key: str | None) -> None:
        trigger = normalize_runtime_toggle_trigger(key) if key else None
        if (bool(enabled), trigger) == (
            bool(self.profile.runtime_toggle_enabled),
            self.profile.runtime_toggle_key,
        ):
            return
        self.profile.runtime_toggle_enabled = bool(enabled)
        self.profile.runtime_toggle_key = trigger
        self.view.on_events_changed(None)
        self._changed()

    # ── undo ───────────────────────────────────────────────────────────

    def push_undo(self, label: str) -> None:
        self._undo.append((label, snapshot_events(self.profile.event_list)))
        del self._undo[:-UNDO_LIMIT]

    @property
    def undo_label(self) -> str | None:
        return self._undo[-1][0] if self._undo else None

    def undo(self) -> bool:
        if self.mode != "profile" or not self._undo:
            return False
        label, snapshot = self._undo.pop()
        self.profile.event_list[:] = snapshot
        self.view.on_events_changed([])
        self._changed()
        self.view.on_status(txt("Undone: {l}", "되돌렸습니다: {l}", l=label))
        return True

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
                event.runtime_toggle_member = bool(value) and not event.is_gauge()
            elif event.execute_action:
                event.group_id = (
                    value.strip() or None if isinstance(value, str) else None
                )
        self.view.on_events_changed(None)
        self._changed()

    def bulk_condition_candidates(self, events: Sequence[EventModel]) -> list[str]:
        """일괄 조건 후보 이름. 목록 표시 순서(상태 먼저) 뒤에, 선택한 이벤트가
        참조하지만 목록에 없는 이름(제거용)을 붙인다."""
        names = [
            event.event_name
            for section in build_event_sections(self.profile.event_list)
            for event in section.events
            if event.event_name and not event.is_gauge()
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
            # 손상된 대상을 불러오면 빈(또는 일부만 남은) 프로필이 되어,
            # 저장하는 순간 원본 이벤트가 사라진다. 덮어쓰지 않고 거부한다.
            if problem := profile_file_problem(self.profiles_dir, target):
                raise ValueError(
                    txt(
                        "'{p}' could not be read, so it was left unchanged ({e})",
                        "'{p}' 파일을 읽을 수 없어 그대로 두었습니다 ({e})",
                        p=target,
                        e=problem,
                    )
                )
            profile = load_profile(self.profiles_dir, target, migrate=True)
            if profile.load_ignored_invalid_data:
                raise ValueError(
                    txt(
                        "'{p}' has invalid entries, so it was left unchanged",
                        "'{p}' 파일에 잘못된 항목이 있어 그대로 두었습니다",
                        p=target,
                    )
                )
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

    # ── single event (detail panel) ────────────────────────────────────

    def _event_changed(self) -> None:
        self.view.on_events_changed(None)
        self._changed()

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
        if event.is_gauge() or bool(event.execute_action) == is_rule:
            # 게이지는 상태 전용이다.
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
        value = value and not event.is_gauge()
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
            event.is_gauge() or self._gauge_named(name) is not None
        ):
            # 게이지는 bool 조건 대상이 아니고, 게이지에는 bool 조건을 넣지 않는다.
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
                or self._gauge_named(name) is not None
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
            event.conditions, self.condition_sort, self.condition_sort_descending
        )

    def condition_candidates(
        self, target: EventModel
    ) -> list[tuple[EventModel, list[str] | None]]:
        """추가할 수 있는 조건 후보와, 순환이 생기면 그 경로. 상태가 먼저다."""
        events = self.profile.event_list
        if target.is_gauge():
            return []
        candidates = [
            e
            for e in events
            if e is not target
            and e.event_name
            and not e.is_gauge()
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

    def set_match_mode(self, event: EventModel, mode: str) -> None:
        if event.is_gauge() or mode == (event.match_mode or "pixel"):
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

    # ── gauge ──────────────────────────────────────────────────────────

    def _gauge_named(self, name: str) -> EventModel | None:
        return next(
            (e for e in self.profile.event_list if e.is_gauge() and e.event_name == name),
            None,
        )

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
            streak = _GaugeCellsStreak(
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
        cells = max(1, min(MAX_GAUGE_CELLS, int(cells)))
        if not event.is_gauge() or (window_ms, cells) == (
            event.gauge_drop_window_ms,
            event.gauge_drop_cells,
        ):
            return
        event.gauge_drop_window_ms = window_ms
        event.gauge_drop_cells = cells
        self._event_changed()

    def gauge_condition_rows(
        self, event: EventModel
    ) -> list[tuple[str, GaugeCondition, int | None]]:
        """(게이지 이름, 조건, 칸 수). 프로필에 없는 게이지는 칸 수가 None."""
        rows: list[tuple[str, GaugeCondition, int | None]] = []
        for name, cond in event.gauge_conditions.items():
            gauge = self._gauge_named(name)
            rows.append((name, cond, gauge.gauge_cells if gauge else None))
        return rows

    def gauge_condition_candidates(self, event: EventModel) -> list[EventModel]:
        if event.is_gauge():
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
        if gauge is None or event.is_gauge() or name in event.gauge_conditions:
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

    def _owns(self, event: EventModel) -> bool:
        """다른 프로필이나 되돌리기 전 스냅숏의 이벤트가 아니다."""
        return any(e is event for e in self.profile.event_list)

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

    # ── saving ─────────────────────────────────────────────────────────

    def _cancel_timer(self) -> None:
        if self._cancel_autosave is not None:
            self._cancel_autosave()
            self._cancel_autosave = None

    def _changed(self, check_name: bool = False) -> None:
        if self.mode != "profile" or not self.profile_open:
            return
        # 조건 추가, 목록 순서·이름 변경 뒤 조건을 목록 순서로 맞춰 저장한다.
        if sort_conditions_by_display_order(self.profile.event_list):
            self.view.on_events_changed(None)
        self._set_save_state("saving")
        self._cancel_timer()
        self._cancel_autosave = self.scheduler(
            AUTOSAVE_DELAY_MS, lambda: self._run_autosave(check_name=check_name)
        )

    @property
    def save_pending(self) -> bool:
        return self._cancel_autosave is not None

    def _run_autosave(self, check_name: bool = False) -> bool:
        self._cancel_autosave = None
        try:
            self._save(check_name=check_name)
        except Exception as exc:
            self._set_save_state("error", str(exc))
            return False
        self._set_save_state("saved")
        return True

    def save_pending_now(self) -> None:
        """예약된 자동 저장을 기다리지 않고 지금 한다(실행 시작 직전).
        실패는 저장 배지로만 알린다. 게임 중에 대화 상자를 띄우지 않는다."""
        if self.save_pending:
            self._cancel_timer()
            self._run_autosave()

    def flush(self) -> bool:
        """예약된 저장을 지금 한다. 실패하면 이유를 보이고 False."""
        if self.mode != "profile" or not self.profile_open:
            return True
        self._cancel_timer()
        self.view.commit_pending_edits()
        self._cancel_timer()
        if self._run_autosave(check_name=True):
            return True
        self.view.show_error(self.save_detail)
        return False

    def _save(self, check_name: bool = False) -> None:
        new_name = self.name_draft.strip()
        if check_name and not new_name:
            raise WorkspaceError(txt("Enter profile name", "프로필 이름을 입력하세요"))
        if not new_name:
            new_name = self.prof_name
        duplicates = find_duplicate_event_names(self.profile.event_list)
        if duplicates:
            raise WorkspaceError(
                txt(
                    "Duplicate event names are not allowed: {names}",
                    "중복 이벤트 이름은 허용되지 않습니다: {names}",
                    names=", ".join(duplicates),
                )
            )
        errors = collect_runtime_toggle_validation_errors(
            self.profile, list(self.profile.event_list), settings=self.settings_getter()
        )
        if errors:
            raise WorkspaceError(errors[0])
        renamed = new_name != self.prof_name
        if renamed:
            self._guard_quick(self.prof_name)
            if self.running_getter():
                raise WorkspaceError(
                    txt(
                        "Stop the run before renaming.",
                        "실행 중에는 이름을 바꿀 수 없습니다.",
                    )
                )
            if (self.profiles_dir / f"{new_name}.json").exists():
                raise self._exists_error(new_name)
            rename_profile_files(self.profiles_dir, self.prof_name, new_name)
            rename_profile_in_run_sets(self.prof_name, new_name, self.run_sets_path)
            self.prof_name = new_name
            self.name_draft = new_name
        favorite_changed = self.favorite_draft != bool(self.profile.favorite)
        self.profile.favorite = self.favorite_draft
        self.profile.name = self.prof_name
        fingerprint = profile_fingerprint(
            self.profile, self.prof_name, self.profile.favorite
        )
        if renamed or fingerprint != self._last_saved_fingerprint:
            save_profile(self.profiles_dir, self.profile, name=self.prof_name)
            self._last_saved_fingerprint = fingerprint
            if renamed or favorite_changed:
                self._notify_catalog(self.prof_name)
            elif self.host_catalog_changed is not None:
                self.host_catalog_changed(None)

    def _set_save_state(self, state: SaveState, detail: str = "") -> None:
        self.save_state = state
        self.save_detail = detail
        if state == "saved":
            self.saved_at = time.strftime("%H:%M:%S")
        self.view.on_save_state_changed()

    def close(self) -> bool:
        """저장하지 못하면 False(창을 닫지 않는다)."""
        if not self.flush():
            return False
        self._cancel_timer()
        return True
