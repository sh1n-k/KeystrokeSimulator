import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox, QLabel, QSpinBox, QToolButton, QWidget

from tests.qt_support import qt_app
from tests.test_capture_controller import FakeCapturer

from app.domain.capture_geometry import CaptureResult
from app.domain.models import EventModel, GaugeCondition, ProfileModel, UserSettings
from app.storage.app_state import StateUtils
from app.storage.profile_storage import load_profile, save_profile
from app.storage.run_sets_storage import get_run_set, upsert_run_set
from app.ui.capture_hud import open_quick_capture
from app.ui.workspace import (
    CENTER_MIN_WIDTH,
    SIDEBAR_MIN_WIDTH,
    SIDEBAR_WIDTH,
    WorkspaceWindow,
    clamp_workspace_splits,
    open_workspace,
)
from app.ui.workspace_detail import WAIT_KEY_ITEM
from app.ui.workspace_detail_base import PANEL_MIN_WIDTH, PANEL_WIDTH
from app.utils.i18n import set_language


def rule(name, group=None, priority=0, **kwargs):
    return EventModel(event_name=name, group_id=group, priority=priority, **kwargs)


def signal(name, **kwargs):
    return EventModel(
        event_name=name,
        execute_action=False,
        latest_position=(10, 20),
        clicked_position=(1, 2),
        held_screenshot=Image.new("RGB", (5, 5), (255, 0, 0)),
        ref_pixel_value=(255, 0, 0),
        **kwargs,
    )


class FakeHost(QWidget):
    """`RunWindow`가 작업 공간에 주는 것만 흉내 낸다."""

    def __init__(self) -> None:
        super().__init__()
        self.workspace: QWidget | None = None
        self.profiles_dir = Path("profiles")
        self.run_sets_path = Path("run_sets.json")
        self.run = MagicMock(is_running=False)
        self.settings = UserSettings()
        self.reload_targets = MagicMock()
        self.follow_renamed_run_set = MagicMock()
        self.follow_workspace_item = MagicMock()
        self.update_ui = MagicMock()


class WorkspaceWindowCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = qt_app()
        set_language("en")
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        # 정리 순서: cleanup은 tearDown 뒤 역순으로 돈다. 테스트가 등록한 cleanup
        # (예: HUD 닫기 → 상태 저장)이 임시 폴더 안에서 끝나도록 복귀를 맨 뒤에 둔다.
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)
        save_profile(
            Path("profiles"),
            ProfileModel(
                name="P",
                event_list=[
                    signal("S"),
                    rule("02 b", "g", 1, key_to_enter="2", conditions={"S": True}),
                    rule("01 a", "g", 1, key_to_enter="1", conditions={"S": True}),
                    rule("loose"),
                ],
            ),
            name="P",
        )
        self.host = FakeHost()
        open_workspace(self.host, kind="profile", name="P")
        self.ws = self.host.workspace
        assert isinstance(self.ws, WorkspaceWindow)

    def tearDown(self) -> None:
        ws = self.ws
        if ws.is_open():
            ws.model.close()
            ws._closed = True
            ws.close()
        self.host.deleteLater()
        self.app.processEvents()

    def event(self, name: str) -> EventModel:
        return next(e for e in self.ws.model.profile.event_list if e.event_name == name)

    def saved(self) -> list[EventModel]:
        return load_profile(Path("profiles"), "P", migrate=False).event_list

    def flush(self) -> None:
        self.assertTrue(self.ws.model.flush())


class TestOpening(WorkspaceWindowCase):
    def test_reopening_reuses_the_window_and_selects(self) -> None:
        upsert_run_set("Raid", ["P"], Path("run_sets.json"))
        self.ws.on_catalog_changed()

        open_workspace(self.host, kind="run_set", name="Raid")

        self.assertIs(self.host.workspace, self.ws)
        self.assertEqual(self.ws.model.current_item(), ("run_set", "Raid"))
        self.assertIs(self.ws.center.currentWidget(), self.ws.run_set_view)
        self.assertTrue(self.ws.detail.isHidden())

    def test_opened_item_becomes_the_run_target(self) -> None:
        self.host.follow_workspace_item.assert_called_with("profile", "P")
        upsert_run_set("Raid", ["P"], Path("run_sets.json"))
        self.ws.on_catalog_changed()

        self.ws.model.new_profile("B")
        self.host.follow_workspace_item.assert_called_with("profile", "B")
        self.ws.model.open_run_set("Raid")
        self.host.follow_workspace_item.assert_called_with("run_set", "Raid")

    def test_sidebar_stays_put_across_items_and_options(self) -> None:
        upsert_run_set("Raid", ["P"], Path("run_sets.json"))
        self.ws.on_catalog_changed()
        self.app.processEvents()
        top = self.ws.sidebar.mapTo(self.ws, self.ws.sidebar.rect().topLeft())

        self.ws._toggle_options()
        self.app.processEvents()
        self.assertEqual(self.ws.sidebar.mapTo(self.ws, self.ws.sidebar.rect().topLeft()), top)

        self.ws.model.open_run_set("Raid")
        self.app.processEvents()
        self.assertEqual(self.ws.sidebar.mapTo(self.ws, self.ws.sidebar.rect().topLeft()), top)
        self.assertTrue(self.ws.header.isHidden())
        self.assertTrue(self.ws.top_bar.isHidden())  # empty row is folded away

        self.ws.set_running(True)
        self.assertFalse(self.ws.top_bar.isHidden())  # running badge still shows
        self.ws.set_running(False)
        self.assertTrue(self.ws.top_bar.isHidden())

        self.ws.model.open_profile("P")
        self.assertFalse(self.ws.top_bar.isHidden())
        self.assertFalse(self.ws.header.isHidden())

    def test_list_shows_sections_in_run_order(self) -> None:
        store = self.ws.tree.store
        heads = [store.item(r, 0).text() for r in range(store.rowCount())]
        self.assertEqual(
            heads, ["States (1)", "Actions · group g (2)", "Actions · no group (1)"]
        )
        group = store.item(1, 0)
        names = [group.child(r, 0).text() for r in range(group.rowCount())]
        self.assertEqual(names, ["⋮⋮ 01 a", "⋮⋮ 02 b"])
        loose = store.item(2, 0).child(0, 3).text()
        self.assertIn("no key", loose)

    def test_sidebar_lists_profiles_and_marks_current(self) -> None:
        self.assertEqual(self.ws.sidebar.names("profile"), ["Quick", "P"])
        selected = self.ws.sidebar.tree.selectedItems()
        self.assertEqual(selected[0].text(0), "P")

    def test_selecting_a_row_fills_the_detail_panel(self) -> None:
        event = self.event("02 b")
        self.ws.tree.select([event])

        detail = self.ws.detail
        self.assertIs(detail.current, event)
        self.assertEqual(detail.entry_name.text(), "02 b")
        self.assertEqual(detail.combo_key.currentText(), "2")
        self.assertEqual(detail.combo_group.currentText(), "g")
        self.assertFalse(detail.editor.isHidden())

    def test_multi_selection_shows_bulk_actions(self) -> None:
        self.ws.tree.select([self.event("01 a"), self.event("02 b")])

        self.assertFalse(self.ws.detail.bulk.isHidden())
        self.assertTrue(self.ws.detail.editor.isHidden())
        self.assertEqual(self.ws.detail.lbl_title.text(), "2 selected")


