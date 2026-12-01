"""E2E 테스트 대상 창(fixture). 수동 E2E의 "실제 실행" 1~4·7번 준비용이다.

색 패치 3개와 10칸 게이지를 보이고, 이 창이 받은 키 입력을 화면 목록과 JSONL
파일에 남긴다. 패치·게이지는 버튼(마우스) 또는 stdin 명령으로만 바꾸고 키보드
단축키는 두지 않는다. 그래서 받은 키는 모두 테스트 대상 키다(버튼은 포커스를
받지 않아 Space·Enter로 눌리지 않는다).

실행(단독, 앱으로 수동 E2E를 할 때):

    uv run -m tests.e2e.fixture_app --log /tmp/ks-keys.jsonl --coords /tmp/ks-coords.json

- 키 로그(--log): 한 줄에 하나씩 `{"type": "key", "key": "A", "t": <monotonic>}`,
  stdin `mark 이름`은 `{"type": "mark", "label": "이름", "t": ...}`.
- 좌표(--coords): 시작할 때와 창을 옮길 때 패치 중심·게이지 칸 중심의 캡처 좌표
  (앱 프로필 좌표계: macOS 포인트, Windows는 주 모니터 배율을 곱한 물리 픽셀)를 쓴다.
- stdin 명령(줄 단위): `patch 1 on|off`, `gauge 0..10`, `gauge hide|show`,
  `mark 이름`, `quit`. 처리하면 stdout에 `ok <명령>`, 틀리면 `error <사유>`를 쓴다.
  stdin이 닫히면 창을 닫는다(스모크 스크립트가 죽어도 남지 않게).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import TextIO

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.storage.json_objects import write_text_atomic
from app.ui.capture_hud import capture_scale
from tests.e2e.smoke_logic import (
    GAUGE_CELLS,
    Command,
    FixtureState,
    LogEntry,
    apply_command,
    log_line,
    parse_command,
)

# 테마와 무관하게 고정한 색. 기준색은 스모크가 캡처로 다시 읽으므로 구별만 되면 된다.
PATCH_ON_COLORS = ("#e53935", "#43a047", "#1e88e5")
PATCH_OFF_COLOR = "#5f5f5f"
GAUGE_FILL_COLOR = "#ff9800"
GAUGE_EMPTY_COLOR = "#37474f"
GAUGE_COVER_COLOR = "#bdbdbd"
GAUGE_GAP_COLOR = "#121212"
PATCH_SIZE = 64
CELL_SIZE = 18
CELL_GAP = 6
GAUGE_MARGIN = 4
KEY_LIST_LIMIT = 200
HELP_TEXT = (
    "조작은 버튼(또는 stdin 명령)으로만 합니다. 이 창이 받은 키는 모두 기록됩니다.\n"
    "stdin: patch 1 on|off · gauge 0..10 · gauge hide|show · mark 이름 · quit"
)


def key_name(event: QKeyEvent) -> str:
    """앱 키 이름과 같은 표기(영문자·숫자는 대문자 한 글자)."""
    key = event.key()
    if 0x30 <= key <= 0x39 or 0x41 <= key <= 0x5A:
        return chr(key)
    return QKeySequence(key).toString() or f"key_{key:#x}"


class _Swatch(QWidget):
    def __init__(self, color: str, size: int) -> None:
        super().__init__()
        self.color = QColor(color)
        self.setFixedSize(size, size)

    def set_color(self, color: str) -> None:
        self.color = QColor(color)
        self.update()

    def paintEvent(self, event: object) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.color)


class GaugeWidget(QWidget):
    """칸이 같은 간격으로 놓인 게이지. 가리면 덮개 색 하나로 칠한다."""

    def __init__(self) -> None:
        super().__init__()
        self.value = GAUGE_CELLS
        self.hidden = False
        pitch = CELL_SIZE + CELL_GAP
        self.setFixedSize(
            GAUGE_CELLS * pitch - CELL_GAP + 2 * GAUGE_MARGIN,
            CELL_SIZE + 2 * GAUGE_MARGIN,
        )

    def cell_rects(self) -> list[QRect]:
        pitch = CELL_SIZE + CELL_GAP
        return [
            QRect(GAUGE_MARGIN + i * pitch, GAUGE_MARGIN, CELL_SIZE, CELL_SIZE)
            for i in range(GAUGE_CELLS)
        ]

    def set_state(self, value: int, hidden: bool) -> None:
        self.value, self.hidden = value, hidden
        self.update()

    def paintEvent(self, event: object) -> None:
        painter = QPainter(self)
        if self.hidden:
            painter.fillRect(self.rect(), QColor(GAUGE_COVER_COLOR))
            return
        painter.fillRect(self.rect(), QColor(GAUGE_GAP_COLOR))
        for i, rect in enumerate(self.cell_rects()):
            color = GAUGE_FILL_COLOR if i < self.value else GAUGE_EMPTY_COLOR
            painter.fillRect(rect, QColor(color))


class _StdinBridge(QObject):
    """stdin 줄을 읽는 스레드에서 메인 스레드로 넘긴다."""

    line = Signal(str)
    closed = Signal()

    def start(self, stream: TextIO) -> None:
        threading.Thread(target=self._read, args=(stream,), daemon=True).start()

    def _read(self, stream: TextIO) -> None:
        for raw in stream:
            self.line.emit(raw.rstrip("\n"))
        self.closed.emit()


class FixtureWindow(QWidget):
    def __init__(self, log_path: Path, coords_path: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle("KeystrokeSimulator E2E fixture")
        self.state = FixtureState()
        self.coords_path = coords_path
        self._log = log_path.open("w", encoding="utf-8")
        self._export_timer = QTimer(self, singleShot=True, interval=200)
        self._export_timer.timeout.connect(self.export_coords)

        self.patches = [_Swatch(PATCH_OFF_COLOR, PATCH_SIZE) for _ in PATCH_ON_COLORS]
        self.patch_buttons: list[QPushButton] = []
        patch_row = QGridLayout()
        for i, swatch in enumerate(self.patches):
            button = QPushButton(f"패치 {i + 1} 켜기/끄기")
            button.clicked.connect(lambda _=False, n=i + 1: self._toggle_patch(n))
            self.patch_buttons.append(button)
            patch_row.addWidget(swatch, 0, i, Qt.AlignmentFlag.AlignCenter)
            patch_row.addWidget(button, 1, i)

        self.gauge = GaugeWidget()
        self.btn_minus = QPushButton("−")
        self.btn_plus = QPushButton("+")
        self.btn_hide = QPushButton("가리기/보이기")
        self.btn_minus.clicked.connect(lambda: self._set_gauge(self.state.gauge - 1))
        self.btn_plus.clicked.connect(lambda: self._set_gauge(self.state.gauge + 1))
        self.btn_hide.clicked.connect(self._toggle_hidden)
        gauge_row = QHBoxLayout()
        gauge_row.addWidget(self.gauge)
        for button in (self.btn_minus, self.btn_plus, self.btn_hide):
            gauge_row.addWidget(button)
        gauge_row.addStretch(1)

        self.status = QLabel()
        self.help = QLabel(HELP_TEXT)
        self.key_list = QListWidget()

        layout = QVBoxLayout(self)
        layout.addLayout(patch_row)
        layout.addLayout(gauge_row)
        layout.addWidget(self.status)
        layout.addWidget(self.help)
        layout.addWidget(QLabel("받은 키 (monotonic 초):"))
        layout.addWidget(self.key_list)

        # 키는 모두 창이 받는다. 자식이 포커스를 가지면 Space·Enter가 버튼을 누른다.
        for button in (
            *self.patch_buttons,
            self.btn_minus,
            self.btn_plus,
            self.btn_hide,
        ):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.key_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._render()

    # -- 상태 ---------------------------------------------------------------

    def handle_line(self, line: str) -> str:
        """stdin 한 줄을 처리하고 stdout에 쓸 응답을 돌려준다."""
        try:
            command = parse_command(line)
        except ValueError as exc:
            return f"error {exc}"
        self.apply(command)
        return f"ok {line.strip()}"

    def apply(self, command: Command) -> None:
        if command.kind == "mark":
            self._write(LogEntry("mark", command.label, time.monotonic()))
        elif command.kind == "quit":
            self.close()
        else:
            self.state = apply_command(self.state, command)
            self._render()

    def _toggle_patch(self, index: int) -> None:
        on = not self.state.patches[index - 1]
        self.apply(Command("patch", index=index, on=on))

    def _set_gauge(self, value: int) -> None:
        self.apply(Command("gauge", value=max(0, min(GAUGE_CELLS, value))))

    def _toggle_hidden(self) -> None:
        self.apply(Command("show" if self.state.gauge_hidden else "hide"))

    def _render(self) -> None:
        for swatch, on, color in zip(
            self.patches, self.state.patches, PATCH_ON_COLORS, strict=True
        ):
            swatch.set_color(color if on else PATCH_OFF_COLOR)
        self.gauge.set_state(self.state.gauge, self.state.gauge_hidden)
        patches = " ".join(
            f"{i}={'켜짐' if on else '꺼짐'}"
            for i, on in enumerate(self.state.patches, start=1)
        )
        shown = "가림" if self.state.gauge_hidden else "보임"
        self.status.setText(
            f"패치: {patches}  |  게이지: {self.state.gauge}/{GAUGE_CELLS} ({shown})"
        )

    # -- 키 기록 ------------------------------------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.isAutoRepeat():
            return
        entry = LogEntry("key", key_name(event), time.monotonic())
        self._write(entry)
        self.key_list.addItem(f"{entry.t:.3f}  {entry.name}")
        while self.key_list.count() > KEY_LIST_LIMIT:
            self.key_list.takeItem(0)
        self.key_list.scrollToBottom()

    def focusNextPrevChild(self, next: bool) -> bool:
        return False  # Tab도 기록 대상 키로 받는다.

    def _write(self, entry: LogEntry) -> None:
        if not self._log.closed:
            self._log.write(log_line(entry) + "\n")
            self._log.flush()

    # -- 좌표 ---------------------------------------------------------------

    def coords_payload(self) -> dict[str, object]:
        """패치 중심과 게이지 칸 중심의 캡처 좌표(`smoke_logic.parse_coords` 형식)."""
        scale = capture_scale()

        def capture(widget: QWidget, local: QPoint) -> list[int]:
            point = widget.mapToGlobal(local)
            return [round(point.x() * scale), round(point.y() * scale)]

        screen = self.screen()
        return {
            "pid": os.getpid(),
            "capture_scale": scale,
            "device_pixel_ratio": self.devicePixelRatioF(),
            "on_primary_screen": screen is QGuiApplication.primaryScreen(),
            "patches": [capture(p, p.rect().center()) for p in self.patches],
            "gauge_points": [
                capture(self.gauge, rect.center()) for rect in self.gauge.cell_rects()
            ],
        }

    def export_coords(self) -> None:
        if self.coords_path is not None:
            write_text_atomic(self.coords_path, json.dumps(self.coords_payload()))

    def showEvent(self, event: object) -> None:
        self._export_timer.start()

    def moveEvent(self, event: object) -> None:
        self._export_timer.start()

    def closeEvent(self, event: object) -> None:
        self._export_timer.stop()
        self._log.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tests.e2e.fixture_app",
        description="E2E 테스트 대상 창: 색 패치·게이지를 보이고 받은 키를 기록한다.",
        epilog=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--log", type=Path, required=True, help="키 로그 JSONL 경로")
    parser.add_argument("--coords", type=Path, help="좌표 JSON 경로")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    window = FixtureWindow(args.log, args.coords)
    bridge = _StdinBridge()

    def on_line(line: str) -> None:
        print(window.handle_line(line), flush=True)

    bridge.line.connect(on_line)
    bridge.closed.connect(window.close)
    window.show()
    window.raise_()
    window.activateWindow()
    bridge.start(sys.stdin)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
