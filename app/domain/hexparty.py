"""HexParty 애드온 전용 프로토콜 디코딩·자동 탐색·힐러 조건/대상 선택 순수 로직.

OS·Qt 의존이 없으며, HexParty v0.3.0(Util.lua / Swatch.lua / Core.lua)의 고대비
20칸 세그먼트 게이지 + 상태/역할 1칸 + 상·하단 동기화 마커 규격과 1:1 대응한다.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from app.utils.i18n import txt

Position = tuple[int, int]
RGB = tuple[int, int, int]

HEXPARTY_UNITS: tuple[str, ...] = (
    "player",
    "party1",
    "party2",
    "party3",
    "party4",
)
HEXPARTY_METRICS: tuple[str, ...] = ("health", "power")
HEXPARTY_BAND_COUNT = 20
HEXPARTY_MARKER_CELLS = 4

# 정규화 좌표계 (1x 픽셀 기준): HP 핵심 영역 64x27, MP 바는 x=65..125
HEXPARTY_CORE_W = 64
HEXPARTY_CORE_H = 27
HEXPARTY_TOTAL_W_WITH_POWER = 125
HEXPARTY_CELL_W = 3
HEXPARTY_CELL_H = 3
HEXPARTY_GAP = 1
HEXPARTY_ROW_STEP = 4
HEXPARTY_HP_START_U = 4
HEXPARTY_MP_START_U = 65
HEXPARTY_BOTTOM_MARKER_START_U = 52

HEXPARTY_DEFAULT_TOLERANCE = 48
HEXPARTY_DEFAULT_TARGET_DELAY_MS = 40
HEXPARTY_DEFAULT_TARGET_KEYS: dict[str, str] = {
    "player": "F1",
    "party1": "F2",
    "party2": "F3",
    "party3": "F4",
    "party4": "F5",
}
HEXPARTY_DELTA_WINDOW_MIN_MS = 100
HEXPARTY_DELTA_WINDOW_MAX_MS = 10_000
HEXPARTY_MAX_TANK_WEIGHT_PCT = 30

PowerScope = Literal["none", "playerOnly", "all"]
UnitStatus = Literal["ok", "dead", "absent", "out_of_range", "unknown", "unreadable"]
UnitRole = Literal["TANK", "HEALER", "OTHER"]
DeltaMode = Literal["drop", "rise"]
ConditionTarget = Literal[
    "player", "party1", "party2", "party3", "party4", "tank", "party_count"
]
ActionScope = Literal["all", "tank", "non_self"]
ActionSelectBy = Literal["lowest_pct", "largest_drop"]
ActionBindingMode = Literal["unit_keys", "target_then_skill"]

# 고대비 원색 이름표 (RGB 0/255 꼭짓점 8색 + 회색)
PrimaryName = Literal[
    "black",
    "white",
    "red",
    "green",
    "blue",
    "cyan",
    "magenta",
    "yellow",
    "gray",
]

PRIMARY_RGB: dict[PrimaryName, RGB] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "cyan": (0, 255, 255),
    "magenta": (255, 0, 255),
    "yellow": (255, 255, 0),
    "gray": (128, 128, 128),
}

TOP_MARKER_PREFIX: tuple[PrimaryName, ...] = ("magenta", "cyan", "yellow")
BOTTOM_MARKER_PATTERN: tuple[PrimaryName, ...] = ("cyan", "magenta", "yellow", "green")
POWER_SCOPE_BY_COLOR: dict[PrimaryName, PowerScope] = {
    "black": "none",
    "green": "playerOnly",
    "blue": "all",
}


@dataclass(frozen=True)
class HexPartyCondition:
    """고정 키 동작·파생 상태용 HexParty 조건."""

    source: str
    target: str = "player"
    metric: Literal["health", "power"] = "health"
    min_pct: int | None = None
    max_pct: int | None = None
    delta_mode: DeltaMode | None = None
    delta_pct: int | None = None
    delta_window_ms: int = 1000
    min_count: int = 1


@dataclass(frozen=True)
class HexPartyAction:
    """동적 파티원 대상 선택 동작 설정.

    필터(`min_pct`/`max_pct`/`delta_*`)는 실제 % 기준으로 거르고,
    후보 간 우선순위 비교 시에만 `tank_weight_pct`를 탱커 HP%에서 차감한다.
    """

    source: str
    scope: ActionScope = "all"
    metric: Literal["health", "power"] = "health"
    min_pct: int | None = None
    max_pct: int | None = None
    delta_mode: DeltaMode | None = None
    delta_pct: int | None = None
    delta_window_ms: int = 1000
    select_by: ActionSelectBy = "lowest_pct"
    tank_weight_pct: int = 0
    binding_mode: ActionBindingMode = "unit_keys"
    unit_keys: tuple[tuple[str, str], ...] = ()
    unit_cooldown_ms: int = 0

    def unit_key_map(self) -> dict[str, str]:
        return {u: k for u, k in self.unit_keys if u in HEXPARTY_UNITS and k.strip()}

    def key_for_unit(self, unit: str) -> str | None:
        for u, k in self.unit_keys:
            if u == unit and k.strip():
                return k.strip()
        return None


@dataclass(frozen=True)
class HexPartyUnitReading:
    unit: str
    status: UnitStatus
    role: UnitRole | None = None
    hp_pct: int | None = None
    mp_pct: int | None = None
    not_mana: bool = False


@dataclass(frozen=True)
class HexPartySnapshot:
    valid: bool
    power_scope: PowerScope = "none"
    units: dict[str, HexPartyUnitReading] = field(default_factory=lambda: {})


def classify_primary_rgb(
    rgb: Sequence[int] | None, *, tolerance: int = HEXPARTY_DEFAULT_TOLERANCE
) -> PrimaryName | None:
    """RGB 픽셀을 고대비 원색(또는 회색)으로 분류.

    macOS Display P3→sRGB 변환에서는 순수 초록(0,255,0)이 (129,250,63),
    순수 시안(0,255,255)이 (130,255,254)처럼 꺼진 채널이 최대 ~135까지 올라간다.
    따라서 켜진 채널(>=190)과 꺼진 채널(<=155)의 대비로 8원색을 분류한다.
    """
    if rgb is None or len(rgb) < 3:
        return None
    r, g, b = int(rgb[0]), int(rgb[1]), int(rgb[2])
    hi, lo = max(r, g, b), min(r, g, b)
    if hi <= tolerance:
        return "black"
    if lo >= 255 - tolerance:
        return "white"
    if 75 <= lo and hi <= 185 and (hi - lo) <= 32:
        return "gray"

    high_thr = 190
    low_thr = 155
    bits = (r >= high_thr, g >= high_thr, b >= high_thr)
    lows = [c for c, is_hi in zip((r, g, b), bits, strict=True) if not is_hi]
    highs = [c for c, is_hi in zip((r, g, b), bits, strict=True) if is_hi]
    if not highs or not lows:
        return None
    if max(lows) > low_thr or (min(highs) - max(lows)) < 65:
        return None

    by_bits: dict[tuple[bool, bool, bool], PrimaryName] = {
        (True, False, False): "red",
        (False, True, False): "green",
        (False, False, True): "blue",
        (False, True, True): "cyan",
        (True, False, True): "magenta",
        (True, True, False): "yellow",
    }
    return by_bits.get(bits)


def _norm_point(
    top_left: Position, bottom_right: Position, u: float, v: float
) -> Position:
    left, top = top_left
    core_w = max(1, bottom_right[0] - left + 1)
    core_h = max(1, bottom_right[1] - top + 1)
    return (
        int(round(left + u * core_w / HEXPARTY_CORE_W)),
        int(round(top + v * core_h / HEXPARTY_CORE_H)),
    )


def hexparty_capture_bounds(
    top_left: Position, bottom_right: Position, *, include_power: bool = True
) -> tuple[int, int, int, int]:
    """(left, top, width, height) 화면 캡처 영역. MP 포함 시 오른쪽으로 확장."""
    left, top = top_left
    core_w = max(1, bottom_right[0] - left + 1)
    core_h = max(1, bottom_right[1] - top + 1)
    if include_power:
        total_w = int(round(core_w * HEXPARTY_TOTAL_W_WITH_POWER / HEXPARTY_CORE_W)) + 2
    else:
        total_w = core_w
    return (left, top, max(1, total_w), core_h)


def _decode_bar_percent(
    sample_rgb: Callable[[int, int], RGB | None],
    top_left: Position,
    bottom_right: Position,
    start_u: float,
    row_v: float,
    fill_color: PrimaryName,
    *,
    allow_not_mana: bool = False,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> tuple[int | None, bool]:
    """20칸 세그먼트 바 디코딩. 반환: (percent 0..100 또는 None, not_mana 여부)."""
    colors: list[PrimaryName | None] = []
    for i in range(HEXPARTY_BAND_COUNT):
        px, py = _norm_point(
            top_left,
            bottom_right,
            start_u + (i + 0.5) * HEXPARTY_CELL_W,
            row_v,
        )
        colors.append(classify_primary_rgb(sample_rgb(px, py), tolerance=tolerance))

    if allow_not_mana and all(c == "gray" for c in colors):
        return (None, True)

    filled_count = 0
    seen_empty = False
    for c in colors:
        if c == fill_color:
            if seen_empty:
                return (None, False)
            filled_count += 1
        elif c == "black":
            seen_empty = True
        else:
            return (None, False)
    return (filled_count * 5, False)


def decode_hexparty_grid(
    sample_rgb: Callable[[int, int], RGB | None],
    top_left: Position,
    bottom_right: Position,
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> HexPartySnapshot:
    """상·하단 동기화 마커를 검증하고 5행 상태·HP·MP를 디코딩한다."""
    if bottom_right[0] <= top_left[0] or bottom_right[1] <= top_left[1]:
        return HexPartySnapshot(valid=False)

    # 1. 상단 동기화 마커 (4칸: 마젠타, 시안, 노랑, MP 모드)
    top_colors: list[PrimaryName | None] = []
    for i in range(HEXPARTY_MARKER_CELLS):
        px, py = _norm_point(
            top_left, bottom_right, (i + 0.5) * HEXPARTY_CELL_W, 1.5
        )
        top_colors.append(classify_primary_rgb(sample_rgb(px, py), tolerance=tolerance))
    if tuple(top_colors[:3]) != TOP_MARKER_PREFIX:
        return HexPartySnapshot(valid=False)
    scope_color = top_colors[3]
    if scope_color not in POWER_SCOPE_BY_COLOR:
        return HexPartySnapshot(valid=False)
    power_scope = POWER_SCOPE_BY_COLOR[scope_color]

    # 2. 하단 동기화 마커 (4칸: 시안, 마젠타, 노랑, 초록)
    bot_colors: list[PrimaryName | None] = []
    for i in range(HEXPARTY_MARKER_CELLS):
        px, py = _norm_point(
            top_left,
            bottom_right,
            HEXPARTY_BOTTOM_MARKER_START_U + (i + 0.5) * HEXPARTY_CELL_W,
            25.5,
        )
        bot_colors.append(classify_primary_rgb(sample_rgb(px, py), tolerance=tolerance))
    if tuple(bot_colors) != BOTTOM_MARKER_PATTERN:
        return HexPartySnapshot(valid=False)

    # 3. 5행 유닛 디코딩
    units: dict[str, HexPartyUnitReading] = {}
    for row_idx, unit in enumerate(HEXPARTY_UNITS):
        row_v = (row_idx + 1) * HEXPARTY_ROW_STEP + 1.5
        sx, sy = _norm_point(top_left, bottom_right, 1.5, row_v)
        st_color = classify_primary_rgb(sample_rgb(sx, sy), tolerance=tolerance)

        role: UnitRole | None = None
        if st_color == "cyan":
            status: UnitStatus = "ok"
            role = "TANK"
        elif st_color == "green":
            status = "ok"
            role = "HEALER"
        elif st_color == "white":
            status = "ok"
            role = "OTHER"
        elif st_color == "yellow":
            status = "out_of_range"
        elif st_color == "red":
            status = "dead"
        elif st_color == "black":
            status = "absent"
        elif st_color == "magenta":
            status = "unknown"
        else:
            status = "unreadable"

        hp_pct: int | None = None
        mp_pct: int | None = None
        not_mana = False
        if status in ("ok", "out_of_range"):
            hp_pct, _ = _decode_bar_percent(
                sample_rgb,
                top_left,
                bottom_right,
                HEXPARTY_HP_START_U,
                row_v,
                "green",
                tolerance=tolerance,
            )
            if hp_pct is None:
                status = "unreadable"
            elif power_scope == "all" or (power_scope == "playerOnly" and row_idx == 0):
                mp_pct, not_mana = _decode_bar_percent(
                    sample_rgb,
                    top_left,
                    bottom_right,
                    HEXPARTY_MP_START_U,
                    row_v,
                    "cyan",
                    allow_not_mana=True,
                    tolerance=tolerance,
                )

        units[unit] = HexPartyUnitReading(
            unit=unit,
            status=status,
            role=role,
            hp_pct=hp_pct,
            mp_pct=mp_pct,
            not_mana=not_mana,
        )

    return HexPartySnapshot(valid=True, power_scope=power_scope, units=units)


def find_hexparty_in_image(
    width: int,
    height: int,
    sample_rgb: Callable[[int, int], RGB | None],
    *,
    tolerance: int = HEXPARTY_DEFAULT_TOLERANCE,
) -> tuple[Position, Position, PowerScope] | None:
    """화면 전체에서 HexParty 상·하단 시그니처 마커를 스캔해 핵심 영역을 찾는다.

    반환: (top_left, bottom_right, power_scope) 또는 None.
    """
    if width < 32 or height < 16:
        return None

    # 상단 마커 1칸(마젠타)을 찾은 뒤 우측으로 시안·노랑 전이를 추적해 cell_w 추정.
    for y in range(1, height - 10, 2):
        x = 0
        while x < width - 12:
            if classify_primary_rgb(sample_rgb(x, y), tolerance=tolerance) != "magenta":
                x += 2
                continue
            # 마젠타 런의 시작/끝을 정밀 탐색
            run_start = x
            while (
                run_start > 0
                and classify_primary_rgb(sample_rgb(run_start - 1, y), tolerance=tolerance)
                == "magenta"
            ):
                run_start -= 1
            run_end = x
            while (
                run_end + 1 < width
                and classify_primary_rgb(sample_rgb(run_end + 1, y), tolerance=tolerance)
                == "magenta"
            ):
                run_end += 1
            cell_w = run_end - run_start + 1
            x = run_end + 1
            if not (2 <= cell_w <= 20):
                continue

            # 시안, 노랑, MP모드 칸 확인
            c1 = classify_primary_rgb(
                sample_rgb(run_start + int(round(cell_w * 1.5)), y), tolerance=tolerance
            )
            if c1 != "cyan":
                continue
            c2 = classify_primary_rgb(
                sample_rgb(run_start + int(round(cell_w * 2.5)), y), tolerance=tolerance
            )
            if c2 != "yellow":
                continue
            c3 = classify_primary_rgb(
                sample_rgb(run_start + int(round(cell_w * 3.5)), y), tolerance=tolerance
            )
            if c3 not in POWER_SCOPE_BY_COLOR:
                continue

            # 마젠타 칸의 세로 범위(top..top+cell_h-1) 측정
            mid_x = run_start + cell_w // 2
            top_y = y
            while (
                top_y > 0
                and classify_primary_rgb(sample_rgb(mid_x, top_y - 1), tolerance=tolerance)
                == "magenta"
            ):
                top_y -= 1
            bot_cell_y = y
            while (
                bot_cell_y + 1 < height
                and classify_primary_rgb(
                    sample_rgb(mid_x, bot_cell_y + 1), tolerance=tolerance
                )
                == "magenta"
            ):
                bot_cell_y += 1
            cell_h = bot_cell_y - top_y + 1
            if not (2 <= cell_h <= 20):
                continue

            # 추정 scale 기준으로 하단 마커(cyan→magenta→yellow→green)를 직접 탐색해
            # 비정수 WoW UI Scale에서도 정확한 bottom_right를 확정한다.
            scale_x = cell_w / HEXPARTY_CELL_W
            scale_y = cell_h / HEXPARTY_CELL_H
            est_bot_y = top_y + int(round(24 * scale_y))
            y_lo = max(top_y + cell_h * 3, est_bot_y - max(10, cell_h * 3))
            y_hi = min(height - 2, est_bot_y + max(12, cell_h * 4))
            est_bot_x = run_start + int(round(HEXPARTY_BOTTOM_MARKER_START_U * scale_x))
            x_lo = max(run_start + cell_w * 4, est_bot_x - max(20, cell_w * 6))
            x_hi = min(width - 4, est_bot_x + max(24, cell_w * 7))

            for by in range(y_lo, y_hi + 1):
                bx = x_lo
                while bx <= x_hi:
                    if classify_primary_rgb(sample_rgb(bx, by), tolerance=tolerance) != "cyan":
                        bx += 1
                        continue
                    c_end = bx
                    while (
                        c_end + 1 < width
                        and classify_primary_rgb(sample_rgb(c_end + 1, by), tolerance=tolerance)
                        == "cyan"
                    ):
                        c_end += 1
                    b_cw = c_end - bx + 1
                    if not (2 <= b_cw <= 20):
                        bx = c_end + 1
                        continue
                    m_x = c_end + 1
                    if classify_primary_rgb(sample_rgb(m_x, by), tolerance=tolerance) != "magenta":
                        bx = c_end + 1
                        continue
                    # 하단 마커 4번째 칸(green)의 오른쪽 끝 탐색
                    g_end = c_end + 1
                    seen_y = False
                    seen_g = False
                    scan_limit = min(width - 1, bx + b_cw * 5)
                    cur = m_x
                    while cur <= scan_limit:
                        col = classify_primary_rgb(sample_rgb(cur, by), tolerance=tolerance)
                        if col == "yellow":
                            seen_y = True
                        elif col == "green" and seen_y:
                            seen_g = True
                            g_end = cur
                        elif seen_g:
                            break
                        cur += 1
                    if not seen_g:
                        bx = c_end + 1
                        continue
                    # 하단 마커 아래쪽 끝(bot_y_end) 측정
                    bot_y_end = by
                    while (
                        bot_y_end + 1 < height
                        and classify_primary_rgb(sample_rgb(g_end, bot_y_end + 1), tolerance=tolerance)
                        == "green"
                    ):
                        bot_y_end += 1
                    tl = (run_start, top_y)
                    br = (g_end, bot_y_end)
                    snap = decode_hexparty_grid(sample_rgb, tl, br, tolerance=tolerance)
                    if snap.valid:
                        return (tl, br, snap.power_scope)
                    bx = c_end + 1
    return None


# ---------------------------------------------------------------------------
# 조건 및 동적 대상 선택 판정
# ---------------------------------------------------------------------------

HistoryEntry = tuple[float, int]


def metric_delta(
    history: Sequence[HistoryEntry],
    now: float,
    current: int,
    window_ms: int,
    mode: DeltaMode,
) -> int:
    """최근 window_ms 동안의 변화 폭(급감: 최고값-현재, 급증: 현재-최저값)."""
    cutoff = now - max(0, window_ms) / 1000.0
    values = [v for ts, v in history if ts >= cutoff]
    if not values:
        return 0
    if mode == "drop":
        return max(0, max(values) - current)
    return max(0, current - min(values))


def _unit_metric_value(
    reading: HexPartyUnitReading | None, metric: Literal["health", "power"]
) -> int | None:
    if reading is None or reading.status != "ok":
        return None
    return reading.hp_pct if metric == "health" else reading.mp_pct


def _value_matches_filter(
    value: int | None,
    history: Sequence[HistoryEntry],
    now: float,
    *,
    min_pct: int | None,
    max_pct: int | None,
    delta_mode: DeltaMode | None,
    delta_pct: int | None,
    delta_window_ms: int,
) -> bool:
    if value is None:
        return False
    if min_pct is not None and value < min_pct:
        return False
    if max_pct is not None and value > max_pct:
        return False
    if delta_mode is not None and delta_pct is not None and delta_pct > 0:
        if metric_delta(history, now, value, delta_window_ms, delta_mode) < delta_pct:
            return False
    return True


def hexparty_condition_valid(cond: HexPartyCondition) -> bool:
    if not cond.source.strip():
        return False
    has_range = cond.min_pct is not None or cond.max_pct is not None
    has_delta = (
        cond.delta_mode in ("drop", "rise")
        and cond.delta_pct is not None
        and cond.delta_pct > 0
    )
    if not has_range and not has_delta:
        return False
    if (
        cond.min_pct is not None
        and cond.max_pct is not None
        and cond.min_pct > cond.max_pct
    ):
        return False
    return True


def hexparty_condition_matches(
    cond: HexPartyCondition,
    snapshot: HexPartySnapshot | None,
    histories: Mapping[tuple[str, str], Sequence[HistoryEntry]],
    now: float,
) -> bool:
    if snapshot is None or not snapshot.valid:
        return False

    def unit_ok(unit: str) -> bool:
        reading = snapshot.units.get(unit)
        val = _unit_metric_value(reading, cond.metric)
        hist = histories.get((unit, cond.metric), ())
        return _value_matches_filter(
            val,
            hist,
            now,
            min_pct=cond.min_pct,
            max_pct=cond.max_pct,
            delta_mode=cond.delta_mode,
            delta_pct=cond.delta_pct,
            delta_window_ms=cond.delta_window_ms,
        )

    if cond.target == "party_count":
        matched = sum(1 for u in HEXPARTY_UNITS if unit_ok(u))
        return matched >= max(1, int(cond.min_count or 1))
    if cond.target == "tank":
        tanks = [
            u
            for u in HEXPARTY_UNITS
            if (r := snapshot.units.get(u)) is not None
            and r.status == "ok"
            and r.role == "TANK"
        ]
        return any(unit_ok(u) for u in tanks)
    return unit_ok(cond.target)


def evaluate_hexparty_action(
    action: HexPartyAction,
    snapshot: HexPartySnapshot | None,
    histories: Mapping[tuple[str, str], Sequence[HistoryEntry]],
    now: float,
    *,
    blocked_units: Collection[str] = (),
) -> str | None:
    """동적 대상 선택 동작의 최종 대상 유닛 반환(없으면 None).

    필터는 실제 %로 거르고, 우선순위 비교 시에만 탱커 가중치를 적용한다.
    `blocked_units`에 포함된 유닛(대상별 쿨다운 중)은 후보에서 제외한다.
    """
    if snapshot is None or not snapshot.valid:
        return None

    weight = max(0, min(HEXPARTY_MAX_TANK_WEIGHT_PCT, int(action.tank_weight_pct or 0)))
    candidates: list[tuple[int, int, int, str]] = []

    for idx, unit in enumerate(HEXPARTY_UNITS):
        if unit in blocked_units:
            continue
        if action.scope == "non_self" and unit == "player":
            continue
        reading = snapshot.units.get(unit)
        if reading is None or reading.status != "ok":
            continue
        if action.scope == "tank" and reading.role != "TANK":
            continue
        val = _unit_metric_value(reading, action.metric)
        hist = histories.get((unit, action.metric), ())
        if not _value_matches_filter(
            val,
            hist,
            now,
            min_pct=action.min_pct,
            max_pct=action.max_pct,
            delta_mode=action.delta_mode,
            delta_pct=action.delta_pct,
            delta_window_ms=action.delta_window_ms,
        ):
            continue
        assert val is not None
        is_tank = 0 if reading.role == "TANK" else 1
        if action.select_by == "largest_drop":
            drop = metric_delta(hist, now, val, action.delta_window_ms, "drop")
            score = -(drop + (weight if is_tank == 0 else 0))
        else:
            score = val - (weight if is_tank == 0 else 0)
        candidates.append((score, is_tank, idx, unit))

    if not candidates:
        return None
    candidates.sort()
    return candidates[0][3]


# ---------------------------------------------------------------------------
# 표시용 문자열
# ---------------------------------------------------------------------------


def unit_label(unit: str) -> str:
    labels = {
        "player": txt("Player", "본인"),
        "party1": "P1",
        "party2": "P2",
        "party3": "P3",
        "party4": "P4",
        "tank": txt("Tank", "탱커"),
        "party_count": txt("Party", "파티"),
    }
    return labels.get(unit, unit)


def hexparty_condition_text(cond: HexPartyCondition) -> str:
    parts = [unit_label(cond.target)]
    if cond.target == "party_count":
        parts.append(f"≥{max(1, cond.min_count)}")
    parts.append("HP" if cond.metric == "health" else "MP")
    lo, hi = cond.min_pct, cond.max_pct
    if lo is not None and hi is not None:
        parts.append(f"={lo}%" if lo == hi else f"{lo}~{hi}%")
    elif lo is not None:
        parts.append(f"≥{lo}%")
    elif hi is not None:
        parts.append(f"≤{hi}%")
    if cond.delta_mode and cond.delta_pct:
        sign = "-" if cond.delta_mode == "drop" else "+"
        parts.append(f"{sign}{cond.delta_pct}%/{cond.delta_window_ms / 1000:.1f}s")
    return " ".join(parts)


def hexparty_action_text(action: HexPartyAction) -> str:
    scope_txt = {
        "all": txt("Party", "파티"),
        "tank": txt("Tank", "탱커"),
        "non_self": txt("Allies", "아군"),
    }.get(action.scope, action.scope)
    parts = [scope_txt, "HP" if action.metric == "health" else "MP"]
    lo, hi = action.min_pct, action.max_pct
    if lo is not None and hi is not None:
        parts.append(f"{lo}~{hi}%")
    elif hi is not None:
        parts.append(f"≤{hi}%")
    elif lo is not None:
        parts.append(f"≥{lo}%")
    if action.delta_mode and action.delta_pct:
        sign = "-" if action.delta_mode == "drop" else "+"
        parts.append(f"{sign}{action.delta_pct}%")
    if action.tank_weight_pct > 0:
        parts.append(txt("T-{w}%", "탱-{w}%", w=action.tank_weight_pct))
    if action.unit_cooldown_ms > 0:
        parts.append(
            txt(
                "{s:.1f}s/unit",
                "{s:.1f}초/대상",
                s=action.unit_cooldown_ms / 1000.0,
            )
        )
    return " ".join(parts)


def hexparty_unit_summary(reading: HexPartyUnitReading) -> str:
    """실행 창 미니 모니터 한 줄 요약."""
    name = unit_label(reading.unit)
    if reading.status == "absent":
        return f"{name}: —"
    if reading.status == "dead":
        return f"{name}: {txt('Dead', '사망')}"
    if reading.status == "out_of_range":
        hp = f"{reading.hp_pct}%" if reading.hp_pct is not None else "?"
        return f"{name}: {txt('OOR', '거리밖')} ({hp})"
    if reading.status != "ok":
        return f"{name}: ?"
    role_tag = (
        f"[{txt('T', '탱')}]"
        if reading.role == "TANK"
        else f"[{txt('H', '힐')}]"
        if reading.role == "HEALER"
        else ""
    )
    hp = f"HP {reading.hp_pct}%" if reading.hp_pct is not None else "HP ?"
    if reading.mp_pct is not None:
        return f"{name}{role_tag} {hp} / MP {reading.mp_pct}%"
    return f"{name}{role_tag} {hp}"
