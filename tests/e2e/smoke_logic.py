"""E2E 스모크의 순수 로직. Qt·OS 없이 단위 테스트한다.

fixture 명령 형식과 상태 전이, 키 로그(JSONL) 파싱, 시나리오 기대값 비교,
fixture가 내보낸 좌표와 보정한 색으로 임시 프로필을 만드는 변환을 둔다.
fixture(`tests/e2e/fixture_app.py`)와 스모크 스크립트(`tests/e2e/smoke.py`)가
함께 쓴다.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from typing import Literal

from app.domain.gauge import classify_cell, gauge_value_from_states
from app.domain.models import EventModel, GaugeCondition, ProfileModel

PATCH_COUNT = 3
GAUGE_CELLS = 10

RGB = tuple[int, int, int]
Point = tuple[int, int]


# ---------------------------------------------------------------------------
# fixture 상태와 명령
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FixtureState:
    patches: tuple[bool, ...] = (False,) * PATCH_COUNT
    gauge: int = GAUGE_CELLS
    gauge_hidden: bool = False


@dataclass(frozen=True)
class Command:
    """fixture stdin 한 줄. `patch 1 on`, `gauge 3`, `gauge hide`, `mark 이름`, `quit`."""

    kind: Literal["patch", "gauge", "hide", "show", "mark", "quit"]
    index: int = 0
    on: bool = False
    value: int = 0
    label: str = ""


def parse_command(line: str) -> Command:
    parts = line.split()
    if not parts:
        raise ValueError("empty command")
    head, args = parts[0], parts[1:]
    if head == "quit" and not args:
        return Command("quit")
    if head == "mark" and args:
        return Command("mark", label=" ".join(args))
    if head == "patch" and len(args) == 2 and args[1] in ("on", "off"):
        if args[0].isdigit() and 1 <= int(args[0]) <= PATCH_COUNT:
            return Command("patch", index=int(args[0]), on=args[1] == "on")
    if head == "gauge" and len(args) == 1:
        if args[0] == "hide":
            return Command("hide")
        if args[0] == "show":
            return Command("show")
        if args[0].isdigit() and 0 <= int(args[0]) <= GAUGE_CELLS:
            return Command("gauge", value=int(args[0]))
    raise ValueError(f"unknown command: {line.strip()!r}")


def apply_command(state: FixtureState, command: Command) -> FixtureState:
    """화면 상태를 바꾸는 명령만 반영한다(`mark`·`quit`은 상태를 그대로 둔다)."""
    if command.kind == "patch":
        patches = list(state.patches)
        patches[command.index - 1] = command.on
        return replace(state, patches=tuple(patches))
    if command.kind == "gauge":
        return replace(state, gauge=command.value)
    if command.kind in ("hide", "show"):
        return replace(state, gauge_hidden=command.kind == "hide")
    return state


def state_commands(state: FixtureState) -> list[str]:
    """fixture를 `state`로 만드는 명령 줄들."""
    lines = [
        f"patch {i} {'on' if on else 'off'}"
        for i, on in enumerate(state.patches, start=1)
    ]
    lines.append(f"gauge {state.gauge}")
    lines.append("gauge hide" if state.gauge_hidden else "gauge show")
    return lines


# ---------------------------------------------------------------------------
# 키 로그
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogEntry:
    """fixture 로그 한 줄. kind가 key면 name은 키 이름, mark면 단계 이름이다."""

    kind: Literal["key", "mark"]
    name: str
    t: float


def log_line(entry: LogEntry) -> str:
    field = "key" if entry.kind == "key" else "label"
    return json.dumps({"type": entry.kind, field: entry.name, "t": entry.t})


def parse_log(lines: Iterable[str]) -> list[LogEntry]:
    entries: list[LogEntry] = []
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            kind = raw["type"]
            name = raw["key" if kind == "key" else "label"]
            t = float(raw["t"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"log line {lineno}: {line.strip()!r}") from exc
        if kind not in ("key", "mark") or not isinstance(name, str):
            raise ValueError(f"log line {lineno}: {line.strip()!r}")
        entries.append(LogEntry(kind, name, t))
    return entries


# ---------------------------------------------------------------------------
# 시나리오
# ---------------------------------------------------------------------------

# 시나리오 이벤트가 누르는 키. fixture 조작은 버튼·stdin으로만 하므로 겹치지 않는다.
TESTED_KEYS = ("A", "B", "C", "G")
SCENARIO_TITLES = {
    "a": "(a) 패치가 기준색과 일치할 때만 키가 나간다",
    "b": "(b) 같은 그룹 두 동작 중 위쪽만 나가고, 위쪽이 안 맞으면 아래쪽이 나간다",
    "c": "(c) 게이지 칸 범위(~3) 조건, 게이지를 가리면 멈춘다",
    "d": "(d) 중지한 뒤에는 모든 조건이 맞아도 키가 나가지 않는다",
}


@dataclass(frozen=True)
class Step:
    scenario: str
    label: str
    state: FixtureState
    expected: Set[str]
    """이 단계에서 한 번 이상 눌려야 하는 키. 나머지 TESTED_KEYS는 눌리면 안 된다."""


_BASE = FixtureState()
SCENARIO_STEPS: tuple[Step, ...] = (
    Step("a", "a-patch-off", _BASE, frozenset()),
    Step("a", "a-patch-on", replace(_BASE, patches=(True, False, False)), {"A"}),
    Step("b", "b-both-match", replace(_BASE, patches=(False, True, True)), {"B"}),
    Step("b", "b-only-lower", replace(_BASE, patches=(False, False, True)), {"C"}),
    Step("c", "c-gauge-4", replace(_BASE, gauge=4), frozenset()),
    Step("c", "c-gauge-3", replace(_BASE, gauge=3), {"G"}),
    Step("c", "c-gauge-0", replace(_BASE, gauge=0), {"G"}),
    Step("c", "c-gauge-hidden", replace(_BASE, gauge=0, gauge_hidden=True), set()),
)
# processor를 멈춘 뒤 모든 동작이 맞는 화면으로 바꿔 아무 키도 나가지 않는지 본다.
AFTER_STOP_STEP = Step(
    "d",
    "d-after-stop",
    FixtureState(patches=(True,) * PATCH_COUNT, gauge=0),
    frozenset(),
)
END_MARK = "end"


@dataclass(frozen=True)
class StepResult:
    step: Step
    counts: dict[str, int]
    problems: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems


def evaluate_steps(
    entries: Sequence[LogEntry], steps: Sequence[Step], grace_s: float
) -> list[StepResult]:
    """각 단계 mark부터 다음 mark까지의 키를 세어 기대값과 비교한다.

    mark 직후 `grace_s` 동안의 키는 이전 상태의 캡처·누르는 중인 키일 수 있어
    세지 않는다. 시각은 모두 fixture 프로세스의 monotonic이다.
    """
    marks = [(i, e) for i, e in enumerate(entries) if e.kind == "mark"]
    results: list[StepResult] = []
    for step in steps:
        found = next(
            (n for n, (_i, e) in enumerate(marks) if e.name == step.label), None
        )
        if found is None:
            results.append(StepResult(step, {}, [f"mark '{step.label}' 없음"]))
            continue
        start_index, mark = marks[found]
        end_index = marks[found + 1][0] if found + 1 < len(marks) else len(entries)
        counts: dict[str, int] = {}
        for entry in entries[start_index + 1 : end_index]:
            if entry.kind == "key" and entry.t >= mark.t + grace_s:
                counts[entry.name] = counts.get(entry.name, 0) + 1
        problems = [
            f"{key} 기대 ≥1, 실제 0"
            for key in TESTED_KEYS
            if key in step.expected and not counts.get(key)
        ]
        problems += [
            f"{key} 기대 0, 실제 {count}"
            for key, count in sorted(counts.items())
            if key not in step.expected
        ]
        results.append(StepResult(step, counts, problems))
    return results


def format_report(results: Sequence[StepResult]) -> list[str]:
    lines: list[str] = []
    for scenario, title in SCENARIO_TITLES.items():
        own = [r for r in results if r.step.scenario == scenario]
        ok = bool(own) and all(r.ok for r in own)
        lines.append(f"[{'PASS' if ok else 'FAIL'}] {title}")
        for r in own:
            counts = " ".join(f"{k}={r.counts.get(k, 0)}" for k in TESTED_KEYS)
            others = {k: v for k, v in r.counts.items() if k not in TESTED_KEYS}
            if others:
                counts += " 기타=" + ",".join(f"{k}:{v}" for k, v in others.items())
            mark = "ok  " if r.ok else "FAIL"
            detail = f" — {'; '.join(r.problems)}" if r.problems else ""
            lines.append(f"    {mark} {r.step.label:<16} {counts}{detail}")
    return lines


# ---------------------------------------------------------------------------
# 좌표·색 → 프로필
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FixtureCoords:
    """fixture가 내보낸 캡처 좌표(앱이 프로필에 저장하는 좌표계)."""

    pid: int
    patches: tuple[Point, ...]
    gauge_points: tuple[Point, ...]


def _point(value: object) -> Point:
    if (
        isinstance(value, list | tuple)
        and len(value) == 2
        and all(isinstance(v, int) for v in value)
    ):
        return (int(value[0]), int(value[1]))
    raise ValueError(f"not a point: {value!r}")


def parse_coords(data: Mapping[str, object]) -> FixtureCoords:
    pid = data.get("pid")
    patches = data.get("patches")
    gauge = data.get("gauge_points")
    if (
        not isinstance(pid, int)
        or not isinstance(patches, list)
        or not isinstance(gauge, list)
    ):
        raise ValueError("coords need pid, patches, gauge_points")
    coords = FixtureCoords(
        pid,
        tuple(_point(p) for p in patches),
        tuple(_point(p) for p in gauge),
    )
    if len(coords.patches) != PATCH_COUNT or len(coords.gauge_points) != GAUGE_CELLS:
        raise ValueError(
            f"expected {PATCH_COUNT} patches and {GAUGE_CELLS} gauge points"
        )
    return coords


@dataclass(frozen=True)
class CalibratedColors:
    """실제 캡처 백엔드로 읽은 색(RGB). 디스플레이 색 공간 변환 때문에 fixture가
    칠한 색과 다를 수 있어 기준색은 반드시 캡처한 값을 쓴다."""

    patch_on: tuple[RGB, ...]
    gauge_fill: RGB
    gauge_empty: RGB


# 보정할 때 게이지를 이 칸 수로 두고 첫 칸에서 채움 색, 마지막 칸에서 빈 칸 색을 읽는다.
CALIBRATION_GAUGE = 5
CALIBRATION_ON = FixtureState(patches=(True,) * PATCH_COUNT, gauge=CALIBRATION_GAUGE)
CALIBRATION_OFF = FixtureState(gauge=CALIBRATION_GAUGE, gauge_hidden=True)


def calibrate(
    on_patches: Sequence[RGB],
    off_patches: Sequence[RGB],
    on_gauge: Sequence[RGB],
    hidden_gauge: Sequence[RGB],
) -> tuple[CalibratedColors | None, list[str]]:
    """`CALIBRATION_ON`·`CALIBRATION_OFF` 상태에서 읽은 색으로 기준색을 정한다.

    좌표가 어긋났거나(HiDPI 배율, 창 이동) 색이 구별되지 않으면 문제를 돌려준다.
    """
    problems: list[str] = []
    for i, (on, off) in enumerate(zip(on_patches, off_patches, strict=True), 1):
        if on == off:
            problems.append(f"패치 {i}: 켜짐/꺼짐 색이 같다 {on} (좌표가 패치 밖?)")
    fill, empty = on_gauge[0], on_gauge[-1]
    if fill == empty:
        problems.append(f"게이지: 채움/빈 칸 색이 같다 {fill}")
    states = [classify_cell(px, fill, empty) for px in on_gauge]
    if gauge_value_from_states(states) != CALIBRATION_GAUGE:
        problems.append(
            f"게이지: {CALIBRATION_GAUGE}칸으로 읽히지 않는다 {list(on_gauge)} "
            "(칸 중심 좌표가 어긋남?)"
        )
    hidden = [classify_cell(px, fill, empty) for px in hidden_gauge]
    if gauge_value_from_states(hidden) is not None:
        problems.append(f"게이지: 가린 상태가 값으로 읽힌다 {list(hidden_gauge)}")
    if problems:
        return None, problems
    return CalibratedColors(tuple(on_patches), fill, empty), []


GAUGE_EVENT = "HP"


def build_profile(
    coords: FixtureCoords, colors: CalibratedColors, name: str = "E2E Smoke"
) -> ProfileModel:
    """`SCENARIO_STEPS`의 기대값과 맞물린 이벤트 5개짜리 프로필.

    화면 좌표는 `latest_position`(캡처 박스 왼쪽 위) + `clicked_position`(박스 안
    오프셋)으로 나눠 저장하므로, 측정점을 그대로 `latest_position`에 두고 오프셋은 0으로 한다.
    """
    origin = (0, 0)

    def pixel(
        index: int, key: str, *, group: str | None = None, priority: int = 0
    ) -> EventModel:
        return EventModel(
            event_name=f"Patch{index + 1}-{key}",
            latest_position=coords.patches[index],
            clicked_position=origin,
            ref_pixel_value=colors.patch_on[index],
            key_to_enter=key,
            group_id=group,
            priority=priority,
        )

    gauge = EventModel(
        event_name=GAUGE_EVENT,
        latest_position=coords.gauge_points[0],
        clicked_position=origin,
        ref_pixel_value=colors.gauge_fill,
        match_mode="gauge",
        execute_action=False,
        gauge_end_position=coords.gauge_points[-1],
        gauge_empty_value=colors.gauge_empty,
        gauge_cells=GAUGE_CELLS,
    )
    low = EventModel(
        event_name="LowHP-G",
        key_to_enter="G",
        gauge_conditions={GAUGE_EVENT: GaugeCondition(max_cells=3)},
    )
    return ProfileModel(
        name=name,
        event_list=[
            pixel(0, "A"),
            pixel(1, "B", group="pair", priority=0),
            pixel(2, "C", group="pair", priority=1),
            gauge,
            low,
        ],
    )
