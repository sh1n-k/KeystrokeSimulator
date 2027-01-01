import asyncio
import os
import platform
import random
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import NotRequired, Protocol, TypedDict

from loguru import logger

from app.domain.gauge import (
    CellState,
    classify_cell,
    drop_detected,
    gauge_cell_points,
    gauge_start_position,
    gauge_value_from_states,
)
from app.domain.hexparty import (
    HEXPARTY_DELTA_WINDOW_MAX_MS,
    HEXPARTY_UNITS,
    HexPartyAction,
    HexPartyCondition,
    HexPartySnapshot,
    Position,
    decode_hexparty_grid,
    hexparty_capture_bounds,
)
from app.domain.models import EventModel, GaugeCondition, ModificationKeys, UserSettings
from app.engine.cycle_decision import decide_cycle, event_execution_signature
from app.engine.hexparty_probe import locate_hexparty_on_screen, probe_hexparty_at
from app.engine.image_frame import ImageFrame, Pixel
from app.engine.modification_keys import ModificationKeyHandler, normalize_key_name
from app.engine.repeated_error_log import RepeatedErrorLog
from app.engine.screen_backend import (
    BACKEND_RETRY_INTERVAL_S as _BACKEND_RETRY_INTERVAL_S,
)
from app.engine.screen_backend import (
    ScreenBackend,
    create_screen_backend,
    open_screen_backend,
)
from app.platform.key_injector import KeySimulator
from app.platform.keys import KeyUtils
from app.platform.system import MonitorUtils, ProcessUtils

Rect = dict[str, int]


class CheckPoint(TypedDict):
    pos: tuple[int, int]
    color: Pixel


class EventData(TypedDict):
    name: str
    mode: str
    invert: bool
    key: str | None
    center_x: int
    center_y: int
    dur: float | None
    rand: float | None
    # 키를 뗀 뒤 다시 누르지 않는 시간(초). 0이면 없음.
    cooldown_s: NotRequired[float]
    exec: bool
    group: str | None
    priority: int
    conds: dict[str, bool]
    gconds: NotRequired[dict[str, GaugeCondition]]
    runtime_toggle_member: bool
    region_w: int
    region_h: int
    rel_x: int
    rel_y: int
    screenless: NotRequired[bool]
    wait: NotRequired[bool]
    ref_img: NotRequired[ImageFrame]
    check_points: NotRequired[list[CheckPoint]]
    ref_bgr: NotRequired[Pixel]
    capture_rect: NotRequired[Rect]
    # 게이지: 칸 중심 좌표(center 기준 상대), 채움 색, 칸 수, 급감 기준
    gauge_points: NotRequired[list[tuple[int, int]]]
    gauge_bgr: NotRequired[Pixel]
    gauge_empty_bgr: NotRequired[Pixel]
    gauge_cells: NotRequired[int]
    gauge_window_s: NotRequired[float]
    gauge_drop_cells: NotRequired[int]
    # HexParty 소스 및 조건/동적 대상 선택
    hp_top_left: NotRequired[Position | None]
    hp_bottom_right: NotRequired[Position | None]
    hp_target_keys: NotRequired[dict[str, str]]
    hp_target_delay_s: NotRequired[float]
    hp_conds: NotRequired[list[HexPartyCondition]]
    hp_action: NotRequired[HexPartyAction | None]
    hp_unit_keys: NotRequired[dict[str, str]]
    hp_selected_unit: NotRequired[str]
    target_key: NotRequired[str | None]
    target_delay_s: NotRequired[float]


# 실행 창 표시용 게이지 값: (이벤트 이름, 칸 수 또는 None, 전체 칸 수)
GaugeReading = tuple[str, int | None, int]
# 실행 창 표시용 HexParty 값: (이벤트 이름, HexPartySnapshot)
HexPartyReading = tuple[str, HexPartySnapshot]


class CaptureGroup(TypedDict):
    rect: Rect
    events: list[EventData]


class AppWithSettings(Protocol):
    settings: UserSettings


def _processor_perf_enabled() -> bool:
    return os.getenv("KEYSIM_PROFILE_PERF") == "1"


def _log_perf(label: str, start: float) -> None:
    if _processor_perf_enabled():
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        print(f"[perf] {label}: {elapsed_ms:.3f}ms")


