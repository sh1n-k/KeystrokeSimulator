from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QCoreApplication, QEvent

from app.domain.glance_strip import (
    GLANCE_STRIP_BOT_MARKER,
    GLANCE_STRIP_CELL_H,
    GLANCE_STRIP_CELL_W,
    GLANCE_STRIP_H,
    GLANCE_STRIP_ROWS,
    GLANCE_STRIP_STEP,
    GLANCE_STRIP_TOP_MARKER,
    GLANCE_STRIP_VERSION_COLOR,
    GLANCE_STRIP_W,
    GlanceStripCondition,
    GlanceStripSnapshot,
    glance_strip_snapshot_summary,
)
from app.domain.hexparty import (
    HEXPARTY_CORE_H,
    HEXPARTY_CORE_W,
    PRIMARY_RGB,
    HexPartyAction,
    HexPartyCondition,
    HexPartySnapshot,
    HexPartyUnitReading,
)
from app.domain.models import EventModel, GaugeCondition, ProfileModel, UserSettings
from app.engine.cycle_decision import EventTrace, decide_cycle_with_trace
from app.engine.event_compiler import compile_events
from app.engine.image_frame import ImageFrame
from app.engine.processor import KeystrokeProcessor
from app.engine.source_extensions import create_extension_runtimes
from app.platform.key_injector import KeySimulator
from app.presenters.run_controller import RunController
from app.presenters.run_input import RunInputController
from app.presenters.run_support import (
    RecentInput,
    RunSelection,
    cycle_trace_lines,
    glance_strip_readings_text,
    push_recent_input,
    recent_input_lines,
)
from app.storage.profile_storage import save_profile
from app.ui import main_window as main_window_module
from app.ui.main_window import RunWindow
from app.utils.i18n import set_language
from tests.helpers import fill_frame_rect, make_image_frame
from tests.qt_support import qt_app


def _bgr(color_name: str) -> tuple[int, int, int]:
    r, g, b = PRIMARY_RGB[color_name]  # type: ignore[index]
    return (b, g, r)


def _make_strip_frame(
    cells: dict[tuple[int, int], str] | None = None,
) -> tuple[ImageFrame, tuple[int, int], tuple[int, int]]:
    frame = make_image_frame(GLANCE_STRIP_W, GLANCE_STRIP_H, fill=(0, 0, 0))

    def paint(col: int, row: int, color_name: str) -> None:
        fill_frame_rect(
            frame,
            col * GLANCE_STRIP_STEP,
            row * GLANCE_STRIP_STEP,
            GLANCE_STRIP_CELL_W,
            GLANCE_STRIP_CELL_H,
            _bgr(color_name),
        )

    for i, cname in enumerate(GLANCE_STRIP_TOP_MARKER):
        paint(i, 0, cname)
    paint(4, 0, GLANCE_STRIP_VERSION_COLOR)
    for i, cname in enumerate(GLANCE_STRIP_BOT_MARKER):
        paint(16 + i, GLANCE_STRIP_ROWS - 1, cname)
    for (col, row), cname in (cells or {}).items():
        paint(col, row, cname)
    return frame, (0, 0), (GLANCE_STRIP_W - 1, GLANCE_STRIP_H - 1)


def _make_run_controller() -> tuple[RunController, MagicMock]:
    host = MagicMock()
    router = MagicMock()
    root = Path(tempfile.mkdtemp(prefix="run-diag-test-"))
    ctrl = RunController(
        host,
        router=router,
        sound_player=MagicMock(),
        profiles_dir=root / "profiles",
        modkey_sets_path=root / "modkey_sets.json",
        run_sets_path=root / "run_sets.json",
    )
    host.selection.side_effect = lambda: RunSelection(
        process="Game (4321)",
        profile="Quick",
    )
    ctrl.settings = UserSettings(
        language="en",
        toggle_start_stop_mac=False,
        start_stop_key="DISABLED",
    )
    return ctrl, router


