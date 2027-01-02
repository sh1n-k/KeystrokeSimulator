"""Compose multiple profiles into one processor session via internal namespaces."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

from app.domain.models import EventModel, ProfileModel
from app.domain.profile_events import clone_event
from app.domain.validation import find_duplicate_event_names, normalized_event_name
from app.utils.i18n import txt
from app.domain.runtime_toggle import (
    collect_runtime_toggle_validation_errors,
    normalize_runtime_toggle_trigger,
)


NAMESPACE_SEP = "/"


def namespaced_token(profile_name: str, token: str) -> str:
    """Build a stable internal id: ``{profile}/{token}``."""
    return f"{profile_name}{NAMESPACE_SEP}{token}"


def namespace_event(
    profile_name: str,
    event: EventModel,
    *,
    keep_runtime_toggle_member: bool = True,
    copy_image: bool = True,
) -> EventModel:
    """Clone *event* with profile-scoped name, group, and condition keys."""
    base_name = normalized_event_name(event.event_name) or "Unknown"
    cloned = clone_event(
        event,
        event_name=namespaced_token(profile_name, base_name),
        copy_image=copy_image,
    )
    group = (event.group_id or "").strip()
    cloned.group_id = namespaced_token(profile_name, group) if group else None
    rewritten: dict[str, bool] = {}
    for raw_key, expected in (event.conditions or {}).items():
        key = normalized_event_name(raw_key)
        if not key:
            continue
        rewritten[namespaced_token(profile_name, key)] = bool(expected)
    cloned.conditions = rewritten
    cloned.gauge_conditions = {
        namespaced_token(profile_name, key): cond
        for raw_key, cond in (event.gauge_conditions or {}).items()
        if (key := normalized_event_name(raw_key))
    }
    cloned.hexparty_conditions = [
        replace(cond, source=namespaced_token(profile_name, key))
        for cond in (event.hexparty_conditions or [])
        if (key := normalized_event_name(cond.source))
    ]
    if event.hexparty_action is not None:
        key = normalized_event_name(event.hexparty_action.source)
        cloned.hexparty_action = (
            replace(
                event.hexparty_action,
                source=namespaced_token(profile_name, key),
            )
            if key
            else None
        )
    cloned.glance_strip_conditions = [
        replace(cond, source=namespaced_token(profile_name, key))
        for cond in (event.glance_strip_conditions or [])
        if (key := normalized_event_name(cond.source))
    ]
    if not keep_runtime_toggle_member:
        # Stale members on toggle-disabled profiles must not join the session toggle.
        cloned.runtime_toggle_member = False
    return cloned


def namespace_profile_events(
    profile_name: str,
    events: list[EventModel],
    *,
    keep_runtime_toggle_member: bool = True,
    copy_images: bool = True,
) -> list[EventModel]:
    return [
        namespace_event(
            profile_name,
            evt,
            keep_runtime_toggle_member=keep_runtime_toggle_member,
            copy_image=copy_images,
        )
        for evt in events
    ]


# errors 문구 대신 이 값으로 오류 종류를 판단한다(문구는 번역·수정될 수 있다).
RunErrorKind = Literal["duplicate_events", "runtime_toggle"]


@dataclass
class ComposedRunSession:
    """Result of composing one or more profiles for a single processor start."""

    profile_names: list[str]
    events: list[EventModel] = field(default_factory=list[EventModel])
    runtime_toggle_enabled: bool = False
    runtime_toggle_key: str | None = None
    errors: list[str] = field(default_factory=list[str])
    # errors가 있을 때 그 종류. 프로필 미선택처럼 분류가 없으면 None.
    error_kind: RunErrorKind | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def compose_run_session(
    loaded: list[tuple[str, ProfileModel]],
    *,
    settings: object | None = None,
    os_name: str | None = None,
    copy_images: bool = True,
) -> ComposedRunSession:
    """
    Merge loaded ``(profile_name, profile)`` pairs into one run session.

    Event names, groups, and condition references are namespaced per profile so
    identical local names never collide. Cross-profile conditions are not
    supported (condition keys only rewrite within the same profile).
    """
    if not loaded:
        return ComposedRunSession(
            profile_names=[],
            errors=[
                txt(
                    "Select at least one profile to run.",
                    "실행할 프로필을 하나 이상 선택하세요.",
                )
            ],
        )

    profile_names = [name for name, _ in loaded]
    composed_events: list[EventModel] = []
    errors: list[str] = []

    for name, profile in loaded:
        raw_events = list(profile.event_list or [])
        dups = find_duplicate_event_names(raw_events)
        if dups:
            errors.append(
                txt(
                    "Duplicate event names in profile '{profile}': {names}",
                    "프로필 '{profile}'에 중복 이벤트 이름이 있습니다: {names}",
                    profile=name,
                    names=", ".join(dups),
                )
            )
            continue
        composed_events.extend(
            namespace_profile_events(
                name,
                raw_events,
                keep_runtime_toggle_member=bool(
                    profile.runtime_toggle_enabled
                ),
                copy_images=copy_images,
            )
        )

    if errors:
        return ComposedRunSession(
            profile_names=profile_names,
            events=composed_events,
            errors=errors,
            error_kind="duplicate_events",
        )

    toggle_sources: list[tuple[str, str | None]] = []
    for name, profile in loaded:
        if profile.runtime_toggle_enabled:
            toggle_sources.append(
                (name, profile.runtime_toggle_key)
            )

    runtime_toggle_enabled = False
    runtime_toggle_key: str | None = None

    if toggle_sources:
        normalized_keys: list[str] = []
        missing_key_profiles: list[str] = []
        invalid_key_profiles: list[str] = []
        for name, raw_key in toggle_sources:
            if not (raw_key or "").strip():
                missing_key_profiles.append(name)
                continue
            trigger = normalize_runtime_toggle_trigger(raw_key, os_name=os_name)
            if not trigger:
                invalid_key_profiles.append(name)
            else:
                normalized_keys.append(trigger)

        if missing_key_profiles:
            errors.append(
                txt(
                    "On/off hotkey is missing in: {profiles}",
                    "켜고 끄는 단축키가 비어 있습니다: {profiles}",
                    profiles=", ".join(missing_key_profiles),
                )
            )
        if invalid_key_profiles:
            errors.append(
                txt(
                    "On/off hotkey is invalid in: {profiles}",
                    "켜고 끄는 단축키가 올바르지 않습니다: {profiles}",
                    profiles=", ".join(invalid_key_profiles),
                )
            )
        unique_keys = sorted(set(normalized_keys))
        if len(unique_keys) > 1:
            detail_parts = [
                f"{name}={normalize_runtime_toggle_trigger(key, os_name=os_name) or (key or '—')}"
                for name, key in toggle_sources
            ]
            errors.append(
                txt(
                    "On/off hotkeys differ across profiles: {detail}",
                    "프로필 간 켜고 끄는 단축키가 다릅니다: {detail}",
                    detail="; ".join(detail_parts),
                )
            )
        elif unique_keys:
            runtime_toggle_key = unique_keys[0]
            synthetic = ProfileModel(
                runtime_toggle_enabled=True,
                runtime_toggle_key=runtime_toggle_key,
            )
            toggle_errors = collect_runtime_toggle_validation_errors(
                synthetic,
                composed_events,
                settings=settings,  # type: ignore[arg-type]
                os_name=os_name,
            )
            if toggle_errors:
                errors.extend(toggle_errors)
            elif not errors:
                runtime_toggle_enabled = True

    return ComposedRunSession(
        profile_names=profile_names,
        events=composed_events,
        runtime_toggle_enabled=runtime_toggle_enabled,
        runtime_toggle_key=runtime_toggle_key,
        errors=errors,
        # 이 지점까지 온 오류는 모두 켜고 끄는 단축키(단축키 묶음) 검증에서 나온다.
        error_kind="runtime_toggle" if errors else None,
    )
