import ctypes
import importlib
import os
from collections.abc import Callable
from typing import Any, cast

from loguru import logger

from app.domain.runtime_toggle import (
    MOUSE_BUTTON_3_TRIGGER,
    MOUSE_BUTTON_4_TRIGGER,
    MOUSE_LEFT_CLICK,
    MOUSE_MIDDLE_CLICK,
    MOUSE_RIGHT_CLICK,
    WHEEL_DOWN_TRIGGER,
    WHEEL_UP_TRIGGER,
)

KeyAction = Callable[[int], None]


def _noop_key_action(_code: int) -> None:
    return None


# user32 SendInput / MapVirtualKey constants
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_SCANCODE = 0x0008
_MAPVK_VK_TO_VSC = 0

# Navigation / editing VKs that require KEYEVENTF_EXTENDEDKEY on many layouts.
_WINDOWS_EXTENDED_VKS = frozenset(
    {
        0x21,  # Page Up
        0x22,  # Page Down
        0x23,  # End
        0x24,  # Home
        0x25,  # Left
        0x26,  # Up
        0x27,  # Right
        0x28,  # Down
        0x2D,  # Insert
        0x2E,  # Delete
    }
)

# Fixed Win32 widths so MSVC layout holds on both LLP64 (Windows) and LP64 hosts.
_WIN_WORD = ctypes.c_uint16
_WIN_DWORD = ctypes.c_uint32
_WIN_LONG = ctypes.c_int32
_WIN_ULONG_PTR = (
    ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32
)

_win_user32_ready = False


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", _WIN_WORD),
        ("wScan", _WIN_WORD),
        ("dwFlags", _WIN_DWORD),
        ("time", _WIN_DWORD),
        ("dwExtraInfo", _WIN_ULONG_PTR),
    )


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", _WIN_LONG),
        ("dy", _WIN_LONG),
        ("mouseData", _WIN_DWORD),
        ("dwFlags", _WIN_DWORD),
        ("time", _WIN_DWORD),
        ("dwExtraInfo", _WIN_ULONG_PTR),
    )


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = (
        ("uMsg", _WIN_DWORD),
        ("wParamL", _WIN_WORD),
        ("wParamH", _WIN_WORD),
    )


class _INPUT_UNION(ctypes.Union):
    _fields_ = (
        ("ki", _KEYBDINPUT),
        ("mi", _MOUSEINPUT),
        ("hi", _HARDWAREINPUT),
    )


class _INPUT(ctypes.Structure):
    _fields_ = (
        ("type", _WIN_DWORD),
        ("union", _INPUT_UNION),
    )


def _windows_use_scancode_path() -> bool:
    """Optional KEYEVENTF_SCANCODE-centric inject path (KEYSIM_WIN_SCANCODE=1)."""
    raw = os.getenv("KEYSIM_WIN_SCANCODE", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _windows_is_extended_vk(code: int) -> bool:
    return code in _WINDOWS_EXTENDED_VKS


def _windows_expected_input_sizeof() -> int:
    """MSVC sizeof(INPUT): 40 on 64-bit, 28 on 32-bit."""
    return 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28


def _windows_user32() -> Any:
    return ctypes.__dict__["windll"].user32


def _configure_windows_input_apis() -> None:
    """Bind SendInput/MapVirtualKey prototypes once."""
    global _win_user32_ready
    if _win_user32_ready:
        return
    user32 = _windows_user32()
    map_virtual_key = user32.MapVirtualKeyW
    send_input = user32.SendInput
    map_virtual_key.argtypes = [ctypes.c_uint, ctypes.c_uint]
    map_virtual_key.restype = ctypes.c_uint
    send_input.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
    send_input.restype = ctypes.c_uint
    _win_user32_ready = True


def _windows_map_vk_to_scan(code: int) -> int:
    _configure_windows_input_apis()
    map_virtual_key = cast(
        Callable[[int, int], int], _windows_user32().MapVirtualKeyW
    )
    return int(map_virtual_key(int(code) & 0xFFFF, _MAPVK_VK_TO_VSC)) & 0xFF


def _windows_build_keybdinput(code: int, *, key_up: bool) -> _KEYBDINPUT:
    vk = int(code) & 0xFFFF
    scan = _windows_map_vk_to_scan(vk)
    flags = 0
    if _windows_is_extended_vk(vk):
        flags |= _KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= _KEYEVENTF_KEYUP

    prefer_scancode = _windows_use_scancode_path()
    if prefer_scancode and scan == 0:
        logger.warning(
            f"MapVirtualKey returned 0 for vk=0x{vk:02X}; falling back to VK path"
        )
        prefer_scancode = False

    if prefer_scancode:
        # Scan-code path for titles that ignore virtual-key-only events.
        flags |= _KEYEVENTF_SCANCODE
        return _KEYBDINPUT(0, scan, flags, 0, 0)

    # Default: SendInput with VK + scan code (still user32 low-level).
    return _KEYBDINPUT(vk, scan, flags, 0, 0)


def _windows_send_key(code: int, *, key_up: bool) -> None:
    _configure_windows_input_apis()
    send_input = cast(Callable[..., int], _windows_user32().SendInput)
    inp = _INPUT(
        type=_INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=_windows_build_keybdinput(code, key_up=key_up)),
    )
    cb_size = ctypes.sizeof(_INPUT)
    expected = _windows_expected_input_sizeof()
    if cb_size != expected:
        logger.error(
            f"INPUT sizeof mismatch: got {cb_size}, expected {expected} for this pointer width"
        )
    sent = int(send_input(1, ctypes.byref(inp), cb_size))
    if sent != 1:
        logger.warning(
            f"SendInput returned {sent} for vk=0x{int(code) & 0xFFFF:02X} key_up={key_up}"
        )


