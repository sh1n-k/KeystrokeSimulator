"""작업 공간 오른쪽 상세 패널: 독립 섹션 위젯들을 합성해 선택한 이벤트를 편집한다."""

from __future__ import annotations

import html
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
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
    QRadioButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.display_text import (
    UnifiedConditionRow,
    non_bool_condition_rows,
    total_condition_count,
)
from app.domain.event_editing import event_issues
from app.domain.key_codes import KeyCodes
from app.domain.models import EventModel
from app.domain.profile_events import event_display_order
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
from app.ui import style, tokens
from app.ui.workspace_detail_base import (
    PANEL_MIN_WIDTH,
    configure_auto_height_table,
    error_label,
    resize_auto_height_table,
    section_label,
    set_message,
)
from app.ui.workspace_detail_bulk import BulkSectionWidget
from app.ui.workspace_detail_gauge import GaugeSectionWidget
from app.ui.workspace_detail_glance_strip import GlanceStripSectionWidget
from app.ui.workspace_detail_hexparty import HexPartySectionWidget
from app.ui.workspace_detail_screen import ScreenSectionWidget
from app.utils.i18n import txt

if TYPE_CHECKING:
    from app.ui.capture_hud import CaptureHud

WAIT_KEY_ITEM = "__wait__"


class EventDetailPanel(QScrollArea):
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
        self.open_event = open_event
        self._usage_targets: list[EventModel] = []
        self.running_getter = running_getter
        self.selection_getter = selection_getter
        self.current: EventModel | None = None
        self.selection: list[EventModel] = []
        self._syncing = False

        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumWidth(PANEL_MIN_WIDTH)
        body = QWidget(self)
        self.setWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(
            tokens.SPACE_3, tokens.SPACE_3, tokens.SPACE_3, tokens.SPACE_3
        )
        root.setSpacing(tokens.SPACE_2)

        self.lbl_title = QLabel(body)
        self.lbl_title.setWordWrap(True)
        title_font = self.lbl_title.font()
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() + 2)
        self.lbl_title.setFont(title_font)
        root.addWidget(self.lbl_title)

        self.editor = QWidget(body)
        self._build_editor(self.editor)
        root.addWidget(self.editor)

        self.bulk_section = BulkSectionWidget(
            self.model, selection_getter=self.selection_getter, parent=body
        )
        self.bulk = self.bulk_section
        root.addWidget(self.bulk_section)

        self.lbl_placeholder = QLabel(
            txt(
                "Select an event to edit it here. ↑/↓ moves between events.",
                "이벤트를 선택하면 여기에서 바로 편집합니다. ↑/↓로 이동합니다.",
            ),
            body,
        )
        self.lbl_placeholder.setWordWrap(True)
        style.caption(self.lbl_placeholder)
        root.addWidget(self.lbl_placeholder)
        root.addStretch(1)
        self.show_events([])

    @property
    def capture_hud(self) -> CaptureHud | None:
        return self.screen_section.capture_hud

    def close_point_picker(self) -> None:
        self.gauge_section.close_point_picker()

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

        self.entry_name = QLineEdit(parent)
        self.entry_name.editingFinished.connect(self.commit_name)
        self.lbl_name_error = error_label(parent)
        name_box = QVBoxLayout()
        name_box.setSpacing(2)
        name_box.addWidget(self.entry_name)
        name_box.addWidget(self.lbl_name_error)
        self.lbl_name = QLabel(txt("Name", "이름"), parent)
        form.addRow(self.lbl_name, name_box)

        kind_row = QHBoxLayout()
        self.kind_group = QButtonGroup(self)
        self.radio_signal = QRadioButton(txt("State", "상태"), parent)
        self.radio_rule = QRadioButton(txt("Action", "동작"), parent)
        for button in (self.radio_signal, self.radio_rule):
            self.kind_group.addButton(button)
            kind_row.addWidget(button)
        self.lbl_kind_gauge = QLabel(txt("Gauge (state)", "게이지 (상태)"), parent)
        self.lbl_kind_gauge.hide()
        kind_row.addWidget(self.lbl_kind_gauge)
        kind_row.addStretch(1)
        self.kind_group.buttonClicked.connect(self._on_kind_changed)
        self.lbl_type = QLabel(txt("Type", "종류"), parent)
        form.addRow(self.lbl_type, kind_row)

        self.combo_key = QComboBox(parent)
        self.combo_key.addItem("")
        self.combo_key.addItem(
            txt("(Wait — no input)", "(대기 — 입력 없음)"), WAIT_KEY_ITEM
        )
        self.combo_key.addItems(KeyCodes.get_key_name_list())
        if sys.platform == "darwin":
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
        self.lbl_key = QLabel(txt("Key", "키"), parent)
        form.addRow(self.lbl_key, self.combo_key)

        self.combo_group = QComboBox(parent)
        self.combo_group.setEditable(True)
        self.combo_group.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_group.activated.connect(self._on_group_changed)
        line = self.combo_group.lineEdit()
        if line is not None:
            line.editingFinished.connect(self._on_group_changed)
        self.lbl_group_hint = QLabel(parent)
        self.lbl_group_hint.setWordWrap(True)
        style.caption(self.lbl_group_hint)
        group_box = QVBoxLayout()
        group_box.setSpacing(2)
        group_box.addWidget(self.combo_group)
        group_box.addWidget(self.lbl_group_hint)
        self.lbl_group = QLabel(txt("Group", "그룹"), parent)
        form.addRow(self.lbl_group, group_box)
        box.addLayout(form)

        flags = QHBoxLayout()
        self.chk_use = QCheckBox(txt("In use", "사용"), parent)
        self.chk_use.toggled.connect(self._on_use_changed)
        self.chk_toggle = QCheckBox(txt("Hotkey on/off set", "단축키로 켜고 끄기"), parent)
        self.chk_toggle.toggled.connect(self._on_toggle_changed)
        flags.addWidget(self.chk_use)
        flags.addWidget(self.chk_toggle)
        flags.addStretch(1)
        box.addLayout(flags)

        # --- top warning banner (immediately visible without scrolling) ---
        self.lbl_issues = QLabel(parent)
        self.lbl_issues.setWordWrap(True)
        self.lbl_issues.setStyleSheet(f"color: {style.status_colors('warn')[1]};")
        box.addWidget(self.lbl_issues)

        # --- conditions (unified AND overview + single ＋ Add condition ▾ menu) ---
        self.cond_box = QWidget(parent)
        cond_layout = QVBoxLayout(self.cond_box)
        cond_layout.setContentsMargins(0, 0, 0, 0)
        cond_layout.setSpacing(tokens.SPACE_1)
        box.addWidget(self.cond_box)
        self.lbl_cond_section = section_label(txt("Conditions", "조건"), self.cond_box)
        cond_layout.addWidget(self.lbl_cond_section)
        self.cond_table = self._build_condition_table(self.cond_box)
        cond_layout.addWidget(self.cond_table)
        self.non_bool_cond_table = self._build_non_bool_condition_table(self.cond_box)
        cond_layout.addWidget(self.non_bool_cond_table)
        self._non_bool_rows: list[UnifiedConditionRow] = []
        self.lbl_no_cond = QLabel(txt("None", "없음"), self.cond_box)
        style.caption(self.lbl_no_cond)
        cond_layout.addWidget(self.lbl_no_cond)
        self.btn_add_cond = QToolButton(self.cond_box)
        self.btn_add_cond.setText(txt("＋ Add condition ▾", "＋ 조건 추가 ▾"))
        self.btn_add_cond.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.btn_add_cond.setStyleSheet(
            "QToolButton::menu-indicator { image: none; width: 0; }"
        )
        # 기존 테스트/호출 호환: self.cond_menu는 일반 상태 후보 메뉴를 유지한다.
        self.cond_menu = QMenu(self.btn_add_cond)
        self.cond_menu.aboutToShow.connect(self._fill_condition_menu)
        self.add_cond_menu = QMenu(self.btn_add_cond)
        self.add_cond_menu.aboutToShow.connect(self._fill_unified_condition_menu)
        self.btn_add_cond.setMenu(self.add_cond_menu)
        cond_layout.addWidget(self.btn_add_cond, 0, Qt.AlignmentFlag.AlignLeft)

        # --- independent section controllers ---
        self.screen_section = ScreenSectionWidget(
            self.model,
            running_getter=self.running_getter,
            set_entry_name_text=self.entry_name.setText,
            commit_name=self.commit_name,
            parent=parent,
        )
        self.gauge_section = GaugeSectionWidget(
            self.model,
            running_getter=self.running_getter,
            is_capture_open=self.screen_section.is_capture_open,
            viewport_width_getter=lambda: self.viewport().width(),
            parent=parent,
        )
        self.hexparty_section = HexPartySectionWidget(
            self.model,
            running_getter=self.running_getter,
            parent=parent,
        )
        self.glance_strip_section = GlanceStripSectionWidget(
            self.model,
            running_getter=self.running_getter,
            parent=parent,
        )
        # 섹션 위젯 컨트롤러 자체는 숨기고 컨테이너만 정확한 순서로 배치한다.
        self.screen_section.hide()
        self.gauge_section.hide()
        self.hexparty_section.hide()
        self.glance_strip_section.hide()

        box.addWidget(self.glance_strip_section.cond_box)
        box.addWidget(self.gauge_section.gauge_cond_box)
        box.addWidget(self.hexparty_section.hexparty_fold_box)

        # --- used by ---
        self.usage_box = QWidget(parent)
        usage_layout = QVBoxLayout(self.usage_box)
        usage_layout.setContentsMargins(0, 0, 0, 0)
        usage_layout.setSpacing(tokens.SPACE_1)
        self.lbl_usage_section = section_label(txt("Used by", "사용처"), self.usage_box)
        usage_layout.addWidget(self.lbl_usage_section)
        self.lbl_usages = QLabel(self.usage_box)
        self.lbl_usages.setWordWrap(True)
        self.lbl_usages.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_usages.linkActivated.connect(self._on_usage_link)
        usage_layout.addWidget(self.lbl_usages)
        self.lbl_no_usage = QLabel(
            txt(
                "None — no event uses this as a condition.",
                "없음 — 이 이벤트를 조건으로 쓰는 이벤트가 없습니다.",
            ),
            self.usage_box,
        )
        self.lbl_no_usage.setWordWrap(True)
        style.caption(self.lbl_no_usage)
        usage_layout.addWidget(self.lbl_no_usage)
        box.addWidget(self.usage_box)

        box.addWidget(self.screen_section.screen_box)
        box.addWidget(self.gauge_section.gauge_box)
        box.addWidget(self.hexparty_section.hexparty_box)
        box.addWidget(self.glance_strip_section.source_box)
        box.addWidget(self.screen_section.advanced_box)

    def _build_non_bool_condition_table(self, parent: QWidget) -> QTableWidget:
        table = QTableWidget(0, 3, parent)
        table.horizontalHeader().setVisible(False)
        configure_auto_height_table(table)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        table.cellClicked.connect(self._on_non_bool_cond_clicked)
        return table

    def _fill_unified_condition_menu(self) -> None:
        menu = self.add_cond_menu
        menu.clear()
        event = self.current
        if event is None:
            return
        self._fill_condition_menu()
        self.cond_menu.setTitle(txt("State condition", "일반 상태"))
        menu.addMenu(self.cond_menu)
        self.gauge_section.gauge_cond_menu.setTitle(txt("Gauge condition", "게이지"))
        menu.addMenu(self.gauge_section.gauge_cond_menu)
        menu.addSeparator()
        gs_sources = self.model.glance_strip_sources()
        act_gs = menu.addAction(
            txt("Glance Strip condition…", "Glance 스트립 조건…")
            if gs_sources
            else txt(
                "Glance Strip (add source in Addons ▾)",
                "Glance 스트립 (애드온 ▾에서 소스 추가)",
            )
        )
        act_gs.setEnabled(bool(gs_sources))
        act_gs.triggered.connect(self._open_glance_strip_cond_editor)
        hp_sources = self.model.hexparty_sources()
        act_hp = menu.addAction(
            txt("HexParty condition / target…", "HexParty 조건 / 동적 대상…")
            if hp_sources
            else txt(
                "HexParty (add source in Addons ▾)",
                "HexParty (애드온 ▾에서 소스 추가)",
            )
        )
        act_hp.setEnabled(bool(hp_sources))
        act_hp.triggered.connect(self._open_hexparty_cond_editor)

    def _open_glance_strip_cond_editor(self) -> None:
        self.glance_strip_section.open_editor()

    def _open_hexparty_cond_editor(self) -> None:
        self.glance_strip_section.close_editor()
        self.hexparty_section.open_fold()

    def _on_non_bool_cond_clicked(self, row: int, column: int) -> None:
        if column == 2 or not (0 <= row < len(self._non_bool_rows)):
            return
        entry = self._non_bool_rows[row]
        if entry.kind == "glance_strip":
            self._open_glance_strip_cond_editor()
        elif entry.kind == "hexparty":
            self._open_hexparty_cond_editor()

    def _remove_non_bool_condition(self, entry: UnifiedConditionRow) -> None:
        event = self.current
        if event is None:
            return
        if entry.kind == "gauge":
            self.model.remove_gauge_condition(event, entry.ref_name)
        elif entry.kind == "glance_strip" and entry.index is not None:
            self.model.remove_glance_strip_condition(event, entry.index)
        elif entry.kind == "hexparty" and entry.index is not None:
            self.model.remove_hexparty_condition(event, entry.index)

    def _build_condition_table(self, parent: QWidget) -> QTableWidget:
        table = QTableWidget(0, 3, parent)
        table.setHorizontalHeaderLabels(
            [txt("Condition", "조건 이름"), txt("State", "상태"), ""]
        )
        configure_auto_height_table(table)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._on_condition_header_clicked)
        return table

    # ── showing ────────────────────────────────────────────────────────

    def forget(self) -> None:
        self.current = None
        self.selection = []

    def show_events(self, selection: list[EventModel]) -> None:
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
        self.bulk_section.setVisible(len(selection) > 1)
        self.lbl_placeholder.setVisible(not selection)
        if self.current is not None:
            set_message(self.lbl_name_error, "")
            self.screen_section.clear_timing_error()
            self.refresh(force_name=True)
        elif selection:
            self.lbl_title.setText(
                txt("{count} selected", "{count}개 선택됨", count=len(selection))
            )
            self.bulk_section.refresh()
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
            is_gs = event.is_glance_strip()
            is_special_state = is_gauge or is_hexparty or is_gs
            self.lbl_title.setText(event.event_name or txt("(unnamed)", "(이름 없음)"))
            for button in (self.radio_signal, self.radio_rule):
                button.setVisible(not is_special_state)
            self.lbl_kind_gauge.setText(
                "Glance Strip (" + txt("state", "상태") + ")"
                if is_gs
                else "HexParty (" + txt("state", "상태") + ")"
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
            self._refresh_conditions()
            self.gauge_section.refresh(event)
            self.hexparty_section.refresh(event)
            self.glance_strip_section.refresh(event)
            self._refresh_usages()
            self.screen_section.refresh(event)
            issues = event_issues(event)
            self.lbl_issues.setText(
                "\n".join(f"{tokens.STATUS_WARN_ICON} {i}" for i in issues)
            )
            self.lbl_issues.setVisible(bool(issues))
        finally:
            self._syncing = False

    def retranslate(self) -> None:
        self.lbl_name.setText(txt("Name", "이름"))
        self.lbl_type.setText(txt("Type", "종류"))
        self.radio_signal.setText(txt("State", "상태"))
        self.radio_rule.setText(txt("Action", "동작"))
        self.lbl_key.setText(txt("Key", "키"))
        self.lbl_group.setText(txt("Group", "그룹"))
        self.chk_use.setText(txt("In use", "사용"))
        self.chk_toggle.setText(txt("Hotkey on/off set", "단축키로 켜고 끄기"))
        self.lbl_cond_section.setText(txt("Conditions", "조건"))
        self.lbl_no_cond.setText(txt("None", "없음"))
        self.btn_add_cond.setText(txt("＋ Add condition ▾", "＋ 조건 추가 ▾"))
        self.lbl_usage_section.setText(txt("Used by", "사용처"))
        self.lbl_no_usage.setText(
            txt(
                "None — no event uses this as a condition.",
                "없음 — 이 이벤트를 조건으로 쓰는 이벤트가 없습니다.",
            )
        )
        self.lbl_placeholder.setText(
            txt(
                "Select an event to edit it here. ↑/↓ moves between events.",
                "이벤트를 선택하면 여기에서 바로 편집합니다. ↑/↓로 이동합니다.",
            )
        )
        self.cond_table.setHorizontalHeaderLabels(
            [txt("Condition", "조건 이름"), txt("State", "상태"), ""]
        )
        self.screen_section.retranslate()
        if self.current is not None:
            self.refresh(force_name=False)
        elif len(self.selection) > 1:
            self.lbl_title.setText(
                txt("{count} selected", "{count}개 선택됨", count=len(self.selection))
            )
            self.bulk_section.refresh()
        else:
            self.lbl_title.setText(txt("Details", "상세"))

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
        bg, fg = style.status_colors("ready" if state else "error")
        badge = QToolButton(self.cond_table)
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
        table.setRowCount(0)
        table.setRowCount(len(rows))
        for row, (name, state) in enumerate(rows):
            item = QTableWidgetItem(name)
            item.setToolTip(name)
            table.setItem(row, 0, item)
            table.setCellWidget(row, 1, self._state_badge(name, state))
            remove = QToolButton(table)
            remove.setText(tokens.ICON_REMOVE)
            remove.setAutoRaise(True)
            remove.setToolTip(txt("Delete", "삭제"))
            remove.clicked.connect(
                lambda _checked=False, n=name: self._remove_condition(n)
            )
            table.setCellWidget(row, 2, remove)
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
        resize_auto_height_table(table, len(rows))
        table.setVisible(bool(rows))

        nb_rows = (
            non_bool_condition_rows(
                event, event_display_order(self.model.profile.event_list)
            )
            if event is not None
            and not event.is_gauge()
            and not event.is_hexparty()
            and not event.is_glance_strip()
            else []
        )
        self._non_bool_rows = nb_rows
        nb_table = self.non_bool_cond_table
        nb_table.setRowCount(0)
        nb_table.setRowCount(len(nb_rows))
        for idx, entry in enumerate(nb_rows):
            badge_item = QTableWidgetItem(entry.badge)
            badge_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            nb_table.setItem(idx, 0, badge_item)
            summary_item = QTableWidgetItem(entry.summary)
            summary_item.setToolTip(entry.summary)
            summary_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            nb_table.setItem(idx, 1, summary_item)
            remove = QToolButton(nb_table)
            remove.setText(tokens.ICON_REMOVE)
            remove.setAutoRaise(True)
            remove.setToolTip(txt("Delete", "삭제"))
            remove.clicked.connect(
                lambda _checked=False, ent=entry: self._remove_non_bool_condition(ent)
            )
            nb_table.setCellWidget(idx, 2, remove)
        resize_auto_height_table(nb_table, len(nb_rows))
        nb_table.setVisible(bool(nb_rows))

        total = total_condition_count(event) if event is not None else 0
        self.lbl_cond_section.setText(
            txt(
                "Conditions ({n} · all must match)",
                "조건 ({n} · 모두 만족 시 실행)",
                n=total,
            )
            if total > 0
            else txt("Conditions", "조건")
        )
        self.lbl_no_cond.setVisible(event is not None and total == 0)

    def _refresh_usages(self) -> None:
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
