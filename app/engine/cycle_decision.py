"""한 실행 사이클의 판정: 조건 체인 해석, 그룹 우선순위, 실행 중복 제거.

lock·asyncio·OS 호출 없이 입력만으로 결과가 정해진다. processor가 캡처로 얻은
raw 매칭 상태와 상태 스냅숏을 넘기고, 결과로 유효 상태와 실행할 동작을 받는다.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING

from app.domain.gauge import gauge_condition_matches
from app.domain.glance_strip import (
    GlanceStripSnapshot,
    glance_strip_condition_matches,
)
from app.domain.hexparty import (
    HEXPARTY_UNITS,
    HexPartySnapshot,
    HistoryEntry,
    evaluate_hexparty_action,
    hexparty_condition_matches,
)
from app.engine.image_frame import pixel_from_object

if TYPE_CHECKING:
    from app.engine.processor import EventData


def gauge_conditions_match(
    evt: EventData,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
) -> bool:
    for gauge_name, condition in (evt.get("gconds") or {}).items():
        if not gauge_condition_matches(
            condition,
            gauge_values.get(gauge_name),
            gauge_dropping.get(gauge_name, False),
        ):
            return False
    return True


def hexparty_conditions_match(
    evt: EventData,
    hexparty_snapshots: Mapping[str, HexPartySnapshot],
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]],
    now: float,
) -> bool:
    for cond in evt.get("hp_conds") or ():
        snap = hexparty_snapshots.get(cond.source)
        hist = hexparty_histories.get(cond.source, {})
        if not hexparty_condition_matches(cond, snap, hist, now):
            return False
    return True


def glance_strip_conditions_match(
    evt: EventData,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot],
) -> bool:
    for cond in evt.get("gs_conds") or ():
        snap = glance_strip_snapshots.get(cond.source)
        if not glance_strip_condition_matches(cond, snap):
            return False
    return True


def _unmapped_hexparty_units(
    evt: EventData, sources_by_name: Mapping[str, EventData]
) -> frozenset[str]:
    """키 매핑이 없어 실행할 수 없는 HexParty 유닛 집합."""
    hp_action = evt.get("hp_action")
    if hp_action is None:
        return frozenset()
    if hp_action.binding_mode == "target_then_skill":
        if not evt.get("key"):
            return frozenset(HEXPARTY_UNITS)
        src = sources_by_name.get(hp_action.source)
        target_keys = src.get("hp_target_keys", {}) if src is not None else {}
        return frozenset(u for u in HEXPARTY_UNITS if not target_keys.get(u))
    unit_key_map = evt.get("hp_unit_keys") or {}
    return frozenset(u for u in HEXPARTY_UNITS if not unit_key_map.get(u))


def _resolve_effective_states_impl(
    events: list[EventData],
    match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    hexparty_snapshots: Mapping[str, HexPartySnapshot] | None = None,
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
    | None = None,
    hexparty_unit_cooling: Mapping[str, Collection[str]] | None = None,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot] | None = None,
    now: float = 0.0,
    selected_units_out: dict[str, str] | None = None,
) -> dict[str, bool]:
    events_by_name = {evt["name"]: evt for evt in events}
    sources_by_name = {
        evt["name"]: evt for evt in events if evt.get("mode") == "hexparty"
    }
    resolved: dict[str, bool] = {}
    visiting: set[str] = set()
    hp_snaps = hexparty_snapshots or {}
    hp_hists = hexparty_histories or {}
    hp_unit_cool = hexparty_unit_cooling or {}
    gs_snaps = glance_strip_snapshots or {}

    def resolve(name: str) -> bool:
        if name in resolved:
            return resolved[name]
        if name in visiting:
            # 편집기에서 순환을 막지만, 방어적으로 False 처리
            return False

        evt = events_by_name.get(name)
        if not evt:
            return base_states.get(name, False)

        if evt.get("runtime_toggle_member") and not runtime_toggle_active:
            resolved[name] = False
            return False

        if not match_states.get(name, False):
            resolved[name] = False
            return False

        visiting.add(name)
        for cond_name, expected in evt["conds"].items():
            cond_evt = events_by_name.get(cond_name)
            if cond_evt is not None and cond_evt.get("mode") in (
                "gauge",
                "hexparty",
                "glance_strip",
            ):
                # 게이지·HexParty는 전용 조건으로만 판정한다. bool 조건으로 걸리면
                # '읽힘 여부'가 되어 !게이지가 못 읽을 때 참이 되므로 거짓으로 둔다.
                visiting.discard(name)
                resolved[name] = False
                return False
            if cond_name in events_by_name:
                cond_value = resolve(cond_name)
            else:
                cond_value = base_states.get(cond_name, False)

            if cond_value != expected:
                visiting.discard(name)
                resolved[name] = False
                return False

        visiting.discard(name)
        if not gauge_conditions_match(evt, gauge_values, gauge_dropping):
            resolved[name] = False
            return False
        if not hexparty_conditions_match(evt, hp_snaps, hp_hists, now):
            resolved[name] = False
            return False
        if not glance_strip_conditions_match(evt, gs_snaps):
            resolved[name] = False
            return False
        hp_action = evt.get("hp_action")
        if hp_action is not None:
            blocked = set(hp_unit_cool.get(name, ())) | _unmapped_hexparty_units(
                evt, sources_by_name
            )
            target_unit = evaluate_hexparty_action(
                hp_action,
                hp_snaps.get(hp_action.source),
                hp_hists.get(hp_action.source, {}),
                now,
                blocked_units=blocked,
            )
            if target_unit is None:
                resolved[name] = False
                return False
            if selected_units_out is not None:
                selected_units_out[name] = target_unit
        resolved[name] = True
        return True

    for evt_name in events_by_name:
        resolve(evt_name)

    return resolved


def resolve_effective_states(
    events: list[EventData],
    match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    hexparty_snapshots: Mapping[str, HexPartySnapshot] | None = None,
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
    | None = None,
    hexparty_unit_cooling: Mapping[str, Collection[str]] | None = None,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot] | None = None,
    now: float = 0.0,
) -> dict[str, bool]:
    """
    조건 체인을 포함한 '실제 활성 상태' 계산.
    - raw match가 False면 비활성
    - raw match가 True여도 조건 불일치면 비활성
    - 같은 루프 내 이벤트 조건은 재귀적으로 해석(엄격 체인)
    - 이번 이벤트 목록에 없는 조건 이름은 base_states(이전 상태)로 판정
    """
    return _resolve_effective_states_impl(
        events,
        match_states,
        base_states,
        runtime_toggle_active=runtime_toggle_active,
        gauge_values=gauge_values,
        gauge_dropping=gauge_dropping,
        hexparty_snapshots=hexparty_snapshots,
        hexparty_histories=hexparty_histories,
        hexparty_unit_cooling=hexparty_unit_cooling,
        glance_strip_snapshots=glance_strip_snapshots,
        now=now,
    )


def select_by_group_priority(events: list[EventData]) -> list[EventData]:
    """그룹마다 (priority, name)이 가장 작은 이벤트 하나와 그룹 없는 이벤트 전부."""
    groups: dict[str, list[EventData]] = {}
    no_group: list[EventData] = []

    for evt in events:
        if evt["group"]:
            groups.setdefault(evt["group"], []).append(evt)
        else:
            no_group.append(evt)

    final_events = [
        min(
            grp_evts,
            key=lambda e: (e["priority"], str(e.get("name") or "").strip()),
        )
        for grp_evts in groups.values()
    ]
    final_events.extend(no_group)

    return final_events


def event_execution_signature(evt: EventData) -> tuple[object, ...]:
    """실행 직전 dedupe에 사용할 서명(동일 입력만 병합)."""
    mode = evt.get("mode")
    if mode == "region":
        checkpoints = tuple(
            (
                tuple(pt.get("pos", (None, None))),
                pixel_from_object(pt.get("color")),
            )
            for pt in evt.get("check_points", [])
        )
        match_sig: tuple[object, ...] = (
            "region",
            evt.get("region_w"),
            evt.get("region_h"),
            checkpoints,
        )
    else:
        ref = evt.get("ref_bgr")
        ref_bgr = pixel_from_object(ref) if ref is not None else None
        match_sig = ("pixel", ref_bgr)

    conds = evt.get("conds", {})
    cond_sig = tuple(sorted((str(k), bool(v)) for k, v in conds.items()))
    gauge_sig = tuple(sorted((evt.get("gconds") or {}).items()))
    hp_cond_sig = tuple(evt.get("hp_conds") or ())
    hp_action_sig = evt.get("hp_action")
    hp_unit_keys_sig = tuple(sorted((evt.get("hp_unit_keys") or {}).items()))
    gs_cond_sig = tuple(evt.get("gs_conds") or ())

    return (
        evt.get("center_x"),
        evt.get("center_y"),
        match_sig,
        evt.get("invert", False),
        evt.get("key"),
        evt.get("target_key"),
        evt.get("dur"),
        evt.get("rand"),
        evt.get("cooldown_s"),
        evt.get("group"),
        evt.get("priority"),
        cond_sig,
        gauge_sig,
        hp_cond_sig,
        hp_action_sig,
        hp_unit_keys_sig,
        gs_cond_sig,
    )


def dedupe_events_for_execution(events: list[EventData]) -> list[EventData]:
    seen: set[tuple[object, ...]] = set()
    deduped: list[EventData] = []
    for evt in events:
        signature = event_execution_signature(evt)
        if signature in seen:
            continue
        seen.add(signature)
        deduped.append(evt)
    return deduped


def _resolve_dynamic_hexparty_key(
    evt: EventData,
    sources_by_name: Mapping[str, EventData],
    hp_snaps: Mapping[str, HexPartySnapshot],
    hp_hists: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]],
    now: float,
    *,
    blocked_units: Collection[str] = (),
    preselected_unit: str | None = None,
) -> EventData | None:
    hp_action = evt.get("hp_action")
    if hp_action is None:
        return evt
    unit = preselected_unit
    if unit is None:
        blocked = set(blocked_units) | _unmapped_hexparty_units(evt, sources_by_name)
        unit = evaluate_hexparty_action(
            hp_action,
            hp_snaps.get(hp_action.source),
            hp_hists.get(hp_action.source, {}),
            now,
            blocked_units=blocked,
        )
    if unit is None:
        return None
    resolved_evt: EventData = dict(evt)  # type: ignore[assignment]
    resolved_evt["hp_selected_unit"] = unit
    if hp_action.binding_mode == "target_then_skill":
        src = sources_by_name.get(hp_action.source)
        target_keys = src.get("hp_target_keys", {}) if src is not None else {}
        tkey = target_keys.get(unit)
        if not tkey or not evt.get("key"):
            return None
        resolved_evt["target_key"] = tkey
        resolved_evt["target_delay_s"] = (
            src.get("hp_target_delay_s", 0.04) if src is not None else 0.04
        )
        return resolved_evt
    unit_key_map = evt.get("hp_unit_keys") or {}
    ukey = unit_key_map.get(unit)
    if not ukey:
        return None
    resolved_evt["key"] = ukey
    return resolved_evt


def decide_cycle(
    events: list[EventData],
    capture_match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    cooling: Collection[str] = frozenset(),
    hexparty_snapshots: Mapping[str, HexPartySnapshot] | None = None,
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
    | None = None,
    hexparty_unit_cooling: Mapping[str, Collection[str]] | None = None,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot] | None = None,
    now: float = 0.0,
) -> tuple[dict[str, bool], list[EventData]]:
    """한 사이클의 (유효 상태, 키를 실행할 동작).

    화면 없는 이벤트는 raw match를 True로 두고 조건만으로 판정한다. 상태
    (exec=False)는 조건에만 쓰이고, 동작만 그룹 우선순위와 중복 제거를 거친다.
    쿨다운 중인 동작(cooling)은 유효 상태는 그대로 두고 실행 후보에서만 빠져,
    같은 그룹의 다음 순위가 대신 실행될 수 있다.
    """
    match_states = dict(capture_match_states)
    for evt in events:
        if evt.get("screenless"):
            match_states[evt["name"]] = True
    hp_snaps = hexparty_snapshots or {}
    hp_hists = hexparty_histories or {}
    hp_unit_cool = hexparty_unit_cooling or {}
    gs_snaps = glance_strip_snapshots or {}
    selected_units: dict[str, str] = {}
    states = _resolve_effective_states_impl(
        events,
        match_states,
        base_states,
        runtime_toggle_active=runtime_toggle_active,
        gauge_values=gauge_values,
        gauge_dropping=gauge_dropping,
        hexparty_snapshots=hp_snaps,
        hexparty_histories=hp_hists,
        hexparty_unit_cooling=hp_unit_cool,
        glance_strip_snapshots=gs_snaps,
        now=now,
        selected_units_out=selected_units,
    )
    sources_by_name = {
        evt["name"]: evt for evt in events if evt.get("mode") == "hexparty"
    }
    executable: list[EventData] = []
    for evt in events:
        if (
            evt["exec"]
            and states.get(evt["name"], False)
            and evt["name"] not in cooling
        ):
            resolved_evt = _resolve_dynamic_hexparty_key(
                evt,
                sources_by_name,
                hp_snaps,
                hp_hists,
                now,
                blocked_units=hp_unit_cool.get(evt["name"], ()),
                preselected_unit=selected_units.get(evt["name"]),
            )
            if resolved_evt is not None:
                executable.append(resolved_evt)
    return states, dedupe_events_for_execution(select_by_group_priority(executable))
