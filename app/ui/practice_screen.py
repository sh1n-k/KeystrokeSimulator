"""연습 화면: 색 패치 3개와 10칸 게이지를 보이고 이 창이 받은 키를 기록한다.

게임 없이 캡처·조건·그룹·게이지를 시험하고, 프로필이 실제로 키를 보내는지
확인하는 대상 창이다. 실행 창 ⚙ 메뉴의 "연습 화면…"이 별도 프로세스로 띄운다
(실행 대상 PID가 앱 자신이 되지 않게). E2E 스모크(`tests/e2e/smoke.py`)도 쓴다.

패치·게이지는 버튼(마우스) 또는 stdin 명령으로만 바꾸고 키보드 단축키는 두지
않는다. 그래서 받은 키는 모두 시험 대상 키다(버튼은 포커스를 받지 않아
Space·Enter로 눌리지 않는다).

단독 실행:

    uv run -m app.ui.practice_screen [--lang ko] [--log keys.jsonl] [--coords coords.json] [--state state.json]

- 키 로그(--log): 한 줄에 하나씩 `{"type": "key", "key": "A", "t": <monotonic>}`,
  stdin `mark 이름`은 `{"type": "mark", "label": "이름", "t": ...}`.
- 좌표(--coords): 시작할 때와 창을 옮길 때 패치 중심·게이지 칸 중심의 캡처 좌표
  (앱 프로필 좌표계: macOS 포인트, Windows는 주 모니터 배율을 곱한 물리 픽셀)를 쓴다.
- 창 위치(--state): 시작할 때 저장된 위치로 옮기고(지금 화면 밖이면 무시) 닫을 때
  저장한다. 패치·게이지는 재현할 수 있게 저장하지 않고 늘 같은 상태로 시작한다.
  실행 창 ⚙ 메뉴는 앱의 `app_state.json`과 따로 `practice_state.json`을 넘긴다
  (앱과 연습 화면이 함께 닫히며 같은 파일을 동시에 고쳐 쓰지 않게).
- stdin 명령(줄 단위): `patch 1 on|off`, `gauge 0..10`, `gauge hide|show`,
  `mark 이름`, `quit`. 처리하면 stdout에 `ok <명령>`, 틀리면 `error <사유>`를 쓴다.
  stdin이 닫히면 창을 닫는다(띄운 앱이나 스모크가 끝나면 함께 닫히게).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import TextIO, cast

from loguru import logger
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

from app.presenters.practice_screen import (
    GAUGE_CELLS,
    Command,
    LogEntry,
    PracticeState,
    apply_command,
    log_line,
    parse_command,
)
from app.storage.app_state import StateUtils
from app.storage.json_objects import write_text_atomic
from app.ui.capture_hud import capture_scale
from app.utils.i18n import SUPPORTED_LANGUAGES, set_language, txt

# 테마와 무관하게 고정한 색. 프로필 기준색은 캡처로 읽으므로 구별만 되면 된다.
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


def key_name(event: QKeyEvent) -> str:
    """앱 키 이름과 같은 표기(영문자·숫자는 대문자 한 글자)."""
    key = event.key()
    if 0x30 <= key <= 0x39 or 0x41 <= key <= 0x5A:
        return chr(key)
    return QKeySequence(key).toString() or f"key_{key:#x}"


class _Swatch(QWidget):
    def __init__(self, color: str, size: int, parent: QWidget) -> None:
        super().__init__(parent)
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

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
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


class PracticeWindow(QWidget):
    def __init__(
        self,
        log_path: Path | None = None,
        coords_path: Path | None = None,
        state_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle(txt("Practice screen", "연습 화면"))
        self.state = PracticeState()
        self.coords_path = coords_path
        self.state_path = state_path
        self._log = log_path.open("w", encoding="utf-8") if log_path else None
        self._export_timer = QTimer(self, singleShot=True, interval=200)
        self._export_timer.timeout.connect(self.export_coords)

        # 자식 위젯은 모두 만들 때 부모(self)를 준다. 부모 없이 만들어 레이아웃으로만
        # 붙이면 PySide 종료 정리가 창과 버튼을 각각 지워 종료 시 segfault가 난다.
        self.patches = [
            _Swatch(PATCH_OFF_COLOR, PATCH_SIZE, self) for _ in PATCH_ON_COLORS
        ]
        self.patch_buttons: list[QPushButton] = []
        patch_row = QGridLayout()
        for i, swatch in enumerate(self.patches):
            button = QPushButton(
                txt("Patch {n} on/off", "패치 {n} 켜기/끄기", n=i + 1), self
            )
            button.clicked.connect(lambda _=False, n=i + 1: self._toggle_patch(n))
            self.patch_buttons.append(button)
            patch_row.addWidget(swatch, 0, i, Qt.AlignmentFlag.AlignCenter)
            patch_row.addWidget(button, 1, i)

        self.gauge = GaugeWidget(self)
        self.btn_minus = QPushButton("−", self)
        self.btn_plus = QPushButton("+", self)
        self.btn_hide = QPushButton(txt("Hide/show", "가리기/보이기"), self)
        self.btn_minus.clicked.connect(lambda: self._set_gauge(self.state.gauge - 1))
        self.btn_plus.clicked.connect(lambda: self._set_gauge(self.state.gauge + 1))
        self.btn_hide.clicked.connect(self._toggle_hidden)
        gauge_row = QHBoxLayout()
        gauge_row.addWidget(self.gauge)
        for button in (self.btn_minus, self.btn_plus, self.btn_hide):
            gauge_row.addWidget(button)
        gauge_row.addStretch(1)

        self.status = QLabel(self)
        self.help = QLabel(
            txt(
                "Change the screen with the buttons only. Every key this window"
                " receives is listed below.",
                "화면은 버튼으로만 바꿉니다. 이 창이 받은 키는 모두 아래에 기록됩니다.",
            ),
            self,
        )
        self.key_list = QListWidget(self)
        self.btn_clear_keys = QPushButton(txt("Clear received keys", "받은 키 지우기"), self)
        self.btn_clear_keys.clicked.connect(self.key_list.clear)
        keys_header = QHBoxLayout()
        keys_header.addWidget(QLabel(txt("Received keys (seconds):", "받은 키 (초):"), self))
        keys_header.addStretch(1)
        keys_header.addWidget(self.btn_clear_keys)

        layout = QVBoxLayout(self)
        layout.addLayout(patch_row)
        layout.addLayout(gauge_row)
        layout.addWidget(self.status)
        layout.addWidget(self.help)
        layout.addLayout(keys_header)
        layout.addWidget(self.key_list)

        # 키는 모두 창이 받는다. 자식이 포커스를 가지면 Space·Enter가 버튼을 누른다.
        for button in (
            *self.patch_buttons,
            self.btn_minus,
            self.btn_plus,
            self.btn_hide,
            self.btn_clear_keys,
        ):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.key_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._render()
        self._restore_position()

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
            f"{i}={txt('on', '켜짐') if on else txt('off', '꺼짐')}"
            for i, on in enumerate(self.state.patches, start=1)
        )
        shown = txt("hidden", "가림") if self.state.gauge_hidden else txt("shown", "보임")
        self.status.setText(
            txt(
                "Patches: {patches}  |  Gauge: {value}/{cells} ({shown})",
                "패치: {patches}  |  게이지: {value}/{cells} ({shown})",
                patches=patches,
                value=self.state.gauge,
                cells=GAUGE_CELLS,
                shown=shown,
            )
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
        if self._log is not None and not self._log.closed:
            self._log.write(log_line(entry) + "\n")
            self._log.flush()

    # -- 창 위치 ------------------------------------------------------------

    def _restore_position(self) -> None:
        if self.state_path is None:
            return
        state = self._read_state()
        pos = StateUtils.parse_slash_int_pair(state.get("pos"))
        # 저장된 위치가 지금 화면 밖이면(모니터 분리 등) 기본 위치에 둔다.
        if pos is not None and any(
            screen.availableGeometry().contains(QPoint(pos[0] + 40, pos[1] + 10))
            for screen in QGuiApplication.screens()
        ):
            self.move(pos[0], pos[1])

    def _read_state(self) -> dict[str, object]:
        assert self.state_path is not None
        try:
            data: object = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in cast(dict[object, object], data).items()}

    def save_position(self) -> None:
        if self.state_path is None:
            return
        pos = self.pos()
        try:
            write_text_atomic(self.state_path, json.dumps({"pos": f"{pos.x()}/{pos.y()}"}))
        except OSError as exc:
            logger.warning(f"Practice screen position save failed: {exc}")

    # -- 좌표 ---------------------------------------------------------------

    def coords_payload(self) -> dict[str, object]:
        """패치 중심과 게이지 칸 중심의 캡처 좌표(E2E 스모크 `parse_coords` 형식)."""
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
        self.save_position()
        if self._log is not None:
            self._log.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.ui.practice_screen",
        description="연습 화면: 색 패치·게이지를 보이고 받은 키를 기록한다.",
        epilog=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--lang", choices=SUPPORTED_LANGUAGES, help="UI 언어")
    parser.add_argument("--log", type=Path, help="키 로그 JSONL 경로")
    parser.add_argument("--coords", type=Path, help="좌표 JSON 경로")
    parser.add_argument("--state", type=Path, help="창 위치를 저장할 JSON 경로")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    set_language(args.lang)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    window = PracticeWindow(args.log, args.coords, args.state)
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
