"""작업 공간 presenter. UI 툴킷 없이 상태·되돌리기·자동 저장을 검증한다."""

import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from app.domain.capture_geometry import CaptureResult
from app.domain.models import EventModel, GaugeCondition, ProfileModel
from app.presenters.workspace_events import KEEP, actions_only, bulk_action_texts
from app.presenters.workspace_model import WorkspaceModel
from app.presenters.workspace_state import (
    AUTOSAVE_DELAY_MS,
    UNDO_LIMIT,
    WorkspaceError,
)
from app.storage.profile_storage import list_profile_names, load_profile, save_profile
from app.storage.run_sets_storage import get_run_set, list_run_set_names, upsert_run_set
from app.utils.i18n import set_language


# 파일 이름 → 내용. 읽을 수 없거나 일부 항목이 무시되는 프로필.
CORRUPT_PROFILE_TEXTS = {
    "broken": "{not json",
    "root_list": "[]",
    "bad_events": '{"schema_version": 1, "profile": {}, "events": 5}',
}


def rule(name, group=None, priority=0, **kwargs):
    return EventModel(event_name=name, group_id=group, priority=priority, **kwargs)


def signal(name, **kwargs):
    return EventModel(event_name=name, execute_action=False, **kwargs)


def captured(name="S", color=(255, 0, 0)):
    return signal(
        name,
        latest_position=(10, 20),
        clicked_position=(1, 2),
        held_screenshot=Image.new("RGB", (5, 5), color),
        ref_pixel_value=color,
    )


def capture_result(color=(0, 0, 255)):
    return CaptureResult(
        position=(50, 60),
        capture_size=(5, 5),
        image=Image.new("RGB", (5, 5), color),
        pixel=(3, 3),
        color=color,
    )


class FakeView:
    def __init__(self):
        self.calls: list[tuple[str, object]] = []
        self.errors: list[str] = []
        self.statuses: list[str] = []
        self.pending_commit: Callable[[], None] | None = None

    def on_opened(self):
        self.calls.append(("opened", None))

    def on_events_changed(self, select):
        self.calls.append(("events", select))

    def on_catalog_changed(self):
        self.calls.append(("catalog", None))

    def on_save_state_changed(self):
        self.calls.append(("save", None))

    def on_status(self, text):
        self.statuses.append(text)

    def show_error(self, message):
        self.errors.append(message)

    def commit_pending_edits(self):
        if self.pending_commit is not None:
            self.pending_commit()


class FakeScheduler:
    def __init__(self):
        self.pending: list[tuple[int, Callable[[], object]]] = []

    def __call__(self, delay, action):
        entry = (delay, action)
        self.pending.append(entry)

        def cancel():
            if entry in self.pending:
                self.pending.remove(entry)

        return cancel

    def fire(self):
        due, self.pending = self.pending, []
        for _delay, action in due:
            action()


class ModelCase(unittest.TestCase):
    def setUp(self):
        set_language("en")
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.profiles_dir = self.dir / "profiles"
        self.run_sets_path = self.dir / "run_sets.json"
        self.running = False
        self.catalog_events: list[str | None] = []
        self.renamed_sets: list[tuple[str, str]] = []

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, events=(), *, name="P", open_profile=True, **profile):
        save_profile(
            self.profiles_dir,
            ProfileModel(name=name, event_list=list(events), **profile),
            name=name,
        )
        self.view = FakeView()
        self.scheduler = FakeScheduler()
        model = WorkspaceModel(
            self.view,
            profiles_dir=self.profiles_dir,
            run_sets_path=self.run_sets_path,
            scheduler=self.scheduler,
            running_getter=lambda: self.running,
            on_catalog_changed=self.catalog_events.append,
            on_run_set_renamed=lambda a, b: self.renamed_sets.append((a, b)),
        )
        if open_profile:
            self.assertTrue(model.open_profile(name))
        return model

    def names(self, model):
        return [e.event_name for e in model.profile.event_list]

    def saved(self, name="P"):
        return load_profile(self.profiles_dir, name, migrate=False).event_list


