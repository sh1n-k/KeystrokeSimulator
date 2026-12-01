import tempfile
import unittest
from pathlib import Path

from app.domain.models import GaugeCondition
from app.storage.profile_storage import load_profile, save_profile
from app.presenters.practice_screen import (
    GAUGE_CELLS,
    PATCH_COUNT,
    Command,
    PracticeState,
    LogEntry,
    apply_command,
    log_line,
    parse_command,
)
from tests.e2e.smoke_logic import (
    AFTER_STOP_STEP,
    SCENARIO_STEPS,
    SCENARIO_TITLES,
    TESTED_KEYS,
    CalibratedColors,
    build_profile,
    calibrate,
    evaluate_steps,
    format_report,
    parse_coords,
    parse_log,
    state_commands,
)

ON = ((200, 0, 0), (0, 200, 0), (0, 0, 200))
OFF = ((90, 90, 90),) * 3
FILL, EMPTY, COVER = (255, 150, 0), (50, 70, 80), (190, 190, 190)
COORDS = {
    "pid": 123,
    "patches": [[10, 20], [90, 20], [170, 20]],
    "gauge_points": [[13 + 24 * i, 120] for i in range(GAUGE_CELLS)],
}


class TestCommands(unittest.TestCase):
    def test_parse_valid_commands(self):
        self.assertEqual(
            parse_command("patch 2 on"), Command("patch", index=2, on=True)
        )
        self.assertEqual(parse_command("patch 3 off"), Command("patch", index=3))
        self.assertEqual(parse_command("gauge 0"), Command("gauge", value=0))
        self.assertEqual(parse_command("gauge hide"), Command("hide"))
        self.assertEqual(parse_command("gauge show"), Command("show"))
        self.assertEqual(parse_command("mark a b"), Command("mark", label="a b"))
        self.assertEqual(parse_command("quit\n"), Command("quit"))

    def test_parse_rejects_out_of_range_and_unknown(self):
        for line in (
            "",
            "patch 0 on",
            "patch 4 on",
            "patch 1 maybe",
            "gauge 11",
            "gauge -1",
            "mark",
            "quit now",
            "press A",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_command(line)

    def test_state_commands_reproduce_state(self):
        for step in (*SCENARIO_STEPS, AFTER_STOP_STEP):
            state = PracticeState(patches=(True,) * PATCH_COUNT, gauge=7)
            for line in state_commands(step.state):
                state = apply_command(state, parse_command(line))
            self.assertEqual(state, step.state, step.label)

    def test_mark_and_quit_keep_state(self):
        state = PracticeState(gauge=4)
        self.assertEqual(apply_command(state, Command("mark", label="x")), state)
        self.assertEqual(apply_command(state, Command("quit")), state)


class TestLog(unittest.TestCase):
    def test_round_trip_and_blank_lines(self):
        entries = [LogEntry("mark", "s", 1.0), LogEntry("key", "A", 1.5)]
        lines = [log_line(entries[0]), "", log_line(entries[1])]
        self.assertEqual(parse_log(lines), entries)

    def test_malformed_line_reports_line_number(self):
        for bad in (
            "not json",
            '{"type": "key", "t": 1}',
            '{"type": "x", "label": "a", "t": 1}',
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "line 2"):
                parse_log([log_line(LogEntry("mark", "s", 0.0)), bad])


def _log_for(step_keys: dict[str, list[tuple[float, str]]]) -> list[LogEntry]:
    """단계마다 10초 간격 mark와 (mark 기준 지연, 키) 목록으로 로그를 만든다."""
    entries: list[LogEntry] = []
    for n, step in enumerate((*SCENARIO_STEPS, AFTER_STOP_STEP)):
        t0 = n * 10.0
        entries.append(LogEntry("mark", step.label, t0))
        entries += [
            LogEntry("key", k, t0 + dt) for dt, k in step_keys.get(step.label, [])
        ]
    entries.append(LogEntry("mark", "end", 1000.0))
    return entries


def _passing_keys() -> dict[str, list[tuple[float, str]]]:
    return {
        s.label: [(1.0 + i * 0.2, k) for i, k in enumerate(sorted(s.expected) * 3)]
        for s in SCENARIO_STEPS
    }


class TestEvaluate(unittest.TestCase):
    steps = (*SCENARIO_STEPS, AFTER_STOP_STEP)

    def test_all_expected_keys_pass(self):
        results = evaluate_steps(_log_for(_passing_keys()), self.steps, grace_s=0.6)
        self.assertTrue(all(r.ok for r in results), [r.problems for r in results])
        report = format_report(results)
        self.assertEqual(
            sum(line.startswith("[PASS]") for line in report), len(SCENARIO_TITLES)
        )

    def test_missing_and_unexpected_keys_fail_with_reasons(self):
        keys = _passing_keys()
        keys["b-both-match"] = [(1.0, "B"), (1.2, "C")]  # 아래쪽도 나감
        keys["c-gauge-3"] = []  # 범위 동작이 안 나감
        keys["d-after-stop"] = [(2.0, "A")]  # 중지 뒤에도 나감
        results = {
            r.step.label: r for r in evaluate_steps(_log_for(keys), self.steps, 0.6)
        }
        self.assertEqual(results["b-both-match"].problems, ["C 기대 0, 실제 1"])
        self.assertEqual(results["c-gauge-3"].problems, ["G 기대 ≥1, 실제 0"])
        self.assertEqual(results["d-after-stop"].problems, ["A 기대 0, 실제 1"])
        report = "\n".join(format_report(list(results.values())))
        self.assertIn("[PASS] " + SCENARIO_TITLES["a"], report)
        self.assertIn("[FAIL] " + SCENARIO_TITLES["b"], report)

    def test_keys_inside_grace_are_ignored(self):
        keys = _passing_keys()
        keys["a-patch-off"] = [(0.1, "A"), (0.5, "Space")]  # 이전 상태의 잔여 입력
        results = evaluate_steps(_log_for(keys), self.steps, grace_s=0.6)
        self.assertTrue(results[0].ok, results[0].problems)

    def test_untested_key_is_unexpected(self):
        keys = _passing_keys()
        keys["a-patch-on"].append((1.5, "Space"))
        result = evaluate_steps(_log_for(keys), self.steps, 0.6)[1]
        self.assertEqual(result.problems, ["Space 기대 0, 실제 1"])

    def test_missing_mark_fails(self):
        entries = [e for e in _log_for(_passing_keys()) if e.name != "c-gauge-4"]
        result = next(
            r
            for r in evaluate_steps(entries, self.steps, 0.6)
            if r.step.label == "c-gauge-4"
        )
        self.assertEqual(result.problems, ["mark 'c-gauge-4' 없음"])

    def test_scenarios_cover_requested_cases(self):
        labels = [s.label for s in self.steps]
        self.assertEqual(len(labels), len(set(labels)))
        self.assertEqual({s.scenario for s in self.steps}, set(SCENARIO_TITLES))
        for step in self.steps:
            self.assertLessEqual(set(step.expected), set(TESTED_KEYS))
        both = next(s for s in SCENARIO_STEPS if s.label == "b-both-match")
        self.assertEqual(both.state.patches[1:], (True, True))
        self.assertEqual(set(both.expected), {"B"})


class TestCalibrateAndProfile(unittest.TestCase):
    def gauge(self, value: int) -> list[tuple[int, int, int]]:
        return [FILL if i < value else EMPTY for i in range(GAUGE_CELLS)]

    def test_calibrate_reads_reference_colors(self):
        colors, problems = calibrate(ON, OFF, self.gauge(5), [COVER] * GAUGE_CELLS)
        self.assertEqual(problems, [])
        self.assertEqual(colors, CalibratedColors(ON, FILL, EMPTY))

    def test_calibrate_reports_misplaced_points(self):
        colors, problems = calibrate(
            (ON[0], OFF[1], ON[2]), OFF, self.gauge(4), [COVER] * GAUGE_CELLS
        )
        self.assertIsNone(colors)
        self.assertEqual(len(problems), 2)
        self.assertIn("패치 2", problems[0])
        self.assertIn("5칸으로 읽히지 않는다", problems[1])

    def test_calibrate_reports_readable_hidden_gauge(self):
        _colors, problems = calibrate(ON, OFF, self.gauge(5), [EMPTY] * GAUGE_CELLS)
        self.assertEqual(len(problems), 1)
        self.assertIn("가린 상태", problems[0])

    def test_parse_coords_validates_shape(self):
        coords = parse_coords(COORDS)
        self.assertEqual(coords.pid, 123)
        self.assertEqual(coords.patches[1], (90, 20))
        for bad in (
            {**COORDS, "patches": COORDS["patches"][:2]},
            {**COORDS, "gauge_points": [[1.5, 2]] * GAUGE_CELLS},
            {"pid": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_coords(bad)

    def test_profile_matches_scenarios_and_survives_storage(self):
        profile = build_profile(parse_coords(COORDS), CalibratedColors(ON, FILL, EMPTY))
        by_key = {e.key_to_enter: e for e in profile.event_list if e.key_to_enter}
        self.assertEqual(set(by_key), set(TESTED_KEYS))
        self.assertTrue(all(e.has_processor_inputs() for e in profile.event_list))
        self.assertEqual(by_key["A"].latest_position, (10, 20))
        self.assertEqual(by_key["A"].ref_pixel_value, ON[0])
        self.assertEqual((by_key["B"].group_id, by_key["B"].priority), ("pair", 0))
        self.assertEqual((by_key["C"].group_id, by_key["C"].priority), ("pair", 1))
        self.assertTrue(by_key["G"].is_screenless_input())
        gauge = next(e for e in profile.event_list if e.is_gauge())
        self.assertEqual(
            by_key["G"].gauge_conditions,
            {gauge.event_name: GaugeCondition(max_cells=3)},
        )
        self.assertEqual(gauge.gauge_end_position, (13 + 24 * 9, 120))
        self.assertEqual(
            (gauge.ref_pixel_value, gauge.gauge_empty_value), (FILL, EMPTY)
        )

        with tempfile.TemporaryDirectory() as tmp:
            save_profile(Path(tmp), profile)
            loaded = load_profile(Path(tmp), profile.name or "", migrate=False)
        self.assertFalse(loaded.load_ignored_invalid_data)
        self.assertEqual(
            [
                (e.event_name, e.latest_position, e.gauge_conditions)
                for e in loaded.event_list
            ],
            [
                (e.event_name, e.latest_position, e.gauge_conditions)
                for e in profile.event_list
            ],
        )


if __name__ == "__main__":
    unittest.main()
