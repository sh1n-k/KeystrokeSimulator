import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import app.engine.screen_backend as sb
from app.engine.screen_backend import (
    MacStreamBackend,
    MssScreenBackend,
    NullScreenBackend,
    _handle_sample_buffer,
    _sck_classes,
    choose_mss_grab_strategy,
    create_screen_backend,
    frame_from_region,
    open_screen_backend,
    union_group_rects,
)
from tests.helpers import fill_frame_rect, make_image_frame, make_processor_stub


def _group(left: int, top: int, width: int, height: int, name: str = "A"):
    return {
        "rect": {"left": left, "top": top, "width": width, "height": height},
        "events": [
            {
                "name": name,
                "mode": "pixel",
                "rel_x": 0,
                "rel_y": 0,
                "invert": False,
                "ref_bgr": (1, 2, 3),
            }
        ],
    }


class TestUnionAndCrop(unittest.TestCase):
    def test_union_group_rects(self):
        union = union_group_rects(
            [_group(10, 20, 4, 2), _group(30, 18, 5, 8)]
        )
        self.assertEqual(union, {"left": 10, "top": 18, "width": 25, "height": 8})

    def test_region_copy_takes_only_the_requested_rect(self):
        stride = 20 * 4 + 12          # 패딩 있는 행
        src = bytearray(stride * 10)
        off = 2 * stride + 5 * 4
        src[off : off + 4] = b"\x09\x08\x07\xff"

        frame = frame_from_region(memoryview(src), stride, 5, 2, 3, 3)

        self.assertEqual(frame.width, 3)
        self.assertEqual(frame.row_stride, 3 * 4)
        self.assertEqual(frame.pixel_bgr(0, 0), (9, 8, 7))


class TestCreateScreenBackend(unittest.TestCase):
    def test_empty_groups_are_null(self):
        self.assertIsInstance(create_screen_backend([]), NullScreenBackend)

    def test_windows_uses_mss(self):
        self.assertIsInstance(
            create_screen_backend([_group(0, 0, 1, 1)], os_name="Windows"),
            MssScreenBackend,
        )

    def test_darwin_uses_scstream(self):
        self.assertIsInstance(
            create_screen_backend([_group(0, 0, 1, 1)], os_name="Darwin"),
            MacStreamBackend,
        )

    def test_large_union_still_uses_scstream(self):
        """macOS에서는 크기와 무관하게 mss로 내려가지 않는다."""
        self.assertIsInstance(
            create_screen_backend([_group(0, 0, 3440, 1440)], os_name="Darwin"),
            MacStreamBackend,
        )

    def test_failed_stream_open_returns_dead_backend(self):
        """mss로 대체하지 않고, 실행 루프가 다시 열 수 있도록 사망 상태로 준다."""
        _patch_quartz(self)
        with patch(
            "app.engine.screen_backend.MacStreamBackend.open",
            side_effect=RuntimeError("no permission"),
        ):
            backend = open_screen_backend([_group(1, 1, 2, 2)], os_name="Darwin")

        self.assertIsInstance(backend, MacStreamBackend)
        self.assertTrue(backend.is_dead())
        self.assertEqual(backend.grab([_group(1, 1, 2, 2)]), [None])

    def test_windows_open_failure_propagates(self):
        with patch.object(MssScreenBackend, "open", side_effect=OSError("nope")):
            with self.assertRaises(OSError):
                open_screen_backend([_group(1, 1, 2, 2)], os_name="Windows")


class TestMacStreamGrab(unittest.TestCase):
    def setUp(self) -> None:
        _patch_quartz(self)

    def test_grab_returns_none_before_first_frame(self):
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 4, "height": 4})
        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])

    def test_grab_copies_requested_rect_from_held_buffer(self):
        backend = MacStreamBackend({"left": 10, "top": 20, "width": 8, "height": 6})
        backend.buffer = object()
        wanted = make_image_frame(1, 1)
        fill_frame_rect(wanted, 0, 0, 1, 1, (4, 5, 6))
        groups = [_group(12, 21, 1, 1)]

        with patch(
            "app.engine.screen_backend.copy_rects", return_value=[wanted]
        ) as copier:
            cropped = backend.grab(groups)

        copier.assert_called_once_with(backend.buffer, backend.union, groups)
        assert cropped[0] is not None
        self.assertEqual(cropped[0].pixel_bgr(0, 0), (4, 5, 6))

    def test_grab_escalates_when_the_frame_is_unusable(self):
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        backend.buffer = object()

        with patch("app.engine.screen_backend.copy_rects", return_value=None):
            self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])

        self.assertIsNone(backend.buffer)
        self.assertLess(backend.frame_deadline - time.perf_counter(), 3.0)

    def test_static_screen_keeps_last_frame(self):
        """화면이 오래 정지하면 콜백 자체가 끊긴다. 그래도 마지막 프레임을 쓴다."""
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        backend.buffer = object()
        wanted = make_image_frame(1, 1)
        fill_frame_rect(wanted, 0, 0, 1, 1, (7, 7, 7))

        with patch("app.engine.screen_backend.copy_rects", return_value=[wanted]):
            grabbed = backend.grab([_group(0, 0, 1, 1)])

        assert grabbed[0] is not None
        self.assertEqual(grabbed[0].pixel_bgr(0, 0), (7, 7, 7))
        self.assertFalse(backend.is_dead())

    def test_dead_stream_returns_none(self):
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        backend.buffer = object()
        backend.mark_dead()
        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])
        self.assertTrue(backend.is_dead())
        self.assertIsNone(backend.buffer)

    def test_mss_and_null_backends_are_never_dead(self):
        self.assertFalse(MssScreenBackend().is_dead())
        self.assertFalse(NullScreenBackend().is_dead())


