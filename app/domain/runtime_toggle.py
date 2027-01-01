import platform
from collections.abc import Iterable
from typing import Protocol

from app.utils.i18n import txt
from app.domain.models import EventModel, ProfileModel
from app.domain.key_codes import KeyCodes
from app.domain.validation import start_stop_key_valid


WHEEL_UP_TRIGGER = "W_UP"
WHEEL_DOWN_TRIGGER = "W_DN"
MOUSE_BUTTON_3_TRIGGER = "MB_3"
MOUSE_BUTTON_4_TRIGGER = "MB_4"
MOUSE_TRIGGER_TOKENS = (
    WHEEL_UP_TRIGGER,
    WHEEL_DOWN_TRIGGER,
    MOUSE_BUTTON_3_TRIGGER,
    MOUSE_BUTTON_4_TRIGGER,
)
# 이벤트 동작의 마우스 클릭 값(key_to_enter). 추가 버튼·휠은 위 값을 함께 쓴다.
MOUSE_LEFT_CLICK = "M_LEFT"
MOUSE_RIGHT_CLICK = "M_RIGHT"
MOUSE_MIDDLE_CLICK = "M_MIDDLE"
# macOS 시작/중지 트리거: 키 하나, 수정키 조합("ALT+SHIFT"), 아래 마우스 입력.
# 좌·우 클릭(버튼 0·1)은 받지 않는다.
MOUSE_BUTTON_2_TRIGGER = "MB_2"
MAC_START_STOP_MOUSE_TRIGGERS = (*MOUSE_TRIGGER_TOKENS, MOUSE_BUTTON_2_TRIGGER)
MAC_CHORD_MODIFIERS = ("CMD", "CTRL", "ALT", "SHIFT")
_MAC_MODIFIER_KEY_NAMES = {
    "CMD": "Command",
    "CTRL": "Control",
    "ALT": "Option",
    "SHIFT": "Shift",
}
_MAC_MODIFIER_SYMBOLS = {"CMD": "⌘", "CTRL": "⌃", "ALT": "⌥", "SHIFT": "⇧"}
RUNTIME_TOGGLE_DEBOUNCE_SECONDS = 0.25
RUNTIME_TOGGLE_SCROLL_GESTURE_SECONDS = 0.75


class StartStopSettings(Protocol):
    toggle_start_stop_mac: bool
    mac_start_stop_trigger: str
    use_alt_shift_hotkey: bool
    start_stop_key: str


def chord_modifiers(trigger: str | None) -> frozenset[str]:
    """수정키 조합 트리거("ALT+SHIFT")의 수정키들. 조합이 아니면 빈 집합."""
    if not trigger or "+" not in trigger or len(trigger) == 1:
        return frozenset()
    return frozenset(trigger.split("+"))


def normalize_mac_start_stop_trigger(value: str | None) -> str | None:
    """macOS 시작/중지 트리거 저장값. 받을 수 없는 값이면 None.

    수정키 조합은 두 개 이상이고 `MAC_CHORD_MODIFIERS` 순서로 적는다.
    """
    raw = (value or "").strip().upper()
    if raw in MAC_START_STOP_MOUSE_TRIGGERS:
        return raw
    if "+" in raw and len(raw) > 1:
        parts = raw.split("+")
        mods = set(parts)
        if len(mods) == len(parts) >= 2 and mods <= set(MAC_CHORD_MODIFIERS):
            return "+".join(m for m in MAC_CHORD_MODIFIERS if m in mods)
        return None
    # 탭이 키 코드를 찾을 수 있는 키만(macOS F키는 F1~F12).
    valid = start_stop_key_valid(raw) and _canonical_key_name(raw, os_name="Darwin")
    return raw if valid else None