class TestUndoTargets(ModelCase):
    """정책 6: 삭제·순서·일괄·그룹·캡처 지우기/다시 캡처는 되돌릴 수 있다."""

    def test_delete_strips_references_and_undo_restores_them(self):
        model = self.make([signal("A"), rule("B", conditions={"A": True})])
        a = model.profile.event_list[0]

        model.delete_events([a])

        self.assertEqual(self.names(model), ["B"])
        self.assertEqual(model.profile.event_list[0].conditions, {})
        self.assertEqual(model.undo_label, "delete")
        self.assertTrue(model.undo())
        self.assertEqual(self.names(model), ["A", "B"])
        self.assertEqual(model.profile.event_list[1].conditions, {"A": True})
        self.assertEqual(self.view.calls[-1][0], "save")  # undo autosaves too
        self.assertIn(("events", []), self.view.calls)

    def test_delete_keeps_reference_when_same_name_remains(self):
        model = self.make()
        a1, a2, b = rule("A"), rule("A"), rule("B", conditions={"A": True})
        model.profile.event_list[:] = [a1, a2, b]

        model.delete_events([a1])

        self.assertEqual(b.conditions, {"A": True})

    def test_clearing_a_capture_is_undoable(self):
        model = self.make([captured()])
        event = model.profile.event_list[0]
        image = event.held_screenshot

        model.clear_screen(event)

        self.assertIsNone(event.held_screenshot)
        self.assertTrue(model.undo())
        restored = model.profile.event_list[0]
        self.assertIs(restored.held_screenshot, image)
        self.assertEqual(restored.latest_position, (10, 20))

    def test_clearing_screen_of_state_with_conditions_reports_derived(self):
        state = captured("HP")
        state.conditions = {"C": True}
        model = self.make([signal("C"), state, captured("Plain")])
        _c, hp, plain = model.profile.event_list

        model.clear_screen(plain)
        self.assertEqual(self.view.statuses, [])

        model.clear_screen(hp)

        self.assertTrue(hp.is_derived_state())
        self.assertIn("'HP'", self.view.statuses[-1])
        self.assertIn("derived state", self.view.statuses[-1])

    def test_recapturing_is_undoable(self):
        model = self.make([captured()])
        event = model.profile.event_list[0]
        image = event.held_screenshot

        model.apply_capture_to(event, capture_result())

        self.assertEqual(event.latest_position, (50, 60))
        self.assertTrue(model.undo())
        restored = model.profile.event_list[0]
        self.assertIs(restored.held_screenshot, image)
        self.assertEqual(restored.ref_pixel_value, (255, 0, 0))

    def test_bulk_changes_touch_only_selection_and_undo(self):
        model = self.make([rule("A"), signal("B"), rule("C")])
        a, b, c = model.profile.event_list

        model.bulk("use", False, [a, b])
        model.bulk("toggle", True, [a, b])
        model.bulk("group", "g", [a, b])

        self.assertEqual([e.use_event for e in (a, b, c)], [False, False, True])
        self.assertEqual([e.runtime_toggle_member for e in (a, b, c)], [True, True, False])
        # Groups only apply to rules.
        self.assertEqual([e.group_id for e in (a, b, c)], ["g", None, None])
        model.undo()
        self.assertIsNone(model.profile.event_list[0].group_id)
        self.assertEqual(model.undo_label, "bulk change")

    def test_bulk_timing_and_cooldown_touch_only_actions_with_one_undo(self):
        model = self.make([rule("A"), signal("B"), rule("C", cooldown_ms=500)])
        a, b, c = model.profile.event_list

        self.assertFalse(model.bulk_set_timing(40, None, [a, c]))
        self.assertTrue(model.bulk_set_timing(80, 40, [a, b, c]))
        self.assertEqual([e.press_duration_ms for e in (a, b, c)], [80, None, 80])
        self.assertEqual(model.undo_label, "bulk timing")

        model.bulk_set_cooldown(2_000_000, [a, b, c])
        self.assertEqual([e.cooldown_ms for e in (a, b, c)], [999_990, 0, 999_990])
        model.undo()
        self.assertEqual(
            [e.cooldown_ms for e in model.profile.event_list], [0, 0, 500]
        )
        model.undo()
        self.assertEqual(
            [e.press_duration_ms for e in model.profile.event_list], [None, None, None]
        )

    def test_bulk_timing_keep_leaves_each_value(self):
        model = self.make(
            [
                rule("A", press_duration_ms=80, randomization_ms=40),
                rule("C", press_duration_ms=100, randomization_ms=40),
            ]
        )
        a, c = model.profile.event_list

        self.assertTrue(model.bulk_set_timing(KEEP, 50, [a, c]))
        self.assertEqual([(e.press_duration_ms, e.randomization_ms) for e in (a, c)], [(80, 50), (100, 50)])
        # 그대로 둔 값과 합쳐 규칙에 어긋나면 아무것도 바꾸지 않는다.
        self.assertFalse(model.bulk_set_timing(KEEP, 10, [a, c]))
        self.assertEqual([e.randomization_ms for e in (a, c)], [50, 50])

    def test_bulk_timing_without_change_leaves_no_undo(self):
        model = self.make([rule("A"), rule("C")])
        a, c = model.profile.event_list

        self.assertTrue(model.bulk_set_timing(None, None, [a, c]))
        model.bulk_set_cooldown(0, [a, c])

        self.assertIsNone(model.undo_label)

    def test_bulk_action_texts_and_actions_only(self):
        a = rule("A", press_duration_ms=80, cooldown_ms=1500)
        c = rule("C", press_duration_ms=80, randomization_ms=40, cooldown_ms=1500)

        self.assertEqual(bulk_action_texts([a, c]), ("80", None, "1.5"))
        self.assertTrue(actions_only([a, c]))
        self.assertFalse(actions_only([a, signal("S")]))
        self.assertFalse(actions_only([]))

    def test_bulk_set_condition_adds_changes_and_is_one_undo(self):
        model = self.make(
            [signal("S", priority=0), signal("T", priority=1), rule("A"), rule("B"), rule("C")]
        )
        _s, _t, a, b, c = model.profile.event_list
        b.conditions["S"] = False
        b.conditions["T"] = True

        model.bulk_set_condition("S", True, [a, b])

        self.assertEqual(a.conditions, {"S": True})
        self.assertEqual(list(b.conditions.items()), [("S", True), ("T", True)])
        self.assertEqual(c.conditions, {})
        self.assertEqual(model.undo_label, "bulk condition")
        self.assertEqual(self.view.statuses[-1], "Conditions changed on 2 event(s)")
        self.scheduler.fire()
        saved = {e.event_name: e.conditions for e in self.saved()}
        self.assertEqual(saved["A"], {"S": True})
        model.undo()
        a, b = model.profile.event_list[2:4]
        self.assertEqual((a.conditions, b.conditions), ({}, {"S": False, "T": True}))

    def test_bulk_set_condition_skips_self_and_cycles(self):
        model = self.make(
            [signal("S"), signal("D", conditions={"S": True}), rule("A", conditions={"D": True})]
        )
        s, d, a = model.profile.event_list

        # S에 D를 넣으면 D → S → D 순환, D 자신에는 넣을 수 없다.
        model.bulk_set_condition("D", True, [s, d, a])

        self.assertEqual(s.conditions, {})
        self.assertEqual(d.conditions, {"S": True})
        self.assertEqual(a.conditions, {"D": True})  # 이미 같은 값
        self.assertIsNone(model.undo_label)
        self.assertEqual(
            self.view.statuses[-1],
            "Conditions changed on 0 event(s) (2 skipped: self or cycle)",
        )

    def test_bulk_set_condition_checks_cycles_within_the_batch(self):
        model = self.make([signal("X"), signal("Y", conditions={"X": True})])
        x, y = model.profile.event_list

        model.bulk_set_condition("Y", True, [x])

        self.assertEqual(x.conditions, {})
        self.assertIsNone(model.undo_label)

    def test_bulk_set_condition_ignores_unknown_name_and_foreign_events(self):
        model = self.make([signal("S"), rule("A")])
        _s, a = model.profile.event_list
        foreign = rule("F")

        model.bulk_set_condition("Nope", True, [a])
        self.assertIn("can only be removed", self.view.statuses[-1])
        model.bulk_set_condition("S", True, [foreign])

        self.assertEqual((a.conditions, foreign.conditions), ({}, {}))
        self.assertIsNone(model.undo_label)

    def test_bulk_set_condition_reports_states_that_become_derived(self):
        model = self.make([captured("S"), signal("Bare"), rule("A")])
        _s, bare, a = model.profile.event_list

        model.bulk_set_condition("S", True, [bare, a])

        self.assertTrue(bare.is_derived_state())
        self.assertEqual(
            self.view.statuses[-1],
            "Conditions changed on 2 event(s) — 1 screenless state(s) are now "
            "derived (on when conditions match)",
        )

    def test_cycle_condition_on_off_none_with_undo(self):
        model = self.make([signal("S"), signal("T"), rule("A", conditions={"T": True})])
        _s, _t, a = model.profile.event_list

        model.cycle_condition(a, "S")
        self.assertEqual(list(a.conditions.items()), [("S", True), ("T", True)])
        model.cycle_condition(a, "S")
        self.assertEqual(a.conditions["S"], False)
        model.cycle_condition(a, "S")
        self.assertEqual(a.conditions, {"T": True})
        self.scheduler.fire()
        self.assertEqual({e.event_name: e.conditions for e in self.saved()}["A"], {"T": True})
        model.undo()
        self.assertEqual(model.profile.event_list[2].conditions, {"S": False, "T": True})

    def test_cycle_condition_refuses_self_cycle_unknown_and_foreign(self):
        model = self.make([signal("S"), signal("D", conditions={"S": True})])
        s, d = model.profile.event_list

        model.cycle_condition(d, "D")
        self.assertIn("self or cycle", self.view.statuses[-1])
        model.cycle_condition(s, "D")
        self.assertIn("self or cycle", self.view.statuses[-1])
        model.cycle_condition(s, "Nope")
        self.assertIn("can only be removed", self.view.statuses[-1])
        model.cycle_condition(rule("F"), "S")
        self.assertEqual((s.conditions, d.conditions), ({}, {"S": True}))
        self.assertIsNone(model.undo_label)

    def test_cycle_condition_removes_unknown_name_and_reports_derived(self):
        model = self.make(
            [
                captured("S"),
                signal("Bare"),
                rule("A", conditions={"gone": False}),
                rule("B", conditions={"gone": True}),
            ]
        )
        _s, bare, a, b = model.profile.event_list

        model.cycle_condition(a, "gone")  # 꺼짐 → 없음: 목록에 없어도 지울 수 있다
        self.assertEqual(a.conditions, {})
        model.cycle_condition(b, "gone")  # 켜짐도 꺼짐(늘 맞음)으로 두지 않고 지운다
        self.assertEqual(b.conditions, {})
        model.cycle_condition(bare, "S")
        self.assertTrue(bare.is_derived_state())
        self.assertIn("'Bare' is now a derived state", self.view.statuses[-1])

    def test_bulk_remove_condition(self):
        model = self.make(
            [signal("S"), rule("A", conditions={"S": True, "gone": False}), rule("B")]
        )
        _s, a, b = model.profile.event_list

        model.bulk_remove_condition("gone", [a, b])
        self.assertEqual(a.conditions, {"S": True})
        self.assertEqual(self.view.statuses[-1], "Conditions changed on 1 event(s)")
        model.bulk_remove_condition("gone", [a, b])
        self.assertEqual(self.view.statuses[-1], "Conditions changed on 0 event(s)")
        self.assertEqual(model.undo_label, "bulk condition")
        model.undo()
        self.assertIn("gone", model.profile.event_list[1].conditions)

    def test_bulk_condition_candidates_follow_list_and_keep_dangling(self):
        model = self.make(
            [rule("R", "g"), signal("S2", priority=1), signal("S1", priority=0)]
        )
        r = model.profile.event_list[0]
        r.conditions["gone"] = True

        self.assertEqual(model.bulk_condition_candidates([r]), ["S1", "S2", "R", "gone"])
        self.assertEqual(model.bulk_condition_candidates([]), ["S1", "S2", "R"])

    def test_move_writes_priorities_and_is_undoable(self):
        model = self.make([rule("01", "g", 1), rule("02", "g", 1)])
        a, b = model.profile.event_list

        self.assertTrue(model.move_event(b, a))

        self.assertEqual((b.priority, a.priority), (0, 1))
        self.assertEqual(model.undo_label, "reorder")
        model.undo()
        self.assertEqual([e.priority for e in model.profile.event_list], [1, 1])

    def test_move_across_sections_is_refused(self):
        model = self.make([rule("a", "g"), rule("b", "h"), signal("s")])
        a, b, s = model.profile.event_list

        self.assertFalse(model.move_event(a, b))
        self.assertFalse(model.move_event(s, a))
        self.assertIsNone(model.undo_label)

    def test_reorder_without_change_leaves_no_undo(self):
        model = self.make([rule("01", "g", 0), rule("02", "g", 1)])
        a, b = model.profile.event_list

        self.assertFalse(model.reorder([a, b]))
        self.assertIsNone(model.undo_label)

    def test_sort_by_name_is_undoable(self):
        model = self.make([rule("b", "g", 0), rule("a", "g", 1)])
        b, a = model.profile.event_list

        model.sort_by_name()

        self.assertEqual((a.priority, b.priority), (0, 1))
        model.undo()
        self.assertEqual(
            {e.event_name: e.priority for e in model.profile.event_list}, {"b": 0, "a": 1}
        )

    def test_sort_when_already_sorted_leaves_no_undo(self):
        model = self.make([rule("a", "g", 0), rule("b", "g", 1)])

        model.sort_by_name()

        self.assertIsNone(model.undo_label)
        self.assertEqual(self.view.statuses[-1], "Already in name order.")

    def test_rename_group_and_ungroup(self):
        model = self.make([rule("A", "Old"), rule("B", " Old ")])
        a, b = model.profile.event_list

        model.rename_group("Old", "New")
        self.assertEqual([a.group_id, b.group_id], ["New", "New"])

        model.clear_group("New")
        self.assertEqual([a.group_id, b.group_id], [None, None])
        model.undo()
        self.assertEqual([e.group_id for e in model.profile.event_list], ["New", "New"])

    def test_rename_group_rejects_existing_name(self):
        model = self.make([rule("A", "g"), rule("B", "Other")])

        with self.assertRaises(WorkspaceError):
            model.rename_group("g", "other")

        self.assertEqual(model.profile.event_list[0].group_id, "g")
        self.assertIsNone(model.undo_label)

    def test_single_group_change_is_undoable(self):
        model = self.make([rule("A")])
        event = model.profile.event_list[0]

        model.set_event_group(event, " g ")
        model.set_event_group(event, "g")  # no change, no extra undo step

        self.assertEqual(event.group_id, "g")
        model.undo()
        self.assertIsNone(model.profile.event_list[0].group_id)
        self.assertIsNone(model.undo_label)

    def test_apply_target_is_undoable_and_reports_nothing_to_do(self):
        model = self.make([captured("A"), captured("B")])
        a, _b = model.profile.event_list

        self.assertEqual(model.apply_target(a), 1)
        self.assertEqual(model.undo_label, "apply target")

        lone = self.make([captured("A")], name="Q2")
        self.assertEqual(lone.apply_target(lone.profile.event_list[0]), 0)
        self.assertIsNone(lone.undo_label)

    def test_undo_stack_is_capped(self):
        model = self.make([rule("A")])
        event = model.profile.event_list[0]
        for _ in range(UNDO_LIMIT + 5):
            model.bulk("use", not event.use_event, [event])

        self.assertEqual(len(model._undo), UNDO_LIMIT)

    def test_switching_profiles_clears_undo(self):
        model = self.make([rule("A")])
        model.delete_events(model.profile.event_list[:])
        save_profile(self.profiles_dir, ProfileModel(name="Q2"), name="Q2")

        model.open_profile("Q2")

        self.assertIsNone(model.undo_label)
        self.assertFalse(model.undo())


