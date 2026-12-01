"""반자동 E2E 스모크: fixture 창 + 실제 KeystrokeProcessor.

tests/E2E_TESTPLAN.md "실제 실행" 2·3번과 게이지 7번(칸 범위)의 핵심을 반자동으로
확인한다. fixture로 연습 화면(`app/ui/practice_screen.py`)을 띄우고, 실제 캡처 백엔드로 패치·
게이지 색을 보정한 뒤 fixture가 내보낸 좌표로 임시 프로필을 만들어 저장·재로딩하고,
KeystrokeProcessor를 실행하는 동안 fixture 상태를 단계별로 바꾼다. 끝나면 fixture가
기록한 키 로그를 단계별 기대값과 비교해 PASS/FAIL과 근거를 출력한다.

시나리오(`smoke_logic.SCENARIO_STEPS`):
  (a) 패치 1이 기준색일 때만 A
  (b) 같은 그룹: 패치 2·3이 모두 맞으면 위쪽(B)만, 패치 3만 맞으면 아래쪽(C)
  (c) 게이지 ~3칸 조건 동작(G): 4칸이면 없음, 3·0칸이면 G, 가리면 없음
  (d) processor.stop() 뒤에는 모든 조건이 맞는 화면이어도 키가 없음

실제 키를 주입하고 화면을 캡처하므로 로컬 수동 실행 전용이다(unittest가 부르지 않는다).

    uv run -m tests.e2e.smoke [--step-seconds 2.0] [--grace 0.6] [--keep] [--yes]

- macOS: 실행하는 터미널(또는 Python)에 화면 기록·손쉬운 사용 권한이 필요하다.
- 실행 중에는 fixture 창이 앞에 있어야 한다(processor는 대상 PID가 앞에 있을 때만 누른다).
  창이 뒤에 있으면 클릭해 앞으로 가져오라고 안내하고 기다린다.
- 실행 중 키보드·마우스를 쓰지 않는다. 창을 옮기지 않는다.
- 임시 폴더(프로필·키 로그·좌표)는 PASS면 지우고 FAIL이거나 --keep이면 남긴다.
  종료 코드: 0 PASS, 1 FAIL, 2 준비 실패(보정·포커스 등).
"""

from __future__ import annotations

import argparse
import json
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.domain.models import EventModel, UserSettings
from app.engine.processor import KeystrokeProcessor
from app.engine.screen_backend import ScreenBackend, open_screen_backend
from app.platform.system import ProcessUtils
from app.storage.profile_storage import load_profile, save_profile
from app.presenters.practice_screen import (
    PracticeState,
)
from tests.e2e.smoke_logic import (
    AFTER_STOP_STEP,
    CALIBRATION_OFF,
    CALIBRATION_ON,
    END_MARK,
    RGB,
    SCENARIO_STEPS,
    CalibratedColors,
    FixtureCoords,
    Point,
    build_profile,
    calibrate,
    evaluate_steps,
    format_report,
    parse_coords,
    parse_log,
    state_commands,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROFILE_NAME = "E2E Smoke"
PREFLIGHT = """\
KeystrokeSimulator E2E 스모크 — 실제 키 입력을 주입하고 화면을 캡처합니다.
  1. macOS: 이 터미널에 화면 기록·손쉬운 사용 권한이 있어야 합니다.
  2. fixture 창이 뜨면 그 창이 맨 앞에 있어야 합니다(뒤에 있으면 클릭).
  3. 실행 중(약 {seconds:.0f}초)에는 키보드·마우스를 쓰지 말고 창을 옮기지 마세요.
     키는 fixture가 앞에 있을 때만 나가지만, 그 사이 다른 입력이 섞이면 결과가 틀립니다.
"""


class FixtureClient:
    """fixture 프로세스. stdin으로 명령을 보내고 stdout의 ok/error 응답을 기다린다."""

    def __init__(self, log_path: Path, coords_path: Path) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "app.ui.practice_screen",
                "--log",
                str(log_path),
                "--coords",
                str(coords_path),
            ],
            cwd=PROJECT_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._replies: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            if line.startswith(("ok ", "error ")):
                self._replies.put(line.rstrip("\n"))

    def send(self, line: str, timeout: float = 5.0) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        reply = self._replies.get(timeout=timeout)
        if reply != f"ok {line}":
            raise RuntimeError(f"fixture rejected {line!r}: {reply}")

    def set_state(self, state: PracticeState) -> None:
        for line in state_commands(state):
            self.send(line)

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.send("quit", timeout=2.0)
                self.proc.wait(timeout=3.0)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=3.0)


