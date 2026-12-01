"""macOS 전역 키 감지 확인: 다른 앱이 앞에 있을 때 어떤 방법으로 일반 키를 감지할 수 있는지 본다.

실행(저장소 루트, 확인하려는 터미널에서):

    uv run python scripts/probe_mac_keys.py            # F8, 20초
    uv run python scripts/probe_mac_keys.py --key F9 --seconds 30
    uv run python scripts/probe_mac_keys.py --no-hotkey
    uv run python scripts/probe_mac_keys.py --mouse      # 마우스 버튼·휠

카운트다운이 끝나기 전에 다른 앱(게임 등)을 앞으로 가져온 뒤, 고른 키를 몇 번 누른다.
끝나면 방법별 감지 횟수를 출력한다. 키를 주입하지 않고 감지만 한다.

시험하는 방법
- poll: CGEventSourceKeyState 주기 읽기 (입력 모니터링 권한 필요로 알려짐)
- tap-listen: 듣기 전용 CGEventTap (입력 모니터링)
- tap-active: 기본 CGEventTap (손쉬운 사용). 키를 그대로 통과시킨다.
- nsevent: NSEvent 전역 모니터 (손쉬운 사용)
- hotkey: Carbon RegisterEventHotKey (권한 불필요로 알려짐). 시험 중에는 이 키가
  다른 앱에 전달되지 않는다. --no-hotkey로 뺄 수 있다.

--mouse: 키 대신 마우스 버튼(좌 0·우 1·가운데 2·추가 3 이상)과 휠을 본다. 입력은
모두 그대로 통과시킨다.
- tap-listen / tap-active: CGEventTap. 버튼 번호, 휠 방향, 마우스 휠인지
  트랙패드(연속 스크롤)인지
- nsevent: NSEvent 전역 모니터
- poll: CGEventSourceButtonState 주기 읽기(버튼만, 휠 없음)
- pynput: 앱이 지금 쓰는 pynput 마우스 리스너(버튼 이름 x1·x2가 몇 번 버튼인지 비교)
"""

from __future__ import annotations

import argparse
import ctypes
import sys
import time
from collections import Counter
from typing import Any

if sys.platform != "darwin":
    raise SystemExit("macOS 전용 스크립트입니다.")

import AppKit  # noqa: E402
import Quartz  # noqa: E402
from ApplicationServices import AXIsProcessTrusted  # noqa: E402

KEYCODES = {
    "F1": 122, "F2": 120, "F3": 99, "F4": 118, "F5": 96, "F6": 97, "F7": 98,
    "F8": 100, "F9": 101, "F10": 109, "F11": 103, "F12": 111,
    "A": 0, "S": 1, "D": 2, "Q": 12, "W": 13, "E": 14, "R": 15,
    "1": 18, "2": 19, "3": 20, "SPACE": 49, "TAB": 48, "GRAVE": 50,
}  # fmt: skip

hits: Counter[str] = Counter()
details: Counter[tuple[str, str]] = Counter()
started = time.monotonic()
_last_wheel_print: dict[str, float] = {}
WHEEL_PRINT_GAP_S = 0.3  # 트랙패드 스크롤은 이벤트가 연달아 와서 출력만 줄인다


def report(method: str, detail: str = "") -> None:
    hits[method] += 1
    if detail:
        details[(method, detail)] += 1
    now = time.monotonic()
    if detail.startswith("wheel"):
        if now - _last_wheel_print.get(method, 0.0) < WHEEL_PRINT_GAP_S:
            return
        _last_wheel_print[method] = now
    front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    name = front.localizedName() if front is not None else "?"
    what = f" {detail}" if detail else ""
    print(
        f"  {now - started:6.2f}s  {method:<11} 감지{what} (앞 앱: {name})",
        flush=True,
    )


MOUSE_DOWN_TYPES = (
    Quartz.kCGEventLeftMouseDown,
    Quartz.kCGEventRightMouseDown,
    Quartz.kCGEventOtherMouseDown,
)


def wheel_detail(delta: float, continuous: bool) -> str:
    direction = "up" if delta > 0 else "down"
    return f"wheel {direction} ({'트랙패드/연속' if continuous else '마우스 휠'})"


def install_mouse_tap(listen_only: bool) -> Any:
    method = "tap-listen" if listen_only else "tap-active"

    def callback(_proxy: Any, type_: int, event: Any, _refcon: Any) -> Any:
        if type_ in MOUSE_DOWN_TYPES:
            button = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventButtonNumber
            )
            report(method, f"button {button}")
        elif type_ == Quartz.kCGEventScrollWheel:
            delta = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGScrollWheelEventDeltaAxis1
            )
            continuous = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGScrollWheelEventIsContinuous
            )
            if delta:
                report(method, wheel_detail(delta, bool(continuous)))
        return event

    mask = Quartz.CGEventMaskBit(Quartz.kCGEventScrollWheel)
    for type_ in MOUSE_DOWN_TYPES:
        mask |= Quartz.CGEventMaskBit(type_)
    option = (
        Quartz.kCGEventTapOptionListenOnly
        if listen_only
        else Quartz.kCGEventTapOptionDefault
    )
    tap = Quartz.CGEventTapCreate(
        Quartz.kCGSessionEventTap, Quartz.kCGHeadInsertEventTap, option, mask,
        callback, None,
    )  # fmt: skip
    if tap is None:
        print(f"  {method}: CGEventTapCreate 실패 (권한 없음)")
        return None
    source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
    Quartz.CFRunLoopAddSource(
        Quartz.CFRunLoopGetCurrent(), source, Quartz.kCFRunLoopCommonModes
    )
    Quartz.CGEventTapEnable(tap, True)
    print(f"  {method}: 생성됨")
    return (tap, source, callback)