class TestProcessorCaptureStates(unittest.IsolatedAsyncioTestCase):
    def test_incomplete_capture_skips_cycle(self):
        proc = make_processor_stub()
        group = _group(0, 0, 2, 2, "Pix")
        proc.main_capture_groups = [group]
        backend = MagicMock()
        backend.grab.return_value = [None]

        states = proc._capture_match_states(backend)

        self.assertIsNone(states)
        backend.grab.assert_called_once_with([group])

    def test_partial_capture_skips_cycle(self):
        proc = make_processor_stub()
        first = _group(0, 0, 2, 2, "A")
        second = _group(50, 50, 2, 2, "B")
        proc.main_capture_groups = [first, second]
        backend = MagicMock()
        backend.grab.return_value = [make_image_frame(2, 2), None]

        self.assertIsNone(proc._capture_match_states(backend))

    def test_evaluates_available_frames(self):
        proc = make_processor_stub()
        group = _group(0, 0, 2, 2, "Pix")
        proc.main_capture_groups = [group]
        frame = make_image_frame(2, 2)
        fill_frame_rect(frame, 0, 0, 1, 1, (1, 2, 3))
        backend = MagicMock()
        backend.grab.return_value = [frame]

        states = proc._capture_match_states(backend)

        self.assertEqual(states, {"Pix": True})


class _FakeCoreMedia:
    """샘플 버퍼 상태/이미지 유무만 흉내내는 CoreMedia 대역."""

    def __init__(self, status, image=None):
        self._status = status
        self._image = image

    def CMSampleBufferGetSampleAttachmentsArray(self, _sbuf, _create):
        if self._status is None:
            return None
        return [{"status": self._status}]

    def CMSampleBufferGetImageBuffer(self, _sbuf):
        return self._image


class _FakeQuartz:
    """retain/release만 흉내낸다. 유닛 테스트는 실제 픽셀 버퍼를 쓰지 않는다."""

    @staticmethod
    def CVPixelBufferRetain(buffer):
        return buffer

    @staticmethod
    def CVPixelBufferRelease(buffer):
        return None


def _patch_quartz(case):
    real = sb._framework

    def fake(name):
        return _FakeQuartz if name == "Quartz" else real(name)

    patcher = patch("app.engine.screen_backend._framework", side_effect=fake)
    patcher.start()
    case.addCleanup(patcher.stop)


def _live_backend(buffer=None):
    backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
    backend.buffer = buffer
    backend.frame_deadline = 0.0 if buffer is not None else time.perf_counter() + 2.0
    return backend