class SetupError(Exception):
    """시나리오를 시작하기 전 준비 단계 실패(종료 코드 2)."""


@dataclass
class _App:
    settings: UserSettings


def wait_for_file(path: Path, client: FixtureClient, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if client.proc.poll() is not None:
            raise SetupError(f"fixture가 종료됐다(코드 {client.proc.returncode})")
        if time.monotonic() > deadline:
            raise SetupError(f"fixture가 좌표 파일을 쓰지 않았다: {path}")
        time.sleep(0.1)


def wait_for_foreground(pid: int, timeout: float) -> None:
    if ProcessUtils.is_process_active(pid):
        return
    print(
        f"fixture 창(PID {pid})을 클릭해 맨 앞으로 가져오세요. 최대 {timeout:.0f}초 기다립니다."
    )
    deadline = time.monotonic() + timeout
    while not ProcessUtils.is_process_active(pid):
        if time.monotonic() > deadline:
            raise SetupError("fixture 창이 앞으로 오지 않았다")
        time.sleep(0.2)


def read_coords(path: Path) -> FixtureCoords:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("on_primary_screen") is False:
        print("주의: fixture 창이 주 모니터 밖에 있다. 캡처는 주 모니터 기준이다.")
    return parse_coords(data)


def _point_groups(points: Sequence[Point]) -> list[dict[str, Any]]:
    """1×1 캡처 그룹(processor의 CaptureGroup과 같은 `rect` 형식)."""
    return [
        {"rect": {"left": x, "top": y, "width": 1, "height": 1}, "events": []}
        for x, y in points
    ]


def _grab(
    backend: ScreenBackend, groups: list[dict[str, Any]], timeout: float
) -> list[RGB]:
    deadline = time.monotonic() + timeout
    while True:
        frames = backend.grab(groups)
        if all(frame is not None for frame in frames):
            colors: list[RGB] = []
            for frame in frames:
                assert frame is not None
                b, g, r = frame.pixel_bgr(0, 0)
                colors.append((r, g, b))
            return colors
        if time.monotonic() > deadline:
            raise SetupError("캡처 프레임을 받지 못했다(화면 기록 권한?)")
        time.sleep(0.1)


def calibrate_colors(client: FixtureClient, coords: FixtureCoords) -> CalibratedColors:
    """실제 캡처 백엔드로 두 상태의 색을 읽어 기준색을 정한다."""
    groups = _point_groups([*coords.patches, *coords.gauge_points])
    backend = open_screen_backend(groups)
    try:
        samples: list[list[RGB]] = []
        for state in (CALIBRATION_ON, CALIBRATION_OFF):
            client.set_state(state)
            time.sleep(0.5)  # 다시 그린 화면이 캡처 스트림에 실릴 시간
            samples.append(_grab(backend, groups, timeout=5.0))
    finally:
        backend.close()
    n = len(coords.patches)
    on, off = samples
    colors, problems = calibrate(on[:n], off[:n], on[n:], off[n:])
    if colors is None:
        raise SetupError("색 보정 실패:\n  " + "\n  ".join(problems))
    return colors


def run_scenarios(
    client: FixtureClient, pid: int, events: list[EventModel], step_seconds: float
) -> list[str]:
    """processor를 돌리며 단계를 진행한다. 앞에서 밀려난 단계 이름을 돌려준다."""
    processor = KeystrokeProcessor(
        _App(UserSettings()), f"e2e-fixture ({pid})", events, {}, threading.Event()
    )
    if len(processor.event_data_list) != len(events):
        raise SetupError(
            f"processor가 이벤트 {len(events)}개 중 "
            f"{len(processor.event_data_list)}개만 로드했다"
        )
    not_front: list[str] = []
    client.set_state(SCENARIO_STEPS[0].state)
    try:
        processor.start()
        for step in SCENARIO_STEPS:
            client.set_state(step.state)
            client.send(f"mark {step.label}")
            print(f"  … {step.label}")
            time.sleep(step_seconds)
            if not ProcessUtils.is_process_active(pid):
                not_front.append(step.label)
    finally:
        processor.stop()
    client.set_state(AFTER_STOP_STEP.state)
    client.send(f"mark {AFTER_STOP_STEP.label}")
    print(f"  … {AFTER_STOP_STEP.label}")
    time.sleep(step_seconds)
    client.send(f"mark {END_MARK}")
    return not_front


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tests.e2e.smoke",
        description="fixture 창과 실제 KeystrokeProcessor로 수동 E2E 스모크를 돌린다.",
        epilog=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--step-seconds",
        type=float,
        default=2.0,
        help="단계마다 기다리는 초 (기본 2.0)",
    )
    parser.add_argument(
        "--grace",
        type=float,
        default=0.6,
        help="상태를 바꾼 직후 세지 않는 초 (기본 0.6)",
    )
    parser.add_argument(
        "--keep", action="store_true", help="PASS여도 임시 폴더를 남긴다"
    )
    parser.add_argument("--yes", action="store_true", help="시작 확인을 묻지 않는다")
    args = parser.parse_args(argv)
    if args.grace >= args.step_seconds:
        parser.error("--grace must be shorter than --step-seconds")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print(PREFLIGHT.format(seconds=(len(SCENARIO_STEPS) + 1) * args.step_seconds + 5))
    if not args.yes:
        try:
            input("Enter로 시작, Ctrl+C로 취소: ")
        except KeyboardInterrupt, EOFError:
            print()
            return 2
    workdir = Path(tempfile.mkdtemp(prefix="ks-e2e-"))
    log_path, coords_path = workdir / "keys.jsonl", workdir / "coords.json"
    client = FixtureClient(log_path, coords_path)
    try:
        wait_for_file(coords_path, client, timeout=15.0)
        coords = read_coords(coords_path)
        wait_for_foreground(coords.pid, timeout=60.0)
        time.sleep(0.5)  # 앞으로 가져오며 옮겼으면 좌표를 다시 쓴다
        coords = read_coords(coords_path)
        colors = calibrate_colors(client, coords)
        profiles_dir = workdir / "profiles"
        save_profile(profiles_dir, build_profile(coords, colors, PROFILE_NAME))
        profile = load_profile(profiles_dir, PROFILE_NAME, migrate=False)
        if profile.load_ignored_invalid_data:
            raise SetupError("저장한 프로필을 다시 읽을 때 무시된 항목이 있다")
        wait_for_foreground(coords.pid, timeout=60.0)
        print("시나리오 실행 중 — 입력하지 마세요.")
        not_front = run_scenarios(
            client, coords.pid, profile.event_list, args.step_seconds
        )
    except (SetupError, RuntimeError, ValueError, OSError, queue.Empty) as exc:
        # fixture 무응답·명령 거부·좌표 형식 오류·파이프 끊김도 준비 실패(2)로 본다.
        print(f"[SETUP FAIL] {type(exc).__name__}: {exc}\n임시 폴더: {workdir}")
        return 2
    except KeyboardInterrupt:
        print(f"\n[중단] 임시 폴더: {workdir}")
        return 2
    finally:
        client.close()

    results = evaluate_steps(
        parse_log(log_path.read_text(encoding="utf-8").splitlines()),
        (*SCENARIO_STEPS, AFTER_STOP_STEP),
        args.grace,
    )
    print("\n".join(format_report(results)))
    if not_front:
        print(f"주의: 이 단계 끝에 fixture가 앞에 없었다: {', '.join(not_front)}")
    passed = all(r.ok for r in results) and not not_front
    print(f"\n결과: {'PASS' if passed else 'FAIL'}")
    if passed and not args.keep:
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print(f"임시 폴더(프로필·키 로그·좌표): {workdir}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
