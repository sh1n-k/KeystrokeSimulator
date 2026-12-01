import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.platform import key_injector


class TestWindowsSendInputHelpers(unittest.TestCase):
    def test_extended_vk_detection(self):
        self.assertTrue(key_injector._windows_is_extended_vk(0x25))  # Left
        self.assertTrue(key_injector._windows_is_extended_vk(0x2E))  # Delete
        self.assertFalse(key_injector._windows_is_extended_vk(0x41))  # A
        self.assertFalse(key_injector._windows_is_extended_vk(0x0D))  # Enter

    def test_build_keybdinput_default_uses_vk_and_scan(self):
        with (
            patch.dict(os.environ, {"KEYSIM_WIN_SCANCODE": ""}, clear=False),
            patch(
                "app.platform.key_injector._windows_map_vk_to_scan", return_value=0x1E
            ),
        ):
            ki = key_injector._windows_build_keybdinput(0x41, key_up=False)

        self.assertEqual(ki.wVk, 0x41)
        self.assertEqual(ki.wScan, 0x1E)
        self.assertEqual(ki.dwFlags & key_injector._KEYEVENTF_SCANCODE, 0)

    def test_build_keybdinput_scancode_path_clears_vk(self):
        with (
            patch.dict(os.environ, {"KEYSIM_WIN_SCANCODE": "1"}, clear=False),
            patch(
                "app.platform.key_injector._windows_map_vk_to_scan", return_value=0x1E
            ),
        ):
            ki = key_injector._windows_build_keybdinput(0x41, key_up=True)

        self.assertEqual(ki.wVk, 0)
        self.assertEqual(ki.wScan, 0x1E)
        self.assertEqual(
            ki.dwFlags & key_injector._KEYEVENTF_SCANCODE,
            key_injector._KEYEVENTF_SCANCODE,
        )
        self.assertEqual(
            ki.dwFlags & key_injector._KEYEVENTF_KEYUP,
            key_injector._KEYEVENTF_KEYUP,
        )

    def test_build_keybdinput_sets_extended_flag(self):
        with (
            patch.dict(os.environ, {"KEYSIM_WIN_SCANCODE": ""}, clear=False),
            patch(
                "app.platform.key_injector._windows_map_vk_to_scan", return_value=0x4B
            ),
        ):
            ki = key_injector._windows_build_keybdinput(0x25, key_up=False)

        self.assertEqual(
            ki.dwFlags & key_injector._KEYEVENTF_EXTENDEDKEY,
            key_injector._KEYEVENTF_EXTENDEDKEY,
        )

    def test_build_keybdinput_scancode_path_falls_back_when_scan_zero(self):
        with (
            patch.dict(os.environ, {"KEYSIM_WIN_SCANCODE": "1"}, clear=False),
            patch(
                "app.platform.key_injector._windows_map_vk_to_scan", return_value=0
            ),
            patch("app.platform.key_injector.logger.warning") as mock_warning,
        ):
            ki = key_injector._windows_build_keybdinput(0x41, key_up=False)

        self.assertEqual(ki.wVk, 0x41)
        self.assertEqual(ki.wScan, 0)
        self.assertEqual(ki.dwFlags & key_injector._KEYEVENTF_SCANCODE, 0)
        mock_warning.assert_called()

    def test_scancode_path_plus_extended_flag(self):
        with (
            patch.dict(os.environ, {"KEYSIM_WIN_SCANCODE": "1"}, clear=False),
            patch(
                "app.platform.key_injector._windows_map_vk_to_scan", return_value=0x4B
            ),
        ):
            ki = key_injector._windows_build_keybdinput(0x25, key_up=False)

        self.assertEqual(ki.wVk, 0)
        flags = ki.dwFlags
        self.assertEqual(
            flags & key_injector._KEYEVENTF_SCANCODE,
            key_injector._KEYEVENTF_SCANCODE,
        )
        self.assertEqual(
            flags & key_injector._KEYEVENTF_EXTENDEDKEY,
            key_injector._KEYEVENTF_EXTENDEDKEY,
        )

    def test_input_struct_matches_msvc_layout(self):
        import ctypes

        self.assertEqual(
            ctypes.sizeof(key_injector._INPUT),
            key_injector._windows_expected_input_sizeof(),
        )
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(key_injector._KEYBDINPUT), 24)
            self.assertEqual(ctypes.sizeof(key_injector._MOUSEINPUT), 32)
            self.assertEqual(ctypes.sizeof(key_injector._INPUT), 40)
            self.assertEqual(key_injector._KEYBDINPUT.dwFlags.offset, 4)
            self.assertEqual(key_injector._KEYBDINPUT.dwExtraInfo.offset, 16)
            self.assertEqual(key_injector._INPUT.union.offset, 8)

    def test_configure_user32_sets_argtypes_once(self):
        import ctypes

        send = MagicMock()
        mapvk = MagicMock()
        user32 = SimpleNamespace(SendInput=send, MapVirtualKeyW=mapvk)
        windll = SimpleNamespace(user32=user32)
        key_injector._win_user32_ready = False

        with patch.dict(ctypes.__dict__, {"windll": windll}, clear=False):
            key_injector._configure_windows_input_apis()
            key_injector._configure_windows_input_apis()

        self.assertEqual(send.argtypes[0], ctypes.c_uint)
        self.assertIs(send.restype, ctypes.c_uint)
        self.assertEqual(mapvk.argtypes, [ctypes.c_uint, ctypes.c_uint])
        self.assertTrue(key_injector._win_user32_ready)
        self.assertEqual(
            send.argtypes,
            [ctypes.c_uint, ctypes.POINTER(key_injector._INPUT), ctypes.c_int],
        )
        key_injector._win_user32_ready = False

    def test_windows_send_key_invokes_sendinput_with_struct_size(self):
        import ctypes

        sent_sizes: list[int] = []
        sent_counts: list[int] = []

        def fake_send_input(n: int, _ptr: object, cb: int) -> int:
            sent_counts.append(n)
            sent_sizes.append(cb)
            return n

        fake_user32 = SimpleNamespace(
            MapVirtualKeyW=lambda _vk, _mode: 0x1E,
            SendInput=fake_send_input,
        )
        fake_windll = SimpleNamespace(user32=fake_user32)

        with (
            patch.dict(os.environ, {"KEYSIM_WIN_SCANCODE": ""}, clear=False),
            patch.dict(ctypes.__dict__, {"windll": fake_windll}, clear=False),
        ):
            key_injector._win_user32_ready = False
            key_injector._windows_send_key(0x41, key_up=False)
            key_injector._windows_send_key(0x41, key_up=True)
            key_injector._win_user32_ready = False

        self.assertEqual(sent_counts, [1, 1])
        expected = key_injector._windows_expected_input_sizeof()
        self.assertEqual(sent_sizes, [expected, expected])


class TestDarwinKeyEventSource(unittest.TestCase):
    def test_darwin_key_event_uses_hid_event_source(self):
        created_sources: list[object] = []
        created_events: list[tuple[object, int, bool]] = []
        posted: list[tuple[object, object]] = []
        source_token = object()
        event_token = object()

        def source_create(state: object) -> object:
            created_sources.append(state)
            return source_token

        def create_event(source: object, code: int, pressed: bool) -> object:
            created_events.append((source, code, pressed))
            return event_token

        def post_event(tap: object, event: object) -> None:
            posted.append((tap, event))

        fake_quartz = SimpleNamespace(
            CGEventSourceCreate=source_create,
            CGEventCreateKeyboardEvent=create_event,
            CGEventPost=post_event,
            kCGHIDEventTap="HID_TAP",
            kCGEventSourceStateHIDSystemState="HID_STATE",
        )

        with patch("app.platform.key_injector.importlib.import_module", return_value=fake_quartz):
            key_injector._darwin_key_event(0, True)

        self.assertEqual(created_sources, ["HID_STATE"])
        self.assertEqual(created_events, [(source_token, 0, True)])
        self.assertEqual(posted, [("HID_TAP", event_token)])


if __name__ == "__main__":
    unittest.main()
