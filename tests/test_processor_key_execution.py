import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from app.domain.models import EventModel
from app.engine import processor as processor_module
from app.engine import repeated_error_log as repeated_error_log_module
from app.engine.modification_keys import ModificationKeyHandler
from app.engine.processor import KeystrokeProcessor
from tests.helpers import make_processor_stub


def _make_processor_stub() -> KeystrokeProcessor:
    proc = KeystrokeProcessor.__new__(KeystrokeProcessor)
    proc.term_event = threading.Event()
    proc._stopped = threading.Event()
    proc.key_codes = {"A": 65}
    proc.key_lock = threading.Lock()
    proc.state_lock = threading.Lock()
    proc.pressed_keys = set()
    proc.pressed_key_codes = {}
    proc.current_states = {}
    proc.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())
    proc._calculate_press_duration = lambda _evt: 0.05
    proc._on_key_pressed = None
    return proc


class TestActionCooldown(unittest.IsolatedAsyncioTestCase):
    """키 주입(OS 경계)만 mock하고, 사이클 두 번 사이의 쿨다운을 본다."""

    async def _presses_over_two_cycles(self, cooldown_s: float, *, twins: int = 1) -> int:
        base = {
            "name": "R",
            "mode": "pixel",
            "key": "A",
            "exec": True,
            "group": None,
            "priority": 0,
            "conds": {},
            "runtime_toggle_member": False,
            "screenless": True,
            "cooldown_s": cooldown_s,
        }
        # 이름만 다른 같은 입력의 동작(복사본)은 실행 중복 제거로 하나만 눌린다.
        events = [{**base, "name": f"R{i}"} for i in range(twins)]
        proc = make_processor_stub(events)
        proc.key_codes = {"A": 65}
        proc.key_lock = threading.Lock()
        proc.pressed_keys = set()
        proc.pressed_key_codes = {}
        proc.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())
        proc._calculate_press_duration = lambda _evt: 0.0
        for _ in range(2):
            await proc._apply_local_match_states({})
        return proc.sim.press.call_count

    async def test_cooldown_blocks_repress_until_it_ends(self):
        self.assertEqual(await self._presses_over_two_cycles(60.0), 1)

    async def test_cooldown_covers_identical_copies(self):
        self.assertEqual(await self._presses_over_two_cycles(60.0, twins=2), 1)

    async def test_without_cooldown_action_presses_every_cycle(self):
        self.assertEqual(await self._presses_over_two_cycles(0.0), 2)