def display_mac_start_stop_trigger(trigger: str | None) -> str:
    """시작/중지 트리거 표시. 버튼에도 붙으므로 짧게 쓴다."""
    if mods := chord_modifiers(trigger):
        return "".join(
            _MAC_MODIFIER_SYMBOLS[m] for m in MAC_CHORD_MODIFIERS if m in mods
        )
    labels = {
        WHEEL_UP_TRIGGER: txt("Wheel ↑", "휠 ↑"),
        WHEEL_DOWN_TRIGGER: txt("Wheel ↓", "휠 ↓"),
        MOUSE_BUTTON_2_TRIGGER: txt("Wheel click", "휠 클릭"),
        MOUSE_BUTTON_3_TRIGGER: txt("Mouse button 3", "마우스 버튼 3"),
        MOUSE_BUTTON_4_TRIGGER: txt("Mouse button 4", "마우스 버튼 4"),
    }
    return labels.get(trigger or "", trigger or "")


_RUNTIME_TOGGLE_CAPTURE_ALIASES = {
    "GRAVE": "`",
    "QUOTELEFT": "`",
    "ASCIITILDE": "`",
    "DEAD_GRAVE": "`",
    "~": "`",
    "BACKSLASH": "\\",
    "YEN": "\\",
    "WON": "\\",
    "KOREAN_WON": "\\",
    "₩": "\\",
    "￦": "\\",
}

_RUNTIME_TOGGLE_HANGUL_2SET_ALIASES = {
    "ㅂ": "Q",
    "ㅃ": "Q",
    "ㅈ": "W",
    "ㅉ": "W",
    "ㄷ": "E",
    "ㄸ": "E",
    "ㄱ": "R",
    "ㄲ": "R",
    "ㅅ": "T",
    "ㅆ": "T",
    "ㅛ": "Y",
    "ㅕ": "U",
    "ㅑ": "I",
    "ㅐ": "O",
    "ㅒ": "O",
    "ㅔ": "P",
    "ㅖ": "P",
    "ㅁ": "A",
    "ㄴ": "S",
    "ㅇ": "D",
    "ㄹ": "F",
    "ㅎ": "G",
    "ㅗ": "H",
    "ㅓ": "J",
    "ㅏ": "K",
    "ㅣ": "L",
    "ㅋ": "Z",
    "ㅌ": "X",
    "ㅊ": "C",
    "ㅍ": "V",
    "ㅠ": "B",
    "ㅜ": "N",
    "ㅡ": "M",
}


def _canonical_key_name(key_name: str | None, os_name: str | None = None) -> str | None:
    if not key_name:
        return None

    raw = str(key_name).strip()
    if not raw:
        return None

    key_names = KeyCodes.get_key_name_list(os_name=os_name)
    if raw in key_names:
        return raw

    upper = raw.upper()
    if upper in key_names:
        return upper

    lower = raw.lower()
    for name in key_names:
        if name.lower() == lower:
            return name
    return None


def normalize_runtime_toggle_trigger(
    trigger: str | None, os_name: str | None = None
) -> str | None:
    if not trigger:
        return None

    raw = str(trigger).strip()
    if not raw:
        return None

    upper = raw.upper()
    if upper in MOUSE_TRIGGER_TOKENS:
        return upper

    return _canonical_key_name(raw, os_name=os_name)


def is_keyboard_runtime_toggle_trigger(
    trigger: str | None, os_name: str | None = None
) -> bool:
    normalized = normalize_runtime_toggle_trigger(trigger, os_name=os_name)
    return bool(normalized) and normalized not in MOUSE_TRIGGER_TOKENS


def is_wheel_runtime_toggle_trigger(
    trigger: str | None, os_name: str | None = None
) -> bool:
    return normalize_runtime_toggle_trigger(trigger, os_name=os_name) in {
        WHEEL_UP_TRIGGER,
        WHEEL_DOWN_TRIGGER,
    }


def is_mouse_button_runtime_toggle_trigger(
    trigger: str | None, os_name: str | None = None
) -> bool:
    return normalize_runtime_toggle_trigger(trigger, os_name=os_name) in {
        MOUSE_BUTTON_3_TRIGGER,
        MOUSE_BUTTON_4_TRIGGER,
    }


def display_runtime_toggle_trigger(
    trigger: str | None, os_name: str | None = None
) -> str:
    normalized = normalize_runtime_toggle_trigger(trigger, os_name=os_name)
    if normalized == WHEEL_UP_TRIGGER:
        return txt("Mouse wheel up", "마우스 휠 위")
    if normalized == WHEEL_DOWN_TRIGGER:
        return txt("Mouse wheel down", "마우스 휠 아래")
    if normalized == MOUSE_BUTTON_3_TRIGGER:
        return txt("Mouse Button 3", "마우스 버튼 3")
    if normalized == MOUSE_BUTTON_4_TRIGGER:
        return txt("Mouse Button 4", "마우스 버튼 4")
    return normalized or (str(trigger).strip() if trigger else "")


