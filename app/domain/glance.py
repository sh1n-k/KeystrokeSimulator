"""Glance 애드온 동기화(`/gl sync`) 마커 디코딩 및 게이지·상태·슬롯 자동 추출 순수 로직.

OS·Qt 의존이 없으며, Glance `Core/Cells.lua`의 `/gl sync` 규격과 1:1 대응한다.
- 좌측 마커 7칸(각 4px, 행 왼쪽 바깥 2px): [magenta, cyan, yellow, id_hi, id_lo, param_hi, param_lo]
- 우측 마커 3칸(각 4px, 행 오른쪽 바깥 2px): [yellow, cyan, magenta]
- ID 1..15: 게이지 행 (`param` = 칸 수, 홀수 칸=채움 색 / 짝수 칸=빈 칸 색)
- ID 16..23: 단일 상태 박스 (`param` = 상태 색 수, 본체를 상태 색 세로 줄무늬로 분할)
- ID 28..31: 다중 슬롯 창 (`param` = 최대 슬롯 수, 활성 슬롯마다 상태 색 세로 줄무늬)
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from app.domain.gauge import gauge_cell_points
from app.domain.models import MAX_GAUGE_CELLS, MIN_GAUGE_CELLS, Position
from app.utils.i18n import txt

RGB = tuple[int, int, int]
Primary6 = Literal["red", "green", "blue", "cyan", "magenta", "yellow"]

GLANCE_SYNC_CELL_W = 6
GLANCE_SYNC_GAP = 2
GLANCE_LEFT_BLOCKS = 7
GLANCE_RIGHT_BLOCKS = 3
# ResourceUI 최대 폭 400px + 슬롯 창(6*64+10=394px) + 여유
GLANCE_MAX_ROW_LOGICAL_W = 460

GLANCE_PALETTE_INDEX: dict[Primary6, int] = {
    "red": 0,
    "green": 1,
    "blue": 2,
    "cyan": 3,
    "magenta": 4,
    "yellow": 5,
}
GLANCE_LEFT_SIG: tuple[Primary6, Primary6, Primary6] = ("magenta", "cyan", "yellow")
GLANCE_RIGHT_SIG: tuple[Primary6, Primary6, Primary6] = ("yellow", "cyan", "magenta")


@dataclass(frozen=True)
class GlanceRowSpec:
    sync_id: int
    row_key: str
    en_name: str
    ko_name: str

    def default_name(self) -> str:
        return txt(self.en_name, self.ko_name)


@dataclass(frozen=True)
class GlanceStateMeta:
    key: str
    en_label: str
    ko_label: str

    def label(self) -> str:
        return txt(self.en_label, self.ko_label)


@dataclass(frozen=True)
class GlanceBoxSpec:
    sync_id: int
    key: str
    en_name: str
    ko_name: str
    states: tuple[GlanceStateMeta, ...]
    default_state_index: int = 0
    # True이면 각 상태를 개별 항목으로 펼쳐 생성 후보에 올린다(예: 드루이드 변신 폼).
    expand_states: bool = False
    # expand_states=True일 때 기본 체크할 상태 키 집합
    default_checked_keys: frozenset[str] = frozenset()

    def default_name(self) -> str:
        return txt(self.en_name, self.ko_name)


@dataclass(frozen=True)
class GlanceSlotSpec:
    sync_id: int
    key: str
    en_prefix: str
    ko_prefix: str
    states: tuple[GlanceStateMeta, ...]
    default_state_index: int
    has_icon_above: bool = True

    def slot_name(self, slot_index: int) -> str:
        return f"{txt(self.en_prefix, self.ko_prefix)} {slot_index}"


GLANCE_ROW_SPECS: dict[int, GlanceRowSpec] = {
    1: GlanceRowSpec(1, "player_health", "Health", "체력"),
    2: GlanceRowSpec(2, "player_power", "Power", "자원"),
    3: GlanceRowSpec(3, "player_combo", "Combo Points", "연계 점수"),
    4: GlanceRowSpec(4, "pet_health", "Pet Health", "소환수 체력"),
    5: GlanceRowSpec(5, "pet_power", "Pet Power", "소환수 자원"),
    6: GlanceRowSpec(6, "target_health", "Target Health", "적 체력"),
    7: GlanceRowSpec(7, "engaged", "Engaged Enemies", "주변 적 수"),
    8: GlanceRowSpec(8, "threat_gauge", "Threat", "위협"),
    9: GlanceRowSpec(9, "level_diff_gauge", "Level Diff", "레벨 차이"),
    10: GlanceRowSpec(10, "totem_fire", "Fire Totem", "불 토템"),
    11: GlanceRowSpec(11, "totem_earth", "Earth Totem", "대지 토템"),
    12: GlanceRowSpec(12, "totem_water", "Water Totem", "물 토템"),
    13: GlanceRowSpec(13, "totem_air", "Air Totem", "바람 토템"),
    14: GlanceRowSpec(14, "hawk_1", "Hawk 1", "매 1"),
    15: GlanceRowSpec(15, "hawk_2", "Hawk 2", "매 2"),
}

GLANCE_BOX_SPECS: dict[int, GlanceBoxSpec] = {
    16: GlanceBoxSpec(
        16,
        "combat",
        "In Combat",
        "전투 중",
        (
            GlanceStateMeta("combat", "In Combat", "전투 중"),
            GlanceStateMeta("idle", "Out of Combat", "비전투"),
        ),
        default_state_index=0,
    ),
    17: GlanceBoxSpec(
        17,
        "cast",
        "Casting",
        "시전 중",
        (
            GlanceStateMeta("cast", "Casting", "시전 중"),
            GlanceStateMeta("end", "Cast Ending", "시전 막바지"),
        ),
        default_state_index=0,
    ),
    18: GlanceBoxSpec(
        18,
        "target_cast",
        "Target Interruptible",
        "적 - 차단 가능",
        (GlanceStateMeta("kick", "Interruptible", "차단 가능"),),
        default_state_index=0,
    ),
    19: GlanceBoxSpec(
        19,
        "auto_repeat",
        "Ranged Auto",
        "원거리 자동 공격",
        (
            GlanceStateMeta("on", "On", "켜짐"),
            GlanceStateMeta("off", "Off", "꺼짐"),
        ),
        default_state_index=0,
    ),
    20: GlanceBoxSpec(
        20,
        "druid_form",
        "Form",
        "변신",
        (
            GlanceStateMeta("caster", "Form - Caster", "변신 - 인간"),
            GlanceStateMeta("cat", "Form - Cat", "변신 - 표범"),
            GlanceStateMeta("bear", "Form - Bear", "변신 - 곰"),
            GlanceStateMeta("travel", "Form - Travel", "변신 - 치타"),
            GlanceStateMeta("moonkin", "Form - Moonkin", "변신 - 달빛야수"),
        ),
        default_state_index=1,
        expand_states=True,
        default_checked_keys=frozenset({"cat", "bear"}),
    ),
    21: GlanceBoxSpec(
        21,
        "threat_box",
        "Threat - Tanking",
        "위협 - 탱킹",
        (
            GlanceStateMeta("none", "None", "없음"),
            GlanceStateMeta("safe", "Safe", "안전"),
            GlanceStateMeta("warn", "Warning", "경고"),
            GlanceStateMeta("insecure", "Insecure", "불안정"),
            GlanceStateMeta("tanking", "Tanking", "탱킹"),
        ),
        default_state_index=4,
    ),
    22: GlanceBoxSpec(
        22,
        "level_diff_box",
        "Level Diff",
        "레벨 차이",
        (
            GlanceStateMeta("trivial", "Trivial", "낮음"),
            GlanceStateMeta("easy", "Easy", "쉬움"),
            GlanceStateMeta("fair", "Fair", "보통"),
            GlanceStateMeta("difficult", "Difficult", "어려움"),
            GlanceStateMeta("impossible", "Impossible", "위험"),
        ),
        default_state_index=3,
    ),
    23: GlanceBoxSpec(
        23,
        "moving",
        "Moving",
        "이동 중",
        (
            GlanceStateMeta("moving", "Moving", "이동 중"),
            GlanceStateMeta("still", "Standing", "정지 중"),
        ),
        default_state_index=0,
    ),
}

GLANCE_SLOT_SPECS: dict[int, GlanceSlotSpec] = {
    28: GlanceSlotSpec(
        28,
        "target_cues",
        "Target Effect",
        "적 효과",
        (
            GlanceStateMeta("none", "Missing", "없음"),
            GlanceStateMeta("ok", "Active", "유지 중"),
            GlanceStateMeta("warn", "Ending", "곧 만료"),
        ),
        default_state_index=1,
        has_icon_above=True,
    ),
    29: GlanceSlotSpec(
        29,
        "cooldowns",
        "Ready",
        "가능",
        (
            GlanceStateMeta("ready", "Ready", "사용 가능"),
            GlanceStateMeta("soon", "Soon", "곧 가능"),
            GlanceStateMeta("blocked", "Blocked", "사용 불가"),
        ),
        default_state_index=0,
        has_icon_above=True,
    ),
    30: GlanceSlotSpec(
        30,
        "self_auras",
        "Self Effect",
        "내 효과",
        (
            GlanceStateMeta("none", "Missing", "없음"),
            GlanceStateMeta("ok", "Active", "유지 중"),
            GlanceStateMeta("warn", "Ending", "곧 만료"),
        ),
        default_state_index=1,
        has_icon_above=True,
    ),
    31: GlanceSlotSpec(
        31,
        "range",
        "Range",
        "사거리",
        (
            GlanceStateMeta("in", "In Range", "사거리 안"),
            GlanceStateMeta("out", "Out of Range", "사거리 밖"),
            GlanceStateMeta("close", "Too Close", "최소 사거리"),
        ),
        default_state_index=0,
        has_icon_above=False,
    ),
}


@dataclass(frozen=True)
class DetectedGlanceGauge:
    """화면에서 감지된 Glance 게이지 1개."""

    sync_id: int
    row_key: str
    default_name: str
    cells: int
    start_position: Position
    end_position: Position
    fill_rgb: RGB
    empty_rgb: RGB
    # (left, top, width, height) 화면 절대 좌표 기준 행 영역
    row_rect: tuple[int, int, int, int]
    # 모든 측정점이 홀수=채움 색, 짝수=빈 칸 색으로 정확히 일치하는지 여부
    verified: bool


@dataclass(frozen=True)
class GlanceStateOption:
    """상태 박스·슬롯에서 추출된 상태별 색상 선택지."""

    key: str
    label: str
    rgb: RGB


@dataclass(frozen=True)
class DetectedGlancePixel:
    """화면에서 감지된 Glance 픽셀 상태(단일 상태 박스 또는 주문/사거리 슬롯) 1건."""

    sync_id: int
    item_key: str
    category: Literal["box", "slot"]
    default_name: str
    position: Position
    states: tuple[GlanceStateOption, ...]
    default_state_index: int
    # 썸네일 크롭 영역 (화면 절대 좌표: left, top, width, height)
    crop_rect: tuple[int, int, int, int]
    default_checked: bool = True
    slot_index: int | None = None
    # 자동 매칭용 영문/한글 후보 이름
    match_aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class DetectedGlanceAll:
    gauges: tuple[DetectedGlanceGauge, ...] = ()
    pixels: tuple[DetectedGlancePixel, ...] = ()


def classify_glance_primary(rgb: Sequence[int] | None) -> Primary6 | None:
    """RGB 픽셀을 고대비 6원색으로 분류한다.

    macOS Display P3→sRGB 변환에서 꺼진 채널이 최대 ~135까지 올라가는 특성을
    고려해 켜진 채널(>=190)과 꺼진 채널(<=155)의 대비(>=65)로 분류한다.
    """
    if rgb is None or len(rgb) < 3:
        return None
    r, g, b = int(rgb[0]), int(rgb[1]), int(rgb[2])
    high_thr = 190
    low_thr = 155
    bits = (r >= high_thr, g >= high_thr, b >= high_thr)
    highs = [c for c, is_hi in zip((r, g, b), bits, strict=True) if is_hi]
    lows = [c for c, is_hi in zip((r, g, b), bits, strict=True) if not is_hi]
    if not highs or not lows:
        return None
    if max(lows) > low_thr or (min(highs) - max(lows)) < 65:
        return None
    by_bits: dict[tuple[bool, bool, bool], Primary6] = {
        (True, False, False): "red",
        (False, True, False): "green",
        (False, False, True): "blue",
        (False, True, True): "cyan",
        (True, False, True): "magenta",
        (True, True, False): "yellow",
    }
    return by_bits.get(bits)


def _scan_next_color_run(
    width: int,
    y: int,
    start_x: int,
    max_gap: int,
    target: Primary6,
    sample_rgb: Callable[[int, int], RGB | None],
) -> tuple[int, int] | None:
    """`start_x`부터 최대 `max_gap`px의 경계 블렌딩을 건너뛰어 `target` 색 런 `(start, end)`를 찾는다."""
    limit = min(width - 1, start_x + max_gap)
    x = start_x
    while x <= limit:
        col = classify_glance_primary(sample_rgb(x, y))
        if col == target:
            rs = x
            re = x
            while (
                re + 1 < width
                and classify_glance_primary(sample_rgb(re + 1, y)) == target
            ):
                re += 1
            return (rs, re)
        if col is not None:
            return None
        x += 1
    return None


def _sample_primary_near(
    width: int,
    cx: int,
    cy: int,
    sample_rgb: Callable[[int, int], RGB | None],
) -> Primary6 | None:
    for dx in (0, -1, 1):
        px = cx + dx
        if 0 <= px < width:
            col = classify_glance_primary(sample_rgb(px, cy))
            if col is not None:
                return col
    return None


def _find_right_markers(
    width: int,
    cy: int,
    start_x: int,
    max_x: int,
    pitch: float,
    sample_rgb: Callable[[int, int], RGB | None],
) -> list[int]:
    """`cy` 행의 `start_x..max_x` 범위에서 우측 종료 마커(yellow→cyan→magenta) 후보의 시작 x들을 찾는다."""
    min_run = max(1, int(round(pitch * 0.35)))
    max_run = max(min_run + 3, int(round(pitch * 1.7)))
    blend_gap = max(2, int(round(pitch * 0.6)))
    found: list[int] = []
    x = start_x
    limit = min(width - 3, max_x)
    while x <= limit:
        if classify_glance_primary(sample_rgb(x, cy)) != GLANCE_RIGHT_SIG[0]:
            x += 1
            continue
        run_start = x
        while (
            run_start > start_x
            and classify_glance_primary(sample_rgb(run_start - 1, cy))
            == GLANCE_RIGHT_SIG[0]
        ):
            run_start -= 1
        run_end = x
        while (
            run_end + 1 < width
            and classify_glance_primary(sample_rgb(run_end + 1, cy))
            == GLANCE_RIGHT_SIG[0]
        ):
            run_end += 1
        rw = run_end - run_start + 1
        x = run_end + 1
        if not (min_run <= rw <= max_run):
            continue
        c1 = _scan_next_color_run(
            width, cy, run_end + 1, blend_gap, GLANCE_RIGHT_SIG[1], sample_rgb
        )
        if c1 is None:
            continue
        c2 = _scan_next_color_run(
            width, cy, c1[1] + 1, blend_gap, GLANCE_RIGHT_SIG[2], sample_rgb
        )
        if c2 is None:
            continue
        span = c2[1] - run_start + 1
        if pitch * 1.8 <= span <= pitch * 4.2:
            found.append(run_start)
            x = c2[1] + 1
    return found


def _decode_gauge_row(
    spec: GlanceRowSpec,
    cells: int,
    row_left: int,
    row_right: int,
    top_y: int,
    row_h: int,
    cy: int,
    scale: float,
    sample_rgb: Callable[[int, int], RGB | None],
) -> DetectedGlanceGauge | None:
    if not (MIN_GAUGE_CELLS <= cells <= min(35, MAX_GAUGE_CELLS)):
        return None
    row_w = row_right - row_left + 1
    if row_w < cells * 2:
        return None
    cell_gap = (1 if cells > 10 else 2) * scale
    cell_w = (row_w - (cells - 1) * cell_gap) / cells
    if cell_w < 1.0:
        return None

    x0 = int(round(row_left + cell_w / 2.0))
    x1 = int(round(row_left + cell_w + cell_gap + cell_w / 2.0))
    x_last = int(round(row_right - cell_w / 2.0))

    fill_rgb = sample_rgb(x0, cy)
    empty_rgb = sample_rgb(x1, cy)
    if fill_rgb is None or empty_rgb is None or fill_rgb == empty_rgb:
        return None

    start_pos = (x0, cy)
    end_pos = (x_last, cy)
    pts = gauge_cell_points(start_pos, end_pos, cells)
    verified = all(
        sample_rgb(px, py) == (fill_rgb if idx % 2 == 0 else empty_rgb)
        for idx, (px, py) in enumerate(pts)
    )
    return DetectedGlanceGauge(
        sync_id=spec.sync_id,
        row_key=spec.row_key,
        default_name=spec.default_name(),
        cells=cells,
        start_position=start_pos,
        end_position=end_pos,
        fill_rgb=fill_rgb,
        empty_rgb=empty_rgb,
        row_rect=(row_left, top_y, row_w, row_h),
        verified=verified,
    )


def _decode_box_row(
    spec: GlanceBoxSpec,
    count: int,
    row_left: int,
    row_right: int,
    top_y: int,
    row_h: int,
    cy: int,
    sample_rgb: Callable[[int, int], RGB | None],
) -> list[DetectedGlancePixel]:
    row_w = row_right - row_left + 1
    expected = len(spec.states)
    if count != expected or row_w < max(4, expected * 2):
        return []
    stripe_w = row_w / expected
    options: list[GlanceStateOption] = []
    for idx, meta in enumerate(spec.states):
        sx = int(round(row_left + (idx + 0.5) * stripe_w))
        rgb = sample_rgb(sx, cy)
        if rgb is None:
            return []
        options.append(GlanceStateOption(key=meta.key, label=meta.label(), rgb=rgb))

    center = (row_left + row_w // 2, cy)
    crop = (row_left, top_y, row_w, row_h)
    if spec.expand_states:
        out: list[DetectedGlancePixel] = []
        for meta, opt in zip(spec.states, options, strict=True):
            out.append(
                DetectedGlancePixel(
                    sync_id=spec.sync_id,
                    item_key=f"{spec.key}:{meta.key}",
                    category="box",
                    default_name=opt.label,
                    position=center,
                    states=(opt,),
                    default_state_index=0,
                    crop_rect=crop,
                    default_checked=meta.key in spec.default_checked_keys,
                    match_aliases=(meta.en_label, meta.ko_label),
                )
            )
        return out

    return [
        DetectedGlancePixel(
            sync_id=spec.sync_id,
            item_key=spec.key,
            category="box",
            default_name=spec.default_name(),
            position=center,
            states=tuple(options),
            default_state_index=spec.default_state_index,
            crop_rect=crop,
            default_checked=True,
            match_aliases=(spec.en_name, spec.ko_name),
        )
    ]


def _decode_slot_row(
    spec: GlanceSlotSpec,
    max_slots: int,
    row_left: int,
    row_right: int,
    top_y: int,
    row_h: int,
    cy: int,
    scale: float,
    sample_rgb: Callable[[int, int], RGB | None],
) -> list[DetectedGlancePixel]:
    row_w = row_right - row_left + 1
    if max_slots < 1 or max_slots > 12 or row_w < max_slots * 4:
        return []
    gap_px = 2.0 * scale
    slot_w = (row_w - (max_slots - 1) * gap_px) / max_slots
    if slot_w < 3.0:
        return []
    n_states = len(spec.states)
    stripe_w = slot_w / n_states

    results: list[DetectedGlancePixel] = []
    for slot_idx in range(max_slots):
        s_left = row_left + slot_idx * (slot_w + gap_px)
        rgbs: list[RGB] = []
        valid = True
        for st_idx in range(n_states):
            sx = int(round(s_left + (st_idx + 0.5) * stripe_w))
            rgb = sample_rgb(sx, cy)
            if rgb is None:
                valid = False
                break
            rgbs.append(rgb)
        # 빈 슬롯은 줄무늬가 그려지지 않아 세 지점이 모두 동일한 배경색으로 읽힌다.
        if not valid or len(set(rgbs)) < 2:
            continue

        options = tuple(
            GlanceStateOption(key=meta.key, label=meta.label(), rgb=rgb)
            for meta, rgb in zip(spec.states, rgbs, strict=True)
        )
        cx = int(round(s_left + slot_w / 2.0))
        slot_num = slot_idx + 1
        if spec.has_icon_above:
            icon_h = int(round(slot_w)) + int(round(2.0 * scale))
            crop_top = max(0, top_y - icon_h)
            crop_h = (top_y + row_h) - crop_top
        else:
            crop_top = top_y
            crop_h = row_h
        crop_rect = (int(round(s_left)), crop_top, max(1, int(round(slot_w))), crop_h)
        results.append(
            DetectedGlancePixel(
                sync_id=spec.sync_id,
                item_key=f"{spec.key}:{slot_num}",
                category="slot",
                default_name=spec.slot_name(slot_num),
                position=(cx, cy),
                states=options,
                default_state_index=spec.default_state_index,
                crop_rect=crop_rect,
                default_checked=True,
                slot_index=slot_num,
                match_aliases=(
                    f"{spec.en_prefix} {slot_num}",
                    f"{spec.ko_prefix} {slot_num}",
                ),
            )
        )
    return results


def find_glance_all_in_image(
    width: int,
    height: int,
    sample_rgb: Callable[[int, int], RGB | None],
) -> DetectedGlanceAll:
    """화면 전체에서 Glance `/gl sync` 마커를 스캔해 게이지·상태 박스·슬롯을 모두 반환한다."""
    if width < 40 or height < 4:
        return DetectedGlanceAll()

    gauges_by_id: dict[int, DetectedGlanceGauge] = {}
    pixels_by_id: dict[int, list[DetectedGlancePixel]] = {}

    for y in range(1, height - 1, 2):
        x = 0
        while x < width - 20:
            if classify_glance_primary(sample_rgb(x, y)) != GLANCE_LEFT_SIG[0]:
                x += 2
                continue
            run_start = x
            while (
                run_start > 0
                and classify_glance_primary(sample_rgb(run_start - 1, y))
                == GLANCE_LEFT_SIG[0]
            ):
                run_start -= 1
            run_end = x
            while (
                run_end + 1 < width
                and classify_glance_primary(sample_rgb(run_end + 1, y))
                == GLANCE_LEFT_SIG[0]
            ):
                run_end += 1
            cw = run_end - run_start + 1
            x = run_end + 1
            if not (1 <= cw <= 32):
                continue

            # 경계 안티앨리어싱을 허용하며 시그니처 2·3번째 칸(cyan, yellow) 런 탐색
            blend_gap = max(2, int(round(cw * 0.8)))
            c1_run = _scan_next_color_run(
                width, y, run_end + 1, blend_gap, GLANCE_LEFT_SIG[1], sample_rgb
            )
            if c1_run is None:
                continue
            c2_run = _scan_next_color_run(
                width, y, c1_run[1] + 1, blend_gap, GLANCE_LEFT_SIG[2], sample_rgb
            )
            if c2_run is None:
                continue
            # 3칸 전체 폭(magenta 시작~yellow 끝)으로 칸 간격(pitch)을 정밀 계산
            pitch = (c2_run[1] - run_start + 1) / 3.0
            if not (2.0 <= pitch <= 32.0):
                continue

            mid_x = run_start + cw // 2
            top_y = y
            while (
                top_y > 0
                and classify_glance_primary(sample_rgb(mid_x, top_y - 1))
                == GLANCE_LEFT_SIG[0]
            ):
                top_y -= 1
            bot_y = y
            while (
                bot_y + 1 < height
                and classify_glance_primary(sample_rgb(mid_x, bot_y + 1))
                == GLANCE_LEFT_SIG[0]
            ):
                bot_y += 1
            row_h = bot_y - top_y + 1
            if row_h < 3:
                continue
            cy = (top_y + bot_y) // 2

            digits: list[int] = []
            last_color: Primary6 | None = None
            for block_idx in range(3, GLANCE_LEFT_BLOCKS):
                sx = run_start + int(round((block_idx + 0.5) * pitch))
                if sx >= width:
                    break
                col = _sample_primary_near(width, sx, cy, sample_rgb)
                if col is None:
                    break
                digits.append(GLANCE_PALETTE_INDEX[col])
                last_color = col
            if len(digits) != 4 or last_color is None:
                continue

            sync_id = digits[0] * 6 + digits[1]
            param = digits[2] * 6 + digits[3]
            if sync_id in gauges_by_id or sync_id in pixels_by_id:
                continue

            gauge_spec = GLANCE_ROW_SPECS.get(sync_id)
            box_spec = GLANCE_BOX_SPECS.get(sync_id)
            slot_spec = GLANCE_SLOT_SPECS.get(sync_id)
            if gauge_spec is None and box_spec is None and slot_spec is None:
                continue

            est_last_mid = run_start + int(round(6.5 * pitch))
            left_end = est_last_mid
            while (
                left_end + 1 < width
                and classify_glance_primary(sample_rgb(left_end + 1, cy)) == last_color
            ):
                left_end += 1
            scale = (left_end - run_start + 1) / (GLANCE_LEFT_BLOCKS * GLANCE_SYNC_CELL_W)
            if scale <= 0.25:
                continue
            eff_cw = GLANCE_SYNC_CELL_W * scale

            right_candidates = _find_right_markers(
                width,
                cy,
                left_end + 2,
                left_end + int(round(GLANCE_MAX_ROW_LOGICAL_W * scale)),
                eff_cw,
                sample_rgb,
            )
            if not right_candidates:
                continue

            outer_gap = int(round(GLANCE_SYNC_GAP * scale))
            row_left = left_end + 1 + outer_gap

            if gauge_spec is not None:
                best_g: DetectedGlanceGauge | None = None
                for right_start in right_candidates:
                    row_right = right_start - 1 - outer_gap
                    if row_right <= row_left:
                        continue
                    g = _decode_gauge_row(
                        gauge_spec,
                        param,
                        row_left,
                        row_right,
                        top_y,
                        row_h,
                        cy,
                        scale,
                        sample_rgb,
                    )
                    if g is None:
                        continue
                    if g.verified:
                        best_g = g
                        break
                    if best_g is None:
                        best_g = g
                if best_g is not None:
                    gauges_by_id[sync_id] = best_g
            elif box_spec is not None:
                for right_start in right_candidates:
                    row_right = right_start - 1 - outer_gap
                    if row_right <= row_left:
                        continue
                    px_items = _decode_box_row(
                        box_spec, param, row_left, row_right, top_y, row_h, cy, sample_rgb
                    )
                    if px_items:
                        pixels_by_id[sync_id] = px_items
                        break
            elif slot_spec is not None:
                for right_start in right_candidates:
                    row_right = right_start - 1 - outer_gap
                    if row_right <= row_left:
                        continue
                    px_items = _decode_slot_row(
                        slot_spec,
                        param,
                        row_left,
                        row_right,
                        top_y,
                        row_h,
                        cy,
                        scale,
                        sample_rgb,
                    )
                    if px_items:
                        pixels_by_id[sync_id] = px_items
                        break

    gauges = tuple(gauges_by_id[k] for k in sorted(gauges_by_id))
    pixels: list[DetectedGlancePixel] = []
    for k in sorted(pixels_by_id):
        pixels.extend(pixels_by_id[k])
    return DetectedGlanceAll(gauges=gauges, pixels=tuple(pixels))


def find_glance_gauges_in_image(
    width: int,
    height: int,
    sample_rgb: Callable[[int, int], RGB | None],
) -> list[DetectedGlanceGauge]:
    """화면 전체에서 Glance `/gl sync` 마커를 스캔해 감지된 게이지 목록을 반환한다."""
    return list(find_glance_all_in_image(width, height, sample_rgb).gauges)
