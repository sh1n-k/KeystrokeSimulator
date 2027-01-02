"""작업 공간 상세 패널의 HexParty 섹션(소스 설정, 폴딩 조건/동적 대상 선택)."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.domain.hexparty import (
    HEXPARTY_DEFAULT_TARGET_DELAY_MS,
    HEXPARTY_MAX_TANK_WEIGHT_PCT,
    HEXPARTY_UNITS,
    HexPartyAction,
    HexPartyCondition,
    hexparty_condition_text,
    hexparty_unit_summary,
    unit_label,
)
from app.domain.key_codes import KeyCodes
from app.domain.models import EventModel
from app.engine.hexparty_probe import HexPartyProbeResult
from app.presenters.workspace_model import WorkspaceModel
from app.ui import style, tokens
from app.ui.workspace_detail_base import section_label
from app.utils.i18n import txt


class HexPartySectionWidget(QWidget):
    hexparty_probe_done = Signal(object, object)

    def __init__(
        self,
        model: WorkspaceModel,
        *,
        running_getter: Callable[[], bool],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.model = model
        self.running_getter = running_getter
        self.current: EventModel | None = None
        self._syncing = False
        self._hp_fold_event: EventModel | None = None
        self._hp_probe_event: EventModel | None = None
        self._hp_probe_pending = False
        self._hp_hidden_window: QWidget | None = None
        self.hexparty_probe_done.connect(self._show_hexparty_probe)

        self.hexparty_fold_box = QWidget(parent)
        self._build_hexparty_fold(self.hexparty_fold_box)

        self.hexparty_box = QWidget(parent)
        self._build_hexparty_source(self.hexparty_box)

    def _build_hexparty_source(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        box.addWidget(section_label("HexParty", parent))

        self.lbl_hp_bounds = QLabel(parent)
        style.caption(self.lbl_hp_bounds)
        box.addWidget(self.lbl_hp_bounds)

        btn_row = QHBoxLayout()
        self.btn_hp_locate = QPushButton(txt("Auto-locate", "자동 찾기"), parent)
        self.btn_hp_locate.setAutoDefault(False)
        self.btn_hp_locate.clicked.connect(self._on_hp_locate)
        self.btn_hp_probe = QPushButton(txt("Verify now", "위치 확인"), parent)
        self.btn_hp_probe.setAutoDefault(False)
        self.btn_hp_probe.clicked.connect(self._on_hp_probe)
        btn_row.addWidget(self.btn_hp_locate)
        btn_row.addWidget(self.btn_hp_probe)
        btn_row.addStretch(1)
        box.addLayout(btn_row)

        self.lbl_hp_probe = QLabel(parent)
        self.lbl_hp_probe.setWordWrap(True)
        style.caption(self.lbl_hp_probe)
        self.lbl_hp_probe.hide()
        box.addWidget(self.lbl_hp_probe)

        box.addWidget(
            section_label(
                txt("Shared target keys (target → skill mode)", "공용 타겟 키 (타겟→스킬 방식)"),
                parent,
            )
        )
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.hp_target_combos: dict[str, QComboBox] = {}
        key_names = KeyCodes.get_key_name_list()
        for unit in HEXPARTY_UNITS:
            combo = QComboBox(parent)
            combo.addItem("")
            combo.addItems(key_names)
            combo.setMaxVisibleItems(18)
            combo.activated.connect(
                lambda _i=0, u=unit, c=combo: self._on_hp_target_key_changed(u, c)
            )
            self.hp_target_combos[unit] = combo
            form.addRow(unit_label(unit), combo)

        self.spin_hp_delay = QSpinBox(parent)
        self.spin_hp_delay.setKeyboardTracking(False)
        self.spin_hp_delay.setRange(0, 1000)
        self.spin_hp_delay.setSingleStep(10)
        self.spin_hp_delay.setSuffix(" ms")
        self.spin_hp_delay.valueChanged.connect(self._on_hp_delay_changed)
        form.addRow(txt("Target → skill delay", "타겟→스킬 지연"), self.spin_hp_delay)
        box.addLayout(form)

    def _build_hexparty_fold(self, parent: QWidget) -> None:
        outer = QVBoxLayout(parent)
        outer.setContentsMargins(0, tokens.SPACE_2, 0, 0)
        outer.setSpacing(tokens.SPACE_1)

        self.btn_hp_fold = QToolButton(parent)
        self.btn_hp_fold.setCheckable(True)
        self.btn_hp_fold.setAutoRaise(True)
        self.btn_hp_fold.toggled.connect(self._on_hp_fold_toggled)
        outer.addWidget(self.btn_hp_fold, 0, Qt.AlignmentFlag.AlignLeft)

        self.hp_fold_body = QWidget(parent)
        body = QVBoxLayout(self.hp_fold_body)
        body.setContentsMargins(tokens.SPACE_2, 0, 0, 0)
        body.setSpacing(tokens.SPACE_1)

        self.hp_cond_section = QWidget(self.hp_fold_body)
        self._build_hexparty_conditions(self.hp_cond_section)
        body.addWidget(self.hp_cond_section)

        self.hp_action_section = QWidget(self.hp_fold_body)
        self._build_hexparty_action(self.hp_action_section)
        body.addWidget(self.hp_action_section)

        self.hp_fold_body.hide()
        outer.addWidget(self.hp_fold_body)

    def _build_hexparty_conditions(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        box.addWidget(section_label(txt("Conditions", "조건"), parent))

        self.hp_cond_list_box = QVBoxLayout()
        self.hp_cond_list_box.setContentsMargins(0, 0, 0, 0)
        self.hp_cond_list_box.setSpacing(2)
        box.addLayout(self.hp_cond_list_box)

        add_row1 = QHBoxLayout()
        self.combo_hp_cond_source = QComboBox(parent)
        self.combo_hp_cond_target = QComboBox(parent)
        for val, label in (
            ("player", unit_label("player")),
            ("party1", "P1"),
            ("party2", "P2"),
            ("party3", "P3"),
            ("party4", "P4"),
            ("tank", unit_label("tank")),
            ("party_count", txt("Party ≥N", "파티 N명+")),
        ):
            self.combo_hp_cond_target.addItem(label, val)
        self.combo_hp_cond_target.currentIndexChanged.connect(self._sync_hp_cond_inputs)
        self.spin_hp_cond_count = QSpinBox(parent)
        self.spin_hp_cond_count.setKeyboardTracking(False)
        self.spin_hp_cond_count.setRange(1, 5)
        self.spin_hp_cond_count.setValue(3)
        self.spin_hp_cond_count.setPrefix("≥")
        self.combo_hp_cond_metric = QComboBox(parent)
        self.combo_hp_cond_metric.addItem("HP", "health")
        self.combo_hp_cond_metric.addItem("MP", "power")
        add_row1.addWidget(self.combo_hp_cond_source)
        add_row1.addWidget(self.combo_hp_cond_target)
        add_row1.addWidget(self.spin_hp_cond_count)
        add_row1.addWidget(self.combo_hp_cond_metric)
        add_row1.addStretch(1)
        box.addLayout(add_row1)

        add_row2 = QHBoxLayout()
        self.spin_hp_cond_min = QSpinBox(parent)
        self.spin_hp_cond_min.setKeyboardTracking(False)
        self.spin_hp_cond_min.setRange(-1, 100)
        self.spin_hp_cond_min.setSingleStep(5)
        self.spin_hp_cond_min.setSpecialValueText(txt("min", "최소"))
        self.spin_hp_cond_min.setValue(-1)
        self.spin_hp_cond_max = QSpinBox(parent)
        self.spin_hp_cond_max.setKeyboardTracking(False)
        self.spin_hp_cond_max.setRange(-1, 100)
        self.spin_hp_cond_max.setSingleStep(5)
        self.spin_hp_cond_max.setSpecialValueText(txt("max", "최대"))
        self.spin_hp_cond_max.setValue(75)
        self.combo_hp_cond_delta = QComboBox(parent)
        self.combo_hp_cond_delta.addItem(txt("No delta", "변화 없음"), "")
        self.combo_hp_cond_delta.addItem(txt("Drop", "급감"), "drop")
        self.combo_hp_cond_delta.addItem(txt("Rise", "급증"), "rise")
        self.combo_hp_cond_delta.currentIndexChanged.connect(self._sync_hp_cond_inputs)
        self.spin_hp_cond_delta_pct = QSpinBox(parent)
        self.spin_hp_cond_delta_pct.setKeyboardTracking(False)
        self.spin_hp_cond_delta_pct.setRange(5, 100)
        self.spin_hp_cond_delta_pct.setSingleStep(5)
        self.spin_hp_cond_delta_pct.setValue(20)
        self.spin_hp_cond_delta_pct.setSuffix("%")
        self.btn_add_hp_cond = QPushButton(txt("＋ Add", "＋ 추가"), parent)
        self.btn_add_hp_cond.setAutoDefault(False)
        self.btn_add_hp_cond.clicked.connect(self._on_add_hp_cond)
        add_row2.addWidget(self.spin_hp_cond_min)
        add_row2.addWidget(self.spin_hp_cond_max)
        add_row2.addWidget(self.combo_hp_cond_delta)
        add_row2.addWidget(self.spin_hp_cond_delta_pct)
        add_row2.addWidget(self.btn_add_hp_cond)
        add_row2.addStretch(1)
        box.addLayout(add_row2)

    def _build_hexparty_action(self, parent: QWidget) -> None:
        box = QVBoxLayout(parent)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(tokens.SPACE_1)
        box.addWidget(section_label(txt("Dynamic target", "동적 대상 선택"), parent))

        self.chk_hp_action = QCheckBox(
            txt("Pick party member dynamically", "파티원 중 조건에 맞는 대상 자동 선택"),
            parent,
        )
        self.chk_hp_action.toggled.connect(self._on_hp_action_changed)
        box.addWidget(self.chk_hp_action)

        self.hp_action_body = QWidget(parent)
        form = QFormLayout(self.hp_action_body)
        form.setContentsMargins(0, 0, 0, 0)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.lbl_hp_act_source = QLabel(txt("Source", "소스"), self.hp_action_body)
        self.combo_hp_act_source = QComboBox(self.hp_action_body)
        self.combo_hp_act_source.activated.connect(self._on_hp_action_changed)
        form.addRow(self.lbl_hp_act_source, self.combo_hp_act_source)

        self.combo_hp_act_scope = QComboBox(self.hp_action_body)
        self.combo_hp_act_scope.addItem(txt("All members", "전체"), "all")
        self.combo_hp_act_scope.addItem(txt("Tank only", "탱커만"), "tank")
        self.combo_hp_act_scope.addItem(txt("Allies (not self)", "본인 제외"), "non_self")
        self.combo_hp_act_scope.activated.connect(self._on_hp_action_changed)
        form.addRow(txt("Scope", "대상 범위"), self.combo_hp_act_scope)

        range_row = QHBoxLayout()
        self.spin_hp_act_min = QSpinBox(self.hp_action_body)
        self.spin_hp_act_min.setKeyboardTracking(False)
        self.spin_hp_act_min.setRange(-1, 100)
        self.spin_hp_act_min.setSingleStep(5)
        self.spin_hp_act_min.setSpecialValueText(txt("min", "최소"))
        self.spin_hp_act_min.setValue(-1)
        self.spin_hp_act_min.valueChanged.connect(self._on_hp_action_changed)
        self.spin_hp_act_max = QSpinBox(self.hp_action_body)
        self.spin_hp_act_max.setKeyboardTracking(False)
        self.spin_hp_act_max.setRange(-1, 100)
        self.spin_hp_act_max.setSingleStep(5)
        self.spin_hp_act_max.setSpecialValueText(txt("max", "최대"))
        self.spin_hp_act_max.setValue(80)
        self.spin_hp_act_max.valueChanged.connect(self._on_hp_action_changed)
        range_row.addWidget(self.spin_hp_act_min)
        range_row.addWidget(self.spin_hp_act_max)
        form.addRow(txt("HP % range", "HP % 범위"), range_row)

        delta_row = QHBoxLayout()
        self.combo_hp_act_delta = QComboBox(self.hp_action_body)
        self.combo_hp_act_delta.addItem(txt("None", "없음"), "")
        self.combo_hp_act_delta.addItem(txt("Drop", "급감"), "drop")
        self.combo_hp_act_delta.addItem(txt("Rise", "급증"), "rise")
        self.combo_hp_act_delta.activated.connect(self._on_hp_action_changed)
        self.spin_hp_act_delta_pct = QSpinBox(self.hp_action_body)
        self.spin_hp_act_delta_pct.setKeyboardTracking(False)
        self.spin_hp_act_delta_pct.setRange(5, 100)
        self.spin_hp_act_delta_pct.setSingleStep(5)
        self.spin_hp_act_delta_pct.setValue(20)
        self.spin_hp_act_delta_pct.setSuffix("%")
        self.spin_hp_act_delta_pct.valueChanged.connect(self._on_hp_action_changed)
        self.spin_hp_act_window = QSpinBox(self.hp_action_body)
        self.spin_hp_act_window.setKeyboardTracking(False)
        self.spin_hp_act_window.setRange(100, 10000)
        self.spin_hp_act_window.setSingleStep(100)
        self.spin_hp_act_window.setValue(1000)
        self.spin_hp_act_window.setSuffix(" ms")
        self.spin_hp_act_window.valueChanged.connect(self._on_hp_action_changed)
        delta_row.addWidget(self.combo_hp_act_delta)
        delta_row.addWidget(self.spin_hp_act_delta_pct)
        delta_row.addWidget(self.spin_hp_act_window)
        form.addRow(txt("Delta", "변화 폭"), delta_row)

        self.combo_hp_act_select = QComboBox(self.hp_action_body)
        self.combo_hp_act_select.addItem(txt("Lowest HP %", "가장 낮은 HP %"), "lowest_pct")
        self.combo_hp_act_select.addItem(txt("Largest drop", "가장 큰 급감"), "largest_drop")
        self.combo_hp_act_select.activated.connect(self._on_hp_action_changed)
        form.addRow(txt("Priority", "선택 기준"), self.combo_hp_act_select)

        self.spin_hp_act_tank_weight = QSpinBox(self.hp_action_body)
        self.spin_hp_act_tank_weight.setKeyboardTracking(False)
        self.spin_hp_act_tank_weight.setRange(0, HEXPARTY_MAX_TANK_WEIGHT_PCT)
        self.spin_hp_act_tank_weight.setSingleStep(5)
        self.spin_hp_act_tank_weight.setSuffix("%")
        self.spin_hp_act_tank_weight.valueChanged.connect(self._on_hp_action_changed)
        form.addRow(txt("Tank weight", "탱커 가중치"), self.spin_hp_act_tank_weight)

        self.spin_hp_act_unit_cd = QSpinBox(self.hp_action_body)
        self.spin_hp_act_unit_cd.setKeyboardTracking(False)
        self.spin_hp_act_unit_cd.setRange(0, 60000)
        self.spin_hp_act_unit_cd.setSingleStep(500)
        self.spin_hp_act_unit_cd.setSpecialValueText(txt("None", "없음"))
        self.spin_hp_act_unit_cd.setSuffix(" ms")
        self.spin_hp_act_unit_cd.setToolTip(
            txt(
                "Minimum time before casting again on the same party member (other members can still be healed immediately).",
                "같은 파티원에게 다시 시전하기까지 기다리는 시간입니다(다른 파티원은 바로 시전 가능).",
            )
        )
        self.spin_hp_act_unit_cd.valueChanged.connect(self._on_hp_action_changed)
        form.addRow(txt("Per-unit cooldown", "대상별 쿨다운"), self.spin_hp_act_unit_cd)

        self.combo_hp_act_binding = QComboBox(self.hp_action_body)
        self.combo_hp_act_binding.addItem(
            txt("Per-unit macro key (1 key)", "유닛별 1키 매크로"), "unit_keys"
        )
        self.combo_hp_act_binding.addItem(
            txt("Target key → skill key (2 keys)", "타겟 키 → 스킬 키"),
            "target_then_skill",
        )
        self.combo_hp_act_binding.activated.connect(self._on_hp_action_changed)
        form.addRow(txt("Key mode", "키 방식"), self.combo_hp_act_binding)

        self.hp_unit_keys_widget = QWidget(self.hp_action_body)
        uk_form = QFormLayout(self.hp_unit_keys_widget)
        uk_form.setContentsMargins(0, 0, 0, 0)
        self.hp_action_unit_combos: dict[str, QComboBox] = {}
        key_names = KeyCodes.get_key_name_list()
        for unit in HEXPARTY_UNITS:
            combo = QComboBox(self.hp_unit_keys_widget)
            combo.addItem("")
            combo.addItems(key_names)
            combo.setMaxVisibleItems(18)
            combo.activated.connect(self._on_hp_action_changed)
            self.hp_action_unit_combos[unit] = combo
            uk_form.addRow(unit_label(unit), combo)
        form.addRow(self.hp_unit_keys_widget)
        box.addWidget(self.hp_action_body)

    # ── public interface ───────────────────────────────────────────────

    def refresh(self, event: EventModel | None) -> None:
        self.current = event
        if event is None:
            self.hexparty_box.hide()
            self.hexparty_fold_box.hide()
            return
        self._syncing = True
        try:
            self._refresh_hexparty(event)
        finally:
            self._syncing = False

    # ── refresh ────────────────────────────────────────────────────────

    def _sync_hp_cond_inputs(self, *_args: object) -> None:
        is_count = self.combo_hp_cond_target.currentData() == "party_count"
        self.spin_hp_cond_count.setVisible(is_count)
        has_delta = bool(self.combo_hp_cond_delta.currentData())
        self.spin_hp_cond_delta_pct.setVisible(has_delta)

    def _update_hp_fold_label(self, event: EventModel) -> None:
        opened = self.btn_hp_fold.isChecked()
        arrow = "▾" if opened else "▸"
        parts: list[str] = []
        if event.hexparty_conditions:
            parts.append(
                txt("cond {n}", "조건 {n}", n=len(event.hexparty_conditions))
            )
        if event.hexparty_action is not None:
            parts.append(txt("dynamic target", "동적 선택"))
        suffix = f" ({' · '.join(parts)})" if parts else ""
        self.btn_hp_fold.setText(f"{arrow} HexParty{suffix}")
        self.hp_fold_body.setVisible(opened)

    def open_fold(self) -> None:
        self.btn_hp_fold.setChecked(True)
        if self.current is not None:
            self._update_hp_fold_label(self.current)

    def _on_hp_fold_toggled(self, _checked: bool) -> None:
        if self.current is not None:
            self._update_hp_fold_label(self.current)

    def _refresh_hexparty(self, event: EventModel) -> None:
        is_hp = event.is_hexparty()
        sources = self.model.hexparty_sources()
        multi_sources = len(sources) > 1

        self.hexparty_box.setVisible(is_hp)
        if is_hp:
            if self._hp_probe_event is not event:
                self._hp_probe_event = event
                self.lbl_hp_probe.clear()
                self.lbl_hp_probe.hide()
            busy = self._hp_probe_pending
            running = bool(self.running_getter())
            self.btn_hp_locate.setEnabled(not running and not busy)
            if (
                event.latest_position is not None
                and event.clicked_position is not None
                and event.hexparty_end_position is not None
            ):
                x1 = event.latest_position[0] + event.clicked_position[0]
                y1 = event.latest_position[1] + event.clicked_position[1]
                x2, y2 = event.hexparty_end_position
                self.lbl_hp_bounds.setText(
                    txt(
                        "HP core bounds: ({x1}, {y1}) – ({x2}, {y2})",
                        "HP 핵심 영역: ({x1}, {y1}) ~ ({x2}, {y2})",
                        x1=x1,
                        y1=y1,
                        x2=x2,
                        y2=y2,
                    )
                )
                self.btn_hp_probe.setEnabled(not running and not busy)
            else:
                self.lbl_hp_bounds.setText(
                    txt(
                        "Not located yet — click Auto-locate or start to detect automatically.",
                        "아직 위치 미지정 — 자동 찾기를 누르거나 실행 시 자동으로 찾습니다.",
                    )
                )
                self.btn_hp_probe.setEnabled(False)
            for unit, combo in self.hp_target_combos.items():
                key = event.hexparty_target_keys.get(unit, "")
                idx = combo.findText(key)
                combo.setCurrentIndex(max(0, idx))
            self.spin_hp_delay.setValue(
                int(event.hexparty_target_delay_ms or HEXPARTY_DEFAULT_TARGET_DELAY_MS)
            )

        show_fold = not is_hp and not event.is_gauge() and bool(sources)
        self.hexparty_fold_box.setVisible(show_fold)
        if not show_fold:
            return

        if self._hp_fold_event is not event:
            self._hp_fold_event = event
            has_any = bool(event.hexparty_conditions) or (
                event.hexparty_action is not None
            )
            self.btn_hp_fold.setChecked(has_any)
        self._update_hp_fold_label(event)

        self.combo_hp_cond_source.clear()
        self.combo_hp_cond_source.addItems(sources)
        self.combo_hp_cond_source.setVisible(multi_sources)
        while self.hp_cond_list_box.count():
            item = self.hp_cond_list_box.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        for idx, cond in enumerate(event.hexparty_conditions):
            row_w = QWidget(self.hp_cond_section)
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            prefix = f"{cond.source}: " if multi_sources else ""
            lbl = QLabel(f"{prefix}{hexparty_condition_text(cond)}", row_w)
            btn_rm = QToolButton(row_w)
            btn_rm.setText(tokens.ICON_REMOVE)
            btn_rm.setAutoRaise(True)
            btn_rm.clicked.connect(
                lambda _c=False, i=idx: self._on_remove_hp_cond(i)
            )
            row_l.addWidget(lbl, 1)
            row_l.addWidget(btn_rm)
            self.hp_cond_list_box.addWidget(row_w)
        self._sync_hp_cond_inputs()

        show_action = bool(event.execute_action)
        self.hp_action_section.setVisible(show_action)
        if show_action:
            self.combo_hp_act_source.clear()
            self.combo_hp_act_source.addItems(sources)
            self.lbl_hp_act_source.setVisible(multi_sources)
            self.combo_hp_act_source.setVisible(multi_sources)
            action = event.hexparty_action
            self.chk_hp_action.setChecked(action is not None)
            self.hp_action_body.setVisible(action is not None)
            if action is not None:
                si = self.combo_hp_act_source.findText(action.source)
                if si >= 0:
                    self.combo_hp_act_source.setCurrentIndex(si)
                self._set_combo_data(self.combo_hp_act_scope, action.scope)
                self.spin_hp_act_min.setValue(
                    -1 if action.min_pct is None else action.min_pct
                )
                self.spin_hp_act_max.setValue(
                    -1 if action.max_pct is None else action.max_pct
                )
                self._set_combo_data(self.combo_hp_act_delta, action.delta_mode or "")
                has_act_delta = action.delta_mode in ("drop", "rise")
                self.spin_hp_act_delta_pct.setVisible(has_act_delta)
                self.spin_hp_act_window.setVisible(has_act_delta)
                self.spin_hp_act_delta_pct.setValue(action.delta_pct or 20)
                self.spin_hp_act_window.setValue(action.delta_window_ms)
                self._set_combo_data(self.combo_hp_act_select, action.select_by)
                self.spin_hp_act_tank_weight.setValue(action.tank_weight_pct)
                self.spin_hp_act_unit_cd.setValue(int(action.unit_cooldown_ms))
                self._set_combo_data(self.combo_hp_act_binding, action.binding_mode)
                self.hp_unit_keys_widget.setVisible(
                    action.binding_mode == "unit_keys"
                )
                uk_map = action.unit_key_map()
                for unit, combo in self.hp_action_unit_combos.items():
                    ci = combo.findText(uk_map.get(unit, ""))
                    combo.setCurrentIndex(max(0, ci))

    @staticmethod
    def _set_combo_data(combo: QComboBox, data: object) -> None:
        idx = combo.findData(data)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    # ── handlers ───────────────────────────────────────────────────────

    def _on_hp_locate(self) -> None:
        event = self.current
        if (
            event is None
            or not event.is_hexparty()
            or self.running_getter()
            or self._hp_probe_pending
        ):
            return
        self._hp_probe_pending = True
        self.btn_hp_locate.setEnabled(False)
        self.btn_hp_probe.setEnabled(False)
        self.lbl_hp_probe.setText(txt("Scanning screen…", "화면에서 HexParty 찾는 중…"))
        self.lbl_hp_probe.show()

        def _emit(res: HexPartyProbeResult) -> None:
            try:
                self.hexparty_probe_done.emit((event, "locate"), res)
            except RuntimeError:
                pass

        def _start() -> None:
            self.model.locate_hexparty(event, _emit)

        window = self.window()
        if window.isVisible():
            self._hp_hidden_window = window
            window.hide()
            QTimer.singleShot(150, self, _start)
        else:
            self._hp_hidden_window = None
            _start()

    def _on_hp_probe(self) -> None:
        event = self.current
        if (
            event is None
            or not event.is_hexparty()
            or self.running_getter()
            or self._hp_probe_pending
        ):
            return
        self._hp_probe_pending = True
        self.btn_hp_locate.setEnabled(False)
        self.btn_hp_probe.setEnabled(False)
        self.lbl_hp_probe.setText(txt("Verifying…", "확인 중…"))
        self.lbl_hp_probe.show()

        def _emit(res: HexPartyProbeResult) -> None:
            try:
                self.hexparty_probe_done.emit((event, "probe"), res)
            except RuntimeError:
                pass

        self.model.probe_hexparty(event, _emit)

    def _show_hexparty_probe(
        self, payload: tuple[EventModel, str], result: HexPartyProbeResult
    ) -> None:
        self._hp_probe_pending = False
        hidden = self._hp_hidden_window
        if hidden is not None:
            self._hp_hidden_window = None
            is_open = getattr(hidden, "is_open", None)
            if not callable(is_open) or is_open():
                hidden.show()
                hidden.raise_()
                hidden.activateWindow()
        running = bool(self.running_getter())
        self.btn_hp_locate.setEnabled(not running)
        event, mode = payload
        if event is not self.current:
            return
        has_bounds = (
            event.latest_position is not None
            and event.clicked_position is not None
            and event.hexparty_end_position is not None
        )
        self.btn_hp_probe.setEnabled(not running and has_bounds)
        if not result.ok or result.snapshot is None:
            if result.error == "not_found":
                msg = txt(
                    "HexParty not found on screen.",
                    "화면에서 HexParty를 찾지 못했습니다.",
                )
            elif result.error == "capture":
                msg = txt(
                    "Couldn't read the screen (screen recording permission?).",
                    "화면을 읽지 못했습니다(화면 기록 권한을 확인하세요).",
                )
            elif result.error == "outside":
                msg = txt(
                    "The HexParty area is outside the screen.",
                    "HexParty 영역이 화면 밖에 있습니다.",
                )
            else:
                msg = txt(
                    "Sync marker did not match.",
                    "동기화 마커가 일치하지 않습니다.",
                )
            self.lbl_hp_probe.setText(msg)
            self.lbl_hp_probe.show()
            return
        if mode == "locate" and result.top_left and result.bottom_right:
            self.model.apply_hexparty_bounds(event, result.top_left, result.bottom_right)
        lines = [
            hexparty_unit_summary(result.snapshot.units[u])
            for u in HEXPARTY_UNITS
            if u in result.snapshot.units
        ]
        self.lbl_hp_probe.setText("\n".join(lines))
        self.lbl_hp_probe.show()

    def _on_hp_target_key_changed(self, unit: str, combo: QComboBox) -> None:
        if self._syncing or self.current is None:
            return
        self.model.set_hexparty_target_key(self.current, unit, combo.currentText())

    def _on_hp_delay_changed(self, value: int) -> None:
        if self._syncing or self.current is None:
            return
        self.model.set_hexparty_target_delay(self.current, value)

    def _on_add_hp_cond(self) -> None:
        if self._syncing or self.current is None:
            return
        source = self.combo_hp_cond_source.currentText().strip()
        if not source:
            return
        min_v = self.spin_hp_cond_min.value()
        max_v = self.spin_hp_cond_max.value()
        delta_mode = self.combo_hp_cond_delta.currentData() or None
        cond = HexPartyCondition(
            source=source,
            target=str(self.combo_hp_cond_target.currentData() or "player"),
            metric="power" if self.combo_hp_cond_metric.currentData() == "power" else "health",
            min_pct=None if min_v < 0 else min_v,
            max_pct=None if max_v < 0 else max_v,
            delta_mode=delta_mode,
            delta_pct=self.spin_hp_cond_delta_pct.value() if delta_mode else None,
            delta_window_ms=1000,
            min_count=self.spin_hp_cond_count.value(),
        )
        self.model.add_hexparty_condition(self.current, cond)

    def _on_remove_hp_cond(self, index: int) -> None:
        if self._syncing or self.current is None:
            return
        self.model.remove_hexparty_condition(self.current, index)

    def _on_hp_action_changed(self, *_args: object) -> None:
        if self._syncing or self.current is None:
            return
        if not self.chk_hp_action.isChecked():
            self.model.set_hexparty_action(self.current, None)
            return
        source = self.combo_hp_act_source.currentText().strip()
        if not source:
            return
        min_v = self.spin_hp_act_min.value()
        max_v = self.spin_hp_act_max.value()
        delta_mode = self.combo_hp_act_delta.currentData() or None
        unit_keys = tuple(
            (u, c.currentText().strip())
            for u, c in self.hp_action_unit_combos.items()
            if c.currentText().strip()
        )
        action = HexPartyAction(
            source=source,
            scope=self.combo_hp_act_scope.currentData() or "all",
            metric="health",
            min_pct=None if min_v < 0 else min_v,
            max_pct=None if max_v < 0 else max_v,
            delta_mode=delta_mode,
            delta_pct=self.spin_hp_act_delta_pct.value() if delta_mode else None,
            delta_window_ms=self.spin_hp_act_window.value(),
            select_by=self.combo_hp_act_select.currentData() or "lowest_pct",
            tank_weight_pct=self.spin_hp_act_tank_weight.value(),
            binding_mode=self.combo_hp_act_binding.currentData() or "unit_keys",
            unit_keys=unit_keys,
            unit_cooldown_ms=self.spin_hp_act_unit_cd.value(),
        )
        self.model.set_hexparty_action(self.current, action)
