"""한 실행 사이클의 판정: 조건 체인 해석, 그룹 우선순위, 실행 중복 제거.

lock·asyncio·OS 호출 없이 입력만으로 결과가 정해진다. processor가 캡처로 얻은
raw 매칭 상태와 상태 스냅숏을 넘기고, 결과로 유효 상태와 실행할 동작을 받는다.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from app.domain.gauge import gauge_condition_matches, gauge_condition_text
from app.domain.glance_strip import GlanceStripSnapshot
from app.domain.hexparty import HexPartySnapshot, HistoryEntry
from app.domain.source_extensions import is_source_extension_mode
from app.engine.image_frame import pixel_from_object
from app.engine.source_extensions import (
    ENGINE_SOURCE_EXTENSIONS,
    ExtensionCycleState,
    build_extension_states,
)
from app.utils.i18n import txt

if TYPE_CHECKING:
    from app.engine.event_compiler import EventData

TraceStatus = Literal["fired", "blocked"]


@dataclass(frozen=True)
class EventTrace:
    """한 사이클에서 동작 이벤트 1건의 판정 결과와 탈락 사유."""

    name: str
    status: TraceStatus
    reason: str = ""


def _short_name(name: str) -> str:
    return name.split("/", 1)[-1]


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


def first_failed_gauge_condition(
    evt: EventData,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
) -> str | None:
    for gauge_name, condition in (evt.get("gconds") or {}).items():
        value = gauge_values.get(gauge_name)
        if gauge_condition_matches(
            condition,
            value,
            gauge_dropping.get(gauge_name, False),
        ):
            continue
        short = _short_name(gauge_name)
        if value is None:
            return f"{short}: {txt('not detected', '미감지')}"
        return f"{short}={value} ({gauge_condition_text('', condition).strip()})"
    return None


def _resolve_effective_states_impl(
    events: list[EventData],
    match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    extension_states: Mapping[str, ExtensionCycleState],
    now: float = 0.0,
    action_selections_out: dict[tuple[str, str], object] | None = None,
    reasons_out: dict[str, str] | None = None,
) -> dict[str, bool]:
    events_by_name = {evt["name"]: evt for evt in events}
    resolved: dict[str, bool] = {}
    visiting: set[str] = set()

    def resolve(name: str) -> bool:
        if name in resolved:
            return resolved[name]
        if name in visiting:
            # 편집기에서 순환을 막지만, 방어적으로 False 처리
            if reasons_out is not None:
                reasons_out[name] = txt("condition cycle", "조건 순환")
            return False

        evt = events_by_name.get(name)
        if not evt:
            return base_states.get(name, False)

        if evt.get("runtime_toggle_member") and not runtime_toggle_active:
            resolved[name] = False
            if reasons_out is not None:
                reasons_out[name] = txt("hotkey set OFF", "단축키 묶음 꺼짐")
            return False

        if not match_states.get(name, False):
            resolved[name] = False
            if reasons_out is not None:
                reasons_out[name] = txt("screen mismatch", "화면 불일치")
            return False

        visiting.add(name)
        for cond_name, expected in evt["conds"].items():
            cond_evt = events_by_name.get(cond_name)
            if cond_evt is not None and (
                cond_evt.get("mode") == "gauge"
                or is_source_extension_mode(cond_evt.get("mode"))
            ):
                # 게이지·확장 소스는 전용 조건으로만 판정한다. bool 조건으로 걸리면
                # '읽힘 여부'가 되어 !소스가 못 읽을 때 참이 되므로 거짓으로 둔다.
                visiting.discard(name)
                resolved[name] = False
                if reasons_out is not None:
                    reasons_out[name] = txt(
                        "{name}: typed condition required",
                        "{name}: 전용 조건 필요",
                        name=_short_name(cond_name),
                    )
                return False
            if cond_name in events_by_name:
                cond_value = resolve(cond_name)
            else:
                cond_value = base_states.get(cond_name, False)

            if cond_value != expected:
                visiting.discard(name)
                resolved[name] = False
                if reasons_out is not None:
                    short = _short_name(cond_name)
                    reasons_out[name] = (
                        txt("{name} OFF", "{name} 꺼짐", name=short)
                        if expected
                        else txt("{name} ON", "{name} 켜짐", name=short)
                    )
                return False

        visiting.discard(name)
        if not gauge_conditions_match(evt, gauge_values, gauge_dropping):
            resolved[name] = False
            if reasons_out is not None:
                reasons_out[name] = (
                    first_failed_gauge_condition(evt, gauge_values, gauge_dropping)
                    or txt("gauge mismatch", "게이지 불일치")
                )
            return False
        for ext in ENGINE_SOURCE_EXTENSIONS:
            ext_state = extension_states.get(ext.mode)
            if not ext.conditions_match(evt, ext_state, now):
                resolved[name] = False
                if reasons_out is not None:
                    reasons_out[name] = (
                        ext.first_failed_condition(evt, ext_state, now) or ""
                    )
                return False
            ok, selection = ext.select_action_target(
                evt, events_by_name, ext_state, now
            )
            if not ok:
                resolved[name] = False
                if reasons_out is not None:
                    reasons_out[name] = ext.action_failure_reason(
                        evt, events_by_name, ext_state, now
                    )
                return False
            if selection is not None and action_selections_out is not None:
                action_selections_out[(ext.mode, name)] = selection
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
    extension_states: Mapping[str, ExtensionCycleState] | None = None,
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
    ext_states = build_extension_states(
        extension_states=extension_states,
        hexparty_snapshots=hexparty_snapshots,
        hexparty_histories=hexparty_histories,
        hexparty_unit_cooling=hexparty_unit_cooling,
        glance_strip_snapshots=glance_strip_snapshots,
    )
    return _resolve_effective_states_impl(
        events,
        match_states,
        base_states,
        runtime_toggle_active=runtime_toggle_active,
        gauge_values=gauge_values,
        gauge_dropping=gauge_dropping,
        extension_states=ext_states,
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
    ext_sig = tuple(ext.signature_part(evt) for ext in ENGINE_SOURCE_EXTENSIONS)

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
        ext_sig,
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


def _decide_cycle_impl(
    events: list[EventData],
    capture_match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    cooling: Collection[str] = frozenset(),
    extension_states: Mapping[str, ExtensionCycleState] | None = None,
    hexparty_snapshots: Mapping[str, HexPartySnapshot] | None = None,
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
    | None = None,
    hexparty_unit_cooling: Mapping[str, Collection[str]] | None = None,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot] | None = None,
    now: float = 0.0,
    collect_trace: bool = False,
) -> tuple[dict[str, bool], list[EventData], list[EventTrace]]:
    match_states = dict(capture_match_states)
    for evt in events:
        if evt.get("screenless"):
            match_states[evt["name"]] = True
    ext_states = build_extension_states(
        extension_states=extension_states,
        hexparty_snapshots=hexparty_snapshots,
        hexparty_histories=hexparty_histories,
        hexparty_unit_cooling=hexparty_unit_cooling,
        glance_strip_snapshots=glance_strip_snapshots,
    )
    action_selections: dict[tuple[str, str], object] = {}
    reasons: dict[str, str] | None = {} if collect_trace else None
    states = _resolve_effective_states_impl(
        events,
        match_states,
        base_states,
        runtime_toggle_active=runtime_toggle_active,
        gauge_values=gauge_values,
        gauge_dropping=gauge_dropping,
        extension_states=ext_states,
        now=now,
        action_selections_out=action_selections,
        reasons_out=reasons,
    )
    events_by_name = {evt["name"]: evt for evt in events}
    executable: list[EventData] = []
    post_reasons: dict[str, str] = {}
    for evt in events:
        name = evt["name"]
        if not evt["exec"] or not states.get(name, False):
            continue
        if name in cooling:
            if collect_trace:
                post_reasons[name] = txt("cooldown", "쿨다운 중")
            continue
        resolved_evt: EventData | None = evt
        for ext in ENGINE_SOURCE_EXTENSIONS:
            if resolved_evt is None:
                break
            resolved_evt = ext.resolve_action(
                resolved_evt,
                events_by_name,
                ext_states.get(ext.mode),
                now,
                selection=action_selections.get((ext.mode, name)),
            )
        if resolved_evt is not None:
            executable.append(resolved_evt)
        elif collect_trace:
            post_reasons[name] = txt("no mapped key", "실행 키 없음")

    prioritized = select_by_group_priority(executable)
    if collect_trace:
        winners_by_group = {
            evt["group"]: evt["name"] for evt in prioritized if evt["group"]
        }
        for evt in executable:
            group = evt["group"]
            if group and winners_by_group.get(group) != evt["name"]:
                winner = winners_by_group[group]
                post_reasons[evt["name"]] = txt(
                    "yielded to {winner}",
                    "우선순위 밀림 ({winner})",
                    winner=_short_name(winner),
                )

    final_events: list[EventData] = []
    if collect_trace:
        seen_sigs: dict[tuple[object, ...], str] = {}
        for evt in prioritized:
            sig = event_execution_signature(evt)
            keeper = seen_sigs.get(sig)
            if keeper is not None:
                post_reasons[evt["name"]] = txt(
                    "duplicate of {keeper}",
                    "중복 생략 ({keeper})",
                    keeper=_short_name(keeper),
                )
                continue
            seen_sigs[sig] = evt["name"]
            final_events.append(evt)
    else:
        final_events = dedupe_events_for_execution(prioritized)

    traces: list[EventTrace] = []
    if collect_trace:
        final_by_name = {evt["name"]: evt for evt in final_events}
        for evt in events:
            if not evt["exec"]:
                continue
            name = evt["name"]
            if not states.get(name, False):
                traces.append(
                    EventTrace(
                        name=name,
                        status="blocked",
                        reason=(reasons or {}).get(name, ""),
                    )
                )
            elif name in post_reasons:
                traces.append(
                    EventTrace(name=name, status="blocked", reason=post_reasons[name])
                )
            elif (final_evt := final_by_name.get(name)) is not None:
                if final_evt.get("wait"):
                    traces.append(
                        EventTrace(
                            name=name,
                            status="fired",
                            reason=txt("wait action", "대기 동작"),
                        )
                    )
                elif not final_evt.get("key"):
                    traces.append(
                        EventTrace(
                            name=name,
                            status="blocked",
                            reason=txt("unsupported key", "지원하지 않는 키"),
                        )
                    )
                else:
                    traces.append(EventTrace(name=name, status="fired"))
    return states, final_events, traces


def decide_cycle(
    events: list[EventData],
    capture_match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    cooling: Collection[str] = frozenset(),
    extension_states: Mapping[str, ExtensionCycleState] | None = None,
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
    states, final_events, _traces = _decide_cycle_impl(
        events,
        capture_match_states,
        base_states,
        runtime_toggle_active=runtime_toggle_active,
        gauge_values=gauge_values,
        gauge_dropping=gauge_dropping,
        cooling=cooling,
        extension_states=extension_states,
        hexparty_snapshots=hexparty_snapshots,
        hexparty_histories=hexparty_histories,
        hexparty_unit_cooling=hexparty_unit_cooling,
        glance_strip_snapshots=glance_strip_snapshots,
        now=now,
        collect_trace=False,
    )
    return states, final_events


def decide_cycle_with_trace(
    events: list[EventData],
    capture_match_states: Mapping[str, bool],
    base_states: Mapping[str, bool],
    *,
    runtime_toggle_active: bool,
    gauge_values: Mapping[str, int | None],
    gauge_dropping: Mapping[str, bool],
    cooling: Collection[str] = frozenset(),
    extension_states: Mapping[str, ExtensionCycleState] | None = None,
    hexparty_snapshots: Mapping[str, HexPartySnapshot] | None = None,
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
    | None = None,
    hexparty_unit_cooling: Mapping[str, Collection[str]] | None = None,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot] | None = None,
    now: float = 0.0,
) -> tuple[dict[str, bool], list[EventData], list[EventTrace]]:
    """`decide_cycle`과 동일한 판정 결과에 동작별 실행·탈락 사유를 덧붙여 반환한다."""
    return _decide_cycle_impl(
        events,
        capture_match_states,
        base_states,
        runtime_toggle_active=runtime_toggle_active,
        gauge_values=gauge_values,
        gauge_dropping=gauge_dropping,
        cooling=cooling,
        extension_states=extension_states,
        hexparty_snapshots=hexparty_snapshots,
        hexparty_histories=hexparty_histories,
        hexparty_unit_cooling=hexparty_unit_cooling,
        glance_strip_snapshots=glance_strip_snapshots,
        now=now,
        collect_trace=True,
    )
