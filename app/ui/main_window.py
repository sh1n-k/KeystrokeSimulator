"""실행 창: 대상·실행·수정키 세트를 고르고 시작/중지한다.

상태와 동작은 `RunController`가 맡고, 이 창은 `RunHost`로 선택값과 화면
갱신만 제공한다. 작업 공간·빠른 캡처·설정·수정키 창은 각 모듈이 연다.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from loguru import logger
from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.models import UserSettings
from app.domain.display_text import ellipsize_display, run_set_display
from app.platform.input_router import InputRouter
from app.platform.system import PermissionUtils, ProcessCollector
from app.presenters.run_controller import RunController
from app.presenters.run_support import (
    Readiness,
    RunSelection,
    StatusAction,
    match_process_index,
    migrate_legacy_run_profiles,
    process_index_for_pid,
    process_name,
    selected_process_pid,
)
from app.storage.app_state import StateUtils
from app.storage.modkey_sets_storage import (
    DEFAULT_MODKEY_SET_NAME,
    DEFAULT_MODKEY_SETS_PATH,
    copy_modkey_set,
    delete_modkey_set,
    ensure_default_modkey_set,
    list_modkey_set_names,
)
from app.storage.profile_display import QUICK_PROFILE_NAME, build_profile_display_values
from app.storage.profile_storage import list_profile_names, ordered_profile_names
from app.storage.run_sets_storage import (
    CURRENT_RUN_SET_ID,
    DEFAULT_RUN_SETS_PATH,
    is_current_run_set,
    list_run_set_names,
)
from app.ui import tokens
from app.ui import style
from app.ui.dispatcher import QtDispatcher
from app.utils.i18n import txt
from app.utils.sounds import SoundPlayer

TargetKind = str  # "profile" | "run_set"
RunTarget = tuple[TargetKind, str]
VoidCallback = Callable[[], None]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# 연습 화면 창이 대상 목록에 나타날 때까지 다시 보는 간격과 횟수(약 10초).
PRACTICE_STATE_FILE = "practice_state.json"  # 연습 화면 창 위치(app_state.json과 따로)
PRACTICE_SELECT_INTERVAL_MS = 250
PRACTICE_SELECT_TRIES = 40


class _ProcessComboBox(QComboBox):
    """목록을 열 때마다 실행 중인 앱을 다시 읽는다."""

    def __init__(self, on_open: VoidCallback) -> None:
        super().__init__()
        self._on_open = on_open

    def showPopup(self) -> None:
        self._on_open()
        super().showPopup()


class RunWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Keystroke Simulator")
        self.profiles_dir = Path("profiles")
        self.profiles_dir.mkdir(exist_ok=True)
        self.modkey_sets_path = Path(DEFAULT_MODKEY_SETS_PATH)
        self.run_sets_path = Path(DEFAULT_RUN_SETS_PATH)
        self.sound_player = SoundPlayer()
        self.run = RunController(
            self,
            router=InputRouter(QtDispatcher()),
            sound_player=self.sound_player,
            profiles_dir=self.profiles_dir,
            modkey_sets_path=self.modkey_sets_path,
            run_sets_path=self.run_sets_path,
        )
        self._closing = False
        self._status_action: StatusAction | None = None
        self._missing_permissions: list[str] = []
        self._run_set_names: list[str] = []
        # Child windows, opened lazily by their own modules.
        self.workspace: QWidget | None = None
        self.quick_hud: QWidget | None = None
        self.settings_dialog: QWidget | None = None

        self._build()
        self.load_settings()
        self._restore_state()
        self.setup_event_handlers()
        self.update_ui()

    # ── layout ─────────────────────────────────────────────────────────

    def _build(self) -> None:
        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 12, 16, 14)
        root.setSpacing(12)

        header = QHBoxLayout()
        self.lbl_title = QLabel("Keystroke Simulator")
        title_font = self.lbl_title.font()
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() + 2)
        self.lbl_title.setFont(title_font)
        header.addWidget(self.lbl_title)
        header.addStretch(1)
        self.tools_button = QToolButton()
        self.tools_button.setText(tokens.ICON_TOOLS)
        self.tools_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.tools_button.setAutoRaise(True)
        self.tools_button.setStyleSheet(
            "QToolButton { font-size: 18px; padding: 0 4px; }"
            " QToolButton::menu-indicator { image: none; width: 0; }"
        )
        self.tools_menu = QMenu(self)
        self.tools_button.setMenu(self.tools_menu)
        header.addWidget(self.tools_button)
        root.addLayout(header)

        card = QFrame()
        card.setFrameShape(QFrame.Shape.StyledPanel)
        grid = QGridLayout(card)
        grid.setContentsMargins(12, 12, 12, 12)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)

        self.lbl_process = QLabel()
        self.process_combo = _ProcessComboBox(self.refresh_processes)
        self.process_combo.setMinimumContentsLength(24)
        self.process_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.refresh_button = QPushButton()
        self.refresh_button.setIcon(
            self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        )
        self.refresh_button.clicked.connect(self.refresh_processes)
        grid.addWidget(self.lbl_process, 0, 0)
        grid.addWidget(self.process_combo, 0, 1)
        grid.addWidget(self.refresh_button, 0, 2)

        self.lbl_target = QLabel()
        self.target_combo = QComboBox()
        self.target_combo.setMinimumContentsLength(24)
        self.target_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.edit_button = QPushButton()
        self.edit_button.clicked.connect(lambda: self.open_workspace_for(self.target()))
        grid.addWidget(self.lbl_target, 1, 0)
        grid.addWidget(self.target_combo, 1, 1)
        grid.addWidget(self.edit_button, 1, 2)

        self.lbl_modkeys = QLabel()
        self.modkey_combo = QComboBox()
        grid.addWidget(self.lbl_modkeys, 2, 0)
        self.modkey_edit_button = QPushButton()
        self.modkey_edit_button.clicked.connect(self.open_modkeys)
        grid.addWidget(self.modkey_combo, 2, 1)
        grid.addWidget(self.modkey_edit_button, 2, 2)
        self.chk_dry_run = QCheckBox()
        self.chk_dry_run.toggled.connect(self._on_dry_run_toggled)
        grid.addWidget(self.chk_dry_run, 3, 1, 1, 2)
        root.addWidget(card)

        status_row = QHBoxLayout()
        self.lbl_status = QLabel()
        self.lbl_status.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.lbl_status.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.btn_status_fix = QPushButton()
        self.btn_status_fix.clicked.connect(self._on_status_fix)
        status_row.addWidget(self.lbl_status, 1)
        status_row.addWidget(self.btn_status_fix)
        root.addLayout(status_row)
        # 실행 중 게이지 현재 값(예: HP 7/10 (70%)). 게이지가 없거나 멈추면 숨긴다.
        self.lbl_gauges = QLabel()
        self.lbl_gauges.setWordWrap(True)
        style.caption(self.lbl_gauges)
        self.lbl_gauges.hide()
        root.addWidget(self.lbl_gauges)
        # 최근에 누른 입력(최신이 위). 실행한 적이 없으면 숨기고, 멈춰도 남긴다.
        self.btn_recent = QToolButton()
        self.btn_recent.setAutoRaise(True)
        self.btn_recent.setCheckable(True)
        self.btn_recent.setChecked(True)
        self.btn_recent.toggled.connect(self._on_recent_toggled)
        self.btn_recent.hide()
        root.addWidget(self.btn_recent, 0, Qt.AlignmentFlag.AlignLeft)
        self.lbl_recent = QLabel()
        # 긴 '{프로필}/{이름}'이 창 너비를 늘리지 않게 줄바꿈한다.
        self.lbl_recent.setWordWrap(True)
        style.caption(self.lbl_recent)
        self.lbl_recent.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_recent.hide()
        root.addWidget(self.lbl_recent)
        # 최근 사이클의 실행·탈락 사유 진단(기본 접힘). 멈춰도 남긴다.
        self.btn_trace = QToolButton()
        self.btn_trace.setAutoRaise(True)
        self.btn_trace.setCheckable(True)
        self.btn_trace.setChecked(False)
        self.btn_trace.toggled.connect(self._on_trace_toggled)
        self.btn_trace.hide()
        root.addWidget(self.btn_trace, 0, Qt.AlignmentFlag.AlignLeft)
        self.lbl_trace = QLabel()
        self.lbl_trace.setWordWrap(True)
        style.caption(self.lbl_trace)
        self.lbl_trace.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_trace.hide()
        root.addWidget(self.lbl_trace)
        root.addStretch(1)

        dock = QHBoxLayout()
        self.lbl_run_status = QLabel()
        style.caption(self.lbl_run_status)
        self.run_button = QPushButton()
        self.run_button.setDefault(False)
        self.run_button.setAutoDefault(False)
        self.run_button.clicked.connect(self._on_run_clicked)
        dock.addWidget(self.lbl_run_status, 1)
        dock.addWidget(self.run_button)
        root.addLayout(dock)

        self.setCentralWidget(central)

        # 연습 화면 프로세스. 앱이 끝나면 stdin이 닫혀 함께 닫힌다.
        self._practice_process: subprocess.Popen[bytes] | None = None
        self._practice_select_tries = 0
        self._practice_select_from = ""
        self._menubar_tools: QMenu | None = None
        if sys.platform == "darwin":
            # macOS: the same tools live in the system menu bar.
            self._menubar_tools = self.menuBar().addMenu("")

        self.process_combo.currentIndexChanged.connect(self._on_selection_changed)
        self.target_combo.currentIndexChanged.connect(self._on_target_changed)
        self.modkey_combo.currentIndexChanged.connect(self._on_selection_changed)

        self._last_target: RunTarget = ("profile", QUICK_PROFILE_NAME)
        # 실행 세트를 골라도 마지막 프로필은 기억한다(app_state.json의 profile).
        self._last_profile = QUICK_PROFILE_NAME
        self._last_process = ""
        self.refresh_processes()
        self.load_targets()
        self.load_modkey_sets()

    # Tools menu entries: (key, en, ko, command, idle_only).
    def _tools_entries(self) -> list[tuple[str, str, str, VoidCallback, bool]]:
        return [
            ("workspace", "Open workspace…", "작업 공간 열기…", self.open_profile, False),
            ("quick", "Quick events…", "빠른 이벤트…", self.open_quick_events, True),
            ("practice", "Practice screen…", "연습 화면…", self.open_practice_screen, True),
            ("sep", "", "", lambda: None, False),
            ("modkey_copy", "Duplicate modifier keys", "수정키 세트 복사", self.copy_modkey_set, True),
            ("modkey_delete", "Delete modifier keys", "수정키 세트 삭제", self.delete_modkey_set, True),
            ("sep", "", "", lambda: None, False),
            ("settings", "Settings…", "설정…", self.open_settings, True),
            ("clear_logs", "Clear logs", "로그 삭제", self.clear_local_logs, True),
        ]

    def _build_tools_menus(self) -> None:
        menus = [self.tools_menu]
        if self._menubar_tools is not None:
            self._menubar_tools.setTitle(txt("Tools", "도구"))
            menus.append(self._menubar_tools)
        for menu in menus:
            menu.clear()
            for key, en, ko, command, _idle in self._tools_entries():
                if key == "sep":
                    menu.addSeparator()
                    continue
                action = menu.addAction(txt(en, ko))
                action.triggered.connect(command)
                action.setObjectName(key)

    def _sync_tools_menus(self, running: bool) -> None:
        menus = [self.tools_menu]
        if self._menubar_tools is not None:
            menus.append(self._menubar_tools)
        idle_only = {key for key, *_rest, idle in self._tools_entries() if idle}
        for menu in menus:
            for action in menu.actions():
                if action.isSeparator():
                    continue
                action.setEnabled(not (running and action.objectName() in idle_only))

    def refresh_texts(self) -> None:
        self.lbl_process.setText(txt("Target", "대상"))
        self._sync_process_placeholder()
        self.lbl_target.setText(txt("Run", "실행"))
        self.edit_button.setText(txt("Edit…", "편집…"))
        self.lbl_modkeys.setText(txt("Modifier keys", "수정키"))
        self.modkey_edit_button.setText(txt("Edit…", "편집…"))
        self.chk_dry_run.setText(
            txt("Dry-run (do not send keys)", "드라이런 (키 입력 안 함)")
        )
        self.chk_dry_run.setToolTip(
            txt(
                "Evaluate conditions and record triggers without sending key or mouse inputs.",
                "키나 마우스 입력을 보내지 않고 조건 판정과 발동 기록만 수행합니다.",
            )
        )
        self.refresh_button.setToolTip(txt("Refresh", "새로고침"))
        self.tools_button.setToolTip(txt("Tools", "도구"))
        self._build_tools_menus()
        self.load_targets(self.target())
        self.update_ui()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            # Light/dark switch: recolor the status badge and run button.
            QTimer.singleShot(0, self, self.update_ui)
        elif (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and self._waiting_for_process()
        ):
            # 기다리던 대상 앱을 켜고 돌아오면 새로고침 없이 고른다.
            self.refresh_processes()
        super().changeEvent(event)

    # ── selections ─────────────────────────────────────────────────────

    def refresh_processes(self) -> None:
        # 대상이 사라져 선택이 비어도 마지막 대상을 기억해 다시 나타나면 따라간다.
        current = self.process_combo.currentText() or self._last_process
        procs = sorted(ProcessCollector.get(), key=lambda x: x[0].lower())
        items = [f"{n} ({p})" for n, p, _ in procs]
        self.process_combo.blockSignals(True)
        self.process_combo.clear()
        self.process_combo.addItems(items)
        idx = match_process_index(current, items) if current else 0
        self.process_combo.setCurrentIndex(-1 if idx is None else idx)
        self.process_combo.blockSignals(False)
        if current:
            self._last_process = current
        self._sync_process_placeholder()
        self._on_selection_changed()

    def _waiting_for_process(self) -> bool:
        """기억한 대상 앱이 꺼져 있어 선택이 비어 있다."""
        return (
            hasattr(self, "process_combo")
            and not self.run.is_running
            and bool(self._last_process)
            and self.process_combo.currentIndex() < 0
        )

    def _sync_process_placeholder(self) -> None:
        name = process_name(self._last_process)
        self.process_combo.setPlaceholderText(
            txt(f"{name} (not running)", f"{name} (실행 중 아님)") if name else ""
        )

    def load_targets(self, select: RunTarget | None = None) -> None:
        """"실행" 콤보: 프로필, 구분선, 저장된 실행 세트."""
        profile_names, favorites = ordered_profile_names(self.profiles_dir)
        self._run_set_names = list_run_set_names(self.run_sets_path)
        wanted = select or self.target()
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        values = build_profile_display_values(profile_names, favorites)
        for name, value in zip(profile_names, values, strict=True):
            self.target_combo.addItem(ellipsize_display(value), ("profile", name))
        if self._run_set_names:
            self.target_combo.insertSeparator(self.target_combo.count())
            for name in self._run_set_names:
                self.target_combo.addItem(run_set_display(name), ("run_set", name))
        self.target_combo.blockSignals(False)
        if not self.set_target(*wanted) and not self.set_target(
            "profile", self._last_profile
        ):
            self.set_target("profile", QUICK_PROFILE_NAME)

    def target(self) -> RunTarget:
        data = self.target_combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:  # pyright: ignore[reportUnknownArgumentType]
            kind, name = data  # pyright: ignore[reportUnknownVariableType]
            return (str(kind), str(name))  # pyright: ignore[reportUnknownArgumentType]
        return self._last_target

    def set_target(self, kind: TargetKind, name: str) -> bool:
        for index in range(self.target_combo.count()):
            if self.target_combo.itemData(index) == (kind, name):
                self.target_combo.setCurrentIndex(index)
                self._remember_target((kind, name))
                return True
        return False

    def _on_target_changed(self, _index: int) -> None:
        self._remember_target(self.target())
        self._on_selection_changed()

    def _remember_target(self, target: RunTarget) -> None:
        self._last_target = target
        if target[0] == "profile":
            self._last_profile = target[1]

    def load_modkey_sets(self, select_name: str | None = None) -> None:
        ensure_default_modkey_set(self.modkey_sets_path)
        names = list_modkey_set_names(self.modkey_sets_path)
        wanted = select_name or self.modkey_combo.currentText() or DEFAULT_MODKEY_SET_NAME
        self.modkey_combo.blockSignals(True)
        self.modkey_combo.clear()
        self.modkey_combo.addItems(names)
        index = names.index(wanted) if wanted in names else 0
        if names:
            self.modkey_combo.setCurrentIndex(index)
        self.modkey_combo.blockSignals(False)
        self._on_selection_changed()

    def _on_selection_changed(self, *_args: object) -> None:
        if hasattr(self, "run"):
            if not self.run.is_running:
                # macOS 트리거는 대상이 앞에 있을 때만 발동한다(tap 스레드는 UI를 못 읽는다).
                self.run.input.run_pid = selected_process_pid(
                    self.process_combo.currentText()
                )
            QTimer.singleShot(0, self, self.update_ui)

    # ── RunHost ────────────────────────────────────────────────────────

    def selection(self) -> RunSelection:
        kind, name = self.target()
        if kind == "run_set":
            profile, run_set = self._last_profile, name
        else:
            profile, run_set = name, CURRENT_RUN_SET_ID
        return RunSelection(
            process=self.process_combo.currentText(),
            profile=profile,
            run_set=run_set,
            modkey_set=self.modkey_combo.currentText(),
        )

    def on_run_state_changed(self) -> None:
        self.update_ui()

    def on_status_changed(self) -> None:
        self._update_status()

    def on_gauge_values_changed(self) -> None:
        self._update_gauges()

    def _update_gauges(self) -> None:
        if not self.run.is_running:
            text = ""
        else:
            parts = [
                p
                for p in (
                    self.run.gauge_text,
                    self.run.hexparty_text,
                    self.run.glance_strip_text,
                )
                if p
            ]
            text = "\n".join(parts)
        self.lbl_gauges.setText(text)
        self.lbl_gauges.setVisible(bool(text))

    def on_recent_inputs_changed(self) -> None:
        self._update_recent_inputs()
        if not self.run.recent_inputs:
            # 다시 시작해 목록을 비웠으면 늘어났던 창 높이를 되돌린다.
            QTimer.singleShot(0, self, self._fit_height)

    def _update_recent_inputs(self) -> None:
        lines = self.run.recent_input_lines()
        visible = self.run.is_running or bool(lines)
        if not visible and not self.btn_recent.isHidden():
            # 입력 없이 멈춰 섹션이 사라지면 늘어났던 창 높이를 되돌린다.
            QTimer.singleShot(0, self, self._fit_height)
        open_ = self.btn_recent.isChecked()
        mark = tokens.ICON_EXPANDED if open_ else tokens.ICON_COLLAPSED
        self.btn_recent.setText(f"{mark} {txt('Recent inputs', '최근 입력')}")
        self.btn_recent.setVisible(visible)
        self.lbl_recent.setText(
            "\n".join(lines) if lines else txt("None yet", "아직 없음")
        )
        self.lbl_recent.setVisible(visible and open_)

    def _on_recent_toggled(self, checked: bool) -> None:
        StateUtils.save_main_app_state(recent_inputs_open=checked)
        self._update_recent_inputs()
        if not checked:
            QTimer.singleShot(0, self, self._fit_height)

    def on_cycle_trace_changed(self) -> None:
        self._update_cycle_trace()
        if not self.run.cycle_traces:
            QTimer.singleShot(0, self, self._fit_height)

    def _update_cycle_trace(self) -> None:
        lines = self.run.cycle_trace_lines()
        visible = self.run.is_running or bool(lines)
        if not visible and not self.btn_trace.isHidden():
            QTimer.singleShot(0, self, self._fit_height)
        open_ = self.btn_trace.isChecked()
        mark = tokens.ICON_EXPANDED if open_ else tokens.ICON_COLLAPSED
        self.btn_trace.setText(f"{mark} {txt('Diagnostics', '진단')}")
        self.btn_trace.setVisible(visible)
        self.lbl_trace.setText(
            "\n".join(lines) if lines else txt("None yet", "아직 없음")
        )
        self.lbl_trace.setVisible(visible and open_)

    def _on_trace_toggled(self, checked: bool) -> None:
        StateUtils.save_main_app_state(diagnostics_open=checked)
        self._update_cycle_trace()
        if not checked:
            QTimer.singleShot(0, self, self._fit_height)

    def _on_dry_run_toggled(self, checked: bool) -> None:
        self.run.set_dry_run(checked)

    def _fit_height(self) -> None:
        if self._closing:
            return
        # 숨긴 줄만큼 최소 높이가 줄도록 안쪽부터 레이아웃을 먼저 다시 잰다.
        central = self.centralWidget()
        for layout in (central.layout() if central else None, self.layout()):
            if layout is not None:
                layout.activate()
        height = self.sizeHint().height()
        if height < self.height():
            self.resize(self.width(), height)

    def before_start(self) -> None:
        hud = self.quick_hud
        is_open = getattr(hud, "is_open", None)
        if hud is not None and callable(is_open) and is_open():
            hud.close()
        save_before_run = getattr(self.workspace, "save_before_run", None)
        if callable(save_before_run):
            save_before_run()

    def defer(self, action: Callable[[], None]) -> None:
        QTimer.singleShot(0, self, action)

    def window_position(self) -> str | None:
        pos = self.pos()
        return f"{pos.x()}/{pos.y()}"

    def is_alive(self) -> bool:
        return not self._closing

    # ── settings / listeners ───────────────────────────────────────────

    def load_settings(self) -> None:
        self.run.load_settings()
        self.refresh_texts()
        # Language may have changed: open child windows re-translate too.
        for child in (self.workspace, self.quick_hud):
            retranslate = getattr(child, "retranslate", None)
            if callable(retranslate):
                retranslate()

    def setup_event_handlers(self) -> None:
        self.run.input.setup_event_handlers()

    def unbind_events(self) -> None:
        self.run.input.unbind_events()

    @property
    def settings(self) -> UserSettings:
        return self.run.settings

    def _restore_state(self) -> None:
        state = StateUtils.load_main_app_state() or {}
        proc = state.get("process")
        if isinstance(proc, str) and proc:
            items = [
                self.process_combo.itemText(i) for i in range(self.process_combo.count())
            ]
            index = match_process_index(proc, items)
            if index is not None:
                self.process_combo.setCurrentIndex(index)
            else:
                # 저장된 앱이 꺼져 있으면 엉뚱한 앱을 고르지 않고 기다린다.
                self._last_process = proc
                self.process_combo.setCurrentIndex(-1)
                self._sync_process_placeholder()
        prof = state.get("profile")
        if isinstance(prof, str) and prof:
            self.set_target("profile", prof)
        run_set = state.get("run_set")
        if isinstance(run_set, str) and run_set.strip():
            if not is_current_run_set(run_set):
                self.set_target("run_set", run_set.strip())
        else:
            migrated = migrate_legacy_run_profiles(
                state, list(self._run_set_names), self.run_sets_path
            )
            if migrated:
                self.load_targets(("run_set", migrated))
        modkey_set = state.get("modkey_set")
        if isinstance(modkey_set, str) and modkey_set:
            self.load_modkey_sets(modkey_set)
        recent_open = state.get("recent_inputs_open")
        if isinstance(recent_open, bool):
            self.btn_recent.blockSignals(True)
            self.btn_recent.setChecked(recent_open)
            self.btn_recent.blockSignals(False)
        diagnostics_open = state.get("diagnostics_open")
        if isinstance(diagnostics_open, bool):
            self.btn_trace.blockSignals(True)
            self.btn_trace.setChecked(diagnostics_open)
            self.btn_trace.blockSignals(False)
        pos = StateUtils.parse_slash_int_pair(state.get("main_pos"))
        # 저장된 위치가 없거나 지금 화면 밖이면(모니터 분리 등) 가운데에 둔다.
        if pos is not None and any(
            screen.availableGeometry().contains(QPoint(pos[0] + 40, pos[1] + 10))
            for screen in QGuiApplication.screens()
        ):
            self.move(pos[0], pos[1])
        else:
            self.adjustSize()
            primary = style.primary_screen()
            if primary is not None:
                frame = self.frameGeometry()
                frame.moveCenter(primary.availableGeometry().center())
                self.move(frame.topLeft())

    # ── status / run button ────────────────────────────────────────────

    def update_ui(self) -> None:
        running = self.run.is_running
        readiness = self.run.readiness()
        for widget in (
            self.process_combo,
            self.refresh_button,
            self.target_combo,
            self.modkey_combo,
            self.chk_dry_run,
        ):
            widget.setEnabled(not running)
        # 작업 공간은 실행 중에도 연다. 편집은 다음 시작부터 반영된다.
        self.edit_button.setEnabled(True)
        # 수정키는 시작 시점에 읽으므로 실행 중에는 편집을 막는다.
        self.modkey_edit_button.setEnabled(not running)
        self._sync_tools_menus(running)

        can_press = bool(running or readiness["can_start"])
        label = (
            f"{tokens.ICON_STOP} {txt('Stop', '중지')}"
            if running
            else f"{tokens.ICON_START} {txt('Start', '시작')}"
        )
        if hotkey := self.run.hotkey_short():
            label = f"{label}  {hotkey}"
        self.run_button.setText(label)
        self.run_button.setEnabled(can_press)
        self.run_button.setStyleSheet(
            style.run_button_qss(
                "stop" if running else ("start" if can_press else "disabled")
            )
        )
        set_running = getattr(self.workspace, "set_running", None)
        if callable(set_running):
            set_running(running)
        # readiness()는 프로필 합성과 macOS 권한 조회를 하므로 한 번만 부른다.
        self._update_status(readiness)

    def _update_status(self, snapshot: Readiness | None = None) -> None:
        """상태는 한 줄. 막혔을 때만 해결 버튼 하나를 보인다."""
        if snapshot is None:
            snapshot = self.run.readiness()
        running = self.run.is_running
        tone: style.StatusTone = "running" if running else snapshot["tone"]
        summary = snapshot.get("summary") or snapshot["title"]
        self.lbl_status.setText(
            f"{style.STATUS_ICONS[tone]}  {snapshot['badge_text']} · {summary}"
        )
        self.lbl_status.setStyleSheet(style.badge_qss(tone))
        hint = self.run.hotkey_hint_text()
        detail = self.run.status_detail_with_selection(snapshot["detail"])
        self.lbl_status.setToolTip(f"{detail}\n{hint}" if hint else detail)
        action = None if running else snapshot.get("action")
        self._status_action = action
        if action:
            self.btn_status_fix.setText(self._status_action_label(action))
            self.btn_status_fix.show()
        else:
            self.btn_status_fix.hide()
        self._missing_permissions = list(snapshot.get("missing_permissions", []))
        self.lbl_run_status.setText(self.run.run_dock_text(running))
        self._update_gauges()
        self._update_recent_inputs()
        self._update_cycle_trace()

    @staticmethod
    def _status_action_label(action: StatusAction) -> str:
        return {
            "permissions": txt("Open settings", "권한 설정 열기"),
            "process": txt("Refresh", "새로고침"),
        }.get(action, txt("Open workspace", "작업 공간에서 보기"))

    def _on_status_fix(self) -> None:
        action = self._status_action
        if action == "permissions":
            if self._missing_permissions:
                self._open_macos_permission_setting(self._missing_permissions[0])
        elif action == "process":
            self.refresh_processes()
        elif action == "workspace":
            self.open_profile()

    def _open_macos_permission_setting(self, permission: str) -> None:
        if PermissionUtils.open_macos_permission_settings(permission):
            return
        QMessageBox.information(
            self,
            txt("Open Settings", "설정 열기"),
            txt(
                "Open macOS System Settings and grant this executable the required permission.",
                "macOS 시스템 설정을 열어 이 실행 파일에 필요한 권한을 허용하세요.",
            ),
        )

    def _on_run_clicked(self) -> None:
        self.toggle_start_stop()

    def toggle_start_stop(self) -> None:
        self.run.toggle_start_stop()

    # ── tools ──────────────────────────────────────────────────────────

    def open_profile(self) -> None:
        """작업 공간을 연다. 모달이 아니며 실행 중에도 편집할 수 있다."""
        self.open_workspace_for(self.target())

    def open_workspace_for(self, target: RunTarget) -> None:
        """"편집…": 실행 콤보에서 고른 프로필이나 실행 세트로 연다(M-06)."""
        from app.ui.workspace import open_workspace

        kind, name = target
        open_workspace(self, kind=kind, name=name)

    def open_quick_events(self) -> None:
        if self.run.is_running:
            return
        from app.ui.capture_hud import open_quick_capture

        open_quick_capture(self)

    def open_settings(self) -> None:
        from app.ui.settings_dialog import open_settings

        open_settings(self)

    def open_modkeys(self) -> None:
        if self.run.is_running:
            return
        set_name = self.modkey_combo.currentText()
        if not set_name:
            return
        from app.ui.modkeys_dialog import edit_modkey_set

        edit_modkey_set(self, set_name, self.modkey_sets_path)
        self._update_status()

    def reload_targets(self, new_name: str | None = None) -> None:
        """작업 공간에서 프로필·실행 세트가 바뀌면 실행 콤보를 다시 읽는다.
        고른 프로필이 사라졌을 때만(이름 변경) 새 이름으로 옮긴다."""
        kind, name = self.target()
        if kind == "profile" and new_name and name not in list_profile_names(self.profiles_dir):
            name = new_name
        if kind == "run_set" and name not in list_run_set_names(self.run_sets_path):
            kind, name = "profile", self._last_profile
        self.load_targets((kind, name))
        self.update_ui()

    def follow_renamed_run_set(self, old: str, new: str) -> None:
        """고른 실행 세트의 이름이 바뀌면 새 이름을 계속 고른다."""
        if self.target() == ("run_set", old):
            self.load_targets(("run_set", new))

    def follow_workspace_item(self, kind: TargetKind, name: str) -> None:
        """작업 공간에서 연 프로필·실행 세트를 실행 대상으로 고른다.
        실행 중에는 돌고 있는 대상을 그대로 보인다(중지하면 작업 공간이 다시 알린다)."""
        if self.run.is_running or self.target() == (kind, name):
            return
        if not self.set_target(kind, name):
            self.load_targets((kind, name))

    def copy_modkey_set(self) -> None:
        curr = self.modkey_combo.currentText()
        if not curr:
            return
        dst_name = f"{curr} - Copied"
        if dst_name in list_modkey_set_names(self.modkey_sets_path):
            QMessageBox.warning(
                self,
                txt("Warning", "경고"),
                txt(
                    "Modifier key set '{name}' already exists.",
                    "수정키 세트 '{name}'이(가) 이미 존재합니다.",
                    name=dst_name,
                ),
            )
            return
        try:
            copy_modkey_set(curr, dst_name, self.modkey_sets_path)
            self.load_modkey_sets(dst_name)
            QMessageBox.information(
                self,
                txt("Modifier Key Set Copied", "수정키 세트 복사 완료"),
                txt(
                    "Copied '{src}' to '{dst}' and selected it.",
                    "'{src}' 세트를 '{dst}'(으)로 복사하고 선택했습니다.",
                    src=curr,
                    dst=dst_name,
                ),
            )
        except Exception as e:
            QMessageBox.critical(
                self,
                txt("Error", "오류"),
                txt("Copy failed: {error}", "복사 실패: {error}", error=e),
            )
        self._update_status()

    def delete_modkey_set(self) -> None:
        curr = self.modkey_combo.currentText()
        if not curr:
            return
        if self.modkey_combo.count() <= 1:
            QMessageBox.information(
                self,
                txt("Info", "안내"),
                txt(
                    "The last modifier key set cannot be deleted.",
                    "마지막 수정키 세트는 삭제할 수 없습니다.",
                ),
            )
            return
        answer = QMessageBox.question(
            self,
            txt("Warning", "경고"),
            txt(
                "Delete modifier key set '{name}'?",
                "수정키 세트 '{name}'을(를) 삭제하시겠습니까?",
                name=curr,
            ),
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Ok:
            return
        try:
            next_name = delete_modkey_set(curr, self.modkey_sets_path)
            self.load_modkey_sets(next_name)
            QMessageBox.information(
                self,
                txt("Modifier Key Set Deleted", "수정키 세트 삭제 완료"),
                txt("Deleted '{name}'.", "'{name}' 세트를 삭제했습니다.", name=curr),
            )
        except Exception as e:
            QMessageBox.critical(
                self,
                txt("Error", "오류"),
                txt("Delete failed: {error}", "삭제 실패: {error}", error=e),
            )
        self._update_status()

    def clear_local_logs(self) -> None:
        answer = QMessageBox.question(
            self,
            txt("Confirm", "확인"),
            txt("Delete old log files?", "오래된 로그 파일을 삭제하시겠습니까?"),
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Ok:
            return
        deleted_size, count = 0, 0
        log_dir = Path("logs")
        if log_dir.exists():
            for p in log_dir.glob("*"):
                if p.name != "keysym.log" and p.is_file():
                    try:
                        deleted_size += p.stat().st_size
                        p.unlink()
                        count += 1
                    except Exception as e:
                        logger.warning(f"Del failed {p}: {e}")
        if count:
            logger.info(
                "Cleared {count} old log files ({size:.2f} MB)",
                count=count,
                size=deleted_size / 1048576,
            )
        else:
            logger.info("No old log files to clear")
        self.lbl_run_status.setText(
            txt(
                "Cleared {count} old log file(s).",
                "오래된 로그 {count}개 삭제했습니다.",
                count=count,
            )
            if count
            else txt("No old logs to clear.", "정리할 오래된 로그가 없습니다.")
        )

    def open_practice_screen(self) -> None:
        """연습 화면을 별도 프로세스로 띄우고 실행 대상으로 고른다."""
        proc = self._practice_process
        if proc is not None and proc.poll() is None:
            self.lbl_run_status.setText(
                txt("The practice screen is already open.", "연습 화면이 이미 열려 있습니다.")
            )
            return
        if proc is not None and proc.stdin is not None:
            proc.stdin.close()  # 닫힌 이전 연습 화면의 파이프
        try:
            self._practice_process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "app.ui.practice_screen",
                    "--lang",
                    self.run.settings.language,
                    "--state",
                    PRACTICE_STATE_FILE,
                ],
                cwd=PROJECT_ROOT,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
            )
        except OSError as exc:
            logger.warning(f"Practice screen launch failed: {exc}")
            self.lbl_run_status.setText(
                txt(
                    "Could not open the practice screen: {error}",
                    "연습 화면을 열 수 없습니다: {error}",
                    error=exc,
                )
            )
            return
        self._practice_select_tries = 0
        self._practice_select_from = self.process_combo.currentText()
        QTimer.singleShot(PRACTICE_SELECT_INTERVAL_MS, self, self._select_practice_target)

    def _select_practice_target(self) -> None:
        """연습 화면 창이 대상 목록에 나타나면 고른다. 창이 뜰 때까지 잠시 다시 본다."""
        if self._closing:
            return
        proc = self._practice_process
        if proc is None or self.run.is_running:
            return
        if proc.poll() is not None:
            self.lbl_run_status.setText(
                txt(
                    "The practice screen closed right away. See the log.",
                    "연습 화면이 바로 닫혔습니다. 로그를 확인하세요.",
                )
            )
            return
        if self.process_combo.currentText() != self._practice_select_from:
            return  # 그사이 사용자가 다른 대상을 골랐다
        self.refresh_processes()
        items = [self.process_combo.itemText(i) for i in range(self.process_combo.count())]
        index = process_index_for_pid(items, proc.pid)
        if index is not None:
            self.process_combo.setCurrentIndex(index)
            self._last_process = items[index]
            self._sync_process_placeholder()
            return
        self._practice_select_tries += 1
        if self._practice_select_tries < PRACTICE_SELECT_TRIES:
            QTimer.singleShot(PRACTICE_SELECT_INTERVAL_MS, self, self._select_practice_target)

    # ── shutdown ───────────────────────────────────────────────────────

    def quit_from_signal(self) -> None:
        """SIGINT/SIGTERM: 작업 공간 저장이 실패해도 앱을 닫는다."""
        close_for_quit = getattr(self.workspace, "close_for_quit", None)
        if callable(close_for_quit):
            close_for_quit()
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._closing:
            # 작업 공간이 저장에 실패하면(오류를 보인다) 앱도 닫지 않는다.
            self._closing = True
            workspace = self.workspace
            if workspace is not None and not workspace.close():
                self._closing = False
                event.ignore()
                return
            logger.info("Shutting down...")
            for child in (self.quick_hud, self.workspace, self.settings_dialog):
                if child is not None:
                    child.close()
            practice = self._practice_process
            if practice is not None and practice.stdin is not None:
                try:
                    practice.stdin.close()  # 연습 화면도 닫는다
                except OSError:
                    pass
            self.run.shutdown()
            close = getattr(self.sound_player, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        event.accept()
