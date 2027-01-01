import json
import os
import shutil
import tempfile
import unittest
import weakref
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.domain.models import EventModel, ProfileModel
from app.domain.runtime_toggle import (
    MOUSE_BUTTON_3_TRIGGER,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
    normalize_runtime_toggle_listener_key,
)
from app.platform.keys import KeyUtils
from app.presenters.run_controller import RunController
from app.presenters.run_input import RunInputController
from app.presenters.run_support import (
    RunSelection,
    match_process_index,
    process_index_for_pid,
    migrate_legacy_run_profiles,
    runnable_events,
)
from app.storage.profile_storage import save_profile
from app.storage.run_sets_storage import load_run_sets, upsert_run_set


class FakeVar:
    def __init__(self, value=None):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


def _make_app_stub(run_profiles=None) -> RunController:
    """Controller with a fake host. Selection lives on FakeVars set on the stub."""
    host = MagicMock()
    host.window_position.return_value = None
    host.is_alive.return_value = True
    router = MagicMock()

    def _router_add(listener, started=False):
        if not started:
            listener.start()
        return listener

    router.add.side_effect = _router_add
    # 저장소 루트의 실제 사용자 파일을 건드리지 않도록 저장 경로를 임시 폴더에 둔다.
    root = Path(tempfile.mkdtemp(prefix="run-controller-test-"))
    app = RunController(
        host,
        router=router,
        sound_player=MagicMock(),
        profiles_dir=root / "profiles",
        modkey_sets_path=root / "modkey_sets.json",
        run_sets_path=root / "run_sets.json",
    )
    # stub이 사라질 때 임시 폴더도 지운다.
    weakref.finalize(app, shutil.rmtree, root, True)
    app.selected_process = FakeVar("")
    app.selected_profile = FakeVar("")
    app.selected_modkey_set = FakeVar("Default")
    app.selected_run_set = FakeVar("__current__")
    host.selection.side_effect = lambda: RunSelection(
        process=app.selected_process.get(),
        profile=app.selected_profile.get(),
        run_set=app.selected_run_set.get(),
        modkey_set=app.selected_modkey_set.get(),
    )
    if run_profiles:
        app.run_profile_names = MagicMock(return_value=list(run_profiles))
    app.terminate_event = MagicMock()
    app.save_state = MagicMock()
    app.target_process_is_active = MagicMock(return_value=True)
    app.toggle_start_stop = MagicMock()
    app.toggle_runtime_event_group = MagicMock()
    app.input.setup_event_handlers = MagicMock()
    app.settings = type(
        "SettingsStub",
        (),
        {
            "toggle_start_stop_mac": False,
            "mac_start_stop_trigger": "ALT+SHIFT",
            "use_alt_shift_hotkey": False,
            "start_stop_key": "DISABLED",
            "runtime_toggle_sound_enabled": True,
        },
    )()
    return app


class TestRunnableEvents(unittest.TestCase):
    def test_wait_action_runs_without_key_but_keyless_action_does_not(self):
        events = [
            EventModel(event_name="Wait", key_to_enter=None, wait_action=True),
            EventModel(event_name="NoKey", key_to_enter=None),
            EventModel(event_name="State", execute_action=False),
        ]

        names = [e.event_name for e in runnable_events(events)]

        self.assertEqual(names, ["Wait", "State"])


PROCESS_ITEMS = ["Editor (77)", "Game (5000)", "Tool (1)", "Tool (2)"]


class TestMatchProcessIndex(unittest.TestCase):

    def test_same_pid_is_kept(self):
        self.assertEqual(match_process_index("Game (5000)", PROCESS_ITEMS), 1)

    def test_restarted_app_follows_new_pid_by_name(self):
        self.assertEqual(match_process_index("Game (4321)", PROCESS_ITEMS), 1)

    def test_same_pid_wins_over_other_instances(self):
        self.assertEqual(match_process_index("Tool (2)", PROCESS_ITEMS), 3)

    def test_ambiguous_or_missing_name_is_not_guessed(self):
        self.assertIsNone(match_process_index("Tool (9)", PROCESS_ITEMS))
        self.assertIsNone(match_process_index("Gone (3)", PROCESS_ITEMS))

    def test_index_for_pid_matches_pid_only(self):
        self.assertEqual(process_index_for_pid(PROCESS_ITEMS, 2), 3)
        self.assertIsNone(process_index_for_pid(PROCESS_ITEMS, 9))

    def test_saved_name_without_pid_matches_unique_name(self):
        self.assertEqual(match_process_index("Game", PROCESS_ITEMS), 1)
        self.assertIsNone(match_process_index("Tool", PROCESS_ITEMS))


