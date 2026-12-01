"""processor 게이지: 칸 수 읽기, 게이지 조건, 급감, 값 알림."""

import asyncio
import unittest
from unittest.mock import patch

from app.domain.models import EventModel, GaugeCondition
from tests.helpers import make_image_frame, make_processor_stub, set_frame_pixel

RED_RGB = (200, 10, 10)
RED_BGR = (10, 10, 200)


def _gauge_model(**kw) -> EventModel:
    base = dict(
        event_name="HP",
        latest_position=(100, 50),
        clicked_position=(0, 0),
        ref_pixel_value=RED_RGB,
        match_mode="gauge",
        execute_action=False,
        gauge_end_position=(190, 50),
        gauge_cells=10,
        gauge_drop_window_ms=1000,
        gauge_drop_cells=3,
    )
    base.update(kw)
    return EventModel(**base)


def _processor(events):
    proc = make_processor_stub()
    proc.key_codes = {"A": 0, "B": 1}
    proc.event_data_list = proc._init_event_data(events)
    return proc


def _bar(filled):
    """칸 10개(가로 10px 간격) 이미지. filled[i]가 True면 i번째 칸을 칠한다."""
    frame = make_image_frame(91, 1)
    for i, on in enumerate(filled):
        if on:
            set_frame_pixel(frame, i * 10, 0, RED_BGR)
    return frame


def _hp(n):
    return _bar([True] * n + [False] * (10 - n))


class TestGaugeEventData(unittest.TestCase):
    def test_gauge_event_data(self):
        proc = _processor([_gauge_model()])
        (evt,) = proc.event_data_list
        self.assertEqual(evt["mode"], "gauge")
        self.assertFalse(evt["exec"])
        self.assertEqual((evt["center_x"], evt["center_y"]), (100, 50))
        self.assertEqual((evt["region_w"], evt["region_h"]), (91, 1))
        self.assertEqual(evt["gauge_points"][:2], [(0, 0), (10, 0)])
        self.assertEqual(evt["gauge_bgr"], RED_BGR)
        self.assertEqual(
            proc._build_capture_rect(evt),
            {"top": 50, "left": 100, "width": 91, "height": 1},
        )

    def test_gauge_ignores_conditions_and_key(self):
        proc = _processor([_gauge_model(key_to_enter="A", conditions={"X": True})])
        (evt,) = proc.event_data_list
        self.assertEqual(evt["conds"], {})
        self.assertIsNone(evt["key"])


class TestGaugeRead(unittest.TestCase):
    def setUp(self):
        self.proc = _processor([_gauge_model()])
        self.evt = self.proc.event_data_list[0]

    def test_counts_contiguous_cells(self):
        for n in (0, 3, 10):
            self.assertEqual(self.proc._read_gauge(_hp(n), self.evt), n)

    def test_gap_is_unknown(self):
        self.assertIsNone(self.proc._read_gauge(_bar([True, False, True]), self.evt))

    def test_out_of_capture_is_unknown(self):
        self.assertIsNone(self.proc._read_gauge(make_image_frame(50, 1), self.evt))


