"""macOS 시작/중지·단축키 묶음 트리거 폴링(CGEventTap을 못 만들 때 대신 쓴다).

전용 스레드에서 키 상태를 읽어 판정하고(UI 타이머·pynput 아님), 드문 발동만
InputRouter로 넘겨 UI 큐가 초당 수십 샘플로 차지 않게 한다. 입력을 가로채지
못하고, 키 상태로 읽을 수 없는 마우스 트리거는 감지하지 않는다.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Literal, Protocol

from loguru import logger

from app.domain.runtime_toggle import chord_modifiers
from app.platform.keys import KeyUtils

TriggerProvider = Callable[[], str | None]
ActiveProvider = Callable[[], bool]
VoidCallback = Callable[[], None]
Action = Literal["start", "runtime"]


class PostsActions(Protocol):
    def post(self, action: Callable[[], object]) -> None: ...


def trigger_pressed(trigger: str | None) -> bool:
    """트리거가 지금 눌려 있는지. 수정키 조합은 정확히 그 수정키들만 눌렸을 때."""
    if not trigger:
        return False
    if chord := chord_modifiers(trigger):
        return KeyUtils.mac_modifiers_down() == chord
    # 마우스 트리거는 키 코드가 없어 False다.
    return KeyUtils.key_pressed(trigger)


class MacKeyPollListener:
    """InputListener-compatible background poller (start/stop)."""

    def __init__(
        self,
        session: PostsActions,
        *,
        start_stop_trigger: TriggerProvider,
        runtime_trigger: TriggerProvider,
        target_active: ActiveProvider,
        on_start_stop: VoidCallback,
        on_runtime_toggle: VoidCallback,
        interval_ms: int = 15,
        hold_seconds: float = 0.03,
        debounce_seconds: float = 0.2,
        runtime_debounce_seconds: float = 0.25,
    ) -> None:
        self._session = session
        self._interval_s = max(0.005, float(interval_ms) / 1000.0)
        self._triggers: dict[Action, TriggerProvider] = {
            "start": start_stop_trigger,
            "runtime": runtime_trigger,
        }
        self._callbacks: dict[Action, VoidCallback] = {
            "start": on_start_stop,
            "runtime": on_runtime_toggle,
        }
        # 시작/중지만 짧게 누르고 있어야 발동한다(조합을 누르는 도중 오발동 방지).
        self._hold: dict[Action, float] = {
            "start": max(0.0, float(hold_seconds)),
            "runtime": 0.0,
        }
        self._debounce: dict[Action, float] = {
            "start": max(0.0, float(debounce_seconds)),
            "runtime": max(0.0, float(runtime_debounce_seconds)),
        }
        self._target_active = target_active

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # 아래 상태는 폴링 스레드만 쓴다.
        self._down_since: dict[Action, float] = {}
        self._latched: set[Action] = set()
        self._last_fire: dict[Action, float] = {}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._reset_state()
        self._thread = threading.Thread(
            target=self._run,
            name="mac-key-poll",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._reset_state()

    def _reset_state(self) -> None:
        self._down_since.clear()
        self._latched.clear()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("mac key poll tick failed")
            if self._stop.wait(self._interval_s):
                break

    def _tick(self) -> None:
        now = time.monotonic()
        for action, provider in self._triggers.items():
            try:
                trigger = provider()
            except Exception:
                logger.exception(f"mac {action} trigger lookup failed")
                trigger = None
            self._update(action, now, trigger_pressed(trigger))

    def _update(self, action: Action, now: float, down: bool) -> None:
        # 떼면 바로 다시 발동할 수 있다. 누르고 있는 동안은 한 번만.
        if not down:
            self._down_since.pop(action, None)
            self._latched.discard(action)
            return
        if action in self._latched:
            return
        since = self._down_since.setdefault(action, now)
        if now - since < self._hold[action]:
            return
        last = self._last_fire.get(action)
        if last is not None and now - last < self._debounce[action]:
            return
        self._latched.add(action)
        if not self._target_active():
            return
        self._last_fire[action] = now
        callback = self._callbacks[action]

        def run() -> None:
            try:
                callback()
            except Exception:
                logger.exception(f"mac {action} callback failed")

        self._session.post(run)
