import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.domain.models import EventModel, ProfileModel
from app.storage.modkey_sets_storage import (
    coerce_modification_keys,
)
from app.storage.profile_storage import (
    copy_profile,
    delete_profile_files,
    ensure_quick_profile,
    event_from_dict,
    event_to_dict,
    list_profile_names,
    load_profile,
    load_profile_favorites,
    profile_to_dict,
    raw_profile_has_unused_data,
    rename_profile_files,
    save_profile,
)


class TestProfileJsonStorage(unittest.TestCase):
    def test_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            held = Image.new("RGB", (3, 3), color=(10, 20, 30))
            evt = EventModel(
                event_name="E1",
                capture_size=(320, 180),
                latest_position=(100, 200),
                clicked_position=(10, 20),
                held_screenshot=held,
                ref_pixel_value=(10, 20, 30),
                key_to_enter="F1",
                match_mode="pixel",
                invert_match=False,
                region_size=None,
                execute_action=True,
                group_id="G",
                priority=7,
                conditions={"Other": True},
                runtime_toggle_member=True,
            )
            p = ProfileModel(
                name="P1",
                event_list=[evt],
                favorite=True,
                runtime_toggle_enabled=True,
                runtime_toggle_key="F6",
            )
            save_profile(prof_dir, p, name="P1")

            raw = json.loads((prof_dir / "P1.json").read_text(encoding="utf-8"))
            self.assertIn("events", raw)
            self.assertEqual(len(raw["events"]), 1)
            self.assertIn("held_screenshot", raw["events"][0])
            self.assertTrue(raw["events"][0]["runtime_toggle_member"])
            self.assertTrue(raw["profile"]["runtime_toggle_enabled"])
            self.assertEqual(raw["profile"]["runtime_toggle_key"], "F6")

            p2 = load_profile(prof_dir, "P1", migrate=False)
            self.assertEqual(p2.name, "P1")
            self.assertTrue(p2.favorite)
            self.assertEqual(len(p2.event_list), 1)
            e2 = p2.event_list[0]
            self.assertIsNotNone(e2.held_screenshot)
            self.assertEqual(e2.held_screenshot.size, (3, 3))
            self.assertEqual(e2.capture_size, (320, 180))
            self.assertTrue(e2.runtime_toggle_member)
            self.assertTrue(p2.runtime_toggle_enabled)
            self.assertEqual(p2.runtime_toggle_key, "F6")

    def test_json_roundtrip_keeps_mouse_runtime_toggle_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            for trigger in ("W_UP", "W_DN", "MB_3", "MB_4"):
                profile = ProfileModel(
                    name=f"P-{trigger}",
                    event_list=[
                        EventModel(
                            event_name="Extra",
                            key_to_enter="A",
                            runtime_toggle_member=True,
                        )
                    ],
                    runtime_toggle_enabled=True,
                    runtime_toggle_key=trigger,
                )
                save_profile(prof_dir, profile, name=profile.name)

                loaded = load_profile(prof_dir, profile.name, migrate=False)
                self.assertEqual(loaded.runtime_toggle_key, trigger)

    def test_json_roundtrip_keeps_mouse_action_keys(self):
        keys = ("M_LEFT", "M_RIGHT", "M_MIDDLE", "MB_3", "MB_4", "W_UP", "W_DN")
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            profile = ProfileModel(
                name="Mouse",
                event_list=[EventModel(event_name=k, key_to_enter=k) for k in keys],
            )
            save_profile(prof_dir, profile, name=profile.name)

            loaded = load_profile(prof_dir, profile.name, migrate=False)
        self.assertEqual([e.key_to_enter for e in loaded.event_list], list(keys))

    def test_load_profile_normalizes_duplicate_and_blank_event_names_from_json(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            payload = {
                "schema_version": 1,
                "profile": {
                    "name": "Legacy",
                    "favorite": False,
                    "modification_keys": None,
                },
                "events": [
                    {"event_name": "A", "key_to_enter": "X"},
                    {"event_name": "A", "key_to_enter": "Y"},
                    {"event_name": "  ", "key_to_enter": "Z"},
                ],
            }
            (prof_dir / "Legacy.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )

            loaded = load_profile(prof_dir, "Legacy", migrate=False)

            self.assertEqual(
                [evt.event_name for evt in loaded.event_list],
                ["A", "A (2)", "Event 3"],
            )
            raw = json.loads((prof_dir / "Legacy.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [evt["event_name"] for evt in raw["events"]],
                ["A", "A", "  "],
            )

    def test_save_profile_preserves_unrecognized_runtime_toggle_key(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            profile = ProfileModel(
                name="CrossOs",
                event_list=[EventModel(event_name="Extra", runtime_toggle_member=True)],
                runtime_toggle_enabled=True,
                runtime_toggle_key="Alt",
            )

            save_profile(prof_dir, profile, name=profile.name)

            raw = json.loads((prof_dir / "CrossOs.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["profile"]["runtime_toggle_key"], "Alt")

    def test_load_profile_invalid_json_falls_back_without_overwriting_file(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            path = prof_dir / "Broken.json"
            path.write_text("{bad", encoding="utf-8")

            loaded = load_profile(prof_dir, "Broken", migrate=True)

            self.assertEqual(loaded.name, "Broken")
            self.assertEqual(loaded.event_list, [])
            self.assertEqual(path.read_text(encoding="utf-8"), "{bad")

    def test_load_profile_non_object_root_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            (prof_dir / "Broken.json").write_text("[]", encoding="utf-8")

            loaded = load_profile(prof_dir, "Broken", migrate=True)

            self.assertEqual(loaded.name, "Broken")
            self.assertEqual(loaded.event_list, [])

    def test_load_profile_ignores_invalid_shape_without_crashing(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            payload = {
                "profile": [],
                "events": [
                    "bad",
                    {"event_name": "BadPriority", "priority": "oops"},
                    {"event_name": "BadXY", "capture_size": ["x", "y"]},
                ],
            }
            (prof_dir / "Mixed.json").write_text(json.dumps(payload), encoding="utf-8")

            loaded = load_profile(prof_dir, "Mixed", migrate=False)

            self.assertEqual(len(loaded.event_list), 2)
            self.assertEqual(loaded.event_list[0].priority, 0)
            self.assertEqual(loaded.event_list[1].capture_size, (100, 100))

    def test_load_profile_skips_migration_when_invalid_data_was_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            path = prof_dir / "Mixed.json"
            payload = {
                "profile": {"name": "Mixed"},
                "events": [
                    {"event_name": "A", "key_to_enter": "X"},
                    {"event_name": "A", "key_to_enter": "Y"},
                    "bad",
                ],
            }
            path.write_text(json.dumps(payload), encoding="utf-8")

            loaded = load_profile(prof_dir, "Mixed", migrate=True)
            raw = json.loads(path.read_text(encoding="utf-8"))

            self.assertEqual(
                [evt.event_name for evt in loaded.event_list], ["A", "A (2)"]
            )
            self.assertEqual(raw["events"][1]["event_name"], "A")
            self.assertEqual(raw["events"][2], "bad")

class TestRenameProfileFiles(unittest.TestCase):
    """rename_profile_files: 프로필 파일 이름 변경"""

    def test_rename_json(self):
        """JSON 파일 이름 변경"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(prof_dir, ProfileModel(name="Old", event_list=[]), name="Old")
            rename_profile_files(prof_dir, "Old", "New")
            self.assertFalse((prof_dir / "Old.json").exists())
            self.assertTrue((prof_dir / "New.json").exists())

    def test_rename_to_existing_raises(self):
        """이미 존재하는 이름으로 변경 시 FileExistsError"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(prof_dir, ProfileModel(name="A", event_list=[]), name="A")
            save_profile(prof_dir, ProfileModel(name="B", event_list=[]), name="B")
            with self.assertRaises(FileExistsError):
                rename_profile_files(prof_dir, "A", "B")

    def test_rename_empty_name_raises(self):
        """빈 이름으로 변경 시 ValueError"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(prof_dir, ProfileModel(name="A", event_list=[]), name="A")
            with self.assertRaises(ValueError):
                rename_profile_files(prof_dir, "A", "")


class TestCopyProfile(unittest.TestCase):
    """copy_profile: 프로필 복사"""

    def test_copy_normal(self):
        """정상 복사"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            evt = EventModel(event_name="E1", key_to_enter="A")
            save_profile(
                prof_dir, ProfileModel(name="Src", event_list=[evt]), name="Src"
            )
            copy_profile(prof_dir, "Src", "Dst")

            self.assertTrue((prof_dir / "Dst.json").exists())
            dst = load_profile(prof_dir, "Dst")
            self.assertEqual(dst.name, "Dst")
            self.assertEqual(len(dst.event_list), 1)
            self.assertEqual(dst.event_list[0].event_name, "E1")

    def test_copy_duplicate_name_raises(self):
        """중복 이름으로 복사 시 FileExistsError"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(prof_dir, ProfileModel(name="A", event_list=[]), name="A")
            with self.assertRaises(FileExistsError):
                copy_profile(prof_dir, "A", "A")

    def test_copy_empty_name_raises(self):
        """빈 이름으로 복사 시 ValueError"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(prof_dir, ProfileModel(name="A", event_list=[]), name="A")
            with self.assertRaises(ValueError):
                copy_profile(prof_dir, "A", "  ")


class TestDeleteProfileFiles(unittest.TestCase):
    """delete_profile_files: 프로필 삭제"""

    def test_delete_existing(self):
        """정상 삭제"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(prof_dir, ProfileModel(name="X", event_list=[]), name="X")
            self.assertTrue((prof_dir / "X.json").exists())
            delete_profile_files(prof_dir, "X")
            self.assertFalse((prof_dir / "X.json").exists())

    def test_delete_nonexistent_no_error(self):
        """존재하지 않는 파일 삭제 시 에러 없음"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            delete_profile_files(prof_dir, "NonExistent")  # should not raise


class TestListProfileNames(unittest.TestCase):
    """list_profile_names: 프로필 이름 목록"""

    def test_json_profiles_are_listed(self):
        """JSON 프로필 목록"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(
                prof_dir, ProfileModel(name="Alpha", event_list=[]), name="Alpha"
            )
            names = list_profile_names(prof_dir)
            self.assertIn("Alpha", names)

    def test_quick_first(self):
        """Quick 프로필이 항상 첫 번째"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(
                prof_dir, ProfileModel(name="Zebra", event_list=[]), name="Zebra"
            )
            save_profile(
                prof_dir, ProfileModel(name="Quick", event_list=[]), name="Quick"
            )
            names = list_profile_names(prof_dir)
            self.assertEqual(names[0], "Quick")

    def test_empty_directory(self):
        """빈 디렉토리"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            names = list_profile_names(prof_dir)
            self.assertEqual(names, [])

    def test_leftover_tmp_file_is_not_listed(self):
        """원자적 쓰기 임시 파일(X.json.tmp)은 목록에 잡히지 않는다"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            (prof_dir / "Ghost.json.tmp").write_text("{}", encoding="utf-8")
            save_profile(
                prof_dir, ProfileModel(name="Alpha", event_list=[]), name="Alpha"
            )
            self.assertEqual(list_profile_names(prof_dir), ["Alpha"])
            self.assertFalse((prof_dir / "Alpha.json.tmp").exists())

    def test_saved_file_format(self):
        """indent 2, 비ASCII 그대로, 끝 개행 없음"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            profile = ProfileModel(name="전투", event_list=[])
            path = save_profile(prof_dir, profile, name="전투")
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                json.dumps(profile_to_dict(profile), ensure_ascii=False, indent=2),
            )
            self.assertIn("전투", path.read_text(encoding="utf-8"))


class TestEventRoundtrip(unittest.TestCase):
    """event_to_dict / event_from_dict: 직접 roundtrip"""

    def test_full_field_roundtrip(self):
        """전체 필드 roundtrip"""
        held = Image.new("RGB", (4, 4), color=(50, 100, 150))
        evt = EventModel(
            event_name="Round",
            capture_size=(444, 222),
            latest_position=(10, 20),
            clicked_position=(5, 15),
            held_screenshot=held,
            ref_pixel_value=(50, 100, 150),
            key_to_enter="B",
            press_duration_ms=200.0,
            randomization_ms=30.0,
            match_mode="region",
            invert_match=True,
            region_size=(20, 30),
            execute_action=False,
            group_id="GroupA",
            priority=3,
            conditions={"Dep": False},
        )
        evt.use_event = False

        d = event_to_dict(evt)
        restored = event_from_dict(d)

        self.assertEqual(restored.event_name, "Round")
        self.assertEqual(restored.capture_size, (444, 222))
        self.assertEqual(restored.clicked_position, (5, 15))
        self.assertEqual(restored.key_to_enter, "B")
        self.assertEqual(restored.press_duration_ms, 200.0)
        self.assertEqual(restored.match_mode, "region")
        self.assertTrue(restored.invert_match)
        self.assertEqual(restored.region_size, (20, 30))
        self.assertFalse(restored.execute_action)
        self.assertEqual(restored.group_id, "GroupA")
        self.assertEqual(restored.priority, 3)
        self.assertEqual(restored.conditions, {"Dep": False})
        self.assertIsNotNone(restored.held_screenshot)
        self.assertEqual(restored.held_screenshot.size, (4, 4))

    def test_none_fields_roundtrip(self):
        """None 필드 roundtrip"""
        evt = EventModel(event_name="Minimal")
        d = event_to_dict(evt)
        restored = event_from_dict(d)
        self.assertEqual(restored.event_name, "Minimal")
        self.assertEqual(restored.capture_size, (100, 100))
        self.assertIsNone(restored.clicked_position)
        self.assertIsNone(restored.held_screenshot)
        self.assertIsNone(restored.ref_pixel_value)

    def test_screenless_input_roundtrip(self):
        evt = EventModel(
            event_name="Fire",
            key_to_enter="A",
            execute_action=True,
            conditions={"Gate": True, "Quiet": False},
        )
        restored = event_from_dict(event_to_dict(evt))
        self.assertTrue(restored.is_screenless_input())
        self.assertEqual(restored.key_to_enter, "A")
        self.assertEqual(restored.conditions, {"Gate": True, "Quiet": False})
        self.assertIsNone(restored.latest_position)
        self.assertIsNone(restored.held_screenshot)

    def test_wait_action_roundtrip(self):
        evt = EventModel(event_name="Hold", conditions={"Gate": True}, wait_action=True)
        d = event_to_dict(evt)
        self.assertIs(d["wait_action"], True)
        self.assertFalse(raw_profile_has_unused_data({
            "schema_version": 1, "profile": {"name": "P"}, "events": [d]
        }))
        restored = event_from_dict(d)
        self.assertTrue(restored.wait_action)
        self.assertIsNone(restored.key_to_enter)

    def test_gauge_fields_roundtrip(self):
        from app.domain.models import GaugeCondition

        gauge = EventModel(
            event_name="HP",
            latest_position=(10, 20),
            clicked_position=(1, 2),
            ref_pixel_value=(200, 0, 0),
            match_mode="gauge",
            execute_action=False,
            gauge_end_position=(110, 22),
            gauge_empty_value=(60, 60, 60),
            gauge_cells=10,
            gauge_drop_window_ms=700,
            gauge_drop_cells=4,
        )
        action = EventModel(
            event_name="Potion",
            key_to_enter="A",
            gauge_conditions={
                "HP": GaugeCondition(max_cells=3),
                "MP": GaugeCondition(min_cells=2, max_cells=5, drop=False),
            },
        )
        payload = {
            "schema_version": 1,
            "profile": {"name": "P"},
            "events": [event_to_dict(gauge), event_to_dict(action)],
        }
        self.assertFalse(raw_profile_has_unused_data(payload))
        restored = json.loads(json.dumps(payload))["events"]
        g, a = (event_from_dict(d) for d in restored)
        self.assertTrue(g.is_gauge())
        self.assertEqual(g.gauge_end_position, (110, 22))
        self.assertEqual(g.gauge_empty_value, (60, 60, 60))
        self.assertEqual((g.gauge_cells, g.gauge_drop_window_ms, g.gauge_drop_cells), (10, 700, 4))
        self.assertTrue(g.has_processor_inputs())
        self.assertEqual(a.gauge_conditions, action.gauge_conditions)
        self.assertEqual(list(a.gauge_conditions), ["HP", "MP"])

    def test_gauge_fields_default_when_missing(self):
        restored = event_from_dict({"event_name": "Old", "key_to_enter": "A"})
        self.assertIsNone(restored.gauge_end_position)
        self.assertEqual(restored.gauge_cells, 10)
        self.assertEqual(restored.gauge_conditions, {})

    def test_out_of_range_gauge_numbers_are_clamped_on_load(self):
        restored = event_from_dict(
            {
                "event_name": "HP",
                "gauge_cells": 1_000_000_000,
                "gauge_drop_window_ms": 1,
                "gauge_drop_cells": 0,
            }
        )
        self.assertEqual(
            (restored.gauge_cells, restored.gauge_drop_window_ms, restored.gauge_drop_cells),
            (100, 100, 1),
        )
        self.assertEqual(event_from_dict({"gauge_cells": 1}).gauge_cells, 2)

    def test_invalid_gauge_conditions_are_rejected(self):
        for bad in (
            [1],
            {"HP": True},
            {"HP": {"max": "3"}},
            {"HP": {"min": -1}},
            {"HP": {"max": 2**31}},
            {"HP": {}},
            {"HP": {"maximum": 3}},
            {"HP": {"min": 5, "max": 3}},
            {"HP": {"max": True}},
            {"HP": {"drop": "yes"}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                event_from_dict({"event_name": "X", "gauge_conditions": bad})

    def test_cooldown_roundtrip_default_and_clamp(self):
        restored = event_from_dict(event_to_dict(EventModel(event_name="R", cooldown_ms=1500)))
        self.assertEqual(restored.cooldown_ms, 1500)
        self.assertEqual(event_from_dict({"event_name": "Old"}).cooldown_ms, 0)
        self.assertEqual(event_from_dict({"cooldown_ms": -5}).cooldown_ms, 0)
        self.assertEqual(event_from_dict({"cooldown_ms": 10**9}).cooldown_ms, 999_990)

    def test_wait_action_defaults_false_when_missing(self):
        restored = event_from_dict({"event_name": "Old", "key_to_enter": "A"})
        self.assertFalse(restored.wait_action)

    def test_missing_capture_size_defaults_to_100(self):
        """구버전 데이터에 capture_size가 없어도 100x100으로 복원"""
        raw = {
            "event_name": "Legacy",
            "latest_position": [1, 2],
            "clicked_position": [3, 4],
        }
        restored = event_from_dict(raw)
        self.assertEqual(restored.capture_size, (100, 100))

    def test_non_boolean_conditions_are_rejected(self):
        with self.assertRaises(ValueError):
            event_from_dict(
                {
                    "event_name": "Conditions",
                    "conditions": {"A": True, "B": False, "C": "false"},
                }
            )

    def test_profile_load_skips_event_with_invalid_conditions(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            payload = {
                "profile": {"name": "InvalidCondition"},
                "events": [
                    {"event_name": "Good", "conditions": {"A": True}},
                    {"event_name": "Bad", "conditions": {"A": "false"}},
                ],
            }
            (prof_dir / "InvalidCondition.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )

            loaded = load_profile(prof_dir, "InvalidCondition", migrate=True)

            self.assertEqual([evt.event_name for evt in loaded.event_list], ["Good"])

    def test_image_roundtrip_preserves_pixels(self):
        """이미지 포함 roundtrip에서 픽셀 보존"""
        img = Image.new("RGB", (2, 2), color=(42, 84, 126))
        evt = EventModel(event_name="ImgTest", held_screenshot=img)
        d = event_to_dict(evt)
        restored = event_from_dict(d)
        self.assertEqual(restored.held_screenshot.getpixel((0, 0)), (42, 84, 126))

    def test_loaded_image_reuses_cached_base64_on_save(self):
        """로드된 이미지 저장 시 PNG/Base64 재인코딩을 재사용"""
        img = Image.new("RGB", (2, 2), color=(42, 84, 126))
        restored = event_from_dict(
            event_to_dict(EventModel(event_name="Cached", held_screenshot=img))
        )

        with patch.object(
            Image.Image, "save", side_effect=AssertionError("unexpected re-encode")
        ):
            payload = event_to_dict(restored)["held_screenshot"]

        self.assertEqual(payload["format"], "png")
        self.assertTrue(payload["data_b64"])


class TestEnsureQuickProfile(unittest.TestCase):
    """ensure_quick_profile: Quick 프로필 자동 생성"""

    def test_creates_when_missing(self):
        """Quick 프로필이 없으면 생성"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            ensure_quick_profile(prof_dir)
            self.assertTrue((prof_dir / "Quick.json").exists())

    def test_no_overwrite_existing(self):
        """Quick 프로필이 이미 있으면 덮어쓰지 않음"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            evt = EventModel(event_name="Existing", key_to_enter="X")
            save_profile(
                prof_dir, ProfileModel(name="Quick", event_list=[evt]), name="Quick"
            )
            ensure_quick_profile(prof_dir)
            p = load_profile(prof_dir, "Quick")
            self.assertEqual(len(p.event_list), 1)
            self.assertEqual(p.event_list[0].event_name, "Existing")


class TestLoadProfileMetaFavorite(unittest.TestCase):
    """load_profile_favorites: favorite 메타데이터 조회"""

    def test_json_favorite(self):
        """JSON에서 favorite 조회"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(
                prof_dir,
                ProfileModel(name="Fav", event_list=[], favorite=True),
                name="Fav",
            )
            self.assertTrue(load_profile_favorites(prof_dir, ["Fav"])["Fav"])

    def test_nonexistent_defaults_false(self):
        """파일 없음 → False (새 프로필 생성됨)"""
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            result = load_profile_favorites(prof_dir, ["NonExistent"])["NonExistent"]
            self.assertFalse(result)

    def test_load_profile_favorites_refreshes_when_file_changes(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(
                prof_dir,
                ProfileModel(name="A", event_list=[], favorite=False),
                name="A",
            )
            save_profile(
                prof_dir, ProfileModel(name="B", event_list=[], favorite=True), name="B"
            )

            self.assertEqual(
                load_profile_favorites(prof_dir, ["A", "B"]), {"A": False, "B": True}
            )

            save_profile(
                prof_dir, ProfileModel(name="A", event_list=[], favorite=True), name="A"
            )

            self.assertEqual(
                load_profile_favorites(prof_dir, ["A", "B"]), {"A": True, "B": True}
            )


class TestProfileDiscardsModificationKeys(unittest.TestCase):
    def test_save_omits_and_load_ignores_legacy_modification_keys(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            keys = {
                "alt": {"enabled": True, "value": "Q", "pass": False},
                "ctrl": {"enabled": True, "value": "Pass", "pass": True},
                "shift": {"enabled": True, "value": "Pass", "pass": True},
            }
            save_profile(
                prof_dir,
                ProfileModel(name="M", event_list=[], modification_keys=keys),
                name="M",
            )
            raw = json.loads((prof_dir / "M.json").read_text(encoding="utf-8"))
            self.assertNotIn("modification_keys", raw.get("profile", {}))
            # Inject legacy field and ensure load discards it.
            raw["profile"]["modification_keys"] = keys
            (prof_dir / "M.json").write_text(
                json.dumps(raw, ensure_ascii=False), encoding="utf-8"
            )
            loaded = load_profile(prof_dir, "M", migrate=False)
            self.assertIsNone(loaded.modification_keys)
            # Legacy field still on disk when migrate=False.
            raw_after = json.loads((prof_dir / "M.json").read_text(encoding="utf-8"))
            self.assertIn("modification_keys", raw_after.get("profile", {}))

    def test_load_migrate_strips_legacy_modification_keys_from_disk(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            payload = {
                "schema_version": 1,
                "profile": {
                    "name": "Legacy",
                    "favorite": False,
                    "modification_keys": {
                        "alt": {"enabled": True, "value": "Q", "pass": False},
                    },
                    "runtime_toggle_enabled": False,
                    "runtime_toggle_key": None,
                },
                "events": [],
            }
            path = prof_dir / "Legacy.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            loaded = load_profile(prof_dir, "Legacy", migrate=True)
            self.assertIsNone(loaded.modification_keys)
            raw_after = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("modification_keys", raw_after.get("profile", {}))

    def test_load_migrate_strips_legacy_event_fields_from_disk(self):
        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            payload = {
                "schema_version": 1,
                "profile": {
                    "name": "E",
                    "favorite": False,
                    "runtime_toggle_enabled": False,
                    "runtime_toggle_key": None,
                },
                "events": [
                    {
                        "event_name": "A",
                        "use_event": True,
                        "capture_size": [100, 100],
                        "key_to_enter": "1",
                        "independent_thread": False,
                        "match_mode": "pixel",
                        "conditions": {},
                        "runtime_toggle_member": False,
                    }
                ],
            }
            path = prof_dir / "E.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(raw_profile_has_unused_data(payload))
            load_profile(prof_dir, "E", migrate=True)
            raw_after = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(raw_profile_has_unused_data(raw_after))
            self.assertNotIn("independent_thread", raw_after["events"][0])

    def test_raw_profile_has_unused_data_detects_extra_root_key(self):
        payload = {
            "schema_version": 1,
            "profile": {"name": "X", "favorite": False},
            "events": [],
            "legacy_blob": True,
        }
        self.assertTrue(raw_profile_has_unused_data(payload))

    def test_coerce_fills_missing_slots(self):
        coerced = coerce_modification_keys(
            {"alt": {"enabled": True, "value": "Z", "pass": False}}
        )
        self.assertEqual(coerced["alt"]["value"], "Z")
        self.assertTrue(coerced["ctrl"]["pass"])
        self.assertTrue(coerced["shift"]["enabled"])


class TestAuditStorageRegressions(unittest.TestCase):
    def test_rename_profile_files_updates_internal_name_case_only_and_cache(self):
        from app.storage.profile_storage import rename_profile_files

        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            save_profile(
                prof_dir, ProfileModel(name="alpha", favorite=True, event_list=[]), name="alpha"
            )
            self.assertTrue(load_profile_favorites(prof_dir, ["alpha"])["alpha"])
            rename_profile_files(prof_dir, "alpha", "Alpha")
            loaded = load_profile(prof_dir, "Alpha", migrate=False)
            self.assertEqual(loaded.name, "Alpha")
            self.assertTrue(load_profile_favorites(prof_dir, ["Alpha"])["Alpha"])
            rename_profile_files(prof_dir, "Alpha", "Beta")
            self.assertEqual(load_profile(prof_dir, "Beta", migrate=False).name, "Beta")

    def test_hexparty_codec_rejects_invalid_target_and_inverted_action_range(self):
        from app.storage.profile_codec import event_from_dict

        with self.assertRaises(ValueError):
            event_from_dict(
                {
                    "event_name": "BadTarget",
                    "hexparty_conditions": [{"source": "HP", "target": "bogus", "max_pct": 50}],
                }
            )
        with self.assertRaises(ValueError):
            event_from_dict(
                {
                    "event_name": "BadAction",
                    "hexparty_action": {"source": "HP", "min_pct": 80, "max_pct": 20},
                }
            )

    def test_corrupt_auxiliary_json_files_are_backed_up_before_overwrite(self):
        from app.storage.app_state import StateUtils
        from app.storage.modkey_sets_storage import save_modkey_sets
        from app.storage.run_sets_storage import save_run_sets

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig_state = StateUtils.path
            try:
                StateUtils.path = root / "app_state.json"
                StateUtils.path.write_text("{bad", encoding="utf-8")
                StateUtils.save_main_app_state(profile="P")
                self.assertEqual(len(list(root.glob("app_state.json.broken-*"))), 1)

                mk = root / "modkey_sets.json"
                mk.write_text("[]", encoding="utf-8")
                save_modkey_sets({"Default": coerce_modification_keys({})}, mk)
                self.assertEqual(len(list(root.glob("modkey_sets.json.broken-*"))), 1)

                rs = root / "run_sets.json"
                rs.write_text("{bad", encoding="utf-8")
                save_run_sets({"Raid": ["P"]}, rs)
                self.assertEqual(len(list(root.glob("run_sets.json.broken-*"))), 1)
            finally:
                StateUtils.path = orig_state


if __name__ == "__main__":
    unittest.main()
