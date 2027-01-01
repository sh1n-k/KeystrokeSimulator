"""작업 공간의 프로필·실행 세트 카탈로그: 목록, 열기, 새로 만들기·복사·이름 변경·삭제,
실행 세트 구성, 프로필 헤더·실행 옵션."""

from __future__ import annotations

from loguru import logger

from app.domain.models import ProfileModel
from app.domain.profile_events import (
    next_available_event_name,
    profile_fingerprint,
)
from app.domain.runtime_toggle import normalize_runtime_toggle_trigger
from app.presenters.workspace_sidebar import ItemKind
from app.presenters.workspace_state import (
    WorkspaceError,
    WorkspaceState,
)
from app.storage.profile_display import QUICK_PROFILE_NAME
from app.storage.profile_storage import (
    backup_profile_file,
    copy_profile,
    delete_profile_files,
    ensure_quick_profile,
    list_profile_names,
    load_profile,
    load_profile_for_rewrite,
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


class WorkspaceCatalog(WorkspaceState):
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
        self._gauge_cells_streak = None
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
        self._undo.clear()
        self._gauge_cells_streak = None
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
        profile = load_profile_for_rewrite(self.profiles_dir, name, migrate=False)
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