class TestSampleBufferStatus(unittest.TestCase):
    def setUp(self) -> None:
        _patch_quartz(self)

    def test_idle_status_keeps_last_frame(self):
        frame = make_image_frame(2, 2)
        backend = _live_backend(frame)

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(1), "status")

        self.assertIs(backend.buffer, frame)
        self.assertEqual(backend.frame_deadline, 0.0)

    def test_blank_status_drops_frame_without_escalating(self):
        """잠금 화면·슬립은 스스로 복구되므로 사망 승격 대상이 아니다."""
        backend = _live_backend(object())

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")

        self.assertIsNone(backend.buffer)
        # 짧은 fault 기한이 아니라 넉넉한 blank 기한이 걸려야 한다.
        self.assertGreater(backend.frame_deadline - time.perf_counter(), 60.0)
        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])
        self.assertFalse(backend.is_dead())

    def test_suspended_status_drops_frame_without_escalating(self):
        backend = _live_backend(object())

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(3), "status")

        self.assertIsNone(backend.buffer)
        self.assertGreater(backend.frame_deadline - time.perf_counter(), 60.0)
        self.assertFalse(backend.is_dead())

    def test_content_returns_after_blank(self):
        backend = _live_backend(object())
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
        restored = make_image_frame(2, 2)
        fill_frame_rect(restored, 0, 0, 1, 1, (3, 3, 3))

        image = object()
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(0, image=image), "status")

        self.assertIs(backend.buffer, image)
        self.assertEqual(backend.frame_gap, "")
        self.assertEqual(backend.frame_deadline, 0.0)

    def test_stopped_status_marks_dead(self):
        backend = _live_backend(object())

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(5), "status")

        self.assertTrue(backend.is_dead())

    def test_complete_status_holds_the_buffer(self):
        backend = _live_backend()
        image = object()

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(0, image=image), "status")

        self.assertIs(backend.buffer, image)
        self.assertEqual(backend.frame_deadline, 0.0)

    def test_frame_after_death_is_discarded(self):
        backend = _live_backend()
        backend.mark_dead()

        _handle_sample_buffer(
            backend, object(), _FakeCoreMedia(0, image=object()), "status"
        )

        self.assertIsNone(backend.buffer)

    def test_missing_status_falls_back_to_image_presence(self):
        frame = make_image_frame(2, 2)
        backend = _live_backend(frame)

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(None), "status")

        self.assertIs(backend.buffer, frame)

    def test_screenless_only_profile_has_no_capture_groups(self):
        proc = make_processor_stub()
        proc.main_capture_groups = []
        backend = MagicMock()
        backend.grab.return_value = []

        self.assertEqual(proc._capture_match_states(backend), {})

    def test_repeated_fault_keeps_first_stall_timestamp(self):
        backend = _live_backend(object())
        backend.drop_frame(fault=True)
        first = backend.frame_deadline
        backend.drop_frame(fault=True)

        self.assertEqual(backend.frame_deadline, first)

    @unittest.skipUnless(
        sys.platform == "darwin",
        "SCStream output class requires macOS frameworks",
    )
    def test_callback_exception_drops_stale_frame(self):
        classes = _sck_classes()
        output = classes["output"].alloc().init()
        backend = _live_backend(object())
        output.backend = backend

        with patch(
            "app.engine.screen_backend._handle_sample_buffer",
            side_effect=RuntimeError("boom"),
        ):
            output.stream_didOutputSampleBuffer_ofType_(None, object(), 0)

        self.assertIsNone(backend.buffer)
        self.assertGreater(backend.frame_deadline, 0.0)

    @unittest.skipUnless(
        sys.platform == "darwin",
        "SCStream output class requires macOS frameworks",
    )
    def test_callback_exception_does_not_escape(self):
        """처리도, 프레임 버리기도 실패해도 예외가 콜백 밖으로 나가지 않는다."""
        classes = _sck_classes()
        output = classes["output"].alloc().init()
        broken = MagicMock()
        broken.drop_frame.side_effect = RuntimeError("drop failed")
        output.backend = broken

        # 진짜 CoreMedia에 가짜 샘플 버퍼를 넘기면 메모리를 잘못 읽어 가끔
        # 세그폴트가 난다. 처리 함수는 바꿔 끼운다.
        with patch(
            "app.engine.screen_backend._handle_sample_buffer",
            side_effect=RuntimeError("boom"),
        ):
            output.stream_didOutputSampleBuffer_ofType_(None, object(), 0)

        broken.drop_frame.assert_called_once_with(fault=True)


