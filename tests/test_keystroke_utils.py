import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.domain.models import EventModel, ProfileModel
from app.platform import system
from app.platform.keys import KeyUtils
from app.platform.system import PermissionUtils
from app.storage.app_state import StateUtils
from app.domain.runtime_toggle import (
    active_runtime_toggle_events,
    MOUSE_BUTTON_3_TRIGGER,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
    collect_runtime_toggle_validation_errors,
    display_runtime_toggle_trigger,
    normalize_runtime_toggle_capture_key,
    normalize_runtime_toggle_listener_key,
    normalize_runtime_toggle_trigger,
    normalize_runtime_toggle_wheel_event,
)


class TestStateUtils(unittest.TestCase):
    """StateUtils: 앱 상태 저장/로드"""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.original_path = StateUtils.path
        StateUtils.path = Path(self.tmpdir.name) / "app_state.json"

    def tearDown(self):
        StateUtils.path = self.original_path
        self.tmpdir.cleanup()

    def test_save_and_load_roundtrip(self):
        """save → load roundtrip"""
        StateUtils.save_main_app_state(profile="TestProfile", process="MyApp")
        data = StateUtils.load_main_app_state()
        self.assertEqual(data["profile"], "TestProfile")
        self.assertEqual(data["process"], "MyApp")

    def test_load_nonexistent_returns_empty(self):
        """파일 없을 때 load → 빈 dict"""
        data = StateUtils.load_main_app_state()
        self.assertEqual(data, {})

    def test_load_non_object_json_returns_empty(self):
        StateUtils.path.write_text("[]", encoding="utf-8")

        data = StateUtils.load_main_app_state()

        self.assertEqual(data, {})

    def test_merge_behavior(self):
        """기존 데이터와 병합"""
        StateUtils.save_main_app_state(key1="val1")
        StateUtils.save_main_app_state(key2="val2")
        data = StateUtils.load_main_app_state()
        self.assertEqual(data["key1"], "val1")
        self.assertEqual(data["key2"], "val2")

    def test_no_tmp_file_remains(self):
        """atomic write 후 .tmp 파일 미잔존"""
        StateUtils.save_main_app_state(test="data")
        tmp_path = StateUtils.path.with_name(StateUtils.path.name + ".tmp")
        self.assertFalse(tmp_path.exists())

    def test_saved_file_is_compact_utf8_json(self):
        StateUtils.save_main_app_state(name="전투", pos=[1, 2])
        self.assertEqual(
            StateUtils.path.read_text(encoding="utf-8"),
            '{"name": "전투", "pos": [1, 2]}',
        )

    def test_save_preserves_falsy_values_except_none(self):
        StateUtils.save_main_app_state(empty="", zero=0, disabled=False, missing=None)
        data = StateUtils.load_main_app_state()
        self.assertEqual(data["empty"], "")
        self.assertEqual(data["zero"], 0)
        self.assertFalse(data["disabled"])
        self.assertNotIn("missing", data)

    def test_parse_position_tuple_supports_string_tuple(self):
        self.assertEqual(StateUtils.parse_position_tuple("(10, 20)"), (10, 20))
        self.assertEqual(StateUtils.parse_position_tuple([30, 40]), (30, 40))
        self.assertIsNone(StateUtils.parse_position_tuple("__import__('os').system('x')"))
        self.assertIsNone(StateUtils.parse_position_tuple("(1e309, 0)"))

    def test_parse_slash_int_pair_supports_valid_and_invalid_inputs(self):
        self.assertEqual(StateUtils.parse_slash_int_pair("10/20"), (10, 20))
        self.assertEqual(StateUtils.parse_slash_int_pair([30, 40]), (30, 40))
        self.assertIsNone(StateUtils.parse_slash_int_pair("bad"))
        self.assertIsNone(StateUtils.parse_slash_int_pair("1e309/0"))


