"""Glance KS 전용 데이터 스트립(`KsStrip` v2) 프로토콜 디코딩·자동 탐색·조건 판정 순수 로직.

OS·Qt 의존이 없으며, Glance `Modules/KsStrip/KsStripUI.lua` v2 규격과 1:1 대응한다.
- 격자: 20열 × 11행 (1x 기준 cell 3x3px, gap 1px, step 4px -> 79x43px)
- 상단 마커(row 0, col 0..3): [red, cyan, yellow, blue], col 4 = cyan (v2)
- 하단 마커(row 10, col 16..19): [yellow, magenta, cyan, red]
- 색 분류는 `app.domain.hexparty.classify_primary_rgb`를 그대로 재사용한다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from app.domain.hexparty import (
    HEXPARTY_DEFAULT_TOLERANCE,
    Position,
    PrimaryName,
    RGB,
    classify_primary_rgb,
)
from app.utils.i18n import txt

GLANCE_STRIP_COLS = 20
GLANCE_STRIP_ROWS = 11
GLANCE_STRIP_CELL_W = 3
GLANCE_STRIP_CELL_H = 3
GLANCE_STRIP_GAP = 1
GLANCE_STRIP_STEP = 4
GLANCE_STRIP_W = (
    GLANCE_STRIP_COLS * GLANCE_STRIP_CELL_W
    + (GLANCE_STRIP_COLS - 1) * GLANCE_STRIP_GAP
)
GLANCE_STRIP_H = (
    GLANCE_STRIP_ROWS * GLANCE_STRIP_CELL_H
    + (GLANCE_STRIP_ROWS - 1) * GLANCE_STRIP_GAP
)

GLANCE_STRIP_TOP_MARKER: tuple[PrimaryName, ...] = ("red", "cyan", "yellow", "blue")
GLANCE_STRIP_BOT_MARKER: tuple[PrimaryName, ...] = ("yellow", "magenta", "cyan", "red")
GLANCE_STRIP_VERSION_COLOR: PrimaryName = "cyan"  # v2

# 상태 필드별 색상→값 매핑. magenta/unrecognized는 항상 "unknown".
_COMBAT_MAP: dict[PrimaryName, str] = {"red": "combat", "green": "idle"}
_MOVING_MAP: dict[PrimaryName, str] = {"yellow": "moving", "green": "still"}
_CAST_MAP: dict[PrimaryName, str] = {
    "black": "idle",
    "cyan": "casting",
    "blue": "channeling",
    "green": "ending",
}
_AUTO_MAP: dict[PrimaryName, str] = {"green": "on", "red": "off", "black": "na"}
_FORM_MAP: dict[PrimaryName, str] = {
    "black": "na",
    "white": "caster",
    "red": "bear",
    "yellow": "cat",
    "green": "travel",
    "blue": "aquatic",
    "cyan": "moonkin",
    "gray": "other",
}
_TARGET_CAST_MAP: dict[PrimaryName, str] = {"yellow": "kick", "black": "no"}
_REASON_MAP: dict[PrimaryName, str] = {
    "black": "none",
    "yellow": "stance",
    "blue": "shield",
    "cyan": "power",
    "red": "unusable",
    "gray": "range",
}
_THREAT_MAP: dict[PrimaryName, str] = {
    "black": "none",
    "green": "safe",
    "yellow": "warn",
    "gray": "insecure",
    "red": "tanking",
}
_LEVEL_MAP: dict[PrimaryName, str] = {
    "black": "none",
    "gray": "trivial",
    "green": "easy",
    "yellow": "fair",
    "cyan": "difficult",
    "red": "impossible",
}
_ENGAGED_MAP: dict[PrimaryName, str] = {
    "black": "none",
    "green": "one",
    "yellow": "two",
    "red": "three",
}
_HOSTILE_MAP: dict[PrimaryName, str] = {"green": "yes", "black": "no"}
_FISHING_MAP: dict[PrimaryName, str] = {"black": "none", "blue": "ready", "green": "cast"}
_PET_TAUNT_MAP: dict[PrimaryName, str] = {
    "black": "ok",
    "red": "turnOff",
    "yellow": "turnOn",
}
_STEALTH_MAP: dict[PrimaryName, str] = {"green": "yes", "black": "no"}
_MOUNT_MAP: dict[PrimaryName, str] = {"yellow": "yes", "black": "no"}
_CONTROL_MAP: dict[PrimaryName, str] = {"green": "ok", "red": "cc"}
_MELEE_MAP: dict[PrimaryName, str] = {"green": "on", "red": "off", "black": "na"}
_PET_STATE_MAP: dict[PrimaryName, str] = {
    "green": "alive",
    "red": "dead",
    "black": "absent",
}
_TARGET_CLASS_MAP: dict[PrimaryName, str] = {
    "black": "none",
    "white": "normal",
    "yellow": "elite",
    "red": "worldboss",
    "cyan": "rare",
    "gray": "trivial",
}
_RESTING_MAP: dict[PrimaryName, str] = {"green": "yes", "black": "no"}
_CUE_MAP: dict[PrimaryName, str] = {
    "black": "empty",
    "red": "missing",
    "gray": "ok",
    "yellow": "warn",
}
_CD_MAP: dict[PrimaryName, str] = {
    "black": "empty",
    "green": "ready",
    "yellow": "soon",
    "gray": "blocked",
}
_RANGE_MAP: dict[PrimaryName, str] = {
    "black": "empty",
    "green": "in",
    "red": "out",
    "yellow": "close",
}
_TOTEM_MAP: dict[PrimaryName, str] = {"black": "off", "green": "on"}
_BUFF_MAP: dict[PrimaryName, str] = {
    "black": "empty",
    "red": "missing",
    "yellow": "soon",
    "green": "ok",
    "cyan": "eating",
}

# 조건 UI 드롭다운 및 검증용 필드 정의
GLANCE_STRIP_STATE_FIELDS: dict[str, tuple[str, ...]] = {
    "combat": ("combat", "idle"),
    "moving": ("moving", "still"),
    "cast": ("idle", "casting", "channeling", "ending"),
    "auto_repeat": ("on", "off", "na"),
    "druid_form": ("caster", "bear", "cat", "travel", "aquatic", "moonkin", "other", "na"),
    "target_cast": ("kick", "no"),
    "target_cast_reason": ("none", "stance", "shield", "power", "unusable", "range"),
    "threat": ("none", "safe", "warn", "insecure", "tanking"),
    "level_diff": ("none", "trivial", "easy", "fair", "difficult", "impossible"),
    "engaged": ("none", "one", "two", "three"),
    "target_hostile": ("yes", "no"),
    "fishing": ("none", "ready", "cast"),
    "pet_taunt": ("ok", "turnOff", "turnOn"),
    "stealthed": ("yes", "no"),
    "mounted": ("yes", "no"),
    "has_full_control": ("ok", "cc"),
    "melee_auto": ("on", "off", "na"),
    "pet_state": ("alive", "dead", "absent"),
    "target_class": ("none", "normal", "elite", "rare", "worldboss", "trivial"),
    "resting": ("yes", "no"),
    **{f"target_cues:{i}": ("missing", "ok", "warn", "empty") for i in range(1, 9)},
    **{f"self_auras:{i}": ("missing", "ok", "warn", "empty") for i in range(1, 5)},
    **{f"cooldowns:{i}": ("ready", "soon", "blocked", "empty") for i in range(1, 7)},
    **{f"range:{i}": ("in", "out", "close", "empty") for i in range(1, 4)},
    **{f"hawk:{i}": ("on", "off") for i in range(1, 3)},
    **{f"totem:{i}": ("on", "off") for i in range(1, 5)},
    **{f"buffs:{i}": ("missing", "soon", "ok", "eating", "empty") for i in range(1, 7)},
}

GLANCE_STRIP_NUMERIC_FIELDS: dict[str, tuple[int, int]] = {
    "player_hp": (0, 100),
    "player_power": (0, 100),
    "target_hp": (0, 100),
    "pet_hp": (0, 100),
    "pet_power": (0, 100),
    "combo": (0, 7),
}

GLANCE_STRIP_ALL_FIELDS: tuple[str, ...] = (
    *GLANCE_STRIP_STATE_FIELDS.keys(),
    *GLANCE_STRIP_NUMERIC_FIELDS.keys(),
)

GlanceStripCondOp = Literal["eq", "ne"]


@dataclass(frozen=True)
class GlanceStripCondition:
    """Glance KS 스트립 조건 1건.

    - 상태 필드(`combat`, `moving`, `target_cues:1` 등): `value`와 `op`("eq"/"ne")로 비교.
      실제 값이 `unknown`이면 `ne`를 포함해 항상 거짓이다.
    - 숫자 필드(`player_hp`, `player_power`, `target_hp`, `pet_hp`, `pet_power`, `combo`):
      `min_val`/`max_val` 범위로 비교(읽기 불가면 거짓).
    """

    source: str
    field: str = "moving"
    op: GlanceStripCondOp = "eq"
    value: str = "moving"
    min_val: int | None = None
    max_val: int | None = None


@dataclass(frozen=True)
class GlanceStripSnapshot:
    valid: bool
    states: dict[str, str] = field(default_factory=lambda: {})
    player_hp: int | None = None
    player_power: int | None = None
    target_hp: int | None = None
    pet_hp: int | None = None
    pet_power: int | None = None
    combo: int | None = None


def _norm_cell_center(
    top_left: Position, bottom_right: Position, col: int, row: int
) -> Position:
    left, top = top_left
    w = max(1, bottom_right[0] - left + 1)
    h = max(1, bottom_right[1] - top + 1)
    u = col * GLANCE_STRIP_STEP + GLANCE_STRIP_CELL_W / 2.0
    v = row * GLANCE_STRIP_STEP + GLANCE_STRIP_CELL_H / 2.0
    return (
        int(round(left + u * w / GLANCE_STRIP_W)),
        int(round(top + v * h / GLANCE_STRIP_H)),
    )


def glance_strip_capture_bounds(
    top_left: Position, bottom_right: Position
) -> tuple[int, int, int, int]:
    left, top = top_left
    w = max(1, bottom_right[0] - left + 1)
    h = max(1, bottom_right[1] - top + 1)
    return (left, top, w, h)


def _decode_mapped(
    col_name: PrimaryName | None, table: dict[PrimaryName, str]
) -> str:
    if col_name is None or col_name == "magenta":
        return "unknown"
    return table.get(col_name, "unknown")


def _decode_bar_row(
    cell_fn: Callable[[int, int], PrimaryName | None],
    row: int,
    count: int,
    fill: PrimaryName,
    step_value: int,
) -> int | None:
    colors = [cell_fn(i, row) for i in range(count)]
    if any(c not in (fill, "black") for c in colors):
        return None
    seen_empty = False
    lit = 0
    for c in colors:
        if c == fill:
            if seen_empty:
                return None
            lit += 1
        else:
            seen_empty = True
    return lit * step_value


def decode_glance_strip_grid(
    sample_rgb: Callable[[int, int], RGB | None],
    top_left: Position,
    bottom_right: Position,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> GlanceStripSnapshot:
    """상·하단 마커와 버전 셀(v2=cyan)을 검증한 뒤 20×11 Glance KS 스트립을 디코딩한다."""
    if bottom_right[0] <= top_left[0] or bottom_right[1] <= top_left[1]:
        return GlanceStripSnapshot(valid=False)

    def cell(col: int, row: int) -> PrimaryName | None:
        px, py = _norm_cell_center(top_left, bottom_right, col, row)
        return classify_primary_rgb(sample_rgb(px, py), tolerance=tolerance)

    top = tuple(cell(i, 0) for i in range(4))
    if top != GLANCE_STRIP_TOP_MARKER:
        return GlanceStripSnapshot(valid=False)
    if cell(4, 0) != GLANCE_STRIP_VERSION_COLOR:
        return GlanceStripSnapshot(valid=False)
    bot = tuple(cell(16 + i, GLANCE_STRIP_ROWS - 1) for i in range(4))
    if bot != GLANCE_STRIP_BOT_MARKER:
        return GlanceStripSnapshot(valid=False)

    states: dict[str, str] = {
        "combat": _decode_mapped(cell(0, 1), _COMBAT_MAP),
        "moving": _decode_mapped(cell(1, 1), _MOVING_MAP),
        "cast": _decode_mapped(cell(2, 1), _CAST_MAP),
        "auto_repeat": _decode_mapped(cell(3, 1), _AUTO_MAP),
        "druid_form": _decode_mapped(cell(4, 1), _FORM_MAP),
        "target_cast": _decode_mapped(cell(5, 1), _TARGET_CAST_MAP),
        "target_cast_reason": _decode_mapped(cell(6, 1), _REASON_MAP),
        "threat": _decode_mapped(cell(7, 1), _THREAT_MAP),
        "level_diff": _decode_mapped(cell(8, 1), _LEVEL_MAP),
        "engaged": _decode_mapped(cell(9, 1), _ENGAGED_MAP),
        "target_hostile": _decode_mapped(cell(10, 1), _HOSTILE_MAP),
        "fishing": _decode_mapped(cell(11, 1), _FISHING_MAP),
        "pet_taunt": _decode_mapped(cell(12, 1), _PET_TAUNT_MAP),
        "stealthed": _decode_mapped(cell(13, 1), _STEALTH_MAP),
        "mounted": _decode_mapped(cell(14, 1), _MOUNT_MAP),
        "has_full_control": _decode_mapped(cell(15, 1), _CONTROL_MAP),
        "melee_auto": _decode_mapped(cell(16, 1), _MELEE_MAP),
        "pet_state": _decode_mapped(cell(17, 1), _PET_STATE_MAP),
        "target_class": _decode_mapped(cell(18, 1), _TARGET_CLASS_MAP),
        "resting": _decode_mapped(cell(19, 1), _RESTING_MAP),
    }
    for i in range(1, 9):
        states[f"target_cues:{i}"] = _decode_mapped(cell(i - 1, 2), _CUE_MAP)
    for i in range(1, 5):
        states[f"self_auras:{i}"] = _decode_mapped(cell(7 + i, 2), _CUE_MAP)
    for i in range(1, 7):
        states[f"cooldowns:{i}"] = _decode_mapped(cell(11 + i, 2), _CD_MAP)
    for i in range(1, 4):
        states[f"range:{i}"] = _decode_mapped(cell(i - 1, 3), _RANGE_MAP)
    for i in range(1, 3):
        states[f"hawk:{i}"] = _decode_mapped(cell(9 + i, 3), _TOTEM_MAP)
    for i in range(1, 5):
        states[f"totem:{i}"] = _decode_mapped(cell(11 + i, 3), _TOTEM_MAP)
    for i in range(1, 7):
        states[f"buffs:{i}"] = _decode_mapped(cell(i - 1, 4), _BUFF_MAP)

    combo_colors = [cell(3 + i, 3) for i in range(7)]
    combo: int | None
    if any(c not in ("yellow", "black") for c in combo_colors):
        combo = None
    else:
        seen_empty = False
        cnt = 0
        valid_combo = True
        for c in combo_colors:
            if c == "yellow":
                if seen_empty:
                    valid_combo = False
                    break
                cnt += 1
            else:
                seen_empty = True
        combo = cnt if valid_combo else None

    return GlanceStripSnapshot(
        valid=True,
        states=states,
        player_hp=_decode_bar_row(cell, 5, 20, "green", 5),
        player_power=_decode_bar_row(cell, 6, 20, "cyan", 5),
        target_hp=_decode_bar_row(cell, 7, 20, "green", 5),
        pet_hp=_decode_bar_row(cell, 8, 20, "green", 5),
        pet_power=_decode_bar_row(cell, 9, 20, "cyan", 5),
        combo=combo,
    )


def _scan_next_color_run(
    width: int,
    y: int,
    start_x: int,
    max_gap: int,
    target: PrimaryName,
    sample_rgb: Callable[[int, int], RGB | None],
    *,
    tolerance: int,
) -> tuple[int, int] | None:
    """`start_x`부터 최대 `max_gap`px의 검은 간격/경계 블렌딩을 건너뛰어 `target` 런 `(s, e)`를 찾는다."""
    limit = min(width - 1, start_x + max_gap)
    x = start_x
    while x <= limit:
        col = classify_primary_rgb(sample_rgb(x, y), tolerance=tolerance)
        if col == target:
            rs = x
            re = x
            while (
                re + 1 < width
                and classify_primary_rgb(sample_rgb(re + 1, y), tolerance=tolerance)
                == target
            ):
                re += 1
            return (rs, re)
        if col is not None and col != "black":
            return None
        x += 1
    return None


def find_glance_strip_in_image(
    width: int,
    height: int,
    sample_rgb: Callable[[int, int], RGB | None],
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> tuple[Position, Position] | None:
    """화면 전체에서 Glance KS 스트립 v2 상·하단 마커를 탐색한다."""
    if width < 40 or height < 24:
        return None

    top_rest: tuple[PrimaryName, ...] = ("cyan", "yellow", "blue", GLANCE_STRIP_VERSION_COLOR)
    top_span_logical = 4 * GLANCE_STRIP_STEP + GLANCE_STRIP_CELL_W  # 19.0

    for y in range(1, height - 16, 2):
        x = 0
        while x < width - 16:
            if classify_primary_rgb(sample_rgb(x, y), tolerance=tolerance) != "red":
                x += 2
                continue
            rs = x
            while rs > 0 and classify_primary_rgb(sample_rgb(rs - 1, y), tolerance=tolerance) == "red":
                rs -= 1
            re = x
            while re + 1 < width and classify_primary_rgb(sample_rgb(re + 1, y), tolerance=tolerance) == "red":
                re += 1
            cell_w = re - rs + 1
            x = re + 1
            if not (1 <= cell_w <= 24):
                continue

            max_gap = max(3, int(round(cell_w * 0.9)) + 1)
            prev_end = re
            ok_top = True
            for exp in top_rest:
                run = _scan_next_color_run(
                    width,
                    y,
                    prev_end + 1,
                    max_gap,
                    exp,
                    sample_rgb,
                    tolerance=tolerance,
                )
                if run is None:
                    ok_top = False
                    break
                if not (1 <= run[1] - run[0] + 1 <= max(24, cell_w * 2 + 2)):
                    ok_top = False
                    break
                prev_end = run[1]
            if not ok_top:
                continue

            scale_x = (prev_end - rs + 1) / top_span_logical
            if not (0.45 <= scale_x <= 6.0):
                continue

            mid_x = rs + cell_w // 2
            top_y = y
            while top_y > 0 and classify_primary_rgb(sample_rgb(mid_x, top_y - 1), tolerance=tolerance) == "red":
                top_y -= 1
            bot_cell_y = y
            while bot_cell_y + 1 < height and classify_primary_rgb(sample_rgb(mid_x, bot_cell_y + 1), tolerance=tolerance) == "red":
                bot_cell_y += 1
            cell_h = bot_cell_y - top_y + 1
            if not (1 <= cell_h <= 24):
                continue

            scale_y = cell_h / GLANCE_STRIP_CELL_H
            est_br_x = rs + int(round(GLANCE_STRIP_W * scale_x)) - 1
            est_br_y = top_y + int(round(GLANCE_STRIP_H * scale_y)) - 1
            est_gap_y = max(12, int(round(GLANCE_STRIP_H * 0.45 * scale_y)) + 6)
            est_gap_x = max(14, int(round(GLANCE_STRIP_CELL_W * 4 * scale_x)) + 4)
            y_lo = max(top_y + cell_h * 5, est_br_y - est_gap_y)
            y_hi = min(height - 1, est_br_y + est_gap_y)
            x_lo = max(rs + cell_w * 8, est_br_x - est_gap_x)
            x_hi = min(width - 1, est_br_x + est_gap_x)

            for by in range(y_hi, y_lo - 1, -1):
                for bx in range(x_hi, x_lo - 1, -1):
                    if classify_primary_rgb(sample_rgb(bx, by), tolerance=tolerance) != "red":
                        continue
                    tl = (rs, top_y)
                    br = (bx, by)
                    snap = decode_glance_strip_grid(sample_rgb, tl, br, tolerance=tolerance)
                    if snap.valid:
                        return (tl, br)
    return None


# ---------------------------------------------------------------------------
# 조건 검증 및 판정
# ---------------------------------------------------------------------------


def glance_strip_condition_valid(cond: GlanceStripCondition) -> bool:
    if not cond.source.strip():
        return False
    if cond.field in GLANCE_STRIP_STATE_FIELDS:
        return cond.op in ("eq", "ne") and cond.value in GLANCE_STRIP_STATE_FIELDS[cond.field]
    if cond.field in GLANCE_STRIP_NUMERIC_FIELDS:
        if cond.min_val is None and cond.max_val is None:
            return False
        if cond.min_val is not None and cond.max_val is not None and cond.min_val > cond.max_val:
            return False
        return True
    return False


def glance_strip_numeric_value(
    snapshot: GlanceStripSnapshot, field_key: str
) -> int | None:
    if field_key == "player_hp":
        return snapshot.player_hp
    if field_key == "player_power":
        return snapshot.player_power
    if field_key == "target_hp":
        return snapshot.target_hp
    if field_key == "pet_hp":
        return snapshot.pet_hp
    if field_key == "pet_power":
        return snapshot.pet_power
    if field_key == "combo":
        return snapshot.combo
    return None


def glance_strip_condition_matches(
    cond: GlanceStripCondition,
    snapshot: GlanceStripSnapshot | None,
) -> bool:
    if snapshot is None or not snapshot.valid:
        return False
    if cond.field in GLANCE_STRIP_STATE_FIELDS:
        actual = snapshot.states.get(cond.field, "unknown")
        if actual == "unknown":
            return False
        return (actual == cond.value) if cond.op == "eq" else (actual != cond.value)
    if cond.field in GLANCE_STRIP_NUMERIC_FIELDS:
        val = glance_strip_numeric_value(snapshot, cond.field)
        if val is None:
            return False
        if cond.min_val is not None and val < cond.min_val:
            return False
        if cond.max_val is not None and val > cond.max_val:
            return False
        return True
    return False


def glance_strip_snapshot_summary(snapshot: GlanceStripSnapshot) -> str:
    """실행 창 실시간 요약 한 줄."""
    if not snapshot.valid:
        return txt("not detected", "미감지")
    parts: list[str] = []
    combat = snapshot.states.get("combat")
    if combat == "combat":
        parts.append(txt("Combat", "전투"))
    elif combat == "idle":
        parts.append(txt("Idle", "평시"))
    moving = snapshot.states.get("moving")
    if moving == "moving":
        parts.append(txt("Moving", "이동"))
    elif moving == "still":
        parts.append(txt("Still", "정지"))
    cast = snapshot.states.get("cast")
    if cast in ("casting", "channeling", "ending"):
        parts.append(glance_strip_value_label("cast", cast))
    if snapshot.states.get("target_cast") == "kick":
        parts.append(txt("Kick", "차단가능"))
    if snapshot.states.get("mounted") == "yes":
        parts.append(txt("Mounted", "탈것"))
    if snapshot.states.get("resting") == "yes":
        parts.append(txt("Resting", "휴식"))
    if snapshot.player_hp is not None:
        parts.append(f"HP {snapshot.player_hp}%")
    if snapshot.player_power is not None:
        parts.append(txt("Pwr {v}%", "자원 {v}%", v=snapshot.player_power))
    if snapshot.target_hp is not None:
        parts.append(txt("Tgt {v}%", "적 {v}%", v=snapshot.target_hp))
    if snapshot.combo is not None and snapshot.combo > 0:
        parts.append(txt("CP {v}", "연계 {v}", v=snapshot.combo))
    return " · ".join(parts) if parts else txt("OK", "정상")


# ---------------------------------------------------------------------------
# 표시용 문자열
# ---------------------------------------------------------------------------

_FIELD_LABELS: dict[str, tuple[str, str]] = {
    "combat": ("Combat", "전투"),
    "moving": ("Moving", "이동"),
    "cast": ("Cast", "시전"),
    "auto_repeat": ("Ranged Auto", "원거리 자동"),
    "druid_form": ("Form", "변신"),
    "target_cast": ("Target Cast", "적 시전"),
    "target_cast_reason": ("Kick Reason", "차단 불가"),
    "threat": ("Threat", "위협"),
    "level_diff": ("Level Diff", "레벨 차이"),
    "engaged": ("Engaged", "주변 적"),
    "target_hostile": ("Hostile", "적대 대상"),
    "fishing": ("Fishing", "낚시"),
    "pet_taunt": ("Pet Taunt", "펫 도발"),
    "stealthed": ("Stealth", "은신"),
    "mounted": ("Mounted", "탈것"),
    "has_full_control": ("Control", "제어 상태"),
    "melee_auto": ("Melee Auto", "근접 자동"),
    "pet_state": ("Pet State", "펫 상태"),
    "target_class": ("Target Class", "대상 등급"),
    "resting": ("Resting", "휴식 지역"),
    "player_hp": ("Player HP", "내 체력"),
    "player_power": ("Player Power", "내 자원"),
    "target_hp": ("Target HP", "적 체력"),
    "pet_hp": ("Pet HP", "펫 체력"),
    "pet_power": ("Pet Power", "펫 자원"),
    "combo": ("Combo", "연계 점수"),
}

_VALUE_LABELS: dict[str, tuple[str, str]] = {
    "combat": ("In combat", "전투 중"),
    "idle": ("Idle", "평시/대기"),
    "moving": ("Moving", "이동 중"),
    "still": ("Standing", "정지 중"),
    "casting": ("Casting", "시전 중"),
    "channeling": ("Channeling", "채널링 중"),
    "ending": ("Cast ending", "시전 막바지"),
    "on": ("On", "켜짐"),
    "off": ("Off", "꺼짐"),
    "na": ("N/A", "해당 없음"),
    "caster": ("Caster", "인간"),
    "bear": ("Bear", "곰"),
    "cat": ("Cat", "표범"),
    "travel": ("Travel", "치타"),
    "aquatic": ("Aquatic", "바다표범"),
    "moonkin": ("Moonkin", "달빛야수"),
    "other": ("Other", "기타"),
    "kick": ("Interruptible", "차단 가능"),
    "no": ("No", "아님"),
    "yes": ("Yes", "예"),
    "none": ("None", "없음"),
    "stance": ("Stance", "태세/변신"),
    "shield": ("Shield", "방패 없음"),
    "power": ("Resource", "자원 부족"),
    "unusable": ("Unusable", "사용 불가"),
    "range": ("Out of range", "사거리 밖"),
    "safe": ("Safe", "안전"),
    "warn": ("Warning", "경고"),
    "insecure": ("Insecure", "불안정"),
    "tanking": ("Tanking", "탱킹"),
    "trivial": ("Trivial", "낮음"),
    "easy": ("Easy", "쉬움"),
    "fair": ("Fair", "보통"),
    "difficult": ("Difficult", "어려움"),
    "impossible": ("Impossible", "위험"),
    "one": ("1 enemy", "1마리"),
    "two": ("2 enemies", "2마리"),
    "three": ("3+ enemies", "3마리+"),
    "ready": ("Ready", "사용 가능"),
    "cast": ("Casting", "던짐/시전"),
    "ok": ("OK", "유지/정상"),
    "cc": ("CC'd", "제어 불가"),
    "alive": ("Alive", "생존"),
    "dead": ("Dead", "사망"),
    "absent": ("Absent", "없음"),
    "normal": ("Normal", "일반"),
    "elite": ("Elite", "정예"),
    "rare": ("Rare", "희귀"),
    "worldboss": ("Boss", "보스"),
    "eating": ("Eating", "음식 중"),
    "turnOff": ("Turn off", "끄기 필요"),
    "turnOn": ("Turn on", "켜기 필요"),
    "missing": ("Missing", "없음"),
    "empty": ("Empty", "비어 있음"),
    "soon": ("Soon", "곧 가능"),
    "blocked": ("Blocked", "사용 불가"),
    "in": ("In range", "사거리 안"),
    "out": ("Out of range", "사거리 밖"),
    "close": ("Too close", "최소 사거리"),
}


def glance_strip_field_label(field_key: str) -> str:
    if field_key in _FIELD_LABELS:
        en, ko = _FIELD_LABELS[field_key]
        return txt(en, ko)
    if ":" in field_key:
        prefix, idx = field_key.split(":", 1)
        prefixes = {
            "target_cues": ("Target Effect", "적 효과"),
            "self_auras": ("Self Effect", "내 효과"),
            "cooldowns": ("Cooldown", "쿨다운"),
            "range": ("Range", "사거리"),
            "hawk": ("Hawk", "매"),
            "totem": ("Totem", "토템"),
            "buffs": ("Buff", "버프"),
        }
        if prefix in prefixes:
            en, ko = prefixes[prefix]
            return f"{txt(en, ko)} {idx}"
    return field_key


def glance_strip_value_label(field_key: str, value: str) -> str:
    """조건 값 코드를 사람 친화적인 한/영 라벨로 바꾼다."""
    if field_key.startswith(("target_cues:", "self_auras:")) and value == "warn":
        return txt("Ending", "곧 만료")
    if field_key.startswith("buffs:") and value == "warn":
        return txt("Ending", "곧 만료")
    pair = _VALUE_LABELS.get(value)
    return txt(pair[0], pair[1]) if pair is not None else value


def glance_strip_condition_text(cond: GlanceStripCondition) -> str:
    label = glance_strip_field_label(cond.field)
    if cond.field in GLANCE_STRIP_NUMERIC_FIELDS:
        unit = "" if cond.field == "combo" else "%"
        lo, hi = cond.min_val, cond.max_val
        if lo is not None and hi is not None:
            return f"{label} {lo}{unit}" if lo == hi else f"{label} {lo}~{hi}{unit}"
        if lo is not None:
            return f"{label} ≥{lo}{unit}"
        if hi is not None:
            return f"{label} ≤{hi}{unit}"
        return label
    op_sym = "=" if cond.op == "eq" else "≠"
    return f"{label} {op_sym} {glance_strip_value_label(cond.field, cond.value)}"