class TestListActions(ModelCase):
    def test_copy_gets_unique_names_and_is_selected(self):
        model = self.make([rule("A", key_to_enter="1"), rule("A (2)")])

        copies = model.copy_events([model.profile.event_list[0]])

        self.assertEqual(self.names(model), ["A", "A (2)", "A (3)"])
        self.assertEqual(model.profile.event_list[2].key_to_enter, "1")
        self.assertIn(("events", copies), self.view.calls)

    def test_add_rule_uses_a_fresh_name(self):
        model = self.make([rule("Action")])

        event = model.add_rule()

        self.assertEqual(event.event_name, "Action (2)")
        self.assertTrue(event.execute_action)
        self.assertEqual(model.undo_label, "add action")

    def test_add_signal_applies_capture_and_avoids_duplicates(self):
        model = self.make([signal("State")])

        event = model.add_signal("State", capture_result(), fallback="State (2)")

        self.assertEqual(event.event_name, "State (2)")
        self.assertFalse(event.execute_action)
        self.assertEqual(event.latest_position, (50, 60))
        self.assertEqual(event.ref_pixel_value, (0, 0, 255))

    def test_copy_to_profile_renames_collisions(self):
        save_profile(self.profiles_dir, ProfileModel(name="T", event_list=[rule("A")]), name="T")
        model = self.make([rule("A"), rule("B", conditions={"A": True})])
        a, b = model.profile.event_list

        model.copy_to_profile("T", [a, b])

        target = self.saved("T")
        self.assertEqual([e.event_name for e in target], ["A", "A (2)", "B"])
        self.assertEqual(target[2].conditions, {"A (2)": True})
        self.assertEqual(a.event_name, "A")  # the source stays untouched
        self.assertIn("1 renamed", self.view.statuses[-1])

    def test_copy_to_corrupt_profile_leaves_file_untouched(self):
        model = self.make([rule("A")])
        for name, text in CORRUPT_PROFILE_TEXTS.items():
            with self.subTest(name=name):
                path = self.profiles_dir / f"{name}.json"
                path.write_text(text, encoding="utf-8")

                with self.assertRaises(WorkspaceError) as caught:
                    model.copy_to_profile(name, model.profile.event_list)

                self.assertIn(f"'{name}'", str(caught.exception))
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_copy_to_missing_profile_creates_it(self):
        model = self.make([rule("A")])

        model.copy_to_profile("New", model.profile.event_list)

        self.assertEqual([e.event_name for e in self.saved("New")], ["A"])

    def test_copy_to_profile_sorts_conditions_for_target(self):
        target_events = [signal("S2", priority=0), signal("S1", priority=1)]
        save_profile(self.profiles_dir, ProfileModel(name="T", event_list=target_events), name="T")
        model = self.make(
            [
                signal("S1", priority=0),
                signal("S2", priority=1),
                rule("R", conditions={"S1": True, "S2": False}),
            ]
        )
        r = model.profile.event_list[2]

        model.copy_to_profile("T", [r])

        copied = next(e for e in self.saved("T") if e.event_name == "R")
        self.assertEqual(list(copied.conditions), ["S2", "S1"])
        self.assertEqual(list(r.conditions), ["S1", "S2"])  # 원본은 그대로

    def test_counts_text(self):
        model = self.make([rule("a", key_to_enter="1"), rule("b"), signal("s")])

        self.assertEqual(model.counts_text(), "Actions 2 · States 1 · No key 1")