class TestEditing(WorkspaceWindowCase):
    def test_name_edit_autosaves_and_renames_references(self) -> None:
        self.ws.tree.select([self.event("S")])
        self.ws.detail.entry_name.setText("Sig")
        self.ws.detail.commit_name()
        self.assertEqual(self.ws.model.save_state, "saving")

        QTest.qWait(400)

        self.assertEqual(self.ws.model.save_state, "saved")
        saved = {e.event_name: e for e in self.saved()}
        self.assertIn("Sig", saved)
        self.assertEqual(saved["01 a"].conditions, {"Sig": True})
        self.assertTrue(self.ws.lbl_save.text().startswith("Saved"))

    def test_save_error_message_is_cleared_after_save_recovers(self) -> None:
        model = self.ws.model
        model.save_state = "error"
        model.save_detail = "disk full"
        self.ws.on_save_state_changed()
        self.assertEqual(self.ws.lbl_status.text(), "disk full")

        model.save_state = "saved"
        self.ws.on_save_state_changed()

        self.assertEqual(self.ws.lbl_status.text(), "")

    def test_duplicate_name_is_refused_in_place(self) -> None:
        self.ws.tree.select([self.event("S")])
        self.ws.detail.entry_name.setText("loose")
        self.assertFalse(self.ws.detail.commit_name())

        self.assertIn("already exists", self.ws.detail.lbl_name_error.text())
        self.assertEqual(self.event("S").event_name, "S")

    def _refused_rename_then_open_other(self, via_run_set: bool) -> list[EventModel]:
        save_profile(
            Path("profiles"),
            ProfileModel(
                name="Q",
                event_list=[signal("S"), rule("Attack", conditions={"S": True})],
            ),
            name="Q",
        )
        self.ws.tree.select([self.event("S")])
        self.ws.detail.entry_name.setText("loose")
        self.assertFalse(self.ws.detail.commit_name())

        if via_run_set:
            upsert_run_set("Set", ["P"], Path("run_sets.json"))
            self.ws.model.open_run_set("Set")
        self.ws.model.open_profile("Q")
        self.ws.model.flush()
        return load_profile(Path("profiles"), "Q", migrate=False).event_list

    def test_refused_name_is_not_applied_to_the_next_profile(self) -> None:
        saved = self._refused_rename_then_open_other(via_run_set=False)

        self.assertEqual(saved[1].conditions, {"S": True})
        self.assertEqual([e.event_name for e in saved], ["S", "Attack"])

    def test_refused_name_is_not_applied_after_run_set_view(self) -> None:
        saved = self._refused_rename_then_open_other(via_run_set=True)

        self.assertEqual(saved[1].conditions, {"S": True})

    def test_delete_key_then_undo_shortcut(self) -> None:
        self.ws.show()
        self.ws.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.ws, 1000))
        self.ws.tree.select([self.event("S")])
        self.ws.tree.setFocus()

        QTest.keyClick(self.ws.tree, Qt.Key.Key_Delete)
        self.assertNotIn("S", [e.event_name for e in self.ws.model.profile.event_list])
        self.assertEqual(self.event("01 a").conditions, {})
        self.assertEqual(self.ws.btn_undo.text(), "Undo: delete")

        undo = QKeySequence(QKeySequence.StandardKey.Undo)[0]
        QTest.keyClick(self.ws.tree, undo.key(), undo.keyboardModifiers())

        self.assertEqual(self.event("01 a").conditions, {"S": True})
        self.assertFalse(self.ws.btn_undo.isEnabled())

    def test_drag_drop_reorders_within_section_only(self) -> None:
        first, second = self.event("01 a"), self.event("02 b")

        self.assertTrue(self.ws.tree.drop(second, first))
        self.flush()
        saved = {e.event_name: e.priority for e in self.saved() if e.execute_action}
        self.assertEqual((saved["02 b"], saved["01 a"]), (0, 1))

        self.assertFalse(self.ws.tree.drop(self.event("loose"), first))
        self.assertIn("same section", self.ws.lbl_status.text())

    def test_drop_is_refused_while_searching(self) -> None:
        self.ws.entry_search.setText("0")

        self.assertFalse(self.ws.tree.drop(self.event("02 b"), self.event("01 a")))

    def test_search_filters_rows(self) -> None:
        self.ws.entry_search.setText("loose")

        store = self.ws.tree.store
        self.assertEqual(store.rowCount(), 1)
        self.assertEqual(store.item(0, 0).child(0, 0).text(), "⋮⋮ loose")

    def test_clear_screen_is_undoable(self) -> None:
        event = self.event("S")
        image = event.held_screenshot
        self.ws.tree.select([event])

        self.ws.detail.screen_section.btn_clear_screen.click()
        self.assertIsNone(event.held_screenshot)
        self.ws.undo()

        self.assertIs(self.event("S").held_screenshot, image)

    def test_capture_button_opens_hud_and_apply_is_undoable(self) -> None:
        event = self.event("S")
        self.ws.tree.select([event])
        with patch("app.ui.capture_hud.CaptureHud") as hud:
            self.ws.detail.screen_section.btn_capture.click()
        kwargs = hud.call_args.kwargs
        self.assertEqual(kwargs["mode"], "single")
        self.assertEqual(kwargs["name"], "S")
        self.assertIsNotNone(kwargs["initial"])
        self.assertTrue(kwargs["border"])

        kwargs["on_apply"](
            CaptureResult(
                position=(50, 60),
                capture_size=(5, 5),
                image=Image.new("RGB", (5, 5), (0, 0, 255)),
                pixel=(3, 3),
                color=(0, 0, 255),
            )
        )
        self.assertEqual(self.event("S").latest_position, (50, 60))
        self.ws.undo()
        self.assertEqual(self.event("S").latest_position, (10, 20))

    def test_capture_while_running_draws_no_border(self) -> None:
        self.host.run.is_running = True
        self.ws.tree.select([self.event("S")])
        with patch("app.ui.capture_hud.CaptureHud") as hud:
            self.ws.detail.screen_section.btn_capture.click()

        self.assertFalse(hud.call_args.kwargs["border"])

    def test_new_signal_comes_from_the_hud(self) -> None:
        self.host.run.is_running = True
        with patch("app.ui.capture_hud.CaptureHud") as hud:
            self.ws.btn_add_signal.click()
        kwargs = hud.call_args.kwargs
        self.assertFalse(kwargs["border"])  # no border while running
        kwargs["on_name_change"]("Buff")
        kwargs["on_apply"](
            CaptureResult(
                position=(1, 1),
                capture_size=(5, 5),
                image=Image.new("RGB", (5, 5)),
                pixel=(0, 0),
                color=(0, 0, 0),
            )
        )

        added = self.event("Buff")
        self.assertFalse(added.execute_action)
        self.assertEqual(self.ws.tree.selected_events(), [added])

    def _capture(self, position=(100, 50), color=(200, 0, 0)) -> CaptureResult:
        return CaptureResult(
            position=position,
            capture_size=(5, 5),
            image=Image.new("RGB", (5, 5), color),
            pixel=(0, 0),
            color=color,
        )

    def _open_picker(self, button, screen):
        with (
            patch("app.ui.workspace_detail_gauge.PICKER_HIDE_DELAY_MS", 0),
            patch(
                "app.ui.workspace_detail_gauge.capture_primary_screen",
                side_effect=lambda done: done(screen),
            ),
        ):
            button.click()
            QTest.qWait(20)
        overlay = self.ws.detail.gauge_section.point_picker
        self.assertIsNotNone(overlay)
        self.assertTrue(overlay.isVisible())
        return overlay

    def test_picker_reports_screen_failure(self) -> None:
        with patch("app.ui.capture_hud.CaptureHud") as hud:
            self.ws.btn_add_gauge.click()
        hud.call_args.kwargs["on_apply"](self._capture())
        detail = self.ws.detail
        gauge = detail.gauge_section
        detail.screen_section.capture_hud = None
        with (
            patch("app.ui.workspace_detail_gauge.PICKER_HIDE_DELAY_MS", 0),
            patch("app.ui.workspace_detail_gauge.capture_primary_screen", side_effect=lambda done: done(None)),
        ):
            gauge.btn_gauge_end.click()
            QTest.qWait(20)
        self.assertIn("screen recording", gauge.lbl_gauge_pick_error.text())
        self.assertFalse(gauge._picker_pending)
        self.assertFalse(self.ws.isHidden())

        # 오버레이를 만들다 실패해도 창이 돌아온다
        screen = Image.new("RGB", (400, 200))
        with (
            patch("app.ui.point_picker.PointPickerOverlay.open", side_effect=RuntimeError("x")),
            patch("app.ui.workspace_detail_gauge.PICKER_HIDE_DELAY_MS", 0),
            patch("app.ui.workspace_detail_gauge.capture_primary_screen", side_effect=lambda done: done(screen)),
        ):
            gauge.btn_gauge_end.click()
            QTest.qWait(20)
        self.assertFalse(self.ws.isHidden())
        self.assertFalse(gauge._picker_pending)

        # 실행 중에는 열지 않고, 실행을 시작하면 떠 있던 선택 창을 닫는다
        overlay = self._open_picker(gauge.btn_gauge_end, screen)
        self.ws.save_before_run()
        self.assertFalse(overlay.isVisible())
        self.assertFalse(self.ws.isHidden())
        self.host.run.is_running = True
        gauge.btn_gauge_end.click()
        self.assertFalse(gauge._picker_pending)
        self.host.run.is_running = False

        # 오른쪽 클릭은 취소
        overlay = self._open_picker(gauge.btn_gauge_end, screen)
        QTest.mouseClick(overlay, Qt.MouseButton.RightButton, pos=overlay.to_logical((150, 50)))
        self.assertFalse(overlay.isVisible())
        self.assertIsNone(detail.current.gauge_end_position)

    def test_gauge_results_from_worker_thread_run_on_main_thread(self) -> None:
        # 선택 창 화면과 점 위치 확인 결과는 작업 스레드에서 시그널로 넘어와
        # 메인 스레드에서 처리된다.
        import threading

        from app.engine.gauge_probe import GaugeProbe

        detail = self.ws.detail
        gauge = detail.gauge_section
        meta = gauge.metaObject()
        for sig in ("gauge_probe_done(PyObject,PyObject)", "gauge_picker_ready(PyObject,PyObject)"):
            self.assertGreaterEqual(meta.indexOfSignal(sig), 0, sig)

        with patch("app.ui.capture_hud.CaptureHud") as hud:
            self.ws.btn_add_gauge.click()
        hud.call_args.kwargs["on_apply"](self._capture())
        detail.screen_section.capture_hud = None
        workers: list[threading.Thread] = []

        def wait_until(cond) -> bool:
            for _ in range(200):
                if cond():
                    return True
                QTest.qWait(10)
            return cond()

        def in_worker(fn, *args) -> None:
            worker = threading.Thread(target=fn, args=args)
            workers.append(worker)
            worker.start()

        screen = Image.new("RGB", (400, 200), (60, 60, 60))
        with (
            patch("app.ui.workspace_detail_gauge.PICKER_HIDE_DELAY_MS", 0),
            patch(
                "app.ui.workspace_detail_gauge.capture_primary_screen",
                side_effect=lambda done: in_worker(done, screen),
            ),
        ):
            gauge.btn_gauge_end.click()
            self.assertTrue(wait_until(lambda: gauge.point_picker is not None))
        overlay = gauge.point_picker
        assert overlay is not None
        self.assertTrue(overlay.isVisible())
        self.assertEqual(overlay.thread(), self.app.thread())
        QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=overlay.to_logical((190, 50)))
        self.assertFalse(detail.window().isHidden())

        probe = GaugeProbe(
            image=Image.new("RGB", (115, 25), (5, 5, 5)),
            origin=(88, 38),
            states=("filled",) * 9 + ("other",),
        )
        from app.ui import workspace_detail_gauge

        render_threads: list[threading.Thread] = []
        real_render = workspace_detail_gauge.render_gauge_points

        def spy_render(*args, **kwargs):
            render_threads.append(threading.current_thread())
            return real_render(*args, **kwargs)

        with (
            patch.object(
                self.ws.model,
                "probe_gauge",
                side_effect=lambda e, done: (in_worker(done, probe), True)[1],
            ),
            patch("app.ui.workspace_detail_gauge.render_gauge_points", side_effect=spy_render),
        ):
            gauge.btn_gauge_probe.click()
            self.assertTrue(wait_until(lambda: not gauge.lbl_gauge_probe_image.isHidden()))
        for worker in workers:
            worker.join(1)
        self.assertEqual(len(workers), 2)
        self.assertTrue(all(w is not threading.main_thread() for w in workers))
        self.assertEqual(render_threads, [threading.main_thread()])
        self.assertTrue(gauge.btn_gauge_probe.isEnabled())

    def test_gauge_from_hud_then_last_cell_and_conditions(self) -> None:
        with patch("app.ui.capture_hud.CaptureHud") as hud:
            self.ws.btn_add_gauge.click()
        kwargs = hud.call_args.kwargs
        self.assertEqual(kwargs["name"], "Gauge")
        kwargs["on_name_change"]("HP")
        kwargs["on_apply"](self._capture())

        hp = self.event("HP")
        self.assertTrue(hp.is_gauge())
        self.assertEqual(self.ws.tree.selected_events(), [hp])
        detail = self.ws.detail
        gauge = detail.gauge_section
        self.assertFalse(gauge.gauge_box.isHidden())
        self.assertTrue(detail.cond_box.isHidden())
        self.assertTrue(gauge.gauge_cond_box.isHidden())
        self.assertFalse(detail.lbl_kind_gauge.isHidden())
        self.assertTrue(detail.radio_rule.isHidden())
        self.assertEqual(detail.screen_section.btn_capture.text(), "Capture first cell…")
        self.assertIn("Set the last cell.", detail.lbl_issues.text())

        # 마지막 칸: 멈춘 화면에서 클릭 한 번(측정점 미리보기)
        screen = Image.new("RGB", (400, 200), (60, 60, 60))
        for i in range(6):
            screen.putpixel((100 + i * 10, 50), (200, 0, 0))
        overlay = self._open_picker(gauge.btn_gauge_end, screen)
        self.assertIn("last cell", overlay.picker.instruction())
        overlay._cursor = overlay.to_logical((190, 50))
        states = [s for _p, s in overlay.picker.preview((190, 50))]
        self.assertEqual(states, ["filled"] * 6 + ["empty"] * 4)
        overlay.grab()  # 그리기 경로가 예외 없이 돈다
        QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=overlay.to_logical((190, 50)))
        self.assertEqual(hp.gauge_end_position, (190, 50))
        self.assertFalse(detail.window().isHidden())  # 작업 공간 창이 돌아온다
        self.assertEqual(gauge.lbl_gauge_end.text(), "(100, 50) → (190, 50)")

        # 점 위치 확인: 측정 결과를 십자선 미리보기와 값으로 보인다.
        from app.engine.gauge_probe import GaugeProbe

        probe = GaugeProbe(
            image=Image.new("RGB", (115, 25), (5, 5, 5)),
            origin=(88, 38),
            states=("filled",) * 9 + ("other",),
            value=None,
        )
        with patch.object(
            self.ws.model, "probe_gauge", side_effect=lambda e, done: (done(probe), True)[1]
        ):
            gauge.btn_gauge_probe.click()
            self.app.processEvents()
        self.assertFalse(gauge.lbl_gauge_probe_image.isHidden())
        self.assertIn("HP ?/10", gauge.lbl_gauge_probe.text())
        self.assertIn("cell 10", gauge.lbl_gauge_probe.text())
        overlay = self._open_picker(gauge.btn_gauge_empty, screen)
        QTest.keyClick(overlay, Qt.Key.Key_Escape)  # 취소하면 바뀌지 않는다
        self.assertIsNone(hp.gauge_empty_value)
        overlay = self._open_picker(gauge.btn_gauge_empty, screen)
        QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=overlay.to_logical((300, 50)))
        self.assertEqual(hp.gauge_empty_value, (60, 60, 60))
        self.assertEqual(gauge.lbl_gauge_empty.text(), "60,60,60")
        self.assertTrue(gauge.lbl_gauge_probe_image.isHidden())  # 설정이 바뀌면 결과를 숨긴다
        self.host.run.is_running = True
        self.ws.set_running(True)  # 상세 패널을 다시 그려 버튼을 막는다
        self.assertFalse(gauge.btn_gauge_probe.isEnabled())  # 실행 중에는 확인하지 않는다
        self.assertFalse(gauge.btn_gauge_end.isEnabled())
        self.assertFalse(gauge.btn_gauge_empty.isEnabled())
        self.host.run.is_running = False
        self.ws.set_running(False)
        self.assertTrue(gauge.btn_gauge_end.isEnabled())
        self.assertTrue(gauge.btn_gauge_empty.isEnabled())
        self.assertTrue(detail.lbl_issues.isHidden())

        gauge.spin_gauge_cells.setValue(5)
        self.assertEqual(hp.gauge_cells, 5)
        gauge.spin_drop_cells.setValue(2)
        self.assertEqual(hp.gauge_drop_cells, 2)

        loose = self.event("loose")
        self.ws.tree.select([loose])
        self.assertTrue(gauge.gauge_box.isHidden())
        # 통합 ＋ 조건 추가 ▾ 메뉴 도입으로 게이지 조건이 0개면 편집 박스는 숨긴다.
        self.assertTrue(gauge.gauge_cond_box.isHidden())
        self.assertTrue(gauge.gauge_cond_table.isHidden())
        gauge._fill_gauge_condition_menu()
        (action,) = gauge.gauge_cond_menu.actions()
        self.assertEqual(action.text(), "HP")
        action.trigger()
        self.assertEqual(loose.gauge_conditions, {"HP": GaugeCondition(max_cells=1)})
        self.assertFalse(gauge.gauge_cond_box.isHidden())

        table = gauge.gauge_cond_table
        self.assertFalse(table.isHidden())
        lo, hi = table.cellWidget(0, 1).findChildren(QSpinBox)
        self.assertEqual((lo.text(), hi.maximum()), ("—", 5))
        lo.setValue(3)  # 최소 3 > 최대 1: 거부하고 되돌린다
        self.assertEqual(loose.gauge_conditions["HP"], GaugeCondition(max_cells=1))
        self.assertFalse(gauge.lbl_gauge_cond_error.isHidden())
        lo, hi = table.cellWidget(0, 1).findChildren(QSpinBox)
        hi.setValue(4)
        self.assertEqual(loose.gauge_conditions["HP"], GaugeCondition(max_cells=4))
        drop = table.cellWidget(0, 2)
        assert isinstance(drop, QComboBox)
        drop.setCurrentIndex(1)
        drop.activated.emit(1)
        self.assertEqual(loose.gauge_conditions["HP"], GaugeCondition(max_cells=4, drop=True))
        self.flush()
        saved = next(e for e in self.saved() if e.event_name == "loose")
        self.assertEqual(saved.gauge_conditions, loose.gauge_conditions)

        percent = table.cellWidget(0, 1).findChild(QLabel, "gauge_percent")
        assert percent is not None
        self.assertEqual(percent.text(), "≤80%")

        # 빈 칸 색이 있으면 경고하지 않고, 지우면 0에서 켜지는 동작(loose)을 알린다.
        self.ws.tree.select([hp])
        self.assertTrue(gauge.lbl_gauge_hidden_warn.isHidden())
        gauge.btn_gauge_empty_clear.click()
        self.assertIsNone(hp.gauge_empty_value)
        self.assertFalse(gauge.lbl_gauge_hidden_warn.isHidden())
        self.assertIn("loose", gauge.lbl_gauge_hidden_warn.text())

        # 칸 수를 바꾸면 조건이 같은 비율로 옮겨진다(5칸의 ≤4 → 3칸의 ≤2).
        self.ws.tree.select([hp])
        gauge.spin_gauge_cells.setValue(3)
        self.assertEqual(loose.gauge_conditions["HP"].max_cells, 2)
        self.assertIn("same ratio", self.ws.lbl_status.text())
        # 파일을 직접 고쳐 범위를 넘은 값은 잘리지 않고 경고와 함께 보인다.
        hp.gauge_cells = 2
        self.ws.tree.select([loose])
        lo, hi = table.cellWidget(0, 1).findChildren(QSpinBox)
        self.assertEqual(hi.value(), 2)
        hp.gauge_cells = 1
        self.ws.tree.select([hp])
        self.ws.tree.select([loose])
        item = table.item(0, 0)
        assert item is not None
        self.assertEqual(item.text(), "HP ⚠")

        remove = table.cellWidget(0, 3)
        assert isinstance(remove, QToolButton)
        remove.click()
        self.assertEqual(loose.gauge_conditions, {})

    def test_wait_item_in_key_combo_sets_wait_action(self) -> None:
        event = self.event("02 b")
        self.ws.tree.select([event])
        combo = self.ws.detail.combo_key

        index = combo.findData(WAIT_KEY_ITEM)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.flush()

        self.assertTrue(event.wait_action)
        self.assertIsNone(event.key_to_enter)
        saved = next(e for e in self.saved() if e.event_name == "02 b")
        self.assertTrue(saved.wait_action)
        self.ws.tree.select([self.event("01 a")])
        self.ws.tree.select([event])
        self.assertEqual(combo.currentIndex(), index)

        key_index = combo.findText("3")
        combo.setCurrentIndex(key_index)
        combo.activated.emit(key_index)
        self.assertFalse(event.wait_action)
        self.assertEqual(event.key_to_enter, "3")

    @unittest.skipUnless(sys.platform == "darwin", "mouse actions are macOS only")
    def test_mouse_item_in_key_combo_saves_mouse_value(self) -> None:
        event = self.event("02 b")
        self.ws.tree.select([event])
        combo = self.ws.detail.combo_key

        index = combo.findData("M_LEFT")
        self.assertEqual(combo.itemText(index), "Mouse left click")
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        self.flush()

        self.assertEqual(event.key_to_enter, "M_LEFT")
        saved = next(e for e in self.saved() if e.event_name == "02 b")
        self.assertEqual(saved.key_to_enter, "M_LEFT")
        self.ws.tree.select([self.event("01 a")])
        self.ws.tree.select([event])
        self.assertEqual(combo.currentIndex(), index)

    def test_add_rule_selects_it_and_saves_incomplete(self) -> None:
        self.ws.btn_add_rule.click()
        self.flush()

        self.assertEqual(self.ws.detail.entry_name.text(), "Action")
        self.assertIn("Action", [e.event_name for e in self.saved()])
        self.assertIn("No key 2", self.ws.lbl_counts.text())

    def test_bulk_turn_off(self) -> None:
        a, b = self.event("01 a"), self.event("02 b")
        self.ws.tree.select([a, b])

        self.ws.detail.bulk_section.bulk_buttons[1].click()

        self.assertEqual([a.use_event, b.use_event], [False, False])
        self.assertEqual(self.ws.tree.selected_events(), [a, b])

    def test_bulk_action_fields_need_actions_only(self) -> None:
        bulk = self.ws.detail.bulk_section
        self.ws.tree.select([self.event("S"), self.event("loose")])
        self.assertFalse(bulk.bulk_action_box.isEnabled())
        self.assertFalse(bulk.lbl_bulk_action_hint.isHidden())

        a, b = self.event("01 a"), self.event("02 b")
        self.ws.tree.select([a, b])
        self.assertTrue(bulk.bulk_action_box.isEnabled())
        self.assertTrue(bulk.lbl_bulk_action_hint.isHidden())

        bulk.entry_bulk_duration.setText("80")
        bulk.btn_bulk_timing.click()
        bulk.entry_bulk_cooldown.setText("1.5")
        bulk.btn_bulk_cooldown.click()

        self.assertEqual([a.press_duration_ms, b.press_duration_ms], [80, 80])
        self.assertEqual([a.cooldown_ms, b.cooldown_ms], [1500, 1500])
        self.assertEqual(bulk.entry_bulk_duration.text(), "80")
        self.assertEqual(self.ws.tree.selected_events(), [a, b])

    def test_bulk_mixed_blank_field_keeps_each_value(self) -> None:
        bulk = self.ws.detail.bulk_section
        a, b = self.event("01 a"), self.event("02 b")
        a.press_duration_ms, b.press_duration_ms = 80, 100
        a.cooldown_ms, b.cooldown_ms = 1000, 2000
        self.ws.tree.select([a, b])
        self.assertEqual(bulk.entry_bulk_duration.text(), "")
        self.assertEqual(bulk.entry_bulk_duration.placeholderText(), "mixed")

        bulk.entry_bulk_random.setText("40")
        bulk.btn_bulk_timing.click()
        bulk.btn_bulk_cooldown.click()

        self.assertEqual([a.press_duration_ms, b.press_duration_ms], [80, 100])
        self.assertEqual([a.randomization_ms, b.randomization_ms], [40, 40])
        self.assertEqual([a.cooldown_ms, b.cooldown_ms], [1000, 2000])

    def bulk_table_text(self) -> list[list[str]]:
        table = self.ws.detail.bulk_section.bulk_cond_table
        if not table.isVisibleTo(self.ws.detail):
            return []
        return [
            [table.item(r, c).text() for c in range(table.columnCount())]
            for r in range(table.rowCount())
        ]

    def test_bulk_condition_panel_sets_and_removes(self) -> None:
        a, loose = self.event("01 a"), self.event("loose")
        self.ws.tree.select([a, loose])
        bulk = self.ws.detail.bulk_section
        combo = bulk.combo_bulk_cond

        self.assertEqual(
            [combo.itemText(i) for i in range(combo.count())],
            ["S", "01 a", "02 b", "loose"],
        )
        self.assertEqual(self.bulk_table_text(), [["S", "●", "—"]])

        combo.setCurrentText("S")
        bulk.combo_bulk_cond_state.setCurrentIndex(1)  # off
        bulk.btn_bulk_cond_set.click()

        self.assertEqual((a.conditions, loose.conditions), ({"S": False}, {"S": False}))
        self.assertEqual(self.ws.tree.selected_events(), [a, loose])
        self.assertEqual(self.bulk_table_text(), [["S", "○", "○"]])
        self.assertEqual(combo.currentText(), "S")

        bulk.btn_bulk_cond_remove.click()

        self.assertEqual((a.conditions, loose.conditions), ({}, {}))
        self.assertEqual(self.bulk_table_text(), [])
        self.assertEqual(bulk.lbl_bulk_cond_hint.text(), "No conditions")

    def test_bulk_matrix_cell_cycles_one_event(self) -> None:
        a, loose = self.event("01 a"), self.event("loose")
        self.ws.tree.select([a, loose])
        bulk = self.ws.detail.bulk_section
        header = bulk.bulk_cond_table.horizontalHeaderItem(2)
        self.assertEqual((header.text(), header.toolTip()), ("②", "loose"))
        self.assertEqual(bulk.lbl_bulk_cond_legend.text(), "① 01 a   ② loose")

        bulk.bulk_cond_table.cellClicked.emit(0, 2)  # S × loose: 없음 → 켜짐

        self.assertEqual(loose.conditions, {"S": True})
        self.assertEqual(a.conditions, {"S": True})
        self.assertEqual(self.ws.tree.selected_events(), [a, loose])
        self.assertEqual(self.bulk_table_text(), [["S", "●", "●"]])
        self.assertEqual(bulk.combo_bulk_cond.currentText(), "S")

        bulk.bulk_cond_table.cellClicked.emit(0, 0)  # 이름 칸은 고르기만 한다
        self.assertEqual(loose.conditions, {"S": True})

    def test_bulk_condition_summary_for_many_events(self) -> None:
        names = [f"r{i}" for i in range(6)]
        for name in names:
            self.ws.btn_add_rule.click()
            self.flush()
            self.ws.detail.entry_name.setText(name)
            self.ws.detail.entry_name.editingFinished.emit()
            self.flush()
        events = [self.event(n) for n in names]
        events[0].conditions["S"] = True
        self.ws.tree.select(events)
        detail = self.ws.detail
        bulk = detail.bulk_section

        self.ws.tree.select(events[:5])
        self.assertEqual(bulk.bulk_cond_table.columnCount(), 6)  # 행렬
        self.assertTrue(bulk.lbl_bulk_cond_legend.isVisibleTo(detail))
        self.ws.tree.select(events)
        self.assertEqual(bulk.bulk_cond_table.columnCount(), 4)  # 요약
        self.assertFalse(bulk.lbl_bulk_cond_legend.isVisibleTo(detail))
        self.assertEqual(bulk.bulk_buttons[-1].text(), "Delete selected")
        self.assertEqual(self.bulk_table_text(), [["S", "1", "—", "5"]])
        bulk.bulk_cond_table.cellClicked.emit(0, 1)  # 요약 표는 바꾸지 않는다
        self.assertEqual([bool(e.conditions) for e in events], [True] + [False] * 5)
        self.assertEqual(bulk.combo_bulk_cond.currentText(), "S")

    def test_bulk_condition_combo_clears_when_its_name_disappears(self) -> None:
        a, loose = self.event("01 a"), self.event("loose")
        loose.conditions["gone"] = True
        self.ws.tree.select([a, loose])
        bulk = self.ws.detail.bulk_section
        bulk.combo_bulk_cond.setCurrentText("gone")

        bulk.btn_bulk_cond_remove.click()

        self.assertEqual(bulk.combo_bulk_cond.currentIndex(), -1)
        bulk.btn_bulk_cond_set.click()  # 이름이 없으면 아무것도 하지 않는다
        self.assertEqual((a.conditions, loose.conditions), ({"S": True}, {}))

    def test_derived_state_detail_explains_screenless_trigger(self) -> None:
        loose = self.event("loose")
        self.ws.model.set_condition(loose, "S", True)
        self.ws.model.set_event_kind(loose, False)
        self.ws.tree.select([loose])

        self.assertTrue(loose.is_derived_state())
        self.assertEqual(
            self.ws.detail.screen_section.lbl_screen.text(),
            "No screen — on when all conditions match",
        )
        self.assertTrue(self.ws.detail.lbl_issues.isHidden())

    def test_condition_menu_marks_cycles(self) -> None:
        self.ws.tree.select([self.event("S")])
        self.ws.detail._fill_condition_menu()

        actions = [a for a in self.ws.detail.cond_menu.actions() if not a.isSeparator()]
        texts = {a.text(): a.isEnabled() for a in actions}
        self.assertFalse(texts["01 a — circular: S → 01 a → S"])
        self.assertTrue(texts["loose"])


    def condition_table(self) -> list[tuple[str, str]]:
        table = self.ws.detail.cond_table
        return [
            (table.item(r, 0).text(), table.cellWidget(r, 1).text())
            for r in range(table.rowCount())
        ]

    def test_condition_table_sorts_by_header_and_toggles_by_badge(self) -> None:
        loose = self.event("loose")
        loose.conditions = {"S": False, "02 b": True, "01 a": True}
        self.ws.tree.select([loose])
        detail = self.ws.detail
        header = detail.cond_table.horizontalHeader()
        self.assertFalse(detail.cond_table.isHidden())
        self.assertEqual([n for n, _ in self.condition_table()], ["S", "01 a", "02 b"])

        detail._on_condition_header_clicked(0)  # name ascending
        self.assertEqual(
            self.condition_table(),
            [("01 a", "● on"), ("02 b", "● on"), ("S", "○ off")],
        )
        self.assertTrue(header.isSortIndicatorShown())
        detail._on_condition_header_clicked(1)  # state: on first
        self.assertEqual([n for n, _ in self.condition_table()], ["01 a", "02 b", "S"])
        detail._on_condition_header_clicked(1)  # state descending: off first
        self.assertEqual([n for n, _ in self.condition_table()], ["S", "01 a", "02 b"])
        detail._on_condition_header_clicked(1)  # back to list order
        self.assertEqual([n for n, _ in self.condition_table()], ["S", "01 a", "02 b"])
        self.assertFalse(header.isSortIndicatorShown())

        detail.cond_table.cellWidget(0, 1).click()  # S: off → on
        self.assertTrue(loose.conditions["S"])
        self.assertEqual(self.condition_table()[0], ("S", "● on"))
        # 편집하면 조건이 목록 표시 순서로 정렬되고 표도 그 순서를 보인다.
        self.assertEqual(list(loose.conditions), ["S", "01 a", "02 b"])
        self.assertEqual([n for n, _ in self.condition_table()], ["S", "01 a", "02 b"])

    def test_condition_table_hidden_without_conditions(self) -> None:
        self.ws.tree.select([self.event("loose")])

        self.assertTrue(self.ws.detail.cond_table.isHidden())
        self.assertFalse(self.ws.detail.lbl_no_cond.isHidden())


