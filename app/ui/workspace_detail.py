"""작업 공간 오른쪽 상세 패널: 선택한 이벤트를 바로 편집한다."""

from __future__ import annotations

import html
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.event_editing import event_issues
from app.domain.key_codes import KeyCodes
from app.domain.models import EventModel
from app.domain.runtime_toggle import (
    MOUSE_BUTTON_3_TRIGGER,
    MOUSE_BUTTON_4_TRIGGER,
    MOUSE_LEFT_CLICK,
    MOUSE_MIDDLE_CLICK,
    MOUSE_RIGHT_CLICK,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
)
from app.presenters.workspace_model import WorkspaceModel
from app.ui import tokens
from app.ui import style
from app.ui.workspace_detail_base import (
    PANEL_MIN_WIDTH,
    error_label,
    section_label,
    set_message,
)
from app.ui.workspace_detail_bulk import BulkSectionMixin
from app.ui.workspace_detail_gauge import GaugeSectionMixin
from app.ui.workspace_detail_hexparty import HexPartySectionMixin
from app.ui.workspace_detail_screen import ScreenSectionMixin
from app.utils.i18n import txt

if TYPE_CHECKING:
    from app.ui.capture_hud import CaptureHud

# 키 드롭다운의 '대기' 항목 데이터. 키 이름 목록과 겹치지 않는다.
WAIT_KEY_ITEM = "__wait__"


