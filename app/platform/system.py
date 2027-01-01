import ctypes
import importlib
import os
import platform
import subprocess
from typing import Any, ClassVar

from loguru import logger

OS_NAME = platform.system().lower()
IS_WIN = OS_NAME == "windows"
IS_MAC = OS_NAME == "darwin"
ProcessInfo = tuple[str, int, list[str] | None]


def _platform_module(name: str) -> Any:
    return importlib.import_module(name)


def windows_windll() -> Any:
    return ctypes.__dict__["windll"]


def quartz_symbol(name: str) -> Any:
    return getattr(_platform_module("Quartz"), name)


class ResponsivenessActivity:
    """Hold an NSProcessInfo activity so background hotkeys are not App-Napped.

    UI timers are delayed when the app is occluded (game focus).
    A user-initiated activity keeps the process eligible for timely timers.
    """

    def __init__(self) -> None:
        self._activity: Any = None
        self._depth = 0

    def begin(self) -> None:
        if not IS_MAC:
            return
        if self._activity is not None:
            self._depth += 1
            return
        try:
            appkit = _platform_module("AppKit")
            process_info = appkit.NSProcessInfo.processInfo()
            options = getattr(
                appkit,
                "NSActivityUserInitiatedAllowingIdleSystemSleep",
                getattr(appkit, "NSActivityUserInitiated", 0x00EFFFFF),
            )
            self._activity = process_info.beginActivityWithOptions_reason_(
                options,
                "KeystrokeSimulator hotkey responsiveness",
            )
            self._depth += 1
        except Exception as exc:
            logger.debug(f"Failed to begin responsiveness activity: {exc}")
            self._activity = None

    def end(self) -> None:
        if not IS_MAC:
            return
        if self._depth > 0:
            self._depth -= 1
        if self._depth > 0:
            return
        activity = self._activity
        self._activity = None
        if activity is None:
            return
        try:
            appkit = _platform_module("AppKit")
            appkit.NSProcessInfo.processInfo().endActivity_(activity)
        except Exception as exc:
            logger.debug(f"Failed to end responsiveness activity: {exc}")


def set_windows_app_user_model_id(app_id: str) -> None:
    """Group taskbar buttons under this app instead of python.exe.

    Without an explicit ID Windows shows the Python icon in the taskbar,
    ignoring the Qt window icon. Must run before the first window exists.
    """
    if not IS_WIN:
        return
    try:
        windows_windll().shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception as exc:
        logger.debug(f"Failed to set AppUserModelID: {exc}")


_win_dpi_awareness_set = False


class MonitorUtils:
    @staticmethod
    def get_primary_size() -> tuple[int, int]:
        if IS_MAC:
            quartz = _platform_module("Quartz")
            bounds = quartz.CGDisplayBounds(quartz.CGMainDisplayID())
            return int(bounds.size.width), int(bounds.size.height)
        if IS_WIN:
            global _win_dpi_awareness_set
            if not _win_dpi_awareness_set:
                try:
                    windows_windll().shcore.SetProcessDpiAwareness(2)
                except OSError:
                    pass
                _win_dpi_awareness_set = True
            win32api = _platform_module("win32api")
            return win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
        raise RuntimeError(f"Unsupported platform: {OS_NAME}")


class PermissionUtils:
    _MACOS_PERMISSION_SETTING_URLS: ClassVar[dict[str, str]] = {
        "screen": (
            "x-apple.systempreferences:"
            "com.apple.preference.security?Privacy_ScreenCapture"
        ),
        "accessibility": (
            "x-apple.systempreferences:"
            "com.apple.preference.security?Privacy_Accessibility"
        ),
    }

    @staticmethod
    def has_screen_capture_access() -> bool:
        if not IS_MAC:
            return True
        try:
            return bool(quartz_symbol("CGPreflightScreenCaptureAccess")())
        except Exception:
            return False

    @staticmethod
    def has_accessibility_access() -> bool:
        if not IS_MAC:
            return True
        try:
            application_services = _platform_module("ApplicationServices")
            return bool(application_services.AXIsProcessTrusted())
        except Exception:
            return False

    @staticmethod
    def missing_macos_permissions() -> list[str]:
        if not IS_MAC:
            return []

        missing: list[str] = []
        if not PermissionUtils.has_screen_capture_access():
            missing.append("screen")
        if not PermissionUtils.has_accessibility_access():
            missing.append("accessibility")
        return missing

    @staticmethod
    def open_macos_permission_settings(permission: str) -> bool:
        if not IS_MAC:
            return False

        url = PermissionUtils._MACOS_PERMISSION_SETTING_URLS.get(permission)
        if url is None:
            return False

        try:
            subprocess.Popen(["open", url])
        except OSError as exc:
            logger.warning(f"Failed to open macOS permission settings: {exc}")
            return False
        return True


