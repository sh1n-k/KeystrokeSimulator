"""작업 공간 오른쪽 상세 패널: 선택한 이벤트를 바로 편집한다."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from PIL import Image
from loguru import logger
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QIntValidator, QPixmap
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
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.capture_geometry import CaptureResult
from app.domain.capture_render import render_gauge_points, render_overlay
from app.domain.display_text import (
    BulkConditionRow,
    bulk_condition_rows,
    bulk_condition_view,
    BULK_COLUMN_MARKS,
    bulk_column_legend,
)
from app.domain.event_editing import capture_from_event, event_issues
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
from app.domain.key_codes import KeyCodes
from app.domain.models import EventModel, GaugeCondition, Position
from app.domain.profile_events import event_has_screen
from app.domain.validation import MAX_REGION_SIZE, MIN_REGION_SIZE
from app.presenters.gauge_point_picker import (
    GaugePointPicker,
    PickMode,
    capture_primary_screen,
)
from app.presenters.workspace_events import BulkAction
from app.presenters.workspace_model import WorkspaceModel
from app.ui import tokens
from app.ui import style
from app.utils.i18n import txt

if TYPE_CHECKING:
    from app.ui.capture_hud import CaptureHud

THUMB_MAX = 160
# 키 드롭다운의 '대기' 항목 데이터. 키 이름 목록과 겹치지 않는다.
WAIT_KEY_ITEM = "__wait__"
PANEL_WIDTH = 340
# 일괄 조건 표의 값 열 폭(px).
BULK_VALUE_COLUMN = 40
# 점 위치 확인 미리보기 최대 높이(px). 세로 게이지가 패널을 넘지 않게 한다.
GAUGE_PROBE_MAX_HEIGHT = 240
# 작업 공간 창을 숨긴 뒤 화면을 찍기까지 기다리는 시간(ms). 창이 사라지는 애니메이션.
PICKER_HIDE_DELAY_MS = 300


def pil_to_pixmap(image: Image.Image) -> QPixmap:
    rgba = image.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimage = QImage(
        data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888
    )
    return QPixmap.fromImage(qimage.copy())


def _section_label(text: str) -> QLabel:
    label = QLabel(text)
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    label.setContentsMargins(0, tokens.SPACE_3, 0, 0)
    return label


def _error_label() -> QLabel:
    label = QLabel()
    label.setWordWrap(True)
    label.setStyleSheet(f"color: {style.status_colors('error')[1]};")
    label.hide()
    return label


def _set_message(label: QLabel, text: str) -> None:
    label.setText(text)
    label.setVisible(bool(text))


class EventDetailPanel(QScrollArea):
    # 점 위치 확인 결과(작업 스레드 → 메인 스레드): ((게이지, 측정 당시 설정), 측정 결과)
    gauge_probe_done = Signal(object, object)
    # 마지막 칸·빈 칸 고르기용 정지 화면(작업 스레드 → 메인 스레드): ((게이지, 모드), 이미지|None)
    gauge_picker_ready = Signal(object, object)

    def __init__(
        self,
        model: WorkspaceModel,
        *,
        running_getter: Callable[[], bool],
        selection_getter: Callable[[], list[EventModel]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.model = model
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

        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumWidth(280)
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
        self.lbl_name_error = _error_label()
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
        cond_layout.addWidget(_section_label(txt("Conditions", "조건")))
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
        self.gauge_cond_box = QWidget()
        self._build_gauge_conditions(self.gauge_cond_box)
        box.addWidget(self.gauge_cond_box)

        # --- gauge (gauge events only) ---
        self.gauge_box = QWidget()
        self._build_gauge(self.gauge_box)
        box.addWidget(self.gauge_box)

        # --- screen ---
        box.addWidget(_section_label(txt("Screen", "화면")))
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

    def _build_gauge_conditions(self, parent: QWidget) -> None:
        layout = QVBoxLayout(parent)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_1)
        layout.addWidget(_section_label(txt("Gauge conditions", "게이지 조건")))
        table = QTableWidget(0, 4)
        table.setHorizontalHeaderLabels(
            [txt("Gauge", "게이지"), txt("Cells", "칸 범위"), txt("Drop", "급감"), ""]
        )
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        table.verticalHeader().hide()
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        header.setHighlightSections(False)
        self.gauge_cond_table = table
        layout.addWidget(table)
        self.lbl_gauge_cond_hint = QLabel(
            txt(
                "Cells: blank (—) means no limit. An unreadable gauge fails every condition.",
                "칸 범위: 비우면(—) 제한 없음. 게이지를 읽지 못하면 조건이 모두 거짓입니다.",
            )
        )
        self.lbl_gauge_cond_hint.setWordWrap(True)
        style.caption(self.lbl_gauge_cond_hint)
        layout.addWidget(self.lbl_gauge_cond_hint)
        self.lbl_gauge_cond_error = _error_label()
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
        layout.addWidget(_section_label(txt("Gauge", "게이지")))
        form = QFormLayout()
        self.spin_gauge_cells = QSpinBox()
        self.spin_gauge_cells.setRange(MIN_GAUGE_CELLS, MAX_GAUGE_CELLS)
        self.spin_gauge_cells.setKeyboardTracking(False)
        self.spin_gauge_cells.valueChanged.connect(self._on_gauge_cells_changed)
        form.addRow(txt("Cells", "칸 수"), self.spin_gauge_cells)
        end_row = QHBoxLayout()
        self.lbl_gauge_end = QLabel()
        style.caption(self.lbl_gauge_end)
        self.btn_gauge_end = QPushButton(txt("Pick last cell…", "마지막 칸 지정…"))
        self.btn_gauge_end.setAutoDefault(False)
        self.btn_gauge_end.clicked.connect(self.open_gauge_end_capture)
        end_row.addWidget(self.btn_gauge_end)
        end_row.addWidget(self.lbl_gauge_end, 1)
        form.addRow(txt("Last cell", "마지막 칸"), end_row)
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
        layout.addLayout(form)
        self.lbl_gauge_pick_error = _error_label()
        layout.addWidget(self.lbl_gauge_pick_error)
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
        layout.addLayout(probe_row)
        self.lbl_gauge_probe_image = QLabel()
        self.lbl_gauge_probe_image.setFrameShape(QFrame.Shape.StyledPanel)
        self.lbl_gauge_probe_image.hide()
        layout.addWidget(self.lbl_gauge_probe_image, 0, Qt.AlignmentFlag.AlignLeft)
        self.lbl_gauge_probe_legend = QLabel(
            txt(
                "Green: fill color · White: empty · Red: neither (can't read)",
                "초록: 채움 색 · 흰색: 빈 칸 · 빨강: 둘 다 아님(읽을 수 없음)",
            )
        )
        self.lbl_gauge_probe_legend.setWordWrap(True)
        style.caption(self.lbl_gauge_probe_legend)
        self.lbl_gauge_probe_legend.hide()
        layout.addWidget(self.lbl_gauge_probe_legend)
        hint = QLabel(
            txt(
                "Capture the first cell with Capture… below: its color is the fill color. "
                "Cells are spaced evenly from the first to the last cell and must fill "
                "from the first cell. With an empty color, a cell that is neither color "
                "(gauge hidden or covered) makes the gauge unreadable, so its conditions stay off.",
                "첫 칸은 아래 화면의 캡처…로 지정합니다. 그 색이 채움 색입니다. "
                "칸은 첫 칸부터 마지막 칸까지 같은 간격이며, 첫 칸부터 채워져야 합니다. "
                "빈 칸 색을 정하면 두 색 모두 아닌 칸(게이지가 사라지거나 가려짐)이 있을 때 "
                "읽을 수 없음으로 보고 게이지 조건을 모두 끕니다.",
            )
        )
        hint.setWordWrap(True)
        style.caption(hint)
        layout.addWidget(hint)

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
        self.lbl_timing_error = _error_label()
        box.addWidget(self.lbl_timing_error)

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

        box.addWidget(_section_label(txt("Use and hotkey set", "사용·단축키")))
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

        box.addWidget(_section_label(txt("Group", "그룹")))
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

        box.addWidget(_section_label(txt("Conditions", "조건")))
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
            _set_message(self.lbl_name_error, "")
            _set_message(self.lbl_timing_error, "")
            self.refresh(force_name=True)
        elif selection:
            self.lbl_title.setText(
                txt("{count} selected", "{count}개 선택됨", count=len(selection))
            )
            current = self.combo_bulk_group.currentText()
            self.combo_bulk_group.clear()
            self.combo_bulk_group.addItems(self.model.group_names())
            self.combo_bulk_group.setEditText(current)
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
            self.lbl_title.setText(event.event_name or txt("(unnamed)", "(이름 없음)"))
            for button in (self.radio_signal, self.radio_rule):
                button.setVisible(not is_gauge)
            self.lbl_kind_gauge.setVisible(is_gauge)
            if force_name or not self.entry_name.hasFocus():
                self.entry_name.setText(event.event_name or "")
            self.radio_rule.setChecked(is_rule)
            self.radio_signal.setChecked(not is_rule)
            if event.wait_action:
                index = self.combo_key.findData(WAIT_KEY_ITEM)
            else:
                index = self.combo_key.findText(event.key_to_enter or "")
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
                bool(self.model.profile.runtime_toggle_enabled) and not is_gauge
            )
            self.cond_box.setVisible(not is_gauge)
            self.btn_capture.setText(
                txt("Capture first cell…", "첫 칸 캡처…")
                if is_gauge
                else txt("Capture…", "캡처…")
            )
            self._refresh_conditions()
            self._refresh_gauge_conditions()
            self._refresh_gauge()
            self._refresh_screen()
            self._refresh_advanced()
            self.btn_advanced.setVisible(not is_gauge)
            self.advanced.setVisible(not is_gauge and self.btn_advanced.isChecked())
            issues = event_issues(event)
            self.lbl_issues.setText(
                "\n".join(f"{tokens.STATUS_WARN_ICON} {i}" for i in issues)
            )
            self.lbl_issues.setVisible(bool(issues))
        finally:
            self._syncing = False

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
        table = self.gauge_cond_table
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
        table.setRowCount(0)
        table.setRowCount(len(rows))
        for row, (name, cond, cells) in enumerate(rows):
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
            item = QTableWidgetItem(f"{name} ⚠" if problem else name)
            item.setToolTip(problem or name)
            table.setItem(row, 0, item)
            table.setCellWidget(row, 1, self._gauge_range_widget(name, cond, cells))
            table.setCellWidget(row, 2, self._gauge_drop_combo(name, cond))
            remove = QToolButton()
            remove.setText(tokens.ICON_REMOVE)
            remove.setAutoRaise(True)
            remove.setToolTip(txt("Delete", "삭제"))
            remove.clicked.connect(
                lambda _checked=False, n=name: self._remove_gauge_condition(n)
            )
            table.setCellWidget(row, 3, remove)
        table.resizeRowsToContents()
        header = table.horizontalHeader()
        height = header.sizeHint().height() + 2 * table.frameWidth()
        height += sum(table.rowHeight(r) for r in range(len(rows)))
        table.setFixedHeight(height)
        table.setVisible(bool(rows))
        self.lbl_gauge_cond_hint.setVisible(bool(rows))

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
            txt("Any", "무관"),
            txt("Dropping", "급감"),
            txt("Not dropping", "급감 아님"),
        ):
            combo.addItem(label)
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

    def _on_condition_header_clicked(self, section: int) -> None:
        if section not in (0, 1):
            return
        self.model.cycle_condition_sort("name" if section == 0 else "state")
        self._refresh_conditions()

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

    def commit_name(self) -> bool:
        """입력한 이름을 확정한다. 거부되면 이유를 보이고 False."""
        event = self.current
        if event is None or self._syncing:
            return True
        error = self.model.rename_event(event, self.entry_name.text())
        _set_message(self.lbl_name_error, error)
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
        self.model.set_event_key(self.current, self.combo_key.currentText() or None)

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

    def _set_gauge_condition(self, name: str, condition: GaugeCondition) -> None:
        event = self.current
        if event is None or self._syncing:
            return
        if self.model.set_gauge_condition(event, name, condition):
            _set_message(self.lbl_gauge_cond_error, "")
            return
        _set_message(
            self.lbl_gauge_cond_error,
            txt(
                "Set a cell limit or a drop state, with min ≤ max.",
                "칸 범위나 급감 중 하나를 정하고, 최소 ≤ 최대여야 합니다.",
            ),
        )
        self._refresh_gauge_conditions()

    def _remove_gauge_condition(self, name: str) -> None:
        if self.current is not None:
            _set_message(self.lbl_gauge_cond_error, "")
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
        shown = render_gauge_points(
            result.image,
            points,
            result.states,
            tokens.GAUGE_POINT_COLORS,
            PANEL_WIDTH - 40,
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

    def _commit_timing(self) -> None:
        event = self.current
        if event is None or self._syncing:
            return
        dur_text = self.entry_duration.text().strip()
        rand_text = self.entry_random.text().strip()
        dur = int(dur_text) if dur_text else None
        rand = int(rand_text) if rand_text else None
        if not self.model.set_event_timing(event, dur, rand):
            _set_message(
                self.lbl_timing_error,
                txt(
                    "Press time must be at least 50 ms and random at least 30 ms.",
                    "누름 시간은 50ms, 랜덤은 30ms 이상이어야 합니다.",
                ),
            )
            return
        _set_message(self.lbl_timing_error, "")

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
            _set_message(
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
        _set_message(self.lbl_gauge_pick_error, "")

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
