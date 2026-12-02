import unittest

from app.domain.gauge import (
    count_filled_cells,
    drop_detected,
    gauge_cell_points,
    gauge_condition_matches,
    gauge_condition_text,
    gauge_condition_valid,
    gauge_start_position,
    gauge_value_text,
)
from app.domain.models import EventModel, GaugeCondition
from app.domain.profile_events import (
    referenced_event_names,
    remove_condition_references,
    rename_colliding_events,
    rename_condition_references,
    snapshot_events,
)
from app.utils.i18n import set_language


def _gauge(**kw) -> EventModel:
    base = dict(
        event_name="HP",
        latest_position=(100, 50),
        clicked_position=(5, 5),
        ref_pixel_value=(255, 0, 0),
        match_mode="gauge",
        execute_action=False,
        gauge_end_position=(195, 55),
        gauge_cells=10,
    )
    base.update(kw)
    return EventModel(**base)


class TestGaugeGeometry(unittest.TestCase):
    def test_start_position_is_absolute(self):
        self.assertEqual(gauge_start_position(_gauge()), (105, 55))
        self.assertIsNone(gauge_start_position(EventModel()))

    def test_cell_points_evenly_spaced_inclusive(self):
        points = gauge_cell_points((105, 55), (195, 55), 10)
        self.assertEqual(len(points), 10)
        self.assertEqual(points[0], (105, 55))
        self.assertEqual(points[-1], (195, 55))
        self.assertEqual(points[1], (115, 55))

    def test_cell_points_vertical_and_reverse(self):
        self.assertEqual(gauge_cell_points((0, 40), (0, 0), 5), [(0, 40), (0, 30), (0, 20), (0, 10), (0, 0)])


class TestGaugeValue(unittest.TestCase):
    def test_contiguous_count(self):
        self.assertEqual(count_filled_cells([True] * 3 + [False] * 7), 3)
        self.assertEqual(count_filled_cells([True] * 10), 10)
        self.assertEqual(count_filled_cells([False] * 10), 0)

    def test_gap_is_unknown(self):
        self.assertIsNone(count_filled_cells([True, False, True, False]))
        self.assertIsNone(count_filled_cells([False, True]))

    def test_drop(self):
        self.assertTrue(drop_detected([10, 9, 7], 7, 3))
        self.assertFalse(drop_detected([10, 9, 8], 8, 3))
        # 회복은 급감이 아니다.
        self.assertFalse(drop_detected([2, 6], 6, 3))
        self.assertFalse(drop_detected([], 5, 3))


class TestGaugeCondition(unittest.TestCase):
    def test_range(self):
        at_most_3 = GaugeCondition(max_cells=3)
        self.assertTrue(gauge_condition_matches(at_most_3, 3, False))
        self.assertFalse(gauge_condition_matches(at_most_3, 4, False))
        band = GaugeCondition(min_cells=4, max_cells=6)
        self.assertEqual(
            [gauge_condition_matches(band, v, False) for v in (3, 4, 6, 7)],
            [False, True, True, False],
        )

    def test_drop_condition(self):
        self.assertTrue(gauge_condition_matches(GaugeCondition(drop=True), 5, True))
        self.assertFalse(gauge_condition_matches(GaugeCondition(drop=True), 5, False))
        self.assertTrue(gauge_condition_matches(GaugeCondition(drop=False), 5, False))
        self.assertFalse(gauge_condition_matches(GaugeCondition(max_cells=6, drop=False), 5, True))

    def test_unknown_value_never_matches(self):
        for cond in (GaugeCondition(max_cells=3), GaugeCondition(drop=False), GaugeCondition(min_cells=0)):
            self.assertFalse(gauge_condition_matches(cond, None, False))

    def test_valid(self):
        self.assertFalse(gauge_condition_valid(GaugeCondition()))
        self.assertFalse(gauge_condition_valid(GaugeCondition(min_cells=5, max_cells=3)))
        self.assertTrue(gauge_condition_valid(GaugeCondition(min_cells=3, max_cells=3)))
        self.assertTrue(gauge_condition_valid(GaugeCondition(drop=True)))

    def test_text(self):
        set_language("ko")
        self.addCleanup(set_language, "en")
        self.assertEqual(gauge_condition_text("HP", GaugeCondition(max_cells=3)), "HP ≤3")
        self.assertEqual(gauge_condition_text("HP", GaugeCondition(min_cells=4, max_cells=6)), "HP 4~6")
        self.assertEqual(gauge_condition_text("HP", GaugeCondition(min_cells=7)), "HP ≥7")
        self.assertEqual(gauge_condition_text("HP", GaugeCondition(drop=True)), "HP 급감")
        self.assertEqual(gauge_value_text("HP", 7, 10), "HP 7/10 (70%)")
        self.assertEqual(gauge_value_text("MP", None, 5), "MP ?/5")
        # 조건 범위(gauge_percent_text)와 같은 0.5 올림: 1/8 = 12.5% → 13%
        self.assertEqual(gauge_value_text("HP", 1, 8), "HP 1/8 (13%)")