class TestEventEdits(ModelCase):
    def test_rename_event_updates_references(self):
        model = self.make([signal("A"), rule("B", conditions={"A": False})])
        a, b = model.profile.event_list

        self.assertEqual(model.rename_event(a, "  A2 "), "")

        self.assertEqual(a.event_name, "A2")
        self.assertEqual(b.conditions, {"A2": False})

    def test_rename_event_keeps_conditions_in_list_order(self):
        # 같은 priority의 상태는 이름순으로 보이므로 이름을 바꾸면 순서도 바뀐다.
        model = self.make(
            [signal("A"), signal("B"), rule("R", conditions={"A": True, "B": False})]
        )
        a, _b, r = model.profile.event_list

        self.assertEqual(model.rename_event(a, "C"), "")

        self.assertEqual(list(r.conditions), ["B", "C"])

    def test_rename_event_rejects_blank_and_duplicate(self):
        model = self.make([signal("A"), rule("B")])
        a, _b = model.profile.event_list

        self.assertEqual(model.rename_event(a, "  "), "Enter a name.")
        self.assertIn("already exists", model.rename_event(a, "B"))
        self.assertEqual(a.event_name, "A")

    def test_rename_of_event_outside_profile_is_ignored(self):
        """다른 프로필·되돌리기 전 객체의 이름 확정이 지금 프로필을 바꾸지 않는다."""
        model = self.make([signal("A"), rule("B", conditions={"A": True})])
        stale = signal("A")

        self.assertEqual(model.rename_event(stale, "C"), "")

        self.assertEqual(stale.event_name, "A")
        self.assertEqual(model.profile.event_list[1].conditions, {"A": True})

    def test_capture_of_event_outside_profile_is_ignored(self):
        model = self.make([captured("A")])
        stale = captured("A")

        model.clear_screen(stale)

        self.assertIsNone(model.undo_label)
        self.assertIsNotNone(stale.held_screenshot)

    def test_append_quick_event_only_into_open_quick(self):
        model = self.make([rule("1")], name="Quick")
        result = CaptureResult(
            position=(5, 6),
            capture_size=(5, 5),
            image=Image.new("RGB", (5, 5)),
            pixel=(1, 1),
            color=(0, 0, 0),
        )

        self.assertEqual(model.append_quick_event(result), "2")
        self.assertEqual(self.names(model), ["1", "2"])
        self.assertEqual(model.undo_label, "quick event")

        other = self.make([rule("x")], name="P")
        self.assertIsNone(other.append_quick_event(result))

    def test_condition_candidates_list_signals_first_and_mark_cycles(self):
        model = self.make(
            [rule("R", conditions={"S": True}), signal("S"), rule("Q", conditions={"R": True})]
        )
        r, s, q = model.profile.event_list

        candidates = model.condition_candidates(s)

        self.assertEqual([e.event_name for e, _ in candidates], ["Q", "R"])
        cycles = {e.event_name: cycle for e, cycle in candidates}
        self.assertEqual(cycles["R"], ["R", "S", "R"])
        self.assertIsNotNone(cycles["Q"])
        self.assertIs(model.condition_candidates(r)[0][0], q)

    def test_conditions_add_toggle_remove(self):
        model = self.make([signal("S"), rule("R")])
        _s, r = model.profile.event_list

        model.set_condition(r, "S", True)
        model.set_condition(r, "S", False)
        self.assertEqual(r.conditions, {"S": False})
        model.remove_condition(r, "S")
        self.assertEqual(r.conditions, {})

    def test_conditions_are_saved_in_list_order(self):
        model = self.make(
            [signal("S1", priority=0), signal("S2", priority=1), rule("R"), rule("Q")]
        )
        _s1, _s2, r, q = model.profile.event_list

        model.set_condition(r, "S2", True)
        model.set_condition(r, "S1", False)
        model.set_condition(q, "S2", False)
        model.set_condition(q, "S1", True)
        self.scheduler.fire()

        self.assertEqual(list(r.conditions), ["S1", "S2"])
        saved = {e.event_name: list(e.conditions.items()) for e in self.saved()}
        self.assertEqual(saved["R"], [("S1", False), ("S2", True)])
        self.assertEqual(saved["Q"], [("S1", True), ("S2", False)])

    def test_reordering_states_reorders_conditions(self):
        model = self.make(
            [
                signal("S1", priority=0),
                signal("S2", priority=1),
                rule("R", conditions={"S1": True, "S2": False}),
            ]
        )
        s1, s2, r = model.profile.event_list
        self.view.calls.clear()

        self.assertTrue(model.move_event(s2, s1))
        self.scheduler.fire()

        self.assertEqual(list(r.conditions), ["S2", "S1"])
        self.assertEqual(self.view.calls.count(("events", None)), 2)
        saved = {e.event_name: list(e.conditions) for e in self.saved()}
        self.assertEqual(saved["R"], ["S2", "S1"])

    def test_timing_validation(self):
        model = self.make([rule("R")])
        event = model.profile.event_list[0]

        self.assertFalse(model.set_event_timing(event, 10, None))
        self.assertIsNone(event.press_duration_ms)
        self.assertTrue(model.set_event_timing(event, 80, 40))
        self.assertEqual((event.press_duration_ms, event.randomization_ms), (80, 40))

    def test_cooldown_is_saved_and_blank_clears_it(self):
        model = self.make([rule("R")])
        event = model.profile.event_list[0]

        model.set_event_cooldown(event, 1500)
        self.scheduler.fire()
        self.assertEqual(self.saved()[0].cooldown_ms, 1500)

        model.set_event_cooldown(event, None)
        self.scheduler.fire()
        self.assertEqual(self.saved()[0].cooldown_ms, 0)

    def test_region_mode_clamps_to_capture(self):
        model = self.make([captured()])
        event = model.profile.event_list[0]

        model.set_match_mode(event, "region")
        model.set_region_size(event, 500, 500)

        self.assertEqual(event.match_mode, "region")
        self.assertLessEqual(event.region_size[0], 5)

    def test_runtime_toggle_settings_are_saved(self):
        model = self.make([rule("R", key_to_enter="1", runtime_toggle_member=True)])

        model.set_runtime_toggle(True, "f6")
        self.scheduler.fire()

        saved = load_profile(self.profiles_dir, "P", migrate=False)
        self.assertTrue(saved.runtime_toggle_enabled)
        self.assertEqual(saved.runtime_toggle_key, "F6")

    def test_runtime_toggle_without_members_is_a_save_error(self):
        model = self.make([rule("R", key_to_enter="1")])

        model.set_runtime_toggle(True, "F6")
        self.scheduler.fire()

        self.assertEqual(model.save_state, "error")
        self.assertIn("no selected events", model.save_detail)


