"""실행 창 준비 상태와 단축키 안내 문구. UI 툴킷과 무관하다.

고른 대상·실행·수정키 세트로 시작 가능 여부와 상태 배지·설명을 계산하고,
시작/중지 단축키 안내를 만든다. `RunController`가 상속한다.
"""

from __future__ import annotations

import platform
import sys
from typing import TYPE_CHECKING

from app.domain.run_composition import ComposedRunSession
from app.domain.runtime_toggle import (
    display_mac_start_stop_trigger,
    display_runtime_toggle_trigger,
)
from app.platform.system import PermissionUtils
from app.presenters.run_state import RunState
from app.presenters.run_support import (
    Readiness,
    events_with_processor_inputs,
    runnable_events,
)
from app.storage.modkey_sets_storage import DEFAULT_MODKEY_SET_NAME
from app.storage.run_sets_storage import is_current_run_set
from app.utils.i18n import txt


class RunReadinessMixin(RunState):
    if TYPE_CHECKING:
        def run_profile_names(self) -> list[str]: ...
        def run_target_label(self, profile_names: list[str] | None = None) -> str: ...
        def compose_selected_run(
            self,
            *,
            migrate: bool,
            copy_images: bool = True,
            names: list[str] | None = None,
        ) -> tuple[ComposedRunSession | None, list[str]]: ...

    # ── readiness / status text ────────────────────────────────────────

    def readiness(self) -> Readiness:
        if self.is_running:
            detail = txt(
                "Stop to change the target, run or modifier keys. Workspace edits apply from the next start.",
                "대상·실행·수정키를 바꾸려면 중지하세요. 작업 공간 편집은 다음 시작부터 반영됩니다.",
            )
            summary = self.run_target_label()
            if self.runtime_toggle_enabled and self.runtime_toggle_key:
                summary = txt(
                    "{target} · hotkey set {trigger} ({state})",
                    "{target} · 단축키 묶음 {trigger} ({state})",
                    target=summary,
                    trigger=display_runtime_toggle_trigger(self.runtime_toggle_key),
                    state=txt("ON", "켜짐")
                    if self.runtime_toggle_active
                    else txt("OFF", "꺼짐"),
                )
            return {
                "can_start": True,
                "badge_text": txt("Dry-Run", "드라이런")
                if self.dry_run
                else txt("Running", "실행 중"),
                "title": txt(
                    "Simulation is active for the selected target.",
                    "선택한 대상에 대해 시뮬레이션이 실행 중입니다.",
                ),
                "summary": summary,
                "detail": detail,
                "tone": "ready",
            }

        process = self.host.selection().process
        if not process or "(" not in process:
            return {
                "can_start": False,
                "badge_text": txt("Select Process", "프로세스 선택"),
                "title": txt(
                    "Choose the target app before starting.",
                    "시작하기 전에 대상 앱을 선택하세요.",
                ),
                "detail": txt(
                    "Pick the process you want to watch in the Target list.",
                    "감시할 대상을 대상 목록에서 고르세요.",
                ),
                "tone": "warn",
                "action": "process",
            }

        run_names = self.run_profile_names()
        set_id = (self.host.selection().run_set or "").strip()
        if not run_names and set_id and not is_current_run_set(set_id):
            return {
                "can_start": False,
                "badge_text": txt("Empty Run Set", "빈 실행 세트"),
                "title": txt(
                    "This run set has no existing profiles.",
                    "이 실행 세트에 남아 있는 프로필이 없습니다.",
                ),
                "detail": txt(
                    "Check profiles for this set in the workspace.",
                    "작업 공간에서 이 세트에 넣을 프로필을 체크하세요.",
                ),
                "tone": "warn",
                "action": "workspace",
            }
        if not run_names:
            return {
                "can_start": False,
                "badge_text": txt("Select Profile", "프로필 선택"),
                "title": txt(
                    "Select one or more profiles to run.",
                    "실행할 프로필을 하나 이상 선택하세요.",
                ),
                "detail": txt(
                    "Choose a profile or a run set in the Run list.",
                    "실행 목록에서 프로필이나 실행 세트를 고르세요.",
                ),
                "tone": "warn",
                "action": "workspace",
            }

        session, compose_errors = self.compose_selected_run(
            migrate=False, copy_images=False, names=run_names
        )
        if compose_errors:
            first = compose_errors[0]
            badge = txt("Profile Error", "프로필 오류")
            title = txt(
                "The run set could not be prepared.",
                "실행 세트를 준비하지 못했습니다.",
            )
            # 불러오기 오류가 앞에 오면 그 오류를 그대로 보인다(종류 없음).
            kind = (
                session.error_kind
                if session is not None and session.errors and session.errors[0] == first
                else None
            )
            if kind == "duplicate_events":
                badge = txt("Duplicate Events", "중복 이벤트")
                title = txt(
                    "Duplicate event names were found in a run profile.",
                    "실행 프로필에서 중복 이벤트 이름이 발견되었습니다.",
                )
            elif kind == "runtime_toggle":
                badge = txt("Hotkey Conflict", "단축키 충돌")
                title = txt(
                    "On/off hotkey settings need attention.",
                    "켜고 끄는 단축키 설정을 확인해야 합니다.",
                )
            return {
                "can_start": False,
                "badge_text": badge,
                "title": title,
                "detail": first,
                "tone": "error",
                "action": "workspace",
            }

        assert session is not None
        events = list(session.events)
        runnable = runnable_events(events)
        enabled_count = sum(1 for evt in events if evt.use_event)
        runnable_count = len(runnable)

        if not events:
            return {
                "can_start": False,
                "badge_text": txt("Add Events", "이벤트 추가"),
                "title": txt("Nothing to run yet.", "실행할 이벤트가 아직 없습니다."),
                "detail": txt(
                    "Add at least one event in the workspace or with Quick events.",
                    "작업 공간이나 빠른 이벤트에서 이벤트를 하나 이상 추가하세요.",
                ),
                "tone": "warn",
                "action": "workspace",
            }

        if enabled_count == 0:
            return {
                "can_start": False,
                "badge_text": txt("Enable Event", "이벤트 활성화"),
                "title": txt("Every event is turned off.", "모든 이벤트가 꺼져 있습니다."),
                "detail": txt(
                    "Turn on at least one event in the workspace before starting.",
                    "시작하기 전에 작업 공간에서 이벤트를 하나 이상 켜세요.",
                ),
                "tone": "warn",
                "action": "workspace",
            }

        if runnable_count == 0:
            return {
                "can_start": False,
                "badge_text": txt("Check Events", "이벤트 확인"),
                "title": txt(
                    "Actions in use have no input key.",
                    "사용 중인 동작에 키가 없습니다.",
                ),
                "detail": txt(
                    "Open the workspace and set a key for actions marked 'no key'.",
                    "작업 공간에서 '키 없음' 동작에 키를 지정하세요.",
                ),
                "tone": "warn",
                "action": "workspace",
            }

        missing_permissions = PermissionUtils.missing_macos_permissions()
        if missing_permissions:
            missing_labels: list[str] = []
            if "screen" in missing_permissions:
                missing_labels.append(txt("Screen Recording", "화면 기록"))
            if "accessibility" in missing_permissions:
                missing_labels.append(txt("Accessibility", "손쉬운 사용"))
            return {
                "can_start": False,
                "badge_text": txt("Permissions", "권한 필요"),
                "summary": ", ".join(missing_labels),
                "title": txt(
                    "macOS permissions are blocking capture or key control.",
                    "macOS 권한 부족으로 캡처 또는 키 제어가 차단되고 있습니다.",
                ),
                "detail": txt(
                    "Grant {missing} to this executable, then restart the app.\nExecutable: {path}",
                    "이 실행 파일에 {missing} 권한을 부여한 뒤 앱을 다시 실행하세요.\n실행 파일: {path}",
                    missing=", ".join(missing_labels),
                    path=sys.executable,
                ),
                "tone": "error",
                "missing_permissions": missing_permissions,
                "action": "permissions",
            }

        if not events_with_processor_inputs(runnable):
            return {
                "can_start": False,
                "badge_text": txt("Check Events", "이벤트 확인"),
                "title": txt(
                    "Enabled events need captured coordinates and reference data.",
                    "활성 이벤트에는 캡처 좌표와 기준 데이터가 필요합니다.",
                ),
                "detail": txt(
                    "Open the workspace and capture a screen for events missing one.",
                    "작업 공간에서 화면이 빠진 이벤트를 다시 캡처하세요.",
                ),
                "tone": "warn",
                "action": "workspace",
            }

        target_label = self.run_target_label(list(session.profile_names))
        modkey_set_name = self.host.selection().modkey_set or DEFAULT_MODKEY_SET_NAME
        rules = sum(1 for evt in runnable if evt.execute_action)
        signals = len(runnable) - rules
        return {
            "can_start": True,
            "badge_text": txt("Ready", "준비됨"),
            "title": txt(
                "Everything is ready to start monitoring.",
                "모니터링을 시작할 준비가 끝났습니다.",
            ),
            "summary": txt(
                "actions {rules} · states {signals}",
                "동작 {rules} · 상태 {signals}",
                rules=rules,
                signals=signals,
            ),
            "detail": txt(
                "Run {target} · Modifier keys {modkey_set} · {count} event(s).",
                "실행 {target} · 수정키 {modkey_set} · 이벤트 {count}개.",
                target=target_label,
                modkey_set=modkey_set_name,
                count=runnable_count,
            ),
            "tone": "ready",
        }

    def start_stop_key(self) -> str:
        """Windows 리스너가 보는 시작/중지 키. macOS 트리거는
        `mac_start_stop_trigger`를 CGEventTap이 따로 보므로 여기서는 쓰지 않는다."""
        if platform.system() == "Darwin":
            return "DISABLED"
        return str(self.settings.start_stop_key or "DISABLED")

    def hotkey_hint_text(self) -> str:
        key = self.start_stop_key()
        if platform.system() == "Darwin" and self.settings.toggle_start_stop_mac:
            trigger = display_mac_start_stop_trigger(
                self.settings.mac_start_stop_trigger
            )
        elif platform.system() == "Windows" and self.settings.use_alt_shift_hotkey:
            trigger = txt("Alt + Shift", "Alt + Shift")
        elif key == "DISABLED":
            return txt(
                "Start/stop hotkey is disabled. Use the Start button.",
                "시작/중지 단축키가 꺼져 있습니다. 시작 버튼을 사용하세요.",
            )
        elif key == "W_UP":
            trigger = txt("Mouse wheel up", "마우스 휠 위")
        elif key == "W_DN":
            trigger = txt("Mouse wheel down", "마우스 휠 아래")
        else:
            trigger = key

        hint = txt(
            "Start or stop with {trigger}.",
            "{trigger}(으)로 시작 또는 중지할 수 있습니다.",
            trigger=trigger,
        )
        if self.runtime_toggle_enabled and self.runtime_toggle_key:
            toggle_state = (
                txt("ON", "켜짐") if self.runtime_toggle_active else txt("OFF", "꺼짐")
            )
            hint = txt(
                "{base}\nHotkey set: {trigger} ({state})",
                "{base}\n단축키 묶음: {trigger} ({state})",
                base=hint,
                trigger=display_runtime_toggle_trigger(self.runtime_toggle_key),
                state=toggle_state,
            )
        return hint

    def hotkey_short(self) -> str:
        """시작 버튼에 붙이는 짧은 단축키 표시. 꺼져 있으면 빈 문자열."""
        settings = self.settings
        if platform.system() == "Darwin" and settings.toggle_start_stop_mac:
            return display_mac_start_stop_trigger(settings.mac_start_stop_trigger)
        if platform.system() == "Windows" and settings.use_alt_shift_hotkey:
            return "Alt+Shift"
        key = self.start_stop_key()
        if key == "DISABLED":
            return ""
        wheel = {"W_UP": txt("wheel ↑", "휠 ↑"), "W_DN": txt("wheel ↓", "휠 ↓")}
        return wheel.get(key, key)

    def run_dock_text(self, running: bool) -> str:
        """상태 줄과 겹치지 않게, 실행 중 멈추는 방법만 알린다."""
        if running and self.dry_run:
            return txt(
                "Dry-run active: no keys are sent. Press the hotkey or Stop to halt.",
                "드라이런 중: 키를 누르지 않습니다. 단축키나 중지로 멈춥니다.",
            )
        if running:
            return txt(
                "Press the hotkey or Stop to halt.",
                "단축키나 중지로 멈춥니다.",
            )
        return ""