class TestDryRun(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")

    def test_key_simulator_dry_run_is_noop_and_keeps_mouse_codes(self) -> None:
        dar = KeySimulator("Darwin", dry_run=True)
        win = KeySimulator("Windows", dry_run=True)
        self.assertTrue(dar.dry_run)
        self.assertTrue(win.dry_run)
        self.assertIn("M_LEFT", dar.mouse_codes)
        # OS 호출 없이 즉시 반환되어야 한다.
        dar.press(0)
        dar.release(0)
        win.press(65)
        win.release(65)

    def test_processor_dry_run_configures_noop_simulator(self) -> None:
        proc = KeystrokeProcessor(
            SimpleNamespace(settings=UserSettings()),
            "Game (123)",
            [
                EventModel(
                    event_name="Hit",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    ref_pixel_value=(10, 20, 30),
                    key_to_enter="A",
                )
            ],
            {},
            threading.Event(),
            dry_run=True,
        )
        self.assertTrue(proc.dry_run)
        self.assertTrue(proc.sim.dry_run)
        proc.sim.press(proc.key_codes["A"])
        proc.sim.release(proc.key_codes["A"])

    def test_recent_input_marks_dry_run_and_separates_mode(self) -> None:
        at = datetime(2027, 1, 2, 14, 3, 21, 400_000).timestamp()
        entries: list[RecentInput] = []
        entries = push_recent_input(entries, "P/A", "1", at, dry_run=True)
        entries = push_recent_input(entries, "P/A", "1", at + 0.1, dry_run=True)
        entries = push_recent_input(entries, "P/A", "1", at + 0.2, dry_run=False)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].count, 1)
        self.assertEqual(entries[1].count, 2)
        lines = recent_input_lines(entries, show_profile=False)
        self.assertNotIn("[DRY]", lines[0])
        self.assertIn("[DRY] A (1) ×2", lines[1])

    def test_run_controller_dry_run_badge_dock_and_lock(self) -> None:
        ctrl, _router = _make_run_controller()
        ctrl.set_dry_run(True)
        self.assertTrue(ctrl.dry_run)

        ctrl.is_running = True
        ctrl.set_dry_run(False)
        self.assertTrue(ctrl.dry_run)
        self.assertEqual(ctrl.readiness()["badge_text"], "Dry-Run")
        self.assertIn("Dry-run active", ctrl.run_dock_text(True))


class TestGlanceStripLiveSummary(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")

    def test_snapshot_summary_and_readings_text(self) -> None:
        self.assertEqual(
            glance_strip_snapshot_summary(GlanceStripSnapshot(valid=False)),
            "not detected",
        )
        self.assertEqual(
            glance_strip_snapshot_summary(GlanceStripSnapshot(valid=True)),
            "OK",
        )
        snap = GlanceStripSnapshot(
            valid=True,
            states={
                "combat": "combat",
                "moving": "moving",
                "cast": "casting",
                "target_cast": "kick",
                "mounted": "yes",
                "resting": "yes",
            },
            player_hp=80,
            player_power=45,
            target_hp=30,
            combo=4,
        )
        text = glance_strip_snapshot_summary(snap)
        for token in (
            "Combat",
            "Moving",
            "Casting",
            "Kick",
            "Mounted",
            "Resting",
            "HP 80%",
            "Pwr 45%",
            "Tgt 30%",
            "CP 4",
        ):
            self.assertIn(token, text)

        self.assertEqual(
            glance_strip_readings_text([("P/GS", snap)]),
            f"GS: {text}",
        )
        dup_text = glance_strip_readings_text(
            [("A/GS", GlanceStripSnapshot(valid=False)), ("B/GS", snap)]
        )
        self.assertIn("A/GS: not detected", dup_text)
        self.assertIn("B/GS: ", dup_text)

    def test_runtime_emits_glance_strip_values_only_on_change(self) -> None:
        emitted: list[list[tuple[str, GlanceStripSnapshot]]] = []
        runtimes = create_extension_runtimes(on_glance_strip_values=emitted.append)
        rt = runtimes["glance_strip"]
        frame_move, tl, br = _make_strip_frame({(1, 1): "yellow"})
        frame_still, _, _ = _make_strip_frame({(1, 1): "green"})
        events = compile_events(
            [
                EventModel(
                    event_name="GS",
                    execute_action=False,
                    match_mode="glance_strip",
                    latest_position=tl,
                    clicked_position=(0, 0),
                    glance_strip_end_position=br,
                )
            ],
            {},
        )

        rt.commit_readings(events, now=0.5)
        self.assertEqual(len(emitted), 1)
        self.assertFalse(emitted[0][0][1].valid)

        rt.begin_capture()
        rt.read_frame(frame_move, events[0])
        rt.commit_readings(events, now=1.0)
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[1][0][1].states["moving"], "moving")

        # 동일 값 재커밋 시 중복 emit 없음
        rt.begin_capture()
        rt.read_frame(frame_move, events[0])
        rt.commit_readings(events, now=1.5)
        self.assertEqual(len(emitted), 2)

        rt.begin_capture()
        rt.read_frame(frame_still, events[0])
        rt.commit_readings(events, now=2.0)
        self.assertEqual(len(emitted), 3)
        self.assertEqual(emitted[2][0][1].states["moving"], "still")

    def test_run_controller_glance_strip_updates_and_drops_stale(self) -> None:
        ctrl, router = _make_run_controller()
        ctrl.is_running = True
        ctrl.keystroke_processor = MagicMock()
        snap = GlanceStripSnapshot(valid=True, states={"moving": "moving"})

        ctrl.report_glance_strip_values([("P/GS", snap)])
        self.assertEqual(ctrl.glance_strip_text, "")
        router.post.call_args.args[0]()
        self.assertIn("GS: Moving", ctrl.glance_strip_text)
        ctrl.host.on_gauge_values_changed.assert_called_once_with()

        ctrl.keystroke_processor = MagicMock()
        ctrl.show_glance_strip_values(MagicMock(), [("P/GS", snap)])
        ctrl.stop_simulation()
        self.assertEqual(ctrl.glance_strip_text, "")