class TestWaitAction(ModelCase):
    def test_wait_and_key_are_exclusive_and_saved(self):
        model = self.make([rule("A", key_to_enter="1")])
        event = model.profile.event_list[0]

        model.set_event_wait(event)
        self.scheduler.fire()
        self.assertTrue(self.saved()[0].wait_action)
        self.assertIsNone(self.saved()[0].key_to_enter)

        model.set_event_key(event, "2")
        self.scheduler.fire()
        self.assertFalse(self.saved()[0].wait_action)
        self.assertEqual(self.saved()[0].key_to_enter, "2")

    def test_choosing_blank_key_also_clears_wait(self):
        model = self.make([rule("A", wait_action=True)])
        event = model.profile.event_list[0]

        model.set_event_key(event, None)

        self.assertFalse(event.wait_action)
        self.assertEqual(len(self.scheduler.pending), 1)


class TestAutosave(ModelCase):
    def test_edit_schedules_one_debounced_save(self):
        model = self.make([rule("A", key_to_enter="1")])
        event = model.profile.event_list[0]

        model.set_event_key(event, "2")
        model.set_event_use(event, False)

        self.assertEqual(model.save_state, "saving")
        self.assertEqual(len(self.scheduler.pending), 1)
        self.assertEqual(self.scheduler.pending[0][0], AUTOSAVE_DELAY_MS)
        self.assertEqual(self.saved()[0].key_to_enter, "1")
        self.scheduler.fire()
        self.assertEqual(model.save_state, "saved")
        self.assertEqual(self.saved()[0].key_to_enter, "2")
        self.assertFalse(self.saved()[0].use_event)
        self.assertEqual(self.catalog_events[-1], None)

    def test_incomplete_events_are_saved(self):
        """정책 7: 키나 화면이 빠진 이벤트도 저장한다."""
        model = self.make()

        model.add_rule()
        self.scheduler.fire()

        saved = self.saved()
        self.assertEqual([e.event_name for e in saved], ["Action"])
        self.assertIsNone(saved[0].key_to_enter)

    def test_duplicate_names_are_not_saved(self):
        model = self.make()
        model.profile.event_list[:] = [rule("A"), rule("A")]

        model.set_event_key(model.profile.event_list[0], "1")
        self.scheduler.fire()

        self.assertEqual(model.save_state, "error")
        self.assertEqual(self.saved(), [])

    def test_unchanged_profile_is_not_rewritten(self):
        model = self.make([rule("A")])
        path = self.profiles_dir / "P.json"
        before = path.stat().st_mtime_ns
        path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        marker = path.stat().st_mtime_ns

        model.set_event_key(model.profile.event_list[0], None)  # no change
        self.assertTrue(model.flush())

        self.assertGreaterEqual(marker, before)
        self.assertEqual(path.stat().st_mtime_ns, marker)

    def test_flush_commits_pending_edits_first(self):
        model = self.make([rule("A")])
        event = model.profile.event_list[0]
        self.view.pending_commit = lambda: model.rename_event(event, "Typed")

        self.assertTrue(model.flush())

        self.assertEqual(self.saved()[0].event_name, "Typed")
        self.assertEqual(self.scheduler.pending, [])

    def test_switching_profiles_flushes_pending_edits(self):
        model = self.make([rule("A")])
        model.set_event_use(model.profile.event_list[0], False)

        self.assertTrue(model.open_profile("Quick"))

        self.assertFalse(self.saved()[0].use_event)
        self.assertEqual(model.prof_name, "Quick")

    def test_failed_flush_keeps_the_profile_open_and_reports(self):
        model = self.make()
        model.profile.event_list[:] = [rule("A"), rule("A")]

        self.assertFalse(model.open_profile("Quick"))
        self.assertFalse(model.close())

        self.assertEqual(model.prof_name, "P")
        self.assertEqual(len(self.view.errors), 2)

    def test_header_rename_moves_file_and_run_set_membership(self):
        upsert_run_set("Raid", ["P", "Quick"], self.run_sets_path)
        model = self.make()

        model.set_profile_name("P2")
        model.set_favorite(True)
        self.scheduler.fire()

        self.assertFalse((self.profiles_dir / "P.json").exists())
        self.assertTrue((self.profiles_dir / "P2.json").exists())
        self.assertEqual(get_run_set("Raid", self.run_sets_path), ["P2", "Quick"])
        self.assertEqual(self.catalog_events[-1], "P2")
        self.assertTrue(load_profile(self.profiles_dir, "P2").favorite)
        self.assertEqual(model.prof_name, "P2")

    def test_header_rename_is_blocked_while_running(self):
        model = self.make()
        self.running = True

        model.set_profile_name("P2")
        self.scheduler.fire()

        self.assertEqual(model.save_state, "error")
        self.assertTrue((self.profiles_dir / "P.json").exists())
        self.assertTrue(model.name_locked)

    def test_blank_header_name_keeps_old_name_until_flush(self):
        model = self.make([rule("A")])

        model.set_profile_name("  ")
        self.scheduler.fire()
        self.assertEqual(model.save_state, "saved")

        self.assertFalse(model.flush())
        self.assertIn("Enter profile name", self.view.errors[-1])

    def test_profile_name_problem(self):
        save_profile(self.profiles_dir, ProfileModel(name="Other"), name="Other")
        model = self.make()

        self.assertEqual(model.profile_name_problem(""), "Enter profile name")
        self.assertIn("already exists", model.profile_name_problem("Other"))
        self.assertEqual(model.profile_name_problem("P"), "")


