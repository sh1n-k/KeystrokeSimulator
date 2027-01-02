"""작업 공간 상세 패널의 화면 섹션: 미리보기, HUD 캡처 연결, 고급 설정."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QRegularExpression, Qt
from PySide6.QtGui import QIntValidator, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.capture_geometry import CaptureResult
from app.domain.capture_render import render_overlay
from app.domain.event_editing import capture_from_event
from app.domain.models import EventModel, Position
from app.domain.profile_events import event_has_screen
from app.domain.validation import (
    COOLDOWN_SECONDS_PATTERN,
    MAX_REGION_SIZE,
    MIN_REGION_SIZE,
    cooldown_ms_from_seconds_text,
    cooldown_seconds_text,
)
from app.presenters.workspace_model import WorkspaceModel
from app.ui import style, tokens
from app.ui.workspace_detail_base import (
    error_label,
    pil_to_pixmap,
    section_label,
    set_message,
)
from app.utils.i18n import txt

if TYPE_CHECKING:
    from app.ui.capture_hud import CaptureHud

THUMB_MAX = 160


class ScreenSectionWidget(QWidget):
    """화면 지정 미리보기·지우기, HUD 캡처 열기, 고급 설정(타이밍·반전·모드·영역 크기)."""

    def __init__(
        self,
        model: WorkspaceModel,
        *,
        running_getter: Callable[[], bool],
        set_entry_name_text: Callable[[str], None],
        commit_name: Callable[[], bool],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.model = model
        self.running_getter = running_getter
        self._set_entry_name_text = set_entry_name_text
        self._commit_name = commit_name
        self.current: EventModel | None = None
        self.capture_hud: CaptureHud | None = None
        self._syncing = False
        self._thumb_cache_key: tuple[object, ...] | None = None

        # 레이아웃 순서(화면 → 게이지 → HexParty → 고급)를 유지하도록 두 컨테이너를
        # 패널 본문(parent)을 부모로 삼아 생성한다.
        self.screen_box = QWidget(parent)
        self._build_screen(self.screen_box)

        self.advanced_box = QWidget(parent)
        self._build_advanced_box(self.advanced_box)

    def _build_screen(self, container: QWidget) -> None:
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_1)
        self.lbl_screen_section = section_label(txt("Screen", "화면"), container)
        layout.addWidget(self.lbl_screen_section)
        self.lbl_thumb = QLabel(container)
        self.lbl_thumb.setFrameShape(QFrame.Shape.StyledPanel)
        self.lbl_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_thumb.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.lbl_thumb, 0, Qt.AlignmentFlag.AlignLeft)
        info = QHBoxLayout()
        self.lbl_swatch = QLabel(container)
        self.lbl_swatch.setFixedSize(16, 16)
        self.lbl_screen = QLabel(container)
        style.caption(self.lbl_screen)
        info.addWidget(self.lbl_swatch)
        info.addWidget(self.lbl_screen, 1)
        layout.addLayout(info)
        buttons = QHBoxLayout()
        self.btn_capture = QPushButton(txt("Capture…", "캡처…"), container)
        self.btn_capture.setAutoDefault(False)
        self.btn_capture.clicked.connect(self.open_capture)
        self.btn_clear_screen = QPushButton(txt("Clear", "지우기"), container)
        self.btn_clear_screen.setAutoDefault(False)
        self.btn_clear_screen.clicked.connect(self._on_clear_screen)
        buttons.addWidget(self.btn_capture)
        buttons.addWidget(self.btn_clear_screen)
        buttons.addStretch(1)
        layout.addLayout(buttons)

    def _build_advanced_box(self, container: QWidget) -> None:
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(tokens.SPACE_1)
        self.btn_advanced = QToolButton(container)
        self.btn_advanced.setCheckable(True)
        self.btn_advanced.setAutoRaise(True)
        self.btn_advanced.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.btn_advanced.toggled.connect(self._toggle_advanced)
        outer.addWidget(self.btn_advanced, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced = QWidget(container)
        self._build_advanced(self.advanced)
        self.advanced.hide()
        outer.addWidget(self.advanced)

    def _build_advanced(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        form = QFormLayout()
        validator = QIntValidator(0, 999_999, parent)
        self.entry_duration = QLineEdit(parent)
        self.entry_random = QLineEdit(parent)
        for entry, label in (
            (
                self.entry_duration,
                txt("Press time (ms, min 50)", "누름 시간 (ms, 최소 50)"),
            ),
            (self.entry_random, txt("Random (ms, min 30)", "랜덤 (ms, 최소 30)")),
        ):
            entry.setValidator(validator)
            entry.setMaximumWidth(80)
            entry.editingFinished.connect(self._commit_timing)
            form.addRow(label, entry)
        box.addLayout(form)
        self.lbl_timing_hint = QLabel(
            txt("Blank uses the global timing.", "비워 두면 전역 타이밍을 씁니다."),
            parent,
        )
        style.caption(self.lbl_timing_hint)
        box.addWidget(self.lbl_timing_hint)
        self.lbl_timing_error = error_label(parent)
        box.addWidget(self.lbl_timing_error)

        cooldown_form = QFormLayout()
        self.entry_cooldown = QLineEdit(parent)
        self.entry_cooldown.setValidator(
            QRegularExpressionValidator(
                QRegularExpression(COOLDOWN_SECONDS_PATTERN), parent
            )
        )
        self.entry_cooldown.setMaximumWidth(80)
        self.entry_cooldown.editingFinished.connect(self._commit_cooldown)
        self.lbl_cooldown = QLabel(
            txt("Cooldown (s, 0.01 steps)", "쿨다운 (초, 소수점 2자리)"), parent
        )
        cooldown_form.addRow(self.lbl_cooldown, self.entry_cooldown)
        box.addLayout(cooldown_form)
        self.lbl_cooldown_hint = QLabel(
            txt(
                "After the key is released, this action does not press again "
                "until the cooldown ends. Blank means none.",
                "키를 뗀 뒤 쿨다운이 끝날 때까지 이 동작을 다시 누르지 않습니다. "
                "비워 두면 없음.",
            ),
            parent,
        )
        self.lbl_cooldown_hint.setWordWrap(True)
        style.caption(self.lbl_cooldown_hint)
        box.addWidget(self.lbl_cooldown_hint)

        self.chk_invert = QCheckBox(
            txt("Trigger when the color differs", "색이 다를 때"), parent
        )
        self.chk_invert.toggled.connect(self._on_invert_changed)
        box.addWidget(self.chk_invert)

        mode_row = QHBoxLayout()
        self.lbl_match_mode = QLabel(txt("Match", "매칭"), parent)
        mode_row.addWidget(self.lbl_match_mode)
        self.mode_group = QButtonGroup(self)
        self.radio_pixel = QRadioButton(txt("Pixel", "픽셀"), parent)
        self.radio_region = QRadioButton(txt("Region", "영역"), parent)
        for button in (self.radio_pixel, self.radio_region):
            self.mode_group.addButton(button)
            mode_row.addWidget(button)
        mode_row.addStretch(1)
        self.mode_group.buttonClicked.connect(self._on_mode_changed)
        box.addLayout(mode_row)

        region_row = QHBoxLayout()
        self.lbl_region_wh = QLabel(txt("Region W×H", "영역 가로×세로"), parent)
        region_row.addWidget(self.lbl_region_wh)
        self.spin_region_w = QSpinBox(parent)
        self.spin_region_h = QSpinBox(parent)
        for spin in (self.spin_region_w, self.spin_region_h):
            spin.setRange(MIN_REGION_SIZE, MAX_REGION_SIZE)
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._on_region_size_changed)
            region_row.addWidget(spin)
        region_row.addStretch(1)
        box.addLayout(region_row)

    # ── public interface ───────────────────────────────────────────────

    def clear_timing_error(self) -> None:
        set_message(self.lbl_timing_error, "")

    def is_capture_open(self) -> bool:
        hud = self.capture_hud
        return hud is not None and hud.is_open()

    def refresh(self, event: EventModel | None) -> None:
        self.current = event
        if event is None:
            self.screen_box.hide()
            self.advanced_box.hide()
            return
        is_gauge = event.is_gauge()
        is_hexparty = event.is_hexparty()
        is_gs = event.is_glance_strip()
        is_addon_source = is_hexparty or is_gs
        is_special = is_gauge or is_addon_source
        self._syncing = True
        try:
            self.screen_box.setVisible(not is_addon_source)
            self.lbl_screen_section.setText(
                txt("First cell", "첫 칸") if is_gauge else txt("Screen", "화면")
            )
            self.btn_capture.setText(
                txt("Capture first cell…", "첫 칸 캡처…")
                if is_gauge
                else txt("Capture…", "캡처…")
            )
            if not is_addon_source:
                self._refresh_screen(event)
            self._refresh_advanced(event)
            self.advanced_box.setVisible(not is_special)
            self.advanced.setVisible(not is_special and self.btn_advanced.isChecked())
        finally:
            self._syncing = False

    def retranslate(self) -> None:
        self.btn_clear_screen.setText(txt("Clear", "지우기"))
        self.lbl_timing_hint.setText(
            txt("Blank uses the global timing.", "비워 두면 전역 타이밍을 씁니다.")
        )
        self.lbl_cooldown.setText(
            txt("Cooldown (s, 0.01 steps)", "쿨다운 (초, 소수점 2자리)")
        )
        self.lbl_cooldown_hint.setText(
            txt(
                "After the key is released, this action does not press again "
                "until the cooldown ends. Blank means none.",
                "키를 뗀 뒤 쿨다운이 끝날 때까지 이 동작을 다시 누르지 않습니다. "
                "비워 두면 없음.",
            )
        )
        self.chk_invert.setText(txt("Trigger when the color differs", "색이 다를 때"))
        self.lbl_match_mode.setText(txt("Match", "매칭"))
        self.radio_pixel.setText(txt("Pixel", "픽셀"))
        self.radio_region.setText(txt("Region", "영역"))
        self.lbl_region_wh.setText(txt("Region W×H", "영역 가로×세로"))
        self._thumb_cache_key = None
        if self.current is not None:
            self.refresh(self.current)

    # ── internal refresh ───────────────────────────────────────────────

    def _refresh_screen(self, event: EventModel) -> None:
        image = event.held_screenshot
        if image is None:
            self._thumb_cache_key = None
            has_any_cond = bool(
                event.conditions
                or event.gauge_conditions
                or event.glance_strip_conditions
                or event.hexparty_conditions
                or event.hexparty_action is not None
            )
            self.lbl_thumb.setVisible(not has_any_cond)
            size = THUMB_MAX * 3 // 4
            self.lbl_thumb.setPixmap(QPixmap())
            self.lbl_thumb.setFixedSize(size, size // 2)
            self.lbl_thumb.setText(txt("No screen yet", "화면 없음"))
            style.caption(self.lbl_thumb)
        else:
            self.lbl_thumb.setVisible(True)
            region = event.region_size if event.match_mode == "region" else None
            cache_key = (id(image), event.clicked_position, event.match_mode, region)
            if self._thumb_cache_key != cache_key:
                self._thumb_cache_key = cache_key
                shown = render_overlay(image, event.clicked_position, region)
                shown.thumbnail((THUMB_MAX, THUMB_MAX))
                self.lbl_thumb.setText("")
                self.lbl_thumb.setPixmap(pil_to_pixmap(shown))
                self.lbl_thumb.setFixedSize(shown.width + 2, shown.height + 2)
        color = event.ref_pixel_value
        if color:
            hex_color = "#{:02x}{:02x}{:02x}".format(*(int(c) for c in color[:3]))
            self.lbl_swatch.setStyleSheet(
                f"background: {hex_color}; border: 1px solid palette(mid);"
            )
        else:
            self.lbl_swatch.setStyleSheet("border: 1px solid palette(mid);")
        if event_has_screen(event):
            pos = cast(Position, event.latest_position)
            pixel = cast(Position, event.clicked_position)
            rgb = ",".join(str(int(c)) for c in color[:3]) if color else "—"
            self.lbl_screen.setText(
                f"{rgb}  ({pos[0] + pixel[0]}, {pos[1] + pixel[1]})"
            )
            self.btn_clear_screen.setEnabled(True)
        else:
            if event.execute_action:
                text = txt("No screen trigger", "화면 트리거 없음")
            elif event.is_derived_state():
                text = txt(
                    "No screen — on when all conditions match",
                    "화면 없음 — 조건이 모두 맞으면 켜짐",
                )
            else:
                text = txt("No screen yet", "화면 없음")
            self.lbl_screen.setText(text)
            self.btn_clear_screen.setEnabled(False)

    def _refresh_advanced(self, event: EventModel) -> None:
        if not self.entry_duration.hasFocus():
            self.entry_duration.setText(
                ""
                if event.press_duration_ms is None
                else str(int(event.press_duration_ms))
            )
        if not self.entry_random.hasFocus():
            self.entry_random.setText(
                ""
                if event.randomization_ms is None
                else str(int(event.randomization_ms))
            )
        if not self.entry_cooldown.hasFocus():
            self.entry_cooldown.setText(
                cooldown_seconds_text(int(event.cooldown_ms or 0))
            )
        can_cooldown = bool(event.execute_action) and not event.wait_action
        for widget in (self.lbl_cooldown, self.entry_cooldown, self.lbl_cooldown_hint):
            widget.setEnabled(can_cooldown)
        self.chk_invert.setChecked(bool(event.invert_match))
        is_region = event.match_mode == "region"
        self.radio_region.setChecked(is_region)
        self.radio_pixel.setChecked(not is_region)
        w, h = event.region_size or (100, 100)
        for spin, value in ((self.spin_region_w, w), (self.spin_region_h, h)):
            spin.blockSignals(True)
            spin.setValue(int(value))
            spin.setEnabled(is_region)
            spin.blockSignals(False)
        customized = bool(
            event.press_duration_ms
            or event.randomization_ms
            or event.cooldown_ms
            or event.invert_match
            or event.match_mode == "region"
        )
        open_ = self.btn_advanced.isChecked()
        mark = tokens.ICON_EXPANDED if open_ else tokens.ICON_COLLAPSED
        dot = " ·" if customized else ""
        self.btn_advanced.setText(f"{mark} {txt('Advanced', '고급')}{dot}")

    def _toggle_advanced(self, checked: bool) -> None:
        self.advanced.setVisible(checked)
        if self.current is None:
            return
        prev = self._syncing
        self._syncing = True
        try:
            self._refresh_advanced(self.current)
        finally:
            self._syncing = prev

    # ── commits ────────────────────────────────────────────────────────

    def _commit_timing(self) -> None:
        event = self.current
        if event is None or self._syncing:
            return
        dur_text = self.entry_duration.text().strip()
        rand_text = self.entry_random.text().strip()
        dur = int(dur_text) if dur_text else None
        rand = int(rand_text) if rand_text else None
        if not self.model.set_event_timing(event, dur, rand):
            set_message(
                self.lbl_timing_error,
                txt(
                    "Press time must be at least 50 ms and random at least 30 ms.",
                    "누름 시간은 50ms, 랜덤은 30ms 이상이어야 합니다.",
                ),
            )
            return
        set_message(self.lbl_timing_error, "")

    def _commit_cooldown(self) -> None:
        event = self.current
        if event is None or self._syncing:
            return
        cooldown_ms = cooldown_ms_from_seconds_text(self.entry_cooldown.text())
        if cooldown_ms is not None:
            self.model.set_event_cooldown(event, cooldown_ms)

    def _on_invert_changed(self, checked: bool) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_event_invert(self.current, checked)

    def _on_mode_changed(self, *_args: object) -> None:
        if self.current is None or self._syncing:
            return
        mode = "region" if self.radio_region.isChecked() else "pixel"
        self.model.set_match_mode(self.current, mode)

    def _on_region_size_changed(self, *_args: object) -> None:
        event = self.current
        if event is None or self._syncing:
            return
        self.model.set_region_size(
            event, self.spin_region_w.value(), self.spin_region_h.value()
        )
        prev = self._syncing
        self._syncing = True
        try:
            self._refresh_advanced(event)
        finally:
            self._syncing = prev

    def _on_clear_screen(self) -> None:
        if self.current is not None:
            self.model.clear_screen(self.current)

    # ── capture HUD ────────────────────────────────────────────────────

    def open_capture(self) -> None:
        event = self.current
        if event is None:
            return
        hud = self.capture_hud
        if hud is not None and hud.is_open():
            return
        from app.ui.capture_hud import CaptureHud

        region = event.region_size if event.match_mode == "region" else None

        def on_apply(result: CaptureResult) -> None:
            self.model.apply_capture_to(event, result)

        def on_name_change(name: str) -> None:
            if self.current is event:
                self._set_entry_name_text(name)

        def on_close() -> None:
            self.capture_hud = None
            if self.current is event:
                self._commit_name()

        self.capture_hud = CaptureHud(
            self.window(),
            mode="single",
            name=event.event_name or "",
            on_name_change=on_name_change,
            on_apply=on_apply,
            initial=capture_from_event(event),
            capture_size=event.capture_size or (100, 100),
            region_size=region,
            grab=True,
            border=not self.running_getter(),
            on_close=on_close,
        )
