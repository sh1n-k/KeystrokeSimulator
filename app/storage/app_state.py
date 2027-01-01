import ast
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from loguru import logger

from app.storage.json_objects import backup_corrupt_file, write_text_atomic


class StateUtils:
    path = Path("./app_state.json")

    @classmethod
    def _read_existing(cls) -> tuple[dict[str, object], bool]:
        if not cls.path.exists():
            return {}, False
        try:
            data: object = json.loads(cls.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                logger.error(
                    f"Load state failed: expected object, got {type(data).__name__}"
                )
                return {}, True
            raw_data = cast(Mapping[object, object], data)
            return {str(k): v for k, v in raw_data.items()}, False
        except Exception as e:
            logger.error(f"Load state failed: {e}")
            return {}, True

    @classmethod
    def save_main_app_state(cls, **kwargs: object) -> None:
        try:
            data, corrupt = cls._read_existing()
            if corrupt and cls.path.exists():
                backup = backup_corrupt_file(cls.path)
                logger.warning(f"Backed up corrupt state file to {backup.name}")
            data.update({k: v for k, v in kwargs.items() if v is not None})
            cls.path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(cls.path, json.dumps(data, ensure_ascii=False))
        except Exception as e:
            logger.error(f"Save state failed: {e}")

    @classmethod
    def load_main_app_state(cls) -> dict[str, object]:
        data, _corrupt = cls._read_existing()
        return data

    @staticmethod
    def parse_slash_int_pair(raw: object) -> tuple[int, int] | None:
        if raw is None:
            return None
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            seq = cast(Sequence[object], raw)
            if len(seq) < 2:
                return None
            first, second = seq[0], seq[1]
            if not isinstance(first, (int, float, str)) or not isinstance(
                second, (int, float, str)
            ):
                return None
            try:
                return (int(first), int(second))
            except (TypeError, ValueError, OverflowError):
                return None
        if not isinstance(raw, str):
            return None
        parts = raw.split("/", 1)
        if len(parts) != 2:
            return None
        try:
            return (int(parts[0]), int(parts[1]))
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def parse_position_tuple(raw: object) -> tuple[int, int] | None:
        if raw is None:
            return None
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            seq = cast(Sequence[object], raw)
            if len(seq) < 2:
                return None
            first, second = seq[0], seq[1]
            if not isinstance(first, (int, float, str)) or not isinstance(
                second, (int, float, str)
            ):
                return None
            try:
                return (int(first), int(second))
            except (TypeError, ValueError, OverflowError):
                return None
        if not isinstance(raw, str):
            return None
        try:
            parsed = ast.literal_eval(raw)
        except (SyntaxError, ValueError):
            return None
        if not isinstance(parsed, Sequence) or isinstance(
            parsed, (str, bytes, bytearray)
        ):
            return None
        seq = cast(Sequence[object], parsed)
        if len(seq) < 2:
            return None
        first, second = seq[0], seq[1]
        if not isinstance(first, (int, float, str)) or not isinstance(
            second, (int, float, str)
        ):
            return None
        try:
            return (int(first), int(second))
        except (TypeError, ValueError, OverflowError):
            return None