class TestKeyUtils(unittest.TestCase):
    """KeyUtils: 키코드 매핑"""

    def test_get_keycode_valid(self):
        """유효한 키 이름 → keycode 반환"""
        code = KeyUtils.get_keycode("A")
        self.assertIsNotNone(code)
        self.assertIsInstance(code, int)

    def test_get_keycode_capitalize(self):
        """소문자 입력 → capitalize 후 매핑"""
        code = KeyUtils.get_keycode("space")
        self.assertIsNotNone(code)
        expected = KeyUtils.CURRENT_KEYS.get("Space")
        self.assertEqual(code, expected)

    def test_get_key_name_list_not_empty(self):
        """키 이름 리스트가 비어있지 않음"""
        names = KeyUtils.get_key_name_list()
        self.assertIsInstance(names, list)
        self.assertGreater(len(names), 0)

    def test_get_key_name_for_keycode_roundtrip(self):
        code = KeyUtils.get_keycode("Q")
        self.assertEqual(KeyUtils.get_key_name_for_keycode(code), "Q")

    def test_platform_map_includes_shared_navigation_keys(self):
        """Win/Mac 공통 편집·방향 키 이름이 현재 플랫폼 맵에 존재"""
        names = set(KeyUtils.get_key_name_list())
        for key in ("Enter", "Left", "Right", "Up", "Down", "Home", "End"):
            self.assertIn(key, names, msg=f"missing {key} on this platform")
            self.assertIsNotNone(KeyUtils.get_keycode(key))

    def test_windows_key_list_includes_enter(self):
        if "windows" not in KeyUtils._KEY_MAPS:
            self.skipTest("Windows key map unavailable")
        self.assertEqual(KeyUtils._KEY_MAPS["windows"]["Enter"], 0x0D)

    def test_windows_keycode_supports_backtick(self):
        self.assertEqual(KeyUtils.get_keycode("`", os_name="Windows"), 0xC0)

    def test_windows_key_name_for_backtick_keycode(self):
        self.assertEqual(
            KeyUtils.get_key_name_for_keycode(0xC0, os_name="Windows"), "`"
        )


class TestWindowsProcessCollector(unittest.TestCase):
    def test_handle_is_closed_when_module_lookup_fails(self):
        win32api = MagicMock()
        win32api.OpenProcess.side_effect = ["h1", "h2"]
        win32process = MagicMock()
        win32process.GetWindowThreadProcessId.side_effect = lambda hwnd: (0, hwnd)
        win32process.GetModuleFileNameEx.side_effect = [
            OSError("access denied"),
            "C:/Games/Game.exe",
        ]
        win32gui = MagicMock()
        win32gui.IsWindowVisible.return_value = True
        win32gui.GetWindowText.return_value = "Main"
        win32gui.EnumWindows.side_effect = lambda cb, extra: [cb(h, extra) for h in (1, 2)]
        modules = {"win32api": win32api, "win32process": win32process, "win32gui": win32gui}

        with patch.object(system, "_platform_module", side_effect=modules.__getitem__):
            result = system.ProcessCollector._get_win()

        self.assertEqual(result, [("Game", 2, ["Main"])])
        self.assertEqual(
            win32api.CloseHandle.call_args_list, [unittest.mock.call("h1"), unittest.mock.call("h2")]
        )