class EventDetailPanel(
    GaugeSectionMixin, HexPartySectionMixin, ScreenSectionMixin, BulkSectionMixin
):
    def __init__(
        self,
        model: WorkspaceModel,
        *,
        running_getter: Callable[[], bool],
        selection_getter: Callable[[], list[EventModel]],
        open_event: Callable[[EventModel], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.model = model
        # 사용처 링크를 누르면 그 이벤트를 목록에서 고른다.
        self.open_event = open_event
        self._usage_targets: list[EventModel] = []
        self.running_getter = running_getter
        self.selection_getter = selection_getter
        # `event`는 QWidget.event와 겹치므로 쓰지 않는다.
        self.current: EventModel | None = None
        self.selection: list[EventModel] = []
        self.capture_hud: CaptureHud | None = None
        self._syncing = False
        # 마지막 점 위치 확인: (게이지, 측정 당시 설정). 설정이 바뀌면 결과를 숨긴다.
        self._probe_key: tuple[EventModel, tuple[object, ...]] | None = None
        self._probe_pending: EventModel | None = None
        self._picker_pending = False
        self.point_picker: QWidget | None = None
        self.gauge_picker_ready.connect(self._show_gauge_picker)
        self.gauge_probe_done.connect(self._show_gauge_probe)
        self.hexparty_probe_done.connect(self._show_hexparty_probe)

        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumWidth(PANEL_MIN_WIDTH)
        body = QWidget()
        self.setWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(
            tokens.SPACE_3, tokens.SPACE_3, tokens.SPACE_3, tokens.SPACE_3
        )
        root.setSpacing(tokens.SPACE_2)

        self.lbl_title = QLabel()
        self.lbl_title.setWordWrap(True)
        title_font = self.lbl_title.font()
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() + 2)
        self.lbl_title.setFont(title_font)
        root.addWidget(self.lbl_title)

        self.editor = QWidget()
        self._build_editor(self.editor)
        root.addWidget(self.editor)

        self.bulk = QWidget()
        self._build_bulk(self.bulk)
        root.addWidget(self.bulk)

        self.lbl_placeholder = QLabel(
            txt(
                "Select an event to edit it here. ↑/↓ moves between events.",
                "이벤트를 선택하면 여기에서 바로 편집합니다. ↑/↓로 이동합니다.",
            )
        )
        self.lbl_placeholder.setWordWrap(True)
        style.caption(self.lbl_placeholder)
        root.addWidget(self.lbl_placeholder)
        root.addStretch(1)
        self.show_events([])

    # ── layout ─────────────────────────────────────────────────────────

    def _build_editor(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )

        self.entry_name = QLineEdit()
        self.entry_name.editingFinished.connect(self.commit_name)
        self.lbl_name_error = error_label()
        name_box = QVBoxLayout()
        name_box.setSpacing(2)
        name_box.addWidget(self.entry_name)
        name_box.addWidget(self.lbl_name_error)
        form.addRow(txt("Name", "이름"), name_box)

        kind_row = QHBoxLayout()
        self.kind_group = QButtonGroup(self)
        self.radio_signal = QRadioButton(txt("State", "상태"))
        self.radio_rule = QRadioButton(txt("Action", "동작"))
        for button in (self.radio_signal, self.radio_rule):
            self.kind_group.addButton(button)
            kind_row.addWidget(button)
        self.lbl_kind_gauge = QLabel(txt("Gauge (state)", "게이지 (상태)"))
        self.lbl_kind_gauge.hide()
        kind_row.addWidget(self.lbl_kind_gauge)
        kind_row.addStretch(1)
        self.kind_group.buttonClicked.connect(self._on_kind_changed)
        form.addRow(txt("Type", "종류"), kind_row)

        self.combo_key = QComboBox()
        self.combo_key.addItem("")
        # 키 이름과 겹치지 않도록 항목 데이터로 구분한다.
        self.combo_key.addItem(
            txt("(Wait — no input)", "(대기 — 입력 없음)"), WAIT_KEY_ITEM
        )
        self.combo_key.addItems(KeyCodes.get_key_name_list())
        if sys.platform == "darwin":
            # 마우스 동작은 표시 문자열과 저장값(항목 데이터)이 다르다.
            for value, label in (
                (MOUSE_LEFT_CLICK, txt("Mouse left click", "마우스 왼쪽 클릭")),
                (MOUSE_RIGHT_CLICK, txt("Mouse right click", "마우스 오른쪽 클릭")),
                (MOUSE_MIDDLE_CLICK, txt("Mouse middle click", "마우스 가운데 클릭")),
                (MOUSE_BUTTON_3_TRIGGER, txt("Mouse back button", "마우스 뒤로 버튼")),
                (
                    MOUSE_BUTTON_4_TRIGGER,
                    txt("Mouse forward button", "마우스 앞으로 버튼"),
                ),
                (WHEEL_UP_TRIGGER, txt("Mouse wheel up", "마우스 휠 위로")),
                (WHEEL_DOWN_TRIGGER, txt("Mouse wheel down", "마우스 휠 아래로")),
            ):
                self.combo_key.addItem(label, value)
        self.combo_key.setMaxVisibleItems(20)
        self.combo_key.activated.connect(self._on_key_changed)
        self.lbl_key = QLabel(txt("Key", "키"))
        form.addRow(self.lbl_key, self.combo_key)

        self.combo_group = QComboBox()
        self.combo_group.setEditable(True)
        self.combo_group.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_group.activated.connect(self._on_group_changed)
        line = self.combo_group.lineEdit()
        if line is not None:
            line.editingFinished.connect(self._on_group_changed)
        self.lbl_group_hint = QLabel()
        self.lbl_group_hint.setWordWrap(True)
        style.caption(self.lbl_group_hint)
        group_box = QVBoxLayout()
        group_box.setSpacing(2)
        group_box.addWidget(self.combo_group)
        group_box.addWidget(self.lbl_group_hint)
        self.lbl_group = QLabel(txt("Group", "그룹"))
        form.addRow(self.lbl_group, group_box)
        box.addLayout(form)

        flags = QHBoxLayout()
        self.chk_use = QCheckBox(txt("In use", "사용"))
        self.chk_use.toggled.connect(self._on_use_changed)
        self.chk_toggle = QCheckBox(txt("Hotkey on/off set", "단축키로 켜고 끄기"))
        self.chk_toggle.toggled.connect(self._on_toggle_changed)
        flags.addWidget(self.chk_use)
        flags.addWidget(self.chk_toggle)
        flags.addStretch(1)
        box.addLayout(flags)

        # --- conditions ---
        self.cond_box = QWidget()
        cond_layout = QVBoxLayout(self.cond_box)
        cond_layout.setContentsMargins(0, 0, 0, 0)
        cond_layout.setSpacing(tokens.SPACE_1)
        box.addWidget(self.cond_box)
        cond_layout.addWidget(section_label(txt("Conditions", "조건")))
        self.cond_table = self._build_condition_table()
        cond_layout.addWidget(self.cond_table)
        self.lbl_no_cond = QLabel(txt("None", "없음"))
        style.caption(self.lbl_no_cond)
        cond_layout.addWidget(self.lbl_no_cond)
        self.btn_add_cond = QToolButton()
        self.btn_add_cond.setText(txt("＋ Add condition", "＋ 조건 추가"))
        self.btn_add_cond.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        # macOS draws the menu arrow over the label; the ＋ already says "menu".
        self.btn_add_cond.setStyleSheet(
            "QToolButton::menu-indicator { image: none; width: 0; }"
        )
        self.cond_menu = QMenu(self.btn_add_cond)
        self.cond_menu.aboutToShow.connect(self._fill_condition_menu)
        self.btn_add_cond.setMenu(self.cond_menu)
        cond_layout.addWidget(self.btn_add_cond, 0, Qt.AlignmentFlag.AlignLeft)

        # --- gauge conditions ---
        self.gauge_cond_box = QWidget(parent)
        self._build_gauge_conditions(self.gauge_cond_box)
        box.addWidget(self.gauge_cond_box)

        # --- hexparty collapsible section (conditions + dynamic action) ---
        self.hexparty_fold_box = QWidget(parent)
        self._build_hexparty_fold(self.hexparty_fold_box)
        box.addWidget(self.hexparty_fold_box)

        # --- used by: 이 이벤트를 조건으로 쓰는 이벤트 ---
        self.usage_box = QWidget()
        usage_layout = QVBoxLayout(self.usage_box)
        usage_layout.setContentsMargins(0, 0, 0, 0)
        usage_layout.setSpacing(tokens.SPACE_1)
        usage_layout.addWidget(section_label(txt("Used by", "사용처")))
        self.lbl_usages = QLabel()
        self.lbl_usages.setWordWrap(True)
        self.lbl_usages.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_usages.linkActivated.connect(self._on_usage_link)
        usage_layout.addWidget(self.lbl_usages)
        self.lbl_no_usage = QLabel(
            txt(
                "None — no event uses this as a condition.",
                "없음 — 이 이벤트를 조건으로 쓰는 이벤트가 없습니다.",
            )
        )
        self.lbl_no_usage.setWordWrap(True)
        style.caption(self.lbl_no_usage)
        usage_layout.addWidget(self.lbl_no_usage)
        box.addWidget(self.usage_box)

        # --- screen (게이지는 첫 칸) ---
        self.lbl_screen_section = section_label(txt("Screen", "화면"))
        box.addWidget(self.lbl_screen_section)
        self.lbl_thumb = QLabel()
        self.lbl_thumb.setFrameShape(QFrame.Shape.StyledPanel)
        self.lbl_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_thumb.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        box.addWidget(self.lbl_thumb, 0, Qt.AlignmentFlag.AlignLeft)
        info = QHBoxLayout()
        self.lbl_swatch = QLabel()
        self.lbl_swatch.setFixedSize(16, 16)
        self.lbl_screen = QLabel()
        style.caption(self.lbl_screen)
        info.addWidget(self.lbl_swatch)
        info.addWidget(self.lbl_screen, 1)
        box.addLayout(info)
        buttons = QHBoxLayout()
        self.btn_capture = QPushButton(txt("Capture…", "캡처…"))
        self.btn_capture.setAutoDefault(False)
        self.btn_capture.clicked.connect(self.open_capture)
        self.btn_clear_screen = QPushButton(txt("Clear", "지우기"))
        self.btn_clear_screen.setAutoDefault(False)
        self.btn_clear_screen.clicked.connect(self._on_clear_screen)
        buttons.addWidget(self.btn_capture)
        buttons.addWidget(self.btn_clear_screen)
        buttons.addStretch(1)
        box.addLayout(buttons)

        # --- gauge (gauge events only) ---
        # 화면(첫 칸) 뒤에 둔다: 마지막 칸·점 위치 확인이 첫 칸을 전제로 한다.
        # 상태·동작에서는 숨겨지므로 그쪽 순서는 그대로다.
        self.gauge_box = QWidget(parent)
        self._build_gauge(self.gauge_box)
        box.addWidget(self.gauge_box)

        # --- hexparty source (hexparty events only) ---
        self.hexparty_box = QWidget(parent)
        self._build_hexparty_source(self.hexparty_box)
        box.addWidget(self.hexparty_box)

        # --- advanced ---
        self.btn_advanced = QToolButton()
        self.btn_advanced.setCheckable(True)
        self.btn_advanced.setAutoRaise(True)
        self.btn_advanced.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.btn_advanced.toggled.connect(self._toggle_advanced)
        box.addWidget(self.btn_advanced, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced = QWidget()
        self._build_advanced(self.advanced)
        self.advanced.hide()
        box.addWidget(self.advanced)

        self.lbl_issues = QLabel()
        self.lbl_issues.setWordWrap(True)
        self.lbl_issues.setStyleSheet(f"color: {style.status_colors('warn')[1]};")
        box.addWidget(self.lbl_issues)

    def _build_condition_table(self) -> QTableWidget:
        table = QTableWidget(0, 3)
        table.setHorizontalHeaderLabels(
            [txt("Condition", "조건 이름"), txt("State", "상태"), ""]
        )
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setAlternatingRowColors(True)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        # 패널이 통째로 스크롤되므로 표는 행 수만큼 늘어나고 자체 스크롤은 없다.
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        table.verticalHeader().hide()
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        header.setHighlightSections(False)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._on_condition_header_clicked)
        return table

    # ── showing ────────────────────────────────────────────────────────

    def forget(self) -> None:
        """다른 프로필·실행 세트를 열 때: 확정하지 않고 선택을 비운다."""
        self.current = None
        self.selection = []

    def show_events(self, selection: list[EventModel]) -> None:
        """선택이 바뀔 때. 편집 중인 이름은 먼저 확정한다."""
        same = len(selection) == len(self.selection) and all(
            a is b for a, b in zip(selection, self.selection, strict=True)
        )
        if same and self.current is not None:
            self.refresh()
            return
        if self.current is not None and not self._syncing:
            self.commit_name()
        self.selection = list(selection)
        self.current = selection[0] if len(selection) == 1 else None
        self.editor.setVisible(self.current is not None)
        self.bulk.setVisible(len(selection) > 1)
        self.lbl_placeholder.setVisible(not selection)
        if self.current is not None:
            set_message(self.lbl_name_error, "")
            set_message(self.lbl_timing_error, "")
            self.refresh(force_name=True)
        elif selection:
            self.lbl_title.setText(
                txt("{count} selected", "{count}개 선택됨", count=len(selection))
            )
            current = self.combo_bulk_group.currentText()
            self.combo_bulk_group.clear()
            self.combo_bulk_group.addItems(self.model.group_names())
            self.combo_bulk_group.setEditText(current)
            self._refresh_bulk_actions()
            self._refresh_bulk_conditions()
        else:
            self.lbl_title.setText(txt("Details", "상세"))

    def refresh(self, *, force_name: bool = False) -> None:
        event = self.current
        if event is None:
            if len(self.selection) > 1:
                self.lbl_title.setText(
                    txt(
                        "{count} selected",
                        "{count}개 선택됨",
                        count=len(self.selection),
                    )
                )
            return
        self._syncing = True
        try:
            is_rule = bool(event.execute_action)
            is_gauge = event.is_gauge()
            is_hexparty = event.is_hexparty()
            is_special_state = is_gauge or is_hexparty
            self.lbl_title.setText(event.event_name or txt("(unnamed)", "(이름 없음)"))
            for button in (self.radio_signal, self.radio_rule):
                button.setVisible(not is_special_state)
            self.lbl_kind_gauge.setText(
                "HexParty (" + txt("state", "상태") + ")"
                if is_hexparty
                else txt("Gauge (state)", "게이지 (상태)")
            )
            self.lbl_kind_gauge.setVisible(is_special_state)
            if force_name or not self.entry_name.hasFocus():
                self.entry_name.setText(event.event_name or "")
            self.radio_rule.setChecked(is_rule)
            self.radio_signal.setChecked(not is_rule)
            if event.wait_action:
                index = self.combo_key.findData(WAIT_KEY_ITEM)
            else:
                key = event.key_to_enter or ""
                index = self.combo_key.findText(key)
                if index < 0:
                    # 마우스 동작은 저장값이 항목 데이터에 있다.
                    index = self.combo_key.findData(key)
            self.combo_key.setCurrentIndex(max(index, 0))
            self.combo_key.setEnabled(is_rule)
            self.lbl_key.setEnabled(is_rule)
            group_line = self.combo_group.lineEdit()
            editing_group = group_line is not None and group_line.hasFocus()
            if force_name or not editing_group:
                self.combo_group.clear()
                self.combo_group.addItems(self.model.group_names())
                self.combo_group.setEditText((event.group_id or "").strip())
            self.combo_group.setEnabled(is_rule)
            self.lbl_group_hint.setText(self._group_hint(event))
            self.chk_use.setChecked(bool(event.use_event))
            self.chk_toggle.setChecked(bool(event.runtime_toggle_member))
            self.chk_toggle.setVisible(
                bool(self.model.profile.runtime_toggle_enabled) and not is_special_state
            )
            self.cond_box.setVisible(not is_special_state)
            self.lbl_screen_section.setVisible(not is_hexparty)
            self.lbl_thumb.setVisible(not is_hexparty)
            self.lbl_swatch.setVisible(not is_hexparty)
            self.lbl_screen.setVisible(not is_hexparty)
            self.btn_capture.setVisible(not is_hexparty)
            self.btn_clear_screen.setVisible(not is_hexparty)
            self.lbl_screen_section.setText(
                txt("First cell", "첫 칸") if is_gauge else txt("Screen", "화면")
            )
            self.btn_capture.setText(
                txt("Capture first cell…", "첫 칸 캡처…")
                if is_gauge
                else txt("Capture…", "캡처…")
            )
            self._refresh_conditions()
            self._refresh_gauge_conditions()
            self._refresh_hexparty()
            self._refresh_usages()
            self._refresh_gauge()
            if not is_hexparty:
                self._refresh_screen()
            self._refresh_advanced()
            self.btn_advanced.setVisible(not is_special_state)
            self.advanced.setVisible(
                not is_special_state and self.btn_advanced.isChecked()
            )
            issues = event_issues(event)
            self.lbl_issues.setText(
                "\n".join(f"{tokens.STATUS_WARN_ICON} {i}" for i in issues)
            )
            self.lbl_issues.setVisible(bool(issues))
        finally:
            self._syncing = False

    @staticmethod
    def _group_hint(event: EventModel) -> str:
        if not event.execute_action:
            return txt(
                "States only feed conditions; groups apply to actions.",
                "상태는 조건으로만 쓰입니다. 그룹은 동작에만 적용됩니다.",
            )
        if (event.group_id or "").strip():
            return txt(
                "Only one action per group runs: the highest in the list.",
                "그룹에서는 목록 위쪽 동작 하나만 실행됩니다.",
            )
        return txt(
            "No group: every matching action runs, so order does not matter.",
            "그룹 없음: 조건이 맞는 동작이 모두 실행되어 순서가 상관없습니다.",
        )

    @staticmethod
    def _state_label(state: bool) -> str:
        return txt("on", "켜짐") if state else txt("off", "꺼짐")

    def _state_badge(self, name: str, state: bool) -> QToolButton:
        """누르면 켜짐/꺼짐이 바뀌는 색 배지."""
        bg, fg = style.status_colors("ready" if state else "error")
        badge = QToolButton()
        badge.setObjectName("condition_state")
        icon = "●" if state else "○"
        badge.setText(f"{icon} {self._state_label(state)}")
        badge.setToolTip(txt("Click to switch", "눌러서 바꾸기"))
        badge.setCursor(Qt.CursorShape.PointingHandCursor)
        badge.setStyleSheet(
            f"QToolButton {{ background: {bg}; color: {fg}; border: none;"
            f" border-radius: 4px; padding: 1px 8px; }}"
        )
        badge.clicked.connect(
            lambda _checked=False, n=name, s=state: self._set_condition(n, not s)
        )
        return badge

    def _refresh_conditions(self) -> None:
        table = self.cond_table
        event = self.current
        rows = self.model.condition_rows(event) if event is not None else []
        table.setRowCount(0)  # 이전 행의 셀 위젯도 함께 지운다
        table.setRowCount(len(rows))
        for row, (name, state) in enumerate(rows):
            item = QTableWidgetItem(name)
            item.setToolTip(name)
            table.setItem(row, 0, item)
            table.setCellWidget(row, 1, self._state_badge(name, state))
            remove = QToolButton()
            remove.setText(tokens.ICON_REMOVE)
            remove.setAutoRaise(True)
            remove.setToolTip(txt("Delete", "삭제"))
            remove.clicked.connect(
                lambda _checked=False, n=name: self._remove_condition(n)
            )
            table.setCellWidget(row, 2, remove)
        table.resizeRowsToContents()
        header = table.horizontalHeader()
        column = self.model.condition_sort
        header.setSortIndicatorShown(column is not None)
        if column is not None:
            header.setSortIndicator(
                0 if column == "name" else 1,
                Qt.SortOrder.DescendingOrder
                if self.model.condition_sort_descending
                else Qt.SortOrder.AscendingOrder,
            )
        height = header.sizeHint().height() + 2 * table.frameWidth()
        height += sum(table.rowHeight(r) for r in range(len(rows)))
        table.setFixedHeight(height)
        table.setVisible(bool(rows))
        self.lbl_no_cond.setVisible(event is not None and not rows)

    def _refresh_usages(self) -> None:
        """상태·게이지는 늘 보이고(없으면 '없음'), 동작은 다른 이벤트가 쓸 때만 보인다."""
        event = self.current
        rows = self.model.usage_rows(event) if event is not None else []
        self._usage_targets = [user for user, _text in rows]
        self.lbl_usages.setText(
            " · ".join(
                f'<a href="{index}">{html.escape(text)}</a>'
                for index, (_user, text) in enumerate(rows)
            )
        )
        self.lbl_usages.setVisible(bool(rows))
        self.lbl_no_usage.setVisible(not rows)
        show = event is not None and (bool(rows) or not event.execute_action)
        self.usage_box.setVisible(show)

    def _on_usage_link(self, href: str) -> None:
        index = int(href)
        if index < len(self._usage_targets):
            self.open_event(self._usage_targets[index])

    def _on_condition_header_clicked(self, section: int) -> None:
        if section not in (0, 1):
            return
        self.model.cycle_condition_sort("name" if section == 0 else "state")
        self._refresh_conditions()

    # ── commits ────────────────────────────────────────────────────────

    def commit_name(self) -> bool:
        """입력한 이름을 확정한다. 거부되면 이유를 보이고 False."""
        event = self.current
        if event is None or self._syncing:
            return True
        error = self.model.rename_event(event, self.entry_name.text())
        set_message(self.lbl_name_error, error)
        return not error

    def _on_kind_changed(self, *_args: object) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_event_kind(self.current, self.radio_rule.isChecked())

    def _on_key_changed(self, *_args: object) -> None:
        if self.current is None or self._syncing:
            return
        if self.combo_key.currentData() == WAIT_KEY_ITEM:
            self.model.set_event_wait(self.current)
            return
        self.model.set_event_key(
            self.current,
            self.combo_key.currentData() or self.combo_key.currentText() or None,
        )

    def _on_group_changed(self, *_args: object) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_event_group(self.current, self.combo_group.currentText())

    def _on_use_changed(self, checked: bool) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_event_use(self.current, checked)

    def _on_toggle_changed(self, checked: bool) -> None:
        if self.current is None or self._syncing:
            return
        self.model.set_event_toggle_member(self.current, checked)

    def _set_condition(self, name: str, state: bool) -> None:
        if self.current is not None:
            self.model.set_condition(self.current, name, state)

    def _remove_condition(self, name: str) -> None:
        if self.current is not None:
            self.model.remove_condition(self.current, name)

    def _fill_condition_menu(self) -> None:
        menu = self.cond_menu
        menu.clear()
        event = self.current
        candidates = self.model.condition_candidates(event) if event is not None else []
        if not candidates:
            action = menu.addAction(txt("No other events", "다른 이벤트가 없습니다"))
            action.setEnabled(False)
            return
        last_kind: bool | None = None
        for candidate, cycle in candidates:
            kind = bool(candidate.execute_action)
            if last_kind is not None and kind != last_kind:
                menu.addSeparator()
            last_kind = kind
            name = candidate.event_name or ""
            if cycle:
                action = menu.addAction(
                    txt(
                        "{name} — circular: {path}",
                        "{name} — 순환: {path}",
                        name=name,
                        path=" → ".join(cycle),
                    )
                )
                action.setEnabled(False)
            else:
                action = menu.addAction(name)
                action.triggered.connect(
                    lambda _checked=False, n=name: self._set_condition(n, True)
                )
