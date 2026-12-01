"""실행 창 전역 입력 처리. UI 툴킷과 무관하다.

OS 키보드·마우스 listener 연결, 시작/중지·단축키 묶음 트리거 판정, macOS
CGEventTap과 폴링 폴백을 맡는다. `RunController`가 `input`으로 하나 갖고,
실행 상태 조회와 토글은 `RunInputOwner`로만 한다.
"""

from __future__ import annotations

import platform
import time
from typing import Protocol, cast

from loguru import logger

from app.domain.models import UserSettings
from app.domain.runtime_toggle import (
    MOUSE_BUTTON_3_TRIGGER,
    MOUSE_BUTTON_4_TRIGGER,
    RUNTIME_TOGGLE_DEBOUNCE_SECONDS,
    RUNTIME_TOGGLE_SCROLL_GESTURE_SECONDS,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
    is_keyboard_runtime_toggle_trigger,
    is_mouse_button_runtime_toggle_trigger,
    is_wheel_runtime_toggle_trigger,
    normalize_runtime_toggle_listener_key,
    normalize_runtime_toggle_trigger,
)
from app.platform.global_input import (
    ALT_KEYS,
    SHIFT_KEYS,
    keyboard_listener,
    mouse_listener,
)
from app.platform.input_router import InputListener, InputRouter
from app.platform.mac_hotkey_tap import MacHotkeyTapListener
from app.platform.mac_key_poll import MacKeyPollListener
from app.platform.system import ProcessUtils

# macOS Option+Shift: prefer CGEventTap (consume + CFRunLoop); poll is fallback.
MAC_POLL_INTERVAL_MS = 10
MAC_ALT_SHIFT_DEBOUNCE_SECONDS = 0.2
# Poll-only hold filter (tap fires on chord rising edge, no hold delay).
MAC_ALT_SHIFT_HOLD_SECONDS = 0.015


class RunInputOwner(Protocol):
    """입력 처리가 실행 쪽에서 읽고 부르는 것. `RunController`가 구현한다."""

    @property
    def settings(self) -> UserSettings: ...
    @property
    def is_running(self) -> bool: ...
    @property
    def runtime_toggle_enabled(self) -> bool: ...
    @property
    def runtime_toggle_key(self) -> str | None: ...
    def start_stop_key(self) -> str: ...
    def target_process_is_active(self) -> bool: ...
    def toggle_start_stop(self) -> None: ...
    def toggle_runtime_event_group(self) -> bool: ...