class TestStallEscalation(unittest.TestCase):
    def setUp(self) -> None:
        _patch_quartz(self)

    def test_missing_frame_eventually_marks_dead(self):
        """기동 후든 도중이든, 쓸 수 있는 프레임이 없는 채 기한을 넘기면 승격."""
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        backend.frame_deadline = time.perf_counter() - 1.0

        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])
        self.assertTrue(backend.is_dead())

    def test_callback_silence_alone_never_marks_dead(self):
        """콜백 침묵은 정상이다(정지 화면에서 30초 넘게 끊기는 것을 실측)."""
        backend = _live_backend(object())
        wanted = [make_image_frame(1, 1)]

        with patch("app.engine.screen_backend.copy_rects", return_value=wanted):
            for _ in range(5):
                self.assertIsNotNone(backend.grab([_group(0, 0, 1, 1)])[0])

        self.assertFalse(backend.is_dead())

    def test_repeated_blank_does_not_extend_deadline(self):
        """blank 기한은 진입 시 한 번만 건다. 매번 연장하면 탈출구가 없다."""
        backend = _live_backend(object())
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
        first = backend.frame_deadline

        for _ in range(3):
            _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")

        self.assertEqual(backend.frame_deadline, first)
        self.assertFalse(backend.is_dead())

    def test_blank_does_not_extend_fault_deadline(self):
        """Blank와 고장이 번갈아 와도 기한이 무한 연장되면 안 된다."""
        backend = _live_backend(object())
        backend.drop_frame(fault=True)
        fault_deadline = backend.frame_deadline

        for _ in range(3):
            _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
            backend.drop_frame(fault=True)

        self.assertEqual(backend.frame_deadline, fault_deadline)
        self.assertEqual(backend.frame_gap, "fault")

    def test_startup_deadline_is_replaced_by_blank(self):
        """잠금 화면에서 기동하면 open()의 2초 기한이 blank 기한으로 바뀐다."""
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        backend.frame_deadline = time.perf_counter() + 2.0

        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")

        self.assertGreater(backend.frame_deadline - time.perf_counter(), 60.0)

    def test_startup_deadline_does_not_override_blank(self):
        """Blank가 기동 완료보다 먼저 도착해도 2초 기한으로 깎이면 안 된다."""
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
        blank_deadline = backend.frame_deadline

        backend._arm_initial_deadline()

        self.assertEqual(backend.frame_deadline, blank_deadline)

    def test_startup_deadline_is_armed_without_blank(self):
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})

        backend._arm_initial_deadline()

        gap = backend.frame_deadline - time.perf_counter()
        self.assertTrue(0.0 < gap <= 2.0, gap)

    def test_fault_during_blank_shortens_deadline(self):
        """잠금 중 고장이 나면 90초를 기다리지 않고 짧은 기한으로 당긴다."""
        backend = _live_backend(object())
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
        self.assertGreater(backend.frame_deadline - time.perf_counter(), 60.0)

        backend.drop_frame(fault=True)

        self.assertLess(backend.frame_deadline - time.perf_counter(), 3.0)
        self.assertEqual(backend.frame_gap, "fault")

    def test_persistent_blank_eventually_marks_dead(self):
        """복구되지 않는 잠금 상태에서 빠져나올 수 있어야 한다(재기동으로)."""
        backend = _live_backend(object())
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
        backend.frame_deadline = time.perf_counter() - 1.0

        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])
        self.assertTrue(backend.is_dead())

    def test_complete_frame_clears_blank_state(self):
        backend = _live_backend(object())
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")
        self.assertEqual(backend.frame_gap, "blank")

        with patch(
            "app.engine.screen_backend.copy_rects",
            return_value=[make_image_frame(2, 2)],
        ):
            _handle_sample_buffer(
                backend, object(), _FakeCoreMedia(0, image=object()), "status"
            )

        self.assertEqual(backend.frame_gap, "")
        self.assertEqual(backend.frame_deadline, 0.0)

    def test_fresh_backend_is_not_immediately_dead(self):
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])
        self.assertFalse(backend.is_dead())

    def test_blank_within_deadline_does_not_mark_dead(self):
        backend = _live_backend(object())
        _handle_sample_buffer(backend, object(), _FakeCoreMedia(2), "status")

        self.assertEqual(backend.grab([_group(0, 0, 1, 1)]), [None])
        self.assertFalse(backend.is_dead())


class TestOffscreenCaptureRects(unittest.TestCase):
    """화면 밖 좌표가 프로필 전체를 죽이면 안 된다."""

    def _proc(self, events):
        proc = make_processor_stub(events)
        return proc

    def test_windows_keeps_global_coordinates(self):
        """화면 밖 거부는 SCStream 제약이다. mss 는 전역 좌표를 그대로 잡는다."""
        proc = make_processor_stub()
        proc.os_type = "Windows"
        far = {
            "name": "SECOND_MONITOR", "mode": "pixel", "invert": False, "key": None,
            "center_x": 4000, "center_y": 300, "dur": None, "rand": None,
            "exec": False, "group": None, "priority": 1, "conds": {},
            "runtime_toggle_member": False, "region_w": 1, "region_h": 1,
            "rel_x": 0, "rel_y": 0,
        }

        with patch(
            "app.engine.processor.MonitorUtils.get_primary_size",
            return_value=(1000, 800),
        ) as size:
            groups = proc._build_capture_groups([far])

        size.assert_not_called()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["rect"]["left"], 4000)

    def test_offscreen_event_is_dropped_not_fatal(self):
        proc = make_processor_stub()
        proc.os_type = "Darwin"
        good = {
            "name": "GOOD", "mode": "pixel", "invert": False, "key": None,
            "center_x": 100, "center_y": 100, "dur": None, "rand": None,
            "exec": False, "group": None, "priority": 1, "conds": {},
            "runtime_toggle_member": False, "region_w": 1, "region_h": 1,
            "rel_x": 0, "rel_y": 0,
        }
        offscreen = dict(good, name="OFFSCREEN", center_x=-50, center_y=-50)

        with patch(
            "app.engine.processor.MonitorUtils.get_primary_size",
            return_value=(1000, 800),
        ):
            groups = proc._build_capture_groups([good, offscreen])

        names = [e["name"] for g in groups for e in g["events"]]
        self.assertEqual(names, ["GOOD"])
        for g in groups:
            r = g["rect"]
            self.assertGreaterEqual(r["left"], 0)
            self.assertGreaterEqual(r["top"], 0)

    def test_edge_region_is_clamped_into_the_screen(self):
        proc = make_processor_stub()
        proc.os_type = "Darwin"
        edge = {
            "name": "EDGE", "mode": "region", "invert": False, "key": None,
            "center_x": 10, "center_y": 10, "dur": None, "rand": None,
            "exec": False, "group": None, "priority": 1, "conds": {},
            "runtime_toggle_member": False, "region_w": 100, "region_h": 100,
            "rel_x": 0, "rel_y": 0,
        }

        with patch(
            "app.engine.processor.MonitorUtils.get_primary_size",
            return_value=(1000, 800),
        ):
            groups = proc._build_capture_groups([edge])

        self.assertEqual(len(groups), 1)
        rect = groups[0]["rect"]
        self.assertEqual(rect["left"], 0)
        self.assertEqual(rect["top"], 0)
        self.assertLessEqual(rect["left"] + rect["width"], 1000)
        self.assertLessEqual(rect["top"] + rect["height"], 800)


