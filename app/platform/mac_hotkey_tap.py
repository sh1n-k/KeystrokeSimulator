"""macOS CGEventTap: 시작/중지·단축키 묶음 트리거를 감지하고 가로챈다.

전용 CFRunLoop 스레드에서 돌아 UI 이벤트 루프와 무관하다. 트리거는 키 하나,
수정키 조합("ALT+SHIFT"), 휠(W_UP/W_DN), 마우스 버튼(MB_2~MB_4)이다. 동작별
활성 조건(시작/중지는 대상 앱이나 KeySim, 단축키 묶음은 대상 앱이 앞에 있을 때)이
참일 때만 발동하고, 그때 트리거 입력은 콜백에서 None을 돌려 앞 앱에 전달하지
않는다. 앱이 직접 보낸 입력(`SYNTHETIC_EVENT_MARK`)은 보지 않는다.

탭을 만들려면 손쉬운 사용 권한이 필요하다. start() 뒤 is_active가 False면
호출자가 MacKeyPollListener로 대신한다.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

from loguru import logger

from app.domain.runtime_toggle import (
    MOUSE_BUTTON_2_TRIGGER,
    MOUSE_BUTTON_3_TRIGGER,
    MOUSE_BUTTON_4_TRIGGER,
    RUNTIME_TOGGLE_SCROLL_GESTURE_SECONDS,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
    chord_modifiers,
)
from app.platform.key_injector import SYNTHETIC_EVENT_MARK
from app.platform.keys import KeyUtils

TriggerProvider = Callable[[], str | None]
ActiveProvider = Callable[[], bool]
VoidCallback = Callable[[], None]
InputKind = Literal["key", "button", "wheel"]
Action = Literal["start", "runtime"]

# CGEvent 버튼 번호 → 트리거. 좌(0)·우(1)는 트리거가 될 수 없다.
_BUTTON_TRIGGERS = {
    2: MOUSE_BUTTON_2_TRIGGER,
    3: MOUSE_BUTTON_3_TRIGGER,
    4: MOUSE_BUTTON_4_TRIGGER,
}


class PostsActions(Protocol):
    def post(self, action: Callable[[], object]) -> None: ...


def _quartz() -> Any:
    import importlib

    return importlib.import_module("Quartz")


def trigger_matches(trigger: str, kind: InputKind, value: int) -> bool:
    """누름 입력이 트리거와 맞는지. value: 키 코드, 버튼 번호, 휠 세로 이동량."""
    if trigger in (WHEEL_UP_TRIGGER, WHEEL_DOWN_TRIGGER):
        return (
            kind == "wheel"
            and value != 0
            and (value > 0) == (trigger == WHEEL_UP_TRIGGER)
        )
    if kind == "button":
        return _BUTTON_TRIGGERS.get(value) == trigger
    if kind == "key":
        code = KeyUtils.get_keycode(trigger)
        return code is not None and int(code) == value
    return False


class MacHotkeyTapListener:
    """InputListener-compatible CGEventTap for start/stop and runtime toggle."""

    def __init__(
        self,
        session: PostsActions,
        *,
        start_stop_trigger: TriggerProvider,
        runtime_trigger: TriggerProvider,
        start_stop_active: ActiveProvider,
        runtime_active: ActiveProvider,
        on_start_stop: VoidCallback,
        on_runtime_toggle: VoidCallback,
        debounce_seconds: float = 0.2,
        runtime_debounce_seconds: float = 0.25,
    ) -> None:
        self._session = session
        self._triggers: dict[Action, TriggerProvider] = {
            "start": start_stop_trigger,
            "runtime": runtime_trigger,
        }
        self._callbacks: dict[Action, VoidCallback] = {
            "start": on_start_stop,
            "runtime": on_runtime_toggle,
        }
        self._debounce: dict[Action, float] = {
            "start": max(0.0, float(debounce_seconds)),
            "runtime": max(0.0, float(runtime_debounce_seconds)),
        }
        self._allowed: dict[Action, ActiveProvider] = {
            "start": start_stop_active,
            "runtime": runtime_active,
        }

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._tap: Any = None
        self._run_loop: Any = None
        # Keep callback/source alive for the tap lifetime (PyObjC GC).
        self._callback: Any = None
        self._source: Any = None
        self._active = False

        # 아래 상태는 탭 스레드만 쓴다(start/stop은 스레드 밖에서 초기화).
        self._last_fire: dict[Action, float] = {}
        self._last_wheel: dict[Action, float] = {}
        self._chord_was_down = False
        # 가로챈 조합 수정키(키 코드). 뗌도 같이 가로챈다.
        self._swallowed_chord_keys: set[int] = set()
        # 단일 수정키 트리거 상태와 가로챈 키 코드.
        self._mod_was_down: dict[Action, bool] = {}
        self._swallowed_mod_keys: set[int] = set()
        # 누름을 가로챈 키·버튼. 뗌도 같이 가로챈다.
        self._swallowed: set[tuple[InputKind, int]] = set()

    @property
    def is_active(self) -> bool:
        return self._active

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._reset_state()
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name="mac-hotkey-tap",
            args=(ready,),
            daemon=True,
        )
        self._thread.start()
        # Wait briefly for tap install so callers can choose a fallback.
        ready.wait(timeout=2.0)

    def stop(self) -> None:
        self._stop.set()
        self._active = False
        quartz = None
        try:
            quartz = _quartz()
        except Exception:
            pass
        run_loop = self._run_loop
        tap = self._tap
        if quartz is not None:
            try:
                if tap is not None:
                    quartz.CGEventTapEnable(tap, False)
            except Exception:
                pass
            try:
                if run_loop is not None:
                    quartz.CFRunLoopStop(run_loop)
            except Exception:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        if thread is None or not thread.is_alive():
            self._tap = None
            self._run_loop = None
            self._source = None
            self._callback = None
        self._reset_state()

    def _reset_state(self) -> None:
        self._chord_was_down = False
        self._swallowed_chord_keys.clear()
        self._mod_was_down.clear()
        self._swallowed_mod_keys.clear()
        self._swallowed.clear()

    def _run(self, ready: threading.Event) -> None:
        try:
            quartz = _quartz()
            mask = 0
            for type_ in (
                quartz.kCGEventFlagsChanged,
                quartz.kCGEventKeyDown,
                quartz.kCGEventKeyUp,
                quartz.kCGEventOtherMouseDown,
                quartz.kCGEventOtherMouseUp,
                quartz.kCGEventScrollWheel,
            ):
                mask |= quartz.CGEventMaskBit(type_)

            # Bound method kept on self so the tap does not see a dangling ref.
            def callback(
                proxy: object, type_: int, event: object, refcon: object
            ) -> object:
                return self._handle_event(quartz, proxy, type_, event)

            self._callback = callback
            # HID tap sees hardware earlier; session tap is the usual hotkey point.
            # Prefer session so we co-exist with other tools; still consumes for apps.
            tap = quartz.CGEventTapCreate(
                quartz.kCGSessionEventTap,
                quartz.kCGHeadInsertEventTap,
                quartz.kCGEventTapOptionDefault,
                mask,
                callback,
                None,
            )
            if tap is None:
                logger.warning(
                    "CGEventTapCreate returned None "
                    "(Accessibility permission required to consume hotkeys)"
                )
                self._active = False
                ready.set()
                return

            self._tap = tap
            source = quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            if source is None:
                logger.warning("CFMachPortCreateRunLoopSource failed for hotkey tap")
                self._active = False
                ready.set()
                return
            self._source = source
            run_loop = quartz.CFRunLoopGetCurrent()
            self._run_loop = run_loop
            quartz.CFRunLoopAddSource(run_loop, source, quartz.kCFRunLoopCommonModes)
            quartz.CGEventTapEnable(tap, True)
            self._active = True
            ready.set()
            # Block until stop() calls CFRunLoopStop.
            while not self._stop.is_set():
                # 0.25s timeout so we can exit even if Stop is delayed.
                quartz.CFRunLoopRunInMode(quartz.kCFRunLoopDefaultMode, 0.25, False)
        except Exception:
            logger.exception("mac hotkey tap thread failed")
            self._active = False
            ready.set()
        finally:
            self._active = False
            try:
                quartz = _quartz()
                if self._source is not None and self._run_loop is not None:
                    quartz.CFRunLoopRemoveSource(
                        self._run_loop, self._source, quartz.kCFRunLoopCommonModes
                    )
                if self._source is not None:
                    invalidate_source = getattr(
                        quartz, "CFRunLoopSourceInvalidate", None
                    )
                    if callable(invalidate_source):
                        invalidate_source(self._source)
                if self._tap is not None:
                    invalidate_port = getattr(quartz, "CFMachPortInvalidate", None)
                    if callable(invalidate_port):
                        invalidate_port(self._tap)
            except Exception:
                pass

    def _handle_event(
        self, quartz: Any, proxy: object, type_: int, event: object
    ) -> object:
        # Re-enable if macOS disabled the tap (timeout / user input storm).
        if type_ in (
            quartz.kCGEventTapDisabledByTimeout,
            quartz.kCGEventTapDisabledByUserInput,
        ):
            tap = self._tap
            if tap is not None:
                try:
                    quartz.CGEventTapEnable(tap, True)
                except Exception:
                    logger.exception("failed to re-enable hotkey tap")
            return event

        try:
            return self._process_event(quartz, type_, event)
        except Exception:
            logger.exception("mac hotkey tap handle failed")
            return event

    def _process_event(self, quartz: Any, type_: int, event: object) -> object:
        field = quartz.CGEventGetIntegerValueField
        if int(field(event, quartz.kCGEventSourceUserData)) == SYNTHETIC_EVENT_MARK:
            return event
        now = time.monotonic()
        triggers: dict[Action, str | None] = {
            action: self._trigger(action) for action in self._triggers
        }

        if type_ == quartz.kCGEventFlagsChanged:
            keycode = int(field(event, quartz.kCGKeyboardEventKeycode))
            if self._chord_swallows(now, triggers["start"], keycode):
                return None
            if self._single_modifier_swallows(now, triggers, keycode):
                return None
            return event

        if type_ in (quartz.kCGEventKeyDown, quartz.kCGEventKeyUp):
            kind: InputKind = "key"
            value = int(field(event, quartz.kCGKeyboardEventKeycode))
            pressed = type_ == quartz.kCGEventKeyDown
        elif type_ in (quartz.kCGEventOtherMouseDown, quartz.kCGEventOtherMouseUp):
            kind = "button"
            value = int(field(event, quartz.kCGMouseEventButtonNumber))
            pressed = type_ == quartz.kCGEventOtherMouseDown
        elif type_ == quartz.kCGEventScrollWheel:
            kind = "wheel"
            value = int(field(event, quartz.kCGScrollWheelEventDeltaAxis1))
            pressed = True
        else:
            return event

        if not pressed:
            if (kind, value) in self._swallowed:
                self._swallowed.discard((kind, value))
                return None
            return event

        repeat = kind == "key" and bool(field(event, quartz.kCGKeyboardEventAutorepeat))
        for action, trigger in triggers.items():
            if not trigger or not trigger_matches(trigger, kind, value):
                continue
            if not self._allowed[action]():
                continue
            if kind == "wheel":
                # 한 번 굴림(관성 포함)에 한 번만: 마지막 휠 입력 뒤 쉬었을 때만 발동.
                last = self._last_wheel.get(action)
                self._last_wheel[action] = now
                if last is None or now - last > RUNTIME_TOGGLE_SCROLL_GESTURE_SECONDS:
                    self._fire(action, now)
            else:
                self._swallowed.add((kind, value))
                if not repeat:
                    self._fire(action, now)
            return None
        return event

    def _chord_swallows(self, now: float, trigger: str | None, keycode: int) -> bool:
        chord = chord_modifiers(trigger)
        if not chord:
            return False
        down = KeyUtils.mac_modifiers_down()
        chord_down = down == chord
        fired = chord_down and not self._chord_was_down and self._allowed["start"]()
        if fired:
            self._fire("start", now)
        self._chord_was_down = chord_down
        names = {
            code: m for m in chord for code in KeyUtils.MAC_MODIFIER_KEYCODES[m.lower()]
        }
        if keycode not in names:
            return False
        if not down & chord:
            # 조합 수정키를 모두 떼면 가로챔을 끝낸다. 좌우 같은 수정키를 섞어 누르거나
            # 뗌을 놓쳐도 가로챔이 남지 않게 한다.
            swallowed = keycode in self._swallowed_chord_keys
            self._swallowed_chord_keys.clear()
            return swallowed
        if names[keycode] in down:
            # 발동한 누름과 조합이 이어지는 동안의 누름만 가로챈다.
            if fired or self._swallowed_chord_keys:
                self._swallowed_chord_keys.add(keycode)
                return True
            return False
        # 뗌은 누름을 가로챈 키만 가로채, 앞 앱이 누름·뗌 짝을 맞춰 보게 한다.
        if keycode in self._swallowed_chord_keys:
            self._swallowed_chord_keys.discard(keycode)
            return True
        return False

    def _single_modifier_swallows(
        self, now: float, triggers: dict[Action, str | None], keycode: int
    ) -> bool:
        """단일 수정키 트리거(예: runtime toggle의 Shift/Control/Option/Command)."""
        canonical_map = {
            "option": "ALT",
            "alt": "ALT",
            "control": "CTRL",
            "ctrl": "CTRL",
            "command": "CMD",
            "cmd": "CMD",
            "shift": "SHIFT",
        }
        down = KeyUtils.mac_modifiers_down()
        swallowed = False
        for action, trigger in triggers.items():
            if not trigger:
                self._mod_was_down[action] = False
                continue
            codes = KeyUtils.MAC_MODIFIER_KEYCODES.get(trigger.lower())
            if not codes:
                self._mod_was_down[action] = False
                continue
            canonical = canonical_map.get(trigger.lower(), "")
            is_down = canonical in down
            was_down = self._mod_was_down.get(action, False)
            self._mod_was_down[action] = is_down
            if not is_down:
                # 해당 수정키의 좌/우 키가 모두 올라오면 잔류 가로챔 상태를 비운다.
                if keycode in self._swallowed_mod_keys:
                    swallowed = True
                for code in codes:
                    self._swallowed_mod_keys.discard(code)
                continue
            if keycode not in codes:
                continue
            if not was_down and self._allowed[action]():
                self._swallowed_mod_keys.add(keycode)
                self._fire(action, now)
                swallowed = True
            elif any(code in self._swallowed_mod_keys for code in codes):
                self._swallowed_mod_keys.add(keycode)
                swallowed = True
        return swallowed

    def _trigger(self, action: Action) -> str | None:
        try:
            return self._triggers[action]()
        except Exception:
            logger.exception(f"mac {action} trigger lookup failed")
            return None

    def _fire(self, action: Action, now: float) -> None:
        last = self._last_fire.get(action)
        if last is not None and now - last < self._debounce[action]:
            return
        self._last_fire[action] = now
        # 예외는 InputRouter가 잡아 기록한다.
        self._session.post(self._callbacks[action])
