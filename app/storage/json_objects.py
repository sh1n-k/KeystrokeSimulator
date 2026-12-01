from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import cast


def as_object_dict(value: object) -> dict[str, object] | None:
    """JSON 객체를 문자열 키 dict로. 객체가 아니면 None."""
    if not isinstance(value, Mapping):
        return None
    raw = cast(Mapping[object, object], value)
    return {str(key): item for key, item in raw.items()}


def write_text_atomic(path: Path, text: str) -> None:
    """같은 디렉터리의 `<이름>.tmp`에 UTF-8로 쓴 뒤 path로 바꿔 끼운다.

    부모 디렉터리는 만들지 않는다. 실패하면 임시 파일을 지우고 예외를 다시 던져
    원본은 그대로 남는다.
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