def _windows_key_press(code: int) -> None:
    _windows_send_key(code, key_up=False)


def _windows_key_release(code: int) -> None:
    _windows_send_key(code, key_up=True)


# 앱이 주입한 macOS CGEvent의 kCGEventSourceUserData 값. 이벤트 탭은 이 값으로
# 앱이 보낸 입력을 거른다.
SYNTHETIC_EVENT_MARK = 0x4B53494D

# macOS 마우스 동작 값 → 주입 코드. 키보드 키 코드(0~127)와 겹치지 않아 키와 같은
# press/release 흐름을 탄다. 버튼은 0x1000 + CGEvent 버튼 번호, 휠은 0x1100대다.
_DARWIN_MOUSE_BUTTON_BASE = 0x1000
_DARWIN_WHEEL_UP = 0x1100
_DARWIN_WHEEL_DOWN = 0x1101
_DARWIN_MOUSE_CODES = {
    MOUSE_LEFT_CLICK: _DARWIN_MOUSE_BUTTON_BASE,
    MOUSE_RIGHT_CLICK: _DARWIN_MOUSE_BUTTON_BASE + 1,
    MOUSE_MIDDLE_CLICK: _DARWIN_MOUSE_BUTTON_BASE + 2,
    MOUSE_BUTTON_3_TRIGGER: _DARWIN_MOUSE_BUTTON_BASE + 3,
    MOUSE_BUTTON_4_TRIGGER: _DARWIN_MOUSE_BUTTON_BASE + 4,
    WHEEL_UP_TRIGGER: _DARWIN_WHEEL_UP,
    WHEEL_DOWN_TRIGGER: _DARWIN_WHEEL_DOWN,
}


def _darwin_mouse_event(quartz: Any, source: object, code: int, pressed: bool) -> Any:
    """현재 커서 위치의 버튼 down/up, 휠은 한 칸(line 단위, 위가 양수)."""
    if code in (_DARWIN_WHEEL_UP, _DARWIN_WHEEL_DOWN):
        delta = 1 if code == _DARWIN_WHEEL_UP else -1
        return quartz.CGEventCreateScrollWheelEvent(
            source, quartz.kCGScrollEventUnitLine, 1, delta
        )
    button = code - _DARWIN_MOUSE_BUTTON_BASE
    if button == 0:
        down, up = quartz.kCGEventLeftMouseDown, quartz.kCGEventLeftMouseUp
    elif button == 1:
        down, up = quartz.kCGEventRightMouseDown, quartz.kCGEventRightMouseUp
    else:
        down, up = quartz.kCGEventOtherMouseDown, quartz.kCGEventOtherMouseUp
    location = quartz.CGEventGetLocation(quartz.CGEventCreate(None))
    event = quartz.CGEventCreateMouseEvent(
        source, down if pressed else up, location, button
    )
    if event is not None:
        # 클릭 횟수가 0이면 클릭으로 치지 않는 앱이 있다.
        quartz.CGEventSetIntegerValueField(event, quartz.kCGMouseEventClickState, 1)
    return event


_darwin_source_cache: tuple[object, object] | None = None


def _darwin_event_source(quartz: Any) -> object:
    global _darwin_source_cache
    if _darwin_source_cache is not None and _darwin_source_cache[0] is quartz:
        return _darwin_source_cache[1]
    source_create = cast(Callable[[object], object], quartz.CGEventSourceCreate)
    source = source_create(quartz.kCGEventSourceStateHIDSystemState)
    _darwin_source_cache = (quartz, source)
    return source


def _darwin_key_event(code: int, pressed: bool) -> None:
    if not pressed and code in (_DARWIN_WHEEL_UP, _DARWIN_WHEEL_DOWN):
        # 휠은 누를 때 한 칸만 굴리고 뗄 때는 보낼 것이 없다.
        return
    quartz = importlib.import_module("Quartz")
    create_event = cast(
        Callable[[object, int, bool], object], quartz.CGEventCreateKeyboardEvent
    )
    post_event = cast(Callable[[object, object], None], quartz.CGEventPost)
    source = _darwin_event_source(quartz)
    if code >= _DARWIN_MOUSE_BUTTON_BASE:
        event = _darwin_mouse_event(quartz, source, code, pressed)
    else:
        event = create_event(source, code, pressed)
    if event is None:
        logger.warning(f"CGEvent creation failed for code={code} pressed={pressed}")
        return
    quartz.CGEventSetIntegerValueField(
        event, quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_MARK
    )
    post_event(quartz.kCGHIDEventTap, event)


def _darwin_key_press(code: int) -> None:
    _darwin_key_event(code, True)


def _darwin_key_release(code: int) -> None:
    _darwin_key_event(code, False)


class KeySimulator:
    def __init__(self, os_type: str, *, dry_run: bool = False) -> None:
        self.os_type = os_type
        self.dry_run = bool(dry_run)
        # 키 이름표에 더해 쓸 마우스 동작 값의 주입 코드. 지원하는 OS에만 있다.
        self.mouse_codes: dict[str, int] = (
            _DARWIN_MOUSE_CODES if os_type == "Darwin" else {}
        )
        if self.dry_run:
            self.press: KeyAction = _noop_key_action
            self.release: KeyAction = _noop_key_action
        elif os_type == "Windows":
            self.press = _windows_key_press
            self.release = _windows_key_release
        elif os_type == "Darwin":
            self.press = _darwin_key_press
            self.release = _darwin_key_release
        else:
            self.press = self.release = _noop_key_action