def normalize_runtime_toggle_capture_key(
    keysym: str | None,
    char: str | None = None,
    keycode: int | None = None,
    os_name: str | None = None,
) -> str | None:
    keycode_name = KeyCodes.get_key_name_for_keycode(keycode, os_name=os_name)
    if keycode_name:
        return keycode_name

    for raw in (keysym, char, (char or "").upper() if char else None):
        if raw:
            hangul_alias = _RUNTIME_TOGGLE_HANGUL_2SET_ALIASES.get(str(raw).strip())
            if hangul_alias:
                return hangul_alias
            aliased = _RUNTIME_TOGGLE_CAPTURE_ALIASES.get(str(raw).strip().upper())
            if aliased:
                return aliased
        normalized = normalize_runtime_toggle_trigger(raw, os_name=os_name)
        if normalized:
            return normalized
    return None


def normalize_runtime_toggle_listener_key(
    key: object, os_name: str | None = None
) -> str:
    vk = getattr(key, "vk", None)
    keycode_name = KeyCodes.get_key_name_for_keycode(vk, os_name=os_name)
    if keycode_name:
        return keycode_name.upper()

    char = getattr(key, "char", None)
    normalized = normalize_runtime_toggle_capture_key(None, char, os_name=os_name)
    if normalized:
        return normalized.upper()

    raw_name = str(key).replace("Key.", "").replace("'", "")
    normalized = normalize_runtime_toggle_capture_key(
        raw_name, raw_name, os_name=os_name
    )
    if normalized:
        return normalized.upper()

    return raw_name.upper()


def normalize_runtime_toggle_wheel_event(
    delta: int | None = None, num: int | None = None
) -> str | None:
    if delta:
        return WHEEL_UP_TRIGGER if delta > 0 else WHEEL_DOWN_TRIGGER
    if num == 4:
        return WHEEL_UP_TRIGGER
    if num == 5:
        return WHEEL_DOWN_TRIGGER
    return None


def runtime_toggle_member_count(events: Iterable[EventModel]) -> int:
    return sum(1 for evt in events if evt.runtime_toggle_member)


def active_runtime_toggle_events(events: Iterable[EventModel]) -> list[EventModel]:
    return [evt for evt in events if evt.use_event]


def resolve_start_stop_trigger(
    settings: StartStopSettings | None, os_name: str | None = None
) -> str | None:
    """켜져 있는 시작/중지 트리거. 키는 `KeyCodes` 이름, macOS 수정키 조합과
    마우스 입력은 저장값 그대로, Windows Alt+Shift는 "ALT_SHIFT_WIN"."""
    if settings is None:
        return None

    os_name = os_name or platform.system()
    if os_name == "Darwin":
        if not settings.toggle_start_stop_mac:
            return None
        trigger = normalize_mac_start_stop_trigger(settings.mac_start_stop_trigger)
        if (
            not trigger
            or chord_modifiers(trigger)
            or trigger in MAC_START_STOP_MOUSE_TRIGGERS
        ):
            return trigger
        return normalize_runtime_toggle_trigger(trigger, os_name=os_name)
    if os_name == "Windows" and settings.use_alt_shift_hotkey:
        return "ALT_SHIFT_WIN"

    start_stop_key = settings.start_stop_key or ""
    if not start_stop_key or start_stop_key == "DISABLED":
        return None
    return normalize_runtime_toggle_trigger(start_stop_key, os_name=os_name)