class TestHiddenGaugeRisks(unittest.TestCase):
    def test_true_when_hidden(self):
        from app.domain.gauge import true_when_hidden

        for cond in (
            GaugeCondition(max_cells=3),
            GaugeCondition(min_cells=0, max_cells=5),
            GaugeCondition(drop=True),
            GaugeCondition(max_cells=3, drop=False),
        ):
            self.assertTrue(true_when_hidden(cond), cond)
        for cond in (GaugeCondition(min_cells=7), GaugeCondition(min_cells=4, max_cells=6)):
            self.assertFalse(true_when_hidden(cond), cond)

    def test_risky_events_only_without_empty_color(self):
        from app.domain.gauge import hidden_gauge_risks

        gauge = _gauge()
        low = EventModel(event_name="Potion", gauge_conditions={"HP": GaugeCondition(max_cells=3)})
        high = EventModel(event_name="Attack", gauge_conditions={"HP": GaugeCondition(min_cells=7)})
        other = EventModel(event_name="Mana", gauge_conditions={"MP": GaugeCondition(max_cells=3)})
        events = [gauge, low, high, other]
        self.assertEqual(hidden_gauge_risks(gauge, events), ["Potion"])
        self.assertEqual(hidden_gauge_risks(_gauge(gauge_empty_value=(60, 60, 60)), events), [])


class TestGaugeModel(unittest.TestCase):
    def test_gauge_needs_end_and_cells(self):
        self.assertTrue(_gauge().has_processor_inputs())
        self.assertFalse(_gauge(gauge_end_position=None).has_processor_inputs())
        self.assertFalse(_gauge(gauge_cells=1).has_processor_inputs())
        self.assertFalse(_gauge(ref_pixel_value=None).has_processor_inputs())

    def test_gauge_is_never_screenless(self):
        bare = EventModel(match_mode="gauge", execute_action=False, conditions={"x": True})
        self.assertFalse(bare.is_screenless_input())
        self.assertFalse(bare.has_processor_inputs())

    def test_gauge_condition_only_action_is_screenless(self):
        action = EventModel(key_to_enter="A", gauge_conditions={"HP": GaugeCondition(max_cells=3)})
        self.assertTrue(action.is_screenless_input())
        self.assertTrue(action.has_processor_inputs())


class TestGaugeReferences(unittest.TestCase):
    def _events(self):
        return [
            _gauge(),
            EventModel(event_name="Potion", gauge_conditions={"HP": GaugeCondition(max_cells=3)}),
        ]

    def test_rename_and_remove(self):
        events = self._events()
        rename_condition_references(events, "HP", "Life")
        self.assertIn("Life", events[1].gauge_conditions)
        self.assertEqual(referenced_event_names(events), {"Life"})
        remove_condition_references(events, "Life")
        self.assertEqual(events[1].gauge_conditions, {})

    def test_rename_colliding_events_moves_gauge_references(self):
        events = self._events()
        renamed = rename_colliding_events(events, ["HP"])
        self.assertEqual(renamed, {"HP": "HP (2)"})
        self.assertIn("HP (2)", events[1].gauge_conditions)

    def test_snapshot_copies_gauge_conditions(self):
        events = self._events()
        (_, copy) = snapshot_events(events)
        events[1].gauge_conditions["MP"] = GaugeCondition(drop=True)
        self.assertNotIn("MP", copy.gauge_conditions)