class ProcessCollector:
    @staticmethod
    def get() -> list[ProcessInfo]:
        return ProcessCollector._get_mac() if IS_MAC else ProcessCollector._get_win()

    @staticmethod
    def _get_mac() -> list[ProcessInfo]:
        appkit = _platform_module("AppKit")
        return [
            (str(app.localizedName() or ""), int(app.processIdentifier()), None)
            for app in appkit.NSWorkspace.sharedWorkspace().runningApplications()
            if app.activationPolicy() == 0
        ]

    @staticmethod
    def _get_win() -> list[ProcessInfo]:
        win32api = _platform_module("win32api")
        win32gui = _platform_module("win32gui")
        win32process = _platform_module("win32process")
        procs: dict[int, str] = {}
        wins: dict[int, list[str]] = {}

        def cb(hwnd: int, _extra: object) -> bool:
            if win32gui.IsWindowVisible(hwnd):
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid not in procs:
                    try:
                        h = win32api.OpenProcess(0x1000, False, pid)
                        try:
                            module_path = win32process.GetModuleFileNameEx(h, 0)
                            title = win32gui.GetWindowText(hwnd)
                        finally:
                            win32api.CloseHandle(h)
                        procs[pid] = os.path.splitext(
                            os.path.basename(str(module_path))
                        )[0]
                        wins[pid] = [title]
                    except Exception as exc:
                        logger.debug(f"Window process lookup failed for pid {pid}: {exc}")
                elif (t := win32gui.GetWindowText(hwnd)) not in wins[pid]:
                    wins[pid].append(t)
            return True

        win32gui.EnumWindows(cb, None)
        return [(name, pid, wins[pid]) for pid, name in procs.items()]


class ProcessUtils:
    @staticmethod
    def is_process_alive(pid: int) -> bool:
        """프로세스가 아직 살아 있는지. 확인할 수 없으면 살아 있다고 본다."""
        if IS_WIN:
            # Windows의 os.kill은 신호 0에도 프로세스를 종료시키므로 쓰지 않는다.
            try:
                win32api = _platform_module("win32api")
                win32process = _platform_module("win32process")
                handle = win32api.OpenProcess(0x1000, False, pid)
            except Exception as exc:
                # ERROR_INVALID_PARAMETER(87): 그런 PID가 없다. 권한 거부 등은 살아 있음.
                return getattr(exc, "winerror", None) != 87
            try:
                return bool(win32process.GetExitCodeProcess(handle) == 259)  # STILL_ACTIVE
            except Exception:
                return True
            finally:
                win32api.CloseHandle(handle)
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    @staticmethod
    def is_process_active(pid: int | None) -> bool:
        if not pid:
            return False
        try:
            if IS_WIN:
                win32gui = _platform_module("win32gui")
                win32process = _platform_module("win32process")
                if not (hwnd := win32gui.GetForegroundWindow()):
                    return False
                return bool(pid == win32process.GetWindowThreadProcessId(hwnd)[1])
            elif IS_MAC:
                appkit = _platform_module("AppKit")
                app = appkit.NSWorkspace.sharedWorkspace().activeApplication()
                return bool(app and app.get("NSApplicationProcessIdentifier") == pid)
        except Exception as exc:
            logger.debug(f"Active process check failed for pid {pid}: {exc}")
        return False