def collect_runtime_toggle_validation_errors(
    profile: ProfileModel,
    events: Iterable[EventModel],
    settings: StartStopSettings | None = None,
    os_name: str | None = None,
) -> list[str]:
    if not profile.runtime_toggle_enabled:
        return []

    errors: list[str] = []
    active_events = active_runtime_toggle_events(events)
    trigger_raw = (profile.runtime_toggle_key or "").strip()
    trigger = normalize_runtime_toggle_trigger(trigger_raw, os_name=os_name)

    if not trigger_raw:
        errors.append(
            txt(
                "On/off hotkey is missing.",
                "켜고 끄는 단축키가 비어 있습니다.",
            )
        )
    elif not trigger:
        errors.append(
            txt(
                "On/off hotkey is invalid: {trigger}",
                "켜고 끄는 단축키가 올바르지 않습니다: {trigger}",
                trigger=trigger_raw,
            )
        )

    if runtime_toggle_member_count(active_events) == 0:
        errors.append(
            txt(
                "Hotkey set has no selected events.",
                "단축키 묶음에 선택된 이벤트가 없습니다.",
            )
        )

    invalid_member_events = sorted(
        {
            (evt.event_name or txt("Unnamed", "이름 없음")).strip()
            for evt in active_events
            if evt.runtime_toggle_member
            and evt.execute_action
            and not evt.wait_action
            and (
                not evt.hexparty_action.unit_key_map()
                if evt.hexparty_action is not None
                and evt.hexparty_action.binding_mode == "unit_keys"
                else not (evt.key_to_enter or "").strip()
            )
        }
    )
    if invalid_member_events:
        errors.append(
            txt(
                "Hotkey set event is missing an input key. Events: {names}",
                "단축키 묶음 이벤트에 입력 키가 없습니다. 이벤트: {names}",
                names=", ".join(invalid_member_events),
            )
        )

    if not trigger:
        return errors

    start_stop_trigger = resolve_start_stop_trigger(settings, os_name=os_name)
    chord_keys = {
        _MAC_MODIFIER_KEY_NAMES[m] for m in chord_modifiers(start_stop_trigger)
    }
    if trigger in chord_keys:
        errors.append(
            txt(
                "On/off hotkey conflicts with Start/Stop: {trigger}",
                "켜고 끄는 단축키가 시작/중지와 충돌합니다: {trigger}",
                trigger=display_runtime_toggle_trigger(trigger, os_name=os_name),
            )
        )
    elif start_stop_trigger == "ALT_SHIFT_WIN" and trigger in {"Alt", "Shift"}:
        errors.append(
            txt(
                "On/off hotkey conflicts with Start/Stop: {trigger}",
                "켜고 끄는 단축키가 시작/중지와 충돌합니다: {trigger}",
                trigger=display_runtime_toggle_trigger(trigger, os_name=os_name),
            )
        )
    elif start_stop_trigger and start_stop_trigger == trigger:
        errors.append(
            txt(
                "On/off hotkey conflicts with Start/Stop: {trigger}",
                "켜고 끄는 단축키가 시작/중지와 충돌합니다: {trigger}",
                trigger=display_runtime_toggle_trigger(trigger, os_name=os_name),
            )
        )

    if is_keyboard_runtime_toggle_trigger(trigger, os_name=os_name):
        conflicting_events: set[str] = set()
        for evt in active_events:
            name = (evt.event_name or txt("Unnamed", "이름 없음")).strip()
            keys_to_check: list[str | None] = []
            if evt.is_hexparty():
                keys_to_check.extend(evt.hexparty_target_keys.values())
            elif evt.execute_action and not evt.wait_action:
                if (
                    evt.hexparty_action is not None
                    and evt.hexparty_action.binding_mode == "unit_keys"
                ):
                    keys_to_check.extend(evt.hexparty_action.unit_key_map().values())
                else:
                    keys_to_check.append(evt.key_to_enter)
            if any(
                normalize_runtime_toggle_trigger(k, os_name=os_name) == trigger
                for k in keys_to_check
            ):
                conflicting_events.add(name)
        conflicting_events_sorted = sorted(conflicting_events)
        if conflicting_events_sorted:
            errors.append(
                txt(
                    "On/off hotkey conflicts with event input key '{trigger}'. Events: {names}",
                    "켜고 끄는 단축키가 이벤트 입력 키 '{trigger}' 와 충돌합니다. 이벤트: {names}",
                    trigger=display_runtime_toggle_trigger(trigger, os_name=os_name),
                    names=", ".join(conflicting_events_sorted),
                )
            )

    return errors