class TestProcessAlive(unittest.TestCase):
    @unittest.skipIf(system.IS_WIN, "POSIX 경로")
    def test_posix_alive_and_dead_pids(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()

        self.assertTrue(system.ProcessUtils.is_process_alive(os.getpid()))
        self.assertFalse(system.ProcessUtils.is_process_alive(child.pid))

    def _win_alive(self, *, open_error=None, exit_code=259):
        win32api = MagicMock()
        win32api.OpenProcess.side_effect = open_error
        win32api.OpenProcess.return_value = "handle"
        win32process = MagicMock()
        win32process.GetExitCodeProcess.return_value = exit_code
        modules = {"win32api": win32api, "win32process": win32process}
        with (
            patch.object(system, "IS_WIN", True),
            patch.object(system, "_platform_module", side_effect=modules.__getitem__),
        ):
            result = system.ProcessUtils.is_process_alive(1234)
        return result, win32api.CloseHandle

    def test_windows_running_and_exited_process(self):
        alive, close = self._win_alive(exit_code=259)
        self.assertTrue(alive)
        close.assert_called_once_with("handle")
        self.assertFalse(self._win_alive(exit_code=0)[0])

    def test_windows_missing_pid_is_dead_but_access_denied_is_alive(self):
        missing = OSError("no such pid")
        missing.winerror = 87  # type: ignore[attr-defined]
        denied = OSError("access denied")
        denied.winerror = 5  # type: ignore[attr-defined]

        self.assertFalse(self._win_alive(open_error=missing)[0])
        self.assertTrue(self._win_alive(open_error=denied)[0])


class TestPermissionUtils(unittest.TestCase):
    def test_quartz_symbol_uses_module_attribute_lookup(self):
        module = SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: True)

        with patch("app.platform.system._platform_module", return_value=module):
            self.assertTrue(system.quartz_symbol("CGPreflightScreenCaptureAccess")())

    @patch("app.platform.system.IS_MAC", True)
    @patch(
        "app.platform.system.PermissionUtils.has_screen_capture_access", return_value=False
    )
    @patch(
        "app.platform.system.PermissionUtils.has_accessibility_access", return_value=True
    )
    def test_missing_macos_permissions_returns_screen_only(
        self, _mock_accessibility, _mock_screen
    ):
        self.assertEqual(PermissionUtils.missing_macos_permissions(), ["screen"])

    @patch("app.platform.system.IS_MAC", True)
    @patch(
        "app.platform.system.PermissionUtils.has_screen_capture_access", return_value=False
    )
    @patch(
        "app.platform.system.PermissionUtils.has_accessibility_access", return_value=False
    )
    def test_missing_macos_permissions_returns_both(
        self, _mock_accessibility, _mock_screen
    ):
        self.assertEqual(
            PermissionUtils.missing_macos_permissions(),
            ["screen", "accessibility"],
        )


