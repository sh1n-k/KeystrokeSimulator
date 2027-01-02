from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.domain.glance_strip import (
    GLANCE_STRIP_BOT_MARKER,
    GLANCE_STRIP_CELL_H,
    GLANCE_STRIP_CELL_W,
    GLANCE_STRIP_H,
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
)
from app.domain.hexparty import PRIMARY_RGB, find_hexparty_in_image
from app.domain.models import EventModel, ProfileModel, UserSettings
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
    scale: int = 1,
    cells: dict[tuple[int, int], str] | None = None,
) -> tuple[tuple[int, int], tuple[int, int]]:
    px = img.load()
    assert px is not None
    cw = GLANCE_STRIP_CELL_W * scale
    ch = GLANCE_STRIP_CELL_H * scale
    step = GLANCE_STRIP_STEP * scale
    gw = GLANCE_STRIP_W * scale
    gh = GLANCE_STRIP_H * scale

    for y in range(origin_y, origin_y + gh):
        for x in range(origin_x, origin_x + gw):
            px[x, y] = (0, 0, 0)

    def paint(col: int, row: int, color_name: str) -> None:
        rgb = PRIMARY_RGB[color_name]  # type: ignore[index]
        x0 = origin_x + col * step
        y0 = origin_y + row * step
        for y in range(y0, y0 + ch):
            for x in range(x0, x0 + cw):
                px[x, y] = rgb

    for i, c in enumerate(GLANCE_STRIP_TOP_MARKER):
        paint(i, 0, c)
    paint(4, 0, GLANCE_STRIP_VERSION_COLOR)
    for i, c in enumerate(GLANCE_STRIP_BOT_MARKER):
        paint(16 + i, 5, c)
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
            (2, 1): "green",     # cast ending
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
        }
        # target_hp = 60% (12 green cells)
        for i in range(12):
            cells[(i, 4)] = "green"

        for scale in (1, 2):
            img = Image.new("RGB", (260, 120), (30, 35, 45))
            tl, br = _draw_strip(img, 24, 18, scale=scale, cells=cells)
            px = img.load()
            assert px is not None

            def sampler(x: int, y: int, _px=px) -> tuple[int, int, int]:  # type: ignore[no-untyped-def]
                val = _px[x, y]
                assert isinstance(val, tuple)
                return (int(val[0]), int(val[1]), int(val[2]))

            found = find_glance_strip_in_image(img.width, img.height, sampler)
            self.assertEqual(found, (tl, br))
            # Must not be misidentified as HexParty.
            self.assertIsNone(find_hexparty_in_image(img.width, img.height, sampler))

            snap = decode_glance_strip_grid(sampler, tl, br)
            self.assertTrue(snap.valid)
            self.assertEqual(snap.states["combat"], "combat")
            self.assertEqual(snap.states["moving"], "moving")
            self.assertEqual(snap.states["cast"], "ending")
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
            self.assertEqual(snap.states["target_cues:1"], "missing")
            self.assertEqual(snap.states["target_cues:2"], "warn")
            self.assertEqual(snap.states["self_auras:1"], "ok")
            self.assertEqual(snap.states["cooldowns:1"], "ready")
            self.assertEqual(snap.states["cooldowns:2"], "soon")
            self.assertEqual(snap.states["range:1"], "in")
            self.assertEqual(snap.states["range:2"], "close")
            self.assertEqual(snap.states["hawk:1"], "on")
            self.assertEqual(snap.states["totem:1"], "on")
            self.assertEqual(snap.combo, 4)
            self.assertEqual(snap.target_hp, 60)

    def test_unknown_always_fails_conditions(self) -> None:
        snap = GlanceStripSnapshot(
            valid=True,
            states={"moving": "unknown", "combat": "combat"},
            target_hp=None,
            combo=None,
        )
        c_eq = GlanceStripCondition(source="GS", field="moving", op="eq", value="moving")
        c_ne = GlanceStripCondition(source="GS", field="moving", op="ne", value="moving")
        c_hp = GlanceStripCondition(source="GS", field="target_hp", max_val=20)
        self.assertTrue(glance_strip_condition_valid(c_eq))
        self.assertFalse(glance_strip_condition_matches(c_eq, snap))
        self.assertFalse(glance_strip_condition_matches(c_ne, snap))
        self.assertFalse(glance_strip_condition_matches(c_hp, snap))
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
            glance_strip_end_position=(88, 42),
        )
        action = EventModel(
            event_name="Instant",
            execute_action=True,
            key_to_enter="1",
            glance_strip_conditions=[
                GlanceStripCondition(source="Glance Strip", field="moving", op="eq", value="moving"),
                GlanceStripCondition(source="Glance Strip", field="target_hp", max_val=50),
            ],
        )
        self.assertTrue(action.has_processor_inputs())
        profile = ProfileModel(name="caster", event_list=[gs, action])
        loaded = profile_from_dict(profile_to_dict(profile))
        self.assertEqual(loaded.event_list[0].glance_strip_end_position, (88, 42))
        self.assertEqual(loaded.event_list[1].glance_strip_conditions, action.glance_strip_conditions)

        # Fingerprint changes when condition changes.
        fp1 = event_fingerprint(action)
        action_copy = profile_from_dict(profile_to_dict(profile)).event_list[1]
        action_copy.glance_strip_conditions = [
            GlanceStripCondition(source="Glance Strip", field="moving", op="eq", value="still")
        ]
        self.assertNotEqual(fp1, event_fingerprint(action_copy))

        # Compile and run decide_cycle.
        compiled = compile_events(loaded.event_list, {"1": 49})
        snap_ok = GlanceStripSnapshot(valid=True, states={"moving": "moving"}, target_hp=40, combo=0)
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

        # Namespace and rename/remove helpers.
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
            model.apply_glance_strip_bounds(gs, (10, 20), (88, 42))
            self.assertEqual(gs.glance_strip_end_position, (88, 42))

            rule = model.add_rule()
            cond = GlanceStripCondition(source=gs.event_name or "", field="moving", op="eq", value="moving")
            self.assertTrue(model.add_glance_strip_condition(rule, cond))
            self.assertEqual(len(rule.glance_strip_conditions), 1)
            # Strip must never appear in bool condition or gauge candidates.
            self.assertEqual(model.condition_candidates(rule), [])
            self.assertEqual(model.gauge_condition_candidates(gs), [])
            model.remove_glance_strip_condition(rule, 0)
            self.assertEqual(rule.glance_strip_conditions, [])


if __name__ == "__main__":
    unittest.main()
