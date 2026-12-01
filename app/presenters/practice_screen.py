"""연습 화면 상태와 명령. UI 툴킷과 무관하다.

연습 화면(`app/ui/practice_screen.py`)은 색 패치 3개와 10칸 게이지를 보이고,
받은 키를 기록한다. 화면 상태 전이와 stdin 명령 형식, 키 로그 줄 형식을 여기에
둔다. E2E 스모크(`tests/e2e/smoke.py`)도 같은 형식으로 연습 화면을 조작한다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Literal

PATCH_COUNT = 3
GAUGE_CELLS = 10


# ---------------------------------------------------------------------------
# 화면 상태와 명령
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PracticeState:
    patches: tuple[bool, ...] = (False,) * PATCH_COUNT
    gauge: int = GAUGE_CELLS
    gauge_hidden: bool = False


@dataclass(frozen=True)
class Command:
    """연습 화면 stdin 한 줄. `patch 1 on`, `gauge 3`, `gauge hide`, `mark 이름`, `quit`."""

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


def apply_command(state: PracticeState, command: Command) -> PracticeState:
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


# ---------------------------------------------------------------------------
# 키 로그
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogEntry:
    """키 로그 한 줄. kind가 key면 name은 키 이름, mark면 단계 이름이다."""

    kind: Literal["key", "mark"]
    name: str
    t: float


def log_line(entry: LogEntry) -> str:
    field = "key" if entry.kind == "key" else "label"
    return json.dumps({"type": entry.kind, field: entry.name, "t": entry.t})