class TestRuntimeToggleUtils(unittest.TestCase):
    def test_normalize_runtime_toggle_trigger_accepts_mouse_tokens(self):
        self.assertEqual(normalize_runtime_toggle_trigger("w_up"), "W_UP")
        self.assertEqual(normalize_runtime_toggle_trigger("mb_3"), "MB_3")

    def test_normalize_runtime_toggle_capture_key_prefers_keysym_then_char(self):
        self.assertEqual(normalize_runtime_toggle_capture_key("space", " "), "Space")
        self.assertEqual(normalize_runtime_toggle_capture_key("", "a"), "A")
        self.assertEqual(normalize_runtime_toggle_capture_key("grave", None), "`")
        self.assertEqual(normalize_runtime_toggle_capture_key("won", None), "\\")
        self.assertEqual(normalize_runtime_toggle_capture_key("", "₩"), "\\")

    def test_normalize_runtime_toggle_capture_key_prefers_keycode_over_ime_text(self):
        self.assertEqual(
            normalize_runtime_toggle_capture_key(
                "Hangul", "ㅂ", KeyUtils.get_keycode("Q")
            ),
            "Q",
        )
        self.assertEqual(
            normalize_runtime_toggle_capture_key(
                "BackSpace", "₩", KeyUtils.get_keycode("`")
            ),
            "`",
        )

    def test_normalize_runtime_toggle_capture_key_maps_hangul_2set_letters(self):
        self.assertEqual(
            normalize_runtime_toggle_capture_key("Hangul", "ㅂ", None), "Q"
        )
        self.assertEqual(
            normalize_runtime_toggle_capture_key("Hangul", "ㅈ", None), "W"
        )
        self.assertEqual(
            normalize_runtime_toggle_capture_key("Hangul", "ㅁ", None), "A"
        )

    def test_normalize_runtime_toggle_listener_key_prefers_vk_over_char(self):
        key = type("KeyStub", (), {"vk": KeyUtils.get_keycode("Q"), "char": "ㅂ"})()
        self.assertEqual(normalize_runtime_toggle_listener_key(key), "Q")

    def test_normalize_runtime_toggle_wheel_event_supports_delta_and_button_num(self):
        self.assertEqual(
            normalize_runtime_toggle_wheel_event(delta=120), WHEEL_UP_TRIGGER
        )
        self.assertEqual(
            normalize_runtime_toggle_wheel_event(delta=-120), WHEEL_DOWN_TRIGGER
        )
        self.assertEqual(normalize_runtime_toggle_wheel_event(num=4), WHEEL_UP_TRIGGER)
        self.assertEqual(
            normalize_runtime_toggle_wheel_event(num=5), WHEEL_DOWN_TRIGGER
        )

    def test_display_runtime_toggle_trigger_uses_friendly_mouse_labels(self):
        self.assertEqual(
            display_runtime_toggle_trigger(WHEEL_DOWN_TRIGGER), "Mouse wheel down"
        )
        self.assertEqual(
            display_runtime_toggle_trigger(MOUSE_BUTTON_3_TRIGGER), "Mouse Button 3"
        )

    def test_collect_validation_errors_for_event_key_conflict(self):
        profile = ProfileModel(
            name="P1",
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
            event_list=[
                EventModel(event_name="Evt1", key_to_enter="F6"),
                EventModel(
                    event_name="Extra", key_to_enter="A", runtime_toggle_member=True
                ),
            ],
        )

        errors = collect_runtime_toggle_validation_errors(
            profile,
            profile.event_list,
            settings=type(
                "SettingsStub",
                (),
                {
                    "toggle_start_stop_mac": False,
                    "mac_start_stop_trigger": "ALT+SHIFT",
                    "use_alt_shift_hotkey": False,
                    "start_stop_key": "DISABLED",
                },
            )(),
            os_name="Darwin",
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("conflicts with event input key 'F6'", errors[0])

    def test_collect_validation_errors_ignore_disabled_events(self):
        profile = ProfileModel(
            name="P1",
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
            event_list=[
                EventModel(
                    event_name="DisabledExtra",
                    key_to_enter="A",
                    runtime_toggle_member=True,
                    use_event=False,
                ),
                EventModel(
                    event_name="DisabledConflict",
                    key_to_enter="F6",
                    use_event=False,
                ),
            ],
        )

        errors = collect_runtime_toggle_validation_errors(
            profile,
            profile.event_list,
            settings=type(
                "SettingsStub",
                (),
                {
                    "toggle_start_stop_mac": False,
                    "mac_start_stop_trigger": "ALT+SHIFT",
                    "use_alt_shift_hotkey": False,
                    "start_stop_key": "DISABLED",
                },
            )(),
            os_name="Darwin",
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("has no selected events", errors[0])

    def test_active_runtime_toggle_events_filters_disabled_rows(self):
        events = [
            EventModel(event_name="Enabled", use_event=True),
            EventModel(event_name="Disabled", use_event=False),
        ]

        self.assertEqual(
            [evt.event_name for evt in active_runtime_toggle_events(events)],
            ["Enabled"],
        )

    def test_collect_validation_errors_for_alt_shift_conflict(self):
        profile = ProfileModel(
            name="P1",
            runtime_toggle_enabled=True,
            runtime_toggle_key="Option",
            event_list=[
                EventModel(
                    event_name="Extra", key_to_enter="A", runtime_toggle_member=True
                )
            ],
        )

        errors = collect_runtime_toggle_validation_errors(
            profile,
            profile.event_list,
            settings=type(
                "SettingsStub",
                (),
                {
                    "toggle_start_stop_mac": True,
                    "mac_start_stop_trigger": "ALT+SHIFT",
                    "use_alt_shift_hotkey": False,
                    "start_stop_key": "`",
                },
            )(),
            os_name="Darwin",
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("conflicts with Start/Stop", errors[0])

    def test_mac_saved_start_stop_key_does_not_conflict(self):
        """macOS는 Option+Shift 고정이라 저장된 키와 겹쳐도 충돌이 아니다."""
        profile = ProfileModel(
            name="P1",
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
            event_list=[
                EventModel(
                    event_name="Extra", key_to_enter="A", runtime_toggle_member=True
                )
            ],
        )
        settings = SimpleNamespace(
            toggle_start_stop_mac=False, use_alt_shift_hotkey=False, start_stop_key="F6"
        )

        mac = collect_runtime_toggle_validation_errors(
            profile, profile.event_list, settings=settings, os_name="Darwin"
        )
        win = collect_runtime_toggle_validation_errors(
            profile, profile.event_list, settings=settings, os_name="Windows"
        )

        self.assertEqual(mac, [])
        self.assertEqual(len(win), 1)
        self.assertIn("conflicts with Start/Stop", win[0])

    def test_collect_validation_errors_for_runtime_toggle_member_missing_key(self):
        profile = ProfileModel(
            name="P1",
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
            event_list=[
                EventModel(
                    event_name="Extra",
                    use_event=True,
                    key_to_enter=None,
                    execute_action=True,
                    runtime_toggle_member=True,
                )
            ],
        )

        errors = collect_runtime_toggle_validation_errors(
            profile,
            profile.event_list,
            settings=type(
                "SettingsStub",
                (),
                {
                    "toggle_start_stop_mac": False,
                    "mac_start_stop_trigger": "ALT+SHIFT",
                    "use_alt_shift_hotkey": False,
                    "start_stop_key": "DISABLED",
                },
            )(),
            os_name="Darwin",
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("missing an input key", errors[0])

    def test_wait_member_is_valid_and_its_stale_key_does_not_conflict(self):
        profile = ProfileModel(
            name="P1",
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
            event_list=[
                EventModel(
                    event_name="Hold",
                    key_to_enter="F6",
                    wait_action=True,
                    runtime_toggle_member=True,
                )
            ],
        )

        errors = collect_runtime_toggle_validation_errors(
            profile,
            profile.event_list,
            settings=type(
                "SettingsStub",
                (),
                {
                    "toggle_start_stop_mac": False,
                    "mac_start_stop_trigger": "ALT+SHIFT",
                    "use_alt_shift_hotkey": False,
                    "start_stop_key": "DISABLED",
                },
            )(),
            os_name="Darwin",
        )

        self.assertEqual(errors, [])


class TestAuditPlatformRegressions(unittest.TestCase):
    def test_windows_process_name_preserves_dots(self):
        win32api = MagicMock()
        win32api.OpenProcess.return_value = "h"
        win32process = MagicMock()
        win32process.GetWindowThreadProcessId.return_value = (0, 7)
        win32process.GetModuleFileNameEx.return_value = "C:/Games/My.Game.exe"
        win32gui = MagicMock()
        win32gui.IsWindowVisible.return_value = True
        win32gui.GetWindowText.return_value = "Title"
        win32gui.EnumWindows.side_effect = lambda cb, extra: [cb(1, extra)]
        modules = {"win32api": win32api, "win32process": win32process, "win32gui": win32gui}
        with patch.object(system, "_platform_module", side_effect=modules.__getitem__):
            result = system.ProcessCollector._get_win()
        self.assertEqual(result, [("My.Game", 7, ["Title"])])

    def test_responsiveness_activity_begin_failure_does_not_leak_depth(self):
        activity = system.ResponsivenessActivity()
        with (
            patch.object(system, "IS_MAC", True),
            patch.object(system, "_platform_module", side_effect=RuntimeError("boom")),
        ):
            activity.begin()
        self.assertEqual(activity._depth, 0)

    def test_posix_non_positive_pid_is_not_alive(self):
        if system.IS_WIN:
            self.skipTest("POSIX only")
        self.assertFalse(system.ProcessUtils.is_process_alive(0))
        self.assertFalse(system.ProcessUtils.is_process_alive(-1))

    def test_mac_mod_key_pressed_supports_command_flag_fallback(self):
        def fake_symbol(name: str):
            if name == "CGEventSourceKeyState":
                return lambda _src, _code: False
            if name == "CGEventSourceFlagsState":
                return lambda _src: 0x100000
            if name == "kCGEventFlagMaskCommand":
                return 0x100000
            return 1

        with (
            patch("app.platform.keys.IS_WIN", False),
            patch("app.platform.keys.IS_MAC", True),
            patch("app.platform.keys.quartz_symbol", side_effect=fake_symbol),
        ):
            self.assertTrue(KeyUtils.mod_key_pressed("command", physical_only=False))
            self.assertTrue(KeyUtils.mod_key_pressed("cmd", physical_only=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