class TestCatalog(ModelCase):
    def test_quick_cannot_be_renamed_or_deleted(self):
        """정책 4."""
        model = self.make(name="Quick")

        self.assertTrue(model.name_locked)
        with self.assertRaises(WorkspaceError):
            model.rename_profile("Quick", "Q2")
        with self.assertRaises(WorkspaceError):
            model.delete_profile("Quick")
        model.set_profile_name("Q2")
        self.scheduler.fire()
        self.assertEqual(model.save_state, "error")
        self.assertIn("Quick", list_profile_names(self.profiles_dir))

    def test_rename_and_delete_are_blocked_while_running(self):
        save_profile(self.profiles_dir, ProfileModel(name="X"), name="X")
        upsert_run_set("Raid", ["X"], self.run_sets_path)
        model = self.make()
        self.running = True

        for action in (
            lambda: model.rename_profile("X", "Y"),
            lambda: model.delete_profile("X"),
            lambda: model.rename_run_set_item("Raid", "R2"),
            lambda: model.delete_run_set_item("Raid"),
        ):
            with self.assertRaises(WorkspaceError):
                action()
        self.assertIn("X", list_profile_names(self.profiles_dir))
        self.assertEqual(list_run_set_names(self.run_sets_path), ["Raid"])

    def test_copy_rename_delete_other_profile(self):
        save_profile(self.profiles_dir, ProfileModel(name="X"), name="X")
        upsert_run_set("Raid", ["X"], self.run_sets_path)
        model = self.make()

        dst = model.copy_profile_item("X")
        self.assertEqual(dst, "X - Copy")
        model.rename_profile("X - Copy", "Y")
        self.assertIn("Y", list_profile_names(self.profiles_dir))
        self.assertEqual(self.catalog_events[-1], "Y")
        model.rename_profile("X", "X2")
        self.assertEqual(get_run_set("Raid", self.run_sets_path), ["X2"])
        model.delete_profile("Y")
        self.assertNotIn("Y", list_profile_names(self.profiles_dir))
        with self.assertRaises(WorkspaceError):
            model.rename_profile("X2", "P")

    def test_rename_current_profile_from_sidebar(self):
        model = self.make([rule("A")])

        model.rename_profile("P", "P3")

        self.assertEqual(model.prof_name, "P3")
        self.assertTrue((self.profiles_dir / "P3.json").exists())
        self.assertEqual(model.name_draft, "P3")

    def test_deleting_current_profile_opens_quick(self):
        model = self.make()

        model.delete_profile("P")

        self.assertEqual(model.prof_name, "Quick")
        self.assertNotIn("P", list_profile_names(self.profiles_dir))

    def test_toggle_favorite_of_current_profile_autosaves(self):
        model = self.make()

        model.toggle_favorite("P")
        self.scheduler.fire()

        self.assertTrue(load_profile(self.profiles_dir, "P").favorite)
        self.assertEqual(self.catalog_events[-1], "P")

    def test_toggle_favorite_refuses_unreadable_other_profile(self):
        model = self.make()
        for name, text in CORRUPT_PROFILE_TEXTS.items():
            with self.subTest(name=name):
                path = self.profiles_dir / f"{name}.json"
                path.write_text(text, encoding="utf-8")

                with self.assertRaises(ValueError):
                    model.toggle_favorite(name)

                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_new_profile_and_run_set(self):
        model = self.make()

        self.assertEqual(model.default_new_name("profile"), "New profile")
        model.new_profile("Fresh")
        self.assertEqual(model.current_item(), ("profile", "Fresh"))
        with self.assertRaises(WorkspaceError):
            model.new_profile("Fresh")
        model.new_run_set("Set")
        self.assertEqual(model.current_item(), ("run_set", "Set"))
        self.assertEqual(get_run_set("Set", self.run_sets_path), ["Fresh"])

    def test_run_set_members_and_rename_follow(self):
        upsert_run_set("Raid", ["P"], self.run_sets_path)
        model = self.make()
        self.assertTrue(model.open_run_set("Raid"))

        self.assertFalse(model.set_run_set_members([]))
        self.assertTrue(model.set_run_set_members(["Quick", "P"]))
        model.rename_current_run_set("Raid 2")

        self.assertEqual(get_run_set("Raid 2", self.run_sets_path), ["Quick", "P"])
        self.assertEqual(self.renamed_sets, [("Raid", "Raid 2")])
        self.assertEqual(model.current_item(), ("run_set", "Raid 2"))

    def test_deleting_open_run_set_returns_to_profile(self):
        upsert_run_set("Raid", ["P"], self.run_sets_path)
        model = self.make()
        model.open_run_set("Raid")

        model.delete_run_set_item("Raid")

        self.assertEqual(model.current_item(), ("profile", "P"))

    def test_open_item_falls_back_for_missing_targets(self):
        model = self.make()

        model.open_item("run_set", "Nope")
        self.assertEqual(model.current_item(), ("profile", "P"))
        model.open_item("profile", "Nope")
        self.assertEqual(model.current_item(), ("profile", "Quick"))

    def test_corrupt_profile_is_not_opened_and_stays_on_current(self):
        model = self.make([rule("A")])
        for name, text in CORRUPT_PROFILE_TEXTS.items():
            with self.subTest(name=name):
                path = self.profiles_dir / f"{name}.json"
                path.write_text(text, encoding="utf-8")
                self.view.calls.clear()

                self.assertFalse(model.open_profile(name))

                self.assertEqual(model.current_item(), ("profile", "P"))
                self.assertEqual(self.names(model), ["A"])
                self.assertIn(f"'{name}'", self.view.errors[-1])
                self.assertIn(("catalog", None), self.view.calls)
                self.scheduler.fire()
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_corrupt_profile_on_first_open_falls_back_to_quick(self):
        model = self.make(open_profile=False)
        path = self.profiles_dir / "broken.json"
        path.write_text("{not json", encoding="utf-8")

        self.assertTrue(model.open_profile("broken"))

        self.assertEqual(model.current_item(), ("profile", "Quick"))
        self.assertIn("'broken'", self.view.errors[-1])
        model.add_rule()
        self.scheduler.fire()
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_corrupt_quick_is_backed_up_and_recreated(self):
        model = self.make(open_profile=False)
        quick = self.profiles_dir / "Quick.json"
        quick.write_text("{not json", encoding="utf-8")

        self.assertTrue(model.open_profile("Quick"))

        self.assertEqual(model.current_item(), ("profile", "Quick"))
        self.assertEqual(self.names(model), [])
        (backup,) = self.profiles_dir.glob("Quick.json.broken-*")
        self.assertEqual(backup.read_text(encoding="utf-8"), "{not json")
        self.assertIn(backup.name, self.view.errors[-1])
        self.assertNotIn("Quick.json.broken", " ".join(model.all_profiles()))



def gauge(name="HP", cells=10, **kwargs):
    fields = dict(
        match_mode="gauge",
        latest_position=(100, 50),
        clicked_position=(0, 0),
        held_screenshot=Image.new("RGB", (5, 5), (200, 0, 0)),
        ref_pixel_value=(200, 0, 0),
        gauge_end_position=(190, 50),
        gauge_cells=cells,
    )
    fields.update(kwargs)
    return signal(name, **fields)


