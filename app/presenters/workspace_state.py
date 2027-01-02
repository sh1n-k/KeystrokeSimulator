"""작업 공간 모델의 공통 상태: 생성자, 뷰 프로토콜, 카탈로그 통지·거부 사유,
되돌리기 스택, 자동 저장. 책임별 동작 클래스가 이 클래스를 상속한다."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from app.domain.display_text import ConditionSortColumn
from app.domain.models import EventModel, GaugeCondition, ProfileModel
from app.domain.profile_events import (
    profile_fingerprint,
    snapshot_events,
    sort_conditions_by_display_order,
)
from app.domain.runtime_toggle import (
    StartStopSettings,
    collect_runtime_toggle_validation_errors,
)
from app.domain.validation import find_duplicate_event_names
from app.presenters.workspace_sidebar import ItemKind
from app.storage.profile_display import QUICK_PROFILE_NAME
from app.storage.profile_storage import (
    rename_profile_files,
    save_profile,
)
from app.storage.run_sets_storage import (
    get_run_set,
    rename_profile_in_run_sets,
)
from app.utils.i18n import txt


@dataclass
class GaugeCellsStreak:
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


class WorkspaceState:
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
        self._gauge_cells_streak: GaugeCellsStreak | None = None
        self._last_saved_fingerprint: tuple[object, ...] | None = None
        self._cancel_autosave: CancelTimer | None = None
        # 조건 표 정렬(보기 전용, 저장하지 않음). None이면 저장된 순서.
        self.condition_sort: ConditionSortColumn | None = None
        self.condition_sort_descending = False

    # ── catalog ────────────────────────────────────────────────────────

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
        self._gauge_cells_streak = None
        self.profile.event_list[:] = snapshot
        self.view.on_events_changed([])
        self._changed()
        self.view.on_status(txt("Undone: {l}", "되돌렸습니다: {l}", l=label))
        return True

    # ── events ─────────────────────────────────────────────────────────

    def _event_changed(self) -> None:
        self.view.on_events_changed(None)
        self._changed()

    def _owns(self, event: EventModel) -> bool:
        """다른 프로필이나 되돌리기 전 스냅숏의 이벤트가 아니다."""
        return any(e is event for e in self.profile.event_list)

    def _gauge_named(self, name: str) -> EventModel | None:
        return next(
            (e for e in self.profile.event_list if e.is_gauge() and e.event_name == name),
            None,
        )

    def _hexparty_named(self, name: str) -> EventModel | None:
        return next(
            (
                e
                for e in self.profile.event_list
                if e.is_hexparty() and e.event_name == name
            ),
            None,
        )

    def _glance_strip_named(self, name: str) -> EventModel | None:
        return next(
            (
                e
                for e in self.profile.event_list
                if e.is_glance_strip() and e.event_name == name
            ),
            None,
        )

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
            if (
                new_name.casefold() != self.prof_name.casefold()
                and (self.profiles_dir / f"{new_name}.json").exists()
            ):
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
