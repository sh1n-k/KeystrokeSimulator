"""작업 공간 상세 패널의 게이지 섹션: 빌드·갱신·게이지 조건·점 위치 확인·정지 화면 선택 창."""

from __future__ import annotations

from typing import cast

from PIL import Image
from loguru import logger
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.capture_render import render_gauge_points
from app.domain.gauge import (
    GAUGE_DROP_WINDOW_MAX_MS,
    GAUGE_DROP_WINDOW_MIN_MS,
    MAX_GAUGE_CELLS,
    MIN_GAUGE_CELLS,
    gauge_percent_text,
    gauge_start_position,
    gauge_value_text,
)
from app.engine.gauge_probe import GaugeProbe
from app.domain.models import EventModel, GaugeCondition, Position
from app.presenters.gauge_point_picker import (
    GaugePointPicker,
    PickMode,
    capture_primary_screen,
)
from app.ui import tokens
from app.ui import style
from app.ui.workspace_detail_base import (
    PANEL_WIDTH,
    DetailPanelBase,
    error_label,
    pil_to_pixmap,
    section_label,
    set_message,
)
from app.utils.i18n import txt


# 점 위치 확인 미리보기 최대 높이(px). 세로 게이지가 패널을 넘지 않게 한다.
GAUGE_PROBE_MAX_HEIGHT = 240
# 작업 공간 창을 숨긴 뒤 화면을 찍기까지 기다리는 시간(ms). 창이 사라지는 애니메이션.
PICKER_HIDE_DELAY_MS = 300