class TestDeadBackendRecovery(unittest.TestCase):
    def _stub(self):
        proc = make_processor_stub()
        proc._screen_backend = None
        proc._backend_retry_failed = False
        proc._last_backend_retry = 0.0
        proc._backend_closers = []
        proc.term_event = threading.Event()
        proc._stopped = threading.Event()
        proc.main_capture_groups = [_group(0, 0, 2, 2)]
        return proc

    def test_dead_backend_is_reopened(self):
        proc = self._stub()
        dead = MagicMock()
        fresh = MagicMock()

        with patch(
            "app.engine.processor.create_screen_backend", return_value=fresh
        ) as reopen:
            replacement = proc._replace_dead_backend(dead)

        reopen.assert_called_once_with(proc.main_capture_groups)
        fresh.open.assert_called_once()
        self.assertIs(replacement, fresh)
        self.assertIs(proc._screen_backend, fresh)
        # close는 데몬 스레드로 분리되므로 기다린 뒤 확인한다.
        proc._join_backend_closers()
        dead.close.assert_called_once()

    def test_retry_is_throttled(self):
        """원인이 지속되는 동안 매 사이클 다시 열지 않는다."""
        proc = self._stub()

        with patch(
            "app.engine.processor.create_screen_backend", return_value=MagicMock()
        ) as reopen:
            proc._replace_dead_backend(MagicMock())
            for _ in range(5):
                proc._replace_dead_backend(MagicMock())

        self.assertEqual(reopen.call_count, 1)
        proc._join_backend_closers()

    def test_retry_interval_starts_after_the_attempt(self):
        """실패 경로가 수 초 걸려도 루프가 open() 안에 갇히면 안 된다."""
        proc = self._stub()

        def slow_fail(_groups):
            proc._last_backend_retry -= 10.0   # open()이 오래 걸린 상황
            raise OSError("slow failure")

        with patch(
            "app.engine.processor.create_screen_backend", side_effect=slow_fail
        ) as reopen:
            proc._replace_dead_backend(MagicMock())
            proc._replace_dead_backend(MagicMock())

        self.assertEqual(reopen.call_count, 1)

    def test_retry_resumes_after_interval(self):
        proc = self._stub()

        with patch(
            "app.engine.processor.create_screen_backend", return_value=MagicMock()
        ) as reopen:
            proc._replace_dead_backend(MagicMock())
            proc._last_backend_retry -= proc.BACKEND_RETRY_INTERVAL_S + 1.0
            proc._replace_dead_backend(MagicMock())

        self.assertEqual(reopen.call_count, 2)
        proc._join_backend_closers()

    def test_failed_reopen_keeps_old_backend_and_logs_once(self):
        proc = self._stub()
        dead = MagicMock()

        with patch(
            "app.engine.processor.create_screen_backend", side_effect=OSError("nope")
        ):
            self.assertIs(proc._replace_dead_backend(dead), dead)
            self.assertTrue(proc._backend_retry_failed)
            proc._last_backend_retry -= proc.BACKEND_RETRY_INTERVAL_S + 1.0
            self.assertIs(proc._replace_dead_backend(dead), dead)

        dead.close.assert_not_called()

    def test_shutdown_does_not_reopen_backend(self):
        proc = self._stub()
        proc.term_event.set()
        self._assert_no_reopen(proc)

    def test_own_stop_survives_shared_event_reset(self):
        """앱이 재시작하며 term_event를 clear해도 멈춘 프로세서는 되살아나면 안 된다."""
        proc = self._stub()
        proc._stopped.set()
        proc.term_event.clear()
        self._assert_no_reopen(proc)

    def _assert_no_reopen(self, proc):
        dead = MagicMock()

        with patch("app.engine.processor.create_screen_backend") as reopen:
            self.assertIs(proc._replace_dead_backend(dead), dead)

        reopen.assert_not_called()
        dead.close.assert_not_called()

    def test_replacement_is_discarded_when_stopping(self):
        """여는 사이에 중지되면 새 백엔드를 남기지 않는다."""
        proc = self._stub()
        dead = MagicMock()
        fresh = MagicMock()

        def opening(_groups):
            proc.term_event.set()
            return fresh

        with patch("app.engine.processor.create_screen_backend", side_effect=opening):
            replacement = proc._replace_dead_backend(dead)

        self.assertIs(replacement, dead)
        fresh.close.assert_called_once()
        self.assertIsNone(proc._screen_backend)

    def test_consecutive_replacements_close_every_backend(self):
        proc = self._stub()
        first_dead = MagicMock()
        second_dead = MagicMock()

        with patch("app.engine.processor.create_screen_backend", return_value=MagicMock()):
            proc._replace_dead_backend(first_dead)
            proc._last_backend_retry -= proc.BACKEND_RETRY_INTERVAL_S + 1.0
            proc._replace_dead_backend(second_dead)

        proc._join_backend_closers()
        first_dead.close.assert_called_once()
        second_dead.close.assert_called_once()
        self.assertEqual(proc._backend_closers, [])

    def test_replacement_does_not_wait_for_previous_closer(self):
        """연속 교체에서 이전 close를 기다리면 눌린 키가 그만큼 늘어진다."""
        proc = self._stub()
        release = threading.Event()
        slow = MagicMock()
        slow.close.side_effect = lambda: release.wait(5.0)

        with patch("app.engine.processor.create_screen_backend", return_value=MagicMock()):
            proc._replace_dead_backend(slow)
            proc._last_backend_retry -= proc.BACKEND_RETRY_INTERVAL_S + 1.0
            started = time.perf_counter()
            proc._replace_dead_backend(MagicMock())
            elapsed = time.perf_counter() - started

        release.set()
        proc._join_backend_closers()
        self.assertLess(elapsed, 0.5, elapsed)


