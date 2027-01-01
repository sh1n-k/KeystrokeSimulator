import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QWidget

from app.domain.capture_geometry import CaptureResult, rects_overlap
from app.ui.capture_hud import (
    CaptureHud,
    _to_logical_rect,
    open_quick_capture,
    text_input_has_focus,
)
from app.utils.i18n import set_language
from tests.qt_support import qt_app
from tests.test_capture_controller import FakeCapturer

_CTRL = "app.presenters.capture_controller"


class HudTestCase(unittest.TestCase):
    def setUp(self):
        self.app = qt_app()
        set_language("en")
        self.keys = {"alt": False, "ctrl": False}
        self.saved: list[dict] = []
        patches = [
            patch(
                f"{_CTRL}.KeyUtils.mod_key_pressed",
                side_effect=lambda key, *a, **k: self.keys[key],
            ),
            patch(f"{_CTRL}.StateUtils.load_main_app_state", return_value={}),
            patch(
                f"{_CTRL}.StateUtils.save_main_app_state",
                side_effect=lambda **kw: self.saved.append(kw),
            ),
            patch(f"{_CTRL}.PermissionUtils.missing_macos_permissions", return_value=[]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.profiles = Path(self._tmp.name)
        self.huds: list[CaptureHud] = []

    def tearDown(self):
        for hud in self.huds:
            hud.close()
        self.app.processEvents()

    def make(self, mode="single", **kw) -> tuple[CaptureHud, FakeCapturer]:
        capturer = kw.pop("capturer", FakeCapturer())
        hud = CaptureHud(
            None, mode=mode, capturer=capturer, profiles_dir=self.profiles, **kw
        )
        self.huds.append(hud)
        return hud, capturer

    @staticmethod
    def ready(hud: CaptureHud, capturer: FakeCapturer, pixel=(10, 10)) -> None:
        capturer.emit((0, 0, 255), (pixel, (255, 0, 255)))
        hud.capture()
        hud.select(pixel)


class TestCaptureHudWindow(HudTestCase):
    def test_opens_visible_on_top_tool_window(self):
        hud, _ = self.make()

        self.assertTrue(hud.isVisible())
        self.assertTrue(hud.is_open())
        flags = hud.windowFlags()
        self.assertTrue(flags & Qt.WindowType.WindowStaysOnTopHint)
        self.assertEqual(flags & Qt.WindowType.Tool, Qt.WindowType.Tool)
        self.assertEqual(hud.windowModality(), Qt.WindowModality.NonModal)

    def test_grab_makes_it_modal(self):
        hud, _ = self.make(grab=True)

        self.assertEqual(hud.windowModality(), Qt.WindowModality.ApplicationModal)

    def test_width_stays_within_300px_for_100px_capture(self):
        """H-01: 100x100 캡처에서 HUD 폭은 300px 이하."""
        for lang in ("en", "ko"):
            set_language(lang)
            for mode in ("single", "continuous"):
                with self.subTest(lang=lang, mode=mode):
                    hud, cap = self.make(mode, name="Event name that is fairly long")
                    self.ready(hud, cap)
                    hud._toggle_advanced()
                    self.app.processEvents()
                    self.assertLessEqual(hud.width(), 300)
                    hud.close()

    def test_border_pieces_sit_outside_the_capture_box(self):
        hud, _ = self.make()
        hud._sync_border()

        rects = [w.geometry().getRect() for w in hud.border.windows]

        self.assertEqual(
            rects,
            [(498, 398, 104, 2), (498, 500, 104, 2), (498, 400, 2, 100), (600, 400, 2, 100)],
        )
        for rect in rects:
            self.assertFalse(rects_overlap(rect, (500, 400, 100, 100)))
        for win in hud.border.windows:
            self.assertTrue(win.isVisible())
            self.assertTrue(win.windowFlags() & Qt.WindowType.WindowTransparentForInput)
            self.assertTrue(win.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))

    def test_logical_border_rect_never_shrinks_into_the_box(self):
        self.assertEqual(_to_logical_rect((151, 151, 100, 100), 1.5), (100, 100, 68, 68))

    def test_no_border_when_disabled(self):
        hud, _ = self.make(border=False)

        hud._check_keys()

        self.assertIsNone(hud.border)

    def test_close_stops_capture_saves_state_and_removes_border(self):
        on_close = MagicMock()
        hud, cap = self.make(on_close=on_close)
        hud._sync_border()
        pieces = list(hud.border.windows)
        cap.stop_capture = MagicMock()

        hud.close()

        self.assertFalse(hud.is_open())
        cap.stop_capture.assert_called()
        on_close.assert_called_once()
        self.assertIn("capture_hud_pos", self.saved[-1])
        self.assertEqual(self.saved[-1]["event_pointer"], "(500, 400)")
        for piece in pieces:
            self.assertFalse(piece.isVisible())
        self.assertFalse(hud.close())  # second close is a no-op

    def test_escape_closes(self):
        hud, _ = self.make()

        QTest.keyClick(hud, Qt.Key.Key_Escape)

        self.assertFalse(hud.is_open())


class TestCaptureHudFlow(HudTestCase):
    def test_single_apply_hands_result_and_closes(self):
        on_apply = MagicMock()
        hud, cap = self.make(on_apply=on_apply)
        self.assertFalse(hud.btn_apply.isEnabled())
        self.ready(hud, cap)
        self.assertTrue(hud.btn_apply.isEnabled())

        QTest.mouseClick(hud.btn_apply, Qt.MouseButton.LeftButton)

        result = on_apply.call_args.args[0]
        self.assertIsInstance(result, CaptureResult)
        self.assertEqual(result.pixel, (10, 10))
        self.assertEqual(result.color, (255, 0, 255))
        self.assertFalse(hud.is_open())

    def test_info_shows_color_and_screen_point(self):
        hud, cap = self.make()

        self.ready(hud, cap)

        self.assertEqual(hud.lbl_info.text(), "255,0,255  (510, 410)")

    def test_return_in_hud_applies(self):
        on_apply = MagicMock()
        hud, cap = self.make(on_apply=on_apply)
        self.ready(hud, cap)

        QTest.keyClick(hud, Qt.Key.Key_Return)

        on_apply.assert_called_once()

    def test_return_in_advanced_input_commits_without_applying(self):
        on_apply = MagicMock()
        hud, cap = self.make(on_apply=on_apply)
        self.ready(hud, cap)
        hud._toggle_advanced()
        entry = hud.pos_entries[0]
        entry.setText("520")

        QTest.keyClick(entry, Qt.Key.Key_Return)

        on_apply.assert_not_called()
        self.assertEqual(cap.position, (520, 400))
        self.assertIn("CTRL", hud.lbl_status.text())

    def test_up_down_nudges_pixel_entry(self):
        hud, cap = self.make()
        self.ready(hud, cap)
        hud._toggle_advanced()

        QTest.keyClick(hud.pixel_entries[0], Qt.Key.Key_Up)

        self.assertEqual(hud.controller.session.selected_position, (11, 10))

    def test_name_return_commits_without_applying(self):
        on_apply = MagicMock()
        names: list[str] = []
        hud, cap = self.make(on_apply=on_apply, on_name_change=names.append, name="A")
        self.ready(hud, cap)

        QTest.keyClick(hud.entry_name, Qt.Key.Key_Return)

        on_apply.assert_not_called()
        self.assertEqual(names, ["A"])

    def test_preview_click_picks_pixel_after_freeze(self):
        hud, cap = self.make()
        cap.emit((0, 0, 255), ((20, 30), (9, 9, 9)))
        hud.capture()

        # +1 for the 1px frame around the image.
        QTest.mouseClick(
            hud.preview, Qt.MouseButton.LeftButton, pos=QPoint(21, 31)
        )

        self.assertEqual(hud.controller.session.selected_position, (20, 30))
        self.assertEqual(hud.controller.session.reference_color, (9, 9, 9))

    def test_capture_size_spin_updates_box(self):
        hud, cap = self.make()

        hud.size_spins[0].setValue(150)

        self.assertEqual(cap.size, (150, 100))
        self.assertEqual(hud.border.windows[0].width(), 154)

    def test_size_row_is_visible_without_opening_advanced(self):
        hud, _ = self.make()

        self.assertTrue(hud.advanced.isHidden())
        for spin in hud.size_spins:
            self.assertTrue(spin.isVisibleTo(hud))
            self.assertFalse(hud.advanced.isAncestorOf(spin))

    @staticmethod
    def wheel(widget: QWidget, dy: int) -> None:
        event = QWheelEvent(
            QPointF(5, 5),
            QPointF(widget.mapToGlobal(QPoint(5, 5))),
            QPoint(0, 0),
            QPoint(0, dy),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(widget, event)

    def test_wheel_on_live_preview_resizes_box_and_spins(self):
        hud, cap = self.make()
        cap.emit((0, 0, 255))

        self.wheel(hud.preview, 240)

        self.assertEqual(cap.size, (120, 120))
        self.assertEqual([s.value() for s in hud.size_spins], [120, 120])
        self.assertEqual(hud.border.windows[0].width(), 124)

        self.wheel(hud.magnifier, -120)
        self.assertEqual(cap.size, (110, 110))

    def test_trackpad_wheel_steps_once_per_notch(self):
        hud, cap = self.make()

        self.wheel(hud.preview, 60)
        self.assertEqual(cap.size, (100, 100))
        self.wheel(hud.preview, 60)
        self.assertEqual(cap.size, (110, 110))

    def test_wheel_does_not_resize_a_frozen_capture(self):
        hud, cap = self.make()
        self.ready(hud, cap)

        self.wheel(hud.preview, 120)

        self.assertEqual(cap.size, (100, 100))
        self.assertEqual(hud.controller.session.selected_position, (10, 10))

    def test_size_spin_after_freeze_asks_for_a_new_freeze(self):
        on_apply = MagicMock()
        hud, cap = self.make(on_apply=on_apply)
        self.ready(hud, cap)

        hud.size_spins[0].setValue(150)

        self.assertIn("CTRL", hud.lbl_status.text())
        hud.apply()
        on_apply.assert_not_called()
        self.assertTrue(hud.is_open())

    def test_arrows_nudge_the_picked_pixel(self):
        hud, cap = self.make()
        self.ready(hud, cap)

        QTest.keyClick(hud, Qt.Key.Key_Right)
        self.assertEqual(hud.controller.session.selected_position, (11, 10))
        QTest.keyClick(hud, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(hud.controller.session.selected_position, (11, 20))
        self.assertEqual(hud.pixel_entries[0].text(), "11")

    def test_preview_click_takes_focus_from_size_spin(self):
        hud, cap = self.make()
        hud.activateWindow()
        self.app.processEvents()
        cap.emit((0, 0, 255))
        hud.capture()
        hud.size_spins[0].setFocus()
        self.app.processEvents()
        self.assertTrue(hud.size_spins[0].hasFocus())

        QTest.mouseClick(hud.preview, Qt.MouseButton.LeftButton, pos=QPoint(21, 31))
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Right)

        self.assertTrue(hud.hasFocus())
        self.assertEqual(hud.controller.session.selected_position, (21, 30))
        self.assertEqual(hud.size_spins[0].value(), 100)

    def test_return_in_size_spin_hands_focus_back_for_ctrl(self):
        hud, cap = self.make()
        self.ready(hud, cap)
        hud.activateWindow()
        self.app.processEvents()
        spin = hud.size_spins[0]
        spin.setFocus()
        self.app.processEvents()
        spin.lineEdit().setText("150")

        QTest.keyClick(spin, Qt.Key.Key_Return)

        self.assertEqual(cap.size, (150, 100))
        self.assertTrue(hud.hasFocus())
        cap.emit((0, 255, 0))
        self.keys["ctrl"] = True
        hud._check_keys()
        self.assertFalse(hud.controller.moved_off_hold())
        self.assertEqual(hud.controller.session.held_image.size, (150, 100))

    def test_size_spins_take_focus_only_by_click(self):
        hud, _ = self.make()

        for spin in hud.size_spins:
            self.assertEqual(spin.focusPolicy(), Qt.FocusPolicy.ClickFocus)

    def test_apply_button_disabling_does_not_hand_focus_to_size_spin(self):
        """Windows: 클릭으로 포커스를 받은 적용 버튼이 저장 뒤 비활성화돼도
        다음 CTRL이 동작해야 한다."""
        hud, cap = self.make("continuous")
        hud.activateWindow()
        self.app.processEvents()
        self.ready(hud, cap, pixel=(3, 4))
        hud.btn_apply.setFocus()
        self.app.processEvents()

        hud.apply()
        self.app.processEvents()

        self.assertEqual(hud.saved_count, 1)
        self.assertFalse(isinstance(QApplication.focusWidget(), QAbstractSpinBox))
        self.assertFalse(text_input_has_focus())

    def test_wheel_direction_change_drops_leftover(self):
        hud, cap = self.make()

        self.wheel(hud.preview, 60)
        self.wheel(hud.preview, -60)  # reversal drops the +60 instead of cancelling it
        self.assertEqual(cap.size, (100, 100))
        self.wheel(hud.preview, -60)
        self.assertEqual(cap.size, (90, 90))

    def test_wide_capture_preview_and_hud_stay_bounded(self):
        hud, cap = self.make(capture_size=(1000, 300))
        cap.emit((0, 0, 255))
        hud._render()
        self.app.processEvents()

        self.assertEqual(hud.preview.display_size, (320, 96))
        self.assertLessEqual(hud.width(), 460)

    def test_initial_capture_is_restored(self):
        initial = CaptureResult(
            position=(10, 20),
            capture_size=(120, 80),
            image=Image.new("RGB", (120, 80), (1, 2, 3)),
            pixel=(5, 6),
            color=(1, 2, 3),
        )
        hud, _ = self.make(initial=initial)

        self.assertTrue(hud.btn_apply.isEnabled())
        self.assertEqual([s.value() for s in hud.size_spins], [120, 80])

    def test_new_capture_starts_with_last_size_but_existing_keeps_its_own(self):
        saved = {"capture_size": "240/180"}
        with patch(f"{_CTRL}.StateUtils.load_main_app_state", return_value=saved):
            for mode in ("single", "continuous"):
                hud, cap = self.make(mode)
                self.assertEqual(cap.size, (240, 180))
                self.assertEqual([s.value() for s in hud.size_spins], [240, 180])

            initial = CaptureResult(
                position=(10, 20),
                capture_size=(120, 80),
                image=Image.new("RGB", (120, 80), (1, 2, 3)),
                pixel=(5, 6),
                color=(1, 2, 3),
            )
            hud, cap = self.make(initial=initial)
            self.assertEqual(cap.size, (120, 80))

        hud.size_spins[0].setValue(150)
        hud.close()
        self.assertEqual(self.saved[-1]["capture_size"], "150/80")

    def test_continuous_second_ctrl_saves_to_quick(self):
        hud, cap = self.make("continuous")
        cap.emit((0, 0, 255))
        self.keys["ctrl"] = True
        hud._check_keys()
        self.keys["ctrl"] = False
        hud._check_keys()
        hud.select((3, 4))
        self.keys["ctrl"] = True

        hud._check_keys()

        self.assertEqual(hud.saved_count, 1)
        self.assertIn("1 saved", hud.lbl_title.text())
        self.assertTrue((self.profiles / "Quick.json").exists())

    def test_ctrl_ignored_while_name_has_focus(self):
        hud, cap = self.make()
        cap.emit((0, 0, 255))
        self.keys["ctrl"] = True
        with patch("app.ui.capture_hud.text_input_has_focus", return_value=True):
            hud._check_keys()

        self.assertIsNone(hud.controller.session.held_image)

    def test_single_mode_opens_without_name_focus_so_ctrl_works(self):
        hud, cap = self.make(grab=True)
        QApplication.processEvents()

        self.assertIsNot(QApplication.focusWidget(), hud.entry_name)
        self.assertFalse(text_input_has_focus())
        cap.emit((0, 0, 255))
        self.keys["ctrl"] = True
        hud._check_keys()
        self.assertIsNotNone(hud.controller.session.held_image)

    def test_alt_moves_box_to_pointer_and_hud_steps_aside(self):
        hud, _ = self.make()
        hud.move(400, 300)
        self.keys["alt"] = True
        with patch("app.ui.capture_hud.QCursor.pos", return_value=QPoint(420, 320)):
            hud._check_keys()

        self.assertEqual(hud.controller.box()[:2], (420, 320))
        frame = hud.frameGeometry().getRect()
        self.assertFalse(rects_overlap(frame, hud.controller.box()))


    def _alt_to(self, hud: CaptureHud, x: int, y: int) -> None:
        self.keys["alt"] = True
        with patch("app.ui.capture_hud.QCursor.pos", return_value=QPoint(x, y)):
            hud._check_keys()

    def test_hud_returns_home_when_alt_moves_the_box_away(self):
        hud, _ = self.make()
        hud.move(400, 300)
        self._alt_to(hud, 420, 320)
        self.assertNotEqual(hud.pos(), QPoint(400, 300))

        self._alt_to(hud, 0, 0)  # box leaves the home area

        self.assertEqual(hud.pos(), QPoint(400, 300))

    def test_hud_stays_aside_after_alt_is_released(self):
        hud, _ = self.make()
        hud.move(400, 300)
        self._alt_to(hud, 420, 320)
        aside = hud.pos()
        self.keys["alt"] = False
        hud.controller.session.set_position((0, 0))

        hud._check_keys()

        self.assertEqual(hud.pos(), aside)

    def test_user_drag_while_aside_becomes_new_home(self):
        hud, _ = self.make()
        hud.move(400, 300)
        self._alt_to(hud, 420, 320)
        hud.move(50, 500)  # the user drags the HUD somewhere else

        self._alt_to(hud, 0, 0)

        self.assertEqual(hud.pos(), QPoint(50, 500))

    def test_close_while_aside_saves_home_position(self):
        hud, _ = self.make()
        hud.move(400, 300)
        self._alt_to(hud, 420, 320)

        hud.close()

        scale = hud._scale
        self.assertEqual(
            self.saved[-1]["capture_hud_pos"],
            f"{round(400 * scale)}/{round(300 * scale)}",
        )


class TestOpenQuickCapture(HudTestCase):
    def make_parent(self) -> QWidget:
        parent = QWidget()
        parent.quick_hud = None  # type: ignore[attr-defined]
        parent.profiles_dir = self.profiles  # type: ignore[attr-defined]
        parent.update_ui = MagicMock()  # type: ignore[attr-defined]
        self.addCleanup(parent.deleteLater)
        return parent

    def test_opens_once_and_clears_slot_on_close(self):
        parent = self.make_parent()
        with patch(
            "app.engine.capture_session.ScreenshotCapturer", FakeCapturer
        ):
            open_quick_capture(parent)
            hud = parent.quick_hud  # type: ignore[attr-defined]
            self.assertIsInstance(hud, CaptureHud)
            self.assertEqual(hud.mode, "continuous")

            open_quick_capture(parent)
            self.assertIs(parent.quick_hud, hud)  # type: ignore[attr-defined]

            hud.close()

        self.assertIsNone(parent.quick_hud)  # type: ignore[attr-defined]
        parent.update_ui.assert_called_once()  # type: ignore[attr-defined]
        self.assertTrue((self.profiles / "Quick.json").exists())

    def test_retranslate_updates_capture_hud_labels(self):
        from app.utils.i18n import set_language

        set_language("en")
        parent = self.make_parent()
        with patch("app.engine.capture_session.ScreenshotCapturer", FakeCapturer):
            open_quick_capture(parent)
            hud = parent.quick_hud  # type: ignore[attr-defined]
            self.assertEqual(hud.btn_recapture.text(), "Recapture")
            set_language("ko")
            hud.retranslate()
            self.assertEqual(hud.btn_recapture.text(), "다시 캡처")
            hud.close()
        set_language("en")


if __name__ == "__main__":
    unittest.main(verbosity=2)