class TestCycleTrace(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")

    def test_decide_cycle_with_trace_reports_core_and_extension_reasons(self) -> None:
        events = compile_events(
            [
                EventModel(
                    event_name="HP",
                    execute_action=False,
                    match_mode="gauge",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    ref_pixel_value=(200, 0, 0),
                    gauge_end_position=(90, 0),
                    gauge_cells=10,
                ),
                EventModel(
                    event_name="GS",
                    execute_action=False,
                    match_mode="glance_strip",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    glance_strip_end_position=(78, 42),
                ),
                EventModel(
                    event_name="Party",
                    execute_action=False,
                    match_mode="hexparty",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    hexparty_end_position=(HEXPARTY_CORE_W - 1, HEXPARTY_CORE_H - 1),
                ),
                EventModel(
                    event_name="ToggleOff",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="1",
                    runtime_toggle_member=True,
                ),
                EventModel(
                    event_name="Mismatch",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="1",
                ),
                EventModel(
                    event_name="CondFail",
                    key_to_enter="1",
                    conditions={"ExtOn": True},
                ),
                EventModel(
                    event_name="CondFailInv",
                    key_to_enter="1",
                    conditions={"ExtTrue": False},
                ),
                EventModel(
                    event_name="TypedReq",
                    key_to_enter="1",
                    conditions={"GS": True},
                ),
                EventModel(
                    event_name="GaugeMiss",
                    key_to_enter="1",
                    gauge_conditions={"HP": GaugeCondition(max_cells=3)},
                ),
                EventModel(
                    event_name="GaugeLow",
                    key_to_enter="1",
                    gauge_conditions={"MP": GaugeCondition(max_cells=3)},
                ),
                EventModel(
                    event_name="GsUnknown",
                    key_to_enter="1",
                    glance_strip_conditions=[
                        GlanceStripCondition(
                            source="GS", field="combat", op="eq", value="combat"
                        )
                    ],
                ),
                EventModel(
                    event_name="GsStateBad",
                    key_to_enter="1",
                    glance_strip_conditions=[
                        GlanceStripCondition(
                            source="GS", field="moving", op="eq", value="moving"
                        )
                    ],
                ),
                EventModel(
                    event_name="GsNumBad",
                    key_to_enter="1",
                    glance_strip_conditions=[
                        GlanceStripCondition(source="GS", field="player_hp", max_val=50)
                    ],
                ),
                EventModel(
                    event_name="HpCondBad",
                    key_to_enter="1",
                    hexparty_conditions=[HexPartyCondition(source="Party", max_pct=40)],
                ),
                EventModel(
                    event_name="HpNoKeys",
                    hexparty_action=HexPartyAction(
                        source="Party", max_pct=80, binding_mode="unit_keys"
                    ),
                ),
                EventModel(
                    event_name="HpCool",
                    hexparty_action=HexPartyAction(
                        source="Party",
                        max_pct=80,
                        binding_mode="unit_keys",
                        unit_keys=(("party1", "2"),),
                    ),
                ),
                EventModel(
                    event_name="HpNoMatch",
                    hexparty_action=HexPartyAction(
                        source="Party",
                        max_pct=20,
                        binding_mode="unit_keys",
                        unit_keys=(("party1", "2"),),
                    ),
                ),
                EventModel(
                    event_name="Cool",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="3",
                ),
                EventModel(
                    event_name="Winner",
                    group_id="g",
                    priority=0,
                    latest_position=(1, 1),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="4",
                ),
                EventModel(
                    event_name="Loser",
                    group_id="g",
                    priority=1,
                    latest_position=(2, 2),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="5",
                ),
                EventModel(
                    event_name="Dup",
                    group_id="g",
                    priority=0,
                    latest_position=(1, 1),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="4",
                ),
                EventModel(
                    event_name="Wait",
                    latest_position=(3, 3),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    wait_action=True,
                ),
                EventModel(
                    event_name="BadKey",
                    latest_position=(4, 4),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="NotARealKey",
                ),
            ],
            {"1": 1, "2": 2, "3": 3, "4": 4, "5": 5},
        )
        # 같은 우선순위의 Dup이 Winner보다 뒤에 남도록 우선순위만 유지하고 이름은 Dup/Winner로 비교.
        # Winner는 "Dup"보다 사전순으로 뒤지만 group winner는 "Dup"이 되므로 이를 검증.
        hp_snap = HexPartySnapshot(
            valid=True,
            units={
                "party1": HexPartyUnitReading("party1", "ok", "TANK", hp_pct=60),
            },
        )
        gs_snap = GlanceStripSnapshot(
            valid=True,
            states={"combat": "unknown", "moving": "still"},
            player_hp=90,
        )
        matches = {e["name"]: True for e in events}
        matches["Mismatch"] = False
        _states, chosen, traces = decide_cycle_with_trace(
            events,
            matches,
            {"ExtOn": False, "ExtTrue": True},
            runtime_toggle_active=False,
            gauge_values={"HP": None, "MP": 8},
            gauge_dropping={},
            cooling={"Cool"},
            glance_strip_snapshots={"GS": gs_snap},
            hexparty_snapshots={"Party": hp_snap},
            hexparty_unit_cooling={"HpCool": {"party1"}},
        )
        by_name = {t.name: t for t in traces}
        self.assertEqual(by_name["ToggleOff"].reason, "hotkey set OFF")
        self.assertEqual(by_name["Mismatch"].reason, "screen mismatch")
        self.assertEqual(by_name["CondFail"].reason, "ExtOn OFF")
        self.assertEqual(by_name["CondFailInv"].reason, "ExtTrue ON")
        self.assertEqual(by_name["TypedReq"].reason, "GS: typed condition required")
        self.assertEqual(by_name["GaugeMiss"].reason, "HP: not detected")
        self.assertIn("MP=8", by_name["GaugeLow"].reason)
        self.assertIn("unknown", by_name["GsUnknown"].reason)
        self.assertIn("Standing", by_name["GsStateBad"].reason)
        self.assertIn("90%", by_name["GsNumBad"].reason)
        self.assertIn("40%", by_name["HpCondBad"].reason)
        self.assertEqual(by_name["HpNoKeys"].reason, "no unit keys mapped")
        self.assertEqual(by_name["HpCool"].reason, "unit on cooldown")
        self.assertEqual(by_name["HpNoMatch"].reason, "no matching target")
        self.assertEqual(by_name["Cool"].reason, "cooldown")
        self.assertEqual(by_name["Dup"].status, "fired")
        self.assertIn("yielded to Dup", by_name["Winner"].reason)
        self.assertIn("yielded to Dup", by_name["Loser"].reason)
        self.assertEqual(by_name["Wait"], EventTrace("Wait", "fired", "wait action"))
        self.assertEqual(
            by_name["BadKey"], EventTrace("BadKey", "blocked", "unsupported key")
        )
        self.assertIn("Dup", [e["name"] for e in chosen])

        # 중복 제거(서로 다른 그룹, 동일 서명)
        dup_events = compile_events(
            [
                EventModel(
                    event_name="First",
                    latest_position=(5, 5),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="1",
                ),
                EventModel(
                    event_name="Second",
                    latest_position=(5, 5),
                    clicked_position=(0, 0),
                    ref_pixel_value=(0, 0, 0),
                    key_to_enter="1",
                ),
            ],
            {"1": 1},
        )
        _, _, dup_traces = decide_cycle_with_trace(
            dup_events,
            {"First": True, "Second": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
        )
        self.assertEqual(dup_traces[0], EventTrace("First", "fired"))
        self.assertEqual(
            dup_traces[1], EventTrace("Second", "blocked", "duplicate of First")
        )

    def test_cycle_trace_lines_format_and_limit(self) -> None:
        traces = [
            EventTrace("P/A", "fired"),
            EventTrace("P/B", "fired", "wait action"),
            EventTrace("P/C", "blocked", "cooldown"),
        ]
        self.assertEqual(
            cycle_trace_lines(traces, show_profile=False),
            ["✓ A", "✓ B (wait action)", "× C: cooldown"],
        )
        self.assertEqual(
            cycle_trace_lines(traces, show_profile=True, max_lines=2),
            ["✓ P/A", "✓ P/B (wait action)", "… and 1 more"],
        )


class TestRunWindowDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        qt_app()
        set_language("en")
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)
        save_profile(Path("profiles"), ProfileModel(name="Rot"))
        for p in (
            patch.object(
                main_window_module.ProcessCollector,
                "get",
                return_value=[("Game", 4321, None)],
            ),
            patch.object(main_window_module, "SoundPlayer", MagicMock),
            patch.object(RunInputController, "setup_event_handlers"),
            patch.object(RunInputController, "unbind_events"),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.window = RunWindow()

    def tearDown(self) -> None:
        self.window.close()
        QCoreApplication.processEvents()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_dry_run_checkbox_and_glance_strip_and_trace_sections(self) -> None:
        self.assertFalse(self.window.chk_dry_run.isChecked())
        self.window.chk_dry_run.setChecked(True)
        self.assertTrue(self.window.run.dry_run)

        self.assertFalse(self.window.btn_trace.isChecked())
        self.assertTrue(self.window.btn_trace.isHidden())

        self.window.run.is_running = True
        self.window.run.glance_strip_text = "GS: Combat · Moving"
        self.window.run.cycle_traces = [
            EventTrace("Rot/Heal", "blocked", "cooldown")
        ]
        self.window.update_ui()

        self.assertFalse(self.window.chk_dry_run.isEnabled())
        self.assertIn("Dry-Run", self.window.lbl_status.text())
        self.assertIn("Dry-run active", self.window.lbl_run_status.text())
        self.assertEqual(self.window.lbl_gauges.text(), "GS: Combat · Moving")
        self.assertFalse(self.window.btn_trace.isHidden())
        self.assertTrue(self.window.lbl_trace.isHidden())

        self.window.btn_trace.setChecked(True)
        self.assertFalse(self.window.lbl_trace.isHidden())
        self.assertEqual(self.window.lbl_trace.text(), "× Heal: cooldown")

        self.window.run.is_running = False
        self.window.run.glance_strip_text = ""
        self.window.update_ui()
        self.assertTrue(self.window.chk_dry_run.isEnabled())
        self.assertTrue(self.window.lbl_gauges.isHidden())
        self.assertFalse(self.window.lbl_trace.isHidden())


if __name__ == "__main__":
    unittest.main()
