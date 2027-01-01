"""게이지 마지막 칸·빈 칸을 멈춘 화면에서 클릭으로 고르는 오버레이.

계산은 `app/presenters/gauge_point_picker.py`에 있고, 이 위젯은 표시와 입력만
맡는다. 캡처 HUD와 공유하는 상태가 없다(`capture_scale`만 같이 쓴다).
"""

from __future__ import annotations

from collections.abc import Callable

from PIL import Image

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QWidget

from app.domain.models import Position
from app.presenters.gauge_point_picker import GaugePointPicker
from app.ui import style, tokens
from app.ui.capture_hud import capture_scale, pil_to_qimage
from app.ui.mac_window import keep_above_all_spaces

# 돋보기를 커서에서 띄우는 거리(px)
MAGNIFIER_OFFSET = 24


def pil_to_pixmap(image: Image.Image) -> QPixmap:
    return QPixmap.fromImage(pil_to_qimage(image))


class PointPickerOverlay(QWidget):
    """주 화면을 덮는 멈춘 화면. 왼쪽 클릭으로 고르고, Esc·오른쪽 클릭으로 취소한다."""

    def __init__(
        self,
        picker: GaugePointPicker,
        *,
        on_pick: Callable[[Position, tuple[int, int, int]], None],
        on_close: Callable[[], None],
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.picker = picker
        self.on_pick = on_pick
        self.on_close = on_close
        self._scale = capture_scale()
        self._pixmap = pil_to_pixmap(picker.image)
        self._cursor: QPoint | None = None
        self._mag_cache: tuple[Position, QPixmap] | None = None
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        screen = style.primary_screen()
        if screen is not None:
            self.setGeometry(screen.geometry())

    def open(self) -> None:
        self.show()
        keep_above_all_spaces(self)
        self.raise_()
        self.activateWindow()
        self.setFocus()

    # 좌표 변환: 위젯(논리) ↔ 캡처(화면 픽셀)
    def to_capture(self, point: QPoint) -> Position:
        return (round(point.x() * self._scale), round(point.y() * self._scale))

    def to_logical(self, pos: Position) -> QPoint:
        return QPoint(round(pos[0] / self._scale), round(pos[1] / self._scale))

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.drawPixmap(self.rect(), self._pixmap)
        start = self.picker.start
        if start is not None:
            self._draw_cross(painter, self.to_logical(start), tokens.CAPTURE_BORDER, 8)
        if self._cursor is not None:
            pos = self.to_capture(self._cursor)
            for point, state in self.picker.preview(pos):
                color = tokens.GAUGE_POINT_COLORS.get(state, tokens.CAPTURE_BORDER)
                self._draw_cross(painter, self.to_logical(point), color, 5)
            self._draw_magnifier(painter, pos)
        self._draw_banner(painter)
        painter.end()

    @staticmethod
    def _draw_cross(painter: QPainter, at: QPoint, color: str, arm: int) -> None:
        for width, pen_color in ((3, "black"), (1, color)):
            painter.setPen(QPen(QColor(pen_color), width))
            painter.drawLine(at.x() - arm, at.y(), at.x() + arm, at.y())
            painter.drawLine(at.x(), at.y() - arm, at.x(), at.y() + arm)

    def _draw_magnifier(self, painter: QPainter, pos: Position) -> None:
        assert self._cursor is not None
        if self._mag_cache is not None and self._mag_cache[0] == pos:
            zoom = self._mag_cache[1]
        else:
            zoom = pil_to_pixmap(self.picker.magnifier(pos))
            self._mag_cache = (pos, zoom)
        x = self._cursor.x() + MAGNIFIER_OFFSET
        y = self._cursor.y() + MAGNIFIER_OFFSET
        # 화면 밖으로 나가면 커서 반대쪽에 둔다.
        if x + zoom.width() > self.width():
            x = self._cursor.x() - MAGNIFIER_OFFSET - zoom.width()
        if y + zoom.height() + 20 > self.height():
            y = self._cursor.y() - MAGNIFIER_OFFSET - zoom.height() - 20
        painter.drawPixmap(x, y, zoom)
        painter.setPen(QPen(QColor("black"), 1))
        painter.drawRect(x, y, zoom.width(), zoom.height())
        color = self.picker.color_at(pos)
        label = ",".join(str(c) for c in color) if color else "—"
        box = QRect(x, y + zoom.height(), zoom.width(), 20)
        painter.fillRect(box, QColor(0, 0, 0, 180))
        painter.setPen(QColor("white"))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, label)

    def _draw_banner(self, painter: QPainter) -> None:
        box = QRect(0, 0, self.width(), 32)
        painter.fillRect(box, QColor(0, 0, 0, 170))
        painter.setPen(QColor("white"))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, self.picker.instruction())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._cursor = event.position().toPoint()
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            self.close()
            return
        pos = self.to_capture(event.position().toPoint())
        color = self.picker.color_at(pos)
        if color is None:
            return
        self.on_pick(pos, color)
        self.close()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        callback, self.on_close = self.on_close, lambda: None
        callback()
        super().closeEvent(event)
