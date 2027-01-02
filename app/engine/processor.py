import asyncio
import os
import platform
import random
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Protocol

from loguru import logger

from app.domain.gauge import drop_detected
from app.domain.glance_strip import (
    GlanceStripSnapshot,
    glance_strip_capture_bounds,
)
from app.domain.hexparty import HEXPARTY_DELTA_WINDOW_MAX_MS, HexPartySnapshot
from app.domain.models import EventModel, ModificationKeys, UserSettings
from app.engine.cycle_decision import decide_cycle, event_execution_signature
from app.engine.event_compiler import (
    CaptureGroup,
    CheckPoint,
    EventData,
    GaugeReading,
    HexPartyReading,
    Rect,
    build_capture_groups,
    build_capture_rect,
    build_gauge_event_data,
    build_hexparty_event_data,
    clamp_to_screen,
    compile_events,
    cooldown_seconds,
    normalize_unit_keys,
)
from app.engine.glance_strip_probe import (
    locate_glance_strip_on_screen,
    probe_glance_strip_at,
)
from app.engine.hexparty_probe import locate_hexparty_on_screen, probe_hexparty_at
from app.engine.image_frame import ImageFrame
from app.engine.modification_keys import ModificationKeyHandler
from app.engine.repeated_error_log import RepeatedErrorLog
from app.engine.screen_backend import (
    BACKEND_RETRY_INTERVAL_S as _BACKEND_RETRY_INTERVAL_S,
)
from app.engine.screen_backend import (
    ScreenBackend,
    create_screen_backend,
    open_screen_backend,
)
from app.engine.screen_matcher import (
    check_event_match,
    extract_roi,
    read_gauge_frame,
    read_glance_strip_frame,
    read_hexparty_frame,
)
from app.platform.key_injector import KeySimulator
from app.platform.keys import KeyUtils
from app.platform.system import MonitorUtils, ProcessUtils

