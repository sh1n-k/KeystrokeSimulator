from __future__ import annotations

import unittest

from PIL import Image

from app.domain.display_text import (
    condition_summary,
    non_bool_condition_rows,
    row_badges,
    row_detail,
    total_condition_count,
    usage_text,
)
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
)
from app.domain.hexparty import (
    HEXPARTY_BAND_COUNT,
    HEXPARTY_CELL_H,
    HEXPARTY_CELL_W,
    HEXPARTY_CORE_H,
    HEXPARTY_CORE_W,
    HEXPARTY_HP_START_U,
    HEXPARTY_ROW_STEP,
    HEXPARTY_UNITS,
    PRIMARY_RGB,
    HexPartyAction,
    HexPartyCondition,
    HexPartySnapshot,
    HexPartyUnitReading,
)
from app.domain.models import EventModel
from app.domain.profile_events import (
    apply_target_to_same_area,
    clone_event,
    event_matches_query,
    event_needs_attention,
    events_using,
    referenced_event_names,
    remove_condition_references,
    rename_colliding_events,
    rename_condition_references,
    snapshot_events,
)
from app.domain.run_composition import namespace_event
from app.domain.source_extensions import (
    SOURCE_EXTENSIONS,
    get_source_extension,
    is_source_extension_event,
    is_source_extension_mode,
)
from app.engine.cycle_decision import (
    decide_cycle,
    event_execution_signature,
    resolve_effective_states,
)
from app.engine.event_compiler import (
    build_capture_groups,
    build_capture_rect,
    compile_events,
)
from app.engine.image_frame import ImageFrame
from app.engine.source_extensions import (
    ENGINE_SOURCE_EXTENSIONS,
    GlanceStripCycleState,
    HexPartyCycleState,
    create_extension_runtimes,
    get_engine_source_extension,
    get_glance_strip_snapshots,
    get_hexparty_snapshots,
)
from app.utils.i18n import set_language
from tests.helpers import fill_frame_rect, make_image_frame


def _bgr(color_name: str) -> tuple[int, int, int]:
    r, g, b = PRIMARY_RGB[color_name]  # type: ignore[index]
    return (b, g, r)


