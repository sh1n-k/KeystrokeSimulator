"""실행 루프에서 반복되는 오류 로그를 시간 간격으로 묶는다."""

from collections import Counter

from loguru import logger


class RepeatedErrorLog:
    """실행 루프에서 반복되는 오류 로그를 시간으로 묶는다.

    오류 메시지가 매번 달라지거나 성공과 번갈아 나도 로그 양이 사이클 수에
    비례하지 않도록, traceback과 복구 줄을 각각 REPORT_INTERVAL_S에 한 번까지만
    남긴다. 그 사이 실패는 예외 종류별 횟수와 마지막 메시지를 모아 다음 줄에 붙인다.
    """

    REPORT_INTERVAL_S = 60.0

    def __init__(self, label: str) -> None:
        self.label = label
        self._failing = False
        self._recovery_pending = False
        self._unreported: Counter[str] = Counter()
        self._last_unreported = ""
        self._error_at: float | None = None
        self._recovery_at: float | None = None

    def _due(self, last: float | None, now: float) -> bool:
        # 시스템 시계를 뒤로 돌린 경우(now < last)에도 다시 남길 수 있게 한다.
        return last is None or now < last or now - last >= self.REPORT_INTERVAL_S

    def _take_suffix(self) -> str:
        if not self._unreported:
            return ""
        total = sum(self._unreported.values())
        kinds = ", ".join(f"{name}x{count}" for name, count in self._unreported.items())
        suffix = (
            f" (+{total} more failures since last report: {kinds};"
            f" last: {self._last_unreported})"
        )
        self._unreported.clear()
        self._last_unreported = ""
        return suffix

    def failed(self, exc: Exception, now: float) -> None:
        self._failing = True
        self._recovery_pending = False
        if self._due(self._error_at, now):
            logger.opt(exception=exc).error(f"{self.label}: {exc}{self._take_suffix()}")
            self._error_at = now
        else:
            self._unreported[type(exc).__name__] += 1
            self._last_unreported = f"{type(exc).__name__}: {exc}"

    def succeeded(self, now: float) -> None:
        if self._failing:
            self._failing = False
            self._recovery_pending = True
        # 복구 줄을 미뤘으면 다음 성공 사이클에서 남긴다. 마지막 줄이 오류로 남지 않게 한다.
        if self._recovery_pending and self._due(self._recovery_at, now):
            logger.info(f"{self.label}: recovered{self._take_suffix()}")
            self._recovery_at = now
            self._recovery_pending = False

    def flush(self) -> None:
        """루프가 끝날 때 아직 남기지 못한 실패 횟수를 내보낸다."""
        if self._unreported:
            logger.error(f"{self.label}: stopped{self._take_suffix()}")