class TestGaugeEmptyColorAndRescale(unittest.TestCase):
    def test_classify_cell(self):
        from app.domain.gauge import classify_cell, gauge_value_from_states

        fill, empty = (200, 0, 0), (60, 60, 60)
        self.assertEqual(classify_cell((200, 0, 0), fill, empty), "filled")
        self.assertEqual(classify_cell((60, 60, 60), fill, empty), "empty")
        self.assertEqual(classify_cell((10, 10, 10), fill, empty), "other")
        self.assertEqual(classify_cell((10, 10, 10), fill, None), "empty")
        self.assertEqual(classify_cell(None, fill, None), "outside")
        self.assertEqual(gauge_value_from_states(["filled", "filled", "empty"]), 2)
        self.assertIsNone(gauge_value_from_states(["filled", "other", "empty"]))
        self.assertIsNone(gauge_value_from_states(["outside", "empty"]))

    def test_rescale_keeps_ratio_without_widening(self):
        from app.domain.gauge import rescale_gauge_condition as rs

        self.assertEqual(rs(GaugeCondition(max_cells=3), 10, 5), GaugeCondition(max_cells=1))
        self.assertEqual(
            rs(GaugeCondition(min_cells=4, max_cells=6), 10, 5), GaugeCondition(min_cells=2, max_cells=3)
        )
        self.assertEqual(rs(GaugeCondition(min_cells=7), 10, 20), GaugeCondition(min_cells=14))
        # 최소 올림·최대 내림으로 뒤집히면 둘 다 반올림한다.
        self.assertEqual(
            rs(GaugeCondition(min_cells=5, max_cells=5), 10, 3), GaugeCondition(min_cells=2, max_cells=2)
        )
        self.assertEqual(rs(GaugeCondition(drop=True), 10, 5), GaugeCondition(drop=True))

    def test_percent_text(self):
        from app.domain.gauge import gauge_percent_text

        self.assertEqual(gauge_percent_text(GaugeCondition(max_cells=3), 10), "≤30%")
        self.assertEqual(gauge_percent_text(GaugeCondition(min_cells=4, max_cells=6), 10), "40~60%")
        self.assertEqual(gauge_percent_text(GaugeCondition(min_cells=1), 3), "≥33%")
        self.assertEqual(gauge_percent_text(GaugeCondition(drop=True), 10), "")
        self.assertEqual(gauge_percent_text(GaugeCondition(max_cells=3), None), "")
        # .5는 올린다(8칸: 12.5% → 13%, 37.5% → 38%)
        self.assertEqual(gauge_percent_text(GaugeCondition(min_cells=1, max_cells=1), 8), "=13%")
        self.assertEqual(gauge_percent_text(GaugeCondition(min_cells=3, max_cells=3), 8), "=38%")

    def test_render_gauge_points(self):
        from PIL import Image

        from app.domain.capture_render import render_gauge_points

        image = Image.new("RGB", (40, 10), (0, 0, 0))
        shown = render_gauge_points(
            image, [(5, 5), (35, 5)], ["filled", "outside"], {"filled": "#00ff00"}, 200
        )
        self.assertEqual(shown.size, (160, 40))  # 4배
        self.assertEqual(shown.getpixel((5 * 4 + 2, 5 * 4 + 2)), (0, 255, 0))
        self.assertEqual(shown.getpixel((35 * 4 + 2, 5 * 4 + 2)), (0, 0, 0))
        tall = render_gauge_points(
            Image.new("RGB", (25, 300)), [(12, 10)], ["filled"], {"filled": "#00ff00"}, 300, max_height=240
        )
        self.assertLessEqual(tall.height, 240)


class TestGaugePickIssues(unittest.TestCase):
    def test_issues(self):
        from app.domain.gauge import gauge_pick_issues as issues

        ok = ["filled", "filled", "empty"]
        self.assertEqual(issues(ok, (0, 0), (20, 0), 3), [])
        self.assertEqual(issues(["filled", "other", "empty"], (0, 0), (20, 0), 3), ["unreadable"])
        self.assertEqual(issues(["filled", "empty", "filled"], (0, 0), (20, 0), 3), ["gap"])
        self.assertEqual(issues(["empty", "empty", "empty"], (0, 0), (20, 0), 3), [])
        self.assertEqual(issues(ok, (0, 0), (4, 0), 3), ["spacing"])
        self.assertEqual(issues(["outside"] * 3, (0, 0), (0, 3), 3), ["unreadable", "spacing"])


class TestGaugeDisplay(unittest.TestCase):
    def setUp(self):
        set_language("en")

    def test_row_detail_badges_and_summary(self):
        from app.domain.display_text import condition_summary, row_badges, row_detail

        hp = _gauge()
        self.assertEqual(row_detail(hp), "10 cells")
        self.assertIn("gauge", row_badges(hp, referenced=False, toggle_enabled=False))
        potion = EventModel(
            event_name="Potion",
            key_to_enter="A",
            conditions={"Buff": False},
            gauge_conditions={"HP": GaugeCondition(max_cells=3, drop=True)},
        )
        self.assertEqual(condition_summary(potion), "!Buff · HP ≤3 drop")
        self.assertNotIn(
            "no trigger", row_badges(potion, referenced=False, toggle_enabled=False)
        )

    def test_event_issues(self):
        from app.domain.event_editing import clear_capture, event_issues

        self.assertEqual(event_issues(_gauge()), [])
        self.assertEqual(
            event_issues(_gauge(gauge_end_position=None)), ["Set the last cell."]
        )
        bare = _gauge()
        clear_capture(bare)
        self.assertTrue(bare.is_gauge())
        self.assertEqual(
            event_issues(bare), ["Capture the first cell (its color is the fill color)."]
        )
        action = EventModel(
            event_name="Potion",
            key_to_enter="A",
            gauge_conditions={"HP": GaugeCondition(max_cells=3)},
        )
        self.assertEqual(event_issues(action), [])
        clash = _gauge(gauge_empty_value=(255, 0, 0))
        self.assertFalse(clash.has_processor_inputs())
        self.assertIn("same as the fill color", event_issues(clash)[0])

    def test_graph_edges(self):
        from app.domain.event_graph_layout import build_graph
        from app.domain.models import ProfileModel

        profile = ProfileModel(
            event_list=[
                _gauge(),
                EventModel(
                    event_name="Potion",
                    gauge_conditions={
                        "HP": GaugeCondition(min_cells=4, max_cells=6),
                        "Gone": GaugeCondition(drop=False),
                    },
                ),
            ]
        )
        nodes, edges = build_graph(profile)
        self.assertEqual(
            [(e.src, e.dst, e.state, e.label) for e in edges],
            [("evt_0", "evt_1", None, "4~6"), ("missing_0", "evt_1", None, "!drop")],
        )
        self.assertTrue(nodes[-1].missing)


if __name__ == "__main__":
    unittest.main()
