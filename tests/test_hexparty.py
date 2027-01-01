from __future__ import annotations

import unittest

from app.domain.hexparty import (
    HEXPARTY_BAND_COUNT,
    HEXPARTY_CELL_H,
    HEXPARTY_CELL_W,
    HEXPARTY_CORE_H,
    HEXPARTY_CORE_W,
    HEXPARTY_HP_START_U,
    HEXPARTY_MP_START_U,
    HEXPARTY_ROW_STEP,
    HEXPARTY_UNITS,
    PRIMARY_RGB,
    HexPartyAction,
    HexPartyCondition,
    HexPartySnapshot,
    HexPartyUnitReading,
    PowerScope,
    classify_primary_rgb,
    decode_hexparty_grid,
    evaluate_hexparty_action,
    find_hexparty_in_image,
    hexparty_condition_matches,
)
from app.domain.models import EventModel, ProfileModel
from app.domain.profile_events import (
    remove_condition_references,
    rename_condition_references,
)
from app.domain.run_composition import compose_run_session
from app.engine.cycle_decision import decide_cycle
from app.storage.profile_storage import profile_from_dict, profile_to_dict


def _render_synthetic_strip(
    *,
    width: int = 320,
    height: int = 120,
    offset_x: int = 30,
    offset_y: int = 20,
    scale: int = 1,
    power_scope: PowerScope = "all",
    rows: dict[str, tuple[str, int, int | str]] | None = None,
    color_shift: tuple[int, int, int] = (0, 0, 0),
) -> tuple[int, int, dict[tuple[int, int], tuple[int, int, int]]]:
    """HexParty v0.3.0 규격 그대로 합성 RGB 캔버스를 그린다."""
    pixels: dict[tuple[int, int], tuple[int, int, int]] = {}
    rows = rows or {
        "player": ("green", 20, 14),
        "party1": ("cyan", 12, "not_mana"),
        "party2": ("white", 7, 10),
        "party3": ("yellow", 10, 10),
        "party4": ("red", 0, 0),
    }

    def clamp_rgb(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        return (
            max(0, min(255, rgb[0] + color_shift[0])),
            max(0, min(255, rgb[1] + color_shift[1])),
            max(0, min(255, rgb[2] + color_shift[2])),
        )

    def fill_rect(ux: int, uy: int, uw: int, uh: int, color_name: str) -> None:
        rgb = clamp_rgb(PRIMARY_RGB[color_name])  # type: ignore[index]
        for py in range(offset_y + uy * scale, offset_y + (uy + uh) * scale):
            for px in range(offset_x + ux * scale, offset_x + (ux + uw) * scale):
                pixels[(px, py)] = rgb

    # 배경 검정
    total_w = 125 if power_scope != "none" else HEXPARTY_CORE_W
    fill_rect(0, 0, total_w, HEXPARTY_CORE_H, "black")

    # 상단 마커
    scope_color = {"none": "black", "playerOnly": "green", "all": "blue"}[power_scope]
    for i, cname in enumerate(("magenta", "cyan", "yellow", scope_color)):
        fill_rect(i * HEXPARTY_CELL_W, 0, HEXPARTY_CELL_W, HEXPARTY_CELL_H, cname)

    # 하단 마커
    for i, cname in enumerate(("cyan", "magenta", "yellow", "green")):
        fill_rect(52 + i * HEXPARTY_CELL_W, 24, HEXPARTY_CELL_W, HEXPARTY_CELL_H, cname)

    # 5행 유닛
    for idx, unit in enumerate(HEXPARTY_UNITS):
        uy = (idx + 1) * HEXPARTY_ROW_STEP
        st_color, hp_cells, mp_spec = rows.get(unit, ("black", 0, 0))
        fill_rect(0, uy, HEXPARTY_CELL_W, HEXPARTY_CELL_H, st_color)
        for c in range(HEXPARTY_BAND_COUNT):
            fill_rect(
                HEXPARTY_HP_START_U + c * HEXPARTY_CELL_W,
                uy,
                HEXPARTY_CELL_W,
                HEXPARTY_CELL_H,
                "green" if c < hp_cells else "black",
            )
        if power_scope == "all" or (power_scope == "playerOnly" and idx == 0):
            for c in range(HEXPARTY_BAND_COUNT):
                if mp_spec == "not_mana":
                    mp_col = "gray"
                else:
                    mp_col = "cyan" if c < int(mp_spec) else "black"
                fill_rect(
                    HEXPARTY_MP_START_U + c * HEXPARTY_CELL_W,
                    uy,
                    HEXPARTY_CELL_W,
                    HEXPARTY_CELL_H,
                    mp_col,
                )

    return width, height, pixels


class TestHexPartyProtocol(unittest.TestCase):
    def test_primary_color_tolerates_gamma_and_display_shift(self) -> None:
        self.assertEqual(classify_primary_rgb((18, 225, 22)), "green")
        self.assertEqual(classify_primary_rgb((235, 15, 240)), "magenta")
        # macOS Display P3 -> sRGB 실측 원색 값
        self.assertEqual(classify_primary_rgb((129, 250, 63)), "green")
        self.assertEqual(classify_primary_rgb((130, 255, 254)), "cyan")
        self.assertEqual(classify_primary_rgb((218, 50, 247)), "magenta")
        self.assertEqual(classify_primary_rgb((255, 250, 66)), "yellow")
        self.assertIsNone(classify_primary_rgb((100, 180, 90)))

    def test_auto_locate_and_decode_across_scales_and_scopes(self) -> None:
        for scale in (1, 2):
            for scope in ("none", "playerOnly", "all"):
                w, h, px = _render_synthetic_strip(
                    width=400,
                    height=160,
                    offset_x=25,
                    offset_y=18,
                    scale=scale,
                    power_scope=scope,  # type: ignore[arg-type]
                    color_shift=(12, -14, 10),
                )

                def sample(
                    x: int,
                    y: int,
                    buf: dict[tuple[int, int], tuple[int, int, int]] = px,
                ) -> tuple[int, int, int] | None:
                    return buf.get((x, y), (40, 40, 40))

                found = find_hexparty_in_image(w, h, sample)
                self.assertIsNotNone(found, f"scale={scale}, scope={scope}")
                assert found is not None
                tl, br, detected_scope = found
                self.assertEqual(detected_scope, scope)
                snap = decode_hexparty_grid(sample, tl, br)
                self.assertTrue(snap.valid)
                self.assertEqual(snap.units["player"].role, "HEALER")
                self.assertEqual(snap.units["player"].hp_pct, 100)
                self.assertEqual(snap.units["party1"].role, "TANK")
                self.assertEqual(snap.units["party1"].hp_pct, 60)
                self.assertEqual(snap.units["party2"].hp_pct, 35)
                self.assertEqual(snap.units["party3"].status, "out_of_range")
                self.assertEqual(snap.units["party4"].status, "dead")
                if scope == "none":
                    self.assertIsNone(snap.units["player"].mp_pct)
                else:
                    self.assertEqual(snap.units["player"].mp_pct, 70)
                if scope == "all":
                    self.assertTrue(snap.units["party1"].not_mana)
                    self.assertEqual(snap.units["party2"].mp_pct, 50)
                else:
                    self.assertIsNone(snap.units["party2"].mp_pct)

    def test_broken_marker_invalidates_snapshot(self) -> None:
        _, _, px = _render_synthetic_strip(offset_x=10, offset_y=10, scale=1)
        for y in range(10, 13):
            for x in range(10, 13):
                px[(x, y)] = (0, 0, 0)  # 상단 마커 첫 칸 훼손
        snap = decode_hexparty_grid(
            lambda x, y: px.get((x, y), (0, 0, 0)), (10, 10), (73, 36)
        )
        self.assertFalse(snap.valid)

    def test_conditions_party_count_and_drop(self) -> None:
        snap = HexPartySnapshot(
            valid=True,
            power_scope="playerOnly",
            units={
                "player": HexPartyUnitReading("player", "ok", "HEALER", 90, 20),
                "party1": HexPartyUnitReading("party1", "ok", "TANK", 65, None),
                "party2": HexPartyUnitReading("party2", "ok", "OTHER", 70, None),
                "party3": HexPartyUnitReading("party3", "ok", "OTHER", 75, None),
                "party4": HexPartyUnitReading("party4", "dead", None, None, None),
            },
        )
        histories = {
            ("party1", "health"): [(1.0, 95), (1.5, 65)],
        }
        aoe = HexPartyCondition(
            source="HP", target="party_count", max_pct=75, min_count=3
        )
        self.assertTrue(hexparty_condition_matches(aoe, snap, histories, now=1.6))

        drop_cond = HexPartyCondition(
            source="HP", target="tank", delta_mode="drop", delta_pct=25, delta_window_ms=1000
        )
        self.assertTrue(hexparty_condition_matches(drop_cond, snap, histories, now=1.6))
        # 창(1초)이 지나면 급감 해제
        self.assertFalse(hexparty_condition_matches(drop_cond, snap, histories, now=2.5))

    def test_dynamic_action_tank_weight_only_affects_priority_not_filter(self) -> None:
        snap = HexPartySnapshot(
            valid=True,
            power_scope="none",
            units={
                "player": HexPartyUnitReading("player", "ok", "HEALER", 95),
                "party1": HexPartyUnitReading("party1", "ok", "TANK", 65),
                "party2": HexPartyUnitReading("party2", "ok", "OTHER", 60),
                "party3": HexPartyUnitReading("party3", "out_of_range", None, 20),
                "party4": HexPartyUnitReading("party4", "dead", None, None),
            },
        )
        # 탱커 가중치 10%: party1(65-10=55) < party2(60) -> party1 우선, OOR(party3) 제외
        act = HexPartyAction(
            source="HP", max_pct=80, select_by="lowest_pct", tank_weight_pct=10
        )
        self.assertEqual(evaluate_hexparty_action(act, snap, {}, now=1.0), "party1")

        # 탱커 85%는 max_pct=80 필터를 통과 못 해야 함(가중치로 필터 우회 금지)
        snap_high_tank = HexPartySnapshot(
            valid=True,
            power_scope="none",
            units={
                "player": HexPartyUnitReading("player", "ok", "HEALER", 100),
                "party1": HexPartyUnitReading("party1", "ok", "TANK", 85),
                "party2": HexPartyUnitReading("party2", "ok", "OTHER", 75),
            },
        )
        self.assertEqual(
            evaluate_hexparty_action(act, snap_high_tank, {}, now=1.0), "party2"
        )

    def test_cycle_decision_supports_both_binding_modes(self) -> None:
        snap = HexPartySnapshot(
            valid=True,
            power_scope="none",
            units={
                "player": HexPartyUnitReading("player", "ok", "HEALER", 100),
                "party1": HexPartyUnitReading("party1", "ok", "TANK", 50),
                "party2": HexPartyUnitReading("party2", "ok", "OTHER", 80),
            },
        )
        src_evt = {
            "name": "HP",
            "mode": "hexparty",
            "invert": False,
            "key": None,
            "center_x": 0,
            "center_y": 0,
            "dur": None,
            "rand": None,
            "exec": False,
            "group": None,
            "priority": 0,
            "conds": {},
            "gconds": {},
            "runtime_toggle_member": False,
            "region_w": 64,
            "region_h": 27,
            "rel_x": 0,
            "rel_y": 0,
            "hp_target_keys": {"player": "f1", "party1": "f2"},
            "hp_target_delay_s": 0.04,
        }
        act_unit = {
            **src_evt,
            "name": "MacroHeal",
            "mode": "none",
            "exec": True,
            "screenless": True,
            "hp_action": HexPartyAction(
                source="HP",
                max_pct=70,
                binding_mode="unit_keys",
                unit_keys=(("player", "1"), ("party1", "2")),
            ),
            "hp_unit_keys": {"player": "1", "party1": "2"},
        }
        act_two_step = {
            **src_evt,
            "name": "TargetHeal",
            "mode": "none",
            "exec": True,
            "screenless": True,
            "key": "3",
            "hp_action": HexPartyAction(
                source="HP",
                max_pct=70,
                binding_mode="target_then_skill",
            ),
        }
        _, chosen = decide_cycle(
            [src_evt, act_unit, act_two_step],  # type: ignore[list-item]
            {"HP": True},
            {},
            runtime_toggle_active=False,
            gauge_values={},
            gauge_dropping={},
            hexparty_snapshots={"HP": snap},
            hexparty_histories={},
            now=1.0,
        )
        by_name = {e["name"]: e for e in chosen}
        self.assertEqual(by_name["MacroHeal"]["key"], "2")
        self.assertIsNone(by_name["MacroHeal"].get("target_key"))
        self.assertEqual(by_name["TargetHeal"]["target_key"], "f2")
        self.assertEqual(by_name["TargetHeal"]["key"], "3")
        self.assertAlmostEqual(by_name["TargetHeal"]["target_delay_s"], 0.04)

    def test_storage_roundtrip_rename_and_run_composition(self) -> None:
        src = EventModel(
            event_name="HP",
            execute_action=False,
            match_mode="hexparty",
            latest_position=(20, 20),
            clicked_position=(0, 0),
            hexparty_end_position=(83, 46),
            hexparty_target_keys={"player": "f1", "party1": "f2"},
            hexparty_target_delay_ms=50,
        )
        heal = EventModel(
            event_name="FlashHeal",
            execute_action=True,
            key_to_enter="1",
            hexparty_conditions=[
                HexPartyCondition(source="HP", target="player", metric="power", min_pct=20)
            ],
            hexparty_action=HexPartyAction(
                source="HP",
                max_pct=75,
                tank_weight_pct=10,
                binding_mode="target_then_skill",
                unit_cooldown_ms=10000,
            ),
        )
        profile = ProfileModel(name="Healer", event_list=[src, heal])
        reloaded = profile_from_dict(profile_to_dict(profile))
        self.assertEqual(len(reloaded.event_list), 2)
        self.assertEqual(reloaded.event_list[0].hexparty_target_delay_ms, 50)
        self.assertEqual(reloaded.event_list[0].hexparty_target_keys["party1"], "f2")
        self.assertEqual(reloaded.event_list[1].hexparty_action.tank_weight_pct, 10)  # type: ignore[union-attr]
        self.assertEqual(reloaded.event_list[1].hexparty_action.unit_cooldown_ms, 10000)  # type: ignore[union-attr]

        rename_condition_references(reloaded.event_list, "HP", "PartyHP")
        self.assertEqual(reloaded.event_list[1].hexparty_conditions[0].source, "PartyHP")
        self.assertEqual(reloaded.event_list[1].hexparty_action.source, "PartyHP")  # type: ignore[union-attr]

        session = compose_run_session([("Healer", reloaded)])
        self.assertTrue(session.ok)
        self.assertEqual(
            session.events[1].hexparty_action.source, "Healer/PartyHP"  # type: ignore[union-attr]
        )

        remove_condition_references(reloaded.event_list, "PartyHP")
        self.assertEqual(reloaded.event_list[1].hexparty_conditions, [])
        self.assertIsNone(reloaded.event_list[1].hexparty_action)

    def test_unit_cooldown_skips_cooling_unit_and_picks_next(self) -> None:
        snap = HexPartySnapshot(
            valid=True,
            power_scope="none",
            units={
                "player": HexPartyUnitReading("player", "ok", "HEALER", hp_pct=80),
                "party1": HexPartyUnitReading("party1", "ok", "TANK", hp_pct=60),
                "party2": HexPartyUnitReading("party2", "ok", "OTHER", hp_pct=70),
            },
        )
        action = HexPartyAction(
            source="HP", max_pct=85, unit_cooldown_ms=10000
        )
        self.assertEqual(evaluate_hexparty_action(action, snap, {}, 1.0), "party1")
        self.assertEqual(
            evaluate_hexparty_action(action, snap, {}, 1.0, blocked_units={"party1"}),
            "party2",
        )
        self.assertEqual(
            evaluate_hexparty_action(
                action, snap, {}, 1.0, blocked_units={"party1", "party2"}
            ),
            "player",
        )
        self.assertIsNone(
            evaluate_hexparty_action(
                action, snap, {}, 1.0, blocked_units={"party1", "party2", "player"}
            )
        )

    def test_default_target_keys_match_ingame_f1_to_f5(self) -> None:
        from app.domain.hexparty import HEXPARTY_DEFAULT_TARGET_KEYS

        self.assertEqual(
            HEXPARTY_DEFAULT_TARGET_KEYS,
            {
                "player": "F1",
                "party1": "F2",
                "party2": "F3",
                "party3": "F4",
                "party4": "F5",
            },
        )


class TestHexPartyAuditRegressions(unittest.TestCase):
    def test_unmapped_first_unit_skips_to_mapped_unit_and_no_keys_disables_state(self) -> None:
        from app.domain.hexparty import HexPartyAction, HexPartySnapshot, HexPartyUnitReading
        from app.engine.cycle_decision import decide_cycle

        snap = HexPartySnapshot(
            valid=True,
            units={
                "player": HexPartyUnitReading(unit="player", status="ok", hp_pct=90),
                "party1": HexPartyUnitReading(unit="party1", status="ok", hp_pct=20),
                "party2": HexPartyUnitReading(unit="party2", status="ok", hp_pct=50),
            },
        )
        action = HexPartyAction(
            source="HP",
            max_pct=80,
            binding_mode="unit_keys",
            unit_keys=(("party2", "F2"),),
        )
        evt = {
            "name": "Heal",
            "mode": "none",
            "screenless": True,
            "invert": False,
            "key": None,
            "center_x": 0,
            "center_y": 0,
            "dur": None,
            "rand": None,
            "exec": True,
            "group": None,
            "priority": 0,
            "conds": {},
            "gconds": {},
            "hp_conds": [],
            "hp_action": action,
            "hp_unit_keys": {"party2": "F2"},
            "runtime_toggle_member": False,
            "wait": False,
            "region_w": 1,
            "region_h": 1,
            "rel_x": 0,
            "rel_y": 0,
        }
        states, runnable = decide_cycle(
            [evt],
            {},
            {},
            runtime_toggle_active=True,
            gauge_values={},
            gauge_dropping={},
            hexparty_snapshots={"HP": snap},
        )
        self.assertTrue(states["Heal"])
        self.assertEqual(runnable[0]["key"], "F2")
        self.assertEqual(runnable[0]["hp_selected_unit"], "party2")

        no_key_evt = dict(evt, hp_unit_keys={})
        states2, runnable2 = decide_cycle(
            [no_key_evt],
            {},
            {},
            runtime_toggle_active=True,
            gauge_values={},
            gauge_dropping={},
            hexparty_snapshots={"HP": snap},
        )
        self.assertFalse(states2["Heal"])
        self.assertEqual(runnable2, [])

    def test_runtime_toggle_allows_unit_keys_action_and_detects_key_conflict(self) -> None:
        from app.domain.hexparty import HexPartyAction
        from app.domain.models import EventModel, ProfileModel, UserSettings
        from app.domain.runtime_toggle import collect_runtime_toggle_validation_errors

        action = HexPartyAction(
            source="HP",
            max_pct=80,
            binding_mode="unit_keys",
            unit_keys=(("party1", "F6"),),
        )
        evt = EventModel(
            event_name="Heal",
            key_to_enter=None,
            runtime_toggle_member=True,
            hexparty_action=action,
        )
        settings = UserSettings(toggle_start_stop_mac=False, start_stop_key="DISABLED")
        ok_profile = ProfileModel(
            runtime_toggle_enabled=True, runtime_toggle_key="F7", event_list=[evt]
        )
        self.assertEqual(
            collect_runtime_toggle_validation_errors(
                ok_profile, [evt], settings=settings, os_name="Darwin"
            ),
            [],
        )
        bad_profile = ProfileModel(
            runtime_toggle_enabled=True, runtime_toggle_key="F6", event_list=[evt]
        )
        errs = collect_runtime_toggle_validation_errors(
            bad_profile, [evt], settings=settings, os_name="Darwin"
        )
        self.assertTrue(any("F6" in e for e in errs), errs)

    def test_usage_text_includes_hexparty_details(self) -> None:
        from app.domain.display_text import usage_text
        from app.domain.hexparty import HexPartyAction, HexPartyCondition
        from app.domain.models import EventModel

        user = EventModel(
            event_name="Heal",
            hexparty_conditions=[HexPartyCondition(source="HP", target="player", max_pct=60)],
            hexparty_action=HexPartyAction(source="HP", max_pct=80),
        )
        text = usage_text(user, "HP")
        self.assertIn("Heal (", text)
        self.assertIn("60%", text)


if __name__ == "__main__":
    unittest.main()
