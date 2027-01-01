"""Glance `/gl sync` 스캔 결과 확인 및 기존 게이지 연결·생성 다이얼로그."""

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
from app.engine.glance_probe import GlanceScanItem
from app.presenters.workspace_glance import GlanceImportPlan
from app.ui import style, tokens
from app.utils.i18n import txt


def _swatch_label(rgb: tuple[int, int, int], tooltip: str) -> QLabel:
    lbl = QLabel()
    lbl.setFixedSize(14, 14)
    lbl.setToolTip(tooltip)
    lbl.setStyleSheet(
        f"background-color: rgb({rgb[0]}, {rgb[1]}, {rgb[2]}); "
        "border: 1px solid #888; border-radius: 2px;"
    )
    return lbl


def _render_preview_pixmap(item: GlanceScanItem) -> QPixmap:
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


class _RowControls:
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
        root.setContentsMargins(tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2)
        root.setSpacing(tokens.SPACE_1)

        top = QHBoxLayout()
        self.chk_include = QCheckBox(item.gauge.default_name)
        self.chk_include.setChecked(True)
        font = self.chk_include.font()
        font.setBold(True)
        self.chk_include.setFont(font)
        top.addWidget(self.chk_include)

        meta = QLabel(txt("{n} cells", "{n}칸", n=item.gauge.cells))
        top.addWidget(meta)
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
        thumb.setPixmap(_render_preview_pixmap(item))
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


class GlanceImportDialog(QDialog):
    """감지된 Glance 게이지 목록을 검토하고 생성·갱신 계획을 확정한다."""

    def __init__(
        self,
        items: Sequence[GlanceScanItem],
        *,
        existing_gauges: Sequence[str],
        suggest_target: Callable[[GlanceScanItem], str | None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(txt("Import Glance Gauges", "Glance 게이지 가져오기"))
        self.setMinimumWidth(560)
        self.resize(620, min(680, 180 + len(items) * 115))
        self.rescan_requested = False

        layout = QVBoxLayout(self)
        hint = QLabel(
            txt(
                "Detected {n} Glance gauge(s). Updating an existing gauge keeps all existing gauge conditions.",
                "Glance 게이지 {n}개를 찾았습니다. 기존 게이지를 갱신하면 설정된 게이지 조건이 그대로 유지됩니다.",
                n=len(items),
            )
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        box = QVBoxLayout(container)
        box.setSpacing(tokens.SPACE_2)
        self._rows: list[_RowControls] = []
        for item in items:
            row = _RowControls(
                item,
                existing_gauges=existing_gauges,
                suggested_target=suggest_target(item),
            )
            row.chk_include.toggled.connect(self._validate_selection)
            row.combo_target.currentIndexChanged.connect(self._validate_selection)
            self._rows.append(row)
            box.addWidget(row.frame)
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
        plans = self.selected_plans()
        seen: set[str] = set()
        dups: list[str] = []
        for plan in plans:
            if plan.target_name is None:
                continue
            if plan.target_name in seen and plan.target_name not in dups:
                dups.append(plan.target_name)
            seen.add(plan.target_name)
        if dups:
            self.lbl_duplicate_warn.setText(
                txt(
                    "Multiple rows are mapped to the same existing gauge: {names}. Pick distinct targets.",
                    "여러 행이 같은 기존 게이지에 연결되었습니다: {names}. 서로 다른 대상을 고르세요.",
                    names=", ".join(dups),
                )
            )
            self.lbl_duplicate_warn.show()
            self.btn_apply.setEnabled(False)
        else:
            self.lbl_duplicate_warn.hide()
            self.btn_apply.setEnabled(bool(plans))

    def _on_rescan(self) -> None:
        self.rescan_requested = True
        self.reject()

    def selected_plans(self) -> list[GlanceImportPlan]:
        plans: list[GlanceImportPlan] = []
        for row in self._rows:
            plan = row.to_plan()
            if plan is not None:
                plans.append(plan)
        return plans