class TestCopyPixelbufferScale(unittest.TestCase):
    def test_buffer_view_is_zero_copy_slice(self):
        from app.engine.screen_backend import _buffer_view

        data = bytearray(range(16))
        view = _buffer_view(data, 8)
        self.assertEqual(list(view), list(range(8)))
        data[0] = 200
        self.assertEqual(view[0], 200)

    def test_padded_rows_unpacked(self):
        width, height, stride = 2, 2, 16
        src = bytearray(stride * height)
        src[0:4] = b"\x01\x02\x03\xff"
        src[4:8] = b"\x04\x05\x06\xff"
        src[stride : stride + 4] = b"\x07\x08\x09\xff"
        src[stride + 4 : stride + 8] = b"\x0a\x0b\x0c\xff"

        frame = frame_from_region(memoryview(src), stride, 0, 0, width, height)

        self.assertEqual(frame.pixel_bgr(0, 0), (1, 2, 3))
        self.assertEqual(frame.pixel_bgr(1, 1), (10, 11, 12))
        self.assertEqual(frame.row_stride, width * 4)

    def test_region_offset_is_applied(self):
        stride = 32
        src = bytearray(stride * 4)
        off = 3 * stride + 2 * 4
        src[off : off + 4] = b"\x11\x22\x33\xff"

        frame = frame_from_region(memoryview(src), stride, 2, 3, 1, 1)

        self.assertEqual(frame.pixel_bgr(0, 0), (17, 34, 51))


class TestMssGrabImportsImageFrame(unittest.TestCase):
    def test_grab_returns_screenshot_frame(self):
        backend = MssScreenBackend()
        fake_shot = MagicMock()
        fake_shot.width = 1
        fake_shot.height = 1
        fake_shot.raw = bytearray(b"\x09\x08\x07\xff")
        fake_sct = MagicMock()
        fake_sct.grab.return_value = fake_shot
        backend._sct = fake_sct

        frames = backend.grab([_group(3, 4, 1, 1)])

        self.assertEqual(len(frames), 1)
        assert frames[0] is not None
        self.assertEqual(frames[0].pixel_bgr(0, 0), (9, 8, 7))
        fake_sct.grab.assert_called_once_with(
            {"left": 3, "top": 4, "width": 1, "height": 1}
        )


class TestChooseMssGrabStrategy(unittest.TestCase):
    def test_uncalibrated_or_single_group_uses_per_group(self):
        self.assertEqual(choose_mss_grab_strategy(1, 7.0, 35.0), "per_group")
        self.assertEqual(choose_mss_grab_strategy(10, None, 35.0), "per_group")
        self.assertEqual(choose_mss_grab_strategy(10, 7.0, None), "per_group")

    def test_dual_cluster_style_prefers_per_group(self):
        self.assertEqual(choose_mss_grab_strategy(2, 7.0, 35.0), "per_group")

    def test_many_groups_prefers_union_crop(self):
        self.assertEqual(choose_mss_grab_strategy(10, 7.0, 35.0), "union_crop")

    def test_near_margin_prefers_per_group(self):
        # N*C = 5*7=35, U_full*1.05=36.75 → still per_group
        self.assertEqual(choose_mss_grab_strategy(5, 7.0, 35.0), "per_group")
        # N*C = 6*7=42 > 36.75 → union
        self.assertEqual(choose_mss_grab_strategy(6, 7.0, 35.0), "union_crop")