class KeystrokeProcessor:
    PID_REGEX = re.compile(r"\((\d+)\)")
    # While Pass/mod is held, skip capture but poll often so release leads
    # promptly into a fresh grab/match (not an extra 100ms back-off).
    MOD_ACTIVE_POLL_INTERVAL = 0.02
    TARGET_ALIVE_CHECK_S = 1.0
    # 백엔드가 죽었을 때 다시 여는 최소 간격. 디스플레이 슬립처럼 원인이
    # 지속되는 동안 매 사이클 재시도하지 않도록 한다.
    BACKEND_RETRY_INTERVAL_S = _BACKEND_RETRY_INTERVAL_S

    def __init__(
        self,
        main_app: AppWithSettings,
        target_proc: str,
        events: list[EventModel],
        mod_keys: ModificationKeys,
        term_event: threading.Event,
        *,
        on_target_lost: Callable[[int], None] | None = None,
        on_gauge_values: Callable[[list[GaugeReading]], None] | None = None,
        on_hexparty_values: Callable[[list[HexPartyReading]], None] | None = None,
        on_key_pressed: Callable[[str, str], None] | None = None,
    ) -> None:
        self.main_app = main_app
        # 게이지 값이 바뀔 때 이 스레드에서 부른다(받는 쪽이 메인 스레드로 넘긴다).
        self._on_gauge_values = on_gauge_values
        # HexParty 상태가 바뀔 때 이 스레드에서 부른다.
        self._on_hexparty_values = on_hexparty_values
        # 대상 프로세스가 종료됐을 때 이 스레드에서 부른다(받는 쪽이 메인 스레드로 넘긴다).
        self._on_target_lost = on_target_lost
        # 동작이 키를 눌렀을 때 (이벤트 이름, 키) 로 이 스레드에서 부른다(받는 쪽이 메인 스레드로 넘긴다).
        self._on_key_pressed = on_key_pressed
        self._last_alive_check = 0.0
        self.term_event = term_event
        self.os_type = platform.system()

        # PID Parsing
        match = self.PID_REGEX.search(target_proc)
        self.pid = int(match.group(1)) if match else None

        # Settings (초 단위로 저장)
        s = main_app.settings
        self.delays = (s.delay_between_loop_min / 1000, s.delay_between_loop_max / 1000)
        self.default_press_times = (
            s.key_pressed_time_min / 1000,
            s.key_pressed_time_max / 1000,
        )

        self.sim = KeySimulator(self.os_type)
        # 마우스 동작 값도 키와 같은 이름표·press/release 흐름을 탄다(지원 OS만).
        self.key_codes = {**KeyUtils.get_key_list(), **self.sim.mouse_codes}

        # Thread Safety & State
        self.key_lock = threading.Lock()
        self.state_lock = threading.Lock()

        self.pressed_keys: set[str] = set()
        # Tracks key name → code for force-release on stop.
        self.pressed_key_codes: dict[str, int] = {}
        self.current_states: dict[str, bool] = {}
        self.runtime_toggle_active = False
        self._roi_warn_logged: set[str] = set()
        self._unsupported_key_warned: set[str] = set()
        # 동작 이름 → 다시 누를 수 있는 시각(time.monotonic). 실행 루프에서만 쓴다.
        self._cooldown_until: dict[str, float] = {}
        # (동작 이름, HexParty 유닛) → 대상별 쿨다운 종료 시각(time.monotonic).
        self._hp_unit_cooldown_until: dict[tuple[str, str], float] = {}
        self._init_gauge_state()
        self._init_hexparty_state()

        self.mod_handler = ModificationKeyHandler(
            self.key_codes,
            self.default_press_times,
            mod_keys,
            self.os_type,
            sim=self.sim,
            key_lock=self.key_lock,
            pressed_keys=self.pressed_keys,
            pressed_key_codes=self.pressed_key_codes,
            term_event=self.term_event,
        )

        self.event_data_list: list[EventData] = self._init_event_data(events)
        self.main_capture_groups: list[CaptureGroup] = self._build_capture_groups(
            self.event_data_list
        )

        self._screen_backend: ScreenBackend | None = None
        self._backend_retry_failed = False
        self._last_backend_retry = 0.0
        # term_event는 앱이 재시작할 때 clear한다(simulator_app). 그 사이 이
        # 프로세서가 아직 살아 있으면 되살아나 새 프로세서와 동시에 키를
        # 누르게 되므로, 자기 자신의 종료는 별도로 기억한다.
        self._stopped = threading.Event()
        self._backend_closers: list[threading.Thread] = []
        self.loop = asyncio.new_event_loop()
        self.main_thread = threading.Thread(target=self._run_loop, daemon=True)

    def start(self) -> None:
        logger.info(f"Processor starting... PID: {self.pid}")
        self.main_thread.start()

    def _should_stop(self) -> bool:
        return self._stopped.is_set() or self.term_event.is_set()

    def stop(self) -> None:
        logger.info("Processor stopping...")
        self._stopped.set()
        self.term_event.set()

        if self.main_thread.is_alive():
            self.main_thread.join(timeout=1.0)
            if self.main_thread.is_alive():
                logger.warning(
                    "Processor thread did not stop within timeout; force-releasing keys"
                )
        # 루프가 백엔드 교체 중이었다면 join 타임아웃 뒤에 _screen_backend가
        # 되살아날 수 있다. 스레드가 끝난 뒤 한 번 더 확인한다.
        for _ in range(2):
            backend = getattr(self, "_screen_backend", None)
            if backend is not None:
                # 닫기 실패가 아래 force-release 를 막으면 키가 눌린 채 남는다.
                try:
                    backend.close()
                except Exception as exc:
                    logger.warning(f"Screen backend close failed: {exc}")
                self._screen_backend = None
            if not self.main_thread.is_alive():
                break
            self.main_thread.join(timeout=1.0)
        self._join_backend_closers()
        self._force_release_pressed_keys()

    def _force_release_pressed_keys(self) -> None:
        """Best-effort OS key-up for any keys still tracked as down."""
        with self.key_lock:
            pending = list(self.pressed_key_codes.items())
            self.pressed_key_codes.clear()
            self.pressed_keys.clear()

        failed: dict[str, int] = {}
        for key_name, code in pending:
            try:
                self.sim.release(code)
                logger.debug(f"Force-released key {key_name!r} (code={code})")
            except Exception as exc:
                failed[key_name] = code
                logger.warning(f"Force-release failed for {key_name!r}: {exc}")

        if failed:
            with self.key_lock:
                self.pressed_key_codes.update(failed)
                self.pressed_keys.update(failed)

    def _warn_unsupported_key(self, event_name: str, raw_key: str) -> None:
        if not hasattr(self, "_unsupported_key_warned"):
            self._unsupported_key_warned = set()
        warn_key = f"{event_name}\0{raw_key}"
        if warn_key in self._unsupported_key_warned:
            return
        self._unsupported_key_warned.add(warn_key)
        os_label = getattr(self, "os_type", platform.system())
        logger.warning(
            f"Event '{event_name}': unsupported key {raw_key!r} on {os_label}; "
            "key press will be skipped"
        )

    def _event_key(self, e: EventModel) -> str | None:
        """실행할 키 이름. 대기 동작이거나 키가 없으면 None."""
        if e.wait_action:
            return None
        raw_key = e.key_to_enter
        key = normalize_key_name(self.key_codes, raw_key) if raw_key else None
        if raw_key and raw_key.strip() and key is None:
            self._warn_unsupported_key(e.event_name or "Unknown", raw_key.strip())
        return key

    def _init_event_data(self, raw_events: list[EventModel]) -> list[EventData]:
        events_data: list[EventData] = []

        for e in raw_events:
            if not e.use_event or not e.has_processor_inputs():
                continue

            if e.is_hexparty():
                events_data.append(self._hexparty_event_data(e))
                continue

            if e.is_screenless_input():
                key = self._event_key(e)
                hp_unit_keys = self._normalize_unit_keys(e)
                events_data.append(
                    {
                        "name": e.event_name or "Unknown",
                        "mode": "none",
                        "invert": False,
                        "key": key,
                        "center_x": 0,
                        "center_y": 0,
                        "dur": e.press_duration_ms,
                        "rand": e.randomization_ms,
                        "cooldown_s": self._cooldown_seconds(e),
                        "exec": e.execute_action,
                        "group": e.group_id,
                        "priority": e.priority,
                        "conds": e.conditions,
                        "gconds": e.gauge_conditions,
                        "hp_conds": list(e.hexparty_conditions),
                        "hp_action": e.hexparty_action,
                        "hp_unit_keys": hp_unit_keys,
                        "runtime_toggle_member": bool(e.runtime_toggle_member),
                        "wait": bool(e.wait_action),
                        "region_w": 1,
                        "region_h": 1,
                        "rel_x": 0,
                        "rel_y": 0,
                        "screenless": True,
                    }
                )
                continue

            mode = e.match_mode or "pixel"
            latest_position = e.latest_position
            clicked_position = e.clicked_position
            if latest_position is None or clicked_position is None:
                continue

            if e.is_gauge():
                if gauge := self._gauge_event_data(e):
                    events_data.append(gauge)
                continue

            center_x = latest_position[0] + clicked_position[0]
            center_y = latest_position[1] + clicked_position[1]
            key = self._event_key(e)

            evt_data: EventData = {
                "name": e.event_name or "Unknown",
                "mode": mode,
                "invert": e.invert_match,
                "key": key,
                "center_x": center_x,
                "center_y": center_y,
                "dur": e.press_duration_ms,
                "rand": e.randomization_ms,
                "cooldown_s": self._cooldown_seconds(e),
                "exec": e.execute_action,
                "group": e.group_id,
                "priority": e.priority,
                "conds": e.conditions,
                "gconds": e.gauge_conditions,
                "hp_conds": list(e.hexparty_conditions),
                "hp_action": e.hexparty_action,
                "hp_unit_keys": self._normalize_unit_keys(e),
                "runtime_toggle_member": bool(e.runtime_toggle_member),
                "wait": bool(e.wait_action),
                "region_w": 1,
                "region_h": 1,
                "rel_x": 0,
                "rel_y": 0,
            }

            if evt_data["mode"] == "region":
                r_size = e.region_size
                w, h = r_size if r_size else (20, 20)
                evt_data["region_w"], evt_data["region_h"] = w, h

                if e.held_screenshot:
                    full_img = ImageFrame.from_rgb_image(e.held_screenshot)
                    cx, cy = clicked_position
                    y1, y2 = (
                        max(0, cy - h // 2),
                        min(full_img.height, cy + h // 2 + (h % 2)),
                    )
                    x1, x2 = (
                        max(0, cx - w // 2),
                        min(full_img.width, cx + w // 2 + (w % 2)),
                    )
                    evt_data["ref_img"] = full_img.crop(x1, y1, x2 - x1, y2 - y1)

                    ref_img = evt_data["ref_img"]
                    rh, rw = ref_img.height, ref_img.width
                    if rh > 0 and rw > 0:
                        # Target count (actual may be less after dedup for very small ROIs)
                        n = max(5, min(25, (rw * rh) // 100))
                        cols = max(2, int(n**0.5))
                        rows = max(2, (n + cols - 1) // cols)
                        pts = list(
                            dict.fromkeys(
                                (
                                    int((rw - 1) * c / (cols - 1)),
                                    int((rh - 1) * r / (rows - 1)),
                                )
                                for r in range(rows)
                                for c in range(cols)
                            )
                        )
                        evt_data["check_points"] = [
                            {
                                "pos": (px, py),
                                "color": ref_img.pixel_bgr(px, py),
                            }
                            for px, py in pts
                        ]
                if "check_points" not in evt_data:
                    continue
            else:
                if e.ref_pixel_value is None:
                    continue
                ref_rgb = e.ref_pixel_value[:3]
                evt_data["ref_bgr"] = (
                    int(ref_rgb[2]),
                    int(ref_rgb[1]),
                    int(ref_rgb[0]),
                )

            events_data.append(evt_data)

        return events_data

    @staticmethod
    def _cooldown_seconds(e: EventModel) -> float:
        return max(0, int(e.cooldown_ms or 0)) / 1000.0

    @staticmethod
    def _gauge_event_data(e: EventModel) -> EventData | None:
        """게이지는 상태 전용이다. 조건·키는 쓰지 않고 칸 수만 만든다.

        center는 칸 좌표를 감싸는 사각형의 왼쪽 위이고, region_w/h가 그 크기다.
        """
        start = gauge_start_position(e)
        end = e.gauge_end_position
        if start is None or end is None or e.ref_pixel_value is None:
            return None
        cells = int(e.gauge_cells)
        points = gauge_cell_points(start, end, cells)
        left = min(x for x, _ in points)
        top = min(y for _, y in points)
        ref_rgb = e.ref_pixel_value[:3]
        data: EventData = {
            "name": e.event_name or "Unknown",
            "mode": "gauge",
            "invert": False,
            "key": None,
            "center_x": left,
            "center_y": top,
            "dur": None,
            "rand": None,
            "exec": False,
            "group": None,
            "priority": e.priority,
            "conds": {},
            "gconds": {},
            "runtime_toggle_member": False,
            "wait": False,
            "region_w": max(x for x, _ in points) - left + 1,
            "region_h": max(y for _, y in points) - top + 1,
            "rel_x": 0,
            "rel_y": 0,
            "gauge_points": [(x - left, y - top) for x, y in points],
            "gauge_bgr": (int(ref_rgb[2]), int(ref_rgb[1]), int(ref_rgb[0])),
            "gauge_cells": cells,
            "gauge_window_s": max(0, int(e.gauge_drop_window_ms)) / 1000.0,
            "gauge_drop_cells": int(e.gauge_drop_cells),
        }
        empty = e.gauge_empty_value
        if empty is not None and len(empty) >= 3:
            data["gauge_empty_bgr"] = (int(empty[2]), int(empty[1]), int(empty[0]))
        return data

    # ------------------------------------------------------------------
    # 게이지 상태. 값 읽기는 캡처 그룹 평가 중에 모아 두고, 사이클 전체를
    # 읽었을 때만 반영한다(못 읽은 사이클은 건너뛴다).
    # ------------------------------------------------------------------

    def _init_gauge_state(self) -> None:
        self.gauge_values: dict[str, int | None] = {}
        self.gauge_dropping: dict[str, bool] = {}
        self._gauge_history: dict[str, deque[tuple[float, int]]] = {}
        self._gauge_pending: dict[str, int | None] = {}
        self._gauge_emitted: list[GaugeReading] | None = None

    def _read_gauge(self, img: ImageFrame, evt: EventData) -> int | None:
        """칠해진 칸 수. 칸 좌표가 캡처 밖이거나, 빈 칸 색을 지정했는데 둘 다 아닌
        칸이 있거나, 연속이 깨지면 None."""
        bgr = evt.get("gauge_bgr")
        points = evt.get("gauge_points")
        if bgr is None or not points:
            return None
        empty = evt.get("gauge_empty_bgr")
        states: list[CellState] = []
        for dx, dy in points:
            x, y = evt["rel_x"] + dx, evt["rel_y"] + dy
            if not (0 <= x < img.width and 0 <= y < img.height):
                return None
            states.append(classify_cell(img.pixel_bgr(x, y), bgr, empty))
        return gauge_value_from_states(states)

    def _commit_gauge_readings(self, now: float) -> None:
        pending, self._gauge_pending = self._gauge_pending, {}
        gauges = {
            evt["name"]: evt
            for evt in self.event_data_list
            if evt.get("mode") == "gauge"
        }
        if not gauges:
            return
        for name, value in pending.items():
            evt = gauges.get(name)
            if evt is None:
                continue
            self.gauge_values[name] = value
            if value is None:
                # 알 수 없는 프레임은 기록에 넣지 않는다.
                self.gauge_dropping[name] = False
                continue
            history = self._gauge_history.setdefault(name, deque())
            history.append((now, value))
            window_start = now - evt.get("gauge_window_s", 0.0)
            while history and history[0][0] < window_start:
                history.popleft()
            self.gauge_dropping[name] = drop_detected(
                (v for _, v in history), value, evt.get("gauge_drop_cells", 0)
            )
        self._emit_gauge_values(gauges)

    def _emit_gauge_values(self, gauges: dict[str, EventData]) -> None:
        if self._on_gauge_values is None:
            return
        readings: list[GaugeReading] = [
            (name, self.gauge_values.get(name), evt.get("gauge_cells", 0))
            for name, evt in gauges.items()
        ]
        if readings == self._gauge_emitted:
            return
        self._gauge_emitted = readings
        try:
            self._on_gauge_values(readings)
        except Exception as exc:
            logger.debug(f"Gauge value callback failed: {exc}")

    def _normalize_unit_keys(self, e: EventModel) -> dict[str, str]:
        if e.hexparty_action is None:
            return {}
        out: dict[str, str] = {}
        for unit, raw_key in e.hexparty_action.unit_key_map().items():
            norm = normalize_key_name(self.key_codes, raw_key)
            if norm is not None:
                out[unit] = norm
            elif raw_key.strip():
                self._warn_unsupported_key(e.event_name or "Unknown", raw_key.strip())
        return out

    def _hexparty_event_data(self, e: EventModel) -> EventData:
        top_left: Position | None = None
        if e.latest_position is not None and e.clicked_position is not None:
            top_left = (
                e.latest_position[0] + e.clicked_position[0],
                e.latest_position[1] + e.clicked_position[1],
            )
        bottom_right = e.hexparty_end_position
        if top_left is not None and bottom_right is not None:
            left, top, width, height = hexparty_capture_bounds(
                top_left, bottom_right, include_power=True
            )
        else:
            left, top, width, height = 0, 0, 1, 1
        target_keys: dict[str, str] = {}
        for unit, raw_key in (e.hexparty_target_keys or {}).items():
            if unit not in HEXPARTY_UNITS or not raw_key:
                continue
            norm = normalize_key_name(self.key_codes, raw_key)
            if norm is not None:
                target_keys[unit] = norm
        return {
            "name": e.event_name or "Unknown",
            "mode": "hexparty",
            "invert": False,
            "key": None,
            "center_x": left,
            "center_y": top,
            "dur": None,
            "rand": None,
            "exec": False,
            "group": None,
            "priority": e.priority,
            "conds": {},
            "gconds": {},
            "runtime_toggle_member": False,
            "wait": False,
            "region_w": width,
            "region_h": height,
            "rel_x": 0,
            "rel_y": 0,
            "hp_top_left": top_left,
            "hp_bottom_right": bottom_right,
            "hp_target_keys": target_keys,
            "hp_target_delay_s": max(0, int(e.hexparty_target_delay_ms or 0)) / 1000.0,
        }

    # ------------------------------------------------------------------
    # HexParty 상태. 캡처 그룹 평가 중에 모아 두고 사이클 완료 시 반영한다.
    # ------------------------------------------------------------------

    def _init_hexparty_state(self) -> None:
        self.hexparty_snapshots: dict[str, HexPartySnapshot] = {}
        self._hexparty_history: dict[str, dict[tuple[str, str], deque[tuple[float, int]]]] = {}
        self._hexparty_pending: dict[str, HexPartySnapshot] = {}
        self._hexparty_emitted: list[HexPartyReading] | None = None

    def _ensure_hexparty_located(self) -> None:
        """실행 시작 시 HexParty 좌표가 없거나 마커가 맞지 않으면 1회 전체 화면 자동 탐색."""
        hp_events = [
            evt for evt in self.event_data_list if evt.get("mode") == "hexparty"
        ]
        if not hp_events:
            return
        bounds = MonitorUtils.get_primary_size()
        changed = False
        cached_locate: tuple[Position, Position] | None = None
        locate_attempted = False
        for evt in hp_events:
            tl = evt.get("hp_top_left")
            br = evt.get("hp_bottom_right")
            if tl is not None and br is not None:
                check = probe_hexparty_at(tl, br, bounds, timeout_s=0.6)
                if check.ok:
                    continue
            if not locate_attempted:
                locate_attempted = True
                res = locate_hexparty_on_screen(bounds, timeout_s=1.0)
                if res.ok and res.top_left is not None and res.bottom_right is not None:
                    cached_locate = (res.top_left, res.bottom_right)
            if cached_locate is not None:
                new_tl, new_br = cached_locate
                left, top, width, height = hexparty_capture_bounds(
                    new_tl, new_br, include_power=True
                )
                evt["hp_top_left"] = new_tl
                evt["hp_bottom_right"] = new_br
                evt["center_x"] = left
                evt["center_y"] = top
                evt["region_w"] = width
                evt["region_h"] = height
                changed = True
                logger.info(
                    f"HexParty '{evt['name']}' auto-located at {new_tl}..{new_br}"
                )
            else:
                logger.warning(
                    f"HexParty '{evt['name']}' sync marker not found at start"
                )
        if changed:
            self.main_capture_groups = self._build_capture_groups(self.event_data_list)

    def _read_hexparty(self, img: ImageFrame, evt: EventData) -> HexPartySnapshot:
        tl = evt.get("hp_top_left")
        br = evt.get("hp_bottom_right")
        if tl is None or br is None:
            return HexPartySnapshot(valid=False)
        origin_x = evt["center_x"] - evt["rel_x"]
        origin_y = evt["center_y"] - evt["rel_y"]
        w, h = img.width, img.height

        def sample(x: int, y: int) -> tuple[int, int, int] | None:
            rx, ry = x - origin_x, y - origin_y
            if not (0 <= rx < w and 0 <= ry < h):
                return None
            b, g, r = img.pixel_bgr(rx, ry)
            return (r, g, b)

        return decode_hexparty_grid(sample, tl, br)

    def _commit_hexparty_readings(self, now: float) -> None:
        if not hasattr(self, "_hexparty_pending"):
            return
        pending, self._hexparty_pending = self._hexparty_pending, {}
        sources = {
            evt["name"]: evt
            for evt in self.event_data_list
            if evt.get("mode") == "hexparty"
        }
        if not sources:
            return
        max_window_s = HEXPARTY_DELTA_WINDOW_MAX_MS / 1000.0
        for name, snap in pending.items():
            if name not in sources:
                continue
            self.hexparty_snapshots[name] = snap
            if not snap.valid:
                continue
            src_hist = self._hexparty_history.setdefault(name, {})
            for unit, reading in snap.units.items():
                if reading.status in ("dead", "absent"):
                    src_hist.pop((unit, "health"), None)
                    src_hist.pop((unit, "power"), None)
                    continue
                if reading.status != "ok":
                    continue
                for metric, val in (
                    ("health", reading.hp_pct),
                    ("power", reading.mp_pct),
                ):
                    if val is None:
                        continue
                    hist = src_hist.setdefault((unit, metric), deque())
                    hist.append((now, val))
                    cutoff = now - max_window_s
                    while hist and hist[0][0] < cutoff:
                        hist.popleft()
        self._emit_hexparty_values(sources)

    def _emit_hexparty_values(self, sources: dict[str, EventData]) -> None:
        if self._on_hexparty_values is None:
            return
        readings: list[HexPartyReading] = [
            (
                name,
                self.hexparty_snapshots.get(name, HexPartySnapshot(valid=False)),
            )
            for name in sources
        ]
        if readings == self._hexparty_emitted:
            return
        self._hexparty_emitted = readings
        try:
            self._on_hexparty_values(readings)
        except Exception as exc:
            logger.debug(f"HexParty value callback failed: {exc}")

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._process_main())
        except Exception as e:
            logger.error(f"Main loop crashed: {e}")
        finally:
            self.loop.close()

    async def _process_main(self) -> None:
        if not self.event_data_list:
            return

        last_proc_check_time = 0
        is_proc_active_cached = True
        proc_check_interval = 0.3
        self._ensure_hexparty_located()
        backend = open_screen_backend(self.main_capture_groups)
        self._screen_backend = backend
        mod_errors = RepeatedErrorLog("Modifier key handling failed")
        capture_errors = RepeatedErrorLog("Capture failed")
        try:
            while not self._should_stop():
                current_time = time.monotonic()
                if self.pid and (
                    current_time - last_proc_check_time > proc_check_interval
                ):
                    is_proc_active_cached = ProcessUtils.is_process_active(self.pid)
                    last_proc_check_time = current_time
                    if not is_proc_active_cached:
                        self._check_target_alive(current_time)
                        await asyncio.sleep(0.5)
                        continue

                if self.pid and not is_proc_active_cached:
                    await asyncio.sleep(0.1)
                    continue

                try:
                    mod_active = await self.mod_handler.check_and_process()
                except Exception as e:
                    # 수정키 처리 실패로 실행 루프 전체가 조용히 끝나지 않게 한다.
                    # 수정키가 눌렸는지 모르는 사이클에는 키를 누르지 않고 건너뛴다.
                    mod_errors.failed(e, current_time)
                    await asyncio.sleep(random.uniform(*self.delays))
                    continue
                mod_errors.succeeded(current_time)
                if mod_active:
                    await asyncio.sleep(self.MOD_ACTIVE_POLL_INTERVAL)
                    continue

                try:
                    cycle_started = time.perf_counter()
                    if backend.is_dead():
                        backend = self._replace_dead_backend(backend)
                    local_match_states = self._capture_match_states(backend)
                    if local_match_states is not None:
                        await self._apply_local_match_states(local_match_states)
                    _log_perf("processor_main_cycle", cycle_started)
                    capture_errors.succeeded(current_time)
                except Exception as e:
                    capture_errors.failed(e, current_time)

                await asyncio.sleep(random.uniform(*self.delays))
        finally:
            mod_errors.flush()
            capture_errors.flush()
            backend.close()
            if self._screen_backend is backend:
                self._screen_backend = None
            self._join_backend_closers()

    def _check_target_alive(self, now: float) -> None:
        """대상이 앞에 없을 때, 종료됐으면 알린다. 재시작을 기다리는 동안 반복한다."""
        pid = self.pid
        if (
            pid is None
            or self._on_target_lost is None
            or now - self._last_alive_check < self.TARGET_ALIVE_CHECK_S
        ):
            return
        self._last_alive_check = now
        try:
            if not ProcessUtils.is_process_alive(pid):
                self._on_target_lost(pid)
        except Exception as exc:
            # 실행 루프를 죽이지 않는다. 따라가기만 못 할 뿐이다.
            logger.debug(f"Target alive check failed for pid {pid}: {exc}")

    @staticmethod
    def _clamp_to_screen(rect: Rect, screen_w: int, screen_h: int) -> Rect | None:
        """화면 안으로 잘라낸 캡처 영역. 완전히 벗어나면 None."""
        left = max(0, rect["left"])
        top = max(0, rect["top"])
        right = min(screen_w, rect["left"] + rect["width"])
        bottom = min(screen_h, rect["top"] + rect["height"])
        if right - left < 1 or bottom - top < 1:
            return None
        return {
            "left": left,
            "top": top,
            "width": right - left,
            "height": bottom - top,
        }

    @staticmethod
    def _rect_area(rect: Rect) -> int:
        return max(1, rect["width"]) * max(1, rect["height"])

    @staticmethod
    def _merge_rects(rect_a: Rect, rect_b: Rect) -> Rect:
        left = min(rect_a["left"], rect_b["left"])
        top = min(rect_a["top"], rect_b["top"])
        right = max(rect_a["left"] + rect_a["width"], rect_b["left"] + rect_b["width"])
        bottom = max(rect_a["top"] + rect_a["height"], rect_b["top"] + rect_b["height"])
        return {
            "left": left,
            "top": top,
            "width": max(1, right - left),
            "height": max(1, bottom - top),
        }

    def _assign_group_relative_coords(self, group: CaptureGroup) -> None:
        rect = group["rect"]
        for evt in group["events"]:
            evt["rel_x"] = evt["center_x"] - rect["left"]
            evt["rel_y"] = evt["center_y"] - rect["top"]

    def _build_capture_groups(self, events_data: list[EventData]) -> list[CaptureGroup]:
        if not events_data:
            return []

        max_group_area = 250_000
        max_gap = 160
        sorted_events = sorted(
            events_data,
            key=lambda evt: (evt["center_x"], evt["center_y"], evt.get("name", "")),
        )
        groups: list[CaptureGroup] = []

        # 화면 밖 영역을 거부하는 것은 SCStream 제약이다. mss 는 전역 좌표를
        # 그대로 잡으므로 Windows 에서는 손대지 않는다.
        bounds = (
            MonitorUtils.get_primary_size() if self.os_type == "Darwin" else None
        )
        for evt in sorted_events:
            if evt.get("screenless"):
                continue
            if evt.get("mode") == "hexparty" and (
                evt.get("hp_top_left") is None or evt.get("hp_bottom_right") is None
            ):
                continue
            clamped = (
                self._clamp_to_screen(self._build_capture_rect(evt), *bounds)
                if bounds
                else self._build_capture_rect(evt)
            )
            if clamped is None:
                # 화면 밖 좌표를 그대로 캡처 영역에 넣으면 스트림이 아예 열리지
                # 않아 프로필 전체가 무매칭이 된다. 해당 이벤트만 뺀다.
                size = f"{bounds[0]}x{bounds[1]}" if bounds else "screen"
                logger.warning(
                    f"Event '{evt.get('name', '?')}': capture point is outside the "
                    f"screen ({size}); event will never match"
                )
                continue
            evt_rect = clamped
            evt["capture_rect"] = evt_rect
            if not groups:
                groups.append({"rect": evt_rect.copy(), "events": [evt]})
                continue

            current = groups[-1]
            current_rect = current["rect"]
            merged = self._merge_rects(current_rect, evt_rect)
            gap_x = max(
                evt_rect["left"] - (current_rect["left"] + current_rect["width"]),
                current_rect["left"] - (evt_rect["left"] + evt_rect["width"]),
                0,
            )
            gap_y = max(
                evt_rect["top"] - (current_rect["top"] + current_rect["height"]),
                current_rect["top"] - (evt_rect["top"] + evt_rect["height"]),
                0,
            )
            merged_area = self._rect_area(merged)
            if merged_area > max_group_area or gap_x > max_gap or gap_y > max_gap:
                groups.append({"rect": evt_rect.copy(), "events": [evt]})
                continue

            current["rect"] = merged
            current["events"].append(evt)

        for group in groups:
            self._assign_group_relative_coords(group)
        return groups

    def set_runtime_toggle_active(self, active: bool) -> bool:
        active = bool(active)
        with self.state_lock:
            self.runtime_toggle_active = active
            if not active:
                for evt in self.event_data_list:
                    if evt.get("runtime_toggle_member"):
                        self.current_states[evt["name"]] = False
        return active

    def _state_snapshot(self) -> tuple[dict[str, bool], bool]:
        """판정에 넘길 이전 상태와 runtime toggle 활성 여부(lock 안에서 뜬 복사본)."""
        with self.state_lock:
            return dict(self.current_states), bool(self.runtime_toggle_active)

    def _join_backend_closers(self) -> None:
        """교체 직후 중지하면 이전 스트림이 정리되기 전에 끝날 수 있다."""
        for closer in getattr(self, "_backend_closers", []):
            closer.join(timeout=2.5)
        self._backend_closers = []

    def _replace_dead_backend(self, backend: ScreenBackend) -> ScreenBackend:
        """죽은 백엔드를 다시 연다. 그대로 두면 조용히 무매칭이 된다.

        macOS에서는 mss로 내려가지 않는다. 픽셀값이 달라 기준색과 맞지 않아
        강등이 곧 무매칭이기 때문이다. 원인이 사라질 때까지 계속 다시 연다.
        """
        if self._should_stop():
            # 종료 중에는 새 스트림을 열지 않는다. stop()이 이미 정리를 끝낸
            # 뒤에 백엔드가 되살아나면 스트림이 정리되지 않은 채 남는다.
            return backend
        now = time.monotonic()
        if now - self._last_backend_retry < self.BACKEND_RETRY_INTERVAL_S:
            return backend
        try:
            replacement = create_screen_backend(self.main_capture_groups)
            replacement.open()
        except Exception as exc:
            # 다음 주기에 다시 시도하되 로그는 한 번만 남긴다.
            if not self._backend_retry_failed:
                self._backend_retry_failed = True
                logger.error(f"Screen backend restart failed: {exc}")
            return backend
        finally:
            # 실패 경로가 수 초 걸릴 수 있다. 간격은 시도가 '끝난' 뒤부터
            # 세야 루프가 open() 안에 갇히지 않는다.
            self._last_backend_retry = time.monotonic()
        if self._should_stop():
            # 여는 동안 중지됐다. stop()이 이미 정리를 끝냈을 수 있으므로
            # 새 백엔드를 남기지 않는다.
            replacement.close()
            return backend
        # 죽은 백엔드의 close()는 스트림 스레드 조인으로 최대 2초가 걸린다.
        # 실행 루프를 그동안 멈춰 세우지 않도록 분리한다. 여기서 이전 closer를
        # 기다리면(join) 연속 교체 때 루프가 멈춰 눌린 키가 늘어지므로,
        # 끝난 것만 걷어내고 정리는 중지 시점에 몰아서 한다.
        self._backend_closers = [
            closer for closer in self._backend_closers if closer.is_alive()
        ]
        closer = threading.Thread(target=backend.close, daemon=True)
        self._backend_closers.append(closer)
        closer.start()
        logger.warning("Screen backend stopped; restarted")
        self._backend_retry_failed = False
        self._screen_backend = replacement
        return replacement

    def _capture_match_states(self, backend: ScreenBackend) -> dict[str, bool] | None:
        """캡처가 온전한 사이클의 매칭 상태. 한 그룹이라도 못 읽으면 None."""
        local_match_states: dict[str, bool] = {}
        self._gauge_pending = {}
        self._hexparty_pending = {}
        frames = backend.grab(self.main_capture_groups)
        for group, img in zip(self.main_capture_groups, frames, strict=True):
            if img is None:
                # 못 읽은 화면을 '불일치'로 단정하면 부정 조건(conds=False)이
                # 참이 되어 screenless 이벤트의 키가 잘못 나간다.
                self._gauge_pending = {}
                self._hexparty_pending = {}
                return None
            local_match_states.update(
                self._evaluate_capture_group(img, group["events"])
            )
        return local_match_states

    def _evaluate_capture_group(
        self, img: ImageFrame, events: list[EventData]
    ) -> dict[str, bool]:
        local_match_states: dict[str, bool] = {}
        for evt in events:
            if evt.get("mode") == "gauge":
                value = self._read_gauge(img, evt)
                self._gauge_pending[evt["name"]] = value
                local_match_states[evt["name"]] = value is not None
                continue
            if evt.get("mode") == "hexparty":
                snap = self._read_hexparty(img, evt)
                self._hexparty_pending[evt["name"]] = snap
                local_match_states[evt["name"]] = snap.valid
                continue
            local_match_states[evt["name"]] = self._check_match(img, evt)
        return local_match_states

    async def _apply_local_match_states(
        self, local_match_states: dict[str, bool]
    ) -> None:
        now = time.monotonic()
        self._commit_gauge_readings(now)
        self._commit_hexparty_readings(now)
        base_states, runtime_toggle_active = self._state_snapshot()
        cooling = {
            name for name, until in self._cooldown_until.items() if until > now
        }
        hp_unit_cooling: dict[str, set[str]] = {}
        unit_cooldowns: dict[tuple[str, str], float] = getattr(
            self, "_hp_unit_cooldown_until", {}
        )
        for (evt_name, unit), until in unit_cooldowns.items():
            if until > now:
                hp_unit_cooling.setdefault(evt_name, set()).add(unit)
        local_states, final_events = decide_cycle(
            self.event_data_list,
            local_match_states,
            base_states,
            runtime_toggle_active=runtime_toggle_active,
            gauge_values=self.gauge_values,
            gauge_dropping=self.gauge_dropping,
            cooling=cooling,
            hexparty_snapshots=getattr(self, "hexparty_snapshots", {}),
            hexparty_histories=getattr(self, "_hexparty_history", {}),
            hexparty_unit_cooling=hp_unit_cooling,
            now=now,
        )

        with self.state_lock:
            self.current_states.update(local_states)

        # 키 입력 실행
        tasks = [
            self._press_key_async(evt, local_states)
            for evt in final_events
            if not self.term_event.is_set()
        ]

        if tasks:
            await asyncio.gather(*tasks)

    def _build_capture_rect(self, evt: EventData) -> Rect:
        """이벤트에 대한 캡처 영역 생성"""
        cx, cy = evt["center_x"], evt["center_y"]
        if evt["mode"] in ("gauge", "hexparty"):
            return {
                "top": cy,
                "left": cx,
                "width": evt["region_w"],
                "height": evt["region_h"],
            }
        if evt["mode"] == "region":
            w, h = evt["region_w"], evt["region_h"]
            return {"top": cy - h // 2, "left": cx - w // 2, "width": w, "height": h}
        return {"top": cy, "left": cx, "width": 1, "height": 1}

    def _extract_roi(self, img: ImageFrame, evt: EventData) -> ImageFrame | None:
        """이미지에서 관심 영역(ROI) 추출"""
        w, h = evt["region_w"], evt["region_h"]
        x, y = evt["rel_x"] - w // 2, evt["rel_y"] - h // 2

        # 경계 검사
        if x < 0 or y < 0 or x + w > img.width or y + h > img.height:
            name = evt.get("name", "?")
            if not hasattr(self, "_roi_warn_logged"):
                self._roi_warn_logged = set()
            if name not in self._roi_warn_logged:
                self._roi_warn_logged.add(name)
                logger.warning(
                    f"Event '{name}': ROI extraction failed — "
                    f"region_size({w}×{h}) exceeds capture area "
                    f"({img.width}×{img.height}). Matching will always return False."
                )
            return None

        return img.crop(x, y, w, h)

    def _check_match(self, img: ImageFrame, evt: EventData) -> bool:
        if evt.get("screenless"):
            return True
        matched = False
        evaluated = False
        try:
            if evt["mode"] == "region":
                check_points = evt.get("check_points")
                if not check_points:
                    return False
                roi = self._extract_roi(img, evt)
                if roi is None:
                    return False

                # 체크포인트 검증
                for pt in check_points:
                    px, py = pt["pos"]
                    if py >= roi.height or px >= roi.width:
                        continue
                    # 색상 비교
                    if roi.pixel_bgr(px, py) != pt["color"]:
                        matched = False
                        evaluated = True
                        break
                else:
                    matched = True
                    evaluated = True
            else:
                ref_bgr = evt.get("ref_bgr")
                if ref_bgr is None:
                    return False
                # 픽셀 모드
                py, px = evt["rel_y"], evt["rel_x"]
                if py >= img.height or px >= img.width:
                    return False
                pixel = img.pixel_bgr(px, py)
                matched = pixel == ref_bgr
                evaluated = True
        except Exception:
            return False
        if evt.get("invert") and evaluated:
            return not matched
        return matched

    def _calculate_press_duration(self, evt: EventData) -> float:
        """목표 키 누름 지속 시간 계산 (초 단위)"""
        duration_ms = evt["dur"]
        randomization_ms = evt["rand"]
        duration = (
            duration_ms / 1000.0
            if duration_ms
            else random.uniform(*self.default_press_times)
        )
        if randomization_ms:
            duration += (
                random.uniform(-randomization_ms, randomization_ms) / 1000.0
            )
        return max(0.05, duration)

    def _snapshot_condition_states(
        self, evt: EventData, state_snapshot: dict[str, bool] | None = None
    ) -> dict[str, bool]:
        conds = evt.get("conds", {})
        if not conds:
            return {}

        if state_snapshot is not None:
            return {
                cond_name: bool(state_snapshot.get(cond_name, False))
                for cond_name in conds
            }

        with self.state_lock:
            return {
                cond_name: bool(self.current_states.get(cond_name, False))
                for cond_name in conds
            }

    @staticmethod
    def _format_condition_states(
        evt: EventData, condition_states: dict[str, bool] | None = None
    ) -> str:
        conds = evt.get("conds", {})
        if not conds:
            return ""

        states = condition_states or {}
        parts = [
            f"{cond_name}={bool(states.get(cond_name, False))}"
            for cond_name in conds
        ]
        return f" conds[{', '.join(parts)}]"

    def _log_key_execution(
        self,
        mode: str,
        evt: EventData,
        target_duration: float,
        state_snapshot: dict[str, bool] | None = None,
    ) -> None:
        condition_states = self._snapshot_condition_states(evt, state_snapshot)
        cond_suffix = self._format_condition_states(evt, condition_states)
        logger.debug(
            f"{mode} Key Pressed: {evt['key']} Evt: '{evt['name']}' "
            f"(Duration: {target_duration:.3f}s){cond_suffix}"
        )

    async def _wait_until_async(
        self, end_time: float, check_interval: float = 0.02
    ) -> None:
        """time.monotonic() 기준 종료 시각까지 비동기 대기"""
        while time.monotonic() < end_time and not self.term_event.is_set():
            remaining = end_time - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(check_interval, remaining))

    async def _tap_single_key(
        self,
        key: str,
        duration_s: float,
        *,
        emit_name: str | None = None,
        emit_label: str | None = None,
    ) -> bool:
        code = self.key_codes.get(key)
        if code is None:
            return False
        with self.key_lock:
            if key in self.pressed_keys:
                return False
            self.pressed_keys.add(key)
            self.pressed_key_codes[key] = code

        down = False
        release_failed = False
        try:
            self.sim.press(code)
            down = True
            if emit_name is not None:
                self._emit_key_pressed(emit_name, emit_label or key)
            await self._wait_until_async(time.monotonic() + duration_s)
        finally:
            if down:
                try:
                    self.sim.release(code)
                except Exception as exc:
                    release_failed = True
                    logger.warning(f"Key release failed for {key!r}: {exc}")
            with self.key_lock:
                if release_failed:
                    self.pressed_keys.add(key)
                    self.pressed_key_codes[key] = code
                else:
                    self.pressed_keys.discard(key)
                    self.pressed_key_codes.pop(key, None)
        return down

    async def _press_key_async(
        self, evt: EventData, state_snapshot: dict[str, bool] | None = None
    ) -> None:
        """비동기 키 입력 실행 (메인 루프용). target_key가 있으면 2단계 원자 실행."""
        if self.term_event.is_set():
            return

        key = evt["key"]
        if not key:
            if evt.get("wait"):
                # 그룹 선택은 이미 끝났다. 아래 동작 대신 이번 루프를 비운다.
                logger.debug(f"Wait Evt: '{evt['name']}' (no key pressed)")
            return

        target_key = evt.get("target_key")
        target_duration = self._calculate_press_duration(evt)
        if target_key:
            t_dur = min(target_duration, 0.06)
            t_down = await self._tap_single_key(target_key, t_dur)
            if not t_down or self.term_event.is_set():
                return
            delay_s = max(0.0, float(evt.get("target_delay_s", 0.04)))
            if delay_s > 0:
                await self._wait_until_async(time.monotonic() + delay_s)
            if self.term_event.is_set():
                return
            down = await self._tap_single_key(
                key,
                target_duration,
                emit_name=evt["name"],
                emit_label=f"{target_key} → {key}",
            )
        else:
            down = await self._tap_single_key(
                key, target_duration, emit_name=evt["name"], emit_label=key
            )

        if down:
            self._log_key_execution("Async", evt, target_duration, state_snapshot)
            cooldown_s = evt.get("cooldown_s", 0.0)
            if cooldown_s > 0:
                self._start_cooldown(evt, cooldown_s)
            hp_action = evt.get("hp_action")
            selected_unit = evt.get("hp_selected_unit")
            if (
                hp_action is not None
                and hp_action.unit_cooldown_ms > 0
                and selected_unit
            ):
                unit_cooldowns = getattr(self, "_hp_unit_cooldown_until", None)
                if unit_cooldowns is None:
                    unit_cooldowns = {}
                    self._hp_unit_cooldown_until = unit_cooldowns
                unit_cooldowns[(evt["name"], selected_unit)] = (
                    time.monotonic() + hp_action.unit_cooldown_ms / 1000.0
                )

    def _emit_key_pressed(self, name: str, key: str) -> None:
        callback = self._on_key_pressed
        if callback is None:
            return
        try:
            callback(name, key)
        except Exception as exc:
            logger.debug(f"Key pressed callback failed: {exc}")

    def _start_cooldown(self, evt: EventData, cooldown_s: float) -> None:
        """키를 뗀 시점부터 센다. 실행 중복 제거로 함께 묶이는 같은 입력의
        동작도 같이 쉬게 해, 쿨다운 동안 그 동작이 대신 누르지 않게 한다."""
        until = time.monotonic() + cooldown_s
        signature = event_execution_signature(evt)
        for other in self.event_data_list:
            if event_execution_signature(other) == signature:
                self._cooldown_until[other["name"]] = until
        self._cooldown_until[evt["name"]] = until