class TestStartSimulation(unittest.TestCase):
    def test_start_simulation_requires_valid_process_and_profile(self):
        app = _make_app_stub()
        app.selected_process.set("")
        app.selected_profile.set("Quick")

        self.assertFalse(RunController.start_simulation(app))

    @patch("app.presenters.run_controller.get_modkey_set")
    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_filters_events_and_starts_processor(
        self, mock_load_profile, mock_processor_cls, mock_get_modkey_set
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        app.selected_modkey_set.set("Combat")
        mock_get_modkey_set.return_value = {
            "alt": {"enabled": True, "pass": True, "value": "Pass"}
        }

        profile = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(event_name="Action", use_event=True, key_to_enter="A"),
                EventModel(
                    event_name="ConditionOnly",
                    use_event=True,
                    key_to_enter=None,
                    execute_action=False,
                ),
                EventModel(
                    event_name="Invalid",
                    use_event=True,
                    key_to_enter=None,
                    execute_action=True,
                ),
                EventModel(event_name="Disabled", use_event=False, key_to_enter="B"),
            ],
        )
        mock_load_profile.return_value = profile
        mock_processor = MagicMock()
        mock_processor_cls.return_value = mock_processor

        result = RunController.start_simulation(app)

        self.assertTrue(result)
        app.terminate_event.clear.assert_called_once()
        app.save_state.assert_called_once()
        app.sound_player.play_start_sound.assert_called_once()
        mock_processor.start.assert_called_once()
        mock_get_modkey_set.assert_called_once_with("Combat", app.modkey_sets_path)
        self.assertEqual(app.input.run_pid, 1234)
        self.assertEqual(
            mock_processor_cls.call_args.args[3], mock_get_modkey_set.return_value
        )

        passed_events = mock_processor_cls.call_args.args[2]
        self.assertEqual(
            [e.event_name for e in passed_events],
            ["Quick/Action", "Quick/ConditionOnly"],
        )

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_returns_false_when_processor_has_no_event_data(
        self, mock_load_profile, mock_processor_cls
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        profile = ProfileModel(
            name="Quick",
            event_list=[EventModel(event_name="MissingCapture", key_to_enter="A")],
        )
        mock_load_profile.return_value = profile
        mock_processor = MagicMock()
        mock_processor.event_data_list = []
        mock_processor_cls.return_value = mock_processor

        result = RunController.start_simulation(app)

        self.assertFalse(result)
        mock_processor.start.assert_not_called()
        app.sound_player.play_start_sound.assert_not_called()

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_configures_runtime_toggle_session(
        self, mock_load_profile, mock_processor_cls
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")

        profile = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(
                    event_name="Base",
                    use_event=True,
                    key_to_enter="A",
                ),
                EventModel(
                    event_name="Extra",
                    use_event=True,
                    key_to_enter="B",
                    runtime_toggle_member=True,
                ),
            ],
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
        )
        mock_load_profile.return_value = profile
        mock_processor_cls.return_value = MagicMock()

        result = RunController.start_simulation(app)

        self.assertTrue(result)
        self.assertTrue(app.runtime_toggle_enabled)
        self.assertEqual(app.runtime_toggle_key, "F6")
        self.assertEqual(app.runtime_toggle_member_count, 1)

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_returns_false_when_runtime_toggle_conflicts_with_event_key(
        self, mock_load_profile, mock_processor_cls
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")

        profile = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(event_name="Base", use_event=True, key_to_enter="F6"),
                EventModel(
                    event_name="Extra",
                    use_event=True,
                    key_to_enter="B",
                    runtime_toggle_member=True,
                ),
            ],
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
        )
        mock_load_profile.return_value = profile

        result = RunController.start_simulation(app)

        self.assertFalse(result)
        mock_processor_cls.assert_not_called()

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_readiness.PermissionUtils.missing_macos_permissions", return_value=[])
    @patch("app.presenters.run_controller.load_profile")
    def test_readiness_and_start_both_block_runtime_toggle_member_missing_key(
        self, mock_load_profile, _mock_permissions, mock_processor_cls
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")

        profile = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(event_name="Base", use_event=True, key_to_enter="A"),
                EventModel(
                    event_name="Extra",
                    use_event=True,
                    key_to_enter=None,
                    execute_action=True,
                    runtime_toggle_member=True,
                ),
            ],
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
        )
        mock_load_profile.return_value = profile

        snapshot = RunController.readiness(app)
        result = RunController.start_simulation(app)

        self.assertFalse(snapshot["can_start"])
        self.assertEqual(snapshot["badge_text"], "Hotkey Conflict")
        self.assertIn("missing an input key", snapshot["detail"])
        self.assertFalse(result)
        mock_processor_cls.assert_not_called()

    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_keeps_active_mac_polling_thread(
        self, mock_load_profile, mock_processor_cls, _mock_system
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        app.input.ctrl_check_active = True
        app.settings.toggle_start_stop_mac = True
        profile = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(event_name="Base", use_event=True, key_to_enter="A")
            ],
        )
        mock_load_profile.return_value = profile
        mock_processor_cls.return_value = MagicMock()

        result = RunController.start_simulation(app)

        self.assertTrue(result)
        app.input.setup_event_handlers.assert_not_called()

    @patch("app.presenters.run_controller.load_profile", side_effect=RuntimeError("boom"))
    def test_start_simulation_returns_false_on_profile_load_error(
        self, _mock_load_profile
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")

        self.assertFalse(RunController.start_simulation(app))



    @patch("app.presenters.run_controller.get_modkey_set")
    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_merges_multiple_run_profiles(
        self, mock_load_profile, mock_processor_cls, mock_get_modkey_set
    ):
        app = _make_app_stub(run_profiles=["Rot", "Util"])
        app.selected_process.set("Dummy Process (1234)")
        mock_get_modkey_set.return_value = {
            "alt": {"enabled": True, "pass": True, "value": "Pass"}
        }

        def _load(_dir, name, migrate=False):
            return ProfileModel(
                name=name,
                event_list=[
                    EventModel(event_name="Skill", use_event=True, key_to_enter="1"),
                ],
            )

        mock_load_profile.side_effect = _load
        mock_processor_cls.return_value = MagicMock()

        result = RunController.start_simulation(app)

        self.assertTrue(result)
        self.assertEqual(mock_load_profile.call_count, 2)
        passed = mock_processor_cls.call_args.args[2]
        self.assertEqual(
            [e.event_name for e in passed], ["Rot/Skill", "Util/Skill"]
        )




class TestToggleAndStopSimulation(unittest.TestCase):
    def test_toggle_start_stop_starts_when_not_running(self):
        app = _make_app_stub()
        app.start_simulation = MagicMock(return_value=True)
        app.stop_simulation = MagicMock()
        app.is_running = False

        RunController.toggle_start_stop(app)

        self.assertTrue(app.is_running)
        app.host.on_run_state_changed.assert_called_once()
        app.stop_simulation.assert_not_called()

    def test_toggle_start_stop_refreshes_ui_if_start_fails(self):
        app = _make_app_stub()
        app.start_simulation = MagicMock(return_value=False)
        app.stop_simulation = MagicMock()
        app.is_running = False

        RunController.toggle_start_stop(app)

        self.assertFalse(app.is_running)
        app.host.on_run_state_changed.assert_called_once()
        app.stop_simulation.assert_not_called()

    def test_toggle_start_stop_stops_when_running(self):
        app = _make_app_stub()
        app.start_simulation = MagicMock(return_value=True)
        app.stop_simulation = MagicMock()
        app.is_running = True

        RunController.toggle_start_stop(app)

        self.assertFalse(app.is_running)
        app.stop_simulation.assert_called_once()

    def test_toggle_start_stop_queues_reentrant_requests(self):
        app = _make_app_stub()
        app.toggle_transition_in_progress = True
        app.start_simulation = MagicMock()
        app.stop_simulation = MagicMock()

        RunController.toggle_start_stop(app)

        app.start_simulation.assert_not_called()
        app.stop_simulation.assert_not_called()
        self.assertTrue(app._pending_start_stop_toggle)

    def test_toggle_start_stop_runs_pending_after_transition(self):
        app = _make_app_stub()
        app.is_running = False
        app.start_simulation = MagicMock(return_value=True)
        app.stop_simulation = MagicMock()
        app._pending_start_stop_toggle = True

        RunController.toggle_start_stop(app)

        self.assertTrue(app.is_running)
        self.assertFalse(app._pending_start_stop_toggle)
        app.host.defer.assert_called_once_with(app.toggle_start_stop)

    def test_stop_simulation_stops_processor_and_updates_ui(self):
        app = _make_app_stub()
        processor = MagicMock()
        app.keystroke_processor = processor
        app.host.is_alive.return_value = True

        RunController.stop_simulation(app)

        processor.stop.assert_called_once()
        app.terminate_event.set.assert_called_once()
        app.sound_player.play_stop_sound.assert_called_once()
        app.host.on_run_state_changed.assert_called_once()
        self.assertIsNone(app.keystroke_processor)

    def test_stop_simulation_skips_ui_update_when_app_is_destroyed(self):
        app = _make_app_stub()
        app.keystroke_processor = MagicMock()
        app.host.is_alive.return_value = False

        RunController.stop_simulation(app)

        app.sound_player.play_stop_sound.assert_not_called()
        app.host.on_run_state_changed.assert_not_called()

    def test_toggle_runtime_event_group_updates_processor_and_sound(self):
        app = _make_app_stub()
        app.is_running = True
        app.keystroke_processor = MagicMock()
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = "F6"

        self.assertTrue(RunController.toggle_runtime_event_group(app))
        app.keystroke_processor.set_runtime_toggle_active.assert_called_once_with(True)
        app.sound_player.play_runtime_toggle_on_sound.assert_called_once()
        self.assertTrue(app.runtime_toggle_active)

        self.assertTrue(RunController.toggle_runtime_event_group(app))
        self.assertEqual(
            app.keystroke_processor.set_runtime_toggle_active.call_count, 2
        )
        app.keystroke_processor.set_runtime_toggle_active.assert_called_with(False)
        app.sound_player.play_runtime_toggle_off_sound.assert_called_once()
        self.assertFalse(app.runtime_toggle_active)

    def test_toggle_runtime_event_group_skips_sound_when_disabled(self):
        app = _make_app_stub()
        app.is_running = True
        app.keystroke_processor = MagicMock()
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = "F6"
        app.settings.runtime_toggle_sound_enabled = False

        self.assertTrue(RunController.toggle_runtime_event_group(app))
        app.keystroke_processor.set_runtime_toggle_active.assert_called_once_with(True)
        app.sound_player.play_runtime_toggle_on_sound.assert_not_called()
        self.assertTrue(app.runtime_toggle_active)

    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_stop_simulation_keeps_mac_polling_thread_when_option_shift_enabled(
        self, _mock_system
    ):
        app = _make_app_stub()
        app.keystroke_processor = MagicMock()
        app.input.ctrl_check_active = True
        app.settings.toggle_start_stop_mac = True

        RunController.stop_simulation(app)

        app.input.setup_event_handlers.assert_not_called()

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    @patch("app.presenters.run_input.MacKeyPollListener")
    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_input.mouse_listener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_mac_start_leaves_mouse_runtime_toggle_to_tap(
        self, _mock_system, mock_mouse_listener, mock_mac_tap, _mock_poll, mock_load, mock_proc
    ):
        """macOS 휠·마우스 버튼 단축키 묶음은 pynput이 아니라 이미 걸린 tap이 받는다."""
        app = _make_app_stub()
        app.settings.toggle_start_stop_mac = True
        mock_mac_tap.return_value.is_active = True
        mock_proc.return_value = MagicMock()
        # 앱을 켤 때 시작/중지 tap이 걸려 ctrl_check_active가 켜진다.
        RunInputController.setup_event_handlers(app.input)
        self.assertTrue(app.input.ctrl_check_active)
        self.assertEqual(mock_mouse_listener.call_count, 0)

        app.selected_process.set("Game (1234)")
        app.selected_profile.set("P")
        mock_load.return_value = ProfileModel(
            name="P",
            event_list=[
                EventModel(event_name="Base", use_event=True, key_to_enter="A"),
                EventModel(
                    event_name="Extra",
                    use_event=True,
                    key_to_enter="B",
                    runtime_toggle_member=True,
                ),
            ],
            runtime_toggle_enabled=True,
            runtime_toggle_key=WHEEL_UP_TRIGGER,
        )

        self.assertTrue(RunController.start_simulation(app))
        RunController.stop_simulation(app)

        mock_mouse_listener.assert_not_called()
        mock_mac_tap.assert_called_once()




class TestReadiness(unittest.TestCase):
    @patch("app.presenters.run_controller.load_profile")
    def test_readiness_snapshot_reports_runtime_toggle_conflict(
        self, mock_load_profile
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        profile = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(event_name="SameKey", use_event=True, key_to_enter="F6"),
                EventModel(
                    event_name="Extra",
                    use_event=True,
                    key_to_enter="A",
                    runtime_toggle_member=True,
                ),
            ],
            runtime_toggle_enabled=True,
            runtime_toggle_key="F6",
        )
        mock_load_profile.return_value = profile

        snapshot = RunController.readiness(app)

        self.assertFalse(snapshot["can_start"])
        self.assertEqual(snapshot["badge_text"], "Hotkey Conflict")
        self.assertIn("conflicts with event input key", snapshot["detail"])

    @patch("app.presenters.run_readiness.PermissionUtils.missing_macos_permissions", return_value=[])
    @patch("app.presenters.run_controller.load_profile")
    def test_readiness_snapshot_blocks_missing_capture_data(
        self, mock_load_profile, _mock_permissions
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[EventModel(event_name="MissingCapture", key_to_enter="A")],
        )

        snapshot = RunController.readiness(app)

        self.assertFalse(snapshot["can_start"])
        self.assertEqual(snapshot["badge_text"], "Check Events")
        self.assertIn("captured coordinates", snapshot["title"])

    @patch("app.presenters.run_readiness.PermissionUtils.missing_macos_permissions", return_value=[])
    @patch("app.presenters.run_controller.load_profile")
    def test_readiness_snapshot_blocks_region_without_reference_image(
        self, mock_load_profile, _mock_permissions
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(
                    event_name="MissingReference",
                    key_to_enter="A",
                    latest_position=(10, 10),
                    clicked_position=(10, 10),
                    match_mode="region",
                    region_size=(20, 20),
                    held_screenshot=None,
                )
            ],
        )

        snapshot = RunController.readiness(app)

        self.assertFalse(snapshot["can_start"])
        self.assertEqual(snapshot["badge_text"], "Check Events")
        self.assertIn("reference data", snapshot["title"])

    @patch("app.presenters.run_readiness.PermissionUtils.missing_macos_permissions", return_value=[])
    @patch("app.presenters.run_controller.load_profile")
    def test_readiness_snapshot_allows_screenless_input_with_conditions(
        self, mock_load_profile, _mock_permissions
    ):
        app = _make_app_stub()
        app.selected_process.set("Dummy Process (1234)")
        app.selected_profile.set("Quick")
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[
                EventModel(
                    event_name="Gate",
                    execute_action=False,
                    latest_position=(10, 10),
                    clicked_position=(1, 1),
                    ref_pixel_value=(1, 2, 3),
                ),
                EventModel(
                    event_name="Fire",
                    key_to_enter="A",
                    conditions={"Gate": True},
                ),
            ],
        )

        snapshot = RunController.readiness(app)

        self.assertTrue(snapshot["can_start"])
        self.assertEqual(snapshot["badge_text"], "Ready")

    @patch("app.presenters.run_readiness.PermissionUtils.missing_macos_permissions", return_value=["screen"])
    def test_readiness_snapshot_does_not_modify_profile_file_on_permission_error(
        self, _mock_permissions
    ):
        app = _make_app_stub()

        with tempfile.TemporaryDirectory() as td:
            prof_dir = Path(td)
            app.profiles_dir = prof_dir
            app.selected_process.set("Dummy Process (1234)")
            app.selected_profile.set("Quick")
            payload = {
                "schema_version": 1,
                "profile": {
                    "name": "Quick",
                    "favorite": False,
                    "modification_keys": None,
                },
                "events": [
                    {"event_name": "  ", "key_to_enter": "X"},
                ],
            }
            path = prof_dir / "Quick.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            before = path.read_text(encoding="utf-8")

            snapshot = RunController.readiness(app)

            self.assertEqual(snapshot["badge_text"], "Permissions")
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_status_detail_appends_selection_once(self):
        app = _make_app_stub()
        app.selected_profile = FakeVar("Dungeon")
        app.selected_modkey_set = FakeVar("Combat")

        first = RunController.status_detail_with_selection(
            app, "Pick a process."
        )
        self.assertIn("Dungeon", first)
        self.assertIn("Combat", first)
        self.assertIn("Modifier keys", first)
        self.assertIn("Run Dungeon", first)

        second = RunController.status_detail_with_selection(app, first)
        self.assertEqual(second, first)

    def test_status_detail_skips_when_no_selection(self):
        app = _make_app_stub()
        app.selected_profile = FakeVar("")
        app.selected_modkey_set = FakeVar("")
        detail = RunController.status_detail_with_selection(
            app, "Nothing selected."
        )
        self.assertEqual(detail, "Nothing selected.")

    def test_start_simulation_closes_open_quick_hud(self):
        app = _make_app_stub()
        RunController.start_simulation(app)

        app.host.before_start.assert_called_once()

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_simulation_uses_refreshed_process_pid(
        self, mock_load_profile, mock_processor_cls
    ):
        app = _make_app_stub()
        app.selected_process.set("Game (4321)")
        app.selected_profile.set("Quick")
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[EventModel(event_name="A", use_event=True, key_to_enter="A")],
        )
        app.host.refresh_processes.side_effect = lambda: app.selected_process.set(
            "Game (5000)"
        )

        self.assertTrue(RunController.start_simulation(app))

        self.assertEqual(mock_processor_cls.call_args.args[1], "Game (5000)")
        self.assertEqual(app.input.run_pid, 5000)

    def test_start_simulation_stops_when_refresh_clears_process(self):
        app = _make_app_stub(run_profiles=["Quick"])
        app.selected_process.set("Game (4321)")
        app.host.refresh_processes.side_effect = lambda: app.selected_process.set("")

        self.assertFalse(RunController.start_simulation(app))


