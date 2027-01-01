"""작업 공간 상세 패널 공용: 위젯 helper와 섹션 mixin이 함께 쓰는 패널 상태 선언."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PIL import Image
from PySide6.QtCore import Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QWidget,
)

from app.domain.models import EventModel
from app.presenters.workspace_model import WorkspaceModel
from app.ui import tokens
from app.ui import style

if TYPE_CHECKING:
    from app.ui.capture_hud import CaptureHud

PANEL_WIDTH = 440
PANEL_MIN_WIDTH = 340


def pil_to_pixmap(image: Image.Image) -> QPixmap:
    rgba = image.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    qimage = QImage(
        data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888
    )
    return QPixmap.fromImage(qimage.copy())


def section_label(text: str) -> QLabel:
    label = QLabel(text)
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    label.setContentsMargins(0, tokens.SPACE_3, 0, 0)
    return label


def error_label() -> QLabel:
    label = QLabel()
    label.setWordWrap(True)
    label.setStyleSheet(f"color: {style.status_colors('error')[1]};")
    label.hide()
    return label


def set_message(label: QLabel, text: str) -> None:
    label.setText(text)
    label.setVisible(bool(text))


class DetailPanelBase(QScrollArea):
    """EventDetailPanel과 섹션 mixin이 공유하는 시그널과 상태 선언.

    값은 EventDetailPanel.__init__과 기본 편집기(_build_editor)가 만든다.
    """

    # 점 위치 확인 결과(작업 스레드 → 메인 스레드): ((게이지, 측정 당시 설정), 측정 결과)
    gauge_probe_done = Signal(object, object)
    # 마지막 칸·빈 칸 고르기용 정지 화면(작업 스레드 → 메인 스레드): ((게이지, 모드), 이미지|None)
    gauge_picker_ready = Signal(object, object)
    # HexParty 자동 찾기 / 위치 확인 결과(작업 스레드 → 메인 스레드): ((이벤트, 모드), 결과)
    hexparty_probe_done = Signal(object, object)

    model: WorkspaceModel
    running_getter: Callable[[], bool]
    selection_getter: Callable[[], list[EventModel]]
    current: EventModel | None
    capture_hud: CaptureHud | None
    _syncing: bool
    _probe_key: tuple[EventModel, tuple[object, ...]] | None
    _probe_pending: EventModel | None
    _picker_pending: bool
    point_picker: QWidget | None
    entry_name: QLineEdit
    gauge_cond_box: QWidget
    gauge_box: QWidget
    hexparty_box: QWidget
    hexparty_fold_box: QWidget
    lbl_thumb: QLabel
    lbl_swatch: QLabel
    lbl_screen: QLabel
    btn_clear_screen: QPushButton
    btn_advanced: QToolButton
    advanced: QWidget

    if TYPE_CHECKING:

        def commit_name(self) -> bool: ...
