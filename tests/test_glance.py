"""Glance `/gl sync` 마커 디코딩, 화면 스캔, 작업 공간 일괄 생성·갱신 테스트."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.domain.glance import (
    GLANCE_LEFT_SIG,
    GLANCE_RIGHT_SIG,
    GLANCE_SYNC_CELL_W,
    GLANCE_SYNC_GAP,
    classify_glance_primary,
    find_glance_all_in_image,
    find_glance_gauges_in_image,
)
from app.domain.models import EventModel, GaugeCondition, ProfileModel, UserSettings
from app.engine.glance_probe import scan_glance_on_screen
from app.engine.image_frame import ImageFrame
from app.presenters.workspace_glance import GlanceImportPlan, GlancePixelImportPlan
from app.presenters.workspace_model import WorkspaceModel
from app.storage.profile_storage import save_profile

_PALETTE_RGB = [
    (255, 0, 0),    # 0 red
    (0, 255, 0),    # 1 green
    (0, 0, 255),    # 2 blue
    (0, 255, 255),  # 3 cyan
    (255, 0, 255),  # 4 magenta
    (255, 255, 0),  # 5 yellow
]
_NAME_TO_IDX = {
    "red": 0,
    "green": 1,
    "blue": 2,
    "cyan": 3,
    "magenta": 4,
    "yellow": 5,
}


def _draw_glance_sync_row(
    img: Image.Image,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    sync_id: int,
    cells: int,
    fill_rgb: tuple[int, int, int],
    empty_rgb: tuple[int, int, int] = (41, 41, 41),
    scale: float = 1.0,
) -> None:
    """Glance `Core/Cells.lua`의 `Cells.Layout` + `Cells.RenderSync` 규격대로 합성 이미지를 그린다."""
    px = img.load()
    assert px is not None

    def fill_rect(x0: float, y0: float, w: float, h: float, rgb: tuple[int, int, int]) -> None:
        ix0, iy0 = int(round(x0)), int(round(y0))
        ix1, iy1 = int(round(x0 + w)), int(round(y0 + h))
        for yy in range(max(0, iy0), min(img.height, iy1)):
            for xx in range(max(0, ix0), min(img.width, ix1)):
                px[xx, yy] = rgb

    rw = width * scale
    rh = height * scale
    # 1px black outline outside the row
    fill_rect(x - scale, y - scale, rw + 2 * scale, rh + 2 * scale, (0, 0, 0))
    fill_rect(x, y, rw, rh, (0, 0, 0))

    gap_logical = 1 if cells > 10 else 2
    gap_px = gap_logical * scale
    cell_w = (rw - (cells - 1) * gap_px) / cells
    for i in range(cells):
        cx = x + i * (cell_w + gap_px)
        color = fill_rgb if i % 2 == 0 else empty_rgb
        fill_rect(cx, y, cell_w, rh, color)

    mw = GLANCE_SYNC_CELL_W * scale
    mgap = GLANCE_SYNC_GAP * scale
    mh = max(4.0 * scale, rh)
    left_codes = [
        _NAME_TO_IDX[GLANCE_LEFT_SIG[0]],
        _NAME_TO_IDX[GLANCE_LEFT_SIG[1]],
        _NAME_TO_IDX[GLANCE_LEFT_SIG[2]],
        sync_id // 6,
        sync_id % 6,
        cells // 6,
        cells % 6,
    ]
    for i, code in enumerate(left_codes):
        ox = x - mgap - (7 - i) * mw
        fill_rect(ox, y, mw, mh, _PALETTE_RGB[code])
    right_codes = [_NAME_TO_IDX[c] for c in GLANCE_RIGHT_SIG]
    for i, code in enumerate(right_codes):
        ox = x + rw + mgap + i * mw
        fill_rect(ox, y, mw, mh, _PALETTE_RGB[code])


class _FakeView:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.events_changed_calls: int = 0

    def on_opened(self) -> None:
        pass

    def on_events_changed(self, select: list[EventModel] | None = None) -> None:
        self.events_changed_calls += 1

    def on_catalog_changed(self) -> None:
        pass

    def on_save_state_changed(self) -> None:
        pass

    def on_status(self, text: str) -> None:
        self.statuses.append(text)

    def show_error(self, message: str) -> None:
        pass

    def commit_pending_edits(self) -> None:
        pass


class _FakeBackend:
    def __init__(self, frame: ImageFrame | None) -> None:
        self._frame = frame
        self.closed = False

    def grab(self, groups: list[dict[str, object]]) -> list[ImageFrame | None]:
        return [self._frame]

    def close(self) -> None:
        self.closed = True


class TestGlanceDomain(unittest.TestCase):
    def test_classify_primary_handles_p3_shift(self) -> None:
        self.assertEqual(classify_glance_primary((255, 0, 255)), "magenta")
        self.assertEqual(classify_glance_primary((129, 250, 63)), "green")
        self.assertEqual(classify_glance_primary((130, 255, 254)), "cyan")
        self.assertIsNone(classify_glance_primary((41, 41, 41)))
        self.assertIsNone(classify_glance_primary((255, 255, 255)))
        self.assertIsNone(classify_glance_primary((0, 0, 0)))

    def test_detects_all_seven_rows_at_1x_and_1_5x_scale(self) -> None:
        rows = [
            (1, 150, 10, 4, (51, 204, 51)),    # player_health
            (2, 150, 10, 10, (51, 115, 255)),  # player_power
            (3, 150, 10, 5, (255, 209, 25)),   # player_combo
            (4, 150, 10, 4, (51, 204, 51)),    # pet_health
            (5, 150, 10, 4, (51, 115, 255)),   # pet_power
            (6, 168, 6, 20, (178, 89, 255)),   # target_health (20 cells, narrow gap)
            (7, 32, 32, 3, (230, 51, 51)),     # engaged (3 cells)
        ]
        for scale in (1.0, 1.5):
            img = Image.new("RGB", (600, 400), (24, 30, 38))
            y_cursor = 20
            for sync_id, w, h, cells, fill in rows:
                _draw_glance_sync_row(
                    img,
                    x=100,
                    y=y_cursor,
                    width=w,
                    height=h,
                    sync_id=sync_id,
                    cells=cells,
                    fill_rgb=fill,
                    scale=scale,
                )
                y_cursor += int(round((h + 14) * scale))

            px = img.load()
            assert px is not None
            w_img, h_img = img.width, img.height
            detected = find_glance_gauges_in_image(
                w_img,
                h_img,
                lambda x, y, _px=px, _w=w_img, _h=h_img: _px[x, y]
                if 0 <= x < _w and 0 <= y < _h
                else None,
            )
            self.assertEqual([g.sync_id for g in detected], [1, 2, 3, 4, 5, 6, 7])
            for g, (_, _, _, expected_cells, expected_fill) in zip(detected, rows, strict=True):
                self.assertEqual(g.cells, expected_cells, f"scale={scale} id={g.sync_id}")
                self.assertEqual(g.fill_rgb, expected_fill, f"scale={scale} id={g.sync_id}")
                self.assertEqual(g.empty_rgb, (41, 41, 41), f"scale={scale} id={g.sync_id}")
                self.assertTrue(g.verified, f"scale={scale} id={g.sync_id} not verified")


class TestGlanceProbeAndWorkspace(unittest.TestCase):
    def test_scan_glance_on_screen_returns_items_and_thumbnails(self) -> None:
        img = Image.new("RGB", (320, 120), (15, 15, 20))
        _draw_glance_sync_row(
            img, x=80, y=30, width=120, height=10, sync_id=1, cells=4, fill_rgb=(50, 200, 50)
        )
        frame = ImageFrame.from_rgb_image(img)

        result = scan_glance_on_screen(
            (img.width, img.height),
            opener=lambda _groups: _FakeBackend(frame),
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0].gauge.sync_id, 1)
        self.assertEqual(result.items[0].gauge.cells, 4)
        self.assertGreater(result.items[0].thumbnail.width, 120)

        empty_img = Image.new("RGB", (100, 100), (10, 10, 10))
        empty_frame = ImageFrame.from_rgb_image(empty_img)
        not_found = scan_glance_on_screen(
            (100, 100), opener=lambda _groups: _FakeBackend(empty_frame)
        )
        self.assertFalse(not_found.ok)
        self.assertEqual(not_found.error, "not_found")

    def test_workspace_import_updates_existing_gauge_and_preserves_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()
            run_sets_path = root / "run_sets.json"

            old_hp = EventModel(
                event_name="내 HP",
                execute_action=False,
                match_mode="gauge",
                latest_position=(10, 10),
                clicked_position=(0, 0),
                gauge_end_position=(50, 10),
                ref_pixel_value=(10, 200, 10),
                gauge_empty_value=(30, 30, 30),
                gauge_cells=10,
                gauge_drop_cells=3,
            )
            heal = EventModel(
                event_name="치유",
                execute_action=True,
                key_to_enter="1",
                gauge_conditions={"내 HP": GaugeCondition(max_cells=5)},
            )
            save_profile(
                profiles_dir,
                ProfileModel(name="demo", event_list=[old_hp, heal]),
            )

            view = _FakeView()
            model = WorkspaceModel(
                view,
                profiles_dir=profiles_dir,
                run_sets_path=run_sets_path,
                scheduler=lambda _ms, fn: (fn(), lambda: None)[1],
                running_getter=lambda: False,
                settings_getter=lambda: UserSettings(language="ko"),
                on_catalog_changed=lambda _n=None: None,
                on_run_set_renamed=lambda _o, _n: None,
            )
            model.open_profile("demo")

            img = Image.new("RGB", (400, 160), (20, 20, 20))
            _draw_glance_sync_row(
                img, x=80, y=30, width=150, height=10, sync_id=1, cells=4, fill_rgb=(51, 204, 51)
            )
            _draw_glance_sync_row(
                img, x=80, y=70, width=32, height=32, sync_id=7, cells=3, fill_rgb=(230, 51, 51)
            )
            px = img.load()
            assert px is not None
            detected = find_glance_gauges_in_image(
                img.width, img.height, lambda x, y: px[x, y]
            )
            self.assertEqual(len(detected), 2)

            plans = [
                # 기존 다른 이름 게이지("내 HP")에 연결해 갱신
                GlanceImportPlan(detected=detected[0], target_name="내 HP"),
                # 새 게이지 생성("주변 적 수")
                GlanceImportPlan(detected=detected[1], target_name=None, new_name="주변 적 수"),
            ]
            touched = model.apply_glance_import(plans)
            self.assertEqual(len(touched), 2)

            # 기존 게이지 이름과 조건이 유지되며 10칸(≤5) → 4칸(≤2)로 비율 리스케일됨
            hp_evt = next(e for e in model.profile.event_list if e.event_name == "내 HP")
            self.assertEqual(hp_evt.gauge_cells, 4)
            self.assertEqual(hp_evt.ref_pixel_value, (51, 204, 51))
            self.assertEqual(hp_evt.gauge_empty_value, (41, 41, 41))
            heal_evt = next(e for e in model.profile.event_list if e.event_name == "치유")
            self.assertEqual(heal_evt.gauge_conditions["내 HP"], GaugeCondition(max_cells=2))

            # 새 게이지 생성 확인
            en_evt = next(e for e in model.profile.event_list if e.event_name == "주변 적 수")
            self.assertTrue(en_evt.is_gauge())
            self.assertEqual(en_evt.gauge_cells, 3)

            # 한 번의 undo로 일괄 원복
            model.undo()
            self.assertEqual([e.event_name for e in model.profile.event_list], ["내 HP", "치유"])
            restored_hp = next(e for e in model.profile.event_list if e.event_name == "내 HP")
            self.assertEqual(restored_hp.gauge_cells, 10)
            restored_heal = next(e for e in model.profile.event_list if e.event_name == "치유")
            self.assertEqual(restored_heal.gauge_conditions["내 HP"], GaugeCondition(max_cells=5))

    def test_detects_state_boxes_and_spell_slots_and_imports_pixel_states(self) -> None:
        img = Image.new("RGB", (500, 300), (18, 22, 28))
        px = img.load()
        assert px is not None

        def fill(x0: float, y0: float, w: float, h: float, rgb: tuple[int, int, int]) -> None:
            for yy in range(max(0, int(round(y0))), min(img.height, int(round(y0 + h)))):
                for xx in range(max(0, int(round(x0))), min(img.width, int(round(x0 + w)))):
                    px[xx, yy] = rgb

        def draw_markers(x: int, y: int, rw: int, rh: int, sync_id: int, param: int) -> None:
            left_codes = [
                _NAME_TO_IDX[GLANCE_LEFT_SIG[0]],
                _NAME_TO_IDX[GLANCE_LEFT_SIG[1]],
                _NAME_TO_IDX[GLANCE_LEFT_SIG[2]],
                sync_id // 6,
                sync_id % 6,
                param // 6,
                param % 6,
            ]
            for i, code in enumerate(left_codes):
                fill(x - GLANCE_SYNC_GAP - (7 - i) * GLANCE_SYNC_CELL_W, y, GLANCE_SYNC_CELL_W, max(4, rh), _PALETTE_RGB[code])
            for i, name in enumerate(GLANCE_RIGHT_SIG):
                fill(x + rw + GLANCE_SYNC_GAP + i * GLANCE_SYNC_CELL_W, y, GLANCE_SYNC_CELL_W, max(4, rh), _PALETTE_RGB[_NAME_TO_IDX[name]])

        # 1) CombatUI (sync_id=16, 2 stripes: combat red, idle green)
        fill(80, 20, 16, 32, (230, 51, 51))
        fill(96, 20, 16, 32, (51, 217, 64))
        draw_markers(80, 20, 32, 32, 16, 2)

        # 1b) MovingUI (sync_id=23, 2 stripes: moving orange, still green)
        fill(200, 20, 16, 32, (255, 140, 26))
        fill(216, 20, 16, 32, (51, 217, 64))
        draw_markers(200, 20, 32, 32, 23, 2)

        # 2) DruidFormUI (sync_id=20, 5 stripes)
        form_colors = [(217, 217, 217), (255, 217, 25), (191, 51, 38), (51, 204, 76), (178, 89, 242)]
        for i, col in enumerate(form_colors):
            fill(80 + i * 10, 70, 10, 20, col)
        draw_markers(80, 70, 50, 20, 20, 5)

        # 3) TargetUI slots (sync_id=28, max_slots=6, active slots 1 and 3 only)
        slot_w, gap, box_h = 32, 2, 8
        total_w = 6 * slot_w + 5 * gap
        slot_colors = [(230, 51, 51), (41, 41, 41), (255, 140, 25)]
        for slot_idx in (0, 2):
            sx = 80 + slot_idx * (slot_w + gap)
            # Icon above
            fill(sx, 150 - slot_w - 1, slot_w, slot_w, (90, 120, 180))
            for si, col in enumerate(slot_colors):
                fill(sx + si * (slot_w / 3), 150, slot_w / 3, box_h, col)
        draw_markers(80, 150, total_w, box_h, 28, 6)

        all_det = find_glance_all_in_image(img.width, img.height, lambda x, y: px[x, y])
        by_key = {p.item_key: p for p in all_det.pixels}
        self.assertIn("combat", by_key)
        self.assertEqual(by_key["combat"].states[0].rgb, (230, 51, 51))
        self.assertIn("moving", by_key)
        self.assertEqual(by_key["moving"].sync_id, 23)
        self.assertEqual(by_key["moving"].default_state_index, 0)
        self.assertEqual(by_key["moving"].states[0].key, "moving")
        self.assertEqual(by_key["moving"].states[0].rgb, (255, 140, 26))
        self.assertEqual(by_key["moving"].states[1].key, "still")
        self.assertEqual(by_key["moving"].states[1].rgb, (51, 217, 64))
        self.assertIn("druid_form:cat", by_key)
        self.assertIn("druid_form:bear", by_key)
        self.assertEqual(by_key["druid_form:cat"].states[0].rgb, (255, 217, 25))
        self.assertIn("target_cues:1", by_key)
        self.assertIn("target_cues:3", by_key)
        self.assertNotIn("target_cues:2", by_key)
        # Default state for TargetUI is "ok" (index 1 -> (41, 41, 41))
        self.assertEqual(by_key["target_cues:1"].default_state_index, 1)
        self.assertEqual(by_key["target_cues:1"].states[1].rgb, (41, 41, 41))

        # Apply pixel import updating an existing state and creating a new one
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profiles_dir = root / "profiles"
            profiles_dir.mkdir()
            existing_combat = EventModel(
                event_name="전투 중",
                execute_action=False,
                match_mode="pixel",
                latest_position=(1, 1),
                clicked_position=(0, 0),
                ref_pixel_value=(1, 2, 3),
            )
            save_profile(profiles_dir, ProfileModel(name="p", event_list=[existing_combat]))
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
            self.assertEqual(
                model.suggest_glance_pixel_target_name(by_key["combat"]), "전투 중"
            )
            model.apply_glance_import(
                [],
                [
                    GlancePixelImportPlan(by_key["combat"], state_index=0, target_name="전투 중"),
                    GlancePixelImportPlan(by_key["target_cues:1"], state_index=1, new_name="적 효과 - 도려내기"),
                ],
            )
            combat_evt = next(e for e in model.profile.event_list if e.event_name == "전투 중")
            self.assertEqual(combat_evt.ref_pixel_value, (230, 51, 51))
            dot_evt = next(e for e in model.profile.event_list if e.event_name == "적 효과 - 도려내기")
            self.assertEqual(dot_evt.ref_pixel_value, (41, 41, 41))
            self.assertFalse(dot_evt.execute_action)


if __name__ == "__main__":
    unittest.main()