class TestEventHandlerSetup(unittest.TestCase):
    @patch("app.presenters.run_input.MacKeyPollListener")
    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    @patch("app.presenters.run_input.keyboard_listener")
    def test_setup_event_handlers_uses_mac_tap_without_keyboard_listener(
        self, mock_keyboard_listener, _mock_system, mock_mac_tap, mock_mac_poll
    ):
        app = _make_app_stub()
        app.runtime_toggle_enabled = True
        app.settings.toggle_start_stop_mac = True
        app.settings.start_stop_key = "`"
        app.input.start_stop_mouse_listener = None
        tap = MagicMock()
        tap.is_active = True
        mock_mac_tap.return_value = tap

        RunInputController.setup_event_handlers(app.input)

        self.assertTrue(app.input.ctrl_check_active)
        mock_mac_tap.assert_called_once()
        tap.start.assert_called_once()
        app.router.add.assert_called()
        app.router.begin_responsiveness.assert_called_once()
        mock_mac_poll.assert_not_called()
        mock_keyboard_listener.assert_not_called()

    @patch("app.presenters.run_input.MacKeyPollListener")
    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_setup_event_handlers_falls_back_to_poll_when_tap_inactive(
        self, _mock_system, mock_mac_tap, mock_mac_poll
    ):
        app = _make_app_stub()
        app.settings.toggle_start_stop_mac = True
        tap = MagicMock()
        tap.is_active = False
        mock_mac_tap.return_value = tap
        mock_mac_poll.return_value = MagicMock()

        RunInputController.setup_event_handlers(app.input)

        self.assertTrue(app.input.ctrl_check_active)
        tap.start.assert_called_once()
        tap.stop.assert_called_once()
        mock_mac_poll.assert_called_once()

    @patch("app.presenters.run_input.mouse_listener")
    @patch("app.presenters.run_controller.platform.system", return_value="Windows")
    def test_setup_event_handlers_starts_runtime_toggle_mouse_listener_for_wheel(
        self, _mock_system, mock_mouse_listener
    ):
        app = _make_app_stub()
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = WHEEL_UP_TRIGGER

        RunInputController.setup_event_handlers(app.input)

        self.assertEqual(mock_mouse_listener.call_count, 1)
        mock_mouse_listener.return_value.start.assert_called_once()

    @patch("app.presenters.run_input.MacKeyPollListener")
    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_input.mouse_listener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_setup_event_handlers_uses_mac_tap_for_runtime_mouse_trigger(
        self, _mock_system, mock_mouse_listener, mock_mac_tap, mock_mac_poll
    ):
        app = _make_app_stub()
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = MOUSE_BUTTON_3_TRIGGER
        app.settings.toggle_start_stop_mac = True
        tap = MagicMock()
        tap.is_active = True
        mock_mac_tap.return_value = tap

        RunInputController.setup_event_handlers(app.input)

        self.assertTrue(app.input.ctrl_check_active)
        mock_mac_tap.assert_called_once()
        mock_mac_poll.assert_not_called()
        mock_mouse_listener.assert_not_called()

    @patch("app.presenters.run_input.MacKeyPollListener")
    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    @patch("app.presenters.run_input.keyboard_listener")
    def test_setup_event_handlers_uses_mac_tap_for_runtime_keyboard_trigger_only(
        self, mock_keyboard_listener, _mock_system, mock_mac_tap, mock_mac_poll
    ):
        app = _make_app_stub()
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = "Q"
        app.settings.toggle_start_stop_mac = False
        tap = MagicMock()
        tap.is_active = True
        mock_mac_tap.return_value = tap

        RunInputController.setup_event_handlers(app.input)

        self.assertTrue(app.input.ctrl_check_active)
        mock_mac_tap.assert_called_once()
        mock_mac_poll.assert_not_called()
        mock_keyboard_listener.assert_not_called()


