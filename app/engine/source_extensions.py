"""엔진 계층 정적 소스 확장 레지스트리 및 런타임 어댑터(`glance_strip`, `hexparty`).

컴파일·캡처 그룹 경계·조건 판정·동적 대상 선택·실행 시점 상태 관리를
한 모듈에 모아 `event_compiler`, `cycle_decision`, `processor`의 반복 분기를 없앤다.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, TypeAlias

from loguru import logger

from app.domain.glance_strip import (
    GLANCE_STRIP_NUMERIC_FIELDS,
    GLANCE_STRIP_STATE_FIELDS,
    GlanceStripSnapshot,
    decode_glance_strip_grid,
    glance_strip_capture_bounds,
    glance_strip_condition_matches,
    glance_strip_condition_text,
    glance_strip_field_label,
    glance_strip_numeric_value,
    glance_strip_value_label,
)
from app.domain.hexparty import (
    HEXPARTY_DELTA_WINDOW_MAX_MS,
    HEXPARTY_UNITS,
    HexPartySnapshot,
    HistoryEntry,
    Position,
    decode_hexparty_grid,
    evaluate_hexparty_action,
    hexparty_capture_bounds,
    hexparty_condition_matches,
    hexparty_condition_text,
)
from app.domain.models import EventModel
from app.domain.source_extensions import ExtensionMode
from app.engine.glance_strip_probe import (
    locate_glance_strip_on_screen,
    probe_glance_strip_at,
)
from app.engine.hexparty_probe import locate_hexparty_on_screen, probe_hexparty_at
from app.engine.image_frame import ImageFrame
from app.engine.modification_keys import normalize_key_name
from app.engine.screen_probe import frame_rgb_sampler
from app.utils.i18n import txt

if TYPE_CHECKING:
    from app.engine.event_compiler import (
        EventData,
        GlanceStripReading,
        HexPartyReading,
    )


def _short_name(name: str) -> str:
    return name.split("/", 1)[-1]


# ------------------------------------------------------------------
# 사이클 판정용 확장 상태 계약
# ------------------------------------------------------------------


@dataclass(frozen=True)
class GlanceStripCycleState:
    snapshots: Mapping[str, GlanceStripSnapshot] = field(default_factory=lambda: {})


@dataclass(frozen=True)
class HexPartyCycleState:
    snapshots: Mapping[str, HexPartySnapshot] = field(default_factory=lambda: {})
    histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]] = field(
        default_factory=lambda: {}
    )
    unit_cooling: Mapping[str, Collection[str]] = field(default_factory=lambda: {})


ExtensionCycleState: TypeAlias = GlanceStripCycleState | HexPartyCycleState


def build_extension_states(
    *,
    extension_states: Mapping[str, ExtensionCycleState] | None = None,
    hexparty_snapshots: Mapping[str, HexPartySnapshot] | None = None,
    hexparty_histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
    | None = None,
    hexparty_unit_cooling: Mapping[str, Collection[str]] | None = None,
    glance_strip_snapshots: Mapping[str, GlanceStripSnapshot] | None = None,
) -> dict[str, ExtensionCycleState]:
    """기존 개별 keyword 인자를 확장 상태 맵으로 변환한다."""
    states: dict[str, ExtensionCycleState] = (
        dict(extension_states) if extension_states is not None else {}
    )
    if "glance_strip" not in states and glance_strip_snapshots is not None:
        states["glance_strip"] = GlanceStripCycleState(
            snapshots=glance_strip_snapshots
        )
    if "hexparty" not in states and (
        hexparty_snapshots is not None
        or hexparty_histories is not None
        or hexparty_unit_cooling is not None
    ):
        states["hexparty"] = HexPartyCycleState(
            snapshots=hexparty_snapshots or {},
            histories=hexparty_histories or {},
            unit_cooling=hexparty_unit_cooling or {},
        )
    return states


# ------------------------------------------------------------------
# 공통 자동 탐색 헬퍼
# ------------------------------------------------------------------


class _ProbeResultLike(Protocol):
    @property
    def top_left(self) -> Position | None: ...

    @property
    def bottom_right(self) -> Position | None: ...

    @property
    def ok(self) -> bool: ...


def _locate_grid_sources(
    events_data: list[EventData],
    *,
    mode: ExtensionMode,
    label: str,
    bounds: Position,
    should_stop: Callable[[], bool],
    get_bounds: Callable[[EventData], tuple[Position | None, Position | None]],
    set_bounds: Callable[[EventData, Position, Position], None],
    probe_at: Callable[[Position, Position, Position], _ProbeResultLike],
    locate_on_screen: Callable[[Position], _ProbeResultLike],
) -> bool:
    """실행 시작 시 좌표가 없거나 마커가 맞지 않으면 1회 전체 화면 자동 탐색."""
    if should_stop():
        return False
    source_events = [evt for evt in events_data if evt.get("mode") == mode]
    if not source_events:
        return False
    changed = False
    cached_locate: tuple[Position, Position] | None = None
    locate_attempted = False
    for evt in source_events:
        if should_stop():
            return False
        tl, br = get_bounds(evt)
        if tl is not None and br is not None:
            if probe_at(tl, br, bounds).ok:
                continue
        if should_stop():
            return False
        if not locate_attempted:
            locate_attempted = True
            res = locate_on_screen(bounds)
            if res.ok and res.top_left is not None and res.bottom_right is not None:
                cached_locate = (res.top_left, res.bottom_right)
        if cached_locate is not None:
            new_tl, new_br = cached_locate
            set_bounds(evt, new_tl, new_br)
            changed = True
            logger.info(f"{label} '{evt['name']}' auto-located at {new_tl}..{new_br}")
        else:
            logger.warning(f"{label} '{evt['name']}' sync marker not found at start")
    return changed


# ------------------------------------------------------------------
# 프로세서 런타임 어댑터
# ------------------------------------------------------------------


class SourceExtensionRuntime(Protocol):
    """processor가 확장별 상태·탐색·읽기·커밋·쿨다운을 위임하는 경계."""

    mode: ExtensionMode

    def has_sources(self, events_data: list[EventData]) -> bool: ...

    def locate_sources(
        self,
        events_data: list[EventData],
        *,
        bounds: Position,
        should_stop: Callable[[], bool],
    ) -> bool: ...

    def begin_capture(self) -> None: ...

    def discard_pending(self) -> None: ...

    def read_frame(self, img: ImageFrame, evt: EventData) -> bool: ...

    def commit_readings(self, events_data: list[EventData], now: float) -> None: ...

    def cycle_state(self, now: float) -> ExtensionCycleState: ...

    def on_action_executed(
        self, evt: EventData, *, clock: Callable[[], float]
    ) -> None: ...


class GlanceStripRuntime:
    mode: ExtensionMode = "glance_strip"

    def __init__(
        self,
        *,
        on_values: Callable[[list[GlanceStripReading]], None] | None = None,
    ) -> None:
        self.snapshots: dict[str, GlanceStripSnapshot] = {}
        self._pending: dict[str, GlanceStripSnapshot] = {}
        self._emitted: list[GlanceStripReading] | None = None
        self._on_values = on_values

    def has_sources(self, events_data: list[EventData]) -> bool:
        return any(evt.get("mode") == self.mode for evt in events_data)

    def locate_sources(
        self,
        events_data: list[EventData],
        *,
        bounds: Position,
        should_stop: Callable[[], bool],
    ) -> bool:
        def set_bounds(evt: EventData, new_tl: Position, new_br: Position) -> None:
            left, top, width, height = glance_strip_capture_bounds(new_tl, new_br)
            evt["gs_top_left"] = new_tl
            evt["gs_bottom_right"] = new_br
            evt["center_x"] = left
            evt["center_y"] = top
            evt["region_w"] = width
            evt["region_h"] = height

        return _locate_grid_sources(
            events_data,
            mode=self.mode,
            label="Glance Strip",
            bounds=bounds,
            should_stop=should_stop,
            get_bounds=lambda evt: (
                evt.get("gs_top_left"),
                evt.get("gs_bottom_right"),
            ),
            set_bounds=set_bounds,
            probe_at=lambda tl, br, b: probe_glance_strip_at(tl, br, b, timeout_s=0.6),
            locate_on_screen=lambda b: locate_glance_strip_on_screen(b, timeout_s=1.0),
        )

    def begin_capture(self) -> None:
        self._pending = {}

    def discard_pending(self) -> None:
        self._pending = {}

    def read_frame(self, img: ImageFrame, evt: EventData) -> bool:
        tl = evt.get("gs_top_left")
        br = evt.get("gs_bottom_right")
        if tl is None or br is None:
            snap = GlanceStripSnapshot(valid=False)
        else:
            origin_x = evt["center_x"] - evt["rel_x"]
            origin_y = evt["center_y"] - evt["rel_y"]
            snap = decode_glance_strip_grid(
                frame_rgb_sampler(img, origin_x, origin_y), tl, br
            )
        self._pending[evt["name"]] = snap
        return snap.valid

    def commit_readings(self, events_data: list[EventData], now: float) -> None:
        pending, self._pending = self._pending, {}
        if pending:
            self.snapshots.update(pending)
        if self._on_values is None:
            return
        sources = [
            evt["name"] for evt in events_data if evt.get("mode") == self.mode
        ]
        if not sources:
            return
        readings: list[GlanceStripReading] = [
            (name, self.snapshots.get(name, GlanceStripSnapshot(valid=False)))
            for name in sources
        ]
        if readings == self._emitted:
            return
        self._emitted = readings
        try:
            self._on_values(readings)
        except Exception as exc:
            logger.debug(f"GlanceStrip value callback failed: {exc}")

    def cycle_state(self, now: float) -> ExtensionCycleState:
        return GlanceStripCycleState(snapshots=self.snapshots)

    def on_action_executed(
        self, evt: EventData, *, clock: Callable[[], float]
    ) -> None:
        return None


class HexPartyRuntime:
    mode: ExtensionMode = "hexparty"

    def __init__(
        self,
        *,
        on_values: Callable[[list[HexPartyReading]], None] | None = None,
    ) -> None:
        self.snapshots: dict[str, HexPartySnapshot] = {}
        self._history: dict[
            str, dict[tuple[str, str], deque[tuple[float, int]]]
        ] = {}
        self._pending: dict[str, HexPartySnapshot] = {}
        self._emitted: list[HexPartyReading] | None = None
        self._unit_cooldown_until: dict[tuple[str, str], float] = {}
        self._on_values = on_values

    def has_sources(self, events_data: list[EventData]) -> bool:
        return any(evt.get("mode") == self.mode for evt in events_data)

    def locate_sources(
        self,
        events_data: list[EventData],
        *,
        bounds: Position,
        should_stop: Callable[[], bool],
    ) -> bool:
        def set_bounds(evt: EventData, new_tl: Position, new_br: Position) -> None:
            left, top, width, height = hexparty_capture_bounds(
                new_tl, new_br, include_power=True
            )
            evt["hp_top_left"] = new_tl
            evt["hp_bottom_right"] = new_br
            evt["center_x"] = left
            evt["center_y"] = top
            evt["region_w"] = width
            evt["region_h"] = height

        return _locate_grid_sources(
            events_data,
            mode=self.mode,
            label="HexParty",
            bounds=bounds,
            should_stop=should_stop,
            get_bounds=lambda evt: (
                evt.get("hp_top_left"),
                evt.get("hp_bottom_right"),
            ),
            set_bounds=set_bounds,
            probe_at=lambda tl, br, b: probe_hexparty_at(tl, br, b, timeout_s=0.6),
            locate_on_screen=lambda b: locate_hexparty_on_screen(b, timeout_s=1.0),
        )

    def begin_capture(self) -> None:
        self._pending = {}

    def discard_pending(self) -> None:
        self._pending = {}

    def read_frame(self, img: ImageFrame, evt: EventData) -> bool:
        tl = evt.get("hp_top_left")
        br = evt.get("hp_bottom_right")
        if tl is None or br is None:
            snap = HexPartySnapshot(valid=False)
        else:
            origin_x = evt["center_x"] - evt["rel_x"]
            origin_y = evt["center_y"] - evt["rel_y"]
            snap = decode_hexparty_grid(
                frame_rgb_sampler(img, origin_x, origin_y), tl, br
            )
        self._pending[evt["name"]] = snap
        return snap.valid

    def commit_readings(self, events_data: list[EventData], now: float) -> None:
        pending, self._pending = self._pending, {}
        sources = {
            evt["name"]: evt for evt in events_data if evt.get("mode") == self.mode
        }
        if not sources:
            return
        max_window_s = HEXPARTY_DELTA_WINDOW_MAX_MS / 1000.0
        for name, snap in pending.items():
            if name not in sources:
                continue
            self.snapshots[name] = snap
            if not snap.valid:
                continue
            src_hist = self._history.setdefault(name, {})
            for unit, reading in snap.units.items():
                if reading.status in ("dead", "absent"):
                    src_hist.pop((unit, "health"), None)
                    src_hist.pop((unit, "power"), None)
                    continue
                if reading.status != "ok":
                    continue
                for metric, val in (
                    ("health", reading.hp_pct),
                    ("power", reading.mp_pct),
                ):
                    if val is None:
                        continue
                    hist = src_hist.setdefault((unit, metric), deque())
                    hist.append((now, val))
                    cutoff = now - max_window_s
                    while hist and hist[0][0] < cutoff:
                        hist.popleft()
        self._emit_values(sources)

    def _emit_values(self, sources: dict[str, EventData]) -> None:
        if self._on_values is None:
            return
        readings: list[HexPartyReading] = [
            (
                name,
                self.snapshots.get(name, HexPartySnapshot(valid=False)),
            )
            for name in sources
        ]
        if readings == self._emitted:
            return
        self._emitted = readings
        try:
            self._on_values(readings)
        except Exception as exc:
            logger.debug(f"HexParty value callback failed: {exc}")

    def cycle_state(self, now: float) -> ExtensionCycleState:
        unit_cooling: dict[str, set[str]] = {}
        for (evt_name, unit), until in self._unit_cooldown_until.items():
            if until > now:
                unit_cooling.setdefault(evt_name, set()).add(unit)
        return HexPartyCycleState(
            snapshots=self.snapshots,
            histories=self._history,
            unit_cooling=unit_cooling,
        )

    def on_action_executed(
        self, evt: EventData, *, clock: Callable[[], float]
    ) -> None:
        hp_action = evt.get("hp_action")
        selected_unit = evt.get("hp_selected_unit")
        if (
            hp_action is not None
            and hp_action.unit_cooldown_ms > 0
            and selected_unit
        ):
            self._unit_cooldown_until[(evt["name"], selected_unit)] = (
                clock() + hp_action.unit_cooldown_ms / 1000.0
            )


# ------------------------------------------------------------------
# 정적 엔진 확장 디스크립터
# ------------------------------------------------------------------


class EngineSourceExtension(Protocol):
    mode: ExtensionMode

    def compile_source(
        self, event: EventModel, key_codes: dict[str, int]
    ) -> EventData: ...

    def populate_event_data(
        self,
        evt_data: EventData,
        event: EventModel,
        key_codes: dict[str, int],
        warn_unsupported: Callable[[str, str], None] | None = None,
    ) -> None: ...

    def has_capture_bounds(self, evt: EventData) -> bool: ...

    def signature_part(self, evt: EventData) -> tuple[object, ...]: ...

    def conditions_match(
        self, evt: EventData, state: ExtensionCycleState | None, now: float
    ) -> bool: ...

    def first_failed_condition(
        self, evt: EventData, state: ExtensionCycleState | None, now: float
    ) -> str | None: ...

    def select_action_target(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
    ) -> tuple[bool, object | None]: ...

    def action_failure_reason(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
    ) -> str: ...

    def resolve_action(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
        selection: object | None = None,
    ) -> EventData | None: ...


def _event_top_left(event: EventModel) -> Position | None:
    if event.latest_position is None or event.clicked_position is None:
        return None
    return (
        event.latest_position[0] + event.clicked_position[0],
        event.latest_position[1] + event.clicked_position[1],
    )


def _normalize_hexparty_unit_keys(
    event: EventModel,
    key_codes: dict[str, int],
    warn_unsupported: Callable[[str, str], None] | None = None,
) -> dict[str, str]:
    if event.hexparty_action is None:
        return {}
    out: dict[str, str] = {}
    for unit, raw_key in event.hexparty_action.unit_key_map().items():
        norm = normalize_key_name(key_codes, raw_key)
        if norm is not None:
            out[unit] = norm
        elif raw_key.strip() and warn_unsupported is not None:
            warn_unsupported(event.event_name or "Unknown", raw_key.strip())
    return out


def _hexparty_source(
    events_by_name: Mapping[str, EventData], name: str
) -> EventData | None:
    src = events_by_name.get(name)
    if src is not None and src.get("mode") == "hexparty":
        return src
    return None


def _unmapped_hexparty_units(
    evt: EventData, events_by_name: Mapping[str, EventData]
) -> frozenset[str]:
    hp_action = evt.get("hp_action")
    if hp_action is None:
        return frozenset()
    if hp_action.binding_mode == "target_then_skill":
        if not evt.get("key"):
            return frozenset(HEXPARTY_UNITS)
        src = _hexparty_source(events_by_name, hp_action.source)
        target_keys = src.get("hp_target_keys", {}) if src is not None else {}
        return frozenset(u for u in HEXPARTY_UNITS if not target_keys.get(u))
    unit_key_map = evt.get("hp_unit_keys") or {}
    return frozenset(u for u in HEXPARTY_UNITS if not unit_key_map.get(u))


class _GlanceStripEngineExtension:
    mode: ExtensionMode = "glance_strip"

    def compile_source(
        self, event: EventModel, key_codes: dict[str, int]
    ) -> EventData:
        top_left = _event_top_left(event)
        bottom_right = event.glance_strip_end_position
        if top_left is not None and bottom_right is not None:
            left, top, width, height = glance_strip_capture_bounds(
                top_left, bottom_right
            )
        else:
            left, top, width, height = 0, 0, 1, 1
        return {
            "name": event.event_name or "Unknown",
            "mode": self.mode,
            "invert": False,
            "key": None,
            "center_x": left,
            "center_y": top,
            "dur": None,
            "rand": None,
            "exec": False,
            "group": None,
            "priority": event.priority,
            "conds": {},
            "gconds": {},
            "runtime_toggle_member": False,
            "wait": False,
            "region_w": width,
            "region_h": height,
            "rel_x": 0,
            "rel_y": 0,
            "gs_top_left": top_left,
            "gs_bottom_right": bottom_right,
        }

    def populate_event_data(
        self,
        evt_data: EventData,
        event: EventModel,
        key_codes: dict[str, int],
        warn_unsupported: Callable[[str, str], None] | None = None,
    ) -> None:
        evt_data["gs_conds"] = list(event.glance_strip_conditions)

    def has_capture_bounds(self, evt: EventData) -> bool:
        return (
            evt.get("gs_top_left") is not None
            and evt.get("gs_bottom_right") is not None
        )

    def signature_part(self, evt: EventData) -> tuple[object, ...]:
        return (tuple(evt.get("gs_conds") or ()),)

    def conditions_match(
        self, evt: EventData, state: ExtensionCycleState | None, now: float
    ) -> bool:
        conds = evt.get("gs_conds") or ()
        if not conds:
            return True
        snapshots: Mapping[str, GlanceStripSnapshot] = (
            state.snapshots if isinstance(state, GlanceStripCycleState) else {}
        )
        for cond in conds:
            if not glance_strip_condition_matches(cond, snapshots.get(cond.source)):
                return False
        return True

    def first_failed_condition(
        self, evt: EventData, state: ExtensionCycleState | None, now: float
    ) -> str | None:
        conds = evt.get("gs_conds") or ()
        if not conds:
            return None
        snapshots: Mapping[str, GlanceStripSnapshot] = (
            state.snapshots if isinstance(state, GlanceStripCycleState) else {}
        )
        for cond in conds:
            snap = snapshots.get(cond.source)
            if glance_strip_condition_matches(cond, snap):
                continue
            if snap is None or not snap.valid:
                return f"{_short_name(cond.source)}: {txt('not detected', '미감지')}"
            label = glance_strip_field_label(cond.field)
            if cond.field in GLANCE_STRIP_STATE_FIELDS:
                actual = snap.states.get(cond.field, "unknown")
                if actual == "unknown":
                    return f"{label}: {txt('unknown', '알 수 없음')}"
                actual_lbl = glance_strip_value_label(cond.field, actual)
                return f"{label}={actual_lbl} ({glance_strip_condition_text(cond)})"
            if cond.field in GLANCE_STRIP_NUMERIC_FIELDS:
                val = glance_strip_numeric_value(snap, cond.field)
                if val is None:
                    return f"{label}: {txt('unreadable', '읽기 불가')}"
                unit = "" if cond.field == "combo" else "%"
                return f"{label}={val}{unit} ({glance_strip_condition_text(cond)})"
            return glance_strip_condition_text(cond)
        return None

    def select_action_target(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
    ) -> tuple[bool, object | None]:
        return (True, None)

    def action_failure_reason(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
    ) -> str:
        return ""

    def resolve_action(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
        selection: object | None = None,
    ) -> EventData | None:
        return evt


class _HexPartyEngineExtension:
    mode: ExtensionMode = "hexparty"

    def compile_source(
        self, event: EventModel, key_codes: dict[str, int]
    ) -> EventData:
        top_left = _event_top_left(event)
        bottom_right = event.hexparty_end_position
        if top_left is not None and bottom_right is not None:
            left, top, width, height = hexparty_capture_bounds(
                top_left, bottom_right, include_power=True
            )
        else:
            left, top, width, height = 0, 0, 1, 1
        target_keys: dict[str, str] = {}
        for unit, raw_key in (event.hexparty_target_keys or {}).items():
            if unit not in HEXPARTY_UNITS or not raw_key:
                continue
            norm = normalize_key_name(key_codes, raw_key)
            if norm is not None:
                target_keys[unit] = norm
        return {
            "name": event.event_name or "Unknown",
            "mode": self.mode,
            "invert": False,
            "key": None,
            "center_x": left,
            "center_y": top,
            "dur": None,
            "rand": None,
            "exec": False,
            "group": None,
            "priority": event.priority,
            "conds": {},
            "gconds": {},
            "runtime_toggle_member": False,
            "wait": False,
            "region_w": width,
            "region_h": height,
            "rel_x": 0,
            "rel_y": 0,
            "hp_top_left": top_left,
            "hp_bottom_right": bottom_right,
            "hp_target_keys": target_keys,
            "hp_target_delay_s": (
                max(0, int(event.hexparty_target_delay_ms or 0)) / 1000.0
            ),
        }

    def populate_event_data(
        self,
        evt_data: EventData,
        event: EventModel,
        key_codes: dict[str, int],
        warn_unsupported: Callable[[str, str], None] | None = None,
    ) -> None:
        evt_data["hp_conds"] = list(event.hexparty_conditions)
        evt_data["hp_action"] = event.hexparty_action
        evt_data["hp_unit_keys"] = _normalize_hexparty_unit_keys(
            event, key_codes, warn_unsupported
        )

    def has_capture_bounds(self, evt: EventData) -> bool:
        return (
            evt.get("hp_top_left") is not None
            and evt.get("hp_bottom_right") is not None
        )

    def signature_part(self, evt: EventData) -> tuple[object, ...]:
        return (
            tuple(evt.get("hp_conds") or ()),
            evt.get("hp_action"),
            tuple(sorted((evt.get("hp_unit_keys") or {}).items())),
        )

    def conditions_match(
        self, evt: EventData, state: ExtensionCycleState | None, now: float
    ) -> bool:
        conds = evt.get("hp_conds") or ()
        if not conds:
            return True
        snapshots: Mapping[str, HexPartySnapshot]
        histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
        if isinstance(state, HexPartyCycleState):
            snapshots = state.snapshots
            histories = state.histories
        else:
            snapshots = {}
            histories = {}
        for cond in conds:
            if not hexparty_condition_matches(
                cond,
                snapshots.get(cond.source),
                histories.get(cond.source, {}),
                now,
            ):
                return False
        return True

    def first_failed_condition(
        self, evt: EventData, state: ExtensionCycleState | None, now: float
    ) -> str | None:
        conds = evt.get("hp_conds") or ()
        if not conds:
            return None
        snapshots: Mapping[str, HexPartySnapshot]
        histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
        if isinstance(state, HexPartyCycleState):
            snapshots = state.snapshots
            histories = state.histories
        else:
            snapshots = {}
            histories = {}
        for cond in conds:
            snap = snapshots.get(cond.source)
            hist = histories.get(cond.source, {})
            if hexparty_condition_matches(cond, snap, hist, now):
                continue
            src = _short_name(cond.source)
            if snap is None or not snap.valid:
                return f"{src}: {txt('not detected', '미감지')}"
            return f"{src}: {hexparty_condition_text(cond)}"
        return None

    def select_action_target(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
    ) -> tuple[bool, object | None]:
        hp_action = evt.get("hp_action")
        if hp_action is None:
            return (True, None)
        snapshots: Mapping[str, HexPartySnapshot]
        histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
        unit_cooling: Mapping[str, Collection[str]]
        if isinstance(state, HexPartyCycleState):
            snapshots = state.snapshots
            histories = state.histories
            unit_cooling = state.unit_cooling
        else:
            snapshots = {}
            histories = {}
            unit_cooling = {}
        blocked = set(unit_cooling.get(evt["name"], ())) | _unmapped_hexparty_units(
            evt, events_by_name
        )
        target_unit = evaluate_hexparty_action(
            hp_action,
            snapshots.get(hp_action.source),
            histories.get(hp_action.source, {}),
            now,
            blocked_units=blocked,
        )
        if target_unit is None:
            return (False, None)
        return (True, target_unit)

    def action_failure_reason(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
    ) -> str:
        hp_action = evt.get("hp_action")
        if hp_action is None:
            return ""
        snapshots: Mapping[str, HexPartySnapshot]
        histories: Mapping[str, Mapping[tuple[str, str], Sequence[HistoryEntry]]]
        unit_cooling: Mapping[str, Collection[str]]
        if isinstance(state, HexPartyCycleState):
            snapshots = state.snapshots
            histories = state.histories
            unit_cooling = state.unit_cooling
        else:
            snapshots = {}
            histories = {}
            unit_cooling = {}
        snap = snapshots.get(hp_action.source)
        if snap is None or not snap.valid:
            return f"{_short_name(hp_action.source)}: {txt('not detected', '미감지')}"
        unmapped = _unmapped_hexparty_units(evt, events_by_name)
        if len(unmapped) >= len(HEXPARTY_UNITS):
            return txt("no unit keys mapped", "대상 키 미설정")
        cooling = set(unit_cooling.get(evt["name"], ()))
        if (
            cooling
            and evaluate_hexparty_action(
                hp_action,
                snap,
                histories.get(hp_action.source, {}),
                now,
                blocked_units=unmapped,
            )
            is not None
        ):
            return txt("unit on cooldown", "대상 쿨다운 중")
        return txt("no matching target", "조건 맞는 대상 없음")

    def resolve_action(
        self,
        evt: EventData,
        events_by_name: Mapping[str, EventData],
        state: ExtensionCycleState | None,
        now: float,
        selection: object | None = None,
    ) -> EventData | None:
        hp_action = evt.get("hp_action")
        if hp_action is None:
            return evt
        if isinstance(selection, str):
            unit: str | None = selection
        else:
            ok, selected = self.select_action_target(evt, events_by_name, state, now)
            unit = selected if ok and isinstance(selected, str) else None
        if unit is None:
            return None
        resolved_evt: EventData = dict(evt)  # type: ignore[assignment]
        resolved_evt["hp_selected_unit"] = unit
        if hp_action.binding_mode == "target_then_skill":
            src = _hexparty_source(events_by_name, hp_action.source)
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


ENGINE_SOURCE_EXTENSIONS: tuple[EngineSourceExtension, ...] = (
    _GlanceStripEngineExtension(),
    _HexPartyEngineExtension(),
)
ENGINE_SOURCE_EXTENSION_BY_MODE: dict[str, EngineSourceExtension] = {
    ext.mode: ext for ext in ENGINE_SOURCE_EXTENSIONS
}


def get_engine_source_extension(mode: str | None) -> EngineSourceExtension | None:
    if mode is None:
        return None
    return ENGINE_SOURCE_EXTENSION_BY_MODE.get(mode)


def create_extension_runtimes(
    *,
    on_hexparty_values: Callable[[list[HexPartyReading]], None] | None = None,
    on_glance_strip_values: Callable[[list[GlanceStripReading]], None] | None = None,
) -> dict[str, SourceExtensionRuntime]:
    return {
        "glance_strip": GlanceStripRuntime(on_values=on_glance_strip_values),
        "hexparty": HexPartyRuntime(on_values=on_hexparty_values),
    }


def get_hexparty_snapshots(
    runtimes: Mapping[str, SourceExtensionRuntime],
) -> dict[str, HexPartySnapshot]:
    runtime = runtimes.get("hexparty")
    if isinstance(runtime, HexPartyRuntime):
        return runtime.snapshots
    return {}


def get_glance_strip_snapshots(
    runtimes: Mapping[str, SourceExtensionRuntime],
) -> dict[str, GlanceStripSnapshot]:
    runtime = runtimes.get("glance_strip")
    if isinstance(runtime, GlanceStripRuntime):
        return runtime.snapshots
    return {}
