"""작업 공간 상세 패널의 화면 섹션: 화면 지정 미리보기, HUD 캡처 연결, 고급 설정."""

from __future__ import annotations

from typing import cast

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QIntValidator, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app.domain.capture_geometry import CaptureResult
from app.domain.capture_render import render_overlay
from app.domain.event_editing import capture_from_event
from app.domain.models import Position
from app.domain.profile_events import event_has_screen
from app.domain.validation import (
    COOLDOWN_SECONDS_PATTERN,
    MAX_REGION_SIZE,
    MIN_REGION_SIZE,
    cooldown_ms_from_seconds_text,
    cooldown_seconds_text,
)
from app.ui import tokens
from app.ui import style
from app.ui.workspace_detail_base import (
    DetailPanelBase,
    error_label,
    pil_to_pixmap,
    set_message,
)
from app.utils.i18n import txt


THUMB_MAX = 160


class ScreenSectionMixin(DetailPanelBase):
    """화면 지정 표시·지우기, HUD 캡처 열기, 고급 설정(타이밍·반전·모드·영역 크기)."""

    # ── layout ─────────────────────────────────────────────────────────

    def _build_advanced(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        form = QFormLayout()
        validator = QIntValidator(0, 999_999, parent)
        self.entry_duration = QLineEdit()
        self.entry_random = QLineEdit()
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
        hint = QLabel(
            txt("Blank uses the global timing.", "비워 두면 전역 타이밍을 씁니다.")
        )
        style.caption(hint)
        box.addWidget(hint)
        self.lbl_timing_error = error_label()
        box.addWidget(self.lbl_timing_error)

        cooldown_form = QFormLayout()
        self.entry_cooldown = QLineEdit()
        self.entry_cooldown.setValidator(
            QRegularExpressionValidator(
                QRegularExpression(COOLDOWN_SECONDS_PATTERN), parent
            )
        )
        self.entry_cooldown.setMaximumWidth(80)
        self.entry_cooldown.editingFinished.connect(self._commit_cooldown)
        self.lbl_cooldown = QLabel(txt("Cooldown (s, 0.01 steps)", "쿨다운 (초, 소수점 2자리)"))
        cooldown_form.addRow(self.lbl_cooldown, self.entry_cooldown)
        box.addLayout(cooldown_form)
        self.lbl_cooldown_hint = QLabel(
            txt(
                "After the key is released, this action does not press again "
                "until the cooldown ends. Blank means none.",
                "키를 뗀 뒤 쿨다운이 끝날 때까지 이 동작을 다시 누르지 않습니다. "
                "비워 두면 없음.",
            )
        )
        self.lbl_cooldown_hint.setWordWrap(True)
        style.caption(self.lbl_cooldown_hint)
        box.addWidget(self.lbl_cooldown_hint)

        self.chk_invert = QCheckBox(
            txt("Trigger when the color differs", "색이 다를 때")
        )
        self.chk_invert.toggled.connect(self._on_invert_changed)
        box.addWidget(self.chk_invert)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel(txt("Match", "매칭")))
        self.mode_group = QButtonGroup(self)
        self.radio_pixel = QRadioButton(txt("Pixel", "픽셀"))
        self.radio_region = QRadioButton(txt("Region", "영역"))
        for button in (self.radio_pixel, self.radio_region):
            self.mode_group.addButton(button)
            mode_row.addWidget(button)
        mode_row.addStretch(1)
        self.mode_group.buttonClicked.connect(self._on_mode_changed)
        box.addLayout(mode_row)

        region_row = QHBoxLayout()
        region_row.addWidget(QLabel(txt("Region W×H", "영역 가로×세로")))
        self.spin_region_w = QSpinBox()
        self.spin_region_h = QSpinBox()
        for spin in (self.spin_region_w, self.spin_region_h):
            spin.setRange(MIN_REGION_SIZE, MAX_REGION_SIZE)
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._on_region_size_changed)
            region_row.addWidget(spin)
        region_row.addStretch(1)
        box.addLayout(region_row)

    # ── showing ────────────────────────────────────────────────────────

    def _refresh_screen(self) -> None:
        event = self.current
        if event is None:
            return
        image = event.held_screenshot
        if image is None:
            size = THUMB_MAX * 3 // 4
            self.lbl_thumb.setPixmap(QPixmap())
            self.lbl_thumb.setFixedSize(size, size // 2)
            self.lbl_thumb.setText(txt("No screen yet", "화면 없음"))
            style.caption(self.lbl_thumb)
        else:
            region = event.region_size if event.match_mode == "region" else None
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

    def _refresh_advanced(self) -> None:
        event = self.current
        if event is None:
            return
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
        # 쿨다운은 키를 누르는 동작에만 쓴다(상태·대기 동작은 키를 누르지 않는다).
        presses_key = bool(event.execute_action) and not event.wait_action
        for widget in (self.lbl_cooldown, self.entry_cooldown, self.lbl_cooldown_hint):
            widget.setEnabled(presses_key)
        self.chk_invert.setChecked(bool(event.invert_match))
        self.chk_invert.setEnabled(event_has_screen(event))
        is_region = event.match_mode == "region"
        self.radio_region.setChecked(is_region)
        self.radio_pixel.setChecked(not is_region)
        has_image = (
            event.held_screenshot is not None and event.clicked_position is not None
        )
        for button in (self.radio_pixel, self.radio_region):
            button.setEnabled(has_image)
        region = event.region_size or (100, 100)
        for spin, value in (
            (self.spin_region_w, region[0]),
            (self.spin_region_h, region[1]),
        ):
            spin.blockSignals(True)
            spin.setValue(value)
            spin.blockSignals(False)
            spin.setEnabled(is_region and has_image)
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
        self._refresh_advanced()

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
        self._refresh_advanced()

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
            return  # 이미 열린 HUD를 쓴다(HUD 참조에는 is_open/close만 부른다)
        from app.ui.capture_hud import CaptureHud

        region = event.region_size if event.match_mode == "region" else None

        def on_apply(result: CaptureResult) -> None:
            self.model.apply_capture_to(event, result)

        def on_name_change(name: str) -> None:
            if self.current is event:
                self.entry_name.setText(name)

        def on_close() -> None:
            self.capture_hud = None
            if self.current is event:
                self.commit_name()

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