class TestSaveState(unittest.TestCase):
    @patch("app.presenters.run_controller.StateUtils.save_main_app_state")
    def test_save_latest_state_strips_pid_suffix(self, mock_save_state):
        app = _make_app_stub()
        app.selected_process = FakeVar("SomeProcess (4321)")
        app.selected_profile = FakeVar("Quick")
        app.host.window_position.return_value = "80/90"

        RunController.save_state(app)

        mock_save_state.assert_called_once_with(
            process="SomeProcess",
            profile="Quick",
            run_set="__current__",
            modkey_set="Default",
            main_pos="80/90",
        )


class TestRuntimeToggleMouseHandlers(unittest.TestCase):
    @patch("app.presenters.run_input.time.time", return_value=100.0)
    def test_runtime_toggle_mouse_scroll_toggles_wheel_up(self, _mock_time):
        app = _make_app_stub()
        app.is_running = True
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = WHEEL_UP_TRIGGER

        app.input.on_runtime_toggle_mouse_scroll(0, 0, 0, 1)

        app.toggle_runtime_event_group.assert_called_once()
        self.assertEqual(app.input.last_runtime_toggle_time, 100.0)

    @patch("app.presenters.run_input.time.time", return_value=100.0)
    def test_runtime_toggle_mouse_click_toggles_button_3(self, _mock_time):
        app = _make_app_stub()
        app.is_running = True
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = MOUSE_BUTTON_3_TRIGGER
        button = type("ButtonStub", (), {"name": "x1"})()

        app.input.on_runtime_toggle_mouse_click(0, 0, button, True)

        app.toggle_runtime_event_group.assert_called_once()
        self.assertEqual(app.input.last_runtime_toggle_time, 100.0)

    @patch("app.presenters.run_input.time.time", return_value=100.1)
    def test_runtime_toggle_mouse_scroll_respects_debounce(self, _mock_time):
        app = _make_app_stub()
        app.is_running = True
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = WHEEL_DOWN_TRIGGER
        app.input.last_runtime_toggle_time = 100.0

        app.input.on_runtime_toggle_mouse_scroll(0, 0, 0, -1)

        app.toggle_runtime_event_group.assert_not_called()

    @patch("app.presenters.run_input.time.time", return_value=100.2)
    def test_runtime_toggle_mouse_scroll_ignores_same_scroll_gesture(self, _mock_time):
        app = _make_app_stub()
        app.is_running = True
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = WHEEL_UP_TRIGGER
        app.input.latest_runtime_scroll_time = 100.0

        app.input.on_runtime_toggle_mouse_scroll(0, 0, 0, 1)

        app.toggle_runtime_event_group.assert_not_called()