class TestGaugeEmptyColor(unittest.TestCase):
    EMPTY_BGR = (90, 90, 90)

    def _bar_with_empty(self, filled, hidden=()):
        frame = make_image_frame(91, 1, (5, 5, 5))  # 게이지가 없으면 보이는 배경
        for i in range(10):
            if i in hidden:
                continue
            set_frame_pixel(frame, i * 10, 0, RED_BGR if i < filled else self.EMPTY_BGR)
        return frame

    def test_value_needs_fill_or_empty_color_on_every_cell(self):
        proc = _processor([_gauge_model(gauge_empty_value=(90, 90, 90))])
        evt = proc.event_data_list[0]
        self.assertEqual(evt["gauge_empty_bgr"], (90, 90, 90))
        self.assertEqual(proc._read_gauge(self._bar_with_empty(4), evt), 4)
        # 게이지가 사라짐(배경만 보임)·일부 가림 → 알 수 없음
        self.assertIsNone(proc._read_gauge(make_image_frame(91, 1, (5, 5, 5)), evt))
        self.assertIsNone(proc._read_gauge(self._bar_with_empty(8, hidden={6}), evt))

    def test_gauge_disappearing_is_not_a_drop(self):
        proc = _processor(
            [
                _gauge_model(gauge_empty_value=(90, 90, 90)),
                EventModel(
                    event_name="Emergency",
                    key_to_enter="A",
                    gauge_conditions={"HP": GaugeCondition(drop=True)},
                ),
                EventModel(
                    event_name="Potion",
                    key_to_enter="B",
                    gauge_conditions={"HP": GaugeCondition(max_cells=3)},
                ),
            ]
        )
        run = TestGaugeConditions._run
        clock = [10.0]
        with patch("app.engine.processor.time.monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(run(self, proc, self._bar_with_empty(10)), [])
            clock[0] += 0.2
            self.assertEqual(run(self, proc, make_image_frame(91, 1, (5, 5, 5))), [])
            self.assertIsNone(proc.gauge_values["HP"])
            clock[0] += 0.2
            self.assertEqual(run(self, proc, self._bar_with_empty(10)), [])

    def test_without_empty_color_disappearing_reads_zero(self):
        # 빈 칸 색이 없으면 예전처럼 사라진 게이지를 0으로 읽는다(문서화된 한계).
        proc = _processor([_gauge_model()])
        self.assertEqual(proc._read_gauge(make_image_frame(91, 1, (5, 5, 5)), proc.event_data_list[0]), 0)


class TestGaugeConditions(unittest.TestCase):
    def _run(self, proc, frame):
        pressed = []

        async def fake_press(evt, _states=None):
            pressed.append(evt["name"])

        with patch.object(proc, "_press_key_async", side_effect=fake_press):
            states = proc._evaluate_capture_group(frame, proc.event_data_list)
            asyncio.run(proc._apply_local_match_states(states))
        return pressed

    def test_range_condition_drives_action(self):
        proc = _processor(
            [
                _gauge_model(),
                EventModel(
                    event_name="Potion",
                    key_to_enter="A",
                    gauge_conditions={"HP": GaugeCondition(max_cells=3)},
                ),
            ]
        )
        self.assertEqual(self._run(proc, _hp(5)), [])
        self.assertEqual(self._run(proc, _hp(3)), ["Potion"])
        self.assertEqual(proc.gauge_values["HP"], 3)

    def test_unknown_value_blocks_every_condition(self):
        proc = _processor(
            [
                _gauge_model(),
                EventModel(
                    event_name="Calm",
                    key_to_enter="A",
                    gauge_conditions={"HP": GaugeCondition(drop=False)},
                ),
            ]
        )
        self.assertEqual(self._run(proc, _hp(8)), ["Calm"])
        self.assertEqual(self._run(proc, _bar([True, False, True])), [])
        self.assertIsNone(proc.gauge_values["HP"])

    def test_gauge_and_bool_conditions_are_anded(self):
        proc = _processor(
            [
                _gauge_model(),
                EventModel(event_name="Buff", execute_action=False, conditions={"Missing": True}),
                EventModel(
                    event_name="Heal",
                    key_to_enter="A",
                    conditions={"Buff": False},
                    gauge_conditions={"HP": GaugeCondition(min_cells=4, max_cells=6)},
                ),
            ]
        )
        self.assertEqual(self._run(proc, _hp(5)), ["Heal"])
        self.assertEqual(self._run(proc, _hp(7)), [])

    def test_bool_condition_on_a_gauge_never_matches(self):
        # 복사·직접 편집으로 bool 조건이 게이지에 걸려도 '읽힘 여부'로 판정하지 않는다.
        proc = _processor(
            [
                _gauge_model(),
                EventModel(event_name="NotHP", key_to_enter="A", conditions={"HP": False}),
                EventModel(event_name="IsHP", key_to_enter="B", conditions={"HP": True}),
            ]
        )
        self.assertEqual(self._run(proc, _hp(5)), [])
        self.assertEqual(self._run(proc, _bar([True, False, True])), [])

    def test_missing_gauge_never_matches(self):
        proc = _processor(
            [
                EventModel(
                    event_name="Potion",
                    key_to_enter="A",
                    gauge_conditions={"Nope": GaugeCondition(min_cells=0)},
                ),
            ]
        )
        self.assertEqual(self._run(proc, make_image_frame(1, 1)), [])

    def test_drop_action_wins_by_group_priority(self):
        proc = _processor(
            [
                _gauge_model(),
                EventModel(
                    event_name="Emergency",
                    key_to_enter="A",
                    group_id="g",
                    priority=0,
                    gauge_conditions={"HP": GaugeCondition(drop=True)},
                ),
                EventModel(
                    event_name="Potion",
                    key_to_enter="B",
                    group_id="g",
                    priority=1,
                    gauge_conditions={"HP": GaugeCondition(max_cells=3)},
                ),
            ]
        )
        clock = [100.0]
        with patch("app.engine.processor.time.monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(self._run(proc, _hp(9)), [])
            clock[0] += 0.4
            self.assertEqual(self._run(proc, _hp(3)), ["Emergency"])
            # 창(1초)이 지나면 급감이 끝나고 문턱값 동작이 실행된다.
            clock[0] += 1.1
            self.assertEqual(self._run(proc, _hp(3)), ["Potion"])


class TestGaugeDrop(unittest.TestCase):
    def setUp(self):
        self.proc = _processor([_gauge_model()])

    def _feed(self, t, value):
        self.proc._gauge_pending = {"HP": value}
        self.proc._commit_gauge_readings(t)
        return self.proc.gauge_dropping["HP"]

    def test_drop_within_window(self):
        self.assertFalse(self._feed(0.0, 10))
        self.assertFalse(self._feed(0.3, 9))
        self.assertTrue(self._feed(0.6, 7))
        # 창은 최고값(0.0초의 10) 기준이다. 그 값이 창에서 빠지면 급감도 끝난다.
        self.assertTrue(self._feed(0.95, 7))
        self.assertFalse(self._feed(1.05, 7))

    def test_slow_decline_is_not_drop(self):
        for i, value in enumerate((10, 9, 8, 7, 6)):
            self.assertFalse(self._feed(i * 0.6, value))

    def test_recovery_is_not_drop(self):
        self._feed(0.0, 2)
        self.assertFalse(self._feed(0.2, 9))

    def test_unknown_frame_clears_drop_and_is_not_recorded(self):
        self._feed(0.0, 10)
        self.assertTrue(self._feed(0.2, 6))
        self.assertFalse(self._feed(0.3, None))
        self.assertIsNone(self.proc.gauge_values["HP"])
        self.assertTrue(self._feed(0.4, 6))


class TestGaugeEmit(unittest.TestCase):
    def test_emits_only_on_change(self):
        received = []
        proc = _processor([_gauge_model(), _gauge_model(event_name="MP", gauge_cells=5)])
        proc._on_gauge_values = received.append
        for value in (7, 7, 6):
            proc._gauge_pending = {"HP": value}
            proc._commit_gauge_readings(0.0)
        self.assertEqual(
            received,
            [[("HP", 7, 10), ("MP", None, 5)], [("HP", 6, 10), ("MP", None, 5)]],
        )

    def test_unread_gauge_is_still_reported_as_unknown(self):
        # 화면 밖이라 캡처 그룹에서 빠진 게이지도 실행 창에 '?'로 보인다.
        received = []
        proc = _processor([_gauge_model()])
        proc._on_gauge_values = received.append
        proc._commit_gauge_readings(0.0)
        self.assertEqual(received, [[("HP", None, 10)]])

    def test_failed_cycle_discards_pending_readings(self):
        proc = _processor([_gauge_model()])
        proc._gauge_pending = {"HP": 4}
        proc.main_capture_groups = [{"rect": {}, "events": proc.event_data_list}]

        class _Backend:
            def grab(self, groups):
                return [None for _ in groups]

        self.assertIsNone(proc._capture_match_states(_Backend()))
        proc._commit_gauge_readings(0.0)
        self.assertEqual(proc.gauge_values, {})


if __name__ == "__main__":
    unittest.main()
