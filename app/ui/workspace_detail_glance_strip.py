"""상세 패널의 Glance KS 전용 스트립 섹션(소스 자동 탐색/위치 확인 + 조건 편집)."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app.domain.glance_strip import (
    GLANCE_STRIP_ALL_FIELDS,
    GLANCE_STRIP_NUMERIC_FIELDS,
    GLANCE_STRIP_STATE_FIELDS,
    GlanceStripCondOp,
    GlanceStripCondition,
    glance_strip_condition_text,
    glance_strip_field_label,
    glance_strip_value_label,
)
from app.domain.models import EventModel
from app.engine.glance_strip_probe import GlanceStripProbeResult
from app.presenters.workspace_model import WorkspaceModel
from app.ui import style
from app.ui.workspace_detail_base import section_label
from app.utils.i18n import txt


class GlanceStripSectionWidget(QWidget):
    """두 개의 컨테이너를 부모 패널에 배치한다.
    - `source_box`: Glance 스트립 소스 전용(자동 찾기, 위치 확인, 상태 표시)
    - `cond_box`: 일반 상태·동작에 붙이는 Glance 스트립 조건 편집기
    """

    _probe_done = Signal(object, object)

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
        self._busy = False
        self._hidden_for_scan = False
        self._editor_open = False
        self._probe_done.connect(self._on_probe_done)

        # --- source box (shown only when event.is_glance_strip()) ---
        self.source_box = QWidget(parent)
        sl = QVBoxLayout(self.source_box)
        sl.setContentsMargins(0, 6, 0, 0)
        sl.setSpacing(6)
        sl.addWidget(section_label("Glance Strip", self.source_box))
        self.lbl_bounds = QLabel(self.source_box)
        style.caption(self.lbl_bounds)
        self.lbl_bounds.setWordWrap(True)
        sl.addWidget(self.lbl_bounds)
        btn_row = QHBoxLayout()
        self.btn_locate = QPushButton(
            txt("Auto locate", "자동 찾기"), self.source_box
        )
        self.btn_probe = QPushButton(
            txt("Check position", "위치 확인"), self.source_box
        )
        for b in (self.btn_locate, self.btn_probe):
            b.setAutoDefault(False)
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        sl.addLayout(btn_row)
        self.lbl_probe = QLabel(self.source_box)
        style.caption(self.lbl_probe)
        self.lbl_probe.setWordWrap(True)
        sl.addWidget(self.lbl_probe)
        self.btn_locate.clicked.connect(self._on_locate)
        self.btn_probe.clicked.connect(self._on_probe)

        # --- condition box (shown on normal states/actions when a source exists) ---
        self.cond_box = QWidget(parent)
        cl = QVBoxLayout(self.cond_box)
        cl.setContentsMargins(0, 6, 0, 0)
        cl.setSpacing(4)
        cl.addWidget(
            section_label(txt("Glance Strip conditions", "Glance 스트립 조건"), self.cond_box)
        )
        self.cond_list_layout = QVBoxLayout()
        self.cond_list_layout.setContentsMargins(0, 0, 0, 0)
        self.cond_list_layout.setSpacing(3)
        cl.addLayout(self.cond_list_layout)
        self.lbl_no_cond = QLabel(txt("None", "없음"), self.cond_box)
        style.caption(self.lbl_no_cond)
        cl.addWidget(self.lbl_no_cond)

        add_row1 = QHBoxLayout()
        self.combo_source = QComboBox(self.cond_box)
        self.combo_field = QComboBox(self.cond_box)
        for fkey in GLANCE_STRIP_ALL_FIELDS:
            self.combo_field.addItem(glance_strip_field_label(fkey), fkey)
        add_row1.addWidget(self.combo_source, 1)
        add_row1.addWidget(self.combo_field, 1)
        cl.addLayout(add_row1)

        add_row2 = QHBoxLayout()
        self.combo_op = QComboBox(self.cond_box)
        self.combo_op.addItem("=", "eq")
        self.combo_op.addItem("≠", "ne")
        self.combo_val = QComboBox(self.cond_box)
        self.spin_min = QSpinBox(self.cond_box)
        self.spin_min.setRange(-1, 100)
        self.spin_min.setSpecialValueText("—")
        self.spin_min.setValue(-1)
        self.spin_max = QSpinBox(self.cond_box)
        self.spin_max.setRange(-1, 100)
        self.spin_max.setSpecialValueText("—")
        self.spin_max.setValue(-1)
        self.btn_add = QPushButton(txt("＋ Add", "＋ 추가"), self.cond_box)
        self.btn_add.setAutoDefault(False)
        self.btn_close = QPushButton(txt("Close", "닫기"), self.cond_box)
        self.btn_close.setAutoDefault(False)
        self.btn_close.clicked.connect(self.close_editor)
        add_row2.addWidget(self.combo_op)
        add_row2.addWidget(self.combo_val, 1)
        add_row2.addWidget(self.spin_min)
        add_row2.addWidget(self.spin_max)
        add_row2.addWidget(self.btn_add)
        add_row2.addWidget(self.btn_close)
        cl.addLayout(add_row2)
        self.combo_field.currentIndexChanged.connect(self._sync_field_inputs)
        self.btn_add.clicked.connect(self._on_add_condition)
        self._sync_field_inputs()

    def _sync_field_inputs(self) -> None:
        fkey = str(self.combo_field.currentData() or "")
        is_num = fkey in GLANCE_STRIP_NUMERIC_FIELDS
        self.combo_op.setVisible(not is_num)
        self.combo_val.setVisible(not is_num)
        self.spin_min.setVisible(is_num)
        self.spin_max.setVisible(is_num)
        if is_num:
            lo, hi = GLANCE_STRIP_NUMERIC_FIELDS[fkey]
            self.spin_min.setRange(-1, hi)
            self.spin_max.setRange(-1, hi)
            if self.spin_min.value() > hi:
                self.spin_min.setValue(lo)
            if self.spin_max.value() > hi:
                self.spin_max.setValue(hi)
        else:
            self.combo_val.clear()
            for val in GLANCE_STRIP_STATE_FIELDS.get(fkey, ()):
                self.combo_val.addItem(glance_strip_value_label(fkey, val), val)

    def open_editor(self) -> None:
        self._editor_open = True
        if self.current is not None:
            self.refresh(self.current)

    def close_editor(self) -> None:
        self._editor_open = False
        self.cond_box.setVisible(False)

    def refresh(self, event: EventModel | None) -> None:
        if event is not self.current:
            self._editor_open = False
        self.current = event
        if event is None:
            self.source_box.setVisible(False)
            self.cond_box.setVisible(False)
            return
        is_gs = event.is_glance_strip()
        is_special = event.is_gauge() or event.is_hexparty() or is_gs
        self.source_box.setVisible(is_gs)
        if is_gs:
            self._refresh_source(event)
            self.cond_box.setVisible(False)
            return
        sources = self.model.glance_strip_sources()
        show_cond = (not is_special) and self._editor_open and bool(sources)
        self.cond_box.setVisible(show_cond)
        if show_cond:
            self._refresh_conditions(event, sources)

    def _refresh_source(self, event: EventModel) -> None:
        if (
            event.latest_position is not None
            and event.clicked_position is not None
            and event.glance_strip_end_position is not None
        ):
            tl = (
                event.latest_position[0] + event.clicked_position[0],
                event.latest_position[1] + event.clicked_position[1],
            )
            br = event.glance_strip_end_position
            self.lbl_bounds.setText(
                txt(
                    "Position: ({x0}, {y0}) – ({x1}, {y1})",
                    "위치: ({x0}, {y0}) – ({x1}, {y1})",
                    x0=tl[0],
                    y0=tl[1],
                    x1=br[0],
                    y1=br[1],
                )
            )
            self.btn_probe.setEnabled(not self._busy and not self.running_getter())
        else:
            self.lbl_bounds.setText(
                txt(
                    "Not located yet — auto-locates when started.",
                    "아직 위치 미지정 — 실행 시작 시 자동 탐색합니다.",
                )
            )
            self.btn_probe.setEnabled(False)
        self.btn_locate.setEnabled(not self._busy and not self.running_getter())

    def _refresh_conditions(self, event: EventModel, sources: list[str]) -> None:
        while self.cond_list_layout.count():
            item = self.cond_list_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()
        self.lbl_no_cond.setVisible(not event.glance_strip_conditions)
        for idx, cond in enumerate(event.glance_strip_conditions):
            row_w = QWidget(self.cond_box)
            rl = QHBoxLayout(row_w)
            rl.setContentsMargins(0, 0, 0, 0)
            lbl = QLabel(f"{cond.source}: {glance_strip_condition_text(cond)}", row_w)
            btn = QPushButton("×", row_w)
            btn.setFixedWidth(26)
            btn.setAutoDefault(False)
            btn.clicked.connect(
                lambda _c=False, i=idx, e=event: self.model.remove_glance_strip_condition(e, i)
            )
            rl.addWidget(lbl, 1)
            rl.addWidget(btn)
            self.cond_list_layout.addWidget(row_w)
        prev = self.combo_source.currentText()
        self.combo_source.clear()
        self.combo_source.addItems(sources)
        if prev in sources:
            self.combo_source.setCurrentText(prev)
        self.btn_add.setEnabled(bool(sources))

    def _on_add_condition(self) -> None:
        event = self.current
        source = self.combo_source.currentText().strip()
        fkey = str(self.combo_field.currentData() or "")
        if event is None or not source or not fkey:
            return
        if fkey in GLANCE_STRIP_NUMERIC_FIELDS:
            min_v = self.spin_min.value() if self.spin_min.value() >= 0 else None
            max_v = self.spin_max.value() if self.spin_max.value() >= 0 else None
            cond = GlanceStripCondition(
                source=source,
                field=fkey,
                min_val=min_v,
                max_val=max_v,
            )
        else:
            op_raw = str(self.combo_op.currentData() or "eq")
            op: GlanceStripCondOp = "ne" if op_raw == "ne" else "eq"
            val = str(self.combo_val.currentData() or "")
            cond = GlanceStripCondition(
                source=source,
                field=fkey,
                op=op,
                value=val,
            )
        if self.model.add_glance_strip_condition(event, cond):
            self.close_editor()

    def _on_locate(self) -> None:
        event = self.current
        if event is None or self._busy or self.running_getter():
            return
        self._busy = True
        self.btn_locate.setEnabled(False)
        self.btn_probe.setEnabled(False)
        self.lbl_probe.setText(txt("Scanning screen…", "화면 탐색 중…"))
        win = self.source_box.window()
        if win.isVisible():
            self._hidden_for_scan = True
            win.hide()
        started = self.model.locate_glance_strip(
            event, lambda res, e=event: self._probe_done.emit(("locate", e), res)
        )
        if not started:
            self._restore_window()
            self._busy = False
            self._refresh_source(event)

    def _on_probe(self) -> None:
        event = self.current
        if event is None or self._busy or self.running_getter():
            return
        self._busy = True
        self.btn_locate.setEnabled(False)
        self.btn_probe.setEnabled(False)
        self.lbl_probe.setText(txt("Reading…", "읽는 중…"))
        started = self.model.probe_glance_strip(
            event, lambda res, e=event: self._probe_done.emit(("probe", e), res)
        )
        if not started:
            self._busy = False
            self._refresh_source(event)

    def _restore_window(self) -> None:
        if self._hidden_for_scan:
            self._hidden_for_scan = False
            win = self.source_box.window()
            win.show()
            win.raise_()
            win.activateWindow()

    def _on_probe_done(self, tag: object, payload: object) -> None:
        self._restore_window()
        self._busy = False
        kind = ""
        event: EventModel | None = None
        if isinstance(tag, tuple):
            items = cast(tuple[object, ...], tag)
            if len(items) == 2:
                if isinstance(items[0], str):
                    kind = items[0]
                if isinstance(items[1], EventModel):
                    event = items[1]
        res = (
            payload
            if isinstance(payload, GlanceStripProbeResult)
            else GlanceStripProbeResult(error="capture")
        )
        if event is not None and kind == "locate" and res.ok and res.top_left and res.bottom_right:
            self.model.apply_glance_strip_bounds(event, res.top_left, res.bottom_right)
        if res.ok and res.snapshot is not None:
            st = res.snapshot.states
            summary = (
                f"combat={st.get('combat', '?')} "
                f"moving={st.get('moving', '?')} "
                f"cast={st.get('cast', '?')} "
                f"hp={res.snapshot.player_hp if res.snapshot.player_hp is not None else '?'} "
                f"mp={res.snapshot.player_power if res.snapshot.player_power is not None else '?'} "
                f"tgt={res.snapshot.target_hp if res.snapshot.target_hp is not None else '?'}"
            )
            self.lbl_probe.setText(txt("OK: {s}", "정상: {s}", s=summary))
        elif res.error == "not_found":
            self.lbl_probe.setText(
                txt(
                    "Glance Strip not found. Enable it in Glance settings.",
                    "Glance 스트립을 찾지 못했습니다. Glance 설정에서 스트립을 켜세요.",
                )
            )
        elif res.error == "capture":
            self.lbl_probe.setText(
                txt(
                    "Capture failed. Check screen recording permission.",
                    "화면 캡처 실패. 화면 기록 권한을 확인하세요.",
                )
            )
        else:
            self.lbl_probe.setText(
                txt(
                    "Marker mismatch — try Auto locate.",
                    "마커 불일치 — 자동 찾기를 다시 실행하세요.",
                )
            )
        if self.current is not None and self.current.is_glance_strip():
            self._refresh_source(self.current)