class TestRunningAndClosing(WorkspaceWindowCase):
    def test_running_shows_banner_and_locks_profile_name(self) -> None:
        self.host.run.is_running = True
        self.ws.set_running(True)

        self.assertFalse(self.ws.lbl_running.isHidden())
        self.assertFalse(self.ws.header.entry.isEnabled())
        self.ws.set_running(False)
        self.host.run.is_running = False
        self.ws.set_running(False)
        self.assertTrue(self.ws.lbl_running.isHidden())
        self.assertTrue(self.ws.header.entry.isEnabled())

    def test_stopping_follows_the_item_opened_while_running(self) -> None:
        self.host.run.is_running = True
        self.ws.set_running(True)
        self.ws.model.open_profile("Quick")
        self.host.follow_workspace_item.reset_mock()

        self.ws.set_running(True)
        self.host.follow_workspace_item.assert_not_called()
        self.host.run.is_running = False
        self.ws.set_running(False)
        self.host.follow_workspace_item.assert_called_once_with("profile", "Quick")
        self.ws.set_running(False)
        self.host.follow_workspace_item.assert_called_once()

    def test_stopping_without_opening_keeps_the_chosen_target(self) -> None:
        self.host.follow_workspace_item.reset_mock()
        self.host.run.is_running = True
        self.ws.set_running(True)
        self.host.run.is_running = False
        self.ws.set_running(False)

        self.host.follow_workspace_item.assert_not_called()

    def test_save_before_run_writes_the_pending_edit(self) -> None:
        self.ws.btn_add_rule.click()
        self.assertTrue(self.ws.model.save_pending)

        self.ws.save_before_run()

        self.assertFalse(self.ws.model.save_pending)
        self.assertIn("Action", [e.event_name for e in self.saved()])

    def test_save_before_run_commits_the_typed_event_name(self) -> None:
        self.ws.tree.select([self.event("loose")])
        self.ws.detail.entry_name.setText("typed")

        self.ws.save_before_run()

        self.assertIn("typed", [e.event_name for e in self.saved()])

    def test_quick_name_is_locked(self) -> None:
        self.ws.model.open_profile("Quick")

        self.assertFalse(self.ws.header.entry.isEnabled())

    def test_sidebar_delete_is_refused_while_running(self) -> None:
        self.host.run.is_running = True
        with patch("app.ui.workspace.QMessageBox") as box:
            self.ws._on_sidebar_action("profile", "delete", "P")

        box.warning.assert_called_once()
        box.question.assert_not_called()
        self.assertTrue(Path("profiles/P.json").exists())

    def test_escape_clears_search_first_then_closes(self) -> None:
        self.ws.show()
        self.ws.entry_search.setText("x")
        self.ws.entry_search.setFocus()
        with patch.object(self.ws.entry_search, "hasFocus", return_value=True):
            self.ws._on_escape()
        self.assertEqual(self.ws.entry_search.text(), "")
        self.assertTrue(self.ws.is_open())

        self.ws.model.set_event_use(self.event("S"), False)
        self.assertTrue(self.ws.model.save_pending)
        self.ws._on_escape()

        self.assertFalse(self.ws.is_open())
        self.assertIsNone(self.host.workspace)
        self.host.reload_targets.assert_called_with(None)
        self.assertFalse(self.saved()[0].use_event)  # flushed on close
        state = json.loads(Path("app_state.json").read_text(encoding="utf-8"))
        self.assertIn("workspace_pos", state)
        self.assertIn("workspace_size", state)

    def test_close_is_refused_when_save_fails(self) -> None:
        self.ws.model.profile.event_list.append(rule("loose"))
        with patch("app.ui.workspace.QMessageBox") as box:
            self.ws.close()

        box.warning.assert_called_once()
        self.assertTrue(self.ws.is_open())
        self.ws.model.profile.event_list.pop()

    def test_close_for_quit_closes_without_dialog_when_save_fails(self) -> None:
        self.ws.model.profile.event_list.append(rule("loose"))
        with patch("app.ui.workspace.QMessageBox") as box:
            self.ws.close_for_quit()

        box.warning.assert_not_called()
        self.assertFalse(self.ws.is_open())
        self.assertIsNone(self.host.workspace)