class GaugeSectionMixin(DetailPanelBase):
    """게이지 설정·게이지 조건 편집, 점 위치 확인과 마지막 칸·빈 칸 선택 창."""

    # ── layout ─────────────────────────────────────────────────────────

    def _build_gauge_conditions(self, parent: QWidget) -> None:
        layout = QVBoxLayout(parent)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_1)
        layout.addWidget(section_label(txt("Gauge conditions", "게이지 조건")))
        self.gauge_cond_list = QWidget()
        self.gauge_cond_list.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        self._gauge_cond_layout = QVBoxLayout(self.gauge_cond_list)
        self._gauge_cond_layout.setContentsMargins(0, 0, 0, 0)
        self._gauge_cond_layout.setSpacing(tokens.SPACE_1)
        self.gauge_cond_rows: list[QFrame] = []
        layout.addWidget(self.gauge_cond_list)
        self.lbl_gauge_cond_hint = QLabel(
            txt(
                "Cells: blank (—) means no limit. An unreadable gauge fails every condition.",
                "칸 범위: 비우면(—) 제한 없음. 게이지를 읽지 못하면 조건이 모두 거짓입니다.",
            )
        )
        self.lbl_gauge_cond_hint.setWordWrap(True)
        style.caption(self.lbl_gauge_cond_hint)
        layout.addWidget(self.lbl_gauge_cond_hint)
        self.lbl_gauge_cond_error = error_label()
        layout.addWidget(self.lbl_gauge_cond_error)
        self.btn_add_gauge_cond = QToolButton()
        self.btn_add_gauge_cond.setText(txt("＋ Add gauge condition", "＋ 게이지 조건 추가"))
        self.btn_add_gauge_cond.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_add_gauge_cond.setStyleSheet(
            "QToolButton::menu-indicator { image: none; width: 0; }"
        )
        self.gauge_cond_menu = QMenu(self.btn_add_gauge_cond)
        self.gauge_cond_menu.aboutToShow.connect(self._fill_gauge_condition_menu)
        self.btn_add_gauge_cond.setMenu(self.gauge_cond_menu)
        layout.addWidget(self.btn_add_gauge_cond, 0, Qt.AlignmentFlag.AlignLeft)

    def _build_gauge(self, parent: QWidget) -> None:
        layout = QVBoxLayout(parent)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_1)
        layout.addWidget(section_label(txt("Gauge", "게이지")))
        # 고르는 순서대로: 마지막 칸 → 칸 수 → 빈 칸 색 → 점 위치 확인 → 급감(판정 기준)
        form = QFormLayout()
        end_row = QHBoxLayout()
        self.lbl_gauge_end = QLabel()
        style.caption(self.lbl_gauge_end)
        self.btn_gauge_end = QPushButton(txt("Pick last cell…", "마지막 칸 지정…"))
        self.btn_gauge_end.setAutoDefault(False)
        self.btn_gauge_end.clicked.connect(self.open_gauge_end_capture)
        end_row.addWidget(self.btn_gauge_end)
        end_row.addWidget(self.lbl_gauge_end, 1)
        form.addRow(txt("Last cell", "마지막 칸"), end_row)
        self.spin_gauge_cells = QSpinBox()
        self.spin_gauge_cells.setRange(MIN_GAUGE_CELLS, MAX_GAUGE_CELLS)
        self.spin_gauge_cells.setKeyboardTracking(False)
        self.spin_gauge_cells.valueChanged.connect(self._on_gauge_cells_changed)
        form.addRow(txt("Cells", "칸 수"), self.spin_gauge_cells)
        empty_row = QHBoxLayout()
        self.lbl_gauge_empty_swatch = QLabel()
        self.lbl_gauge_empty_swatch.setFixedSize(16, 16)
        self.lbl_gauge_empty = QLabel()
        style.caption(self.lbl_gauge_empty)
        self.btn_gauge_empty = QPushButton(txt("Pick empty cell…", "빈 칸 지정…"))
        self.btn_gauge_empty.setAutoDefault(False)
        self.btn_gauge_empty.clicked.connect(self.open_gauge_empty_capture)
        self.btn_gauge_empty_clear = QToolButton()
        self.btn_gauge_empty_clear.setText(tokens.ICON_REMOVE)
        self.btn_gauge_empty_clear.setAutoRaise(True)
        self.btn_gauge_empty_clear.setToolTip(txt("Clear", "지우기"))
        self.btn_gauge_empty_clear.clicked.connect(self._on_clear_gauge_empty)
        empty_row.addWidget(self.btn_gauge_empty)
        empty_row.addWidget(self.lbl_gauge_empty_swatch)
        empty_row.addWidget(self.lbl_gauge_empty, 1)
        empty_row.addWidget(self.btn_gauge_empty_clear)
        form.addRow(txt("Empty color", "빈 칸 색"), empty_row)
        self.lbl_gauge_hidden_warn = QLabel()
        self.lbl_gauge_hidden_warn.setWordWrap(True)
        self.lbl_gauge_hidden_warn.setStyleSheet(
            f"color: {style.status_colors('warn')[1]};"
        )
        self.lbl_gauge_hidden_warn.hide()
        form.addRow(self.lbl_gauge_hidden_warn)
        self.lbl_gauge_pick_error = error_label()
        form.addRow(self.lbl_gauge_pick_error)
        probe_row = QHBoxLayout()
        self.btn_gauge_probe = QPushButton(txt("Check points", "점 위치 확인"))
        self.btn_gauge_probe.setAutoDefault(False)
        self.btn_gauge_probe.setToolTip(
            txt(
                "Read the gauge on the screen now and mark each measuring point.",
                "지금 화면에서 게이지를 읽고 측정점을 표시합니다.",
            )
        )
        self.btn_gauge_probe.clicked.connect(self._on_gauge_probe)
        self.lbl_gauge_probe = QLabel()
        self.lbl_gauge_probe.setWordWrap(True)
        probe_row.addWidget(self.btn_gauge_probe)
        probe_row.addWidget(self.lbl_gauge_probe, 1)
        form.addRow(probe_row)
        self.lbl_gauge_probe_image = QLabel()
        self.lbl_gauge_probe_image.setFrameShape(QFrame.Shape.StyledPanel)
        self.lbl_gauge_probe_image.hide()
        image_row = QHBoxLayout()
        image_row.addWidget(self.lbl_gauge_probe_image)
        image_row.addStretch(1)
        form.addRow(image_row)
        self.lbl_gauge_probe_legend = QLabel(
            txt(
                "Green: fill color · White: empty · Red: neither (can't read)",
                "초록: 채움 색 · 흰색: 빈 칸 · 빨강: 둘 다 아님(읽을 수 없음)",
            )
        )
        self.lbl_gauge_probe_legend.setWordWrap(True)
        style.caption(self.lbl_gauge_probe_legend)
        self.lbl_gauge_probe_legend.hide()
        form.addRow(self.lbl_gauge_probe_legend)
        drop_row = QHBoxLayout()
        self.spin_drop_window = QSpinBox()
        self.spin_drop_window.setRange(GAUGE_DROP_WINDOW_MIN_MS, GAUGE_DROP_WINDOW_MAX_MS)
        self.spin_drop_window.setSingleStep(100)
        self.spin_drop_window.setSuffix(" ms")
        self.spin_drop_cells = QSpinBox()
        self.spin_drop_cells.setRange(1, MAX_GAUGE_CELLS)
        self.spin_drop_cells.setSuffix(txt(" cells", "칸"))
        for spin in (self.spin_drop_window, self.spin_drop_cells):
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._on_gauge_drop_changed)
        drop_row.addWidget(self.spin_drop_window)
        drop_row.addWidget(QLabel(txt("within, drop ≥", "안에")))
        drop_row.addWidget(self.spin_drop_cells)
        drop_row.addWidget(QLabel(txt("", "이상 감소")))
        drop_row.addStretch(1)
        form.addRow(txt("Drop", "급감"), drop_row)
        layout.addLayout(form)
        hint = QLabel(
            txt(
                "Capture the first cell with Capture first cell… above: its color is the fill color. "
                "Cells are spaced evenly from the first to the last cell and must fill "
                "from the first cell. With an empty color, a cell that is neither color "
                "(gauge hidden or covered) makes the gauge unreadable, so its conditions stay off.",
                "첫 칸은 위의 첫 칸 캡처…로 지정합니다. 그 색이 채움 색입니다. "
                "칸은 첫 칸부터 마지막 칸까지 같은 간격이며, 첫 칸부터 채워져야 합니다. "
                "빈 칸 색을 정하면 두 색 모두 아닌 칸(게이지가 사라지거나 가려짐)이 있을 때 "
                "읽을 수 없음으로 보고 게이지 조건을 모두 끕니다.",
            )
        )
        hint.setWordWrap(True)
        style.caption(hint)
        layout.addWidget(hint)

    # ── showing ────────────────────────────────────────────────────────

    def _refresh_gauge(self) -> None:
        event = self.current
        if event is None or not event.is_gauge():
            self.gauge_box.hide()
            return
        self.gauge_box.show()
        for spin, value in (
            (self.spin_gauge_cells, event.gauge_cells),
            (self.spin_drop_window, event.gauge_drop_window_ms),
            (self.spin_drop_cells, event.gauge_drop_cells),
        ):
            spin.blockSignals(True)
            spin.setValue(int(value))
            spin.blockSignals(False)
        empty = event.gauge_empty_value
        if empty:
            hex_color = "#{:02x}{:02x}{:02x}".format(*(int(c) for c in empty[:3]))
            self.lbl_gauge_empty_swatch.setStyleSheet(
                f"background: {hex_color}; border: 1px solid palette(mid);"
            )
            self.lbl_gauge_empty.setText(",".join(str(int(c)) for c in empty[:3]))
        else:
            self.lbl_gauge_empty_swatch.setStyleSheet("border: 1px solid palette(mid);")
            self.lbl_gauge_empty.setText(txt("Not set", "지정 안 됨"))
        self.btn_gauge_empty_clear.setEnabled(empty is not None)
        warning = self.model.gauge_hidden_warning(event)
        self.lbl_gauge_hidden_warn.setText(warning)
        self.lbl_gauge_hidden_warn.setVisible(bool(warning))
        running = self.running_getter()
        self.btn_gauge_probe.setEnabled(
            bool(self.model.gauge_points(event))
            and event.ref_pixel_value is not None
            and self._probe_pending is None
            and not running
        )
        self.btn_gauge_probe.setToolTip(
            txt("Stop running to check points.", "점 위치 확인은 중지한 뒤에 할 수 있습니다.")
            if running
            else txt(
                "Read the gauge on the screen now and mark each measuring point.",
                "지금 화면에서 게이지를 읽고 측정점을 표시합니다.",
            )
        )
        # 선택 창도 화면을 찍으므로 실행 중에는 열지 않는다(_open_gauge_picker).
        for button in (self.btn_gauge_end, self.btn_gauge_empty):
            button.setEnabled(not running)
            button.setToolTip(
                txt("Stop running to pick a cell.", "칸 지정은 중지한 뒤에 할 수 있습니다.")
                if running
                else ""
            )
        if self._probe_pending is None and self._probe_key != (
            event,
            self._gauge_probe_settings(event),
        ):
            self._clear_gauge_probe()
        start = gauge_start_position(event)
        end = event.gauge_end_position
        if end is None:
            self.lbl_gauge_end.setText(txt("Not set", "지정 안 됨"))
        elif start is None:
            self.lbl_gauge_end.setText(f"({end[0]}, {end[1]})")
        else:
            self.lbl_gauge_end.setText(
                f"({start[0]}, {start[1]}) → ({end[0]}, {end[1]})"
            )

    def _refresh_gauge_conditions(self) -> None:
        event = self.current
        rows = (
            self.model.gauge_condition_rows(event)
            if event is not None and not event.is_gauge()
            else []
        )
        has_gauges = event is not None and bool(
            rows or self.model.gauge_condition_candidates(event)
        )
        self.gauge_cond_box.setVisible(
            event is not None and not event.is_gauge() and has_gauges
        )
        self.gauge_cond_rows.clear()
        while self._gauge_cond_layout.count():
            child = self._gauge_cond_layout.takeAt(0)
            widget = child.widget() if child is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        for name, cond, cells in rows:
            if cells is None:
                problem = txt("Not a gauge in this profile", "이 프로필에 없는 게이지")
            elif max(cond.min_cells or 0, cond.max_cells or 0) > cells:
                problem = txt(
                    "The range exceeds the gauge's {n} cells",
                    "범위가 게이지 칸 수({n})를 넘습니다",
                    n=cells,
                )
            else:
                problem = ""
            row = self._gauge_condition_row(name, cond, cells, problem)
            self._gauge_cond_layout.addWidget(row)
            self.gauge_cond_rows.append(row)
        self._gauge_cond_layout.activate()
        self.gauge_cond_list.updateGeometry()
        self.gauge_cond_list.setVisible(bool(rows))
        self.lbl_gauge_cond_hint.setVisible(bool(rows))

    def _gauge_condition_row(
        self, name: str, cond: GaugeCondition, cells: int | None, problem: str
    ) -> QFrame:
        row = QFrame()
        row.setObjectName("gauge_cond_row")
        row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        row.setStyleSheet(
            "QFrame#gauge_cond_row {"
            " background: palette(base);"
            " border: 1px solid rgba(128, 128, 128, 0.35);"
            " border-radius: 6px;"
            "}"
        )
        box = QVBoxLayout(row)
        box.setContentsMargins(
            tokens.SPACE_1 + 2,
            tokens.SPACE_1 + 2,
            tokens.SPACE_1 + 2,
            tokens.SPACE_1 + 2,
        )
        box.setSpacing(tokens.SPACE_1)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(tokens.SPACE_1)
        lbl_name = QLabel(f"{name} {tokens.STATUS_WARN_ICON}" if problem else name)
        lbl_name.setObjectName("gauge_cond_name")
        lbl_name.setWordWrap(True)
        lbl_name.setToolTip(problem or name)
        name_font = lbl_name.font()
        name_font.setBold(True)
        lbl_name.setFont(name_font)
        if problem:
            lbl_name.setStyleSheet(f"color: {style.status_colors('warn')[1]};")
        remove = QToolButton()
        remove.setObjectName("gauge_cond_remove")
        remove.setText(tokens.ICON_REMOVE)
        remove.setAutoRaise(True)
        remove.setToolTip(txt("Delete", "삭제"))
        remove.clicked.connect(
            lambda _checked=False, n=name: self._remove_gauge_condition(n)
        )
        top.addWidget(lbl_name, 1)
        top.addWidget(remove, 0, Qt.AlignmentFlag.AlignTop)
        box.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(tokens.SPACE_1)
        lbl_cells = QLabel(txt("Cells", "칸"))
        style.caption(lbl_cells)
        bottom.addWidget(lbl_cells)
        bottom.addWidget(self._gauge_range_widget(name, cond, cells))
        bottom.addStretch(1)
        bottom.addWidget(self._gauge_drop_combo(name, cond))
        box.addLayout(bottom)
        return row

    def _gauge_range_widget(
        self, name: str, cond: GaugeCondition, cells: int | None
    ) -> QWidget:
        """최소 ~ 최대. 맨 아래 값(-1)은 '—'로 보이고 제한 없음이다."""
        widget = QWidget()
        row = QHBoxLayout(widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)
        spins: list[QSpinBox] = []
        limit = cells if cells is not None else MAX_GAUGE_CELLS
        for value in (cond.min_cells, cond.max_cells):
            spin = QSpinBox()
            spin.setObjectName("gauge_range")
            # 칸 수를 줄여 범위를 넘은 저장값도 잘라내지 않고 그대로 보인다.
            spin.setRange(-1, max(limit, value or 0))
            spin.setSpecialValueText("—")
            spin.setKeyboardTracking(False)
            spin.setValue(-1 if value is None else value)
            spins.append(spin)
        lo, hi = spins
        row.addWidget(lo)
        row.addWidget(QLabel("~"))
        row.addWidget(hi)
        percent = QLabel(gauge_percent_text(cond, cells))
        percent.setObjectName("gauge_percent")
        style.caption(percent)
        row.addWidget(percent)

        def commit(*_args: object) -> None:
            self._set_gauge_condition(
                name,
                GaugeCondition(
                    min_cells=None if lo.value() < 0 else lo.value(),
                    max_cells=None if hi.value() < 0 else hi.value(),
                    drop=cond.drop,
                ),
            )

        lo.valueChanged.connect(commit)
        hi.valueChanged.connect(commit)
        return widget

    def _gauge_drop_combo(self, name: str, cond: GaugeCondition) -> QComboBox:
        combo = QComboBox()
        combo.setObjectName("gauge_drop")
        values: tuple[bool | None, ...] = (None, True, False)
        for label in (
            txt("Any drop", "급감 무관"),
            txt("Dropping", "급감"),
            txt("No drop", "급감 아님"),
        ):
            combo.addItem(label)
        combo.setToolTip(txt("Drop condition", "급감 조건"))
        combo.setCurrentIndex(values.index(cond.drop))

        def commit(index: int) -> None:
            self._set_gauge_condition(
                name,
                GaugeCondition(
                    min_cells=cond.min_cells,
                    max_cells=cond.max_cells,
                    drop=values[index],
                ),
            )

        combo.activated.connect(commit)
        return combo

    # ── commits ────────────────────────────────────────────────────────

    def _set_gauge_condition(self, name: str, condition: GaugeCondition) -> None:
        event = self.current
        if event is None or self._syncing:
            return
        if self.model.set_gauge_condition(event, name, condition):
            set_message(self.lbl_gauge_cond_error, "")
            return
        set_message(
            self.lbl_gauge_cond_error,
            txt(
                "Set a cell limit or a drop state, with min ≤ max.",
                "칸 범위나 급감 중 하나를 정하고, 최소 ≤ 최대여야 합니다.",
            ),
        )
        self._refresh_gauge_conditions()

    def _remove_gauge_condition(self, name: str) -> None:
        if self.current is not None:
            set_message(self.lbl_gauge_cond_error, "")
            self.model.remove_gauge_condition(self.current, name)

    def _fill_gauge_condition_menu(self) -> None:
        menu = self.gauge_cond_menu
        menu.clear()
        event = self.current
        gauges = self.model.gauge_condition_candidates(event) if event is not None else []
        if not gauges:
            action = menu.addAction(txt("No other gauges", "추가할 게이지가 없습니다"))
            action.setEnabled(False)
            return
        for gauge in gauges:
            name = gauge.event_name or ""
            action = menu.addAction(name)
            action.triggered.connect(
                lambda _checked=False, n=name: self._add_gauge_condition(n)
            )

    def _add_gauge_condition(self, name: str) -> None:
        if self.current is not None:
            self.model.add_gauge_condition(self.current, name)

    @staticmethod
    def _gauge_probe_settings(event: EventModel) -> tuple[object, ...]:
        return (
            event.latest_position,
            event.clicked_position,
            event.gauge_end_position,
            event.gauge_cells,
            event.ref_pixel_value,
            event.gauge_empty_value,
        )

    def _clear_gauge_probe(self) -> None:
        self._probe_key = None
        self.lbl_gauge_probe.setText("")
        self.lbl_gauge_probe_image.hide()
        self.lbl_gauge_probe_legend.hide()

    def _on_gauge_probe(self) -> None:
        event = self.current
        if event is None or not event.is_gauge():
            return
        settings = self._gauge_probe_settings(event)

        def on_done(probe: GaugeProbe) -> None:
            # 작업 스레드에서 불린다. 시그널로 메인 스레드에 넘긴다.
            try:
                self.gauge_probe_done.emit((event, settings), probe)
            except RuntimeError:
                pass  # 패널이 먼저 닫혔다

        if self._probe_pending is not None or self.running_getter():
            return
        # 결과가 먼저 도착해도 덮어쓰지 않도록 읽는 중 표시를 먼저 한다.
        self._probe_pending = event
        self.btn_gauge_probe.setEnabled(False)
        self.lbl_gauge_probe.setText(txt("Reading the screen…", "화면을 읽는 중…"))
        if not self.model.probe_gauge(event, on_done):
            self._probe_pending = None
            self.btn_gauge_probe.setEnabled(True)
            self.lbl_gauge_probe.setText("")

    def _show_gauge_probe(self, key: object, probe: object) -> None:
        event, settings = cast(tuple[EventModel, tuple[object, ...]], key)
        result = cast(GaugeProbe, probe)
        self._probe_pending = None
        if self.current is not event:
            self._clear_gauge_probe()
            self._refresh_gauge()
            return
        self.btn_gauge_probe.setEnabled(not self.running_getter())
        if settings != self._gauge_probe_settings(event):
            self._clear_gauge_probe()  # 읽는 동안 설정이 바뀌었다
            return
        self._probe_key = (event, settings)
        if result.error or result.image is None:
            self.lbl_gauge_probe.setText(
                txt(
                    "Couldn't read the screen (off-screen or no screen recording permission).",
                    "화면을 읽지 못했습니다(화면 밖이거나 화면 기록 권한 없음).",
                )
            )
            self.lbl_gauge_probe_image.hide()
            self.lbl_gauge_probe_legend.hide()
            return
        points = result.relative_points(self.model.gauge_points(event))
        viewport_width = self.viewport().width()
        probe_max_width = max(
            240, (viewport_width if viewport_width >= 280 else PANEL_WIDTH) - 40
        )
        shown = render_gauge_points(
            result.image,
            points,
            result.states,
            tokens.GAUGE_POINT_COLORS,
            probe_max_width,
            max_height=GAUGE_PROBE_MAX_HEIGHT,
        )
        self.lbl_gauge_probe_image.setPixmap(pil_to_pixmap(shown))
        self.lbl_gauge_probe_image.setFixedSize(shown.width + 2, shown.height + 2)
        self.lbl_gauge_probe_image.show()
        self.lbl_gauge_probe_legend.show()
        text = gauge_value_text(event.event_name or "", result.value, int(event.gauge_cells))
        if result.value is None:
            bad = [str(i + 1) for i, s in enumerate(result.states) if s in ("other", "outside")]
            text += " — " + (
                txt("cell {c}: neither color", "{c}번 칸: 채움·빈 칸 색 모두 아님", c=", ".join(bad))
                if bad
                else txt("filled cells are not contiguous", "칠해진 칸이 첫 칸부터 이어지지 않음")
            )
        self.lbl_gauge_probe.setText(text)

    def _on_clear_gauge_empty(self) -> None:
        if self.current is not None:
            self.model.clear_gauge_empty(self.current)

    def _on_gauge_cells_changed(self, value: int) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_gauge_cells(self.current, value)

    def _on_gauge_drop_changed(self, *_args: object) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_gauge_drop(
            self.current, self.spin_drop_window.value(), self.spin_drop_cells.value()
        )

    # ── capture HUD ────────────────────────────────────────────────────

    def open_gauge_end_capture(self) -> None:
        """마지막 칸 지정: 멈춘 화면에서 그 칸을 클릭한다(측정점 미리보기)."""
        self._open_gauge_picker("end")

    def open_gauge_empty_capture(self) -> None:
        """빈 칸 색 지정: 멈춘 화면에서 빈 칸을 클릭해 그 색을 쓴다."""
        self._open_gauge_picker("empty")

    def _open_gauge_picker(self, mode: PickMode) -> None:
        event = self.current
        if (
            event is None
            or not event.is_gauge()
            or self._picker_pending
            or self.running_getter()  # 실행 루프와 화면 스트림을 동시에 열지 않는다
        ):
            return
        hud = self.capture_hud
        if hud is not None and hud.is_open():
            return
        self._picker_pending = True
        # 작업 공간 창이 게이지를 가리지 않도록 숨긴 뒤 화면을 찍는다.
        self.window().hide()

        def on_done(image: object) -> None:
            # 작업 스레드에서 불린다. 시그널로 메인 스레드에 넘긴다.
            try:
                self.gauge_picker_ready.emit((event, mode), image)
            except RuntimeError:
                pass  # 패널이 먼저 닫혔다

        def start() -> None:
            try:
                capture_primary_screen(on_done)
            except Exception as exc:
                logger.warning(f"Point picker capture failed to start: {exc}")
                self._show_gauge_picker((event, mode), None)

        QTimer.singleShot(PICKER_HIDE_DELAY_MS, start)

    def _restore_after_picker(self) -> None:
        self._picker_pending = False
        self.point_picker = None
        window = self.window()
        is_open = getattr(window, "is_open", None)
        if callable(is_open) and not is_open():
            return  # 고르는 사이 작업 공간이 닫혔다
        window.show()
        window.raise_()
        window.activateWindow()

    def close_point_picker(self) -> None:
        """실행 시작·작업 공간 닫기: 정지 화면이 실행 루프 화면을 가리지 않게 닫는다."""
        overlay = self.point_picker
        if overlay is not None:
            overlay.close()

    def _show_gauge_picker(self, key: object, image: object) -> None:
        event, mode = cast(tuple[EventModel, PickMode], key)
        if not self._picker_pending:
            return
        if not isinstance(image, Image.Image):
            self._restore_after_picker()
            set_message(
                self.lbl_gauge_pick_error,
                txt(
                    "Couldn't read the screen (screen recording permission?).",
                    "화면을 읽지 못했습니다(화면 기록 권한을 확인하세요).",
                ),
            )
            return
        if self.running_getter():
            self._restore_after_picker()
            return
        set_message(self.lbl_gauge_pick_error, "")

        def on_pick(pos: Position, color: tuple[int, int, int]) -> None:
            if mode == "end":
                self.model.set_gauge_end_point(
                    event, pos, warning=picker.pick_warning(pos)
                )
            else:
                self.model.set_gauge_empty_color(event, color)

        from app.ui.point_picker import PointPickerOverlay

        try:
            picker = GaugePointPicker(
                image=image,
                mode=mode,
                start=gauge_start_position(event),
                cells=int(event.gauge_cells),
                fill=event.ref_pixel_value,
                empty=event.gauge_empty_value,
            )
            overlay = PointPickerOverlay(
                picker, on_pick=on_pick, on_close=self._restore_after_picker
            )
            self.point_picker = overlay
            overlay.open()
        except Exception as exc:
            logger.warning(f"Point picker could not open: {exc}")
            self._restore_after_picker()
