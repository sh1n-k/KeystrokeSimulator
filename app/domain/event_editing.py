"""이벤트 편집 규칙: 실행 불가 사유, 캡처 적용·지우기, 영역 크기 보정. UI 툴킷과 무관하다."""

from __future__ import annotations

from app.domain.capture_geometry import CaptureResult
from app.domain.gauge import MAX_GAUGE_CELLS, MIN_GAUGE_CELLS
from app.domain.models import EventModel
from app.domain.profile_events import event_has_screen
from app.domain.validation import MIN_REGION_SIZE, region_limits
from app.utils.i18n import txt


def event_issues(event: EventModel) -> list[str]:
    """실행되지 않는 이유. 비어 있으면 실행할 수 있다."""
    issues: list[str] = []
    if event.is_hexparty() or event.is_glance_strip():
        return issues
    if event.is_gauge():
        return gauge_issues(event)
    has_conditions = bool(
        event.conditions
        or event.gauge_conditions
        or event.hexparty_conditions
        or event.hexparty_action is not None
        or event.glance_strip_conditions
    )
    if event.execute_action:
        if not event.wait_action:
            if (
                event.hexparty_action is not None
                and event.hexparty_action.binding_mode == "unit_keys"
            ):
                if not event.hexparty_action.unit_key_map():
                    issues.append(
                        txt(
                            "Set at least one unit key for HexParty action.",
                            "HexParty 동작에 유닛 키를 하나 이상 지정하세요.",
                        )
                    )
            elif not (event.key_to_enter or "").strip():
                issues.append(
                    txt(
                        "No input key: this action cannot run.",
                        "키 없음: 이 동작은 실행되지 않습니다.",
                    )
                )
        if not event_has_screen(event) and not has_conditions:
            issues.append(
                txt(
                    "Add a condition or capture a screen trigger.",
                    "조건을 추가하거나 화면 트리거를 캡처하세요.",
                )
            )
    elif not event_has_screen(event) and not has_conditions:
        issues.append(
            txt(
                "A state needs a screen or a condition.",
                "상태에는 화면이나 조건이 필요합니다.",
            )
        )
    if event.match_mode == "region" and event.held_screenshot is None:
        issues.append(txt("Region mode needs a capture.", "영역 모드에는 캡처본이 필요합니다."))
    elif event_has_screen(event) and not event.has_processor_inputs():
        # 좌표는 있지만 기준 색 등 processor 입력이 빠져 실행 시 로드되지 않는다.
        issues.append(
            txt(
                "The screen capture is incomplete. Capture again.",
                "화면 캡처가 불완전합니다. 다시 캡처하세요.",
            )
        )
    return issues


def gauge_issues(event: EventModel) -> list[str]:
    """게이지가 실행에 로드되지 않는 이유."""
    issues: list[str] = []
    if not event_has_screen(event) or event.ref_pixel_value is None:
        issues.append(
            txt(
                "Capture the first cell (its color is the fill color).",
                "첫 칸을 캡처하세요(그 색이 채움 색입니다).",
            )
        )
    if event.gauge_end_position is None:
        issues.append(txt("Set the last cell.", "마지막 칸을 지정하세요."))
    if event.gauge_colors_clash():
        issues.append(
            txt(
                "The empty color is the same as the fill color. Capture the first cell or the empty cell again.",
                "빈 칸 색이 채움 색과 같습니다. 첫 칸이나 빈 칸을 다시 캡처하세요.",
            )
        )
    if not MIN_GAUGE_CELLS <= int(event.gauge_cells or 0) <= MAX_GAUGE_CELLS:
        issues.append(
            txt(
                "A gauge needs {lo}–{hi} cells.",
                "게이지는 {lo}~{hi}칸이어야 합니다.",
                lo=MIN_GAUGE_CELLS,
                hi=MAX_GAUGE_CELLS,
            )
        )
    return issues


def capture_from_event(event: EventModel) -> CaptureResult | None:
    if (
        event.latest_position is None
        or event.clicked_position is None
        or event.held_screenshot is None
        or event.ref_pixel_value is None
    ):
        return None
    return CaptureResult(
        position=event.latest_position,
        capture_size=event.capture_size or event.held_screenshot.size,
        image=event.held_screenshot,
        pixel=event.clicked_position,
        color=event.ref_pixel_value,
    )


def apply_capture(event: EventModel, result: CaptureResult) -> None:
    event.latest_position = result.position
    event.clicked_position = result.pixel
    event.held_screenshot = result.image
    event.ref_pixel_value = result.color
    event.capture_size = result.capture_size
    clamp_region(event)


def clear_capture(event: EventModel) -> None:
    event.latest_position = None
    event.clicked_position = None
    event.held_screenshot = None
    event.ref_pixel_value = None
    if not event.is_gauge() and not event.is_hexparty():
        event.match_mode = "pixel"
    event.invert_match = False
    event.region_size = None


def clamp_region(event: EventModel) -> None:
    """영역 크기를 캡처본 안으로 줄인다. 캡처가 없으면 그대로 둔다."""
    if event.match_mode != "region" or event.held_screenshot is None:
        return
    if event.clicked_position is None:
        return
    max_w, max_h = region_limits(event.held_screenshot.size, event.clicked_position)
    w, h = event.region_size or (100, 100)
    event.region_size = (
        max(min(MIN_REGION_SIZE, max_w), min(w, max_w)),
        max(min(MIN_REGION_SIZE, max_h), min(h, max_h)),
    )
