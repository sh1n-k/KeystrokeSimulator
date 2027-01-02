from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.domain.display_text import non_bool_condition_rows, total_condition_count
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
    decode_glance_strip_grid,
    find_glance_strip_in_image,
    glance_strip_condition_matches,
    glance_strip_condition_valid,
    glance_strip_value_label,
)
from app.domain.hexparty import HexPartyCondition, PRIMARY_RGB, find_hexparty_in_image
from app.domain.models import EventModel, GaugeCondition, ProfileModel, UserSettings
from app.domain.profile_events import (
    event_fingerprint,
    remove_condition_references,
    rename_condition_references,
)
from app.domain.run_composition import namespace_event
from app.engine.cycle_decision import decide_cycle
from app.engine.event_compiler import compile_events
from app.presenters.workspace_model import WorkspaceModel
from app.storage.profile_codec import profile_from_dict, profile_to_dict
from app.storage.profile_storage import save_profile


def _draw_strip(
    img: Image.Image,
    origin_x: int,
    origin_y: int,
    scale: float = 1.0,
    cells: dict[tuple[int, int], str] | None = None,
) -> tuple[tuple[int, int], tuple[int, int]]:
    px = img.load()
    assert px is not None
    cw = GLANCE_STRIP_CELL_W * scale
    ch = GLANCE_STRIP_CELL_H * scale
    step = GLANCE_STRIP_STEP * scale
    gw = int(round(GLANCE_STRIP_W * scale))
    gh = int(round(GLANCE_STRIP_H * scale))

    for y in range(origin_y, origin_y + gh):
        for x in range(origin_x, origin_x + gw):
            px[x, y] = (0, 0, 0)

    def paint(col: int, row: int, color_name: str) -> None:
        rgb = PRIMARY_RGB[color_name]  # type: ignore[index]
        for y in range(int(round(origin_y + row * step)), int(round(origin_y + row * step + ch))):
            for x in range(int(round(origin_x + col * step)), int(round(origin_x + col * step + cw))):
                px[x, y] = rgb

    for i, c in enumerate(GLANCE_STRIP_TOP_MARKER):
        paint(i, 0, c)
    paint(4, 0, GLANCE_STRIP_VERSION_COLOR)
    for i, c in enumerate(GLANCE_STRIP_BOT_MARKER):
        paint(16 + i, GLANCE_STRIP_ROWS - 1, c)
    for (col, row), name in (cells or {}).items():
        paint(col, row, name)
    return (origin_x, origin_y), (origin_x + gw - 1, origin_y + gh - 1)


class _FakeView:
    def on_opened(self) -> None:
        pass

    def on_events_changed(self, select: list[EventModel] | None = None) -> None:
        pass

    def on_catalog_changed(self) -> None:
        pass

    def on_save_state_changed(self) -> None:
        pass

    def on_status(self, text: str) -> None:
        pass

    def show_error(self, message: str) -> None:
        pass

    def on_event_changed(self) -> None:
        pass


