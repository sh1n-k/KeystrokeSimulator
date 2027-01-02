import dataclasses
import unittest

from PIL import Image

from app.domain.glance_strip import GlanceStripCondition
from app.domain.hexparty import HexPartyAction, HexPartyCondition
from app.domain.models import EventModel, GaugeCondition
from app.domain.profile_events import EVENT_DIRTY_FIELD_NAMES, event_fingerprint


def _mutated_event(field_name: str) -> EventModel:
    """Return an EventModel that differs from defaults only on field_name."""
    evt = EventModel()
    if field_name == "event_name":
        evt.event_name = "Changed"
    elif field_name == "latest_position":
        evt.latest_position = (10, 20)
    elif field_name == "clicked_position":
        evt.clicked_position = (3, 4)
    elif field_name == "held_screenshot":
        evt.held_screenshot = Image.new("RGB", (8, 8), color=(1, 2, 3))
    elif field_name == "ref_pixel_value":
        evt.ref_pixel_value = (9, 8, 7)
    elif field_name == "key_to_enter":
        evt.key_to_enter = "F8"
    elif field_name == "press_duration_ms":
        evt.press_duration_ms = 200.0
    elif field_name == "randomization_ms":
        evt.randomization_ms = 15.0
    elif field_name == "use_event":
        evt.use_event = False
    elif field_name == "capture_size":
        evt.capture_size = (200, 200)
    elif field_name == "match_mode":
        evt.match_mode = "region"
    elif field_name == "invert_match":
        evt.invert_match = True
    elif field_name == "region_size":
        evt.region_size = (30, 40)
    elif field_name == "execute_action":
        evt.execute_action = False
    elif field_name == "group_id":
        evt.group_id = "g1"
    elif field_name == "priority":
        evt.priority = 7
    elif field_name == "conditions":
        evt.conditions = {"Other": True}
    elif field_name == "runtime_toggle_member":
        evt.runtime_toggle_member = True
    elif field_name == "wait_action":
        evt.wait_action = True
    elif field_name == "cooldown_ms":
        evt.cooldown_ms = 1500
    elif field_name == "gauge_end_position":
        evt.gauge_end_position = (50, 60)
    elif field_name == "gauge_empty_value":
        evt.gauge_empty_value = (60, 60, 60)
    elif field_name == "gauge_cells":
        evt.gauge_cells = 5
    elif field_name == "gauge_drop_window_ms":
        evt.gauge_drop_window_ms = 500
    elif field_name == "gauge_drop_cells":
        evt.gauge_drop_cells = 2
    elif field_name == "gauge_conditions":
        evt.gauge_conditions = {"HP": GaugeCondition(max_cells=3)}
    elif field_name == "hexparty_end_position":
        evt.hexparty_end_position = (83, 46)
    elif field_name == "hexparty_target_keys":
        evt.hexparty_target_keys = {"player": "f1"}
    elif field_name == "hexparty_target_delay_ms":
        evt.hexparty_target_delay_ms = 60
    elif field_name == "hexparty_conditions":
        evt.hexparty_conditions = [HexPartyCondition(source="HP", max_pct=70)]
    elif field_name == "hexparty_action":
        evt.hexparty_action = HexPartyAction(source="HP", max_pct=70)
    elif field_name == "glance_strip_end_position":
        evt.glance_strip_end_position = (98, 42)
    elif field_name == "glance_strip_conditions":
        evt.glance_strip_conditions = [
            GlanceStripCondition(source="GS", field="moving", op="eq", value="moving")
        ]
    else:
        raise AssertionError(f"No mutation defined for field {field_name!r}")
    return evt


class TestEventDirtyFingerprintCoverage(unittest.TestCase):
    def test_dirty_field_names_cover_all_event_model_fields(self) -> None:
        model_fields = {field.name for field in dataclasses.fields(EventModel)}
        dirty_fields = EVENT_DIRTY_FIELD_NAMES

        self.assertEqual(
            model_fields,
            dirty_fields,
            msg=(
                "EventModel fields and dirty/fingerprint coverage diverged. "
                f"missing_from_dirty={sorted(model_fields - dirty_fields)} "
                f"extra_in_dirty={sorted(dirty_fields - model_fields)}. "
                "Update EVENT_DIRTY_FIELD_NAMES and event_fingerprint together."
            ),
        )

    def test_each_event_model_field_affects_fingerprint(self) -> None:
        """Fail if event_fingerprint omits a field listed in dirty coverage."""
        base_fp = event_fingerprint(EventModel())
        for field_name in sorted(EVENT_DIRTY_FIELD_NAMES):
            with self.subTest(field=field_name):
                changed_fp = event_fingerprint(_mutated_event(field_name))
                self.assertNotEqual(
                    base_fp,
                    changed_fp,
                    msg=(
                        f"Field {field_name!r} is in EVENT_DIRTY_FIELD_NAMES but "
                        f"mutating it does not change event_fingerprint — "
                        f"autosave may skip real edits."
                    ),
                )


if __name__ == "__main__":
    unittest.main()
