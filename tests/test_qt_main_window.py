import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtWidgets import QMessageBox, QWidget
from tests.qt_support import qt_app

from app.domain.models import ProfileModel
from app.presenters.run_controller import RunController
from app.presenters.run_input import RunInputController
from app.storage.profile_storage import save_profile
from app.storage.run_sets_storage import (
    CURRENT_RUN_SET_ID,
    delete_run_set,
    rename_run_set,
    upsert_run_set,
)
from app.ui import main_window as main_window_module
from app.ui.main_window import RunWindow
from app.utils.i18n import set_language

class _RefusingWorkspace(QWidget):
    """저장에 실패한 작업 공간처럼 닫기를 거부한다(시그널 종료 때만 닫힌다)."""

    def __init__(self) -> None:
        super().__init__()
        self.quitting = False

    def close_for_quit(self) -> None:
        self.quitting = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.quitting:
            event.accept()
        else:
            event.ignore()


PROCS = [("Game", 4321, None), ("Editor", 77, None)]


class TestRunWindow(unittest.TestCase):
    def setUp(self) -> None:
        qt_app()
        set_language("en")
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        # cleanup이 tearDown 뒤에 돌아도 임시 폴더 안에서 끝나도록 복귀를 맨 뒤에 둔다.
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)
        save_profile(Path("profiles"), ProfileModel(name="Rot"))
        upsert_run_set("Raid", ["Rot"], Path("run_sets.json"))
        patches = [
            patch("app.ui.main_window.ProcessCollector.get", return_value=PROCS),
            patch("app.ui.main_window.SoundPlayer", MagicMock),
            patch.object(RunInputController, "setup_event_handlers"),
            patch.object(RunInputController, "unbind_events"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.window = RunWindow()

    def tearDown(self) -> None:
        self.window._closing = True
        # 예약된 화면 갱신을 창이 살아 있을 때 임시 작업 폴더 안에서 끝내고 창을
        # 지운다. 남겨 두면 다음 테스트 모듈이 이벤트를 처리할 때 실제 작업 폴더에
        # profiles/를 만든다.
        QCoreApplication.processEvents()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_processes_are_sorted_with_pid(self) -> None:
        items = [
            self.window.process_combo.itemText(i)
            for i in range(self.window.process_combo.count())
        ]
        self.assertEqual(items, ["Editor (77)", "Game (4321)"])

    def _refresh_with(self, procs: list) -> None:
        with patch("app.ui.main_window.ProcessCollector.get", return_value=procs):
            self.window.refresh_processes()

    def test_refresh_keeps_same_pid(self) -> None:
        self.window.process_combo.setCurrentText("Game (4321)")

        self._refresh_with([("Game", 4321, None), ("Game", 9, None)])

        self.assertEqual(self.window.process_combo.currentText(), "Game (4321)")

    def test_refresh_follows_restarted_app(self) -> None:
        self.window.process_combo.setCurrentText("Game (4321)")

        self._refresh_with([("Game", 5000, None), ("Editor", 77, None)])

        self.assertEqual(self.window.selection().process, "Game (5000)")

    def test_refresh_clears_missing_target_and_follows_when_it_returns(self) -> None:
        self.window.process_combo.setCurrentText("Game (4321)")

        self._refresh_with([("Editor", 77, None)])
        self.assertEqual(self.window.selection().process, "")

        self._refresh_with([("Game", 5000, None), ("Editor", 77, None)])
        self.assertEqual(self.window.selection().process, "Game (5000)")

    def test_refresh_does_not_guess_between_same_name_instances(self) -> None:
        self.window.process_combo.setCurrentText("Game (4321)")

        self._refresh_with([("Game", 1, None), ("Game", 2, None)])

        self.assertEqual(self.window.selection().process, "")

    def test_opening_process_list_refreshes_it(self) -> None:
        with (
            patch("app.ui.main_window.ProcessCollector.get", return_value=[("Game", 5000, None)]),
            patch("PySide6.QtWidgets.QComboBox.showPopup"),
        ):
            self.window.process_combo.showPopup()

        self.assertEqual(self.window.process_combo.itemText(0), "Game (5000)")

    def _window_with_saved_process(self, name: str) -> RunWindow:
        with patch(
            "app.ui.main_window.StateUtils.load_main_app_state",
            return_value={"process": name},
        ):
            window = RunWindow()
        self.addCleanup(window.deleteLater)
        self.addCleanup(setattr, window, "_closing", True)
        return window

    def _activate(self, window: RunWindow, procs: list) -> None:
        with (
            patch("app.ui.main_window.ProcessCollector.get", return_value=procs),
            patch.object(window, "isActiveWindow", return_value=True),
        ):
            window.changeEvent(QEvent(QEvent.Type.ActivationChange))

    def test_restore_keeps_saved_process_that_is_not_running(self) -> None:
        window = self._window_with_saved_process("Gone")

        self.assertEqual(window.selection().process, "")
        self.assertEqual(window.process_combo.placeholderText(), "Gone (not running)")
        self.assertFalse(window.run_button.isEnabled())

    def test_update_ui_composes_readiness_once(self) -> None:
        with patch.object(
            self.window.run, "readiness", wraps=self.window.run.readiness
        ) as readiness:
            self.window.update_ui()

        self.assertEqual(readiness.call_count, 1)

    def test_restore_does_not_pick_process_by_name_prefix(self) -> None:
        window = self._window_with_saved_process("Gam")

        self.assertEqual(window.selection().process, "")
        self.assertEqual(window.process_combo.placeholderText(), "Gam (not running)")

    def test_restore_selects_saved_process_that_is_running(self) -> None:
        window = self._window_with_saved_process("Game")

        self.assertEqual(window.selection().process, "Game (4321)")

    def test_activation_picks_saved_process_once_it_runs(self) -> None:
        window = self._window_with_saved_process("Gone")

        self._activate(window, PROCS)
        self.assertEqual(window.selection().process, "")

        self._activate(window, [*PROCS, ("Gone", 55, None)])
        self.assertEqual(window.selection().process, "Gone (55)")

    def test_activation_does_not_refresh_with_a_selected_process(self) -> None:
        self.window.process_combo.setCurrentText("Game (4321)")
        with patch("app.ui.main_window.ProcessCollector.get") as get:
            with patch.object(self.window, "isActiveWindow", return_value=True):
                self.window.changeEvent(QEvent(QEvent.Type.ActivationChange))

        get.assert_not_called()

    def test_profile_target_maps_to_profile_selection(self) -> None:
        self.assertTrue(self.window.set_target("profile", "Rot"))

        sel = self.window.selection()

        self.assertEqual(sel.profile, "Rot")
        self.assertEqual(sel.run_set, CURRENT_RUN_SET_ID)

    def test_run_set_target_maps_to_run_set_selection(self) -> None:
        self.assertTrue(self.window.set_target("run_set", "Raid"))

        sel = self.window.selection()

        self.assertEqual(sel.run_set, "Raid")
        self.assertEqual(self.window.run.run_profile_names(), ["Rot"])

    def test_targets_list_profiles_separator_then_sets(self) -> None:
        combo = self.window.target_combo
        data = [combo.itemData(i) for i in range(combo.count())]
        self.assertEqual(data[0], ("profile", "Quick"))
        self.assertIn(("profile", "Rot"), data)
        self.assertEqual(data[-1], ("run_set", "Raid"))
        self.assertIsNone(data[-2])  # separator

    def test_running_locks_selectors_but_not_workspace(self) -> None:
        self.window.run.is_running = True

        self.window.update_ui()

        self.assertFalse(self.window.process_combo.isEnabled())
        self.assertFalse(self.window.target_combo.isEnabled())
        self.assertFalse(self.window.modkey_combo.isEnabled())
        self.assertTrue(self.window.edit_button.isEnabled())
        self.assertFalse(self.window.modkey_edit_button.isEnabled())
        self.assertTrue(self.window.run_button.isEnabled())
        self.assertIn("Stop", self.window.run_button.text())

    def test_gauge_values_show_only_while_running(self) -> None:
        self.window.run.gauge_text = "HP 7/10 (70%)"
        self.window.on_gauge_values_changed()
        self.assertTrue(self.window.lbl_gauges.isHidden())

        self.window.run.is_running = True
        self.window.on_gauge_values_changed()
        self.assertFalse(self.window.lbl_gauges.isHidden())
        self.assertEqual(self.window.lbl_gauges.text(), "HP 7/10 (70%)")

        self.window.run.is_running = False
        self.window.update_ui()
        self.assertTrue(self.window.lbl_gauges.isHidden())

    def test_recent_inputs_appear_from_first_run_and_stay_after_stop(self) -> None:
        from app.presenters.run_support import RecentInput

        self.assertTrue(self.window.btn_recent.isHidden())

        self.window.run.is_running = True
        self.window.update_ui()
        self.assertFalse(self.window.btn_recent.isHidden())
        self.assertEqual(self.window.lbl_recent.text(), "None yet")

        self.window.run.recent_inputs = [RecentInput("Rot/A", "1", 0.0, 3)]
        self.window.on_recent_inputs_changed()
        self.assertTrue(self.window.lbl_recent.text().endswith("A (1) ×3"))

        self.window.run.is_running = False
        self.window.update_ui()
        self.assertFalse(self.window.lbl_recent.isHidden())

    def test_recent_inputs_fold_and_remember(self) -> None:
        from app.presenters.run_support import RecentInput
        from app.storage.app_state import StateUtils

        self.window.run.recent_inputs = [RecentInput("Rot/A", "1", 0.0)]
        self.window.btn_recent.setChecked(False)

        self.assertFalse(self.window.btn_recent.isHidden())
        self.assertTrue(self.window.lbl_recent.isHidden())
        self.assertIs(StateUtils.load_main_app_state().get("recent_inputs_open"), False)

    def test_recent_inputs_start_folded_when_saved_folded(self) -> None:
        from app.storage.app_state import StateUtils

        StateUtils.save_main_app_state(recent_inputs_open=False)
        window = RunWindow()
        self.addCleanup(window.deleteLater)
        window._closing = True

        self.assertFalse(window.btn_recent.isChecked())

    def test_blocked_status_shows_one_fix_button(self) -> None:
        self.window.run.readiness = MagicMock(  # type: ignore[method-assign]
            return_value={
                "can_start": False,
                "badge_text": "Select Process",
                "title": "t",
                "detail": "d",
                "tone": "warn",
                "action": "process",
            }
        )

        self.window.update_ui()

        self.assertFalse(self.window.btn_status_fix.isHidden())
        self.assertEqual(self.window.btn_status_fix.text(), "Refresh")
        self.assertFalse(self.window.run_button.isEnabled())

    def test_close_shuts_the_controller_down(self) -> None:
        with patch.object(self.window.run, "shutdown") as shutdown:
            self.window.close()

        shutdown.assert_called_once()

    def test_tools_menu_disables_idle_only_entries_while_running(self) -> None:
        self.window.run.is_running = True
        self.window.update_ui()

        states = {
            a.objectName(): a.isEnabled()
            for a in self.window.tools_menu.actions()
            if not a.isSeparator()
        }

        self.assertTrue(states["workspace"])
        self.assertFalse(states["settings"])
        self.assertFalse(states["quick"])
        self.assertFalse(states["practice"])

    def test_practice_screen_opens_once_and_becomes_target(self) -> None:
        proc = MagicMock(pid=9001)
        proc.poll.return_value = None
        with (
            patch.object(main_window_module.subprocess, "Popen", return_value=proc) as popen,
            patch.object(main_window_module.QTimer, "singleShot"),
        ):
            self.window.open_practice_screen()
            self.window.open_practice_screen()  # 이미 열려 있으면 다시 띄우지 않는다

        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][1:3], ["-m", "app.ui.practice_screen"])
        with patch(
            "app.ui.main_window.ProcessCollector.get",
            return_value=[*PROCS, ("Python", 9001, None)],
        ):
            self.window._select_practice_target()
        self.assertEqual(self.window.process_combo.currentText(), "Python (9001)")

    def test_practice_target_does_not_override_user_choice(self) -> None:
        proc = MagicMock(pid=9001)
        proc.poll.return_value = None
        with (
            patch.object(main_window_module.subprocess, "Popen", return_value=proc),
            patch.object(main_window_module.QTimer, "singleShot"),
        ):
            self.window.open_practice_screen()
        before = self.window.process_combo.currentText()
        other = "Game (4321)" if before != "Game (4321)" else "Editor (77)"
        self.window.process_combo.setCurrentText(other)  # 사용자가 그사이 다른 대상을 고름
        with patch(
            "app.ui.main_window.ProcessCollector.get",
            return_value=[*PROCS, ("Python", 9001, None)],
        ):
            self.window._select_practice_target()
        self.assertEqual(self.window.process_combo.currentText(), other)

    def test_practice_screen_that_exits_early_is_reported(self) -> None:
        proc = MagicMock(pid=9001)
        proc.poll.return_value = 1
        with (
            patch.object(main_window_module.subprocess, "Popen", return_value=proc),
            patch.object(main_window_module.QTimer, "singleShot"),
        ):
            self.window.open_practice_screen()
        self.window._select_practice_target()
        self.assertIn("closed right away", self.window.lbl_run_status.text())


    def _write_logs(self) -> tuple[Path, Path]:
        log_dir = Path("logs")
        log_dir.mkdir()
        old = log_dir / "old.log"
        old.write_text("data", encoding="utf-8")
        keep = log_dir / "keysym.log"
        keep.write_text("keep", encoding="utf-8")
        return old, keep

    def test_clear_local_logs_cancel_keeps_files(self) -> None:
        old, keep = self._write_logs()
        with patch(
            "app.ui.main_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ):
            self.window.clear_local_logs()

        self.assertTrue(old.exists())
        self.assertTrue(keep.exists())

    def test_clear_local_logs_ok_keeps_keysym_log(self) -> None:
        old, keep = self._write_logs()
        with patch(
            "app.ui.main_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Ok,
        ):
            self.window.clear_local_logs()

        self.assertFalse(old.exists())
        self.assertTrue(keep.exists())
        self.assertIn("1", self.window.lbl_run_status.text())


    def test_run_set_selection_keeps_last_profile(self) -> None:
        self.window.set_target("profile", "Rot")
        self.window.set_target("run_set", "Raid")

        sel = self.window.selection()

        self.assertEqual((sel.profile, sel.run_set), ("Rot", "Raid"))

    def test_offscreen_main_pos_is_centered(self) -> None:
        with patch(
            "app.ui.main_window.StateUtils.load_main_app_state",
            return_value={"main_pos": "-9000/-9000"},
        ):
            window = RunWindow()
        self.addCleanup(window.deleteLater)
        window._closing = True

        area = QGuiApplication.primaryScreen().availableGeometry()
        self.assertTrue(area.contains(window.frameGeometry().center()))

    def test_close_is_cancelled_when_workspace_refuses(self) -> None:
        workspace = _RefusingWorkspace()
        self.addCleanup(workspace.deleteLater)
        self.window.workspace = workspace
        with patch.object(RunController, "shutdown") as shutdown:
            closed = self.window.close()

        self.assertFalse(closed)
        self.assertFalse(self.window._closing)
        shutdown.assert_not_called()

    def test_signal_quit_closes_even_when_workspace_refuses(self) -> None:
        workspace = _RefusingWorkspace()
        self.addCleanup(workspace.deleteLater)
        self.window.workspace = workspace
        with patch.object(RunController, "shutdown") as shutdown:
            self.window.quit_from_signal()

        self.assertTrue(workspace.quitting)
        self.assertTrue(self.window._closing)
        shutdown.assert_called_once()


    def test_renamed_run_set_stays_selected(self) -> None:
        self.window.set_target("run_set", "Raid")
        rename_run_set("Raid", "Boss", Path("run_sets.json"))

        self.window.follow_renamed_run_set("Raid", "Boss")

        self.assertEqual(self.window.target(), ("run_set", "Boss"))

    def test_deleted_run_set_falls_back_to_last_profile(self) -> None:
        self.window.set_target("profile", "Rot")
        self.window.set_target("run_set", "Raid")
        delete_run_set("Raid", Path("run_sets.json"))

        self.window.reload_targets()

        self.assertEqual(self.window.target(), ("profile", "Rot"))

    def test_workspace_item_becomes_target_only_when_idle(self) -> None:
        self.window.set_target("profile", "Rot")

        self.window.follow_workspace_item("run_set", "Raid")
        self.assertEqual(self.window.target(), ("run_set", "Raid"))

        self.window.run.is_running = True
        self.window.follow_workspace_item("profile", "Rot")
        self.assertEqual(self.window.target(), ("run_set", "Raid"))

    def test_workspace_item_missing_from_combo_is_loaded(self) -> None:
        save_profile(Path("profiles"), ProfileModel(name="New"))

        self.window.follow_workspace_item("profile", "New")

        self.assertEqual(self.window.target(), ("profile", "New"))

    def test_before_start_saves_pending_workspace_edits(self) -> None:
        workspace = MagicMock()
        self.window.workspace = workspace

        self.window.before_start()

        workspace.save_before_run.assert_called_once_with()
        self.window.workspace = None

    def test_renamed_profile_follows_new_name(self) -> None:
        self.window.set_target("profile", "Rot")
        Path("profiles/Rot.json").rename(Path("profiles/Rot2.json"))

        self.window.reload_targets("Rot2")

        self.assertEqual(self.window.target(), ("profile", "Rot2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
