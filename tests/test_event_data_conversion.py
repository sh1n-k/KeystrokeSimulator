import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image as PilImage

from app.domain.models import EventModel, UserSettings
from app.engine import processor as processor_module
from app.engine.processor import KeystrokeProcessor
from tests.test_key_injector import FakeQuartz



def _make_processor_with_key_codes() -> KeystrokeProcessor:
    proc = KeystrokeProcessor.__new__(KeystrokeProcessor)
    proc.key_codes = {"A": 0, "B": 1, "Space": 32}
    return proc


def _make_basic_event(**overrides) -> EventModel:
    defaults = dict(
        event_name="TestEvent",
        latest_position=(100, 200),
        clicked_position=(10, 20),
        ref_pixel_value=(255, 0, 0),
        key_to_enter="A",
    )
    defaults.update(overrides)
    return EventModel(**defaults)


class TestInitEventDataFieldMapping(unittest.TestCase):
    """_init_event_data: EventModel → 내부 dict 변환 정합성"""

    def test_wait_action_loads_without_key(self):
        """대기 동작은 남은 키가 있어도 누르지 않는다."""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(wait_action=True, key_to_enter="A"),
            _make_basic_event(
                event_name="ScreenlessWait",
                latest_position=None,
                clicked_position=None,
                key_to_enter=None,
                conditions={"TestEvent": True},
                wait_action=True,
            ),
        ])
        self.assertEqual([e["key"] for e in events], [None, None])
        self.assertEqual([e.get("wait") for e in events], [True, True])
        self.assertTrue(all(e["exec"] for e in events))

    def test_basic_field_mapping(self):
        """기본 필드가 올바르게 매핑되는지 확인"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([_make_basic_event()])

        self.assertEqual(len(events), 1)
        evt = events[0]
        self.assertEqual(evt["name"], "TestEvent")
        self.assertEqual(evt["mode"], "pixel")
        self.assertEqual(evt["key"], "A")
        self.assertEqual(evt["center_x"], 110)  # 100 + 10
        self.assertEqual(evt["center_y"], 220)  # 200 + 20

    def test_invert_match_true_mapping(self):
        """invert_match=True → dict['invert']=True"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(invert_match=True)
        ])
        self.assertTrue(events[0]["invert"])

    def test_invert_match_default_false(self):
        """invert_match 기본값 → dict['invert']=False"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([_make_basic_event()])
        self.assertFalse(events[0]["invert"])

    def test_rgb_to_bgr_conversion(self):
        """ref_pixel_value (R,G,B) → ref_bgr (B,G,R) 변환"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(ref_pixel_value=(100, 150, 200))
        ])
        self.assertEqual(events[0]["ref_bgr"], (200, 150, 100))

    def test_execute_action_false_mapping(self):
        """execute_action=False → dict['exec']=False"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(execute_action=False)
        ])
        self.assertFalse(events[0]["exec"])

    def test_group_and_priority_mapping(self):
        """group_id/priority 필드 매핑"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(group_id="G1", priority=5)
        ])
        self.assertEqual(events[0]["group"], "G1")
        self.assertEqual(events[0]["priority"], 5)

    def test_conditions_mapping(self):
        """conditions → dict['conds'] 매핑"""
        proc = _make_processor_with_key_codes()
        conds = {"OtherEvent": True}
        events = proc._init_event_data([
            _make_basic_event(conditions=conds)
        ])
        self.assertEqual(events[0]["conds"], {"OtherEvent": True})

    def test_duration_and_randomization_mapping(self):
        """press_duration_ms, randomization_ms → dur, rand 매핑"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(press_duration_ms=150.0, randomization_ms=30.0)
        ])
        self.assertEqual(events[0]["dur"], 150.0)
        self.assertEqual(events[0]["rand"], 30.0)

    def test_cooldown_ms_maps_to_seconds(self):
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([_make_basic_event(cooldown_ms=1500)])
        self.assertEqual(events[0]["cooldown_s"], 1.5)

    def test_key_normalization(self):
        """key_to_enter가 key_codes 기준으로 정규화됨"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(key_to_enter="a")  # 소문자 → 대문자 A
        ])
        self.assertEqual(events[0]["key"], "A")

    def test_no_key_maps_to_none(self):
        """key_to_enter가 None이면 dict['key']=None"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(key_to_enter=None)
        ])
        self.assertIsNone(events[0]["key"])

    def test_unsupported_key_warns_and_maps_to_none(self):
        """현재 플랫폼 맵에 없는 키는 경고 후 key=None으로 로드"""
        from unittest.mock import patch

        proc = _make_processor_with_key_codes()
        proc.os_type = "Darwin"
        with patch("app.engine.processor.logger.warning") as mock_warning:
            events = proc._init_event_data(
                [_make_basic_event(key_to_enter="NotARealKey")]
            )
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["key"])
        mock_warning.assert_called()
        self.assertIn("unsupported key", mock_warning.call_args[0][0])
        self.assertIn("NotARealKey", mock_warning.call_args[0][0])


class TestMouseActionKeys(unittest.TestCase):
    """마우스 동작 값은 키와 같은 이름표로 실행 이벤트에 로드된다."""

    def make_processor(self, os_type: str, key: str) -> KeystrokeProcessor:
        # 실행할 OS는 OS 경계라 platform.system만 바꾼다.
        with patch.object(processor_module.platform, "system", return_value=os_type):
            proc = KeystrokeProcessor(
                SimpleNamespace(settings=UserSettings()),
                "target (1)",
                [_make_basic_event(key_to_enter=key)],
                {},
                threading.Event(),
            )
        return proc

    def test_macos_mouse_value_goes_to_mouse_injection(self):
        proc = self.make_processor("Darwin", "M_LEFT")
        key = proc.event_data_list[0]["key"]
        self.assertEqual(key, "M_LEFT")

        quartz = FakeQuartz()
        with patch(
            "app.platform.key_injector.importlib.import_module", return_value=quartz
        ):
            proc.sim.press(proc.key_codes[key])
            proc.sim.release(proc.key_codes[key])
        self.assertEqual(
            [event[:2] for event in quartz.posted], [("mouse", 1), ("mouse", 2)]
        )

    def test_unsupported_os_warns_and_skips_mouse_value(self):
        with patch.object(processor_module.logger, "warning") as mock_warning:
            proc = self.make_processor("Windows", "W_UP")
        self.assertIsNone(proc.event_data_list[0]["key"])
        self.assertIn("unsupported key", mock_warning.call_args[0][0])


class TestInitEventDataFiltering(unittest.TestCase):
    """_init_event_data: 이벤트 필터링 및 분류"""

    def test_use_event_false_skipped(self):
        """use_event=False인 이벤트는 건너뛴다"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(use_event=False)
        ])
        self.assertEqual(len(events), 0)

    def test_screenless_input_is_included(self):
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(
                latest_position=None,
                clicked_position=None,
                ref_pixel_value=None,
                conditions={"Other": True},
            )
        ])
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["screenless"])
        self.assertEqual(events[0]["conds"], {"Other": True})
        self.assertEqual(events[0]["key"], "A")
        self.assertTrue(events[0]["exec"])

    def test_missing_positions_without_conditions_still_skipped(self):
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(latest_position=None, clicked_position=None)
        ])
        self.assertEqual(events, [])

    def test_derived_state_loads_without_key_execution(self):
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(
                latest_position=None,
                clicked_position=None,
                ref_pixel_value=None,
                execute_action=False,
                conditions={"Other": True},
            )
        ])
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["screenless"])
        self.assertFalse(events[0]["exec"])
        self.assertEqual(events[0]["conds"], {"Other": True})

    def test_state_without_screen_or_conditions_is_skipped(self):
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(
                latest_position=None,
                clicked_position=None,
                execute_action=False,
            )
        ])
        self.assertEqual(events, [])

    def test_missing_ref_pixel_skipped(self):
        """pixel 모드에서 ref_pixel_value가 None이면 건너뛴다"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(ref_pixel_value=None)
        ])
        self.assertEqual(len(events), 0)

    def test_short_ref_pixel_skipped(self):
        """ref_pixel_value 길이가 3 미만이면 건너뛴다"""
        proc = _make_processor_with_key_codes()
        events = proc._init_event_data([
            _make_basic_event(ref_pixel_value=(255, 0))
        ])
        self.assertEqual(len(events), 0)

    def test_duplicate_signature_is_preserved_in_init(self):
        """초기화 단계에서는 동일 시그니처 이벤트도 유지"""
        proc = _make_processor_with_key_codes()
        e = _make_basic_event()
        events = proc._init_event_data([e, e])
        self.assertEqual(len(events), 2)



def _make_region_event(img_w: int, img_h: int, region_w: int, region_h: int, **overrides) -> "EventModel":
    """region mode EventModel 생성 헬퍼 (체크포인트 생성 테스트용)"""
    pil_img = PilImage.new("RGB", (img_w, img_h))
    # 단순 그라디언트로 각 픽셀이 고유한 색을 갖도록
    for r in range(img_h):
        for c in range(img_w):
            pil_img.putpixel((c, r), (c % 256, r % 256, (r + c) % 256))
    defaults = dict(
        event_name="RegionEvent",
        latest_position=(0, 0),
        clicked_position=(img_w // 2, img_h // 2),
        match_mode="region",
        region_size=(region_w, region_h),
        held_screenshot=pil_img,
        key_to_enter="A",
    )
    defaults.update(overrides)
    return EventModel(**defaults)


class TestRegionCheckpointGeneration(unittest.TestCase):
    """_init_event_data: region mode 동적 체크포인트 생성 검증"""

    def setUp(self):
        self.proc = _make_processor_with_key_codes()

    def _get_checkpoints(self, img_w, img_h, region_w, region_h, **overrides):
        """주어진 크기로 region 이벤트를 만들고 check_points 반환"""
        e = _make_region_event(img_w, img_h, region_w, region_h, **overrides)
        events = self.proc._init_event_data([e])
        self.assertEqual(len(events), 1, "이벤트가 1개 생성되어야 함")
        return events[0].get("check_points", [])

    def test_small_roi_minimum_5_checkpoints(self):
        """소형 ROI(20x20): n=max(5, min(25, 400//100))=5, 최소 5개 이상"""
        pts = self._get_checkpoints(200, 200, 20, 20)
        self.assertGreaterEqual(len(pts), 5)

    def test_medium_roi_9_checkpoints(self):
        """중형 ROI(30x30): n=max(5,min(25,900//100))=9, cols=3, rows=3 → 9개"""
        pts = self._get_checkpoints(200, 200, 30, 30)
        self.assertEqual(len(pts), 9)

    def test_large_roi_capped_at_25(self):
        """대형 ROI(100x100): n=min(25, 10000//100)=25 (상한), 25개"""
        pts = self._get_checkpoints(300, 300, 100, 100)
        self.assertEqual(len(pts), 25)

    def test_very_large_roi_still_capped_at_25(self):
        """초대형 ROI(200x200): 상한 25개를 초과하지 않음"""
        pts = self._get_checkpoints(500, 500, 200, 200)
        self.assertLessEqual(len(pts), 25)

    def test_top_left_corner_always_included(self):
        """모든 ROI 크기에서 (0,0) 코너가 포함됨"""
        for rw, rh in [(20, 20), (30, 30), (100, 100)]:
            with self.subTest(rw=rw, rh=rh):
                pts = self._get_checkpoints(300, 300, rw, rh)
                positions = [p["pos"] for p in pts]
                self.assertIn((0, 0), positions, f"(0,0) must be in checkpoints for {rw}x{rh}")

    def test_bottom_right_corner_always_included(self):
        """모든 ROI 크기에서 (rw-1, rh-1) 코너가 포함됨"""
        for rw, rh in [(20, 20), (30, 30), (100, 100)]:
            with self.subTest(rw=rw, rh=rh):
                pts = self._get_checkpoints(300, 300, rw, rh)
                positions = [p["pos"] for p in pts]
                self.assertIn((rw - 1, rh - 1), positions, f"bottom-right must be in checkpoints for {rw}x{rh}")

    def test_no_duplicate_positions(self):
        """체크포인트 위치에 중복이 없어야 함"""
        for rw, rh in [(5, 5), (10, 10), (20, 20), (30, 30), (100, 100)]:
            with self.subTest(rw=rw, rh=rh):
                pts = self._get_checkpoints(300, 300, rw, rh)
                positions = [p["pos"] for p in pts]
                self.assertEqual(len(positions), len(set(positions)), f"duplicate positions in {rw}x{rh}")

    def test_all_positions_within_bounds(self):
        """모든 체크포인트 좌표가 ROI 경계 내에 있어야 함"""
        rw, rh = 30, 30
        pts = self._get_checkpoints(200, 200, rw, rh)
        for p in pts:
            px, py = p["pos"]
            self.assertGreaterEqual(px, 0)
            self.assertGreaterEqual(py, 0)
            self.assertLess(px, rw)
            self.assertLess(py, rh)

    def test_checkpoint_color_matches_reference(self):
        """체크포인트 색상이 reference 이미지에서 추출된 실제 값과 일치"""
        from app.engine.image_frame import ImageFrame

        rw, rh = 30, 30
        img_w, img_h = 200, 200
        e = _make_region_event(img_w, img_h, rw, rh)
        events = self.proc._init_event_data([e])
        evt = events[0]
        pts = evt.get("check_points", [])
        self.assertNotIn("ref_img", evt)
        assert e.held_screenshot is not None and e.clicked_position is not None
        full_img = ImageFrame.from_rgb_image(e.held_screenshot)
        cx, cy = e.clicked_position
        base_x, base_y = cx - rw // 2, cy - rh // 2
        for p in pts:
            px, py = p["pos"]
            self.assertEqual(
                p["color"],
                full_img.pixel_bgr(base_x + px, base_y + py),
                f"color mismatch at ({px},{py})",
            )

    def test_no_held_screenshot_skips_region_event(self):
        """held_screenshot=None이면 region 이벤트를 실행 데이터에서 제외"""
        e = _make_region_event(200, 200, 30, 30, held_screenshot=None)
        events = self.proc._init_event_data([e])
        self.assertEqual(events, [])

    def test_empty_region_reference_skips_region_event(self):
        """좌표 손상으로 체크포인트를 만들 수 없으면 실행 데이터에서 제외"""
        e = _make_region_event(20, 20, 10, 10, clicked_position=(200, 200))
        events = self.proc._init_event_data([e])
        self.assertEqual(events, [])

    def test_asymmetric_roi_within_bounds(self):
        """직사각형(비정방) ROI에서도 모든 좌표가 유효"""
        rw, rh = 50, 20
        pts = self._get_checkpoints(300, 300, rw, rh)
        for p in pts:
            px, py = p["pos"]
            self.assertLess(px, rw)
            self.assertLess(py, rh)

if __name__ == "__main__":
    unittest.main(verbosity=2)