class GlanceStripTests(unittest.TestCase):
    def test_auto_locate_and_decode_all_rows_scale_1_and_2(self) -> None:
        cells: dict[tuple[int, int], str] = {
            (0, 1): "red",       # combat
            (1, 1): "yellow",    # moving
            (2, 1): "blue",      # cast channeling
            (3, 1): "red",       # auto_repeat off
            (4, 1): "yellow",    # druid cat
            (5, 1): "yellow",    # target_cast kick
            (6, 1): "yellow",    # reason stance
            (7, 1): "red",       # threat tanking
            (8, 1): "cyan",      # level difficult
            (9, 1): "red",       # engaged three
            (10, 1): "green",    # hostile yes
            (11, 1): "green",    # fishing cast
            (12, 1): "red",      # pet_taunt turnOff
            (13, 1): "green",    # stealthed yes
            (14, 1): "yellow",   # mounted yes
            (15, 1): "red",      # has_full_control cc
            (16, 1): "green",    # melee_auto on
            (17, 1): "red",      # pet_state dead
            (18, 1): "yellow",   # target_class elite
            (19, 1): "green",    # resting yes
            (0, 2): "red",       # target_cues:1 missing
            (1, 2): "yellow",    # target_cues:2 warn
            (8, 2): "gray",      # self_auras:1 ok
            (12, 2): "green",    # cooldowns:1 ready
            (13, 2): "yellow",   # cooldowns:2 soon
            (0, 3): "green",     # range:1 in
            (1, 3): "yellow",    # range:2 close
            (3, 3): "yellow",    # combo 1..4
            (4, 3): "yellow",
            (5, 3): "yellow",
            (6, 3): "yellow",
            (10, 3): "green",    # hawk:1 on
            (12, 3): "green",    # totem:1 on
            (0, 4): "red",       # buffs:1 missing
            (1, 4): "cyan",      # buffs:2 eating
        }
        # player_hp = 85% (17), player_power = 40% (8), target_hp = 60% (12), pet_hp = 50% (10), pet_power = 25% (5)
        for i in range(17):
            cells[(i, 5)] = "green"
        for i in range(8):
            cells[(i, 6)] = "cyan"
        for i in range(12):
            cells[(i, 7)] = "green"
        for i in range(10):
            cells[(i, 8)] = "green"
        for i in range(5):
            cells[(i, 9)] = "cyan"

        for scale in (1.0, 2.0):
            img = Image.new("RGB", (260, 160), (30, 35, 45))
            tl, br = _draw_strip(img, 24, 18, scale=scale, cells=cells)
            px = img.load()
            assert px is not None

            def sampler(x: int, y: int, _px=px) -> tuple[int, int, int]:  # type: ignore[no-untyped-def]
                val = _px[x, y]
                assert isinstance(val, tuple)
                return (int(val[0]), int(val[1]), int(val[2]))

            found = find_glance_strip_in_image(img.width, img.height, sampler)
            self.assertEqual(found, (tl, br))
            self.assertIsNone(find_hexparty_in_image(img.width, img.height, sampler))

            snap = decode_glance_strip_grid(sampler, tl, br)
            self.assertTrue(snap.valid)
            self.assertEqual(snap.states["combat"], "combat")
            self.assertEqual(snap.states["moving"], "moving")
            self.assertEqual(snap.states["cast"], "channeling")
            self.assertEqual(snap.states["auto_repeat"], "off")
            self.assertEqual(snap.states["druid_form"], "cat")
            self.assertEqual(snap.states["target_cast"], "kick")
            self.assertEqual(snap.states["target_cast_reason"], "stance")
            self.assertEqual(snap.states["threat"], "tanking")
            self.assertEqual(snap.states["level_diff"], "difficult")
            self.assertEqual(snap.states["engaged"], "three")
            self.assertEqual(snap.states["target_hostile"], "yes")
            self.assertEqual(snap.states["fishing"], "cast")
            self.assertEqual(snap.states["pet_taunt"], "turnOff")
            self.assertEqual(snap.states["stealthed"], "yes")
            self.assertEqual(snap.states["mounted"], "yes")
            self.assertEqual(snap.states["has_full_control"], "cc")
            self.assertEqual(snap.states["melee_auto"], "on")
            self.assertEqual(snap.states["pet_state"], "dead")
            self.assertEqual(snap.states["target_class"], "elite")
            self.assertEqual(snap.states["resting"], "yes")
            self.assertEqual(snap.states["target_cues:1"], "missing")
            self.assertEqual(snap.states["target_cues:2"], "warn")
            self.assertEqual(snap.states["self_auras:1"], "ok")
            self.assertEqual(snap.states["cooldowns:1"], "ready")
            self.assertEqual(snap.states["cooldowns:2"], "soon")
            self.assertEqual(snap.states["range:1"], "in")
            self.assertEqual(snap.states["range:2"], "close")
            self.assertEqual(snap.states["hawk:1"], "on")
            self.assertEqual(snap.states["totem:1"], "on")
            self.assertEqual(snap.states["buffs:1"], "missing")
            self.assertEqual(snap.states["buffs:2"], "eating")
            self.assertEqual(snap.combo, 4)
            self.assertEqual(snap.player_hp, 85)
            self.assertEqual(snap.player_power, 40)
            self.assertEqual(snap.target_hp, 60)
            self.assertEqual(snap.pet_hp, 50)
            self.assertEqual(snap.pet_power, 25)

    def test_auto_locate_and_decode_non_integer_scales(self) -> None:
        for scale in (0.90, 1.16, 1.25, 1.33, 1.50, 1.67, 2.33):
            img = Image.new("RGB", (320, 180), (20, 25, 30))
            _draw_strip(img, 40, 30, scale=scale, cells={(0, 1): "red", (1, 1): "yellow"})
            px = img.load()
            assert px is not None

            def sampler(x: int, y: int, _px=px) -> tuple[int, int, int]:  # type: ignore[no-untyped-def]
                val = _px[x, y]
                assert isinstance(val, tuple)
                return (int(val[0]), int(val[1]), int(val[2]))

            found = find_glance_strip_in_image(img.width, img.height, sampler)
            self.assertIsNotNone(found, f"scale={scale}")
            assert found is not None
            snap = decode_glance_strip_grid(sampler, found[0], found[1])
            self.assertTrue(snap.valid, f"scale={scale}")
            self.assertEqual(snap.states["combat"], "combat", f"scale={scale}")
            self.assertEqual(snap.states["moving"], "moving", f"scale={scale}")

    def test_unknown_always_fails_conditions(self) -> None:
        snap = GlanceStripSnapshot(
            valid=True,
            states={"moving": "unknown", "combat": "combat"},
            player_hp=80,
            player_power=None,
            target_hp=None,
            combo=None,
        )
        c_eq = GlanceStripCondition(source="GS", field="moving", op="eq", value="moving")
        c_ne = GlanceStripCondition(source="GS", field="moving", op="ne", value="moving")
        c_hp = GlanceStripCondition(source="GS", field="target_hp", max_val=20)
        c_pw = GlanceStripCondition(source="GS", field="player_power", min_val=50)
        c_self = GlanceStripCondition(source="GS", field="player_hp", min_val=70, max_val=90)
        self.assertTrue(glance_strip_condition_valid(c_eq))
        self.assertFalse(glance_strip_condition_matches(c_eq, snap))
        self.assertFalse(glance_strip_condition_matches(c_ne, snap))
        self.assertFalse(glance_strip_condition_matches(c_hp, snap))
        self.assertFalse(glance_strip_condition_matches(c_pw, snap))
        self.assertTrue(glance_strip_condition_matches(c_self, snap))
        self.assertTrue(
            glance_strip_condition_matches(
                GlanceStripCondition(source="GS", field="combat", op="eq", value="combat"),
                snap,
            )
        )

    def test_decide_cycle_and_storage_roundtrip(self) -> None:
        gs = EventModel(
            event_name="Glance Strip",
            execute_action=False,
            match_mode="glance_strip",
            latest_position=(10, 20),
            clicked_position=(0, 0),
            glance_strip_end_position=(88, 62),
        )
        action = EventModel(
            event_name="Instant",
            execute_action=True,
            key_to_enter="1",
            glance_strip_conditions=[
                GlanceStripCondition(source="Glance Strip", field="moving", op="eq", value="moving"),
                GlanceStripCondition(source="Glance Strip", field="player_hp", max_val=50),
            ],
        )
        self.assertTrue(action.has_processor_inputs())
        profile = ProfileModel(name="caster", event_list=[gs, action])
        loaded = profile_from_dict(profile_to_dict(profile))
        self.assertEqual(loaded.event_list[0].glance_strip_end_position, (88, 62))
        self.assertEqual(loaded.event_list[1].glance_strip_conditions, action.glance_strip_conditions)

        fp1 = event_fingerprint(action)
        action_copy = profile_from_dict(profile_to_dict(profile)).event_list[1]
        action_copy.glance_strip_conditions = [
            GlanceStripCondition(source="Glance Strip", field="moving", op="eq", value="still")
        ]
        self.assertNotEqual(fp1, event_fingerprint(action_copy))

        compiled = compile_events(loaded.event_list, {"1": 49})
        snap_ok = GlanceStripSnapshot(valid=True, states={"moving": "moving"}, player_hp=40, combo=0)
        states, exec_evts = decide_cycle(
            compiled,
            {"Glance Strip": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            glance_strip_snapshots={"Glance Strip": snap_ok},
        )
        self.assertTrue(states["Instant"])
        self.assertEqual([e["name"] for e in exec_evts], ["Instant"])

        ns = namespace_event("p", action)
        self.assertEqual(ns.glance_strip_conditions[0].source, "p/Glance Strip")
        rename_condition_references([action], "Glance Strip", "GS2")
        self.assertEqual(action.glance_strip_conditions[0].source, "GS2")
        remove_condition_references([action], "GS2")
        self.assertEqual(action.glance_strip_conditions, [])

    def test_workspace_model_glance_strip_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()
            save_profile(profiles_dir, ProfileModel(name="p", event_list=[]))
            model = WorkspaceModel(
                _FakeView(),
                profiles_dir=profiles_dir,
                run_sets_path=root / "run_sets.json",
                scheduler=lambda _ms, fn: (fn(), lambda: None)[1],
                running_getter=lambda: False,
                settings_getter=lambda: UserSettings(language="ko"),
                on_catalog_changed=lambda _n=None: None,
                on_run_set_renamed=lambda _o, _n: None,
            )
            model.open_profile("p")
            gs = model.add_glance_strip()
            self.assertTrue(gs.is_glance_strip())
            self.assertEqual(model.glance_strip_sources(), [gs.event_name])
            model.apply_glance_strip_bounds(gs, (10, 20), (88, 62))
            self.assertEqual(gs.glance_strip_end_position, (88, 62))

            rule = model.add_rule()
            cond = GlanceStripCondition(source=gs.event_name or "", field="moving", op="eq", value="moving")
            self.assertTrue(model.add_glance_strip_condition(rule, cond))
            self.assertEqual(len(rule.glance_strip_conditions), 1)
            self.assertEqual(model.condition_candidates(rule), [])
            self.assertEqual(model.gauge_condition_candidates(gs), [])
            model.remove_glance_strip_condition(rule, 0)
            self.assertEqual(rule.glance_strip_conditions, [])

    def test_unified_non_bool_rows_and_value_labels(self) -> None:
        evt = EventModel(
            event_name="A",
            execute_action=True,
            key_to_enter="1",
            conditions={"S": True},
            gauge_conditions={"HP": GaugeCondition(max_cells=3)},
            glance_strip_conditions=[
                GlanceStripCondition(source="GS", field="moving", op="eq", value="moving"),
                GlanceStripCondition(source="GS", field="target_cues:1", op="eq", value="warn"),
                GlanceStripCondition(source="GS", field="buffs:1", op="eq", value="eating"),
            ],
            hexparty_conditions=[HexPartyCondition(source="Party", max_pct=70)],
        )
        self.assertEqual(total_condition_count(evt), 6)
        rows = non_bool_condition_rows(evt)
        self.assertEqual(
            [r.kind for r in rows],
            ["gauge", "glance_strip", "glance_strip", "glance_strip", "hexparty"],
        )
        self.assertIn(glance_strip_value_label("moving", "moving"), rows[1].summary)
        self.assertIn(glance_strip_value_label("target_cues:1", "warn"), rows[2].summary)
        self.assertIn(glance_strip_value_label("buffs:1", "eating"), rows[3].summary)


if __name__ == "__main__":
    unittest.main()
