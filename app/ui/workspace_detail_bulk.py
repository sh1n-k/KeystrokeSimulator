"""작업 공간 상세 패널의 다중 선택 일괄 섹션: 일괄 동작과 조건 행렬·요약 표."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.domain.display_text import (
    BulkConditionRow,
    bulk_condition_rows,
    bulk_condition_view,
    BULK_COLUMN_MARKS,
    bulk_column_legend,
)
from app.domain.models import EventModel
from app.presenters.workspace_events import BulkAction
from app.ui import tokens
from app.ui import style
from app.ui.workspace_detail_base import (
    DetailPanelBase,
    section_label,
)
from app.utils.i18n import txt


# 일괄 조건 표의 값 열 폭(px).
BULK_VALUE_COLUMN = 40


class BulkSectionMixin(DetailPanelBase):
    """다중 선택 일괄 동작(사용·단축키 묶음·그룹·조건 추가/변경/제거)과 조건 표."""

    # ── layout ─────────────────────────────────────────────────────────

    def _build_bulk(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        # 구획: 사용·단축키 → 그룹 → 조건, 삭제는 맨 아래에 떼어 둔다.
        # bulk_buttons 순서(사용 켜기·끄기, 묶음 넣기·빼기, 삭제)는 유지한다.
        self.bulk_buttons: list[QPushButton] = []

        def bulk_button(text: str, action: BulkAction, value: bool) -> QPushButton:
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(self._bulk_slot(action, value))
            self.bulk_buttons.append(button)
            return button

        box.addWidget(section_label(txt("Use and hotkey set", "사용·단축키")))
        for pair in (
            (
                bulk_button(txt("Turn on", "사용 켜기"), "use", True),
                bulk_button(txt("Turn off", "사용 끄기"), "use", False),
            ),
            (
                bulk_button(txt("Add to hotkey set", "단축키 묶음에 넣기"), "toggle", True),
                bulk_button(
                    txt("Remove from hotkey set", "단축키 묶음에서 빼기"), "toggle", False
                ),
            ),
        ):
            row = QHBoxLayout()
            for button in pair:
                row.addWidget(button)
            row.addStretch(1)
            box.addLayout(row)

        box.addWidget(section_label(txt("Group", "그룹")))
        group_row = QHBoxLayout()
        self.combo_bulk_group = QComboBox()
        self.combo_bulk_group.setEditable(True)
        self.combo_bulk_group.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_bulk_group.setMinimumWidth(120)
        group_row.addWidget(self.combo_bulk_group)
        self.btn_bulk_group = QPushButton(txt("Set", "지정"))
        self.btn_bulk_group.setAutoDefault(False)
        self.btn_bulk_group.clicked.connect(
            lambda: self._bulk(
                "group", self.combo_bulk_group.currentText().strip() or None
            )
        )
        group_row.addWidget(self.btn_bulk_group)
        group_row.addStretch(1)
        box.addLayout(group_row)

        box.addWidget(section_label(txt("Conditions", "조건")))
        self._bulk_cond_matrix = True
        self.bulk_cond_table = self._build_bulk_condition_table()
        box.addWidget(self.bulk_cond_table)
        self.lbl_bulk_cond_legend = QLabel()
        self.lbl_bulk_cond_legend.setWordWrap(True)
        self.lbl_bulk_cond_legend.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(self.lbl_bulk_cond_legend)
        self.lbl_bulk_cond_hint = QLabel()
        self.lbl_bulk_cond_hint.setWordWrap(True)
        style.caption(self.lbl_bulk_cond_hint)
        box.addWidget(self.lbl_bulk_cond_hint)
        cond_row = QHBoxLayout()
        self.combo_bulk_cond = QComboBox()
        self.combo_bulk_cond.setMinimumWidth(140)
        cond_row.addWidget(self.combo_bulk_cond)
        self.combo_bulk_cond_state = QComboBox()
        self.combo_bulk_cond_state.addItem(txt("● on", "● 켜짐"), True)
        self.combo_bulk_cond_state.addItem(txt("○ off", "○ 꺼짐"), False)
        cond_row.addWidget(self.combo_bulk_cond_state)
        cond_row.addStretch(1)
        box.addLayout(cond_row)
        cond_buttons = QHBoxLayout()
        self.btn_bulk_cond_set = QPushButton(txt("Add / change", "추가·변경"))
        self.btn_bulk_cond_set.setAutoDefault(False)
        self.btn_bulk_cond_set.clicked.connect(self._bulk_set_condition)
        cond_buttons.addWidget(self.btn_bulk_cond_set)
        self.btn_bulk_cond_remove = QPushButton(txt("Remove", "제거"))
        self.btn_bulk_cond_remove.setAutoDefault(False)
        self.btn_bulk_cond_remove.clicked.connect(self._bulk_remove_condition)
        cond_buttons.addWidget(self.btn_bulk_cond_remove)
        cond_buttons.addStretch(1)
        box.addLayout(cond_buttons)

        box.addSpacing(tokens.SPACE_3)
        delete = QPushButton(txt("Delete selected", "선택 삭제"))
        delete.setAutoDefault(False)
        delete.setStyleSheet(f"color: {style.status_colors('error')[1]};")
        delete.clicked.connect(self._bulk_delete)
        box.addWidget(delete, 0, Qt.AlignmentFlag.AlignLeft)
        self.bulk_buttons.append(delete)

    def _build_bulk_condition_table(self) -> QTableWidget:
        table = QTableWidget(0, 0)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        # 상세 패널의 조건 표와 같이 행 수만큼 늘어나고 자체 스크롤은 없다.
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        table.verticalHeader().hide()
        header = table.horizontalHeader()
        header.setHighlightSections(False)
        header.setMinimumSectionSize(36)
        table.cellClicked.connect(self._on_bulk_condition_cell)
        return table

    # ── commits ────────────────────────────────────────────────────────

    def _bulk_slot(self, action: BulkAction, value: object) -> Callable[[], None]:
        return lambda: self._bulk(action, value)

    def _bulk(self, action: BulkAction, value: object) -> None:
        self.model.bulk(action, value, self.selection_getter())

    def _bulk_delete(self) -> None:
        self.model.delete_events(self.selection_getter())

    def _refresh_bulk_conditions(self) -> None:
        selection = self.selection_getter()
        current = self.combo_bulk_cond.currentText()
        self.combo_bulk_cond.blockSignals(True)
        self.combo_bulk_cond.clear()
        candidates = self.model.bulk_condition_candidates(selection)
        self.combo_bulk_cond.addItems(candidates)
        index = self.combo_bulk_cond.findText(current)
        if index < 0 and current:
            # 고르던 이름이 사라졌다. 다른 이름으로 몰래 바꾸면 다음 클릭이
            # 엉뚱한 조건을 적용하므로 비워 두고 다시 고르게 한다.
            self.combo_bulk_cond.setCurrentIndex(-1)
        else:
            self.combo_bulk_cond.setCurrentIndex(max(index, 0))
        self.combo_bulk_cond.blockSignals(False)
        self._fill_bulk_condition_table(selection, bulk_condition_rows(selection, candidates))

    def _fill_bulk_condition_table(
        self, selection: list[EventModel], rows: list[BulkConditionRow]
    ) -> None:
        """선택이 적으면 조건×이벤트 행렬, 많으면 켜짐·꺼짐·없음 개수 요약 표."""
        table = self.bulk_cond_table
        matrix = bulk_condition_view(len(selection)) == "matrix"
        self._bulk_cond_matrix = matrix
        table.setRowCount(0)
        if matrix:
            headers = [txt("Condition", "조건"), *BULK_COLUMN_MARKS[: len(selection)]]
            tips = [""] + [e.event_name or "" for e in selection]
        else:
            headers = [txt("Condition", "조건"), "●", "○", txt("None", "없음")]
            tips = [
                "",
                txt("Events requiring ON", "켜짐을 요구하는 이벤트 수"),
                txt("Events requiring OFF", "꺼짐을 요구하는 이벤트 수"),
                txt("Events without it", "이 조건이 없는 이벤트 수"),
            ]
        table.setColumnCount(len(headers))
        for column, (text, tip) in enumerate(zip(headers, tips, strict=True)):
            item = QTableWidgetItem(text)
            item.setToolTip(tip)
            table.setHorizontalHeaderItem(column, item)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(headers)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(column, BULK_VALUE_COLUMN)
        table.setRowCount(len(rows))
        on_bg, on_fg = style.status_colors("ready")
        off_bg, off_fg = style.status_colors("error")
        warn_bg, warn_fg = style.status_colors("warn")
        muted = table.palette().placeholderText()
        for r, row in enumerate(rows):
            name = QTableWidgetItem(row.name)
            name.setToolTip(row.name)
            if not row.uniform:
                # 이벤트마다 값이 다르거나 빠진 조건: 맞출 대상임을 warn 색으로 표시한다.
                name.setBackground(QBrush(QColor(warn_bg)))
                name.setForeground(QBrush(QColor(warn_fg)))
            table.setItem(r, 0, name)
            if matrix:
                for column, (event, state) in enumerate(
                    zip(selection, row.cells, strict=True), start=1
                ):
                    cell = QTableWidgetItem(
                        "●" if state else "○" if state is False else "—"
                    )
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if state is None:
                        cell.setForeground(muted)
                    else:
                        cell.setBackground(QBrush(QColor(on_bg if state else off_bg)))
                        cell.setForeground(QBrush(QColor(on_fg if state else off_fg)))
                    cell.setToolTip(
                        f"{event.event_name}: "
                        + (
                            txt("ON", "켜짐")
                            if state
                            else txt("OFF", "꺼짐")
                            if state is False
                            else txt("none", "없음")
                        )
                    )
                    table.setItem(r, column, cell)
            else:
                for column, (count, bg, fg) in enumerate(
                    (
                        (row.on, on_bg, on_fg),
                        (row.off, off_bg, off_fg),
                        (row.missing, None, None),
                    ),
                    start=1,
                ):
                    cell = QTableWidgetItem(str(count) if count else "—")
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if count and bg is not None and fg is not None:
                        cell.setBackground(QBrush(QColor(bg)))
                        cell.setForeground(QBrush(QColor(fg)))
                    elif not count:
                        cell.setForeground(muted)
                    table.setItem(r, column, cell)
        table.resizeRowsToContents()
        height = header.sizeHint().height() + 2 * table.frameWidth()
        height += sum(table.rowHeight(r) for r in range(len(rows)))
        table.setFixedHeight(height)
        table.setVisible(bool(rows))
        if not rows:
            hint = txt("No conditions", "조건 없음")
        elif matrix:
            hint = txt(
                "Click a cell: ON → OFF → none. Highlighted names differ between events.",
                "칸을 누르면 켜짐 → 꺼짐 → 없음. 색칠된 이름은 이벤트마다 다른 조건입니다.",
            )
        else:
            hint = txt(
                "Counts of selected events. Click a name to pick it below.",
                "선택한 이벤트 수입니다. 이름을 누르면 아래에서 고를 수 있습니다.",
            )
        self.lbl_bulk_cond_hint.setText(hint)
        self.lbl_bulk_cond_legend.setText(
            bulk_column_legend([e.event_name or "?" for e in selection])
        )
        self.lbl_bulk_cond_legend.setVisible(matrix and bool(rows))

    def _on_bulk_condition_cell(self, row: int, column: int) -> None:
        item = self.bulk_cond_table.item(row, 0)
        if item is None:
            return
        name = item.text()
        index = self.combo_bulk_cond.findText(name)
        if index >= 0:
            self.combo_bulk_cond.setCurrentIndex(index)
        if self._bulk_cond_matrix and column >= 1:
            selection = self.selection_getter()
            if column - 1 < len(selection):
                self.model.cycle_condition(selection[column - 1], name)

    def _bulk_set_condition(self) -> None:
        name = self.combo_bulk_cond.currentText()
        state = bool(self.combo_bulk_cond_state.currentData())
        self.model.bulk_set_condition(name, state, self.selection_getter())

    def _bulk_remove_condition(self) -> None:
        name = self.combo_bulk_cond.currentText()
        self.model.bulk_remove_condition(name, self.selection_getter())
