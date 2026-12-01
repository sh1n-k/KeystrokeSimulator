"""보조 창 공용 위젯: 키 한 개(또는 macOS 시작/중지 트리거)를 눌러 지정하는 입력 칸."""

from __future__ import annotations

from typing import ClassVar

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QFocusEvent,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import QLineEdit, QWidget

from app.domain.runtime_toggle import (
    MOUSE_BUTTON_2_TRIGGER,
    MOUSE_BUTTON_3_TRIGGER,
    MOUSE_BUTTON_4_TRIGGER,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
)

# 대화상자가 처리해야 하는 키(닫기·기본 버튼·포커스 이동)는 칸이 먹지 않는다.
_PASS_THROUGH_KEYS = frozenset(
    k.value
    for k in (
        Qt.Key.Key_Escape,
        Qt.Key.Key_Return,
        Qt.Key.Key_Enter,
        Qt.Key.Key_Tab,
        Qt.Key.Key_Backtab,
    )
)


def key_event_name(event: QKeyEvent) -> str:
    """키 입력 칸에 넣을 대문자 키 이름.

    영문·숫자는 키 코드로 읽어 macOS Option 조합 문자(å 등)를 피한다. F키는
    "F1" 형식, 그 밖의 인쇄 가능한 한 글자는 그대로, 나머지는 빈 문자열.
    """
    key = event.key()
    if Qt.Key.Key_F1.value <= key <= Qt.Key.Key_F35.value:
        return f"F{key - Qt.Key.Key_F1.value + 1}"
    if Qt.Key.Key_A.value <= key <= Qt.Key.Key_Z.value or (
        Qt.Key.Key_0.value <= key <= Qt.Key.Key_9.value
    ):
        return chr(key)
    text = event.text()
    if len(text) == 1 and text.isprintable() and not text.isspace():
        return text.upper()
    return ""


class KeyCaptureEdit(QLineEdit):
    """읽기 전용 칸. 키를 누르면 `keyCaptured(name)`을 보낸다. 받을지는
    받는 쪽이 정하고 표시도 받는 쪽이 갱신한다."""

    keyCaptured = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in _PASS_THROUGH_KEYS:
            event.ignore()
            return
        if name := key_event_name(event):
            self.keyCaptured.emit(name)
        event.accept()


class TriggerCaptureEdit(KeyCaptureEdit):
    """macOS 시작/중지 칸. 키 하나에 더해 수정키 조합, 휠, 휠 클릭, 추가 버튼을
    `keyCaptured`로 보낸다(값은 `normalize_mac_start_stop_trigger` 형식).
    좌·우 클릭은 칸 선택에만 쓴다."""

    # macOS Qt: Key_Control은 Command, Key_Meta는 Control이다.
    _MODIFIERS: ClassVar[dict[int, str]] = {
        Qt.Key.Key_Control.value: "CMD",
        Qt.Key.Key_Meta.value: "CTRL",
        Qt.Key.Key_Alt.value: "ALT",
        Qt.Key.Key_Shift.value: "SHIFT",
    }
    _BUTTONS: ClassVar[dict[Qt.MouseButton, str]] = {
        Qt.MouseButton.MiddleButton: MOUSE_BUTTON_2_TRIGGER,
        Qt.MouseButton.BackButton: MOUSE_BUTTON_3_TRIGGER,
        Qt.MouseButton.ForwardButton: MOUSE_BUTTON_4_TRIGGER,
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._chord: set[str] = set()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if modifier := self._MODIFIERS.get(event.key()):
            self._chord.add(modifier)
            event.accept()
            return
        if self._chord:
            # 수정키+일반 키 조합은 받지 않는다.
            self._chord.clear()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        # 수정키를 모두 떼면 그때까지 누른 조합으로 정한다. 하나뿐이면 받는 쪽이 거부한다.
        if event.key() in self._MODIFIERS and self._chord:
            if (
                QGuiApplication.queryKeyboardModifiers()
                == Qt.KeyboardModifier.NoModifier
            ):
                chord, self._chord = self._chord, set()
                self.keyCaptured.emit("+".join(sorted(chord)))
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        # 수정키를 누른 채 창을 떠나면 뗌을 못 받으니 누르던 조합을 버린다.
        self._chord.clear()
        super().focusOutEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if trigger := self._BUTTONS.get(event.button()):
            self.keyCaptured.emit(trigger)
            event.accept()
            return
        super().mousePressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if delta := event.angleDelta().y():
            self.keyCaptured.emit(WHEEL_UP_TRIGGER if delta > 0 else WHEEL_DOWN_TRIGGER)
        event.accept()
