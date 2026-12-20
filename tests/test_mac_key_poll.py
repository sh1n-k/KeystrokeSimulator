import unittest
from unittest.mock import MagicMock, patch

from app.platform.keys import KeyUtils
from app.platform.mac_key_poll import MacKeyPollListener, trigger_pressed


class TestMacKeyPollListener(unittest.TestCase):
    def setUp(self) -> None:
        self.posted: list = []
        session = MagicMock()
        session.post.side_effect = self.posted.append
        self.start_stop = MagicMock()
        self.runtime = MagicMock()
        self.start_trigger: str | None = "ALT+SHIFT"
        self.runtime_trigger: str | None = None
        self.active = True
        self.own_front = False
        self.listener = MacKeyPollListener(
            session,
            start_stop_trigger=lambda: self.start_trigger,
            runtime_trigger=lambda: self.runtime_trigger,
            start_stop_active=lambda: self.active or self.own_front,
            runtime_active=lambda: self.active,
            on_start_stop=self.start_stop,
            on_runtime_toggle=self.runtime,
            interval_ms=10,
            hold_seconds=0.015,
        )
        self.now = 100.0
        self.mods: frozenset[str] = frozenset()
        self.keys: set[str] = set()
        for target, fake in (
            (patch("app.platform.mac_key_poll.time.monotonic"), lambda: self.now),
            (patch.object(KeyUtils, "mac_modifiers_down"), lambda: self.mods),
            (
                patch.object(KeyUtils, "key_pressed"),
                lambda name, *a, **k: name in self.keys,
            ),
        ):
            mock = target.start()
            mock.side_effect = fake
            self.addCleanup(target.stop)

    def _ticks(self, *offsets: float) -> tuple[int, int]:
        for offset in offsets:
            self.now = 100.0 + offset
            self.listener._tick()
        for action in self.posted:
            action()
        self.posted.clear()
        return self.start_stop.call_count, self.runtime.call_count

    def test_chord_fires_once_after_hold_while_held(self) -> None:
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertEqual(self._ticks(0.0, 0.01), (0, 0))
        self.assertEqual(self._ticks(0.02, 0.5, 1.0), (1, 0))

    def test_chord_needs_exact_modifiers(self) -> None:
        self.mods = frozenset({"ALT", "SHIFT", "CMD"})
        self.assertEqual(self._ticks(0.0, 0.05), (0, 0))

    def test_release_rearms_after_debounce(self) -> None:
        self.mods = frozenset({"ALT", "SHIFT"})
        self._ticks(0.0, 0.02)
        self.mods = frozenset({"ALT"})
        self._ticks(0.05)
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertEqual(self._ticks(0.06, 0.08), (1, 0))  # debounce 0.2s
        self.mods = frozenset()
        self._ticks(0.3)
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertEqual(self._ticks(0.31, 0.33), (2, 0))

    def test_single_key_trigger(self) -> None:
        self.start_trigger = "F5"
        self.keys = {"F5"}
        self.assertEqual(self._ticks(0.0, 0.02), (1, 0))

    def test_inactive_target_does_not_fire(self) -> None:
        self.active = False
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertEqual(self._ticks(0.0, 0.02, 0.5), (0, 0))

    def test_own_app_front_fires_start_stop_but_not_runtime(self) -> None:
        self.active = False
        self.own_front = True
        self.start_trigger = "F5"
        self.keys = {"F5"}
        self.assertEqual(self._ticks(0.0, 0.02), (1, 0))
        self.start_trigger = None
        self.runtime_trigger = "Q"
        self.keys = {"Q"}
        self.assertEqual(self._ticks(1.0, 1.1), (1, 0))

    def test_runtime_key_fires_on_press(self) -> None:
        self.start_trigger = None
        self.runtime_trigger = "Q"
        self.keys = {"Q"}
        self.assertEqual(self._ticks(0.0, 0.1), (0, 1))

    def test_mouse_trigger_is_not_detected(self) -> None:
        self.assertFalse(trigger_pressed("W_UP"))
        self.assertFalse(trigger_pressed(None))

    def test_listener_stop_joins_thread(self) -> None:
        self.listener.start()
        self.listener.stop()
        self.assertIsNone(self.listener._thread)


class TestMacModKeyPressed(unittest.TestCase):
    @patch("app.platform.keys.IS_MAC", True)
    @patch("app.platform.keys.IS_WIN", False)
    def test_mod_key_pressed_uses_left_or_right_physical_codes(self):
        calls: list[int] = []

        def fake_symbol(name: str):
            if name == "CGEventSourceKeyState":

                def key_state(_hid: object, code: int) -> bool:
                    calls.append(code)
                    return code == 61  # right Option

                return key_state
            if name == "kCGEventSourceStateHIDSystemState":
                return "HID"
            # Flag fallback symbols should not be needed when key-state hits.
            return 0

        with patch("app.platform.keys.quartz_symbol", side_effect=fake_symbol):
            self.assertTrue(KeyUtils.mod_key_pressed("alt"))
        self.assertIn(58, calls)
        self.assertIn(61, calls)

    @patch("app.platform.keys.IS_MAC", True)
    @patch("app.platform.keys.IS_WIN", False)
    def test_physical_only_skips_sticky_flag_fallback(self):
        def fake_symbol(name: str):
            if name == "CGEventSourceKeyState":
                return lambda _hid, _code: False
            if name == "kCGEventSourceStateHIDSystemState":
                return "HID"
            if name == "CGEventSourceFlagsState":
                return lambda _hid: 0xFFFFFFFF  # all flags set
            return 1

        with patch("app.platform.keys.quartz_symbol", side_effect=fake_symbol):
            self.assertFalse(KeyUtils.mod_key_pressed("shift", physical_only=True))
            self.assertTrue(KeyUtils.mod_key_pressed("shift", physical_only=False))


if __name__ == "__main__":
    unittest.main()
