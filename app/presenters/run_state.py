"""실행 창 공통 상태. UI 툴킷과 무관하다.

`RunController`와 그 mixin(`RunReadinessMixin`)이 함께 쓰는 속성을 한곳에서
초기화한다. 전역 입력 처리 상태는 `RunInputController`가 갖는다.
"""

from __future__ import annotations

import threading
from pathlib import Path

from app.domain.models import UserSettings
from app.engine.processor import EventTrace, KeystrokeProcessor
from app.platform.input_router import InputRouter
from app.presenters.run_support import RecentInput, RunHost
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
        self.dry_run = False
        self.keystroke_processor: KeystrokeProcessor | None = None
        self.terminate_event = threading.Event()
        # 실행 창에 보이는 게이지·HexParty·Glance 스트립 현재 값. 실행 중에만 채워진다.
        self.gauge_text = ""
        self.hexparty_text = ""
        self.glance_strip_text = ""
        # 실행 창 '최근 입력'(최신이 앞). 멈춰도 남기고 다음 시작 때 비운다.
        self.recent_inputs: list[RecentInput] = []
        self.recent_inputs_show_profile = False
        # 실행 창 '진단'(최근 사이클의 실행·탈락 사유). 멈춰도 남기고 다음 시작 때 비운다.
        self.cycle_traces: list[EventTrace] = []
        self.cycle_traces_show_profile = False

        self.runtime_toggle_enabled = False
        self.runtime_toggle_key: str | None = None
        self.runtime_toggle_active = False
        self.runtime_toggle_member_count = 0
        self.toggle_transition_in_progress = False
        self._pending_start_stop_toggle = False