class TestMssAdaptiveGrab(unittest.TestCase):
    def test_uncalibrated_many_groups_still_per_group(self):
        backend = MssScreenBackend()
        # Skip lazy calib so this asserts the unset-cost fallback path only.
        backend._calibration_attempted = True
        fake_sct = MagicMock()
        fake_sct.grab.side_effect = [
            MagicMock(width=1, height=1, raw=bytearray(b"\x01\x02\x03\xff")),
            MagicMock(width=1, height=1, raw=bytearray(b"\x04\x05\x06\xff")),
        ]
        backend._sct = fake_sct

        frames = backend.grab([_group(0, 0, 1, 1), _group(10, 10, 1, 1)])

        self.assertEqual(len(frames), 2)
        self.assertEqual(fake_sct.grab.call_count, 2)

    def test_calibrated_many_groups_uses_one_union_grab(self):
        backend = MssScreenBackend()
        backend._call_cost_ms = 7.0
        backend._full_cost_ms = 35.0
        backend._calibration_attempted = True
        # 10x1 BGRA strip; groups at x=0..9
        width = 10
        raw = bytearray(width * 1 * 4)
        for x in range(width):
            raw[x * 4 : x * 4 + 4] = bytes((x, x + 1, x + 2, 255))
        fake_sct = MagicMock()
        fake_sct.grab.return_value = MagicMock(width=width, height=1, raw=raw)
        backend._sct = fake_sct

        groups = [_group(x, 0, 1, 1, f"p{x}") for x in range(width)]
        frames = backend.grab(groups)

        fake_sct.grab.assert_called_once_with(
            {"left": 0, "top": 0, "width": width, "height": 1}
        )
        self.assertEqual(len(frames), width)
        assert frames[0] is not None and frames[9] is not None
        self.assertEqual(frames[0].pixel_bgr(0, 0), (0, 1, 2))
        self.assertEqual(frames[9].pixel_bgr(0, 0), (9, 10, 11))

    def test_union_and_per_group_match_same_pixels(self):
        backend = MssScreenBackend()
        backend._call_cost_ms = 7.0
        backend._full_cost_ms = 35.0
        backend._calibration_attempted = True
        width, height = 10, 1
        raw = bytearray(width * height * 4)
        for x in range(width):
            raw[x * 4 : x * 4 + 4] = bytes((x, 20, 30, 255))

        def grab_rect(rect):
            left, top, w, h = rect["left"], rect["top"], rect["width"], rect["height"]
            out = bytearray(w * h * 4)
            for y in range(h):
                for x in range(w):
                    src = ((top + y) * width + (left + x)) * 4
                    dst = (y * w + x) * 4
                    out[dst : dst + 4] = raw[src : src + 4]
            return MagicMock(width=w, height=h, raw=out)

        groups = [_group(x, 0, 1, 1, f"p{x}") for x in range(width)]
        fake_sct = MagicMock()
        fake_sct.grab.side_effect = grab_rect
        backend._sct = fake_sct

        union_frames = backend.grab(groups)
        self.assertEqual(fake_sct.grab.call_count, 1)

        backend._call_cost_ms = None  # force per_group; do not re-calibrate
        fake_sct.reset_mock()
        fake_sct.grab.side_effect = grab_rect
        per_frames = backend.grab(groups)
        self.assertEqual(fake_sct.grab.call_count, width)

        for u_frame, p_frame in zip(union_frames, per_frames, strict=True):
            assert u_frame is not None and p_frame is not None
            self.assertEqual(u_frame.pixel_bgr(0, 0), p_frame.pixel_bgr(0, 0))

    def test_single_group_grab_skips_calibration(self):
        backend = MssScreenBackend()
        fake_sct = MagicMock()
        fake_sct.grab.return_value = MagicMock(
            width=1, height=1, raw=bytearray(b"\x01\x02\x03\xff")
        )
        backend._sct = fake_sct

        backend.grab([_group(0, 0, 1, 1)])

        self.assertFalse(backend._calibration_attempted)
        self.assertEqual(fake_sct.grab.call_count, 1)

    def test_multi_group_grab_calibrates_once_then_unions(self):
        backend = MssScreenBackend()
        width = 10
        raw = bytearray(width * 4)
        for x in range(width):
            raw[x * 4 : x * 4 + 4] = bytes((x, 1, 2, 255))
        calls: list[dict[str, int]] = []

        def grab_rect(rect):
            calls.append(dict(rect))
            # Calibration probes: 1x1 and full screen — return matching sizes.
            w, h = rect["width"], rect["height"]
            if w == 1 and h == 1:
                return MagicMock(width=1, height=1, raw=bytearray(b"\x00\x00\x00\xff"))
            if w * h > width:
                return MagicMock(
                    width=w, height=h, raw=bytearray(w * h * 4)
                )
            return MagicMock(width=width, height=1, raw=raw)

        fake_sct = MagicMock()
        fake_sct.grab.side_effect = grab_rect
        backend._sct = fake_sct
        # Pre-set costs so after first calibrate attempt we still control strategy;
        # instead drive calibrate via attempted flag with injected costs after.
        backend._calibration_attempted = False

        with patch.object(
            backend,
            "_calibrate_grab_costs",
            side_effect=lambda: (
                setattr(backend, "_calibration_attempted", True),
                setattr(backend, "_call_cost_ms", 7.0),
                setattr(backend, "_full_cost_ms", 35.0),
            ),
        ) as calibrate:
            groups = [_group(x, 0, 1, 1, f"p{x}") for x in range(width)]
            frames = backend.grab(groups)
            calibrate.assert_called_once()
            backend.grab(groups)
            calibrate.assert_called_once()

        self.assertEqual(len(frames), width)
        # After costs are set, only one union grab per call (no calib grabs).
        union_calls = [
            c for c in calls if c.get("width") == width and c.get("height") == 1
        ]
        self.assertGreaterEqual(len(union_calls), 1)

    def test_calibration_failure_leaves_costs_unset(self):
        backend = MssScreenBackend()
        fake_sct = MagicMock()
        fake_sct.grab.side_effect = RuntimeError("nope")
        backend._sct = fake_sct
        backend._calibrate_grab_costs()
        self.assertTrue(backend._calibration_attempted)
        self.assertIsNone(backend._call_cost_ms)
        self.assertIsNone(backend._full_cost_ms)

    def test_failed_calibration_then_grab_stays_per_group(self):
        backend = MssScreenBackend()
        backend._calibration_attempted = True
        backend._call_cost_ms = None
        backend._full_cost_ms = None
        fake_sct = MagicMock()
        fake_sct.grab.side_effect = [
            MagicMock(width=1, height=1, raw=bytearray(b"\x01\x02\x03\xff")),
            MagicMock(width=1, height=1, raw=bytearray(b"\x04\x05\x06\xff")),
            MagicMock(width=1, height=1, raw=bytearray(b"\x07\x08\x09\xff")),
            MagicMock(width=1, height=1, raw=bytearray(b"\x0a\x0b\x0c\xff")),
        ]
        backend._sct = fake_sct

        backend.grab([_group(0, 0, 1, 1), _group(5, 5, 1, 1)])
        backend.grab([_group(0, 0, 1, 1), _group(5, 5, 1, 1)])

        self.assertEqual(fake_sct.grab.call_count, 4)
        self.assertIsNone(backend._call_cost_ms)

    def test_union_crop_out_of_bounds_returns_none(self):
        backend = MssScreenBackend()
        # Force union_crop even with N=2 (2*20 > 35*1.05).
        backend._call_cost_ms = 20.0
        backend._full_cost_ms = 35.0
        backend._calibration_attempted = True
        # Union grab returns a buffer smaller than the group extents.
        fake_sct = MagicMock()
        fake_sct.grab.return_value = MagicMock(
            width=2, height=1, raw=bytearray(b"\x01\x02\x03\xff\x04\x05\x06\xff")
        )
        backend._sct = fake_sct

        frames = backend.grab([_group(0, 0, 1, 1), _group(5, 0, 1, 1)])

        self.assertEqual(len(frames), 2)
        assert frames[0] is not None
        self.assertIsNone(frames[1])
        fake_sct.grab.assert_called_once()


class TestAuditBackendRegressions(unittest.TestCase):
    def test_close_rejects_late_hold_buffer_and_marks_dead(self):
        _patch_quartz(self)
        backend = MacStreamBackend({"left": 0, "top": 0, "width": 2, "height": 2})
        backend.close()
        self.assertTrue(backend.is_dead())
        backend.hold_buffer(object())
        self.assertIsNone(backend.buffer)

    def test_wait_shareable_reports_error_key_even_when_content_none(self):
        class _FakeSck:
            class SCShareableContent:
                @staticmethod
                def getShareableContentWithCompletionHandler_(cb):
                    cb(None, "permission denied")

        with (
            patch("app.engine.screen_backend._framework", return_value=_FakeSck),
            patch("app.engine.screen_backend._pump"),
        ):
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                sb._wait_shareable(0.5)

    def test_grab_rect_exits_early_for_dead_backend(self):
        from app.engine.screen_probe import grab_rect

        dead = MagicMock()
        dead.is_dead.return_value = True
        result = grab_rect(
            {"left": 0, "top": 0, "width": 2, "height": 2},
            timeout_s=2.0,
            opener=lambda _groups: dead,
        )
        self.assertIsNone(result)
        dead.grab.assert_not_called()
        dead.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
