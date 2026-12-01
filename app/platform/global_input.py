"""pynput 전역 키보드·마우스 리스너와 Alt·Shift 키 값."""

from __future__ import annotations

from collections.abc import Callable

import pynput.keyboard
import pynput.mouse

ALT_KEYS = (pynput.keyboard.Key.alt_l, pynput.keyboard.Key.alt_r)
SHIFT_KEYS = (pynput.keyboard.Key.shift_l, pynput.keyboard.Key.shift_r)


def keyboard_listener(
    on_press: Callable[[object], None], on_release: Callable[[object], None]
) -> pynput.keyboard.Listener:
    return pynput.keyboard.Listener(on_press=on_press, on_release=on_release)


def mouse_listener(
    on_scroll: Callable[[int, int, int, int], None],
    on_click: Callable[[int, int, pynput.mouse.Button, bool], None] | None = None,
) -> pynput.mouse.Listener:
    return pynput.mouse.Listener(on_scroll=on_scroll, on_click=on_click)
