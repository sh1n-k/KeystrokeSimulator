import unittest

from PIL import Image

from app.presenters.gauge_point_picker import GaugePointPicker


def _picker(mode="end", **kw):
    image = Image.new("RGB", (100, 20), (60, 60, 60))
    for x in (10, 20, 30):
        image.putpixel((x, 5), (200, 0, 0))
    base = dict(image=image, mode=mode, start=(10, 5), cells=5, fill=(200, 0, 0), empty=(60, 60, 60))
    base.update(kw)
    return GaugePointPicker(**base)


class TestGaugePointPicker(unittest.TestCase):
    def test_end_preview_classifies_points_from_cursor(self):
        preview = _picker().preview((50, 5))
        self.assertEqual([p for p, _ in preview], [(10, 5), (20, 5), (30, 5), (40, 5), (50, 5)])
        self.assertEqual([s for _, s in preview], ["filled"] * 3 + ["empty"] * 2)
        # 빈 칸 색과 다른 곳(대각)은 빨강, 화면 밖은 outside
        self.assertEqual(_picker(empty=(1, 1, 1)).preview((50, 5))[-1][1], "other")
        self.assertEqual(_picker().preview((200, 5))[-1][1], "outside")

    def test_pick_warning_for_points_that_dont_look_like_a_gauge(self):
        self.assertEqual(_picker().pick_warning((50, 5)), "")
        self.assertIn("neither the fill nor the empty", _picker(empty=(1, 1, 1)).pick_warning((50, 5)))
        self.assertIn("neither the fill nor the empty", _picker().pick_warning((500, 5)))  # 화면 밖
        self.assertIn("too close", _picker().pick_warning((12, 5)))
        gap = _picker()
        gap.image.putpixel((50, 5), (200, 0, 0))  # 채움·빈 칸·채움
        self.assertIn("contiguous", gap.pick_warning((50, 5)))
        self.assertEqual(_picker(mode="empty").pick_warning((50, 15)), "")
        self.assertIn("Set the empty color first", _picker(empty=None).instruction())
        self.assertNotIn("Set the empty color first", _picker().instruction())

    def test_empty_mode_has_no_preview_and_reads_colors(self):
        picker = _picker(mode="empty")
        self.assertEqual(picker.preview((50, 5)), [])
        self.assertEqual(picker.color_at((10, 5)), (200, 0, 0))
        self.assertIsNone(picker.color_at((-1, 5)))
        self.assertIn("empty cell", picker.instruction())
        self.assertEqual(picker.magnifier((10, 5)).size[0], picker.magnifier((99, 19)).size[0])


if __name__ == "__main__":
    unittest.main()
