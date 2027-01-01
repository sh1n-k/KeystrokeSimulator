"""Glance 애드온 동기화(`/gl sync`) 마커 디코딩 및 게이지 자동 추출 순수 로직.

OS·Qt 의존이 없으며, Glance `Core/Cells.lua`의 `/gl sync` 규격과 1:1 대응한다.
- 좌측 마커 7칸(각 4px, 행 왼쪽 바깥 2px): [magenta, cyan, yellow, id_hi, id_lo, cnt_hi, cnt_lo]
- 우측 마커 3칸(각 4px, 행 오른쪽 바깥 2px): [yellow, cyan, magenta]
- 셀 본체: 홀수 칸(1, 3, ...) = 채움 색, 짝수 칸(2, 4, ...) = 빈 칸 색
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

GLANCE_SYNC_CELL_W = 4
GLANCE_SYNC_GAP = 2
GLANCE_LEFT_BLOCKS = 7
GLANCE_RIGHT_BLOCKS = 3
# ResourceUI 최대 폭 400px + 여유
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


GLANCE_ROW_SPECS: dict[int, GlanceRowSpec] = {
    1: GlanceRowSpec(1, "player_health", "Health", "체력"),
    2: GlanceRowSpec(2, "player_power", "Power", "자원"),
    3: GlanceRowSpec(3, "player_combo", "Combo Points", "연계 점수"),
    4: GlanceRowSpec(4, "pet_health", "Pet Health", "소환수 체력"),
    5: GlanceRowSpec(5, "pet_power", "Pet Power", "소환수 자원"),
    6: GlanceRowSpec(6, "target_health", "Target Health", "적 체력"),
    7: GlanceRowSpec(7, "engaged", "Engaged Enemies", "주변 적 수"),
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


def _find_right_marker(
    width: int,
    cy: int,
    start_x: int,
    max_x: int,
    cell_w: float,
    sample_rgb: Callable[[int, int], RGB | None],
) -> int | None:
    """`cy` 행의 `start_x..max_x` 범위에서 우측 종료 마커(yellow→cyan→magenta)의 시작 x를 찾는다."""
    min_run = max(2, int(round(cell_w * 0.55)))
    max_run = max(min_run + 2, int(round(cell_w * 1.65)))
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
        c1 = classify_glance_primary(
            sample_rgb(run_start + int(round(rw * 1.5)), cy)
        )
        c2 = classify_glance_primary(
            sample_rgb(run_start + int(round(rw * 2.5)), cy)
        )
        if c1 == GLANCE_RIGHT_SIG[1] and c2 == GLANCE_RIGHT_SIG[2]:
            return run_start
    return None


def find_glance_gauges_in_image(
    width: int,
    height: int,
    sample_rgb: Callable[[int, int], RGB | None],
) -> list[DetectedGlanceGauge]:
    """화면 전체에서 Glance `/gl sync` 마커를 스캔해 감지된 게이지 목록을 반환한다."""
    if width < 40 or height < 4:
        return []

    found_by_id: dict[int, DetectedGlanceGauge] = {}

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
            if not (2 <= cw <= 24):
                continue

            # 시그니처 2·3번째 칸(cyan, yellow) 확인
            c1 = classify_glance_primary(
                sample_rgb(run_start + int(round(cw * 1.5)), y)
            )
            if c1 != GLANCE_LEFT_SIG[1]:
                continue
            c2 = classify_glance_primary(
                sample_rgb(run_start + int(round(cw * 2.5)), y)
            )
            if c2 != GLANCE_LEFT_SIG[2]:
                continue

            # 세로 범위(top_y..bot_y) 측정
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

            # 좌측 마커 4~7번째 칸 디코딩: id_hi, id_lo, cnt_hi, cnt_lo
            digits: list[int] = []
            last_color: Primary6 | None = None
            for block_idx in range(3, GLANCE_LEFT_BLOCKS):
                sx = run_start + int(round((block_idx + 0.5) * cw))
                if sx >= width:
                    break
                col = classify_glance_primary(sample_rgb(sx, cy))
                if col is None:
                    break
                digits.append(GLANCE_PALETTE_INDEX[col])
                last_color = col
            if len(digits) != 4 or last_color is None:
                continue

            sync_id = digits[0] * 6 + digits[1]
            cells = digits[2] * 6 + digits[3]
            spec = GLANCE_ROW_SPECS.get(sync_id)
            if (
                spec is None
                or sync_id in found_by_id
                or not (MIN_GAUGE_CELLS <= cells <= min(35, MAX_GAUGE_CELLS))
            ):
                continue

            # 좌측 마커 7번째 칸의 실제 오른쪽 끝을 측정해 비정수 스케일 정밀 추정
            est_last_mid = run_start + int(round(6.5 * cw))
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

            # 우측 종료 마커 탐색
            right_start = _find_right_marker(
                width,
                cy,
                left_end + 2,
                left_end + int(round(GLANCE_MAX_ROW_LOGICAL_W * scale)),
                eff_cw,
                sample_rgb,
            )
            if right_start is None:
                continue

            # 행 본체 좌·우 경계 계산
            outer_gap = int(round(GLANCE_SYNC_GAP * scale))
            row_left = left_end + 1 + outer_gap
            row_right = right_start - 1 - outer_gap
            row_w = row_right - row_left + 1
            if row_w < cells * 2:
                continue

            # Glance Cells.Layout 수식으로 첫 칸·2번 칸·마지막 칸 중심 계산
            cell_gap = (1 if cells > 10 else 2) * scale
            cell_w = (row_w - (cells - 1) * cell_gap) / cells
            if cell_w < 1.0:
                continue

            x0 = int(round(row_left + cell_w / 2.0))
            x1 = int(round(row_left + cell_w + cell_gap + cell_w / 2.0))
            x_last = int(round(row_right - cell_w / 2.0))

            fill_rgb = sample_rgb(x0, cy)
            empty_rgb = sample_rgb(x1, cy)
            if fill_rgb is None or empty_rgb is None or fill_rgb == empty_rgb:
                continue

            start_pos = (x0, cy)
            end_pos = (x_last, cy)
            pts = gauge_cell_points(start_pos, end_pos, cells)
            verified = all(
                sample_rgb(px, py) == (fill_rgb if idx % 2 == 0 else empty_rgb)
                for idx, (px, py) in enumerate(pts)
            )

            found_by_id[sync_id] = DetectedGlanceGauge(
                sync_id=sync_id,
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

    return [found_by_id[k] for k in sorted(found_by_id)]
