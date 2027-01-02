"""실행 창 presenter가 함께 쓰는 타입과 순수 helper. UI 툴킷과 무관하다.

준비 상태·선택·Host 프로토콜 타입, 대상 프로세스 이름 매칭, 실행 가능한 이벤트
고르기, 게이지 한 줄 표시, 최근 입력 목록, 예전 실행 프로필 목록 마이그레이션을 둔다.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict, cast

from loguru import logger

from app.domain.gauge import gauge_value_text
from app.domain.glance_strip import glance_strip_snapshot_summary
from app.domain.hexparty import HEXPARTY_UNITS, hexparty_unit_summary
from app.domain.models import EventModel
from app.domain.run_composition import NAMESPACE_SEP
from app.engine.processor import (
    EventTrace,
    GaugeReading,
    GlanceStripReading,
    HexPartyReading,
)
from app.utils.i18n import txt
from app.storage.modkey_sets_storage import DEFAULT_MODKEY_SET_NAME
from app.storage.run_sets_storage import CURRENT_RUN_SET_ID, upsert_run_set

StatusTone = Literal["ready", "warn", "error"]
StatusAction = Literal["permissions", "process", "workspace"]


class Readiness(TypedDict):
    can_start: bool
    badge_text: str
    title: str
    detail: str
    tone: StatusTone
    missing_permissions: NotRequired[list[str]]
    # One-line status text and the single fix action shown when blocked.
    summary: NotRequired[str]
    action: NotRequired[StatusAction]


@dataclass(frozen=True)
class RunSelection:
    process: str = ""
    profile: str = ""
    run_set: str = CURRENT_RUN_SET_ID
    modkey_set: str = DEFAULT_MODKEY_SET_NAME


class RunHost(Protocol):
    """컨트롤러가 UI에 요청하는 일."""

    def selection(self) -> RunSelection: ...
    def on_run_state_changed(self) -> None: ...
    def on_status_changed(self) -> None: ...
    def on_gauge_values_changed(self) -> None: ...
    def on_recent_inputs_changed(self) -> None: ...
    def on_cycle_trace_changed(self) -> None: ...
    def before_start(self) -> None: ...
    def refresh_processes(self) -> None: ...
    def defer(self, action: Callable[[], None]) -> None: ...
    def window_position(self) -> str | None: ...
    def is_alive(self) -> bool: ...


def safe_call[**P, R](
    func: Callable[P, R], *args: P.args, **kwargs: P.kwargs
) -> R | None:
    """예외를 무시하고 함수 호출"""
    try:
        return func(*args, **kwargs)
    except Exception:
        return None


def selected_process_pid(process: str) -> int | None:
    pid_match = re.search(r"\((\d+)\)", process)
    return int(pid_match.group(1)) if pid_match else None


def process_name(process: str) -> str:
    """"이름 (PID)"에서 이름만. PID가 없으면(저장된 이름) 그대로."""
    match = re.fullmatch(r"(.*) \(\d+\)", process)
    return match.group(1) if match else process


def process_index_for_pid(items: list[str], pid: int) -> int | None:
    """대상 목록("이름 (PID)")에서 PID가 같은 항목의 위치."""
    return next(
        (i for i, item in enumerate(items) if selected_process_pid(item) == pid), None
    )


def match_process_index(current: str, items: list[str]) -> int | None:
    """새 대상 목록에서 `current`("이름 (PID)" 또는 저장된 이름)를 다시 고른다.

    같은 PID를 우선한다. 앱을 재시작해 PID가 바뀌었거나 이름만 있으면 같은
    이름이 하나일 때만 따라가고, 없거나 여럿이면 None(사용자가 직접 고른다).
    """
    if current in items:
        return items.index(current)
    name = process_name(current)
    same = [i for i, item in enumerate(items) if process_name(item) == name]
    return same[0] if len(same) == 1 else None


def runnable_events(events: list[EventModel]) -> list[EventModel]:
    return [
        evt
        for evt in events
        if evt.use_event
        and (
            evt.key_to_enter
            or evt.wait_action
            or not evt.execute_action
            or (
                evt.hexparty_action is not None
                and evt.hexparty_action.binding_mode == "unit_keys"
                and bool(evt.hexparty_action.unit_key_map())
            )
        )
    ]


def events_with_processor_inputs(events: list[EventModel]) -> list[EventModel]:
    return [evt for evt in events if evt.has_processor_inputs()]


def gauge_readings_text(readings: list[GaugeReading]) -> str:
    """실행 창 한 줄: 'HP 7/10 (70%) · MP ?/5'.

    실행 중 이름은 '{프로필}/{이름}'이다. 이름만 보이고, 여러 프로필에 같은 이름이
    있을 때만 프로필을 붙인다.
    """

    def local(name: str) -> str:
        return name.split(NAMESPACE_SEP, 1)[-1]

    locals_ = [local(name) for name, _, _ in readings]
    return " · ".join(
        gauge_value_text(
            short if locals_.count(short) == 1 else name, value, cells
        )
        for (name, value, cells), short in zip(readings, locals_, strict=True)
    )


def hexparty_readings_text(readings: list[HexPartyReading]) -> str:
    """실행 창 HexParty 실시간 요약."""
    lines: list[str] = []
    for name, snap in readings:
        short = name.split(NAMESPACE_SEP, 1)[-1]
        if not snap.valid:
            lines.append(f"{short}: {txt('not detected', '미감지')}")
            continue
        unit_parts = [
            hexparty_unit_summary(snap.units[u])
            for u in HEXPARTY_UNITS
            if u in snap.units
        ]
        lines.append(f"{short} | " + " · ".join(unit_parts))
    return "\n".join(lines)


def glance_strip_readings_text(readings: list[GlanceStripReading]) -> str:
    """실행 창 Glance 스트립 실시간 요약."""

    def local(name: str) -> str:
        return name.split(NAMESPACE_SEP, 1)[-1]

    locals_ = [local(name) for name, _ in readings]
    return "\n".join(
        f"{short if locals_.count(short) == 1 else name}: "
        f"{glance_strip_snapshot_summary(snap)}"
        for (name, snap), short in zip(readings, locals_, strict=True)
    )


RECENT_INPUT_LIMIT = 10


@dataclass(frozen=True)
class RecentInput:
    """실행 창 '최근 입력' 한 줄. 같은 동작이 연달아 눌리면 `count`만 는다.

    `name`은 실행 중 이름('{프로필}/{이름}'), `at`은 마지막으로 누른 시각(time.time())이다.
    """

    name: str
    key: str
    at: float
    count: int = 1
    dry_run: bool = False


def push_recent_input(
    entries: Sequence[RecentInput],
    name: str,
    key: str,
    at: float,
    *,
    dry_run: bool = False,
) -> list[RecentInput]:
    """새 입력을 맨 앞에 넣는다. 직전 줄과 같은 동작·키·모드면 합치고 시각만 바꾼다."""
    if (
        entries
        and entries[0].name == name
        and entries[0].key == key
        and entries[0].dry_run == dry_run
    ):
        head = entries[0]
        return [RecentInput(name, key, at, head.count + 1, dry_run), *entries[1:]]
    return [RecentInput(name, key, at, 1, dry_run), *entries][:RECENT_INPUT_LIMIT]


def recent_input_lines(
    entries: Sequence[RecentInput], *, show_profile: bool
) -> list[str]:
    """'14:03:21.4  응급_생명석 (0) ×12'. 프로필 하나로 돌면 프로필 접두사를 뺀다."""
    lines: list[str] = []
    for entry in entries:
        name = entry.name if show_profile else entry.name.split(NAMESPACE_SEP, 1)[-1]
        moment = datetime.fromtimestamp(entry.at)
        stamp = f"{moment:%H:%M:%S}.{moment.microsecond // 100_000}"
        prefix = "[DRY] " if entry.dry_run else ""
        line = f"{stamp}  {prefix}{name} ({entry.key})"
        if entry.count > 1:
            line += f" ×{entry.count}"
        lines.append(line)
    return lines


def cycle_trace_lines(
    traces: Sequence[EventTrace],
    *,
    show_profile: bool,
    max_lines: int = 12,
) -> list[str]:
    """실행 창 '진단' 섹션 줄: '✓ Heal' / '× Instant: 이동=정지 (이동 = 이동 중)'."""
    lines: list[str] = []
    for trace in traces[:max_lines]:
        name = trace.name if show_profile else trace.name.split(NAMESPACE_SEP, 1)[-1]
        if trace.status == "fired":
            lines.append(f"✓ {name} ({trace.reason})" if trace.reason else f"✓ {name}")
        else:
            lines.append(f"× {name}: {trace.reason}" if trace.reason else f"× {name}")
    if len(traces) > max_lines:
        lines.append(
            txt(
                "… and {n} more",
                "… 외 {n}건",
                n=len(traces) - max_lines,
            )
        )
    return lines


def legacy_run_profiles(state: dict[str, object]) -> list[str]:
    """Earlier multi-select UI stored a run_profiles list instead of a set."""
    raw = state.get("run_profiles")
    if isinstance(raw, list):
        return [
            str(item)
            for item in cast(list[object], raw)
            if isinstance(item, str) and item
        ]
    if isinstance(raw, str) and raw:
        return [raw]
    return []


def migrate_legacy_run_profiles(
    state: dict[str, object], existing_set_names: list[str], run_sets_path: Path
) -> str | None:
    """Save a legacy 2+ profile run list as a named set. Returns the set name."""
    run_profiles = legacy_run_profiles(state)
    if len(run_profiles) < 2:
        return None
    migrated = "Migrated"
    try:
        # Avoid clobbering an existing user set name if present.
        existing = set(existing_set_names)
        name = migrated
        n = 2
        while name in existing:
            name = f"{migrated} {n}"
            n += 1
        upsert_run_set(name, run_profiles, run_sets_path)
        return name
    except Exception as exc:
        logger.warning(f"Legacy run profile migration failed: {exc}")
        return None