class TestGauge(ModelCase):
    def test_add_gauge_from_first_cell_capture(self):
        model = self.make([rule("A")])

        event = model.add_gauge("", capture_result(), model.next_gauge_name())

        self.assertEqual(event.event_name, "Gauge")
        self.assertTrue(event.is_gauge())
        self.assertFalse(event.execute_action)
        self.assertEqual(event.ref_pixel_value, (0, 0, 255))
        self.assertIsNone(event.gauge_end_position)
        self.assertEqual(model.undo_label, "add gauge")

    def test_last_cell_capture_is_undoable_absolute_position(self):
        model = self.make([gauge(gauge_end_position=None)])
        hp = model.profile.event_list[0]

        model.set_gauge_end_point(hp, (53, 63))

        self.assertEqual(hp.gauge_end_position, (53, 63))
        self.assertEqual(model.undo_label, "last cell")
        model.set_gauge_end_point(hp, (54, 63), warning="looks wrong")
        self.assertEqual(hp.gauge_end_position, (54, 63))  # 경고해도 적용한다
        self.assertEqual(self.view.statuses[-1], "looks wrong")
        model.undo()
        self.assertTrue(model.undo())
        self.assertIsNone(model.profile.event_list[0].gauge_end_position)

    def test_cells_and_drop_are_clamped(self):
        model = self.make([gauge()])
        hp = model.profile.event_list[0]

        model.set_gauge_cells(hp, 1)
        self.assertEqual(hp.gauge_cells, 2)
        model.set_gauge_drop(hp, 5, 0)
        self.assertEqual((hp.gauge_drop_window_ms, hp.gauge_drop_cells), (100, 1))
        self.scheduler.fire()
        self.assertEqual(self.saved()[0].gauge_cells, 2)

    def test_gauge_stays_state_and_gauge_mode(self):
        model = self.make([gauge()])
        hp = model.profile.event_list[0]

        model.set_event_kind(hp, True)
        model.set_match_mode(hp, "region")
        model.clear_screen(hp)

        self.assertFalse(hp.execute_action)
        self.assertTrue(hp.is_gauge())
        self.assertIsNone(hp.latest_position)

    def test_gauge_conditions_add_set_remove(self):
        model = self.make([gauge(), gauge("MP", cells=5), rule("Potion")])
        _hp, _mp, potion = model.profile.event_list

        self.assertEqual(
            [e.event_name for e in model.gauge_condition_candidates(potion)], ["HP", "MP"]
        )
        model.add_gauge_condition(potion, "HP")
        self.assertEqual(potion.gauge_conditions, {"HP": GaugeCondition(max_cells=3)})
        self.assertEqual([e.event_name for e in model.gauge_condition_candidates(potion)], ["MP"])

        self.assertTrue(
            model.set_gauge_condition(potion, "HP", GaugeCondition(min_cells=4, max_cells=6))
        )
        self.assertFalse(model.set_gauge_condition(potion, "HP", GaugeCondition()))
        self.assertFalse(
            model.set_gauge_condition(potion, "HP", GaugeCondition(min_cells=7, max_cells=6))
        )
        self.assertEqual(potion.gauge_conditions["HP"], GaugeCondition(min_cells=4, max_cells=6))
        self.assertEqual(
            model.gauge_condition_rows(potion),
            [("HP", GaugeCondition(min_cells=4, max_cells=6), 10)],
        )
        self.scheduler.fire()
        saved = {e.event_name: e for e in self.saved()}
        self.assertEqual(saved["Potion"].gauge_conditions, potion.gauge_conditions)

        model.remove_gauge_condition(potion, "HP")
        self.assertEqual(potion.gauge_conditions, {})

    def test_gauges_are_not_bool_condition_targets(self):
        model = self.make([gauge(), signal("S"), rule("A")])
        hp, s, a = model.profile.event_list

        self.assertEqual([e.event_name for e, _ in model.condition_candidates(a)], ["S"])
        self.assertEqual(model.condition_candidates(hp), [])
        self.assertEqual(model.gauge_condition_candidates(hp), [])
        self.assertNotIn("HP", model.bulk_condition_candidates([a]))
        model.bulk_set_condition("S", True, [hp, a])
        self.assertEqual((hp.conditions, a.conditions), ({}, {"S": True}))
        model.cycle_condition(a, "HP")
        self.assertNotIn("HP", a.conditions)
        model.add_gauge_condition(a, "S")  # 게이지가 아니면 넣지 않는다
        self.assertEqual(a.gauge_conditions, {})

    def test_rename_and_delete_follow_gauge_references(self):
        model = self.make(
            [gauge(), rule("Potion", gauge_conditions={"HP": GaugeCondition(max_cells=3)})]
        )
        hp, potion = model.profile.event_list

        self.assertEqual(model.rename_event(hp, "Life"), "")
        self.assertIn("Life", potion.gauge_conditions)
        model.delete_events([hp])
        self.assertEqual(potion.gauge_conditions, {})
        model.undo()
        self.assertIn("Life", model.profile.event_list[1].gauge_conditions)

    def test_missing_gauge_row_has_no_cells(self):
        model = self.make([rule("Potion", gauge_conditions={"Gone": GaugeCondition(max_cells=3)})])
        (potion,) = model.profile.event_list

        self.assertEqual(model.gauge_condition_rows(potion), [("Gone", GaugeCondition(max_cells=3), None)])

    def test_conditions_and_gauge_conditions_follow_list_order_and_update_on_reorder(self):
        g_hp = gauge("상태 - 내 체력", priority=0)
        g_mp = gauge("상태 - 내 마나", priority=1)
        g_enemy = gauge("상태 - 적 체력", priority=2)
        s_dist = signal("거리 - 5", priority=3)
        s_cast = signal("상태 - 시전 중", priority=4)
        a = rule(
            "A",
            conditions={"상태 - 시전 중": False, "거리 - 5": True},
            gauge_conditions={
                "없음 10": GaugeCondition(max_cells=1),
                "상태 - 적 체력": GaugeCondition(max_cells=3),
                "없음 2": GaugeCondition(max_cells=1),
                "상태 - 내 마나": GaugeCondition(min_cells=2),
                "상태 - 내 체력": GaugeCondition(max_cells=5),
            },
        )
        b = rule(
            "B",
            conditions={"거리 - 5": True, "상태 - 시전 중": False},
            gauge_conditions={
                "상태 - 내 체력": GaugeCondition(max_cells=5),
                "상태 - 내 마나": GaugeCondition(min_cells=2),
                "상태 - 적 체력": GaugeCondition(max_cells=3),
                "없음 2": GaugeCondition(max_cells=1),
                "없음 10": GaugeCondition(max_cells=1),
            },
        )
        model = self.make([g_hp, g_mp, g_enemy, s_dist, s_cast, a, b])
        by_name = {e.event_name: e for e in model.profile.event_list}
        g_hp, g_enemy = by_name["상태 - 내 체력"], by_name["상태 - 적 체력"]
        a, b = by_name["A"], by_name["B"]

        expected_gauges = [
            "상태 - 내 체력",
            "상태 - 내 마나",
            "상태 - 적 체력",
            "없음 2",
            "없음 10",
        ]
        self.assertEqual([n for n, _, _ in model.gauge_condition_rows(a)], expected_gauges)
        self.assertEqual([n for n, _, _ in model.gauge_condition_rows(b)], expected_gauges)
        self.assertEqual([n for n, _ in model.condition_rows(a)], ["거리 - 5", "상태 - 시전 중"])
        self.assertEqual([n for n, _ in model.condition_rows(b)], ["거리 - 5", "상태 - 시전 중"])

        # 상태 목록에서 순서를 바꾸면 이미 설정된 이벤트의 표시 순서도 즉시 따라간다.
        saved_keys_before = list(a.gauge_conditions.keys())
        self.assertTrue(model.move_event(g_enemy, g_hp))
        reordered_gauges = [
            "상태 - 적 체력",
            "상태 - 내 체력",
            "상태 - 내 마나",
            "없음 2",
            "없음 10",
        ]
        self.assertEqual([n for n, _, _ in model.gauge_condition_rows(a)], reordered_gauges)
        self.assertEqual([n for n, _, _ in model.gauge_condition_rows(b)], reordered_gauges)
        # 저장된 dict 순서는 불필요하게 변경하지 않는다.
        self.assertEqual(list(a.gauge_conditions.keys()), saved_keys_before)

    def test_cells_change_rescales_conditions_in_one_undo_step(self):
        model = self.make(
            [
                gauge(),
                rule("Potion", gauge_conditions={"HP": GaugeCondition(max_cells=3)}),
                rule("Heal", gauge_conditions={"HP": GaugeCondition(min_cells=4, max_cells=6)}),
            ]
        )
        hp, potion, heal = model.profile.event_list

        model.set_gauge_cells(hp, 9)
        model.set_gauge_cells(hp, 8)
        model.set_gauge_cells(hp, 5)
        self.assertEqual(potion.gauge_conditions["HP"], GaugeCondition(max_cells=1))
        self.assertEqual(heal.gauge_conditions["HP"], GaugeCondition(min_cells=2, max_cells=3))
        self.assertIn("same ratio", self.view.statuses[-1])
        # 연달아 바꿔도 처음 값에서 계산하므로 되돌아오면 원래 값이다.
        model.set_gauge_cells(hp, 10)
        self.assertEqual(potion.gauge_conditions["HP"], GaugeCondition(max_cells=3))
        model.set_gauge_cells(hp, 5)
        self.assertEqual(model.undo_label, "cells")
        self.assertTrue(model.undo())
        self.assertIsNone(model.undo_label)
        hp, potion, _heal = model.profile.event_list
        self.assertEqual((hp.gauge_cells, potion.gauge_conditions["HP"].max_cells), (10, 3))

    def test_cells_streak_breaks_after_another_edit(self):
        model = self.make(
            [gauge(), rule("Potion", gauge_conditions={"HP": GaugeCondition(max_cells=3)})]
        )
        hp, potion = model.profile.event_list
        model.set_gauge_cells(hp, 5)
        model.set_gauge_condition(potion, "HP", GaugeCondition(max_cells=2))
        model.set_gauge_cells(hp, 10)
        self.assertEqual(potion.gauge_conditions["HP"], GaugeCondition(max_cells=4))

    def test_cells_change_clamps_drop_cells_from_streak_base(self):
        model = self.make([gauge(gauge_drop_cells=5)])
        (hp,) = model.profile.event_list
        model.set_gauge_cells(hp, 3)
        self.assertEqual(hp.gauge_drop_cells, 3)
        model.set_gauge_cells(hp, 10)  # 같은 연속 변경: 처음 값(5)으로 돌아온다
        self.assertEqual(hp.gauge_drop_cells, 5)

    def test_noop_edit_does_not_break_cells_streak(self):
        model = self.make(
            [gauge(), rule("Potion", gauge_conditions={"HP": GaugeCondition(max_cells=3)})]
        )
        hp, potion = model.profile.event_list
        model.set_gauge_cells(hp, 4)
        model.apply_target(potion)  # 바뀐 것이 없어 되돌리기 지점을 지운다
        model.set_gauge_cells(hp, 10)
        self.assertEqual(potion.gauge_conditions["HP"], GaugeCondition(max_cells=3))
        self.assertEqual(model.undo_label, "cells")
        model.undo()
        self.assertIsNone(model.undo_label)

    def test_empty_color_capture_and_clear_are_undoable(self):
        model = self.make([gauge()])
        (hp,) = model.profile.event_list

        model.set_gauge_empty_color(hp, (200, 0, 0))
        self.assertIsNone(hp.gauge_empty_value)
        self.assertIn("empty color can't be the fill color", self.view.statuses[-1])

        model.set_gauge_empty_color(hp, (60, 60, 60))
        self.assertEqual(hp.gauge_empty_value, (60, 60, 60))
        self.assertEqual(model.undo_label, "empty color")
        model.clear_gauge_empty(hp)
        self.assertIsNone(hp.gauge_empty_value)
        model.undo()
        self.assertEqual(model.profile.event_list[0].gauge_empty_value, (60, 60, 60))

    def test_probe_failure_still_reports_back(self):
        import threading
        from unittest.mock import patch

        model = self.make([gauge()])
        (hp,) = model.profile.event_list
        done = threading.Event()
        received = []
        with patch(
            "app.presenters.workspace_gauge.run_gauge_probe", side_effect=RuntimeError("boom")
        ):
            model.probe_gauge(hp, lambda p: (received.append(p), done.set()))
            self.assertTrue(done.wait(2))
        self.assertEqual(received[0].error, "capture")

    def test_probe_gauge_runs_off_thread_with_event_settings(self):
        import threading
        from unittest.mock import patch

        from app.engine.gauge_probe import GaugeProbe

        model = self.make([gauge(cells=4, gauge_empty_value=(60, 60, 60)), signal("S")])
        hp, s = model.profile.event_list
        done = threading.Event()
        received = []
        result = GaugeProbe(value=2)
        with patch(
            "app.presenters.workspace_gauge.run_gauge_probe", return_value=result
        ) as run:
            self.assertTrue(model.probe_gauge(hp, lambda p: (received.append(p), done.set())))
            self.assertTrue(done.wait(2))
        request = run.call_args.args[0]
        self.assertEqual(request.points, ((100, 50), (130, 50), (160, 50), (190, 50)))
        self.assertEqual((request.fill_rgb, request.empty_rgb), ((200, 0, 0), (60, 60, 60)))
        self.assertEqual(received, [result])
        self.assertFalse(model.probe_gauge(s, received.append))

    def test_gauges_never_join_the_hotkey_set(self):
        model = self.make([gauge(), rule("A")])
        hp, a = model.profile.event_list

        model.bulk("toggle", True, [hp, a])
        model.set_event_toggle_member(hp, True)

        self.assertEqual((hp.runtime_toggle_member, a.runtime_toggle_member), (False, True))

    def test_apply_target_skips_gauges(self):
        model = self.make([captured("S"), gauge()])
        s, hp = model.profile.event_list
        hp.latest_position = s.latest_position

        self.assertEqual(model.apply_target(s), 0)
        self.assertTrue(hp.is_gauge())
        self.assertEqual(model.apply_target(hp), 0)