# Re-exported for callers importing engine data contracts from processor.
__all__ = [
    "AppWithSettings",
    "CaptureGroup",
    "CheckPoint",
    "EventData",
    "GaugeReading",
    "HexPartyReading",
    "KeystrokeProcessor",
    "Rect",
]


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
    MOD_ACTIVE_POLL_INTERVAL = 0.02
    TARGET_ALIVE_CHECK_S = 1.0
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
        self._on_gauge_values = on_gauge_values
        self._on_hexparty_values = on_hexparty_values
        self._on_target_lost = on_target_lost
        self._on_key_pressed = on_key_pressed
        self._last_alive_check = 0.0
        self.term_event = term_event
        self.os_type = platform.system()

        match = self.PID_REGEX.search(target_proc)
        self.pid = int(match.group(1)) if match else None

        s = main_app.settings
        self.delays = (s.delay_between_loop_min / 1000, s.delay_between_loop_max / 1000)
        self.default_press_times = (
            s.key_pressed_time_min / 1000,
            s.key_pressed_time_max / 1000,
        )

        self.sim = KeySimulator(self.os_type)
        self.key_codes = {**KeyUtils.get_key_list(), **self.sim.mouse_codes}

        self.key_lock = threading.Lock()
        self.state_lock = threading.Lock()

        self.pressed_keys: set[str] = set()
        self.pressed_key_codes: dict[str, int] = {}
        self.current_states: dict[str, bool] = {}
        self.runtime_toggle_active = False
        self._roi_warn_logged: set[str] = set()
        self._unsupported_key_warned: set[str] = set()
        self._cooldown_until: dict[str, float] = {}
        self._hp_unit_cooldown_until: dict[tuple[str, str], float] = {}
        self._init_gauge_state()
        self._init_hexparty_state()
        self._init_glance_strip_state()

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
        self._stopped = threading.Event()
        self._backend_closers: list[threading.Thread] = []
        self._target_seq_lock: asyncio.Lock | None = None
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
        for _ in range(2):
            backend = getattr(self, "_screen_backend", None)
            if backend is not None:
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

    def _init_event_data(self, raw_events: list[EventModel]) -> list[EventData]:
        return compile_events(
            raw_events, self.key_codes, warn_unsupported=self._warn_unsupported_key
        )

    @staticmethod
    def _cooldown_seconds(e: EventModel) -> float:
        return cooldown_seconds(e)

    @staticmethod
    def _gauge_event_data(e: EventModel) -> EventData | None:
        return build_gauge_event_data(e)

    def _normalize_unit_keys(self, e: EventModel) -> dict[str, str]:
        return normalize_unit_keys(e, self.key_codes, self._warn_unsupported_key)

    def _hexparty_event_data(self, e: EventModel) -> EventData:
        return build_hexparty_event_data(e, self.key_codes)

    # ------------------------------------------------------------------
    # 게이지 / HexParty 상태
    # ------------------------------------------------------------------

    def _init_gauge_state(self) -> None:
        self.gauge_values: dict[str, int | None] = {}
        self.gauge_dropping: dict[str, bool] = {}
        self._gauge_history: dict[str, deque[tuple[float, int]]] = {}
        self._gauge_pending: dict[str, int | None] = {}
        self._gauge_emitted: list[GaugeReading] | None = None

    def _read_gauge(self, img: ImageFrame, evt: EventData) -> int | None:
        return read_gauge_frame(img, evt)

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

    def _init_hexparty_state(self) -> None:
        self.hexparty_snapshots: dict[str, HexPartySnapshot] = {}
        self._hexparty_history: dict[
            str, dict[tuple[str, str], deque[tuple[float, int]]]
        ] = {}
        self._hexparty_pending: dict[str, HexPartySnapshot] = {}
        self._hexparty_emitted: list[HexPartyReading] | None = None

    def _ensure_hexparty_located(self) -> None:
        """실행 시작 시 HexParty 좌표가 없거나 마커가 맞지 않으면 1회 전체 화면 자동 탐색."""
        if self._should_stop():
            return
        hp_events = [
            evt for evt in self.event_data_list if evt.get("mode") == "hexparty"
        ]
        if not hp_events:
            return
        bounds = MonitorUtils.get_primary_size()
        changed = False
        cached_locate: tuple[tuple[int, int], tuple[int, int]] | None = None
        locate_attempted = False
        from app.domain.hexparty import hexparty_capture_bounds

        for evt in hp_events:
            if self._should_stop():
                return
            tl = evt.get("hp_top_left")
            br = evt.get("hp_bottom_right")
            if tl is not None and br is not None:
                check = probe_hexparty_at(tl, br, bounds, timeout_s=0.6)
                if check.ok:
                    continue
            if self._should_stop():
                return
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
        return read_hexparty_frame(img, evt)

    def _init_glance_strip_state(self) -> None:
        self.glance_strip_snapshots: dict[str, GlanceStripSnapshot] = {}
        self._glance_strip_pending: dict[str, GlanceStripSnapshot] = {}

    def _ensure_glance_strip_located(self) -> None:
        """실행 시작 시 Glance 스트립 좌표가 없거나 마커가 맞지 않으면 1회 자동 탐색."""
        if self._should_stop():
            return
        gs_events = [
            evt for evt in self.event_data_list if evt.get("mode") == "glance_strip"
        ]
        if not gs_events:
            return
        bounds = MonitorUtils.get_primary_size()
        changed = False
        cached_locate: tuple[tuple[int, int], tuple[int, int]] | None = None
        locate_attempted = False
        for evt in gs_events:
            if self._should_stop():
                return
            tl = evt.get("gs_top_left")
            br = evt.get("gs_bottom_right")
            if tl is not None and br is not None:
                check = probe_glance_strip_at(tl, br, bounds, timeout_s=0.6)
                if check.ok:
                    continue
            if self._should_stop():
                return
            if not locate_attempted:
                locate_attempted = True
                res = locate_glance_strip_on_screen(bounds, timeout_s=1.0)
                if res.ok and res.top_left is not None and res.bottom_right is not None:
                    cached_locate = (res.top_left, res.bottom_right)
            if cached_locate is not None:
                new_tl, new_br = cached_locate
                left, top, width, height = glance_strip_capture_bounds(new_tl, new_br)
                evt["gs_top_left"] = new_tl
                evt["gs_bottom_right"] = new_br
                evt["center_x"] = left
                evt["center_y"] = top
                evt["region_w"] = width
                evt["region_h"] = height
                changed = True
                logger.info(
                    f"Glance Strip '{evt['name']}' auto-located at {new_tl}..{new_br}"
                )
            else:
                logger.warning(
                    f"Glance Strip '{evt['name']}' sync marker not found at start"
                )
        if changed:
            self.main_capture_groups = self._build_capture_groups(self.event_data_list)

    def _commit_glance_strip_readings(self) -> None:
        if not hasattr(self, "_glance_strip_pending"):
            return
        pending, self._glance_strip_pending = self._glance_strip_pending, {}
        if not pending:
            return
        for name, snap in pending.items():
            self.glance_strip_snapshots[name] = snap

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

    # ------------------------------------------------------------------
    # 메인 루프
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._target_seq_lock = None
        try:
            loop.run_until_complete(self._process_main())
        except Exception as e:
            logger.error(f"Main loop crashed: {e}")
        finally:
            self._target_seq_lock = None
            loop.close()

    async def _process_main(self) -> None:
        if not self.event_data_list:
            return

        last_proc_check_time = 0.0
        proc_check_interval = 0.3
        self._ensure_hexparty_located()
        self._ensure_glance_strip_located()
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

                try:
                    mod_active = await self.mod_handler.check_and_process()
                except Exception as e:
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
            logger.debug(f"Target alive check failed for pid {pid}: {exc}")

    @staticmethod
    def _clamp_to_screen(rect: Rect, screen_w: int, screen_h: int) -> Rect | None:
        return clamp_to_screen(rect, screen_w, screen_h)

    def _build_capture_groups(self, events_data: list[EventData]) -> list[CaptureGroup]:
        return build_capture_groups(
            events_data,
            os_type=self.os_type,
            screen_size_fn=MonitorUtils.get_primary_size,
        )

    def _build_capture_rect(self, evt: EventData) -> Rect:
        return build_capture_rect(evt)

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
        with self.state_lock:
            return dict(self.current_states), bool(self.runtime_toggle_active)

    def _join_backend_closers(self) -> None:
        for closer in getattr(self, "_backend_closers", []):
            closer.join(timeout=2.5)
        self._backend_closers = []

    def _replace_dead_backend(self, backend: ScreenBackend) -> ScreenBackend:
        if self._should_stop():
            return backend
        now = time.monotonic()
        if now - self._last_backend_retry < self.BACKEND_RETRY_INTERVAL_S:
            return backend
        try:
            replacement = create_screen_backend(self.main_capture_groups)
            replacement.open()
        except Exception as exc:
            if not self._backend_retry_failed:
                self._backend_retry_failed = True
                logger.error(f"Screen backend restart failed: {exc}")
            return backend
        finally:
            self._last_backend_retry = time.monotonic()
        if self._should_stop():
            replacement.close()
            return backend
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
        local_match_states: dict[str, bool] = {}
        self._gauge_pending = {}
        self._hexparty_pending = {}
        self._glance_strip_pending = {}
        frames = backend.grab(self.main_capture_groups)
        for group, img in zip(self.main_capture_groups, frames, strict=True):
            if img is None:
                self._gauge_pending = {}
                self._hexparty_pending = {}
                self._glance_strip_pending = {}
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
            if evt.get("mode") == "glance_strip":
                gs_snap = read_glance_strip_frame(img, evt)
                self._glance_strip_pending[evt["name"]] = gs_snap
                local_match_states[evt["name"]] = gs_snap.valid
                continue
            local_match_states[evt["name"]] = self._check_match(img, evt)
        return local_match_states

    async def _apply_local_match_states(
        self, local_match_states: dict[str, bool]
    ) -> None:
        now = time.monotonic()
        self._commit_gauge_readings(now)
        self._commit_hexparty_readings(now)
        self._commit_glance_strip_readings()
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
            glance_strip_snapshots=getattr(self, "glance_strip_snapshots", {}),
            now=now,
        )

        with self.state_lock:
            self.current_states.update(local_states)

        tasks = [
            self._press_key_async(evt, local_states)
            for evt in final_events
            if not self._should_stop()
        ]
        if tasks:
            await asyncio.gather(*tasks)

    def _extract_roi(self, img: ImageFrame, evt: EventData) -> ImageFrame | None:
        if not hasattr(self, "_roi_warn_logged"):
            self._roi_warn_logged = set()
        return extract_roi(img, evt, self._roi_warn_logged, log=logger)

    def _check_match(self, img: ImageFrame, evt: EventData) -> bool:
        if not hasattr(self, "_roi_warn_logged"):
            self._roi_warn_logged = set()
        return check_event_match(img, evt, self._roi_warn_logged, log=logger)

    # ------------------------------------------------------------------
    # 키 실행 / 쿨다운
    # ------------------------------------------------------------------

    def _calculate_press_duration(self, evt: EventData) -> float:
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
        while time.monotonic() < end_time and not self._should_stop():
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
        if self._should_stop():
            return
        key = evt["key"]
        if not key:
            if evt.get("wait"):
                logger.debug(f"Wait Evt: '{evt['name']}' (no key pressed)")
            return

        target_key = evt.get("target_key")
        target_duration = self._calculate_press_duration(evt)
        if target_key:
            lock = getattr(self, "_target_seq_lock", None)
            if lock is None:
                lock = asyncio.Lock()
                self._target_seq_lock = lock
            async with lock:
                if self._should_stop():
                    return
                t_dur = min(target_duration, 0.06)
                t_down = await self._tap_single_key(target_key, t_dur)
                if not t_down or self._should_stop():
                    return
                delay_s = max(0.0, float(evt.get("target_delay_s", 0.04)))
                if delay_s > 0:
                    await self._wait_until_async(time.monotonic() + delay_s)
                if self._should_stop():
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
        until = time.monotonic() + cooldown_s
        base_evt = next(
            (e for e in self.event_data_list if e["name"] == evt["name"]), evt
        )
        signature = event_execution_signature(base_evt)
        for other in self.event_data_list:
            if event_execution_signature(other) == signature:
                self._cooldown_until[other["name"]] = until
        self._cooldown_until[evt["name"]] = until
