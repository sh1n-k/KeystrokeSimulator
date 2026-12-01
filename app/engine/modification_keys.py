"""수정키(Alt·Ctrl·Shift 등)가 눌린 동안 설정된 키를 대신 누르는 처리."""

import asyncio
import random
import threading
import time
from collections.abc import Awaitable

from loguru import logger

from app.domain.models import ModificationKeys
from app.platform.key_injector import KeySimulator
from app.platform.keys import KeyUtils


def normalize_key_name(
    key_codes: dict[str, int], key_name: str | None
) -> str | None:
    """Return the key name that exists in key_codes (case-insensitive)."""
    if not key_name:
        return None

    raw = key_name.strip()
    if not raw:
        return None

    if raw in key_codes:
        return raw

    upper = raw.upper()
    if upper in key_codes:
        return upper

    # Fallback: linear search with lower-case comparison to catch mixed case keys like "Space"
    lower = raw.lower()
    for k in key_codes:
        if k.lower() == lower:
            return k
    return None


class ModificationKeyHandler:
    def __init__(
        self,
        key_codes: dict[str, int],
        default_press_times: tuple[float, float],
        mod_keys: ModificationKeys,
        os_type: str,
        *,
        sim: KeySimulator | None = None,
        key_lock: threading.Lock | None = None,
        pressed_keys: set[str] | None = None,
        pressed_key_codes: dict[str, int] | None = None,
        term_event: threading.Event | None = None,
    ) -> None:
        self.key_codes = key_codes
        # press_time: (min_sec, max_sec) 튜플
        self.press_time = default_press_times
        # 설정에서 enabled된 키만 필터링
        self.mod_keys = {k: v for k, v in mod_keys.items() if v.get("enabled")}
        self.os_type = os_type
        self.sim = sim if sim is not None else KeySimulator(os_type)
        self.key_lock = key_lock
        self.pressed_keys = pressed_keys
        self.pressed_key_codes = pressed_key_codes
        self.term_event = term_event

    async def check_and_process(self) -> bool:
        if not self.mod_keys:
            return False

        active = False
        tasks: list[Awaitable[None]] = []

        # 설정된 ModKey들을 순회하며 물리적 눌림 확인
        for k, v in self.mod_keys.items():
            if KeyUtils.mod_key_pressed(k):
                active = True
                # 'Pass' 설정이 아닐 경우(다른 키로 매핑된 경우) 키 입력 시뮬레이션
                if not v.get("pass") and (val := v.get("value")):
                    if isinstance(val, str):
                        tasks.append(
                            self._sim_key(
                                k,
                                val,
                                bool(v.get("include_modifier", True)),
                            )
                        )

        # 매핑된 키 입력 병렬 실행
        if tasks:
            await asyncio.gather(*tasks)

        return active

    async def _sim_key(
        self,
        modifier_name: str,
        key_name: str,
        include_modifier: bool = True,
    ) -> None:
        norm_key = normalize_key_name(self.key_codes, key_name)
        if not norm_key:
            return
        code = self.key_codes.get(norm_key)
        if code is None:
            return

        modifier_key = {
            "alt": "Alt",
            "ctrl": "Ctrl",
            "shift": "Shift",
        }.get(modifier_name.lower(), "")
        modifier_code = self.key_codes.get(modifier_key) if modifier_key else None
        strip_modifier_code = (
            modifier_code
            if (
                self.os_type == "Windows"
                and not include_modifier
                and modifier_code is not None
            )
            else None
        )

        tracked = False
        lock = self.key_lock
        pressed_keys = self.pressed_keys
        pressed_key_codes = self.pressed_key_codes
        if lock is not None and pressed_keys is not None and pressed_key_codes is not None:
            with lock:
                if norm_key in pressed_keys:
                    return
                pressed_keys.add(norm_key)
                pressed_key_codes[norm_key] = code
            tracked = True

        down = False
        release_failed = False
        try:
            if strip_modifier_code is not None:
                self.sim.release(strip_modifier_code)
                await self._wait_hold_async(0.01)
            self.sim.press(code)
            down = True
            await self._wait_hold_async(random.uniform(*self.press_time))
        finally:
            if down:
                try:
                    self.sim.release(code)
                except Exception as exc:
                    release_failed = True
                    logger.warning(
                        f"Modification key release failed for {norm_key!r}: {exc}"
                    )
            if strip_modifier_code is not None and KeyUtils.mod_key_pressed(
                modifier_name
            ):
                try:
                    await self._wait_hold_async(0.01)
                    self.sim.press(strip_modifier_code)
                except Exception as exc:
                    logger.warning(
                        f"Failed to restore modifier {modifier_name!r}: {exc}"
                    )
            if tracked and lock is not None and pressed_keys is not None and pressed_key_codes is not None:
                with lock:
                    if release_failed:
                        pressed_keys.add(norm_key)
                        pressed_key_codes[norm_key] = code
                    else:
                        pressed_keys.discard(norm_key)
                        pressed_key_codes.pop(norm_key, None)
    async def _wait_hold_async(
        self, duration: float, check_interval: float = 0.02
    ) -> None:
        """Hold duration, aborting early when processor term_event is set."""
        if duration <= 0:
            return
        end_time = time.monotonic() + duration
        term = self.term_event
        while time.monotonic() < end_time:
            if term is not None and term.is_set():
                break
            remaining = end_time - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(check_interval, remaining))
