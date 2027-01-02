"""작업 공간의 상태와 동작. UI 툴킷과 무관하다.

프로필·실행 세트 목록과 CRUD, 선택한 프로필의 이벤트 편집, 되돌리기 스택,
자동 저장(디바운스 타이머는 주입한 `Scheduler`)을 맡는다. 화면 갱신은
`WorkspaceView` 통지로 UI에 맡긴다.

실행은 시작 시점에 불러온 프로필을 쓰므로 실행 중 편집은 다음 시작부터
반영된다. 실행 중에는 프로필·실행 세트 이름 변경과 삭제를 막는다.
"""

from __future__ import annotations

from app.presenters.workspace_catalog import WorkspaceCatalog
from app.presenters.workspace_event_editing import WorkspaceEventEditing
from app.presenters.workspace_events import WorkspaceEvents
from app.presenters.workspace_gauge import WorkspaceGauge
from app.presenters.workspace_glance import WorkspaceGlance
from app.presenters.workspace_glance_strip import WorkspaceGlanceStrip
from app.presenters.workspace_hexparty import WorkspaceHexParty


class WorkspaceModel(
    WorkspaceCatalog,
    WorkspaceEvents,
    WorkspaceEventEditing,
    WorkspaceGauge,
    WorkspaceHexParty,
    WorkspaceGlance,
    WorkspaceGlanceStrip,
):
    """책임별 동작(카탈로그, 이벤트 목록, 단일 이벤트, 게이지, 애드온 연동)을 한 모델로 묶는다.
    공통 상태·되돌리기·자동 저장은 `WorkspaceState`에 있다."""