def install_mouse_nsevent() -> Any:
    def handler(event: Any) -> None:
        if event.type() == AppKit.NSEventTypeScrollWheel:
            delta = event.scrollingDeltaY()
            if delta:
                report(
                    "nsevent", wheel_detail(delta, event.hasPreciseScrollingDeltas())
                )
        else:
            report("nsevent", f"button {event.buttonNumber()}")

    mask = (
        AppKit.NSEventMaskLeftMouseDown
        | AppKit.NSEventMaskRightMouseDown
        | AppKit.NSEventMaskOtherMouseDown
        | AppKit.NSEventMaskScrollWheel
    )
    monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
        mask, handler
    )
    print(f"  nsevent: {'등록됨' if monitor is not None else '등록 실패'}")
    return (monitor, handler)


def install_mouse_pynput() -> Any:
    try:
        import pynput.mouse
    except ImportError:
        print("  pynput: 설치돼 있지 않음")
        return None

    def on_click(_x: int, _y: int, button: Any, pressed: bool) -> None:
        if pressed:
            report("pynput", f"button {button}")

    def on_scroll(_x: int, _y: int, _dx: int, dy: int) -> None:
        if dy:
            report("pynput", f"wheel {'up' if dy > 0 else 'down'}")

    listener = pynput.mouse.Listener(on_click=on_click, on_scroll=on_scroll)
    listener.start()
    print("  pynput: 시작됨")
    return listener


def fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "big")


class EventHotKeyID(ctypes.Structure):
    _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]


class EventTypeSpec(ctypes.Structure):
    _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]


HANDLER = ctypes.CFUNCTYPE(
    ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
)


def install_hotkey(keycode: int) -> tuple[Any, ...] | None:
    carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
    carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
    carbon.InstallEventHandler.argtypes = [
        ctypes.c_void_p, HANDLER, ctypes.c_ulong, ctypes.POINTER(EventTypeSpec),
        ctypes.c_void_p, ctypes.c_void_p,
    ]  # fmt: skip
    carbon.RegisterEventHotKey.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, EventHotKeyID, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
    ]  # fmt: skip
    target = carbon.GetApplicationEventTarget()

    def on_hotkey(_call: int, _event: int, _data: int) -> int:
        report("hotkey")
        return 0

    handler = HANDLER(on_hotkey)
    spec = EventTypeSpec(fourcc("keyb"), 5)  # kEventHotKeyPressed
    err = carbon.InstallEventHandler(target, handler, 1, ctypes.byref(spec), None, None)
    if err != 0:
        print(f"  hotkey: InstallEventHandler 실패 ({err})")
        return None
    ref = ctypes.c_void_p()
    err = carbon.RegisterEventHotKey(
        keycode, 0, EventHotKeyID(fourcc("KSPB"), 1), target, 0, ctypes.byref(ref)
    )
    if err != 0:
        print(
            f"  hotkey: RegisterEventHotKey 실패 ({err}) — 다른 앱이 이미 등록했을 수 있음"
        )
        return None
    secure = bool(carbon.IsSecureEventInputEnabled())
    print(
        f"  hotkey: 등록됨 (보안 입력 모드: {'켜짐 — 감지 안 될 수 있음' if secure else '꺼짐'})"
    )
    return (carbon, handler, ref)  # 참조를 붙잡아 둔다


def install_tap(keycode: int, listen_only: bool) -> Any:
    method = "tap-listen" if listen_only else "tap-active"

    def callback(_proxy: Any, type_: int, event: Any, _refcon: Any) -> Any:
        if type_ == Quartz.kCGEventKeyDown:
            code = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGKeyboardEventKeycode
            )
            repeat = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGKeyboardEventAutorepeat
            )
            if code == keycode and not repeat:
                report(method)
        return event

    option = (
        Quartz.kCGEventTapOptionListenOnly
        if listen_only
        else Quartz.kCGEventTapOptionDefault
    )
    tap = Quartz.CGEventTapCreate(
        Quartz.kCGSessionEventTap,
        Quartz.kCGHeadInsertEventTap,
        option,
        Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown),
        callback,
        None,
    )
    if tap is None:
        print(f"  {method}: CGEventTapCreate 실패 (권한 없음)")
        return None
    source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
    Quartz.CFRunLoopAddSource(
        Quartz.CFRunLoopGetCurrent(), source, Quartz.kCFRunLoopCommonModes
    )
    Quartz.CGEventTapEnable(tap, True)
    print(f"  {method}: 생성됨")
    return (tap, source, callback)


