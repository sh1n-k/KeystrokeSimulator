"""macOS CGEventTap 트리거 판정·가로채기."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from app.platform.key_injector import SYNTHETIC_EVENT_MARK
from app.platform.keys import KeyUtils
from app.platform.mac_hotkey_tap import MacHotkeyTapListener, trigger_matches


class TestTriggerMatches(unittest.TestCase):
    def test_left_and_right_click_never_match(self) -> None:
        for trigger in ("MB_2", "MB_3", "MB_4", "W_UP", "W_DN", "Q", "ALT+SHIFT"):
            for button in (0, 1):
                self.assertFalse(trigger_matches(trigger, "button", button), trigger)

    def test_mouse_buttons_map_to_cg_button_numbers(self) -> None:
        self.assertTrue(trigger_matches("MB_2", "button", 2))
        self.assertTrue(trigger_matches("MB_3", "button", 3))
        self.assertTrue(trigger_matches("MB_4", "button", 4))
        self.assertFalse(trigger_matches("MB_3", "button", 4))
        self.assertFalse(trigger_matches("MB_4", "button", 5))

    def test_wheel_direction(self) -> None:
        self.assertTrue(trigger_matches("W_UP", "wheel", 1))
        self.assertFalse(trigger_matches("W_UP", "wheel", -1))
        self.assertTrue(trigger_matches("W_DN", "wheel", -3))
        self.assertFalse(trigger_matches("W_DN", "wheel", 0))

    def test_key_matches_keycode_only(self) -> None:
        q_code = int(KeyUtils.get_keycode("Q") or -1)
        self.assertTrue(trigger_matches("Q", "key", q_code))
        self.assertFalse(trigger_matches("Q", "button", q_code))
        self.assertFalse(trigger_matches("ALT+SHIFT", "key", q_code))


class _Quartz:
    kCGEventFlagsChanged = 12
    kCGEventKeyDown = 10
    kCGEventKeyUp = 11
    kCGEventOtherMouseDown = 25
    kCGEventOtherMouseUp = 26
    kCGEventScrollWheel = 22
    kCGEventTapDisabledByTimeout = 0xFFFFFFFE
    kCGEventTapDisabledByUserInput = 0xFFFFFFFF
    kCGKeyboardEventKeycode = 9
    kCGKeyboardEventAutorepeat = 8
    kCGMouseEventButtonNumber = 3
    kCGScrollWheelEventDeltaAxis1 = 11
    kCGEventSourceUserData = 42

    def __init__(self) -> None:
        self.fields: dict[int, int] = {}
        self.reenabled = False

    def CGEventGetIntegerValueField(self, _event: object, field: int) -> int:
        return self.fields.get(field, 0)

    def CGEventTapEnable(self, _tap: object, enabled: bool) -> None:
        self.reenabled = bool(enabled)


class TestMacHotkeyTap(unittest.TestCase):
    def setUp(self) -> None:
        self.quartz = _Quartz()
        self.posted: list = []
        session = MagicMock()
        session.post.side_effect = self.posted.append
        self.start_stop = MagicMock()
        self.runtime = MagicMock()
        self.start_trigger: str | None = "ALT+SHIFT"
        self.runtime_trigger: str | None = None
        self.active = True
        self.own_front = False
        self.listener = MacHotkeyTapListener(
            session,
            start_stop_trigger=lambda: self.start_trigger,
            runtime_trigger=lambda: self.runtime_trigger,
            start_stop_active=lambda: self.active or self.own_front,
            runtime_active=lambda: self.active,
            on_start_stop=self.start_stop,
            on_runtime_toggle=self.runtime,
        )
        self.now = 100.0
        clock = patch(
            "app.platform.mac_hotkey_tap.time.monotonic", side_effect=lambda: self.now
        )
        clock.start()
        self.addCleanup(clock.stop)
        self.mods: frozenset[str] = frozenset()
        mods = patch.object(
            KeyUtils, "mac_modifiers_down", side_effect=lambda: self.mods
        )
        mods.start()
        self.addCleanup(mods.stop)

    def _send(self, type_: int, **fields: int) -> object:
        q = self.quartz
        names = {
            "keycode": q.kCGKeyboardEventKeycode,
            "repeat": q.kCGKeyboardEventAutorepeat,
            "button": q.kCGMouseEventButtonNumber,
            "delta": q.kCGScrollWheelEventDeltaAxis1,
            "mark": q.kCGEventSourceUserData,
        }
        q.fields = {names[k]: v for k, v in fields.items()}
        event = object()
        out = self.listener._handle_event(q, None, type_, event)
        return "passed" if out is event else out

    def _fired(self) -> tuple[int, int]:
        for action in self.posted:
            action()
        self.posted.clear()
        return self.start_stop.call_count, self.runtime.call_count

    def test_chord_fires_once_and_swallows_until_released(self) -> None:
        flags = self.quartz.kCGEventFlagsChanged
        self.mods = frozenset({"ALT"})
        self.assertEqual(self._send(flags, keycode=58), "passed")
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertIsNone(self._send(flags, keycode=56))
        self.mods = frozenset({"ALT"})
        self.assertIsNone(self._send(flags, keycode=56))
        self.mods = frozenset()
        self.assertEqual(self._send(flags, keycode=58), "passed")
        self.assertEqual(self._fired(), (1, 0))

    def test_chord_passes_releases_of_keys_whose_press_passed(self) -> None:
        """Cmd 누름(통과) → Shift(발동) → Cmd 먼저 뗌: 앞 앱이 Cmd 누름·뗌 짝을 본다."""
        self.start_trigger = "CMD+SHIFT"
        flags = self.quartz.kCGEventFlagsChanged
        self.mods = frozenset({"CMD"})
        self.assertEqual(self._send(flags, keycode=55), "passed")
        self.mods = frozenset({"CMD", "SHIFT"})
        self.assertIsNone(self._send(flags, keycode=56))
        self.mods = frozenset({"SHIFT"})
        self.assertEqual(self._send(flags, keycode=55), "passed")
        self.mods = frozenset()
        self.assertIsNone(self._send(flags, keycode=56))
        self.assertEqual(self._fired(), (1, 0))

    def test_chord_swallow_ends_when_all_chord_modifiers_are_up(self) -> None:
        """좌우 Shift를 섞어 눌러도 다 떼면 다른 앱의 수정키를 가로채지 않는다."""
        flags = self.quartz.kCGEventFlagsChanged
        self.mods = frozenset({"ALT"})
        self._send(flags, keycode=58)
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertIsNone(self._send(flags, keycode=56))  # 왼쪽 Shift: 발동
        self.assertIsNone(self._send(flags, keycode=60))  # 오른쪽 Shift
        self._send(flags, keycode=56)  # 오른쪽이 눌린 채 왼쪽 뗌
        self.mods = frozenset({"ALT"})
        self._send(flags, keycode=60)
        self.mods = frozenset()
        self._send(flags, keycode=58)
        self.active = False
        self.mods = frozenset({"SHIFT"})
        self.assertEqual(self._send(flags, keycode=60), "passed")
        self.mods = frozenset()
        self.assertEqual(self._send(flags, keycode=60), "passed")

    def test_chord_needs_exact_modifiers(self) -> None:
        self.start_trigger = "CMD+SHIFT"
        self.mods = frozenset({"CMD", "SHIFT", "ALT"})
        self.assertEqual(
            self._send(self.quartz.kCGEventFlagsChanged, keycode=56), "passed"
        )
        self.assertEqual(self._fired(), (0, 0))

    def test_inactive_target_passes_trigger_through(self) -> None:
        self.active = False
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertEqual(
            self._send(self.quartz.kCGEventFlagsChanged, keycode=56), "passed"
        )
        self.start_trigger = "MB_3"
        self.assertEqual(
            self._send(self.quartz.kCGEventOtherMouseDown, button=3), "passed"
        )
        self.assertEqual(self._fired(), (0, 0))

    def test_own_app_front_fires_start_stop_but_not_runtime(self) -> None:
        """KeySim이 앞에 있으면 시작/중지만 받고 단축키 묶음은 그대로 전달한다."""
        self.active = False
        self.own_front = True
        self.mods = frozenset({"ALT", "SHIFT"})
        self.assertIsNone(self._send(self.quartz.kCGEventFlagsChanged, keycode=56))
        self.assertEqual(self._fired(), (1, 0))
        self.start_trigger = None
        self.runtime_trigger = "MB_3"
        self.assertEqual(
            self._send(self.quartz.kCGEventOtherMouseDown, button=3), "passed"
        )
        self.assertEqual(self._fired(), (1, 0))

    def test_mouse_button_trigger_swallows_down_and_up(self) -> None:
        self.start_trigger = "MB_2"
        self.assertIsNone(self._send(self.quartz.kCGEventOtherMouseDown, button=2))
        self.assertIsNone(self._send(self.quartz.kCGEventOtherMouseUp, button=2))
        self.assertEqual(
            self._send(self.quartz.kCGEventOtherMouseDown, button=3), "passed"
        )
        self.assertEqual(self._fired(), (1, 0))

    def test_wheel_fires_once_per_gesture_and_swallows_direction(self) -> None:
        self.start_trigger = "W_UP"
        wheel = self.quartz.kCGEventScrollWheel
        for _ in range(5):
            self.assertIsNone(self._send(wheel, delta=1))
            self.now += 0.1
        self.assertEqual(self._send(wheel, delta=-1), "passed")
        self.now += 1.0
        self.assertIsNone(self._send(wheel, delta=1))
        self.assertEqual(self._fired(), (2, 0))

    def test_key_trigger_ignores_autorepeat_and_debounces(self) -> None:
        self.start_trigger = "F5"
        code = int(KeyUtils.get_keycode("F5") or -1)
        down, up = self.quartz.kCGEventKeyDown, self.quartz.kCGEventKeyUp
        self.assertIsNone(self._send(down, keycode=code))
        self.assertIsNone(self._send(down, keycode=code, repeat=1))
        self.assertIsNone(self._send(up, keycode=code))
        self.now += 0.1
        self._send(down, keycode=code)
        self.assertEqual(self._fired(), (1, 0))

    def test_runtime_trigger_includes_mouse(self) -> None:
        self.start_trigger = None
        self.runtime_trigger = "MB_4"
        self.assertIsNone(self._send(self.quartz.kCGEventOtherMouseDown, button=4))
        self.assertEqual(self._fired(), (0, 1))

    def test_events_sent_by_app_are_ignored(self) -> None:
        self.start_trigger = "W_UP"
        out = self._send(
            self.quartz.kCGEventScrollWheel, delta=1, mark=SYNTHETIC_EVENT_MARK
        )
        self.assertEqual(out, "passed")
        self.assertEqual(self._fired(), (0, 0))

    def test_tap_disabled_event_reenabled(self) -> None:
        self.listener._tap = object()
        out = self._send(self.quartz.kCGEventTapDisabledByTimeout)
        self.assertEqual(out, "passed")
        self.assertTrue(self.quartz.reenabled)

    def test_single_modifier_runtime_trigger_and_mixed_lr_release(self) -> None:
        """단일 수정키 runtime 트리거도 FlagsChanged에서 발동·가로채고, 좌/우 혼합 해제 시 잔류하지 않는다."""
        self.start_trigger = None
        self.runtime_trigger = "Shift"
        flags = self.quartz.kCGEventFlagsChanged

        self.mods = frozenset({"SHIFT"})
        self.assertIsNone(self._send(flags, keycode=56))  # 좌 Shift 누름: 발동+가로챔
        self.assertEqual(self._fired(), (0, 1))
        self.assertIsNone(self._send(flags, keycode=60))  # 우 Shift 누름: 이미 눌림
        self.assertEqual(self._fired(), (0, 1))
        self.assertIsNone(self._send(flags, keycode=56))  # 좌 Shift 뗌(우 Shift 유지)
        self.mods = frozenset()
        self.assertIsNone(self._send(flags, keycode=60))  # 우 Shift 뗌: 가로챔 비움
        self.active = False
        self.mods = frozenset({"SHIFT"})
        self.assertEqual(self._send(flags, keycode=56), "passed")  # 잔류 없음
        self.assertEqual(self._fired(), (0, 1))


if __name__ == "__main__":
    unittest.main()
