"""작업 공간 상세 패널의 다중 선택 일괄 섹션: 일괄 동작과 조건 행렬·요약 표."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from PySide6.QtCore import QRegularExpression, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIntValidator,
    QRegularExpressionValidator,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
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
from app.domain.validation import (
    COOLDOWN_SECONDS_PATTERN,
    cooldown_ms_from_seconds_text,
)
from app.presenters.workspace_events import (
    KEEP,
    BulkAction,
    actions_only,
    bulk_action_texts,
)
from app.ui import tokens
from app.ui import style
from app.ui.workspace_detail_base import (
    DetailPanelBase,
    error_label,
    section_label,
    set_message,
)
from app.utils.i18n import txt


# 일괄 조건 표의 값 열 폭(px).
BULK_VALUE_COLUMN = 40


class BulkSectionMixin(DetailPanelBase):
    """다중 선택 일괄 동작(사용·단축키 묶음·동작 전용 항목·조건 추가/변경/제거)과 조건 표."""

    # ── layout ─────────────────────────────────────────────────────────

    def _build_bulk(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        # 구획: 사용·단축키 → 동작(그룹·타이밍·쿨다운) → 조건, 삭제는 맨 아래에 떼어 둔다.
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

        # 상태에는 없는 항목이라 선택이 모두 동작일 때만 켠다.
        box.addWidget(section_label(txt("Action", "동작")))
        self.lbl_bulk_action_hint = QLabel(
            txt(
                "Available when only actions are selected.",
                "동작만 선택하면 쓸 수 있습니다.",
            )
        )
        self.lbl_bulk_action_hint.setWordWrap(True)
        style.caption(self.lbl_bulk_action_hint)
        box.addWidget(self.lbl_bulk_action_hint)
        self.bulk_action_box = QWidget()
        action_box = QVBoxLayout(self.bulk_action_box)
        action_box.setContentsMargins(0, 0, 0, 0)
        action_box.setSpacing(tokens.SPACE_1)
        box.addWidget(self.bulk_action_box)
        group_row = QHBoxLayout()
        group_row.addWidget(QLabel(txt("Group", "그룹")))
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
        action_box.addLayout(group_row)

        timing_form = QFormLayout()
        validator = QIntValidator(0, 999_999, parent)
        self.entry_bulk_duration = QLineEdit()
        self.entry_bulk_random = QLineEdit()
        for entry, label in (
            (
                self.entry_bulk_duration,
                txt("Press time (ms, min 50)", "누름 시간 (ms, 최소 50)"),
            ),
            (self.entry_bulk_random, txt("Random (ms, min 30)", "랜덤 (ms, 최소 30)")),
        ):
            entry.setValidator(validator)
            entry.setMaximumWidth(80)
            timing_form.addRow(label, entry)
        self.entry_bulk_cooldown = QLineEdit()
        self.entry_bulk_cooldown.setValidator(
            QRegularExpressionValidator(
                QRegularExpression(COOLDOWN_SECONDS_PATTERN), parent
            )
        )
        self.entry_bulk_cooldown.setMaximumWidth(80)
        cooldown_label = txt("Cooldown (s, 0.01 steps)", "쿨다운 (초, 소수점 2자리)")
        action_box.addLayout(timing_form)
        timing_row = QHBoxLayout()
        self.btn_bulk_timing = QPushButton(txt("Apply timing", "타이밍 적용"))
        self.btn_bulk_timing.setAutoDefault(False)
        self.btn_bulk_timing.clicked.connect(self._bulk_set_timing)
        timing_row.addWidget(self.btn_bulk_timing)
        timing_row.addStretch(1)
        action_box.addLayout(timing_row)
        self.lbl_bulk_timing_error = error_label()
        action_box.addWidget(self.lbl_bulk_timing_error)
        cooldown_form = QFormLayout()
        cooldown_form.addRow(cooldown_label, self.entry_bulk_cooldown)
        action_box.addLayout(cooldown_form)
        cooldown_row = QHBoxLayout()
        self.btn_bulk_cooldown = QPushButton(txt("Apply cooldown", "쿨다운 적용"))
        self.btn_bulk_cooldown.setAutoDefault(False)
        self.btn_bulk_cooldown.clicked.connect(self._bulk_set_cooldown)
        cooldown_row.addWidget(self.btn_bulk_cooldown)
        cooldown_row.addStretch(1)
        action_box.addLayout(cooldown_row)
        hint = QLabel(
            txt(
                "Blank timing uses the global timing; blank cooldown means none. "
                "A blank \"mixed\" field keeps each action's value.",
                "타이밍을 비우면 전역 타이밍, 쿨다운을 비우면 없음입니다. "
                "\"여러 값\"을 비워 두면 동작마다 그대로 둡니다.",
            )
        )
        hint.setWordWrap(True)
        style.caption(hint)
        action_box.addWidget(hint)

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

    def _refresh_bulk_actions(self) -> None:
        selection = self.selection_getter()
        enabled = actions_only(selection)
        self.bulk_action_box.setEnabled(enabled)
        self.lbl_bulk_action_hint.setVisible(not enabled)
        set_message(self.lbl_bulk_timing_error, "")
        texts = bulk_action_texts(selection)
        for entry, text in zip(
            (self.entry_bulk_duration, self.entry_bulk_random, self.entry_bulk_cooldown),
            texts,
            strict=True,
        ):
            entry.setText(text or "")
            entry.setPlaceholderText("" if text is not None else txt("mixed", "여러 값"))

    @staticmethod
    def _bulk_entry_ms(entry: QLineEdit) -> int | None | Literal["keep"]:
        """빈 칸은 전역 타이밍, "여러 값"을 비워 둔 칸은 이벤트마다 그대로 둔다."""
        text = entry.text().strip()
        if text:
            return int(text)
        return KEEP if entry.placeholderText() else None

    def _bulk_set_timing(self) -> None:
        ok = self.model.bulk_set_timing(
            self._bulk_entry_ms(self.entry_bulk_duration),
            self._bulk_entry_ms(self.entry_bulk_random),
            self.selection_getter(),
        )
        set_message(
            self.lbl_bulk_timing_error,
            ""
            if ok
            else txt(
                "Press time must be at least 50 ms and random at least 30 ms.",
                "누름 시간은 50ms, 랜덤은 30ms 이상이어야 합니다.",
            ),
        )

    def _bulk_set_cooldown(self) -> None:
        entry = self.entry_bulk_cooldown
        if not entry.text().strip() and entry.placeholderText():
            return  # "여러 값"을 비워 둔 채 적용: 이벤트마다 그대로 둔다.
        cooldown_ms = cooldown_ms_from_seconds_text(entry.text())
        if cooldown_ms is not None:
            self.model.bulk_set_cooldown(cooldown_ms, self.selection_getter())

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
