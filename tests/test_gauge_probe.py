import unittest
from app.engine.gauge_probe import GaugeProbeRequest, probe_rect, run_gauge_probe
from tests.helpers import make_image_frame, set_frame_pixel


class _Backend:
    def __init__(self, frames):
        self.frames = list(frames)
        self.closed = False
        self.groups = None

    def grab(self, groups):
        self.groups = groups
        return [self.frames.pop(0) if self.frames else None]

    def close(self):
        self.closed = True


class TestGaugeProbe(unittest.TestCase):
    def _request(self, empty=(60, 60, 60)):
        return GaugeProbeRequest(points=((100, 50), (110, 50), (120, 50)), fill_rgb=(200, 0, 0), empty_rgb=empty)

    def test_reads_states_and_value_like_the_processor(self):
        rect = probe_rect(self._request().points, None)
        self.assertEqual(rect, {"left": 88, "top": 38, "width": 45, "height": 25})
        frame = make_image_frame(rect["width"], rect["height"], (5, 5, 5))
        set_frame_pixel(frame, 12, 12, (0, 0, 200))  # BGR: 채움
        set_frame_pixel(frame, 22, 12, (60, 60, 60))  # 빈 칸
        backend = _Backend([None, frame])

        probe = run_gauge_probe(self._request(), opener=lambda groups: backend)

        self.assertTrue(backend.closed)
        self.assertEqual(probe.states, ("filled", "empty", "other"))
        self.assertIsNone(probe.value)
        self.assertEqual(probe.origin, (88, 38))
        self.assertEqual(probe.relative_points([(100, 50)]), [(12, 12)])
        self.assertEqual(probe.image.size, (45, 25))
        no_empty = run_gauge_probe(self._request(empty=None), opener=lambda groups: _Backend([frame]))
        self.assertEqual(no_empty.value, 1)

    def test_rect_is_clipped_to_screen_bounds(self):
        rect = probe_rect(((5, 5), (25, 5)), (20, 100))
        self.assertEqual(rect, {"left": 0, "top": 0, "width": 20, "height": 18})
        self.assertIsNone(probe_rect(((500, 5),), (20, 100)))

    def test_capture_failures(self):
        probe = run_gauge_probe(self._request(), opener=lambda groups: _Backend([]), timeout_s=0.1)
        self.assertEqual(probe.error, "capture")

        def broken(groups):
            raise RuntimeError("no permission")

        self.assertEqual(run_gauge_probe(self._request(), opener=broken).error, "capture")

        class _Raising(_Backend):
            def grab(self, groups):
                raise RuntimeError("stream died")

        raising = _Raising([])
        self.assertEqual(run_gauge_probe(self._request(), opener=lambda g: raising).error, "capture")
        self.assertTrue(raising.closed)


if __name__ == "__main__":
    unittest.main()
