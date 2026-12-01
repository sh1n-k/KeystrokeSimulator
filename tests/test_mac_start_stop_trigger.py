"""macOS 시작/중지 트리거 저장값·표시·충돌 규칙."""

import json
import tempfile
import unittest
from pathlib import Path

from app.domain.models import EventModel, ProfileModel, UserSettings
from app.domain.runtime_toggle import (
    collect_runtime_toggle_validation_errors,
    display_mac_start_stop_trigger,
    normalize_mac_start_stop_trigger,
    resolve_start_stop_trigger,
)
from app.storage.settings_storage import load_user_settings


class TestNormalize(unittest.TestCase):
    def test_accepted_values(self) -> None:
        for raw, expected in (
            ("shift+alt", "ALT+SHIFT"),
            ("SHIFT+CTRL+CMD", "CMD+CTRL+SHIFT"),
            ("f5", "F5"),
            ("`", "`"),
            ("w_up", "W_UP"),
            ("MB_2", "MB_2"),
            ("MB_4", "MB_4"),
        ):
            self.assertEqual(normalize_mac_start_stop_trigger(raw), expected, raw)

    def test_rejected_values(self) -> None:
        for raw in (
            "",
            None,
            "SHIFT",
            "ALT+ALT",
            "CMD+A",
            "FN+SHIFT",
            "MB_0",
            "MB_1",
            "MB_5",
            "F13",
        ):
            self.assertIsNone(normalize_mac_start_stop_trigger(raw), raw)

    def test_display(self) -> None:
        self.assertEqual(display_mac_start_stop_trigger("CMD+SHIFT"), "⌘⇧")
        self.assertEqual(display_mac_start_stop_trigger("MB_3"), "Mouse button 3")
        self.assertEqual(display_mac_start_stop_trigger("F5"), "F5")


class TestResolveAndConflicts(unittest.TestCase):
    def test_mac_resolves_saved_trigger_only_when_enabled(self) -> None:
        settings = UserSettings(mac_start_stop_trigger="CMD+SHIFT")
        self.assertEqual(resolve_start_stop_trigger(settings, "Darwin"), "CMD+SHIFT")
        settings.toggle_start_stop_mac = False
        self.assertIsNone(resolve_start_stop_trigger(settings, "Darwin"))

    def _errors(self, runtime_key: str, mac_trigger: str) -> list[str]:
        profile = ProfileModel(
            name="P",
            runtime_toggle_enabled=True,
            runtime_toggle_key=runtime_key,
            event_list=[
                EventModel(event_name="E", key_to_enter="A", runtime_toggle_member=True)
            ],
        )
        settings = UserSettings(mac_start_stop_trigger=mac_trigger)
        return collect_runtime_toggle_validation_errors(
            profile, profile.event_list, settings=settings, os_name="Darwin"
        )

    def test_runtime_toggle_conflicts_with_mac_trigger(self) -> None:
        self.assertTrue(self._errors("Command", "CMD+SHIFT"))
        self.assertTrue(self._errors("W_UP", "W_UP"))
        self.assertTrue(self._errors("F5", "F5"))
        self.assertEqual(self._errors("Option", "CMD+SHIFT"), [])
        self.assertEqual(self._errors("MB_3", "MB_4"), [])


class TestStorage(unittest.TestCase):
    def test_missing_or_invalid_trigger_falls_back_to_option_shift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "user_settings.json"
            for raw in (
                {},
                {"mac_start_stop_trigger": "MB_1"},
                {"mac_start_stop_trigger": 3},
            ):
                path.write_text(json.dumps(raw), encoding="utf-8")
                settings, _ = load_user_settings(path)
                self.assertEqual(settings.mac_start_stop_trigger, "ALT+SHIFT", raw)
            path.write_text(
                json.dumps({"mac_start_stop_trigger": "shift+cmd"}), encoding="utf-8"
            )
            self.assertEqual(
                load_user_settings(path)[0].mac_start_stop_trigger, "CMD+SHIFT"
            )


if __name__ == "__main__":
    unittest.main()
