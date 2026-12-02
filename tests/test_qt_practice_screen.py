import json
import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from app.presenters.practice_screen import GAUGE_CELLS, PracticeState
from app.ui.practice_screen import (
    GAUGE_COVER_COLOR,
    GAUGE_FILL_COLOR,
    PATCH_OFF_COLOR,
    PATCH_ON_COLORS,
    PracticeWindow,
)
from tests.e2e.smoke_logic import parse_coords, parse_log
from tests.qt_support import qt_app


class PracticeWindowTest(unittest.TestCase):
    def setUp(self):
        self.app = qt_app()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "keys.jsonl"
        self.coords = Path(tmp.name) / "coords.json"
        self.window = PracticeWindow(self.log, self.coords)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.window.close)
        self.window.move(40, 60)
        self.window.show()
        self.app.processEvents()

    def entries(self):
        return parse_log(self.log.read_text(encoding="utf-8").splitlines())

    def test_exports_capture_coordinates_of_patches_and_gauge_cells(self):
        self.window.export_coords()
        data = json.loads(self.coords.read_text(encoding="utf-8"))
        coords = parse_coords(data)
        self.assertEqual(data["capture_scale"], 1.0)  # offscreen(macOS·Linux 배율 1)
        for swatch, (x, y) in zip(self.window.patches, coords.patches, strict=True):
            top_left = swatch.mapToGlobal(QPoint(0, 0))
            self.assertTrue(
                top_left.x() < x < top_left.x() + swatch.width()
                and top_left.y() < y < top_left.y() + swatch.height()
            )
        xs = [x for x, _ in coords.gauge_points]
        self.assertEqual(
            len({b - a for a, b in zip(xs, xs[1:], strict=False)}), 1
        )  # 같은 간격
        self.assertEqual(len({y for _, y in coords.gauge_points}), 1)
        cells = self.window.gauge.cell_rects()
        origin = self.window.gauge.mapToGlobal(QPoint(0, 0))
        self.assertTrue(cells[0].contains(QPoint(*coords.gauge_points[0]) - origin))
        self.assertTrue(cells[-1].contains(QPoint(*coords.gauge_points[-1]) - origin))

    def test_show_writes_coordinates_file(self):
        QTest.qWait(300)
        coords = parse_coords(json.loads(self.coords.read_text(encoding="utf-8")))
        self.assertGreater(coords.pid, 0)

    def test_stdin_commands_change_state_and_marks_are_logged(self):
        w = self.window
        self.assertEqual(w.handle_line("patch 2 on"), "ok patch 2 on")
        self.assertEqual(w.handle_line("gauge 3"), "ok gauge 3")
        self.assertEqual(w.handle_line("gauge hide"), "ok gauge hide")
        self.assertTrue(w.handle_line("patch 9 on").startswith("error "))
        self.assertEqual(w.handle_line("mark step-1"), "ok mark step-1")
        self.assertEqual(
            w.state,
            PracticeState(patches=(False, True, False), gauge=3, gauge_hidden=True),
        )
        self.assertEqual(w.patches[1].color.name(), PATCH_ON_COLORS[1])
        self.assertEqual(w.patches[0].color.name(), PATCH_OFF_COLOR)
        self.assertEqual((w.gauge.value, w.gauge.hidden), (3, True))
        self.assertIn("3/10", w.status.text())
        [mark] = self.entries()
        self.assertEqual((mark.kind, mark.name), ("mark", "step-1"))

    def test_gauge_paints_fill_and_cover(self):
        w = self.window
        w.handle_line("gauge 4")
        image = w.gauge.grab().toImage()
        cells = w.gauge.cell_rects()
        self.assertEqual(image.pixelColor(cells[3].center()).name(), GAUGE_FILL_COLOR)
        self.assertNotEqual(
            image.pixelColor(cells[4].center()).name(), GAUGE_FILL_COLOR
        )
        w.handle_line("gauge hide")
        image = w.gauge.grab().toImage()
        self.assertEqual(image.pixelColor(cells[0].center()).name(), GAUGE_COVER_COLOR)

    def test_keys_are_logged_but_buttons_do_not_take_focus(self):
        w = self.window
        buttons = w.findChildren(QPushButton)
        self.assertEqual(len(buttons), 7)
        self.assertTrue(all(b.focusPolicy() == Qt.FocusPolicy.NoFocus for b in buttons))
        QTest.mouseClick(w.patch_buttons[0], Qt.MouseButton.LeftButton)
        QTest.mouseClick(w.btn_minus, Qt.MouseButton.LeftButton)
        self.assertEqual(w.state.patches[0], True)
        self.assertEqual(w.state.gauge, GAUGE_CELLS - 1)
        self.assertEqual(self.entries(), [])  # 버튼 조작은 키 로그에 남지 않는다

        for key in (Qt.Key.Key_A, Qt.Key.Key_G, Qt.Key.Key_Space, Qt.Key.Key_Tab):
            QTest.keyClick(w, key)
        self.assertEqual([e.name for e in self.entries()], ["A", "G", "Space", "Tab"])
        self.assertEqual(w.key_list.count(), 4)
        self.assertEqual(w.state.patches[0], True)  # Space가 버튼을 누르지 않았다
        times = [e.t for e in self.entries()]
        self.assertEqual(times, sorted(times))

    def test_clear_button_empties_received_keys_only(self):
        w = self.window
        for key in (Qt.Key.Key_A, Qt.Key.Key_B):
            QTest.keyClick(w, key)
        QTest.mouseClick(w.btn_clear_keys, Qt.MouseButton.LeftButton)
        self.assertEqual(w.key_list.count(), 0)
        self.assertEqual([e.name for e in self.entries()], ["A", "B"])  # 로그는 남는다
        QTest.keyClick(w, Qt.Key.Key_C)
        self.assertEqual(w.key_list.count(), 1)

    def test_window_position_is_saved_on_close_and_restored(self):
        state = self.log.with_name("state.json")
        first = PracticeWindow(state_path=state)
        self.addCleanup(first.close)
        first.move(120, 90)
        first.handle_line("patch 1 on")
        first.close()
        self.assertEqual(json.loads(state.read_text(encoding="utf-8")), {"pos": "120/90"})

        second = PracticeWindow(state_path=state)
        self.addCleanup(second.close)
        self.assertEqual((second.pos().x(), second.pos().y()), (120, 90))
        self.assertEqual(second.state, PracticeState())  # 패치·게이지는 저장하지 않는다

    def test_saved_position_off_screen_or_broken_is_ignored(self):
        state = self.log.with_name("state.json")
        for content in ('{"pos": "-50000/-50000"}', "not json"):
            state.write_text(content, encoding="utf-8")
            window = PracticeWindow(state_path=state)
            self.addCleanup(window.close)
            self.assertNotEqual((window.pos().x(), window.pos().y()), (-50000, -50000))

    def test_runs_without_log_file(self):
        window = PracticeWindow()
        self.addCleanup(window.close)
        QTest.keyClick(window, Qt.Key.Key_A)
        self.assertEqual(window.key_list.count(), 1)

    def test_gauge_buttons_stay_in_range(self):
        w = self.window
        QTest.mouseClick(w.btn_plus, Qt.MouseButton.LeftButton)
        self.assertEqual(w.state.gauge, GAUGE_CELLS)
        w.handle_line("gauge 0")
        QTest.mouseClick(w.btn_minus, Qt.MouseButton.LeftButton)
        self.assertEqual(w.state.gauge, 0)


if __name__ == "__main__":
    unittest.main()