class RunInputController:
    def __init__(self, router: InputRouter, owner: RunInputOwner) -> None:
        self.router = router
        self._owner = owner
        self.keyboard_listener: InputListener | None = None
        self.start_stop_mouse_listener: InputListener | None = None
        self.runtime_toggle_mouse_listener: InputListener | None = None
        self.alt_pressed = False
        self.shift_pressed = False
        self.last_alt_shift_toggle_time = 0.0
        self.ctrl_check_active = False
        self._mac_hotkey_tap_listener: MacHotkeyTapListener | None = None
        self._mac_key_poll_listener: MacKeyPollListener | None = None
        self.latest_scroll_time: float | None = None
        self.last_runtime_toggle_time = 0.0
        self.latest_runtime_scroll_time: float | None = None
        # 실행 중 대상 pid. macOS tap/poll 스레드가 UI를 읽지 않도록 시작 때 잡는다.
        self.run_pid: int | None = None

    # ── global input listeners ─────────────────────────────────────────

    def setup_event_handlers(self) -> None:
        self.unbind_events()
        self.router.start()

        runtime_toggle_trigger = normalize_runtime_toggle_trigger(
            self._owner.runtime_toggle_key
        )
        use_mac_hotkeys = platform.system() == "Darwin" and (
            self._owner.settings.toggle_start_stop_mac
            or (
                self._owner.runtime_toggle_enabled
                and is_keyboard_runtime_toggle_trigger(runtime_toggle_trigger)
            )
        )
        if use_mac_hotkeys:
            self._start_mac_hotkeys()

        key = self._owner.start_stop_key()
        if key.startswith("W_"):
            self.start_stop_mouse_listener = cast(
                InputListener,
                mouse_listener(
                    on_scroll=lambda x, y, dx, dy: self.router.post(
                        lambda: self.on_mouse_scroll(x, y, dx, dy)
                    )
                ),
            )
            self.router.add(self.start_stop_mouse_listener)

        self.start_runtime_toggle_mouse_listener()

        should_listen_keyboard = (
            (
                self._owner.runtime_toggle_enabled
                and is_keyboard_runtime_toggle_trigger(runtime_toggle_trigger)
            )
            or (
                platform.system() == "Windows"
                and self._owner.settings.use_alt_shift_hotkey
            )
            or (key != "DISABLED" and not key.startswith("W_"))
        )
        if should_listen_keyboard and not use_mac_hotkeys:
            self.keyboard_listener = cast(
                InputListener,
                keyboard_listener(
                    on_press=lambda key: self.router.post(
                        lambda: self.on_key_press(key)
                    ),
                    on_release=lambda key: self.router.post(
                        lambda: self.on_key_release(key)
                    ),
                ),
            )
            self.router.add(self.keyboard_listener)

    def start_runtime_toggle_mouse_listener(self) -> None:
        """휠·마우스 버튼 단축키 묶음 트리거를 듣는다. 키보드 트리거는 다른 리스너가 맡는다."""
        self.stop_runtime_toggle_mouse_listener()
        trigger = normalize_runtime_toggle_trigger(self._owner.runtime_toggle_key)
        if not self._owner.runtime_toggle_enabled or not (
            is_wheel_runtime_toggle_trigger(trigger)
            or is_mouse_button_runtime_toggle_trigger(trigger)
        ):
            return
        self.runtime_toggle_mouse_listener = cast(
            InputListener,
            mouse_listener(
                on_scroll=lambda x, y, dx, dy: self.router.post(
                    lambda: self.on_runtime_toggle_mouse_scroll(x, y, dx, dy)
                ),
                on_click=lambda x, y, button, pressed: self.router.post(
                    lambda: self.on_runtime_toggle_mouse_click(x, y, button, pressed)
                ),
            ),
        )
        self.router.add(self.runtime_toggle_mouse_listener)

    def stop_runtime_toggle_mouse_listener(self) -> None:
        listener = self.runtime_toggle_mouse_listener
        self.runtime_toggle_mouse_listener = None
        if listener is not None:
            self.router.remove(listener)

    def unbind_events(self) -> None:
        self.router.stop()
        self.keyboard_listener = None
        self.start_stop_mouse_listener = None
        self.runtime_toggle_mouse_listener = None

        self.ctrl_check_active = False
        self._mac_hotkey_tap_listener = None
        self._mac_key_poll_listener = None

    def on_key_press(self, key: object) -> None:
        now = time.time()
        if key in ALT_KEYS:
            self.alt_pressed = True
        if key in SHIFT_KEYS:
            self.shift_pressed = True
        if (
            platform.system() == "Windows"
            and self._owner.settings.use_alt_shift_hotkey
            and now - self.last_alt_shift_toggle_time >= 0.2
            and self.alt_pressed
            and self.shift_pressed
        ):
            self.last_alt_shift_toggle_time = now
            self._owner.toggle_start_stop()
            return

        key_str = normalize_runtime_toggle_listener_key(key)
        if self.should_toggle_runtime_group(key_str, now):
            self.last_runtime_toggle_time = now
            self._owner.toggle_runtime_event_group()
            return

        if self.should_toggle_start_stop(key_str):
            self._owner.toggle_start_stop()

    def on_key_release(self, key: object) -> None:
        if key in ALT_KEYS:
            self.alt_pressed = False
        if key in SHIFT_KEYS:
            self.shift_pressed = False

    def should_toggle_start_stop(self, key_str: str) -> bool:
        return (
            bool(key_str)
            and not (
                platform.system() == "Windows"
                and self._owner.settings.use_alt_shift_hotkey
            )
            and self._owner.start_stop_key() not in {"DISABLED", "W_UP", "W_DN"}
            and key_str == self._owner.start_stop_key().upper()
        )

    def should_toggle_runtime_group(self, key_str: str, current_time: float) -> bool:
        runtime_trigger = normalize_runtime_toggle_trigger(
            self._owner.runtime_toggle_key
        )
        return (
            self._owner.runtime_toggle_enabled
            and self._owner.is_running
            and bool(runtime_trigger)
            and is_keyboard_runtime_toggle_trigger(runtime_trigger)
            and key_str == runtime_trigger.upper()
            and current_time - self.last_runtime_toggle_time
            >= RUNTIME_TOGGLE_DEBOUNCE_SECONDS
            and self._owner.target_process_is_active()
        )

    def _start_mac_hotkeys(self) -> None:
        """Arm macOS Option+Shift / runtime key via CGEventTap; poll fallback."""
        self.ctrl_check_active = True
        self.router.begin_responsiveness()
        tap = MacHotkeyTapListener(
            self.router,
            debounce_seconds=MAC_ALT_SHIFT_DEBOUNCE_SECONDS,
            runtime_debounce_seconds=RUNTIME_TOGGLE_DEBOUNCE_SECONDS,
            start_stop_enabled=self._mac_start_stop_enabled_for_poll,
            runtime_toggle_enabled=self._mac_runtime_toggle_enabled_for_poll,
            runtime_key_provider=self._mac_runtime_key_for_poll,
            on_start_stop=self.on_mac_start_stop_chord,
            on_runtime_toggle=self.on_mac_runtime_toggle_chord,
        )
        tap.start()
        if tap.is_active:
            self._mac_hotkey_tap_listener = tap
            self.router.add(tap, started=True)
            logger.info("macOS hotkeys: CGEventTap active (events consumed)")
            return
        # No Accessibility / tap install failure: observe-only poll (no consume).
        try:
            tap.stop()
        except Exception:
            pass
        logger.warning(
            "macOS hotkeys: CGEventTap unavailable; falling back to key-state poll "
            "(Option+Shift will still reach the focused app)"
        )
        self._start_mac_key_polling()

    def _start_mac_key_polling(self) -> None:
        """Fallback: detect Option+Shift on a bg thread without consuming events."""
        self.ctrl_check_active = True
        listener = MacKeyPollListener(
            self.router,
            interval_ms=MAC_POLL_INTERVAL_MS,
            hold_seconds=MAC_ALT_SHIFT_HOLD_SECONDS,
            debounce_seconds=MAC_ALT_SHIFT_DEBOUNCE_SECONDS,
            runtime_debounce_seconds=RUNTIME_TOGGLE_DEBOUNCE_SECONDS,
            start_stop_enabled=self._mac_start_stop_enabled_for_poll,
            runtime_toggle_enabled=self._mac_runtime_toggle_enabled_for_poll,
            runtime_key_provider=self._mac_runtime_key_for_poll,
            on_start_stop=self.on_mac_start_stop_chord,
            on_runtime_toggle=self.on_mac_runtime_toggle_chord,
        )
        self._mac_key_poll_listener = listener
        self.router.add(listener)

    def _mac_start_stop_enabled_for_poll(self) -> bool:
        return bool(self._owner.settings.toggle_start_stop_mac)

    def _mac_runtime_toggle_enabled_for_poll(self) -> bool:
        """tap/poll 스레드에서 불린다. host(UI)를 읽지 않는다."""
        if not self._owner.runtime_toggle_enabled or not self._owner.is_running:
            return False
        if not ProcessUtils.is_process_active(self.run_pid):
            return False
        return is_keyboard_runtime_toggle_trigger(self._owner.runtime_toggle_key)

    def _mac_runtime_key_for_poll(self) -> str | None:
        if not self._owner.runtime_toggle_enabled:
            return None
        trigger = normalize_runtime_toggle_trigger(self._owner.runtime_toggle_key)
        if not is_keyboard_runtime_toggle_trigger(trigger):
            return None
        return trigger

    def on_mac_start_stop_chord(self) -> None:
        """Main-thread: Option+Shift chord accepted by bg poller."""
        if not self.ctrl_check_active:
            return
        self.last_alt_shift_toggle_time = time.time()
        self._owner.toggle_start_stop()

    def on_mac_runtime_toggle_chord(self) -> None:
        """Main-thread: runtime toggle key accepted by bg poller."""
        if not self.ctrl_check_active:
            return
        self.last_runtime_toggle_time = time.time()
        self._owner.toggle_runtime_event_group()

    def on_mouse_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        if not self._owner.target_process_is_active():
            return

        curr_time = time.time()
        if self.latest_scroll_time and curr_time - self.latest_scroll_time <= 0.75:
            return

        key = self._owner.start_stop_key()
        if (key == "W_UP" and dy > 0) or (key == "W_DN" and dy < 0):
            self._owner.toggle_start_stop()
        self.latest_scroll_time = curr_time

    def _runtime_toggle_trigger_ready(self, current_time: float) -> bool:
        return (
            self._owner.runtime_toggle_enabled
            and self._owner.is_running
            and bool(normalize_runtime_toggle_trigger(self._owner.runtime_toggle_key))
            and current_time - self.last_runtime_toggle_time
            >= RUNTIME_TOGGLE_DEBOUNCE_SECONDS
            and self._owner.target_process_is_active()
        )

    def on_runtime_toggle_mouse_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        trigger = normalize_runtime_toggle_trigger(self._owner.runtime_toggle_key)
        curr_time = time.time()
        if not self._runtime_toggle_trigger_ready(curr_time):
            return
        if (
            self.latest_runtime_scroll_time
            and curr_time - self.latest_runtime_scroll_time
            <= RUNTIME_TOGGLE_SCROLL_GESTURE_SECONDS
        ):
            return
        if (trigger == WHEEL_UP_TRIGGER and dy > 0) or (
            trigger == WHEEL_DOWN_TRIGGER and dy < 0
        ):
            self.latest_runtime_scroll_time = curr_time
            self.last_runtime_toggle_time = curr_time
            self._owner.toggle_runtime_event_group()

    def on_runtime_toggle_mouse_click(
        self, x: int, y: int, button: object, pressed: bool
    ) -> None:
        if not pressed:
            return

        trigger = normalize_runtime_toggle_trigger(self._owner.runtime_toggle_key)
        curr_time = time.time()
        if not self._runtime_toggle_trigger_ready(curr_time):
            return

        button_name = str(getattr(button, "name", button) or "").lower()
        if button_name in {"button.x1", "x1"}:
            button_trigger = MOUSE_BUTTON_3_TRIGGER
        elif button_name in {"button.x2", "x2"}:
            button_trigger = MOUSE_BUTTON_4_TRIGGER
        else:
            button_trigger = None

        if button_trigger == trigger:
            self.last_runtime_toggle_time = curr_time
            self._owner.toggle_runtime_event_group()
