"""실행 창 공통 상태. UI 툴킷과 무관하다.

`RunController`와 그 mixin(`RunReadinessMixin`, `RunInputMixin`)이 함께 쓰는
속성을 한곳에서 초기화한다.
"""

from __future__ import annotations

import threading
from pathlib import Path

from app.domain.models import UserSettings
from app.engine.processor import KeystrokeProcessor
from app.platform.input_router import InputListener, InputRouter
from app.platform.mac_hotkey_tap import MacHotkeyTapListener
from app.platform.mac_key_poll import MacKeyPollListener
from app.presenters.run_support import RunHost
from app.storage.settings_storage import USER_SETTINGS_PATH
from app.utils.sounds import SoundPlayer


class RunState:
    def __init__(
        self,
        host: RunHost,
        *,
        router: InputRouter,
        sound_player: SoundPlayer,
        profiles_dir: Path,
        modkey_sets_path: Path,
        run_sets_path: Path,
        settings_path: Path = USER_SETTINGS_PATH,
    ) -> None:
        self.host = host
        self.router = router
        self.sound_player = sound_player
        self.profiles_dir = profiles_dir
        self.modkey_sets_path = modkey_sets_path
        self.run_sets_path = run_sets_path
        self.settings_path = settings_path
        self.settings: UserSettings = UserSettings()
        self.is_running = False
        self.keystroke_processor: KeystrokeProcessor | None = None
        # 실행 중 대상 pid. macOS tap/poll 스레드가 UI를 읽지 않도록 시작 때 잡는다.
        self._run_pid: int | None = None
        self.terminate_event = threading.Event()
        # 실행 창에 보이는 게이지 현재 값. 실행 중에만 채워진다.
        self.gauge_text = ""

        self.start_stop_mouse_listener: InputListener | None = None
        self.runtime_toggle_mouse_listener: InputListener | None = None
        self.keyboard_listener: InputListener | None = None
        self.alt_pressed = False
        self.shift_pressed = False
        self.last_alt_shift_toggle_time = 0.0
        self.ctrl_check_active = False
        self._mac_hotkey_tap_listener: MacHotkeyTapListener | None = None
        self._mac_key_poll_listener: MacKeyPollListener | None = None
        self.latest_scroll_time: float | None = None
        self.runtime_toggle_enabled = False
        self.runtime_toggle_key: str | None = None
        self.runtime_toggle_active = False
        self.runtime_toggle_member_count = 0
        self.last_runtime_toggle_time = 0.0
        self.latest_runtime_scroll_time: float | None = None
        self.toggle_transition_in_progress = False
        self._pending_start_stop_toggle = False