class TestAuditWorkspaceRegressions(ModelCase):
    def test_hexparty_guards_across_bulk_cycle_and_gauge_conditions(self):
        hp = EventModel(event_name="HPGrid", execute_action=False, match_mode="hexparty")
        g = gauge()
        a = rule("A")
        model = self.make([hp, g, a])
        hp, _g, a = model.profile.event_list

        model.bulk("toggle", True, [hp, a])
        self.assertFalse(hp.runtime_toggle_member)
        self.assertTrue(a.runtime_toggle_member)

        self.assertNotIn("HPGrid", model.bulk_condition_candidates([a]))
        model.bulk_set_condition("HPGrid", True, [a])
        self.assertNotIn("HPGrid", a.conditions)
        model.bulk_set_condition("A", True, [hp])
        self.assertEqual(hp.conditions, {})

        model.cycle_condition(hp, "A")
        self.assertEqual(hp.conditions, {})
        model.cycle_condition(a, "HPGrid")
        self.assertNotIn("HPGrid", a.conditions)

        self.assertEqual(model.gauge_condition_candidates(hp), [])
        model.add_gauge_condition(hp, "HP")
        self.assertEqual(hp.gauge_conditions, {})

    def test_set_gauge_drop_clamps_to_gauge_cells(self):
        g = gauge(cells=5)
        model = self.make([g])
        g = model.profile.event_list[0]
        model.set_gauge_drop(g, 1000, 10)
        self.assertEqual(g.gauge_drop_cells, 5)

    def test_glance_update_clears_stale_held_screenshot(self):
        from app.domain.glance import DetectedGlanceGauge
        from app.presenters.workspace_glance import GlanceImportPlan

        g = gauge("Mana", cells=5, held_screenshot=Image.new("RGB", (10, 10), (1, 2, 3)))
        model = self.make([g])
        g = model.profile.event_list[0]
        self.assertIsNotNone(g.held_screenshot)
        det = DetectedGlanceGauge(
            sync_id=1,
            row_key="row1",
            default_name="Mana",
            row_rect=(10, 20, 100, 10),
            start_position=(10, 25),
            end_position=(100, 25),
            cells=5,
            fill_rgb=(0, 100, 255),
            empty_rgb=(30, 30, 30),
            verified=True,
        )
        model.apply_glance_import([GlanceImportPlan(detected=det, target_name="Mana")])
        self.assertIsNone(g.held_screenshot)

    def test_case_only_profile_rename_succeeds(self):
        save_profile(self.profiles_dir, ProfileModel(name="hero", event_list=[]), name="hero")
        model = self.make([], name="hero")
        model.set_profile_name("Hero")
        self.assertTrue(model.flush())
        self.assertEqual(model.prof_name, "Hero")
        self.assertEqual(load_profile(self.profiles_dir, "Hero", migrate=False).name, "Hero")


if __name__ == "__main__":
    unittest.main(verbosity=2)
