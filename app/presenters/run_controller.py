"""실행 창의 상태와 동작. UI 툴킷과 무관하다.

고른 대상·실행·수정키 세트로 준비 상태를 판정하고, 시작/중지와 단축키 묶음
켜고 끄기를 맡는다. 전역 입력 리스너는 `input`(`RunInputController`)이,
화면 갱신·HUD 닫기·창 위치는 `RunHost`가 맡는다.
"""

from __future__ import annotations

import platform
import time
from functools import cached_property
from pathlib import Path

from loguru import logger

from app.domain.models import EventModel, ProfileModel
from app.domain.run_composition import ComposedRunSession, compose_run_session
from app.domain.runtime_toggle import (
    normalize_runtime_toggle_trigger,
    runtime_toggle_member_count,
)
from app.engine.processor import (
    EventTrace,
    GaugeReading,
    GlanceStripReading,
    HexPartyReading,
    KeystrokeProcessor,
)
from app.platform.system import ProcessUtils
from app.presenters.run_input import RunInputController
from app.presenters.run_readiness import RunReadinessMixin
from app.presenters.run_support import (
    cycle_trace_lines,
    gauge_readings_text,
    glance_strip_readings_text,
    hexparty_readings_text,
    process_name,
    push_recent_input,
    recent_input_lines,
    runnable_events,
    safe_call,
    selected_process_pid,
)
from app.storage.app_state import StateUtils
from app.storage.modkey_sets_storage import (
    DEFAULT_MODKEY_SET_NAME,
    default_modification_keys,
    get_modkey_set,
)
from app.storage.profile_storage import (
    list_profile_names,
    load_profile,
    load_profile_checked,
)
from app.storage.run_sets_storage import (
    CURRENT_RUN_SET_ID,
    get_run_set,
    is_current_run_set,
)
from app.storage.settings_storage import (
    load_user_settings,
    save_user_settings,
)
from app.utils.i18n import normalize_language, set_language, txt

_DEFAULT_LOAD_PROFILE = load_profile


