import unittest

from app.domain.models import GaugeCondition
from app.engine.cycle_decision import decide_cycle


def _evt(name, conds=None, **kwargs):
    d = {
        "name": name,
        "mode": "pixel",
        "conds": conds or {},
        "group": None,
        "priority": 0,
        "exec": True,
        "key": "A",
        "center_x": 0,
        "center_y": 0,
        "runtime_toggle_member": False,
    }
    d.update(kwargs)
    return d


def _decide(
    events, matches, base=None, *, toggle=False, values=None, dropping=None, cooling=()
):
    states, chosen = decide_cycle(
        events,
        matches,
        base or {},
        runtime_toggle_active=toggle,
        gauge_values=values or {},
        gauge_dropping=dropping or {},
        cooling=cooling,
    )
    return states, [evt["name"] for evt in chosen]


class TestDecideCycle(unittest.TestCase):
    """Processor 불변조건을 lock·asyncio 없이 입력→출력으로 고정한다."""

    def test_state_feeds_condition_but_never_executes(self):
        events = [_evt("S", exec=False), _evt("R", conds={"S": True}, key="B")]
        states, chosen = _decide(events, {"S": True, "R": True})
        self.assertEqual(states, {"S": True, "R": True})
        self.assertEqual(chosen, ["R"])

    def test_screenless_event_matches_by_conditions_only(self):
        events = [
            _evt("S", exec=False),
            _evt("Derived", conds={"S": False}, screenless=True),
        ]
        self.assertEqual(_decide(events, {"S": False})[1], ["Derived"])
        self.assertEqual(_decide(events, {"S": True})[1], [])

    def test_group_runs_top_priority_then_name_and_ungrouped_all(self):
        events = [
            _evt("Low", group="g", priority=1, key="B"),
            _evt("Zeta", group="g", priority=0, key="C"),
            _evt("Alpha", group="g", priority=0, key="D"),
            _evt("Solo", key="E"),
        ]
        matches = {e["name"]: True for e in events}
        self.assertEqual(_decide(events, matches)[1], ["Alpha", "Solo"])

    def test_inactive_higher_priority_lets_next_in_group_run(self):
        events = [
            _evt("Top", group="g", priority=0, key="B"),
            _evt("Next", group="g", priority=1, key="C"),
        ]
        self.assertEqual(_decide(events, {"Top": False, "Next": True})[1], ["Next"])

    def test_wait_action_wins_group_and_blocks_lower(self):
        events = [
            _evt("Wait", group="g", priority=0, key=None, wait=True),
            _evt("Lower", group="g", priority=1, key="C"),
        ]
        self.assertEqual(_decide(events, {"Wait": True, "Lower": True})[1], ["Wait"])

    def test_identical_inputs_are_executed_once(self):
        events = [_evt("A1"), _evt("A2")]
        self.assertEqual(_decide(events, {"A1": True, "A2": True})[1], ["A1"])

    def test_runtime_toggle_member_needs_active_toggle(self):
        events = [_evt("T", runtime_toggle_member=True)]
        self.assertEqual(_decide(events, {"T": True}, toggle=False)[1], [])
        self.assertEqual(_decide(events, {"T": True}, toggle=True)[1], ["T"])

    def test_unknown_gauge_value_fails_every_gauge_condition(self):
        events = [
            _evt("HP", mode="gauge", exec=False),
            _evt("Potion", gconds={"HP": GaugeCondition(max_cells=3)}),
            _evt("NoDrop", gconds={"HP": GaugeCondition(drop=False)}, key="B"),
        ]
        matches = {"HP": True, "Potion": True, "NoDrop": True}
        self.assertEqual(_decide(events, matches, values={"HP": None})[1], [])
        self.assertEqual(
            _decide(events, matches, values={"HP": 2}, dropping={"HP": False})[1],
            ["Potion", "NoDrop"],
        )

    def test_bool_condition_on_gauge_is_always_false(self):
        events = [
            _evt("HP", mode="gauge", exec=False),
            _evt("R", conds={"HP": False}),
        ]
        self.assertEqual(_decide(events, {"HP": False, "R": True})[1], [])

    def test_condition_outside_events_uses_base_states(self):
        events = [_evt("R", conds={"Other": True})]
        self.assertEqual(_decide(events, {"R": True}, base={"Other": True})[1], ["R"])
        self.assertEqual(_decide(events, {"R": True}, base={})[1], [])


    def test_cooling_action_keeps_state_but_lets_next_in_group_run(self):
        events = [
            _evt("Top", group="g", priority=0, key="B"),
            _evt("Next", group="g", priority=1, key="C"),
            _evt("Dependent", conds={"Top": True}, key="D"),
        ]
        matches = {e["name"]: True for e in events}
        states, chosen = _decide(events, matches, cooling={"Top"})
        self.assertTrue(states["Top"])
        self.assertEqual(sorted(chosen), ["Dependent", "Next"])


if __name__ == "__main__":
    unittest.main()