class TestPressKeyAsync(unittest.IsolatedAsyncioTestCase):
    async def test_press_key_async_presses_and_releases(self):
        proc = _make_processor_stub()

        async def fake_wait(_end_time, _check_interval=0.02):
            return None

        proc._wait_until_async = fake_wait
        evt = {"name": "A_EVT", "key": "A"}

        await proc._press_key_async(evt)

        proc.sim.press.assert_called_once_with(65)
        proc.sim.release.assert_called_once_with(65)
        self.assertNotIn("A", proc.pressed_keys)
        self.assertNotIn("A", proc.pressed_key_codes)

    async def test_press_key_async_reports_pressed_action(self):
        proc = _make_processor_stub()
        pressed: list[tuple[str, str]] = []
        proc._on_key_pressed = lambda name, key: pressed.append((name, key))

        async def fake_wait(_end_time, _check_interval=0.02):
            return None

        proc._wait_until_async = fake_wait

        await proc._press_key_async({"name": "A_EVT", "key": "A"})
        proc.pressed_keys.add("A")  # 이미 눌린 키는 다시 누르지 않으므로 알리지 않는다
        await proc._press_key_async({"name": "B_EVT", "key": "A"})
        await proc._press_key_async({"name": "W_EVT", "key": None, "wait": True})

        self.assertEqual(pressed, [("A_EVT", "A")])

    async def test_press_key_async_releases_even_if_report_fails(self):
        proc = _make_processor_stub()

        def boom(_name, _key):
            raise RuntimeError("report failed")

        proc._on_key_pressed = boom

        async def fake_wait(_end_time, _check_interval=0.02):
            return None

        proc._wait_until_async = fake_wait

        await proc._press_key_async({"name": "A_EVT", "key": "A"})

        proc.sim.press.assert_called_once_with(65)
        proc.sim.release.assert_called_once_with(65)

    async def test_press_key_async_skips_when_terminated(self):
        proc = _make_processor_stub()
        proc.term_event.set()
        evt = {"name": "A_EVT", "key": "A"}

        await proc._press_key_async(evt)

        proc.sim.press.assert_not_called()
        proc.sim.release.assert_not_called()

    async def test_press_key_async_skips_duplicate_pressed_key(self):
        proc = _make_processor_stub()
        proc.pressed_keys.add("A")
        evt = {"name": "A_EVT", "key": "A"}

        await proc._press_key_async(evt)

        proc.sim.press.assert_not_called()
        proc.sim.release.assert_not_called()

    async def test_press_key_async_releases_even_if_wait_fails(self):
        proc = _make_processor_stub()

        async def boom_wait(_end_time, _check_interval=0.02):
            raise RuntimeError("wait failed")

        proc._wait_until_async = boom_wait
        evt = {"name": "A_EVT", "key": "A"}

        with self.assertRaises(RuntimeError):
            await proc._press_key_async(evt)

        proc.sim.press.assert_called_once_with(65)
        proc.sim.release.assert_called_once_with(65)
        self.assertNotIn("A", proc.pressed_keys)
        self.assertNotIn("A", proc.pressed_key_codes)

    async def test_press_key_async_logs_only_referenced_conditions(self):
        proc = _make_processor_stub()

        async def fake_wait(_end_time, _check_interval=0.02):
            return None

        proc._wait_until_async = fake_wait
        evt = {
            "name": "A_EVT",
            "key": "A",
            "conds": {"[조건-비활성] 채널링 중": False, "[조건] 버프 준비": True},
        }
        state_snapshot = {
            "[조건-비활성] 채널링 중": False,
            "[조건] 버프 준비": True,
            "무관한 조건": True,
        }

        with patch("app.engine.processor.logger.debug") as mock_debug:
            await proc._press_key_async(evt, state_snapshot)

        mock_debug.assert_called_once()
        log_line = mock_debug.call_args[0][0]
        self.assertIn("Async Key Pressed: A", log_line)
        self.assertIn("[조건-비활성] 채널링 중=False", log_line)
        self.assertIn("[조건] 버프 준비=True", log_line)
        self.assertNotIn("무관한 조건", log_line)

    async def test_press_key_async_allows_zero_keycode(self):
        """Darwin 'A' is keycode 0; must not be treated as missing."""
        proc = _make_processor_stub()
        proc.key_codes = {"A": 0}

        async def fake_wait(_end_time, _check_interval=0.02):
            return None

        proc._wait_until_async = fake_wait
        evt = {"name": "A_EVT", "key": "A"}

        await proc._press_key_async(evt)

        proc.sim.press.assert_called_once_with(0)
        proc.sim.release.assert_called_once_with(0)
        self.assertNotIn("A", proc.pressed_keys)
        self.assertNotIn("A", proc.pressed_key_codes)

    async def test_press_key_async_keeps_tracking_if_release_fails(self):
        proc = _make_processor_stub()

        async def fake_wait(_end_time, _check_interval=0.02):
            return None

        proc._wait_until_async = fake_wait
        proc.sim.release.side_effect = RuntimeError("release boom")
        evt = {"name": "A_EVT", "key": "A"}

        await proc._press_key_async(evt)

        proc.sim.press.assert_called_once_with(65)
        proc.sim.release.assert_called_once_with(65)
        self.assertIn("A", proc.pressed_keys)
        self.assertEqual(proc.pressed_key_codes.get("A"), 65)


class TestMainLoopResilience(unittest.TestCase):
    def test_modifier_handler_error_does_not_end_main_loop(self):
        proc = _make_processor_stub()
        proc.event_data_list = [{"name": "E"}]
        proc.main_capture_groups = []
        proc.pid = None
        proc.delays = (0, 0)
        proc._screen_backend = None
        calls = []

        async def check_and_process():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("Quartz failed")
            proc.term_event.set()
            return True

        proc.mod_handler = SimpleNamespace(check_and_process=check_and_process)
        backend = MagicMock()
        backend.is_dead.return_value = False
        proc._capture_match_states = MagicMock(return_value=None)

        with patch.object(processor_module, "open_screen_backend", return_value=backend):
            import asyncio

            asyncio.run(proc._process_main())

        self.assertEqual(len(calls), 2)
        # 수정키 상태를 모르는 사이클에는 캡처·키 입력을 하지 않는다.
        proc._capture_match_states.assert_not_called()
        backend.close.assert_called_once()