class RunController(RunReadinessMixin):
    @cached_property
    def input(self) -> RunInputController:
        return RunInputController(self.router, self)

    # ── settings and selection ─────────────────────────────────────────

    def load_settings(self) -> None:
        self.settings, can_save_settings = load_user_settings(self.settings_path)
        self.settings.language = normalize_language(self.settings.language)
        set_language(self.settings.language)
        if can_save_settings:
            save_user_settings(self.settings, self.settings_path)
        safe_call(
            self.sound_player.set_notification_pack,
            self.settings.notification_sound_pack,
        )
        safe_call(
            self.sound_player.set_runtime_toggle_pack,
            self.settings.runtime_toggle_sound_pack,
        )

    def run_profile_names(self) -> list[str]:
        """Members of the chosen run set, else the chosen profile."""
        sel = self.host.selection()
        set_id = (sel.run_set or "").strip()
        if set_id and not is_current_run_set(set_id):
            # 멤버가 모두 사라진 세트를 마지막 프로필로 대신 돌리지 않는다.
            available = set(list_profile_names(self.profiles_dir))
            return [n for n in get_run_set(set_id, self.run_sets_path) if n in available]
        return [sel.profile] if sel.profile else []

    def target_process_is_active(self) -> bool:
        return ProcessUtils.is_process_active(
            selected_process_pid(self.host.selection().process)
        )

    def run_set_status_label(self) -> str:
        """Short label for status lines: the profile, or the named set."""
        sel = self.host.selection()
        set_id = (sel.run_set or "").strip()
        if set_id and not is_current_run_set(set_id):
            return txt("Set {name}", "세트 {name}", name=set_id)
        return (sel.profile or "—").strip() or "—"

    def run_target_label(self, profile_names: list[str] | None = None) -> str:
        """"BM_야수" 또는 "세트 레이드 (프로필 2개)"."""
        target = self.run_set_status_label()
        members = self.run_set_members_status_label(profile_names)
        return target if members in ("—", target) else f"{target} ({members})"

    def run_set_members_status_label(
        self, profile_names: list[str] | None = None
    ) -> str:
        """Compact member summary: profile name, count, or em dash."""
        names = profile_names
        if names is None:
            names = self.run_profile_names()
        cleaned = [n for n in names if n]
        if not cleaned:
            return "—"
        if len(cleaned) == 1:
            return cleaned[0]
        return txt("{count} profiles", "프로필 {count}개", count=len(cleaned))

    def status_detail_with_selection(self, detail: str) -> str:
        """Append the run target + modkey set when not already present."""
        sel = self.host.selection()
        profile_name = (sel.profile or "").strip()
        modkey_set_name = (sel.modkey_set or "").strip()
        if not profile_name and not modkey_set_name:
            return detail
        if "Modifier keys " in detail or "수정키 " in detail:
            return detail
        line = txt(
            "Run {target} · Modifier keys {modkey_set}",
            "실행 {target} · 수정키 {modkey_set}",
            target=self.run_target_label(),
            modkey_set=modkey_set_name or "—",
        )
        return f"{detail}\n{line}" if detail else line

    # ── composing a run ────────────────────────────────────────────────

    def load_profiles_for_run(
        self, names: list[str], *, migrate: bool
    ) -> tuple[list[tuple[str, ProfileModel]], list[str]]:
        loaded: list[tuple[str, ProfileModel]] = []
        load_errors: list[str] = []
        profiles_dir = Path(self.profiles_dir)
        for name in names:
            jpath = profiles_dir / f"{name}.json"
            try:
                if load_profile is _DEFAULT_LOAD_PROFILE and jpath.is_file():
                    profile = load_profile_checked(profiles_dir, name, migrate=migrate)
                else:
                    profile = load_profile(profiles_dir, name, migrate=migrate)
            except Exception as exc:
                load_errors.append(
                    txt(
                        "Profile '{profile}' could not be loaded: {error}",
                        "프로필 '{profile}'을(를) 불러오지 못했습니다: {error}",
                        profile=name,
                        error=exc,
                    )
                )
                continue
            loaded.append((name, profile))
        return loaded, load_errors

    def compose_selected_run(
        self,
        *,
        migrate: bool,
        copy_images: bool = True,
        names: list[str] | None = None,
    ) -> tuple[ComposedRunSession | None, list[str]]:
        run_names = self.run_profile_names() if names is None else names
        if not run_names:
            return None, [
                txt(
                    "Select at least one profile to run.",
                    "실행할 프로필을 하나 이상 선택하세요.",
                )
            ]
        loaded, load_errors = self.load_profiles_for_run(run_names, migrate=migrate)
        if load_errors and not loaded:
            return None, load_errors
        if not loaded:
            return None, load_errors or [
                txt(
                    "Select at least one profile to run.",
                    "실행할 프로필을 하나 이상 선택하세요.",
                )
            ]
        session = compose_run_session(
            loaded,
            settings=self.settings,
            os_name=platform.system(),
            copy_images=copy_images,
        )
        errors = list(load_errors) + list(session.errors)
        if errors:
            return session, errors
        return session, []

    # ── runtime toggle session ─────────────────────────────────────────

    def reset_runtime_toggle_session(self) -> None:
        self.runtime_toggle_enabled = False
        self.runtime_toggle_key = None
        self.runtime_toggle_active = False
        self.runtime_toggle_member_count = 0
        self.input.latest_runtime_scroll_time = None

    def configure_runtime_toggle_session(
        self,
        *,
        enabled: bool,
        toggle_key: str | None,
        events: list[EventModel],
    ) -> None:
        self.reset_runtime_toggle_session()
        key = normalize_runtime_toggle_trigger(toggle_key)
        member_count = runtime_toggle_member_count(events)
        self.runtime_toggle_enabled = bool(enabled and key and member_count > 0)
        self.runtime_toggle_key = key if self.runtime_toggle_enabled else None
        self.runtime_toggle_member_count = (
            member_count if self.runtime_toggle_enabled else 0
        )

    # ── start / stop ───────────────────────────────────────────────────

    def set_dry_run(self, enabled: bool) -> None:
        if self.is_running:
            return
        self.dry_run = bool(enabled)

    def toggle_start_stop(self) -> None:
        # Start/stop can take hundreds of ms (processor + UI + sound). A second
        # Option+Shift during that window must not be dropped silently.
        if self.toggle_transition_in_progress:
            self._pending_start_stop_toggle = True
            return
        self.toggle_transition_in_progress = True
        try:
            if not self.is_running:
                if self.start_simulation():
                    self.is_running = True
                self.host.on_run_state_changed()
            else:
                self.is_running = False
                self.stop_simulation()
        finally:
            self.toggle_transition_in_progress = False
            if self._pending_start_stop_toggle:
                self._pending_start_stop_toggle = False
                # Defer so we do not recurse inside the input drain stack.
                try:
                    self.host.defer(self.toggle_start_stop)
                except Exception:
                    self.toggle_start_stop()

    def start_simulation(self) -> bool:
        # 빠른 캡처 HUD는 모달이 아니다. 실행 중 전역 CTRL을 캡처·저장으로
        # 받지 않도록 실행 전에 닫는다.
        self.host.before_start()
        # 대상 앱을 재시작했으면 PID가 바뀌었으니 목록을 다시 읽어 따라간다.
        self.host.refresh_processes()
        process = self.host.selection().process
        run_names = self.run_profile_names()
        if not (process and "(" in process and run_names):
            return False

        session, compose_errors = self.compose_selected_run(migrate=True, names=run_names)
        if compose_errors or session is None:
            return False

        events = runnable_events(list(session.events))
        if not events:
            return False
        self.configure_runtime_toggle_session(
            enabled=bool(session.runtime_toggle_enabled),
            toggle_key=session.runtime_toggle_key,
            events=events,
        )

        set_name = self.host.selection().modkey_set or DEFAULT_MODKEY_SET_NAME
        try:
            mod_keys = get_modkey_set(set_name, self.modkey_sets_path)
        except Exception as exc:
            logger.warning(f"Modifier key set load failed for '{set_name}': {exc}")
            mod_keys = default_modification_keys()

        self.terminate_event.clear()
        try:
            self.keystroke_processor = KeystrokeProcessor(
                self,
                process,
                events,
                mod_keys,
                self.terminate_event,
                dry_run=self.dry_run,
                on_target_lost=self.report_target_process_lost,
                on_gauge_values=self.report_gauge_values,
                on_hexparty_values=self.report_hexparty_values,
                on_glance_strip_values=self.report_glance_strip_values,
                on_key_pressed=self.report_key_pressed,
                on_cycle_trace=self.report_cycle_trace,
            )
        except Exception:
            self.keystroke_processor = None
            self.reset_runtime_toggle_session()
            raise
        if not self.keystroke_processor.event_data_list:
            self.keystroke_processor = None
            self.reset_runtime_toggle_session()
            return False

        # macOS tap/poll은 트리거를 누르고 있는 동안에도 살려 둔다. 단축키 묶음
        # 트리거는 실행 상태를 직접 읽으므로 다시 걸 필요가 없다.
        if platform.system() != "Darwin" or not self.input.ctrl_check_active:
            self.input.setup_event_handlers()

        self.input.run_pid = selected_process_pid(process)
        self.recent_inputs = []
        self.recent_inputs_show_profile = len(run_names) > 1
        self.host.on_recent_inputs_changed()
        self.cycle_traces = []
        self.cycle_traces_show_profile = len(run_names) > 1
        self.host.on_cycle_trace_changed()
        self.keystroke_processor.start()
        self.save_state()
        self.sound_player.play_start_sound()
        return True

    def report_target_process_lost(self, pid: int) -> None:
        """processor 스레드에서 불린다. 대상 앱이 종료됐으니 메인 스레드에서
        같은 이름의 새 프로세스를 찾게 한다."""
        self.router.post(lambda: self.follow_restarted_target(pid))

    def report_gauge_values(self, readings: list[GaugeReading]) -> None:
        """processor 스레드에서 불린다. 표시는 메인 스레드에서 한다."""
        processor = self.keystroke_processor
        self.router.post(lambda: self.show_gauge_values(processor, readings))

    def show_gauge_values(
        self, processor: KeystrokeProcessor | None, readings: list[GaugeReading]
    ) -> None:
        # 중지 뒤에 도착한 이전 실행의 값은 버린다.
        if not self.is_running or processor is None or processor is not self.keystroke_processor:
            return
        self.gauge_text = gauge_readings_text(readings)
        self.host.on_gauge_values_changed()

    def report_hexparty_values(self, readings: list[HexPartyReading]) -> None:
        processor = self.keystroke_processor
        self.router.post(lambda: self.show_hexparty_values(processor, readings))

    def show_hexparty_values(
        self, processor: KeystrokeProcessor | None, readings: list[HexPartyReading]
    ) -> None:
        if not self.is_running or processor is None or processor is not self.keystroke_processor:
            return
        self.hexparty_text = hexparty_readings_text(readings)
        self.host.on_gauge_values_changed()

    def report_glance_strip_values(
        self, readings: list[GlanceStripReading]
    ) -> None:
        processor = self.keystroke_processor
        self.router.post(lambda: self.show_glance_strip_values(processor, readings))

    def show_glance_strip_values(
        self,
        processor: KeystrokeProcessor | None,
        readings: list[GlanceStripReading],
    ) -> None:
        if (
            not self.is_running
            or processor is None
            or processor is not self.keystroke_processor
        ):
            return
        self.glance_strip_text = glance_strip_readings_text(readings)
        self.host.on_gauge_values_changed()

    def report_cycle_trace(self, traces: list[EventTrace]) -> None:
        processor = self.keystroke_processor
        self.router.post(lambda: self.show_cycle_trace(processor, traces))

    def show_cycle_trace(
        self, processor: KeystrokeProcessor | None, traces: list[EventTrace]
    ) -> None:
        if (
            not self.is_running
            or processor is None
            or processor is not self.keystroke_processor
        ):
            return
        self.cycle_traces = list(traces)
        self.host.on_cycle_trace_changed()

    def cycle_trace_lines(self) -> list[str]:
        return cycle_trace_lines(
            self.cycle_traces, show_profile=self.cycle_traces_show_profile
        )

    def report_key_pressed(self, name: str, key: str) -> None:
        """processor 스레드에서 불린다. 누른 시각은 여기서 재고 표시는 메인 스레드에서 한다."""
        processor = self.keystroke_processor
        at = time.time()
        self.router.post(lambda: self.show_key_pressed(processor, name, key, at))

    def show_key_pressed(
        self, processor: KeystrokeProcessor | None, name: str, key: str, at: float
    ) -> None:
        # 중지 뒤에 도착한 이전 실행의 입력은 버린다.
        if not self.is_running or processor is None or processor is not self.keystroke_processor:
            return
        self.recent_inputs = push_recent_input(
            self.recent_inputs, name, key, at, dry_run=self.dry_run
        )
        self.host.on_recent_inputs_changed()

    def recent_input_lines(self) -> list[str]:
        return recent_input_lines(
            self.recent_inputs, show_profile=self.recent_inputs_show_profile
        )

    def follow_restarted_target(self, lost_pid: int) -> None:
        """실행 중 대상 앱을 재시작했으면 새 PID로 이어서 입력한다."""
        processor = self.keystroke_processor
        if not self.is_running or processor is None or processor.pid != lost_pid:
            return
        self.host.refresh_processes()
        new_pid = selected_process_pid(self.host.selection().process)
        if new_pid is None or new_pid == lost_pid:
            return
        logger.info(f"Target process restarted: PID {lost_pid} -> {new_pid}")
        processor.pid = new_pid
        self.input.run_pid = new_pid

    def stop_simulation(self, *, shutting_down: bool = False) -> None:
        if self.keystroke_processor:
            safe_call(self.keystroke_processor.stop)
            self.keystroke_processor = None
        self.terminate_event.set()
        self.reset_runtime_toggle_session()
        self.gauge_text = ""
        self.hexparty_text = ""
        self.glance_strip_text = ""
        if shutting_down:
            return
        if platform.system() != "Darwin" or not self.settings.toggle_start_stop_mac:
            self.input.setup_event_handlers()

        if safe_call(self.host.is_alive):
            self.sound_player.play_stop_sound()
            self.host.on_run_state_changed()

    def toggle_runtime_event_group(self) -> bool:
        if not (
            self.is_running
            and self.keystroke_processor
            and self.runtime_toggle_enabled
            and self.runtime_toggle_key
        ):
            return False

        next_state = not self.runtime_toggle_active
        safe_call(self.keystroke_processor.set_runtime_toggle_active, next_state)
        self.runtime_toggle_active = next_state
        if self.settings.runtime_toggle_sound_enabled:
            if next_state:
                self.sound_player.play_runtime_toggle_on_sound()
            else:
                self.sound_player.play_runtime_toggle_off_sound()
        self.host.on_status_changed()
        return True

    # ── persistence / shutdown ─────────────────────────────────────────

    def save_state(self) -> None:
        sel = self.host.selection()
        StateUtils.save_main_app_state(
            # 대상 앱이 꺼져 선택이 비었으면 저장된 대상을 지우지 않는다(None은 건너뜀).
            process=process_name(sel.process) or None,
            profile=sel.profile,
            run_set=sel.run_set or CURRENT_RUN_SET_ID,
            modkey_set=sel.modkey_set,
            main_pos=self.host.window_position(),
        )

    def shutdown(self) -> None:
        self.is_running = False
        self.terminate_event.set()
        safe_call(self.stop_simulation, shutting_down=True)
        safe_call(self.save_state)
        safe_call(self.input.unbind_events)
