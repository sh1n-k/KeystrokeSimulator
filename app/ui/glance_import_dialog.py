"""Glance `/gl sync` 스캔 결과 확인 및 기존 게이지·상태 연결·생성 다이얼로그."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app.domain.gauge import gauge_cell_points
from app.engine.glance_probe import GlancePixelScanItem, GlanceScanItem
from app.presenters.workspace_glance import GlanceImportPlan, GlancePixelImportPlan
from app.ui import style, tokens
from app.utils.i18n import txt


def _set_swatch(lbl: QLabel, rgb: tuple[int, int, int], tooltip: str) -> None:
    lbl.setToolTip(tooltip)
    lbl.setStyleSheet(
        f"background-color: rgb({rgb[0]}, {rgb[1]}, {rgb[2]}); "
        "border: 1px solid #888; border-radius: 2px;"
    )


def _swatch_label(rgb: tuple[int, int, int], tooltip: str) -> QLabel:
    lbl = QLabel()
    lbl.setFixedSize(14, 14)
    _set_swatch(lbl, rgb, tooltip)
    return lbl


def _section_header(text: str) -> QLabel:
    lbl = QLabel(text)
    font = lbl.font()
    font.setBold(True)
    lbl.setFont(font)
    lbl.setContentsMargins(2, tokens.SPACE_2, 2, 2)
    return lbl


def _render_gauge_pixmap(item: GlanceScanItem) -> QPixmap:
    img = item.thumbnail.convert("RGBA")
    data = img.tobytes("raw", "RGBA")
    qimg = QImage(
        data, img.width, img.height, img.width * 4, QImage.Format.Format_RGBA8888
    ).copy()
    scale = 2 if img.width <= 260 else 1
    pix = QPixmap.fromImage(qimg).scaled(
        img.width * scale,
        img.height * scale,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.FastTransformation,
    )
    painter = QPainter(pix)
    ox, oy = item.thumb_origin
    pts = gauge_cell_points(
        item.gauge.start_position, item.gauge.end_position, item.gauge.cells
    )
    for idx, (px, py) in enumerate(pts):
        rx = int((px - ox) * scale + scale // 2)
        ry = int((py - oy) * scale + scale // 2)
        color = QColor(255, 255, 255) if idx % 2 == 0 else QColor(0, 220, 255)
        painter.setPen(QPen(QColor(0, 0, 0), 3))
        painter.drawPoint(rx, ry)
        painter.setPen(QPen(color, 1))
        painter.drawPoint(rx, ry)
    painter.end()
    return pix


def _render_pixel_pixmap(item: GlancePixelScanItem) -> QPixmap:
    img = item.thumbnail.convert("RGBA")
    data = img.tobytes("raw", "RGBA")
    qimg = QImage(
        data, img.width, img.height, img.width * 4, QImage.Format.Format_RGBA8888
    ).copy()
    scale = 2 if max(img.width, img.height) <= 56 else 1
    return QPixmap.fromImage(qimg).scaled(
        img.width * scale,
        img.height * scale,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.FastTransformation,
    )


class _GaugeRowControls:
    def __init__(
        self,
        item: GlanceScanItem,
        *,
        existing_gauges: Sequence[str],
        suggested_target: str | None,
    ) -> None:
        self.item = item
        self.frame = QFrame()
        self.frame.setFrameShape(QFrame.Shape.StyledPanel)
        root = QVBoxLayout(self.frame)
        root.setContentsMargins(
            tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2
        )
        root.setSpacing(tokens.SPACE_1)

        top = QHBoxLayout()
        self.chk_include = QCheckBox(item.gauge.default_name)
        self.chk_include.setChecked(True)
        font = self.chk_include.font()
        font.setBold(True)
        self.chk_include.setFont(font)
        top.addWidget(self.chk_include)

        top.addWidget(QLabel(txt("{n} cells", "{n}칸", n=item.gauge.cells)))
        top.addWidget(
            _swatch_label(
                item.gauge.fill_rgb,
                txt("Fill color {c}", "채움 색 {c}", c=item.gauge.fill_rgb),
            )
        )
        top.addWidget(
            _swatch_label(
                item.gauge.empty_rgb,
                txt("Empty color {c}", "빈 칸 색 {c}", c=item.gauge.empty_rgb),
            )
        )

        badge = QLabel(
            txt("Verified", "검증됨")
            if item.gauge.verified
            else txt("Check points", "측정점 확인")
        )
        badge.setStyleSheet(
            style.badge_qss("ready" if item.gauge.verified else "warn")
        )
        top.addWidget(badge)
        top.addStretch(1)
        root.addLayout(top)

        thumb = QLabel()
        thumb.setPixmap(_render_gauge_pixmap(item))
        root.addWidget(thumb)

        target_row = QHBoxLayout()
        target_row.addWidget(QLabel(txt("Action:", "반영:")))
        self.combo_target = QComboBox()
        self.combo_target.addItem(txt("Create new gauge", "새 게이지 생성"), None)
        for name in existing_gauges:
            self.combo_target.addItem(
                txt("Update existing: {name}", "기존 갱신: {name}", name=name),
                name,
            )
        if suggested_target is not None:
            idx = self.combo_target.findData(suggested_target)
            if idx >= 0:
                self.combo_target.setCurrentIndex(idx)
        target_row.addWidget(self.combo_target, 1)

        self.entry_name = QLineEdit(item.gauge.default_name)
        self.entry_name.setPlaceholderText(txt("Gauge name", "게이지 이름"))
        target_row.addWidget(self.entry_name, 1)
        root.addLayout(target_row)

        self.combo_target.currentIndexChanged.connect(self._sync_enabled)
        self.chk_include.toggled.connect(self._sync_enabled)
        self._sync_enabled()

    def _sync_enabled(self) -> None:
        checked = self.chk_include.isChecked()
        self.combo_target.setEnabled(checked)
        is_new = self.combo_target.currentData() is None
        self.entry_name.setEnabled(checked and is_new)
        self.entry_name.setVisible(is_new)

    def to_plan(self) -> GlanceImportPlan | None:
        if not self.chk_include.isChecked():
            return None
        target = self.combo_target.currentData()
        return GlanceImportPlan(
            detected=self.item.gauge,
            target_name=str(target) if target is not None else None,
            new_name=self.entry_name.text().strip() or self.item.gauge.default_name,
        )


class _PixelRowControls:
    def __init__(
        self,
        item: GlancePixelScanItem,
        *,
        existing_states: Sequence[str],
        suggested_target: str | None,
    ) -> None:
        self.item = item
        det = item.pixel
        self.frame = QFrame()
        self.frame.setFrameShape(QFrame.Shape.StyledPanel)
        outer = QHBoxLayout(self.frame)
        outer.setContentsMargins(
            tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2
        )
        outer.setSpacing(tokens.SPACE_2)

        thumb = QLabel()
        thumb.setPixmap(_render_pixel_pixmap(item))
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(thumb)

        right = QVBoxLayout()
        right.setSpacing(tokens.SPACE_1)

        top = QHBoxLayout()
        self.chk_include = QCheckBox(det.default_name)
        self.chk_include.setChecked(
            det.default_checked or suggested_target is not None
        )
        font = self.chk_include.font()
        font.setBold(True)
        self.chk_include.setFont(font)
        top.addWidget(self.chk_include)

        self.combo_state = QComboBox()
        for idx, st in enumerate(det.states):
            self.combo_state.addItem(st.label, idx)
        self.combo_state.setCurrentIndex(
            max(0, min(len(det.states) - 1, det.default_state_index))
        )
        if len(det.states) > 1:
            top.addWidget(self.combo_state)
        else:
            self.combo_state.hide()

        init_rgb = det.states[self.combo_state.currentIndex()].rgb
        self.lbl_swatch = _swatch_label(
            init_rgb, txt("Color {c}", "색상 {c}", c=init_rgb)
        )
        top.addWidget(self.lbl_swatch)
        top.addStretch(1)
        right.addLayout(top)

        target_row = QHBoxLayout()
        target_row.addWidget(QLabel(txt("Action:", "반영:")))
        self.combo_target = QComboBox()
        self.combo_target.addItem(txt("Create new state", "새 상태 생성"), None)
        for name in existing_states:
            self.combo_target.addItem(
                txt("Update existing: {name}", "기존 갱신: {name}", name=name),
                name,
            )
        if suggested_target is not None:
            idx = self.combo_target.findData(suggested_target)
            if idx >= 0:
                self.combo_target.setCurrentIndex(idx)
        target_row.addWidget(self.combo_target, 1)

        self.entry_name = QLineEdit(det.default_name)
        self.entry_name.setPlaceholderText(txt("State name", "상태 이름"))
        target_row.addWidget(self.entry_name, 1)
        right.addLayout(target_row)
        outer.addLayout(right, 1)

        self.combo_state.currentIndexChanged.connect(self._on_state_changed)
        self.combo_target.currentIndexChanged.connect(self._sync_enabled)
        self.chk_include.toggled.connect(self._sync_enabled)
        self._sync_enabled()

    def _on_state_changed(self) -> None:
        idx = self.combo_state.currentIndex()
        if 0 <= idx < len(self.item.pixel.states):
            rgb = self.item.pixel.states[idx].rgb
            _set_swatch(self.lbl_swatch, rgb, txt("Color {c}", "색상 {c}", c=rgb))

    def _sync_enabled(self) -> None:
        checked = self.chk_include.isChecked()
        self.combo_state.setEnabled(checked)
        self.combo_target.setEnabled(checked)
        is_new = self.combo_target.currentData() is None
        self.entry_name.setEnabled(checked and is_new)
        self.entry_name.setVisible(is_new)

    def to_plan(self) -> GlancePixelImportPlan | None:
        if not self.chk_include.isChecked():
            return None
        target = self.combo_target.currentData()
        return GlancePixelImportPlan(
            detected=self.item.pixel,
            state_index=max(0, self.combo_state.currentIndex()),
            target_name=str(target) if target is not None else None,
            new_name=self.entry_name.text().strip() or self.item.pixel.default_name,
        )


class GlanceImportDialog(QDialog):
    """감지된 Glance 게이지·상태 박스·주문 슬롯 목록을 검토하고 반영 계획을 확정한다."""

    def __init__(
        self,
        items: Sequence[GlanceScanItem],
        *,
        existing_gauges: Sequence[str],
        suggest_target: Callable[[GlanceScanItem], str | None],
        pixel_items: Sequence[GlancePixelScanItem] = (),
        existing_pixel_states: Sequence[str] = (),
        suggest_pixel_target: Callable[[GlancePixelScanItem], str | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(txt("Import from Glance", "Glance에서 가져오기"))
        self.setMinimumWidth(600)
        total = len(items) + len(pixel_items)
        self.resize(660, min(740, 200 + total * 105))
        self.rescan_requested = False

        layout = QVBoxLayout(self)
        hint = QLabel(
            txt(
                "Detected {g} gauge(s) and {p} state(s). Updating an existing item keeps all existing conditions.",
                "Glance에서 게이지 {g}개와 상태 {p}개를 찾았습니다. 기존 항목을 갱신하면 설정된 조건이 그대로 유지됩니다.",
                g=len(items),
                p=len(pixel_items),
            )
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        box = QVBoxLayout(container)
        box.setSpacing(tokens.SPACE_2)

        self._gauge_rows: list[_GaugeRowControls] = []
        self._pixel_rows: list[_PixelRowControls] = []

        if items:
            box.addWidget(_section_header(txt("Gauges", "게이지")))
            for item in items:
                row = _GaugeRowControls(
                    item,
                    existing_gauges=existing_gauges,
                    suggested_target=suggest_target(item),
                )
                row.chk_include.toggled.connect(self._validate_selection)
                row.combo_target.currentIndexChanged.connect(self._validate_selection)
                self._gauge_rows.append(row)
                box.addWidget(row.frame)

        box_items = [p for p in pixel_items if p.pixel.category == "box"]
        slot_items = [p for p in pixel_items if p.pixel.category == "slot"]

        def add_pixel_group(title: str, group: Sequence[GlancePixelScanItem]) -> None:
            if not group:
                return
            box.addWidget(_section_header(title))
            for pitem in group:
                suggested = (
                    suggest_pixel_target(pitem) if suggest_pixel_target else None
                )
                prow = _PixelRowControls(
                    pitem,
                    existing_states=existing_pixel_states,
                    suggested_target=suggested,
                )
                prow.chk_include.toggled.connect(self._validate_selection)
                prow.combo_target.currentIndexChanged.connect(self._validate_selection)
                self._pixel_rows.append(prow)
                box.addWidget(prow.frame)

        add_pixel_group(txt("State Boxes", "상태 박스"), box_items)
        add_pixel_group(txt("Spell & Range Slots", "주문·사거리 슬롯"), slot_items)

        box.addStretch(1)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.lbl_duplicate_warn = QLabel()
        self.lbl_duplicate_warn.setWordWrap(True)
        self.lbl_duplicate_warn.setStyleSheet(style.badge_qss("warn"))
        self.lbl_duplicate_warn.hide()
        layout.addWidget(self.lbl_duplicate_warn)

        buttons = QHBoxLayout()
        self.btn_rescan = QPushButton(txt("Rescan", "다시 스캔"))
        self.btn_rescan.clicked.connect(self._on_rescan)
        buttons.addWidget(self.btn_rescan)
        buttons.addStretch(1)
        self.btn_cancel = QPushButton(txt("Cancel", "취소"))
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_apply = QPushButton(txt("Apply", "적용"))
        self.btn_apply.setDefault(True)
        self.btn_apply.clicked.connect(self.accept)
        buttons.addWidget(self.btn_cancel)
        buttons.addWidget(self.btn_apply)
        layout.addLayout(buttons)
        self._validate_selection()

    def _validate_selection(self) -> None:
        g_plans = self.selected_plans()
        p_plans = self.selected_pixel_plans()
        seen: set[str] = set()
        dups: list[str] = []
        for target in [p.target_name for p in g_plans] + [
            p.target_name for p in p_plans
        ]:
            if target is None:
                continue
            if target in seen and target not in dups:
                dups.append(target)
            seen.add(target)
        if dups:
            self.lbl_duplicate_warn.setText(
                txt(
                    "Multiple rows are mapped to the same existing item: {names}. Pick distinct targets.",
                    "여러 행이 같은 기존 항목에 연결되었습니다: {names}. 서로 다른 대상을 고르세요.",
                    names=", ".join(dups),
                )
            )
            self.lbl_duplicate_warn.show()
            self.btn_apply.setEnabled(False)
        else:
            self.lbl_duplicate_warn.hide()
            self.btn_apply.setEnabled(bool(g_plans or p_plans))

    def _on_rescan(self) -> None:
        self.rescan_requested = True
        self.reject()

    def selected_plans(self) -> list[GlanceImportPlan]:
        plans: list[GlanceImportPlan] = []
        for row in self._gauge_rows:
            plan = row.to_plan()
            if plan is not None:
                plans.append(plan)
        return plans

    def selected_pixel_plans(self) -> list[GlancePixelImportPlan]:
        plans: list[GlancePixelImportPlan] = []
        for row in self._pixel_rows:
            plan = row.to_plan()
            if plan is not None:
                plans.append(plan)
        return plans