class TestRepeatedErrorLog(unittest.TestCase):
    def test_same_error_is_reported_once_per_interval_with_count(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            boom = RuntimeError("boom")
            errors.failed(boom, 0.0)
            log.opt.assert_called_once_with(exception=boom)
            for t in range(1, 60):
                errors.failed(RuntimeError("boom"), float(t))
            self.assertEqual(log.opt.return_value.error.call_count, 1)

            errors.failed(RuntimeError("boom"), 60.0)

        self.assertEqual(log.opt.return_value.error.call_count, 2)
        self.assertIn("+59 more failures", log.opt.return_value.error.call_args.args[0])

    def test_changing_messages_do_not_log_every_cycle(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            for t in range(30):
                errors.failed(RuntimeError(f"object at 0x{t:x}"), t * 0.1)

        self.assertEqual(log.opt.return_value.error.call_count, 1)

    def test_alternating_failure_and_success_is_rate_limited(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Modifier key handling failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            for t in range(100):
                errors.failed(RuntimeError("boom"), t * 0.2)
                errors.succeeded(t * 0.2 + 0.1)

        self.assertEqual(log.opt.return_value.error.call_count, 1)
        self.assertEqual(log.info.call_count, 1)
        self.assertIn("recovered", log.info.call_args.args[0])

    def test_suppressed_recovery_is_logged_on_a_later_success(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            errors.failed(RuntimeError("a"), 0.0)
            errors.succeeded(0.5)  # recovered
            errors.failed(RuntimeError("b"), 60.0)
            errors.succeeded(60.2)  # 0.5초 기록 뒤 60초가 안 지나 미룬다
            errors.succeeded(60.4)
            self.assertEqual(log.info.call_count, 1)

            errors.succeeded(60.6)  # 60초가 지나면 이후 성공 사이클에서 남긴다
            errors.succeeded(70.0)  # 한 번만 남긴다

        self.assertEqual(log.info.call_count, 2)

    def test_other_error_kinds_in_between_are_counted_by_type(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            errors.failed(RuntimeError("A first"), 0.0)
            for t in range(1, 31):
                errors.failed(PermissionError("B other"), float(t))
            errors.succeeded(31.0)

        line = log.info.call_args.args[0]
        self.assertIn("PermissionErrorx30", line)
        self.assertIn("last: PermissionError: B other", line)

    def test_flush_reports_unreported_failures(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            errors.failed(RuntimeError("a"), 0.0)
            errors.failed(RuntimeError("a"), 1.0)
            errors.flush()
            errors.flush()

        log.error.assert_called_once()
        self.assertIn("+1 more failures", log.error.call_args.args[0])

    def test_success_without_failure_logs_nothing(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            errors.succeeded(0.0)

        log.info.assert_not_called()
        log.opt.assert_not_called()

    def test_clock_moved_back_reports_again(self):
        errors = repeated_error_log_module.RepeatedErrorLog("Capture failed")
        with patch("app.engine.repeated_error_log.logger") as log:
            errors.failed(RuntimeError("boom"), 1000.0)
            errors.failed(RuntimeError("boom"), 10.0)

        self.assertEqual(log.opt.return_value.error.call_count, 2)


class TestForceRelease(unittest.TestCase):
    def test_force_release_clears_tracked_keys(self):
        proc = _make_processor_stub()
        proc.pressed_keys = {"A", "B"}
        proc.pressed_key_codes = {"A": 65, "B": 66}

        proc._force_release_pressed_keys()

        self.assertEqual(proc.sim.release.call_count, 2)
        proc.sim.release.assert_any_call(65)
        proc.sim.release.assert_any_call(66)
        self.assertEqual(proc.pressed_keys, set())
        self.assertEqual(proc.pressed_key_codes, {})

    def test_stop_force_releases_after_join(self):
        proc = _make_processor_stub()
        proc.main_thread = MagicMock()
        proc.main_thread.is_alive.return_value = False
        proc.pressed_keys = {"A"}
        proc.pressed_key_codes = {"A": 65}

        KeystrokeProcessor.stop(proc)

        proc.sim.release.assert_called_once_with(65)
        self.assertEqual(proc.pressed_keys, set())

    def test_backend_close_failure_does_not_block_force_release(self):
        """close 예외가 force-release 를 막으면 키가 눌린 채 남는다."""
        proc = _make_processor_stub()
        proc.main_thread = MagicMock()
        proc.main_thread.is_alive.return_value = False
        proc.pressed_keys = {"A"}
        proc.pressed_key_codes = {"A": 65}
        backend = MagicMock()
        backend.close.side_effect = AttributeError("thread-local handles")
        proc._screen_backend = backend
        proc._backend_closers = []

        KeystrokeProcessor.stop(proc)

        backend.close.assert_called_once()
        proc.sim.release.assert_called_once_with(65)
        self.assertEqual(proc.pressed_keys, set())

    def test_force_release_retains_tracking_if_release_fails(self):
        proc = _make_processor_stub()
        proc.pressed_keys = {"A"}
        proc.pressed_key_codes = {"A": 65}
        proc.sim.release.side_effect = RuntimeError("os deny")

        proc._force_release_pressed_keys()

        proc.sim.release.assert_called_once_with(65)
        self.assertEqual(proc.pressed_keys, {"A"})
        self.assertEqual(proc.pressed_key_codes, {"A": 65})


class TestModificationKeySimRelease(unittest.IsolatedAsyncioTestCase):
    async def test_sim_key_releases_after_sleep(self):
        handler = ModificationKeyHandler(
            key_codes={"A": 65},
            default_press_times=(0.0, 0.0),
            mod_keys={},
            os_type="Darwin",
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())

        with patch("app.engine.modification_keys.asyncio.sleep", return_value=None):
            await handler._sim_key("shift", "A")

        handler.sim.press.assert_called_once_with(65)
        handler.sim.release.assert_called_once_with(65)

    async def test_sim_key_releases_if_sleep_fails(self):
        handler = ModificationKeyHandler(
            key_codes={"A": 65},
            default_press_times=(0.05, 0.05),
            mod_keys={},
            os_type="Darwin",
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())

        with patch(
            "app.engine.modification_keys.asyncio.sleep",
            side_effect=RuntimeError("sleep boom"),
        ):
            with self.assertRaises(RuntimeError):
                await handler._sim_key("shift", "A")

        handler.sim.press.assert_called_once_with(65)
        handler.sim.release.assert_called_once_with(65)

    async def test_sim_key_aborts_hold_on_term_event(self):
        term = threading.Event()
        handler = ModificationKeyHandler(
            key_codes={"A": 65},
            default_press_times=(1.0, 1.0),
            mod_keys={},
            os_type="Darwin",
            term_event=term,
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())
        sleep_calls = 0

        async def fake_sleep(_seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            term.set()

        with patch("app.engine.modification_keys.asyncio.sleep", side_effect=fake_sleep):
            await handler._sim_key("shift", "A")

        self.assertGreaterEqual(sleep_calls, 1)
        handler.sim.press.assert_called_once_with(65)
        handler.sim.release.assert_called_once_with(65)

    async def test_sim_key_tracks_pressed_keys_for_force_release(self):
        lock = threading.Lock()
        pressed_keys: set[str] = set()
        pressed_key_codes: dict[str, int] = {}
        handler = ModificationKeyHandler(
            key_codes={"A": 65},
            default_press_times=(0.0, 0.0),
            mod_keys={},
            os_type="Darwin",
            key_lock=lock,
            pressed_keys=pressed_keys,
            pressed_key_codes=pressed_key_codes,
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())

        with patch("app.engine.modification_keys.asyncio.sleep", return_value=None):
            await handler._sim_key("shift", "A")

        self.assertEqual(pressed_keys, set())
        self.assertEqual(pressed_key_codes, {})

    async def test_sim_key_keeps_tracking_when_release_fails(self):
        lock = threading.Lock()
        pressed_keys: set[str] = set()
        pressed_key_codes: dict[str, int] = {}
        handler = ModificationKeyHandler(
            key_codes={"A": 65},
            default_press_times=(0.0, 0.0),
            mod_keys={},
            os_type="Darwin",
            key_lock=lock,
            pressed_keys=pressed_keys,
            pressed_key_codes=pressed_key_codes,
        )
        handler.sim = SimpleNamespace(
            press=MagicMock(),
            release=MagicMock(side_effect=RuntimeError("release boom")),
        )

        with patch("app.engine.modification_keys.asyncio.sleep", return_value=None):
            await handler._sim_key("shift", "A")

        self.assertEqual(pressed_keys, {"A"})
        self.assertEqual(pressed_key_codes, {"A": 65})

    async def test_sim_key_allows_zero_keycode(self):
        handler = ModificationKeyHandler(
            key_codes={"A": 0},
            default_press_times=(0.0, 0.0),
            mod_keys={},
            os_type="Darwin",
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())

        with patch("app.engine.modification_keys.asyncio.sleep", return_value=None):
            await handler._sim_key("shift", "A")

        handler.sim.press.assert_called_once_with(0)
        handler.sim.release.assert_called_once_with(0)

    async def test_sim_key_honors_term_event_during_hold(self):
        term = threading.Event()
        handler = ModificationKeyHandler(
            key_codes={"A": 65},
            default_press_times=(1.0, 1.0),
            mod_keys={},
            os_type="Darwin",
            term_event=term,
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())
        term.set()

        started = __import__("asyncio").get_running_loop().time()
        await handler._sim_key("shift", "A")
        elapsed = __import__("asyncio").get_running_loop().time() - started

        self.assertLess(elapsed, 0.2)
        handler.sim.press.assert_called_once_with(65)
        handler.sim.release.assert_called_once_with(65)

    async def test_sim_key_keeps_modifier_when_include_modifier_is_true(self):
        handler = ModificationKeyHandler(
            key_codes={"V": 86, "Shift": 16},
            default_press_times=(0.0, 0.0),
            mod_keys={},
            os_type="Windows",
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())

        with patch("app.engine.modification_keys.asyncio.sleep", return_value=None):
            await handler._sim_key("shift", "V", include_modifier=True)

        handler.sim.press.assert_called_once_with(86)
        handler.sim.release.assert_called_once_with(86)

    async def test_sim_key_temporarily_releases_modifier_when_include_modifier_is_false(
        self,
    ):
        handler = ModificationKeyHandler(
            key_codes={"V": 86, "Shift": 16},
            default_press_times=(0.0, 0.0),
            mod_keys={},
            os_type="Windows",
        )
        handler.sim = SimpleNamespace(press=MagicMock(), release=MagicMock())

        with (
            patch("app.engine.modification_keys.asyncio.sleep", return_value=None),
            patch("app.engine.modification_keys.KeyUtils.mod_key_pressed", return_value=True),
        ):
            await handler._sim_key("shift", "V", include_modifier=False)

        self.assertEqual(
            handler.sim.release.call_args_list,
            [call(16), call(86)],
        )
        self.assertEqual(
            handler.sim.press.call_args_list,
            [call(86), call(16)],
        )


class TestProcessorStart(unittest.TestCase):
    def test_start_only_starts_main_thread(self):
        proc = KeystrokeProcessor.__new__(KeystrokeProcessor)
        proc.pid = None
        proc.main_thread = MagicMock()

        KeystrokeProcessor.start(proc)

        proc.main_thread.start.assert_called_once()


class TestTargetAliveCheck(unittest.TestCase):
    def _proc(self) -> KeystrokeProcessor:
        proc = KeystrokeProcessor.__new__(KeystrokeProcessor)
        proc.pid = 4321
        proc._on_target_lost = MagicMock()
        proc._last_alive_check = 0.0
        return proc

    @patch.object(processor_module.ProcessUtils, "is_process_alive", return_value=False)
    def test_reports_dead_target_at_most_once_per_interval(self, alive):
        proc = self._proc()

        proc._check_target_alive(10.0)
        proc._check_target_alive(10.5)
        proc._check_target_alive(11.1)

        self.assertEqual(proc._on_target_lost.call_args_list, [call(4321), call(4321)])
        self.assertEqual(alive.call_count, 2)

    @patch.object(processor_module.ProcessUtils, "is_process_alive", return_value=True)
    def test_alive_target_is_not_reported(self, _alive):
        proc = self._proc()

        proc._check_target_alive(10.0)

        proc._on_target_lost.assert_not_called()

    @patch.object(
        processor_module.ProcessUtils, "is_process_alive", side_effect=RuntimeError("x")
    )
    def test_check_failure_does_not_break_loop(self, _alive):
        proc = self._proc()

        proc._check_target_alive(10.0)

        proc._on_target_lost.assert_not_called()

    def test_without_callback_skips_check(self):
        proc = self._proc()
        proc._on_target_lost = None
        with patch.object(processor_module.ProcessUtils, "is_process_alive") as alive:
            proc._check_target_alive(10.0)
        alive.assert_not_called()


class TestWaitUsesMonotonicClock(unittest.IsolatedAsyncioTestCase):
    """벽시계(time.time)가 바뀌어도 키 누름·대기 시간이 늘거나 줄지 않는다."""

    async def test_waits_ignore_wall_clock(self):
        proc = _make_processor_stub()
        handler = ModificationKeyHandler.__new__(ModificationKeyHandler)
        handler.term_event = proc.term_event
        with patch(
            "app.engine.processor.time.time",
            side_effect=AssertionError("wall clock used"),
        ):
            await proc._wait_until_async(processor_module.time.monotonic() + 0.01)
            await handler._wait_hold_async(0.01)
            await proc._press_key_async({"name": "E", "key": "A"})

        proc.sim.press.assert_called_once_with(65)
        proc.sim.release.assert_called_once_with(65)


class TestAuditEngineRegressions(unittest.IsolatedAsyncioTestCase):
    def test_edge_region_checkpoint_alignment_and_negative_pixel_guard(self):
        from PIL import Image
        from app.engine.image_frame import ImageFrame

        img = Image.new("RGB", (40, 40), (10, 20, 30))
        img.putpixel((2, 2), (200, 100, 50))
        evt_model = EventModel(
            event_name="EdgeRegion",
            key_to_enter="A",
            match_mode="region",
            region_size=(20, 20),
            latest_position=(0, 0),
            clicked_position=(2, 2),
            held_screenshot=img,
            ref_pixel_value=(200, 100, 50),
        )
        proc = _make_processor_stub()
        proc.key_codes = {"A": 65}
        compiled = proc._init_event_data([evt_model])[0]
        # base_x = 2 - 10 = -8, x1 = 0 -> dx = 8
        self.assertTrue(all(pt["pos"][0] >= 8 and pt["pos"][1] >= 8 for pt in compiled["check_points"]))

        # 픽셀 모드 음수 좌표는 wrap-around 없이 False 반환
        frame = ImageFrame.from_rgb_image(img)
        neg_evt = {
            "name": "Neg",
            "mode": "pixel",
            "invert": False,
            "rel_x": -1,
            "rel_y": 0,
            "ref_bgr": (30, 20, 10),
        }
        self.assertFalse(proc._check_match(frame, neg_evt))

    async def test_stopped_event_blocks_press_even_after_term_event_cleared(self):
        proc = _make_processor_stub()
        proc._stopped = threading.Event()
        proc._stopped.set()
        proc.term_event.clear()
        await proc._press_key_async({"name": "E", "key": "A"})
        proc.sim.press.assert_not_called()

    def test_start_cooldown_propagates_to_duplicate_hexparty_dynamic_actions(self):
        from app.domain.hexparty import HexPartyAction

        action = HexPartyAction(source="HP", max_pct=80, unit_keys=(("party1", "F1"),))
        base1 = {
            "name": "Heal1",
            "mode": "none",
            "center_x": 0,
            "center_y": 0,
            "invert": False,
            "key": None,
            "dur": None,
            "rand": None,
            "cooldown_s": 1.0,
            "group": None,
            "priority": 0,
            "conds": {},
            "gconds": {},
            "hp_conds": [],
            "hp_action": action,
            "hp_unit_keys": {"party1": "F1"},
        }
        base2 = dict(base1, name="Heal2")
        proc = _make_processor_stub()
        proc.event_data_list = [base1, base2]
        proc._cooldown_until = {}
        resolved = dict(base1, key="F1", hp_selected_unit="party1")
        proc._start_cooldown(resolved, 2.0)
        self.assertIn("Heal1", proc._cooldown_until)
        self.assertIn("Heal2", proc._cooldown_until)

    async def test_target_then_skill_calls_are_serialized(self):
        import asyncio

        proc = _make_processor_stub()
        proc.key_codes = {"F1": 1, "F2": 2, "Q": 3}
        order: list[str] = []

        def record_press(code):
            order.append(f"d{code}")

        def record_release(code):
            order.append(f"u{code}")

        proc.sim.press.side_effect = record_press
        proc.sim.release.side_effect = record_release
        e1 = {"name": "A", "key": "Q", "target_key": "F1", "target_delay_s": 0.01, "dur": 10, "rand": None}
        e2 = {"name": "B", "key": "Q", "target_key": "F2", "target_delay_s": 0.01, "dur": 10, "rand": None}
        await asyncio.gather(proc._press_key_async(e1), proc._press_key_async(e2))
        # 두 번째 타겟 키가 첫 번째 스킬 키보다 먼저 눌리지 않아야 한다.
        self.assertIn(order, (["d1", "u1", "d3", "u3", "d2", "u2", "d3", "u3"], ["d2", "u2", "d3", "u3", "d1", "u1", "d3", "u3"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