def _make_glance_strip_frame(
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


def _make_hexparty_frame(
    rows: dict[str, tuple[str, int]],
) -> tuple[ImageFrame, tuple[int, int], tuple[int, int]]:
    frame = make_image_frame(HEXPARTY_CORE_W, HEXPARTY_CORE_H, fill=(0, 0, 0))

    for i, cname in enumerate(("magenta", "cyan", "yellow", "black")):
        fill_frame_rect(
            frame, i * HEXPARTY_CELL_W, 0, HEXPARTY_CELL_W, HEXPARTY_CELL_H, _bgr(cname)
        )
    for i, cname in enumerate(("cyan", "magenta", "yellow", "green")):
        fill_frame_rect(
            frame,
            52 + i * HEXPARTY_CELL_W,
            24,
            HEXPARTY_CELL_W,
            HEXPARTY_CELL_H,
            _bgr(cname),
        )
    for idx, unit in enumerate(HEXPARTY_UNITS):
        uy = (idx + 1) * HEXPARTY_ROW_STEP
        st_color, hp_cells = rows.get(unit, ("black", 0))
        fill_frame_rect(frame, 0, uy, HEXPARTY_CELL_W, HEXPARTY_CELL_H, _bgr(st_color))
        for cell in range(HEXPARTY_BAND_COUNT):
            cname = "green" if cell < hp_cells else "black"
            fill_frame_rect(
                frame,
                HEXPARTY_HP_START_U + cell * HEXPARTY_CELL_W,
                uy,
                HEXPARTY_CELL_W,
                HEXPARTY_CELL_H,
                _bgr(cname),
            )
    return frame, (0, 0), (HEXPARTY_CORE_W - 1, HEXPARTY_CORE_H - 1)


class TestSourceExtensionRegistries(unittest.TestCase):
    def test_domain_and_engine_registries_match_modes_and_order(self) -> None:
        domain_modes = tuple(ext.mode for ext in SOURCE_EXTENSIONS)
        engine_modes = tuple(ext.mode for ext in ENGINE_SOURCE_EXTENSIONS)
        self.assertEqual(domain_modes, ("glance_strip", "hexparty"))
        self.assertEqual(engine_modes, domain_modes)

        self.assertIsNotNone(get_source_extension("glance_strip"))
        self.assertIsNotNone(get_source_extension("hexparty"))
        self.assertIsNone(get_source_extension("pixel"))
        self.assertIsNone(get_source_extension(None))

        self.assertIsNotNone(get_engine_source_extension("glance_strip"))
        self.assertIsNotNone(get_engine_source_extension("hexparty"))
        self.assertIsNone(get_engine_source_extension("gauge"))
        self.assertIsNone(get_engine_source_extension(None))

        self.assertTrue(is_source_extension_mode("glance_strip"))
        self.assertTrue(is_source_extension_mode("hexparty"))
        self.assertFalse(is_source_extension_mode("region"))
        self.assertFalse(is_source_extension_mode(None))

        self.assertTrue(is_source_extension_event(EventModel(match_mode="hexparty")))
        self.assertFalse(is_source_extension_event(EventModel(match_mode="pixel")))


class TestDomainSourceExtensionBehavior(unittest.TestCase):
    def setUp(self) -> None:
        set_language("en")

    def test_clone_and_snapshot_detach_extension_payloads(self) -> None:
        evt = EventModel(
            event_name="Heal",
            hexparty_target_keys={"player": "F1"},
            hexparty_conditions=[HexPartyCondition(source="HP", max_pct=80)],
            glance_strip_conditions=[
                GlanceStripCondition(
                    source="GS", field="moving", op="eq", value="moving"
                )
            ],
        )
        cloned = clone_event(evt)
        snapped = snapshot_events([evt])[0]

        evt.hexparty_target_keys["party1"] = "F2"
        evt.hexparty_conditions.append(HexPartyCondition(source="HP", max_pct=40))
        evt.glance_strip_conditions.append(
            GlanceStripCondition(source="GS", field="combat", op="eq", value="combat")
        )

        self.assertEqual(cloned.hexparty_target_keys, {"player": "F1"})
        self.assertEqual(len(cloned.hexparty_conditions), 1)
        self.assertEqual(len(cloned.glance_strip_conditions), 1)
        self.assertEqual(snapped.hexparty_target_keys, {"player": "F1"})
        self.assertEqual(len(snapped.hexparty_conditions), 1)
        self.assertEqual(len(snapped.glance_strip_conditions), 1)

    def test_reference_rewrites_rename_remove_collide_and_namespace(self) -> None:
        gs = EventModel(
            event_name="GS", execute_action=False, match_mode="glance_strip"
        )
        hp = EventModel(event_name="HP", execute_action=False, match_mode="hexparty")
        rule = EventModel(
            event_name="Cast",
            key_to_enter="1",
            glance_strip_conditions=[
                GlanceStripCondition(
                    source="GS", field="moving", op="eq", value="moving"
                ),
                GlanceStripCondition(
                    source="   ", field="combat", op="eq", value="combat"
                ),
            ],
            hexparty_conditions=[HexPartyCondition(source="HP", max_pct=70)],
            hexparty_action=HexPartyAction(source="HP", max_pct=75),
        )

        self.assertEqual(referenced_event_names([gs, hp, rule]), {"GS", "HP", "   "})
        self.assertEqual([e.event_name for e in events_using([gs, hp, rule], "GS")], [
            "Cast"
        ])
        self.assertEqual([e.event_name for e in events_using([gs, hp, rule], "HP")], [
            "Cast"
        ])

        ns = namespace_event("raid", rule)
        self.assertEqual(len(ns.glance_strip_conditions), 1)
        self.assertEqual(ns.glance_strip_conditions[0].source, "raid/GS")
        self.assertEqual(ns.hexparty_conditions[0].source, "raid/HP")
        assert ns.hexparty_action is not None
        self.assertEqual(ns.hexparty_action.source, "raid/HP")

        rename_condition_references([rule], "GS", "GS_New")
        rename_condition_references([rule], "HP", "HP_New")
        self.assertEqual(rule.glance_strip_conditions[0].source, "GS_New")
        self.assertEqual(rule.hexparty_conditions[0].source, "HP_New")
        assert rule.hexparty_action is not None
        self.assertEqual(rule.hexparty_action.source, "HP_New")

        gs_dup = EventModel(
            event_name="GS_New", execute_action=False, match_mode="glance_strip"
        )
        hp_dup = EventModel(
            event_name="HP_New", execute_action=False, match_mode="hexparty"
        )
        renamed = rename_colliding_events([gs_dup, hp_dup, rule], {"GS_New", "HP_New"})
        self.assertEqual(renamed, {"GS_New": "GS_New (2)", "HP_New": "HP_New (2)"})
        self.assertEqual(rule.glance_strip_conditions[0].source, "GS_New (2)")
        self.assertEqual(rule.hexparty_conditions[0].source, "HP_New (2)")
        assert rule.hexparty_action is not None
        self.assertEqual(rule.hexparty_action.source, "HP_New (2)")

        remove_condition_references([rule], "GS_New (2)")
        remove_condition_references([rule], "HP_New (2)")
        self.assertEqual(len(rule.glance_strip_conditions), 1)
        self.assertEqual(rule.glance_strip_conditions[0].source, "   ")
        self.assertEqual(rule.hexparty_conditions, [])
        self.assertIsNone(rule.hexparty_action)

    def test_attention_query_same_area_and_display_helpers(self) -> None:
        unit_action_empty = EventModel(
            event_name="EmptyUnit",
            hexparty_action=HexPartyAction(source="HP", binding_mode="unit_keys"),
        )
        unit_action_mapped = EventModel(
            event_name="MappedUnit",
            hexparty_target_keys={"player": "F9"},
            hexparty_action=HexPartyAction(
                source="HP",
                binding_mode="unit_keys",
                unit_keys=(("party1", "F8"),),
            ),
            hexparty_conditions=[HexPartyCondition(source="HP", max_pct=70)],
            glance_strip_conditions=[
                GlanceStripCondition(
                    source="GS", field="moving", op="eq", value="moving"
                )
            ],
        )
        self.assertTrue(event_needs_attention(unit_action_empty))
        self.assertFalse(event_needs_attention(unit_action_mapped))
        self.assertTrue(event_matches_query(unit_action_mapped, "f9"))
        self.assertTrue(event_matches_query(unit_action_mapped, "f8"))

        img = Image.new("RGB", (20, 20), (10, 20, 30))
        src = EventModel(
            event_name="Src",
            latest_position=(0, 0),
            clicked_position=(5, 5),
            held_screenshot=img,
        )
        ext_gs = EventModel(
            event_name="GS",
            execute_action=False,
            match_mode="glance_strip",
            latest_position=(0, 0),
            clicked_position=(2, 2),
            held_screenshot=img,
        )
        ext_hp = EventModel(
            event_name="HP",
            execute_action=False,
            match_mode="hexparty",
        )
        self.assertEqual(apply_target_to_same_area([src, ext_gs, ext_hp], src), 0)
        self.assertEqual(apply_target_to_same_area([ext_gs, src], ext_gs), 0)

        rows = non_bool_condition_rows(unit_action_mapped)
        self.assertEqual([r.kind for r in rows], ["glance_strip", "hexparty"])
        self.assertEqual(total_condition_count(unit_action_mapped), 2)
        summary = condition_summary(unit_action_mapped, limit=200)
        self.assertIn("Moving", summary)
        self.assertIn("70%", summary)
        self.assertIn("70%", usage_text(unit_action_mapped, "HP"))
        self.assertIn("Moving", usage_text(unit_action_mapped, "GS"))

        self.assertEqual(row_detail(ext_gs), "Glance Strip (2, 2)")
        self.assertEqual(row_detail(ext_hp), "HexParty (auto)")
        gs_badges = row_badges(ext_gs, referenced=False, toggle_enabled=False)
        hp_badges = row_badges(ext_hp, referenced=False, toggle_enabled=False)
        self.assertIn("Glance", gs_badges)
        self.assertNotIn("no screen", gs_badges)
        self.assertIn("HexParty", hp_badges)
        self.assertNotIn("no screen", hp_badges)
        rule_badges = row_badges(
            unit_action_mapped, referenced=False, toggle_enabled=False
        )
        self.assertNotIn("no trigger", rule_badges)


class TestEngineSourceExtensionBehavior(unittest.TestCase):
    def test_compile_capture_groups_and_rect(self) -> None:
        gs_auto = EventModel(
            event_name="GSAuto", execute_action=False, match_mode="glance_strip"
        )
        gs_pos = EventModel(
            event_name="GSPos",
            execute_action=False,
            match_mode="glance_strip",
            latest_position=(10, 20),
            clicked_position=(0, 0),
            glance_strip_end_position=(88, 62),
        )
        hp_auto = EventModel(
            event_name="HPAuto", execute_action=False, match_mode="hexparty"
        )
        action = EventModel(
            event_name="Act",
            key_to_enter="1",
            glance_strip_conditions=[
                GlanceStripCondition(
                    source="GSPos", field="moving", op="eq", value="moving"
                )
            ],
            hexparty_conditions=[HexPartyCondition(source="HPAuto", max_pct=60)],
        )
        compiled = compile_events([gs_auto, gs_pos, hp_auto, action], {"1": 49})
        self.assertEqual(len(compiled), 4)
        self.assertEqual(
            build_capture_rect(compiled[1]),
            {"top": 20, "left": 10, "width": 79, "height": 43},
        )
        groups = build_capture_groups(compiled, os_type="Windows")
        grouped_names = [e["name"] for g in groups for e in g["events"]]
        self.assertEqual(grouped_names, ["GSPos"])

    def test_bool_conditions_on_extension_sources_are_blocked(self) -> None:
        events = compile_events(
            [
                EventModel(
                    event_name="GS", execute_action=False, match_mode="glance_strip"
                ),
                EventModel(
                    event_name="HP", execute_action=False, match_mode="hexparty"
                ),
                EventModel(
                    event_name="NotGS",
                    key_to_enter="1",
                    conditions={"GS": False},
                ),
                EventModel(
                    event_name="IsHP",
                    key_to_enter="2",
                    conditions={"HP": True},
                ),
            ],
            {"1": 49, "2": 50},
        )
        states = resolve_effective_states(
            events,
            {"GS": False, "HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
        )
        self.assertFalse(states["NotGS"])
        self.assertFalse(states["IsHP"])

    def test_extension_states_matches_legacy_kwargs_and_signatures_differ(self) -> None:
        gs_src = EventModel(
            event_name="GS",
            execute_action=False,
            match_mode="glance_strip",
            latest_position=(0, 0),
            clicked_position=(0, 0),
            glance_strip_end_position=(78, 42),
        )
        hp_src = EventModel(
            event_name="HP",
            execute_action=False,
            match_mode="hexparty",
            latest_position=(0, 0),
            clicked_position=(0, 0),
            hexparty_end_position=(63, 26),
            hexparty_target_keys={"player": "F1", "party1": "F2"},
        )
        heal = EventModel(
            event_name="Heal",
            key_to_enter="1",
            glance_strip_conditions=[
                GlanceStripCondition(
                    source="GS", field="moving", op="eq", value="moving"
                )
            ],
            hexparty_action=HexPartyAction(
                source="HP",
                max_pct=70,
                binding_mode="unit_keys",
                unit_keys=(("player", "1"), ("party1", "2")),
            ),
        )
        events = compile_events(
            [gs_src, hp_src, heal], {"1": 49, "2": 50, "F1": 122, "F2": 120}
        )
        gs_snap = GlanceStripSnapshot(valid=True, states={"moving": "moving"})
        hp_snap = HexPartySnapshot(
            valid=True,
            units={
                "player": HexPartyUnitReading("player", "ok", "HEALER", hp_pct=95),
                "party1": HexPartyUnitReading("party1", "ok", "TANK", hp_pct=50),
            },
        )
        legacy = decide_cycle(
            events,
            {"GS": True, "HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            glance_strip_snapshots={"GS": gs_snap},
            hexparty_snapshots={"HP": hp_snap},
        )
        modern = decide_cycle(
            events,
            {"GS": True, "HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            extension_states={
                "glance_strip": GlanceStripCycleState(snapshots={"GS": gs_snap}),
                "hexparty": HexPartyCycleState(snapshots={"HP": hp_snap}),
            },
        )
        self.assertEqual(legacy, modern)
        self.assertEqual(modern[1][0]["key"], "2")

        base_evt = events[2]
        sig_base = event_execution_signature(base_evt)
        sig_gs = event_execution_signature(
            {
                **base_evt,
                "gs_conds": [
                    GlanceStripCondition(
                        source="GS", field="moving", op="eq", value="still"
                    )
                ],
            }
        )
        sig_hp_cond = event_execution_signature(
            {
                **base_evt,
                "hp_conds": [HexPartyCondition(source="HP", max_pct=50)],
            }
        )
        sig_hp_action = event_execution_signature(
            {
                **base_evt,
                "hp_action": HexPartyAction(source="HP", max_pct=50),
            }
        )
        sig_hp_keys = event_execution_signature(
            {**base_evt, "hp_unit_keys": {"player": "1"}}
        )
        for other in (sig_gs, sig_hp_cond, sig_hp_action, sig_hp_keys):
            self.assertNotEqual(sig_base, other)


class TestExtensionRuntimes(unittest.TestCase):
    def test_glance_strip_runtime_read_discard_commit_and_decide(self) -> None:
        gs_frame, tl, br = _make_glance_strip_frame({(1, 1): "yellow"})
        gs_evt = compile_events(
            [
                EventModel(
                    event_name="GS",
                    execute_action=False,
                    match_mode="glance_strip",
                    latest_position=tl,
                    clicked_position=(0, 0),
                    glance_strip_end_position=br,
                ),
                EventModel(
                    event_name="Instant",
                    key_to_enter="1",
                    glance_strip_conditions=[
                        GlanceStripCondition(
                            source="GS", field="moving", op="eq", value="moving"
                        )
                    ],
                ),
            ],
            {"1": 49},
        )
        runtimes = create_extension_runtimes()
        gs_rt = runtimes["glance_strip"]
        self.assertTrue(gs_rt.has_sources(gs_evt))

        gs_rt.begin_capture()
        self.assertTrue(gs_rt.read_frame(gs_frame, gs_evt[0]))
        gs_rt.discard_pending()
        gs_rt.commit_readings(gs_evt, now=1.0)
        self.assertEqual(get_glance_strip_snapshots(runtimes), {})

        gs_rt.begin_capture()
        self.assertTrue(gs_rt.read_frame(gs_frame, gs_evt[0]))
        gs_rt.commit_readings(gs_evt, now=2.0)
        self.assertEqual(
            get_glance_strip_snapshots(runtimes)["GS"].states["moving"], "moving"
        )
        states, chosen = decide_cycle(
            gs_evt,
            {"GS": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            extension_states={"glance_strip": gs_rt.cycle_state(2.0)},
            now=2.0,
        )
        self.assertTrue(states["Instant"])
        self.assertEqual([e["name"] for e in chosen], ["Instant"])

    def test_hexparty_runtime_history_emit_and_unit_cooldown(self) -> None:
        emitted: list[list[tuple[str, HexPartySnapshot]]] = []
        runtimes = create_extension_runtimes(on_hexparty_values=emitted.append)
        hp_rt = runtimes["hexparty"]

        events = compile_events(
            [
                EventModel(
                    event_name="HP",
                    execute_action=False,
                    match_mode="hexparty",
                    latest_position=(0, 0),
                    clicked_position=(0, 0),
                    hexparty_end_position=(HEXPARTY_CORE_W - 1, HEXPARTY_CORE_H - 1),
                ),
                EventModel(
                    event_name="Heal",
                    hexparty_action=HexPartyAction(
                        source="HP",
                        max_pct=85,
                        binding_mode="unit_keys",
                        unit_keys=(("party1", "1"), ("party2", "2")),
                        unit_cooldown_ms=5000,
                    ),
                ),
                EventModel(
                    event_name="TankDrop",
                    key_to_enter="3",
                    hexparty_conditions=[
                        HexPartyCondition(
                            source="HP",
                            target="tank",
                            delta_mode="drop",
                            delta_pct=20,
                            delta_window_ms=2000,
                        )
                    ],
                ),
            ],
            {"1": 49, "2": 50, "3": 51},
        )

        frame_high, _, _ = _make_hexparty_frame(
            {"party1": ("cyan", 20), "party2": ("white", 16)}
        )
        hp_rt.begin_capture()
        self.assertTrue(hp_rt.read_frame(frame_high, events[0]))
        hp_rt.commit_readings(events, now=1.0)
        self.assertEqual(len(emitted), 1)

        # 동일 프레임 재커밋 시 콜백 중복 호출 없음
        hp_rt.begin_capture()
        self.assertTrue(hp_rt.read_frame(frame_high, events[0]))
        hp_rt.commit_readings(events, now=1.5)
        self.assertEqual(len(emitted), 1)

        # 탱커 체력 100% -> 60% 급감 (8칸 drop)
        frame_drop, _, _ = _make_hexparty_frame(
            {"party1": ("cyan", 12), "party2": ("white", 16)}
        )
        hp_rt.begin_capture()
        self.assertTrue(hp_rt.read_frame(frame_drop, events[0]))
        hp_rt.commit_readings(events, now=2.0)
        self.assertEqual(len(emitted), 2)
        self.assertEqual(get_hexparty_snapshots(runtimes)["HP"].units["party1"].hp_pct, 60)

        states, chosen = decide_cycle(
            events,
            {"HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            extension_states={"hexparty": hp_rt.cycle_state(2.0)},
            now=2.0,
        )
        self.assertTrue(states["TankDrop"])
        heal_evt = next(e for e in chosen if e["name"] == "Heal")
        self.assertEqual(heal_evt["hp_selected_unit"], "party1")

        hp_rt.on_action_executed(heal_evt, clock=lambda: 2.0)

        # 쿨다운 중(t=4.0)에는 party1을 건너뛰고 party2를 선택한다.
        _, chosen_cool = decide_cycle(
            events,
            {"HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            extension_states={"hexparty": hp_rt.cycle_state(4.0)},
            now=4.0,
        )
        heal_cool = next(e for e in chosen_cool if e["name"] == "Heal")
        self.assertEqual(heal_cool["hp_selected_unit"], "party2")

        # 쿨다운 만료 후(t=7.5) 다시 party1을 선택한다.
        _, chosen_after = decide_cycle(
            events,
            {"HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            extension_states={"hexparty": hp_rt.cycle_state(7.5)},
            now=7.5,
        )
        heal_after = next(e for e in chosen_after if e["name"] == "Heal")
        self.assertEqual(heal_after["hp_selected_unit"], "party1")


if __name__ == "__main__":
    unittest.main()
