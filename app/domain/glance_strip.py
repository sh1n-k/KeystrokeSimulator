"""Glance KS 전용 데이터 스트립(`KsStrip`) 프로토콜 디코딩·자동 탐색·조건 판정 순수 로직.

OS·Qt 의존이 없으며, Glance `Modules/KsStrip/KsStripUI.lua` v1 규격과 1:1 대응한다.
- 격자: 20열 × 6행 (1x 기준 cell 3x3px, gap 1px, step 4px -> 79x23px)
- 상단 마커(row 0, col 0..3): [red, cyan, yellow, blue], col 4 = green (v1)
- 하단 마커(row 5, col 16..19): [yellow, magenta, cyan, red]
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
GLANCE_STRIP_ROWS = 6
GLANCE_STRIP_CELL_W = 3
GLANCE_STRIP_CELL_H = 3
GLANCE_STRIP_GAP = 1
GLANCE_STRIP_STEP = 4
GLANCE_STRIP_W = GLANCE_STRIP_COLS * GLANCE_STRIP_CELL_W + (GLANCE_STRIP_COLS - 1) * GLANCE_STRIP_GAP
GLANCE_STRIP_H = GLANCE_STRIP_ROWS * GLANCE_STRIP_CELL_H + (GLANCE_STRIP_ROWS - 1) * GLANCE_STRIP_GAP

GLANCE_STRIP_TOP_MARKER: tuple[PrimaryName, ...] = ("red", "cyan", "yellow", "blue")
GLANCE_STRIP_BOT_MARKER: tuple[PrimaryName, ...] = ("yellow", "magenta", "cyan", "red")
GLANCE_STRIP_VERSION_COLOR: PrimaryName = "green"

# 상태 필드별 색상→값 매핑. magenta/unrecognized는 항상 "unknown".
_COMBAT_MAP: dict[PrimaryName, str] = {"red": "combat", "green": "idle"}
_MOVING_MAP: dict[PrimaryName, str] = {"yellow": "moving", "green": "still"}
_CAST_MAP: dict[PrimaryName, str] = {"black": "idle", "cyan": "casting", "green": "ending"}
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

# 조건 UI 드롭다운 및 검증용 필드 정의
GLANCE_STRIP_STATE_FIELDS: dict[str, tuple[str, ...]] = {
    "combat": ("combat", "idle"),
    "moving": ("moving", "still"),
    "cast": ("idle", "casting", "ending"),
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
    **{f"target_cues:{i}": ("missing", "ok", "warn", "empty") for i in range(1, 9)},
    **{f"self_auras:{i}": ("missing", "ok", "warn", "empty") for i in range(1, 5)},
    **{f"cooldowns:{i}": ("ready", "soon", "blocked", "empty") for i in range(1, 7)},
    **{f"range:{i}": ("in", "out", "close", "empty") for i in range(1, 4)},
    **{f"hawk:{i}": ("on", "off") for i in range(1, 3)},
    **{f"totem:{i}": ("on", "off") for i in range(1, 5)},
}

GLANCE_STRIP_NUMERIC_FIELDS: dict[str, tuple[int, int]] = {
    "target_hp": (0, 100),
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
    - 숫자 필드(`target_hp`, `combo`): `min_val`/`max_val` 범위로 비교(읽기 불가면 거짓).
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
    target_hp: int | None = None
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


def decode_glance_strip_grid(
    sample_rgb: Callable[[int, int], RGB | None],
    top_left: Position,
    bottom_right: Position,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> GlanceStripSnapshot:
    """상·하단 마커와 버전 셀을 검증한 뒤 20×6 Glance KS 스트립을 디코딩한다."""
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
    bot = tuple(cell(16 + i, 5) for i in range(4))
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

    # Row 3, cols 3..9: combo points (0..7)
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

    # Row 4, cols 0..19: target health (0..100, 5% step)
    hp_colors = [cell(i, 4) for i in range(20)]
    target_hp: int | None
    if any(c not in ("green", "black") for c in hp_colors):
        target_hp = None
    else:
        seen_empty = False
        cnt = 0
        valid_hp = True
        for c in hp_colors:
            if c == "green":
                if seen_empty:
                    valid_hp = False
                    break
                cnt += 1
            else:
                seen_empty = True
        target_hp = cnt * 5 if valid_hp else None

    return GlanceStripSnapshot(
        valid=True,
        states=states,
        target_hp=target_hp,
        combo=combo,
    )


def find_glance_strip_in_image(
    width: int,
    height: int,
    sample_rgb: Callable[[int, int], RGB | None],
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> tuple[Position, Position] | None:
    """화면 전체에서 Glance KS 스트립 상·하단 마커를 탐색한다."""
    if width < 40 or height < 16:
        return None

    for y in range(1, height - 10, 2):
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
            if not (2 <= cell_w <= 20):
                continue

            # row 0 gap = 1/3 cell_w -> step ~= cell_w * 4/3
            # Confirm cyan, yellow, blue, green (version v1) along row 0.
            est_step = cell_w * (GLANCE_STRIP_STEP / GLANCE_STRIP_CELL_W)
            ok_top = True
            expected_cols: tuple[PrimaryName, ...] = ("cyan", "yellow", "blue", "green")
            for idx, exp in enumerate(expected_cols, start=1):
                sx = rs + int(round(idx * est_step + cell_w / 2.0))
                if sx >= width or classify_primary_rgb(sample_rgb(sx, y), tolerance=tolerance) != exp:
                    ok_top = False
                    break
            if not ok_top:
                continue

            # Measure vertical cell height from row 0 red block.
            mid_x = rs + cell_w // 2
            top_y = y
            while top_y > 0 and classify_primary_rgb(sample_rgb(mid_x, top_y - 1), tolerance=tolerance) == "red":
                top_y -= 1
            bot_cell_y = y
            while bot_cell_y + 1 < height and classify_primary_rgb(sample_rgb(mid_x, bot_cell_y + 1), tolerance=tolerance) == "red":
                bot_cell_y += 1
            cell_h = bot_cell_y - top_y + 1
            if not (2 <= cell_h <= 20):
                continue

            scale_x = cell_w / GLANCE_STRIP_CELL_W
            scale_y = cell_h / GLANCE_STRIP_CELL_H
            est_br_x = rs + int(round(GLANCE_STRIP_W * scale_x)) - 1
            est_br_y = top_y + int(round(GLANCE_STRIP_H * scale_y)) - 1
            y_lo = max(top_y + cell_h * 3, est_br_y - max(10, cell_h * 3))
            y_hi = min(height - 1, est_br_y + max(10, cell_h * 3))
            x_lo = max(rs + cell_w * 8, est_br_x - max(14, cell_w * 4))
            x_hi = min(width - 1, est_br_x + max(14, cell_w * 4))

            # Scan bottom-right red cell (col 19, row 5) from bottom-right corner inward
            # so the first matching pixel is the exact outer bottom-right corner.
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
        val = snapshot.target_hp if cond.field == "target_hp" else snapshot.combo
        if val is None:
            return False
        if cond.min_val is not None and val < cond.min_val:
            return False
        if cond.max_val is not None and val > cond.max_val:
            return False
        return True
    return False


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
    "target_hp": ("Target HP", "적 체력"),
    "combo": ("Combo", "연계 점수"),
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
        }
        if prefix in prefixes:
            en, ko = prefixes[prefix]
            return f"{txt(en, ko)} {idx}"
    return field_key


def glance_strip_condition_text(cond: GlanceStripCondition) -> str:
    label = glance_strip_field_label(cond.field)
    if cond.field in GLANCE_STRIP_NUMERIC_FIELDS:
        unit = "%" if cond.field == "target_hp" else ""
        lo, hi = cond.min_val, cond.max_val
        if lo is not None and hi is not None:
            return f"{label} {lo}{unit}" if lo == hi else f"{label} {lo}~{hi}{unit}"
        if lo is not None:
            return f"{label} ≥{lo}{unit}"
        if hi is not None:
            return f"{label} ≤{hi}{unit}"
        return label
    op_sym = "=" if cond.op == "eq" else "≠"
    return f"{label}{op_sym}{cond.value}"