class TestRuntimeToggleKeyHandling(unittest.TestCase):
    def test_listener_key_name_uses_vk_for_ime_independent_letters(self):
        key = type("KeyStub", (), {"vk": KeyUtils.get_keycode("Q"), "char": "ㅂ"})()

        self.assertEqual(normalize_runtime_toggle_listener_key(key), "Q")

    @patch("app.presenters.run_input.time.time", return_value=100.0)
    def test_on_key_press_matches_runtime_toggle_with_ime_text(self, _mock_time):
        app = _make_app_stub()
        app.is_running = True
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = "Q"
        app.settings.start_stop_key = "DISABLED"
        key = type("KeyStub", (), {"vk": KeyUtils.get_keycode("Q"), "char": "ㅂ"})()

        app.input.on_key_press(key)

        app.toggle_runtime_event_group.assert_called_once()
        self.assertEqual(app.input.last_runtime_toggle_time, 100.0)


class TestRunProfileNames(unittest.TestCase):
    def _controller(self, root: Path) -> RunController:
        app = _make_app_stub()
        app.profiles_dir = root / "profiles"
        app.run_sets_path = root / "run_sets.json"
        save_profile(app.profiles_dir, ProfileModel(name="Rot"))
        save_profile(app.profiles_dir, ProfileModel(name="Util"))
        return app

    def test_named_run_set_lists_existing_members(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._controller(Path(td))
            upsert_run_set("Raid", ["Util", "Gone", "Rot"], app.run_sets_path)
            app.selected_run_set.set("Raid")
            app.selected_profile.set("Rot")

            self.assertEqual(app.run_profile_names(), ["Util", "Rot"])

    def test_empty_run_set_does_not_fall_back_to_the_profile(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._controller(Path(td))
            upsert_run_set("Empty", ["Gone"], app.run_sets_path)
            app.selected_run_set.set("Empty")
            app.selected_profile.set("Rot")
            app.selected_process.set("Game (1)")

            self.assertEqual(app.run_profile_names(), [])
            readiness = app.readiness()
            self.assertFalse(readiness["can_start"])
            self.assertEqual(readiness["badge_text"], "Empty Run Set")

    def test_current_set_uses_the_profile(self):
        app = _make_app_stub()
        app.selected_profile.set("Quick")

        self.assertEqual(app.run_profile_names(), ["Quick"])



class TestMigrateLegacyRunProfiles(unittest.TestCase):
    def test_two_or_more_profiles_become_named_set(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "run_sets.json"
            name = migrate_legacy_run_profiles(
                {"run_profiles": ["A", "B"]}, ["Migrated"], path
            )

            self.assertEqual(name, "Migrated 2")
            self.assertEqual(load_run_sets(path)["Migrated 2"], ["A", "B"])

    def test_single_profile_is_not_migrated(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "run_sets.json"

            self.assertIsNone(
                migrate_legacy_run_profiles({"run_profiles": "A"}, [], path)
            )
            self.assertFalse(path.exists())



class TestMacTapProviders(unittest.TestCase):
    """tap/poll 스레드에서 불리므로 host(UI 위젯)를 읽으면 안 된다."""

    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def _providers(self, _system, mock_tap):
        mock_tap.return_value.is_active = True
        app = _make_app_stub()
        app.host.selection.side_effect = AssertionError("UI read off main thread")
        app.settings.toggle_start_stop_mac = True
        app.settings.mac_start_stop_trigger = "CMD+SHIFT"
        app.runtime_toggle_enabled = True
        app.runtime_toggle_key = MOUSE_BUTTON_3_TRIGGER
        app.is_running = True
        app.input.run_pid = 1234
        RunInputController.setup_event_handlers(app.input)
        return app, mock_tap.call_args.kwargs

    @patch("app.presenters.run_controller.ProcessUtils.is_process_active", return_value=True)
    def test_runtime_active_uses_cached_pid(self, mock_active):
        _app, kwargs = self._providers()

        self.assertTrue(kwargs["runtime_active"]())
        mock_active.assert_called_once_with(1234)

    @patch("app.presenters.run_controller.ProcessUtils.is_process_active")
    def test_start_stop_active_also_accepts_own_app(self, mock_active):
        _app, kwargs = self._providers()
        mock_active.side_effect = lambda pid: pid == os.getpid()

        self.assertTrue(kwargs["start_stop_active"]())
        self.assertFalse(kwargs["runtime_active"]())

    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_triggers_follow_settings_and_run_state(self, _system):
        app, kwargs = self._providers()

        self.assertEqual(kwargs["start_stop_trigger"](), "CMD+SHIFT")
        self.assertEqual(kwargs["runtime_trigger"](), MOUSE_BUTTON_3_TRIGGER)
        app.is_running = False
        self.assertIsNone(kwargs["runtime_trigger"]())
        app.settings.toggle_start_stop_mac = False
        self.assertIsNone(kwargs["start_stop_trigger"]())


class TestSaveStateKeepsMissingTarget(unittest.TestCase):
    @patch("app.presenters.run_controller.StateUtils.save_main_app_state")
    def test_empty_selection_does_not_erase_saved_process(self, mock_save_state):
        app = _make_app_stub()
        app.selected_process.set("")

        RunController.save_state(app)

        self.assertIsNone(mock_save_state.call_args.kwargs["process"])


class TestFollowRestartedTarget(unittest.TestCase):
    def _running_app(self, pid: int = 4321) -> RunController:
        app = _make_app_stub()
        app.is_running = True
        app.keystroke_processor = MagicMock(pid=pid)
        app.input.run_pid = pid
        app.selected_process.set(f"Game ({pid})")
        return app

    def test_follows_new_pid_after_refresh(self):
        app = self._running_app()
        app.host.refresh_processes.side_effect = lambda: app.selected_process.set(
            "Game (5000)"
        )

        RunController.follow_restarted_target(app, 4321)

        self.assertEqual(app.keystroke_processor.pid, 5000)
        self.assertEqual(app.input.run_pid, 5000)

    def test_keeps_waiting_when_app_has_not_returned(self):
        app = self._running_app()
        app.host.refresh_processes.side_effect = lambda: app.selected_process.set("")

        RunController.follow_restarted_target(app, 4321)

        self.assertEqual(app.keystroke_processor.pid, 4321)
        self.assertEqual(app.input.run_pid, 4321)

    def test_ignores_report_when_stopped_or_stale(self):
        app = self._running_app()
        app.is_running = False
        RunController.follow_restarted_target(app, 4321)

        app.is_running = True
        RunController.follow_restarted_target(app, 999)

        app.host.refresh_processes.assert_not_called()

    def test_report_from_processor_thread_is_posted_to_main_thread(self):
        app = self._running_app()
        app.follow_restarted_target = MagicMock()

        RunController.report_target_process_lost(app, 4321)

        app.follow_restarted_target.assert_not_called()
        posted = app.router.post.call_args.args[0]
        posted()
        app.follow_restarted_target.assert_called_once_with(4321)

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_wires_processor_target_lost_callback(
        self, mock_load_profile, mock_processor_cls
    ):
        app = _make_app_stub()
        app.selected_process.set("Game (4321)")
        app.selected_profile.set("Quick")
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[EventModel(event_name="A", use_event=True, key_to_enter="A")],
        )

        self.assertTrue(RunController.start_simulation(app))

        self.assertEqual(
            mock_processor_cls.call_args.kwargs["on_target_lost"],
            app.report_target_process_lost,
        )


class TestMacStartStopTrigger(unittest.TestCase):
    """macOS 시작/중지는 `mac_start_stop_trigger`를 쓴다. Windows용 시작/중지 키는 쓰지 않는다."""

    def _app(self, key: str, *, mac_hotkey: bool) -> RunController:
        app = _make_app_stub()
        app.settings.start_stop_key = key
        app.settings.toggle_start_stop_mac = mac_hotkey
        return app

    @patch("app.presenters.run_input.MacHotkeyTapListener")
    @patch("app.presenters.run_input.mouse_listener")
    @patch("app.presenters.run_input.keyboard_listener")
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_mac_starts_no_pynput_listener_for_saved_key(
        self, _system, keyboard_listener, mouse_listener, mac_tap
    ):
        mac_tap.return_value = MagicMock(is_active=True)
        for key, mac_hotkey in (("W_UP", True), ("W_DN", False), ("`", False)):
            RunInputController.setup_event_handlers(
                self._app(key, mac_hotkey=mac_hotkey).input
            )

        keyboard_listener.assert_not_called()
        mouse_listener.assert_not_called()

    @patch("app.presenters.run_input.mouse_listener")
    @patch("app.presenters.run_controller.platform.system", return_value="Windows")
    def test_windows_still_uses_wheel_key(self, _system, mouse_listener):
        RunInputController.setup_event_handlers(
            self._app("W_UP", mac_hotkey=False).input
        )

        mouse_listener.assert_called_once()

    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_mac_hint_ignores_saved_key(self, _system):
        app = self._app("W_UP", mac_hotkey=False)

        self.assertEqual(RunController.hotkey_short(app), "")
        self.assertIn("disabled", RunController.hotkey_hint_text(app))
        self.assertFalse(app.input.should_toggle_start_stop("W_UP"))

        app.settings.toggle_start_stop_mac = True
        self.assertEqual(RunController.hotkey_short(app), "⌥⇧")
        app.settings.mac_start_stop_trigger = "MB_2"
        self.assertEqual(RunController.hotkey_short(app), "Wheel click")
        self.assertIn("Wheel click", RunController.hotkey_hint_text(app))

    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_mac_ignores_saved_keyboard_key(self, _system):
        app = self._app("`", mac_hotkey=False)

        self.assertFalse(app.input.should_toggle_start_stop("`"))

    @patch("app.presenters.run_controller.platform.system", return_value="Windows")
    def test_windows_keeps_saved_key(self, _system):
        app = self._app("`", mac_hotkey=False)

        self.assertTrue(app.input.should_toggle_start_stop("`"))
        self.assertEqual(RunController.hotkey_short(app), "`")
        app.settings.start_stop_key = "W_UP"
        self.assertEqual(RunController.hotkey_short(app), "wheel ↑")

    @patch("app.presenters.run_controller.ProcessUtils.is_process_active", return_value=True)
    @patch("app.presenters.run_controller.platform.system", return_value="Darwin")
    def test_mac_wheel_does_not_toggle(self, _system, _active):
        app = self._app("W_UP", mac_hotkey=True)
        app.selected_process.set("Game (4321)")
        app.input.latest_scroll_time = None

        app.input.on_mouse_scroll(0, 0, 0, 1)

        app.toggle_start_stop.assert_not_called()



class TestGaugeValues(unittest.TestCase):
    def _running_app(self) -> RunController:
        app = _make_app_stub()
        app.is_running = True
        app.keystroke_processor = MagicMock()
        return app

    def test_readings_text_hides_namespace_unless_ambiguous(self):
        from app.presenters.run_support import gauge_readings_text

        self.assertEqual(
            gauge_readings_text([("P/HP", 7, 10), ("P/MP", None, 5)]),
            "HP 7/10 (70%) · MP ?/5",
        )
        self.assertEqual(
            gauge_readings_text([("A/HP", 1, 2), ("B/HP", 2, 2)]),
            "A/HP 1/2 (50%) · B/HP 2/2 (100%)",
        )

    def test_report_is_posted_and_shown_on_main_thread(self):
        app = self._running_app()

        RunController.report_gauge_values(app, [("P/HP", 3, 10)])

        self.assertEqual(app.gauge_text, "")
        app.router.post.call_args.args[0]()
        self.assertEqual(app.gauge_text, "HP 3/10 (30%)")
        app.host.on_gauge_values_changed.assert_called_once_with()

    def test_values_from_a_stopped_or_replaced_processor_are_dropped(self):
        app = self._running_app()
        RunController.report_gauge_values(app, [("P/HP", 3, 10)])
        posted = app.router.post.call_args.args[0]

        app.keystroke_processor = MagicMock()  # 다시 시작했다
        posted()
        app.is_running = False
        RunController.show_gauge_values(app, app.keystroke_processor, [("P/HP", 3, 10)])

        self.assertEqual(app.gauge_text, "")
        app.host.on_gauge_values_changed.assert_not_called()

    def test_stop_clears_gauge_text(self):
        app = self._running_app()
        app.gauge_text = "HP 3/10 (30%)"

        RunController.stop_simulation(app)

        self.assertEqual(app.gauge_text, "")

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_wires_gauge_callback(self, mock_load_profile, mock_processor_cls):
        app = _make_app_stub()
        app.selected_process.set("Game (4321)")
        app.selected_profile.set("Quick")
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[EventModel(event_name="A", use_event=True, key_to_enter="A")],
        )

        self.assertTrue(RunController.start_simulation(app))

        self.assertEqual(
            mock_processor_cls.call_args.kwargs["on_gauge_values"],
            app.report_gauge_values,
        )

class TestRecentInputs(unittest.TestCase):
    def _running_app(self) -> RunController:
        app = _make_app_stub()
        app.is_running = True
        app.keystroke_processor = MagicMock()
        return app

    def test_push_merges_repeats_and_keeps_ten_newest_first(self):
        from app.presenters.run_support import RecentInput, push_recent_input

        entries: list[RecentInput] = []
        entries = push_recent_input(entries, "P/A", "1", 1.0)
        entries = push_recent_input(entries, "P/A", "1", 2.0)
        self.assertEqual(entries, [RecentInput("P/A", "1", 2.0, 2)])

        for i in range(12):
            entries = push_recent_input(entries, f"P/E{i}", "2", 10.0 + i)
        self.assertEqual(len(entries), 10)
        self.assertEqual(entries[0].name, "P/E11")
        self.assertEqual(entries[-1].name, "P/E2")

    def test_same_action_with_other_key_is_a_new_line(self):
        from app.presenters.run_support import push_recent_input

        entries = push_recent_input([], "P/A", "1", 1.0)
        entries = push_recent_input(entries, "P/A", "2", 2.0)
        self.assertEqual([e.key for e in entries], ["2", "1"])

    def test_lines_show_time_name_key_and_count(self):
        from datetime import datetime

        from app.presenters.run_support import RecentInput, recent_input_lines

        at = datetime(2026, 12, 3, 14, 3, 21, 450_000).timestamp()
        entries = [RecentInput("P/응급", "0", at, 12), RecentInput("P/일반", "F1", at)]
        self.assertEqual(
            recent_input_lines(entries, show_profile=False),
            ["14:03:21.4  응급 (0) ×12", "14:03:21.4  일반 (F1)"],
        )
        self.assertEqual(
            recent_input_lines(entries[1:], show_profile=True),
            ["14:03:21.4  P/일반 (F1)"],
        )

    def test_press_is_posted_and_shown_on_main_thread(self):
        app = self._running_app()

        RunController.report_key_pressed(app, "P/A", "1")

        self.assertEqual(app.recent_inputs, [])
        app.router.post.call_args.args[0]()
        self.assertEqual([(e.name, e.key) for e in app.recent_inputs], [("P/A", "1")])
        app.host.on_recent_inputs_changed.assert_called_once_with()

    def test_presses_from_a_stopped_or_replaced_processor_are_dropped(self):
        app = self._running_app()
        RunController.report_key_pressed(app, "P/A", "1")
        posted = app.router.post.call_args.args[0]

        app.keystroke_processor = MagicMock()  # 다시 시작했다
        posted()
        app.is_running = False
        RunController.show_key_pressed(app, app.keystroke_processor, "P/A", "1", 1.0)

        self.assertEqual(app.recent_inputs, [])
        app.host.on_recent_inputs_changed.assert_not_called()

    def test_stop_keeps_recent_inputs(self):
        from app.presenters.run_support import RecentInput

        app = self._running_app()
        app.recent_inputs = [RecentInput("P/A", "1", 1.0)]

        RunController.stop_simulation(app)

        self.assertEqual(len(app.recent_inputs), 1)

    @patch("app.presenters.run_controller.KeystrokeProcessor")
    @patch("app.presenters.run_controller.load_profile")
    def test_start_clears_list_and_wires_callback(self, mock_load_profile, mock_processor_cls):
        from app.presenters.run_support import RecentInput

        app = _make_app_stub()
        app.selected_process.set("Game (4321)")
        app.selected_profile.set("Quick")
        app.recent_inputs = [RecentInput("P/A", "1", 1.0)]
        app.recent_inputs_show_profile = True
        mock_load_profile.return_value = ProfileModel(
            name="Quick",
            event_list=[EventModel(event_name="A", use_event=True, key_to_enter="A")],
        )

        self.assertTrue(RunController.start_simulation(app))

        self.assertEqual(app.recent_inputs, [])
        self.assertFalse(app.recent_inputs_show_profile)
        app.host.on_recent_inputs_changed.assert_called_with()
        self.assertEqual(
            mock_processor_cls.call_args.kwargs["on_key_pressed"],
            app.report_key_pressed,
        )


class TestAuditRunControllerRegressions(unittest.TestCase):
    def test_shutdown_clears_is_running_and_does_not_respawn_listeners(self):
        app = _make_app_stub()
        app.is_running = True
        proc = MagicMock()
        app.keystroke_processor = proc
        app.input.setup_event_handlers = MagicMock()
        app.input.unbind_events = MagicMock()
        app.host.on_run_state_changed = MagicMock()

        app.shutdown()

        self.assertFalse(app.is_running)
        proc.stop.assert_called_once()
        app.input.setup_event_handlers.assert_not_called()
        app.sound_player.play_stop_sound.assert_not_called()
        app.host.on_run_state_changed.assert_not_called()
        app.input.unbind_events.assert_called_once()

    def test_unbind_events_resets_stuck_windows_modifiers(self):
        app = _make_app_stub()
        app.input.alt_pressed = True
        app.input.shift_pressed = True
        app.input.unbind_events()
        self.assertFalse(app.input.alt_pressed)
        self.assertFalse(app.input.shift_pressed)

    def test_wrong_direction_scroll_does_not_suppress_valid_trigger(self):
        app = _make_app_stub()
        app.settings.start_stop_key = "W_UP"
        app.start_stop_key = lambda: "W_UP"
        app.input.latest_scroll_time = None
        app.target_process_is_active = lambda: True
        app.toggle_start_stop = MagicMock()

        app.input.on_mouse_scroll(0, 0, 0, -1)
        app.toggle_start_stop.assert_not_called()
        self.assertIsNone(app.input.latest_scroll_time)

        app.input.on_mouse_scroll(0, 0, 0, 1)
        app.toggle_start_stop.assert_called_once()
        self.assertIsNotNone(app.input.latest_scroll_time)


if __name__ == "__main__":
    unittest.main(verbosity=2)