def install_nsevent(keycode: int) -> Any:
    def handler(event: Any) -> None:
        if event.keyCode() == keycode and not event.isARepeat():
            report("nsevent")

    monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
        AppKit.NSEventMaskKeyDown, handler
    )
    print(f"  nsevent: {'등록됨' if monitor is not None else '등록 실패'}")
    return (monitor, handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--key", default="F8", help=f"키 이름 ({', '.join(KEYCODES)})")
    parser.add_argument("--keycode", type=int, help="macOS 가상 키 코드를 직접 지정")
    parser.add_argument("--seconds", type=float, default=20.0, help="감지 시간(초)")
    parser.add_argument("--countdown", type=float, default=5.0, help="시작 전 대기(초)")
    parser.add_argument(
        "--no-hotkey", action="store_true", help="RegisterEventHotKey 시험 제외"
    )
    parser.add_argument(
        "--mouse", action="store_true", help="키 대신 마우스 버튼·휠을 시험"
    )
    args = parser.parse_args()
    key = args.key.upper()
    keycode = args.keycode if args.keycode is not None else KEYCODES.get(key)
    if keycode is None:
        parser.error(f"모르는 키: {args.key}. --keycode로 지정하세요.")

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory
    )  # Dock 아이콘 없음
    app.finishLaunching()

    def pump(timeout: float) -> None:
        # NSEvent 전역 모니터와 Carbon 단축키는 앱 이벤트 큐로 오므로, CFRunLoop만
        # 돌리면 안 되고 이벤트를 꺼내 보내야 한다(이벤트 탭 소스도 여기서 돈다).
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            AppKit.NSEventMaskAny,
            AppKit.NSDate.dateWithTimeIntervalSinceNow_(timeout),
            AppKit.NSDefaultRunLoopMode,
            True,
        )
        if event is not None:
            app.sendEvent_(event)

    preflight_listen = getattr(Quartz, "CGPreflightListenEventAccess", None)
    print(f"실행 파일: {sys.executable}")
    print(f"손쉬운 사용(AXIsProcessTrusted): {bool(AXIsProcessTrusted())}")
    if preflight_listen is not None:
        print(
            f"입력 모니터링(CGPreflightListenEventAccess): {bool(preflight_listen())}"
        )
    if args.mouse:
        print("시험 입력: 마우스 버튼·휠")
        print("준비:")
        keep: list[Any] = [
            install_mouse_tap(listen_only=True),
            install_mouse_tap(listen_only=False),
            install_mouse_nsevent(),
            install_mouse_pynput(),
        ]
        target = "좌·우 클릭, 휠 클릭, 추가 버튼, 휠 위/아래(마우스·트랙패드)를 한 번씩"
    else:
        print(f"시험 키: {key} (keycode {keycode})")
        print("준비:")
        keep = [
            install_tap(keycode, listen_only=True),
            install_tap(keycode, listen_only=False),
            install_nsevent(keycode),
        ]
        if not args.no_hotkey:
            keep.append(install_hotkey(keycode))
        target = f"{key}를 몇 번"

    print(
        f"\n{args.countdown:.0f}초 안에 다른 앱을 앞으로 가져오세요."
        f" 그 뒤 {args.seconds:.0f}초 동안 {target} 누르세요."
    )
    end_countdown = time.monotonic() + args.countdown
    while time.monotonic() < end_countdown:
        pump(0.05)
    global started
    started = time.monotonic()
    print("감지 시작", flush=True)

    poll_down = False
    buttons_down = [False] * 8
    end = started + args.seconds
    while time.monotonic() < end:
        pump(0.01)
        if args.mouse:
            for button in range(len(buttons_down)):
                down = bool(
                    Quartz.CGEventSourceButtonState(
                        Quartz.kCGEventSourceStateHIDSystemState, button
                    )
                )
                if down and not buttons_down[button]:
                    report("poll", f"button {button}")
                buttons_down[button] = down
            continue
        down = bool(
            Quartz.CGEventSourceKeyState(
                Quartz.kCGEventSourceStateHIDSystemState, keycode
            )
        )
        if down and not poll_down:
            report("poll")
        poll_down = down

    print("\n결과(방법별 감지 횟수):")
    if args.mouse:
        methods = ["tap-listen", "tap-active", "nsevent", "poll", "pynput"]
    else:
        methods = ["poll", "tap-listen", "tap-active", "nsevent"] + (
            [] if args.no_hotkey else ["hotkey"]
        )
    for method in methods:
        print(f"  {method:<11} {hits[method]}")
        for (owner, detail), count in sorted(details.items()):
            if owner == method:
                print(f"      {detail}: {count}")
    if not any(hits.values()):
        print(
            "  아무 방법도 감지하지 못했습니다. 입력했는지, 다른 앱을 앞에 두었는지 확인하세요."
        )
    del keep
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
