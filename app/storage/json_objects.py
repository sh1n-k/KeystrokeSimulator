from collections.abc import Mapping
import os
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import cast


def as_object_dict(value: object) -> dict[str, object] | None:
    """JSON 객체를 문자열 키 dict로. 객체가 아니면 None."""
    if not isinstance(value, Mapping):
        return None
    raw = cast(Mapping[object, object], value)
    return {str(key): item for key, item in raw.items()}


def backup_corrupt_file(path: Path) -> Path:
    """손상된 파일을 목록에 잡히지 않는 `<이름>.broken-<시각>`으로 옮겨 보관한다."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = path.with_name(f"{path.name}.broken-{stamp}")
    index = 2
    while dst.exists():
        dst = path.with_name(f"{path.name}.broken-{stamp}-{index}")
        index += 1
    path.rename(dst)
    return dst


# Windows에서 다른 프로세스(백신·동기화·에디터)가 대상 파일을 잠깐 열고 있으면
# 바꿔 끼우기가 PermissionError로 실패한다. 짧게 몇 번 다시 시도한다.
_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.2)


def write_text_atomic(path: Path, text: str) -> None:
    """같은 디렉터리의 고유 임시 파일에 UTF-8로 쓴 뒤 path로 바꿔 끼운다.

    부모 디렉터리는 만들지 않는다. 실패하면 임시 파일을 지우고 예외를 다시 던져
    원본은 그대로 남는다.
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        for delay in _REPLACE_RETRY_DELAYS:
            try:
                tmp.replace(path)
                return
            except PermissionError:
                time.sleep(delay)
        tmp.replace(path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