class TestRunSetsAndOptions(WorkspaceWindowCase):
    def test_run_set_members_are_saved_and_emptying_is_refused(self) -> None:
        upsert_run_set("Raid", ["P"], Path("run_sets.json"))
        self.ws.on_catalog_changed()
        self.ws.model.open_run_set("Raid")
        view = self.ws.run_set_view

        view.checks["Quick"].setChecked(True)
        view.checks["Quick"].setChecked(False)
        view.checks["P"].setChecked(False)  # emptying is refused and reverted

        self.assertTrue(view.checks["P"].isChecked())
        self.assertEqual(get_run_set("Raid", Path("run_sets.json")), ["P"])
        self.assertIn("at least one", view.lbl_error.text())

    def test_profile_rename_while_editing_set_keeps_new_name(self) -> None:
        save_profile(Path("profiles"), ProfileModel(name="B"), name="B")
        upsert_run_set("Raid", ["P", "B"], Path("run_sets.json"))
        self.ws.model.open_run_set("Raid")

        self.ws.model.rename_profile("B", "C")
        self.ws.run_set_view.checks["Quick"].setChecked(True)

        saved = get_run_set("Raid", Path("run_sets.json"))
        self.assertEqual(sorted(saved), ["C", "P", "Quick"])

    def test_quick_capture_goes_into_open_quick_and_survives_autosave(self) -> None:
        save_profile(Path("profiles"), ProfileModel(name="Quick", event_list=[rule("1")]))
        self.assertTrue(self.ws.model.open_profile("Quick"))
        self.host.quick_hud = None  # type: ignore[attr-defined]
        with patch("app.engine.capture_session.ScreenshotCapturer", FakeCapturer):
            open_quick_capture(self.host)
        hud = self.host.quick_hud  # type: ignore[attr-defined]
        self.addCleanup(hud.close)
        result = CaptureResult(
            position=(5, 6),
            capture_size=(5, 5),
            image=Image.new("RGB", (5, 5), (0, 0, 255)),
            pixel=(1, 1),
            color=(0, 0, 255),
        )

        name = hud.controller.append_quick(result)
        self.ws.model.add_rule()  # 그 뒤 작업 공간에서 편집한다.
        self.assertTrue(self.ws.model.flush())

        saved = load_profile(Path("profiles"), "Quick", migrate=False).event_list
        self.assertEqual(name, "2")
        self.assertIn("2", [e.event_name for e in saved])
        self.assertEqual(self.ws.model.undo_label, "add action")

    def test_run_set_rename_follows_in_main_window(self) -> None:
        upsert_run_set("Raid", ["P"], Path("run_sets.json"))
        self.ws.on_catalog_changed()
        self.ws.model.open_run_set("Raid")

        self.ws.run_set_view.entry_name.setText("Raid 2")
        self.ws.run_set_view._commit_name()

        self.host.follow_renamed_run_set.assert_called_with("Raid", "Raid 2")
        self.assertEqual(self.ws.sidebar.names("run_set"), ["Raid 2"])

    def test_runtime_toggle_capture_and_member_checkbox(self) -> None:
        box = self.ws.toggle_box
        box.chk_enabled.setChecked(True)
        self.assertTrue(self.ws.model.profile.runtime_toggle_enabled)
        self.assertIn("on", self.ws.btn_options.text())

        box.start_capture()
        self.assertTrue(box.capturing)
        box.handle_wheel(120)
        self.assertFalse(box.capturing)
        self.assertEqual(self.ws.model.profile.runtime_toggle_key, "W_UP")

        self.ws.tree.select([self.event("01 a")])
        self.assertFalse(self.ws.detail.chk_toggle.isHidden())
        self.ws.detail.chk_toggle.setChecked(True)
        self.flush()
        saved = load_profile(Path("profiles"), "P", migrate=False)
        self.assertTrue(saved.runtime_toggle_enabled)
        self.assertTrue(next(e for e in saved.event_list if e.event_name == "01 a").runtime_toggle_member)

    def test_state_lists_users_and_link_selects_them(self) -> None:
        self.ws.tree.select([self.event("S")])
        detail = self.ws.detail

        self.assertFalse(detail.usage_box.isHidden())
        # 목록 순서(그룹 안 (우선순위, 이름))대로 보인다.
        self.assertLess(detail.lbl_usages.text().index("01 a"), detail.lbl_usages.text().index("02 b"))

        # 고른 상태는 검색에 맞고 쓰는 동작은 가려져 있어도 링크로 연다.
        self.ws.entry_search.setText("S")
        self.assertEqual(self.ws.tree.selected_events(), [self.event("S")])
        self.assertFalse(self.ws.tree.index_of(self.event("02 b")).isValid())
        detail.lbl_usages.linkActivated.emit("1")

        self.assertEqual(self.ws.entry_search.text(), "")
        self.assertEqual(self.ws.tree.selected_events(), [self.event("02 b")])

    def test_gauge_always_shows_users_with_range(self) -> None:
        hp = self.ws.model.add_gauge(
            "HP",
            CaptureResult(
                position=(100, 50),
                capture_size=(5, 5),
                image=Image.new("RGB", (5, 5), (200, 0, 0)),
                pixel=(0, 0),
                color=(200, 0, 0),
            ),
        )
        self.ws.tree.select([hp])
        detail = self.ws.detail
        self.assertFalse(detail.usage_box.isHidden())
        self.assertFalse(detail.lbl_no_usage.isHidden())

        self.ws.model.add_gauge_condition(self.event("loose"), "HP")
        self.ws.tree.select([self.event("loose")])
        self.ws.tree.select([hp])

        self.assertTrue(detail.lbl_no_usage.isHidden())
        self.assertIn("loose (≤3)", detail.lbl_usages.text())

    def test_unused_state_says_none_and_unused_action_hides_section(self) -> None:
        self.ws.tree.select([self.event("02 b")])
        self.assertTrue(self.ws.detail.usage_box.isHidden())

        self.ws.model.remove_condition(self.event("02 b"), "S")
        self.ws.model.remove_condition(self.event("01 a"), "S")
        self.ws.tree.select([self.event("S")])
        self.assertFalse(self.ws.detail.usage_box.isHidden())
        self.assertTrue(self.ws.detail.lbl_usages.isHidden())
        self.assertFalse(self.ws.detail.lbl_no_usage.isHidden())

    def test_gauge_condition_table_shows_sorted_names_compactly(self) -> None:
        set_language("ko")
        g_hp = self.ws.model.add_gauge(
            "상태 - 내 체력",
            CaptureResult(
                position=(100, 50),
                capture_size=(5, 5),
                image=Image.new("RGB", (5, 5), (200, 0, 0)),
                pixel=(0, 0),
                color=(200, 0, 0),
            ),
        )
        g_mp = self.ws.model.add_gauge(
            "상태 - 내 마나",
            CaptureResult(
                position=(100, 50),
                capture_size=(5, 5),
                image=Image.new("RGB", (5, 5), (0, 0, 200)),
                pixel=(0, 0),
                color=(0, 0, 200),
            ),
        )
        g_enemy = self.ws.model.add_gauge(
            "상태 - 적 체력",
            CaptureResult(
                position=(100, 50),
                capture_size=(5, 5),
                image=Image.new("RGB", (5, 5), (200, 100, 0)),
                pixel=(0, 0),
                color=(200, 100, 0),
            ),
        )
        # 상태 목록 순서: 내 체력(0) → 내 마나(1) → 적 체력(2) (이름순이면 내 마나가 먼저)
        g_hp.priority, g_mp.priority, g_enemy.priority = 0, 1, 2
        self.event("S").priority = 3
        loose = self.event("loose")
        other = self.event("01 a")
        # 서로 다른 삽입 순서로 넣어도 모든 이벤트에서 상태 목록 순서로 통일된다.
        loose.gauge_conditions["상태 - 적 체력"] = GaugeCondition(min_cells=1, max_cells=3)
        loose.gauge_conditions["상태 - 내 마나"] = GaugeCondition(min_cells=2, max_cells=10)
        loose.gauge_conditions["상태 - 내 체력"] = GaugeCondition(min_cells=1, max_cells=5)
        other.gauge_conditions["상태 - 내 마나"] = GaugeCondition(min_cells=2, max_cells=10)
        other.gauge_conditions["상태 - 내 체력"] = GaugeCondition(min_cells=1, max_cells=5)
        other.gauge_conditions["상태 - 적 체력"] = GaugeCondition(min_cells=1, max_cells=3)

        self.ws.show()
        self.ws.tree.set_events(self.ws.model.profile.event_list, toggle_enabled=False)
        self.ws.tree.select([loose])
        self.app.processEvents()

        table = self.ws.detail.gauge_section.gauge_cond_table
        self.assertFalse(table.isHidden())
        names_loose = [
            table.item(r, 0).text() for r in range(table.rowCount()) if table.item(r, 0)
        ]
        self.assertEqual(names_loose, ["상태 - 내 체력", "상태 - 내 마나", "상태 - 적 체력"])
        self.assertGreaterEqual(
            table.columnWidth(0),
            table.fontMetrics().horizontalAdvance("상태 - 내 체력"),
        )
        drop = table.cellWidget(0, 2)
        assert isinstance(drop, QComboBox)
        self.assertEqual(
            [drop.itemText(i) for i in range(drop.count())],
            ["무관", "급감", "급감 아님"],
        )

        # 가운데 목록의 조건 요약 열도 같은 상태 목록 순서를 따른다.
        idx = self.ws.tree.index_of(loose)
        summary = self.ws.tree.store.itemFromIndex(idx.siblingAtColumn(2)).text()
        self.assertLess(summary.index("상태 - 내 체력"), summary.index("상태 - 내 마나"))

        # 상태 목록에서 게이지 순서를 바꾸면 상세 패널과 요약 열에 즉시 반영된다.
        self.assertTrue(self.ws.model.move_event(g_enemy, g_hp))
        self.app.processEvents()
        names_after_move = [
            table.item(r, 0).text() for r in range(table.rowCount()) if table.item(r, 0)
        ]
        self.assertEqual(
            names_after_move, ["상태 - 적 체력", "상태 - 내 체력", "상태 - 내 마나"]
        )
        idx_after = self.ws.tree.index_of(loose)
        summary_after = self.ws.tree.store.itemFromIndex(
            idx_after.siblingAtColumn(2)
        ).text()
        self.assertTrue(summary_after.startswith("상태 - 적 체력"))

        self.ws.tree.select([other])
        self.app.processEvents()
        names_other = [
            table.item(r, 0).text() for r in range(table.rowCount()) if table.item(r, 0)
        ]
        self.assertEqual(
            names_other, ["상태 - 적 체력", "상태 - 내 체력", "상태 - 내 마나"]
        )

        remove = table.cellWidget(0, 3)
        assert isinstance(remove, QToolButton)
        remove.click()
        self.assertNotIn("상태 - 적 체력", other.gauge_conditions)

    def test_workspace_splitter_widths_persist_and_survive_run_set(self) -> None:
        self.ws.show()
        self.app.processEvents()
        self.assertEqual(PANEL_WIDTH, 440)
        self.assertEqual(self.ws.detail.minimumWidth(), PANEL_MIN_WIDTH)
        self.assertGreaterEqual(self.ws.detail.width(), PANEL_WIDTH - 20)

        target_sidebar = 250
        target_detail = 480
        self.ws.splitter.setSizes([target_sidebar, self.ws.width() - target_sidebar])
        self.ws.content_splitter.setSizes(
            [self.ws.width() - target_sidebar - target_detail, target_detail]
        )
        self.app.processEvents()
        saved_sidebar = self.ws.splitter.sizes()[0]
        saved_detail = self.ws.content_splitter.sizes()[1]
        self.ws.close()

        state = StateUtils.load_main_app_state()
        self.assertEqual(state.get("workspace_splits"), f"{saved_sidebar}/{saved_detail}")

        open_workspace(self.host, kind="profile", name="P")
        reopened = self.host.workspace
        assert isinstance(reopened, WorkspaceWindow)
        self.ws = reopened
        self.ws.show()
        self.app.processEvents()
        self.assertAlmostEqual(self.ws.splitter.sizes()[0], saved_sidebar, delta=4)
        self.assertAlmostEqual(self.ws.content_splitter.sizes()[1], saved_detail, delta=4)

        # 실행 세트 모드(상세 패널 숨김)에서 닫아도 직전 상세 패널 폭이 0으로 덮이지 않는다.
        upsert_run_set("Raid", ["P"], Path("run_sets.json"))
        self.ws.on_catalog_changed()
        self.ws.model.open_run_set("Raid")
        self.app.processEvents()
        self.assertTrue(self.ws.detail.isHidden())
        self.ws.close()

        state_after_run_set = StateUtils.load_main_app_state()
        self.assertEqual(
            state_after_run_set.get("workspace_splits"),
            f"{saved_sidebar}/{saved_detail}",
        )

        open_workspace(self.host, kind="run_set", name="Raid")
        reopened = self.host.workspace
        assert isinstance(reopened, WorkspaceWindow)
        self.ws = reopened
        self.ws.show()
        self.app.processEvents()
        self.ws.model.open_item("profile", "P")
        self.app.processEvents()
        self.assertFalse(self.ws.detail.isHidden())
        self.assertAlmostEqual(self.ws.content_splitter.sizes()[1], saved_detail, delta=4)

    def test_clamp_workspace_splits_and_invalid_state_restore(self) -> None:
        sidebar, detail = clamp_workspace_splits(980, 50, 9999)
        self.assertEqual(sidebar, SIDEBAR_MIN_WIDTH)
        self.assertEqual(detail, 980 - SIDEBAR_MIN_WIDTH - CENTER_MIN_WIDTH)

        sidebar, detail = clamp_workspace_splits(980, 9999, 100)
        self.assertEqual(sidebar, 980 - CENTER_MIN_WIDTH - PANEL_MIN_WIDTH)
        self.assertEqual(detail, PANEL_MIN_WIDTH)

        self.ws.close()
        StateUtils.save_main_app_state(workspace_splits="bad")
        open_workspace(self.host, kind="profile", name="P")
        reopened = self.host.workspace
        assert isinstance(reopened, WorkspaceWindow)
        self.ws = reopened
        self.ws.show()
        self.app.processEvents()
        self.assertAlmostEqual(self.ws.splitter.sizes()[0], SIDEBAR_WIDTH, delta=4)
        self.assertAlmostEqual(self.ws.content_splitter.sizes()[1], PANEL_WIDTH, delta=4)

        self.ws.close()
        StateUtils.save_main_app_state(
            workspace_pos="100/100",
            workspace_size="980/600",
            workspace_splits="50/9999",
        )
        open_workspace(self.host, kind="profile", name="P")
        reopened = self.host.workspace
        assert isinstance(reopened, WorkspaceWindow)
        self.ws = reopened
        self.ws.show()
        self.app.processEvents()
        self.assertGreaterEqual(self.ws.splitter.sizes()[0], SIDEBAR_MIN_WIDTH)
        self.assertGreaterEqual(self.ws.content_splitter.sizes()[0], CENTER_MIN_WIDTH - 4)
        self.assertGreaterEqual(self.ws.content_splitter.sizes()[1], PANEL_MIN_WIDTH)

    def test_audit_ui_regressions(self) -> None:
        from app.engine.hexparty_probe import HexPartyProbeResult
        from app.ui import style

        # style.caption() 반복 호출해도 글꼴 크기가 계속 줄지 않는다.
        lbl = QLabel("hint", self.ws)
        style.caption(lbl)
        first_size = lbl.font().pointSizeF()
        for _ in range(5):
            style.caption(lbl)
        self.assertEqual(lbl.font().pointSizeF(), first_size)

        # WorkspaceWindow.retranslate()
        set_language("ko")
        self.ws.retranslate()
        self.assertEqual(self.ws.btn_add_rule.text(), "＋ 동작")
        set_language("en")
        self.ws.retranslate()
        self.assertEqual(self.ws.btn_add_rule.text(), "＋ Action")

        # 게이지 조건 스핀박스 값 변경 시 같은 스핀박스 위젯이 유지된다.
        self.ws.model.profile.event_list.append(
            EventModel(
                event_name="HP",
                execute_action=False,
                match_mode="gauge",
                latest_position=(10, 10),
                clicked_position=(0, 0),
                ref_pixel_value=(200, 0, 0),
                gauge_end_position=(100, 10),
                gauge_cells=10,
            )
        )
        loose = self.event("loose")
        loose.gauge_conditions["HP"] = GaugeCondition(max_cells=5)
        self.ws.tree.set_events(self.ws.model.profile.event_list, toggle_enabled=False)
        self.ws.tree.select([loose])
        table = self.ws.detail.gauge_section.gauge_cond_table
        lo_before, hi_before = table.cellWidget(0, 1).findChildren(QSpinBox)
        hi_before.setValue(4)
        lo_after, hi_after = table.cellWidget(0, 1).findChildren(QSpinBox)
        self.assertIs(lo_before, lo_after)
        self.assertIs(hi_before, hi_after)

        # HexParty 스핀박스 keyboardTracking=False 및 capture/outside 오류 메시지
        hp = EventModel(event_name="Hex", execute_action=False, match_mode="hexparty")
        self.ws.model.profile.event_list.append(hp)
        self.ws.tree.set_events(self.ws.model.profile.event_list, toggle_enabled=False)
        self.ws.tree.select([hp])
        hp_sec = self.ws.detail.hexparty_section
        for spin in (
            hp_sec.spin_hp_delay,
            hp_sec.spin_hp_cond_count,
            hp_sec.spin_hp_cond_min,
            hp_sec.spin_hp_cond_max,
            hp_sec.spin_hp_cond_delta_pct,
            hp_sec.spin_hp_act_min,
            hp_sec.spin_hp_act_max,
            hp_sec.spin_hp_act_delta_pct,
            hp_sec.spin_hp_act_window,
            hp_sec.spin_hp_act_tank_weight,
            hp_sec.spin_hp_act_unit_cd,
        ):
            self.assertFalse(spin.hasFocus())
            self.assertFalse(spin.keyboardTracking())
        hp_sec._show_hexparty_probe((hp, "probe"), HexPartyProbeResult(error="capture"))
        self.assertIn("screen recording", hp_sec.lbl_hp_probe.text())
        hp_sec._show_hexparty_probe((hp, "probe"), HexPartyProbeResult(error="outside"))
        self.assertIn("outside", hp_sec.lbl_hp_probe.text())

        # 다른 HexParty 이벤트로 전환하면 이전 probe 라벨이 비워진다.
        hp2 = EventModel(event_name="Hex2", execute_action=False, match_mode="hexparty")
        self.ws.model.profile.event_list.append(hp2)
        self.ws.tree.set_events(self.ws.model.profile.event_list, toggle_enabled=False)
        self.ws.tree.select([hp2])
        self.assertEqual(hp_sec.lbl_hp_probe.text(), "")

    def test_unified_conditions_menu_and_top_warning(self) -> None:
        from app.domain.glance_strip import GlanceStripCondition

        gs = self.ws.model.add_glance_strip()
        act = EventModel(event_name="Act", execute_action=True, key_to_enter="3")
        self.ws.model.profile.event_list.append(act)
        self.ws.tree.set_events(self.ws.model.profile.event_list, toggle_enabled=False)
        self.ws.tree.select([act])
        detail = self.ws.detail

        # 경고 배너가 조건 구역보다 위에 위치하고, 빈 상태에서는 None만 표시된다.
        box_layout = detail.editor.layout()
        assert box_layout is not None
        self.assertLess(box_layout.indexOf(detail.lbl_issues), box_layout.indexOf(detail.cond_box))
        self.assertFalse(detail.lbl_issues.isHidden())
        self.assertFalse(detail.lbl_no_cond.isHidden())
        self.assertTrue(detail.non_bool_cond_table.isHidden())
        self.assertTrue(detail.glance_strip_section.cond_box.isHidden())

        # 통합 ＋ 조건 추가 ▾ 메뉴에 4종 모두 포함된다.
        detail._fill_unified_condition_menu()
        labels = [a.text() for a in detail.add_cond_menu.actions() if not a.isSeparator()]
        self.assertEqual(len(labels), 4)
        self.assertTrue(any("Glance" in t for t in labels))
        self.assertTrue(any("HexParty" in t for t in labels))

        # Glance 스트립 편집기를 열어 조건을 추가하면 통합 표에 표시되고 폼이 자동 접힌다.
        detail.glance_strip_section.open_editor()
        self.assertFalse(detail.glance_strip_section.cond_box.isHidden())
        self.assertTrue(
            self.ws.model.add_glance_strip_condition(
                act,
                GlanceStripCondition(source=gs.event_name or "", field="moving", op="eq", value="moving"),
            )
        )
        detail.glance_strip_section.close_editor()
        detail.refresh()
        self.assertTrue(detail.lbl_issues.isHidden())
        self.assertTrue(detail.lbl_no_cond.isHidden())
        self.assertFalse(detail.non_bool_cond_table.isHidden())
        self.assertEqual(detail.non_bool_cond_table.rowCount(), 1)
        self.assertEqual(detail.non_bool_cond_table.item(0, 0).text(), "Glance")
        self.assertIn("Moving", detail.non_bool_cond_table.item(0, 1).text())
        self.assertIn("1", detail.lbl_cond_section.text())
        # 화면 없는 조건 전용 동작은 빈 썸네일을 접어 세로 높이를 아낀다.
        self.assertTrue(detail.screen_section.lbl_thumb.isHidden())
        # 통합 표에서 × 클릭 시 해당 조건이 삭제된다.
        detail.non_bool_cond_table.cellWidget(0, 2).click()
        self.assertEqual(act.glance_strip_conditions, [])
        self.assertTrue(detail.non_bool_cond_table.isHidden())
        self.assertFalse(detail.lbl_issues.isHidden())


if __name__ == "__main__":
    unittest.main(verbosity=2)

