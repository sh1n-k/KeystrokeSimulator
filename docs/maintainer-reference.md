# Maintainer Reference

이 문서는 코드 변경 시 함께 확인해야 하는 경계와 불변조건만 기록한다. 실행 및 검증 명령은 루트 [`README.md`](../README.md)와 [`AGENTS.md`](../AGENTS.md)를 기준으로 한다.

## 모듈 경계

UI는 PySide6(Qt) 하나다. 패키지 의존 방향은 `ui` → `presenters` → `engine` → `platform` → `domain` → `utils`이고, `storage`는 `presenters` 아래에서 `domain`·`utils`만 쓴다. `ui`는 하위 패키지를 직접 써도 되고, `utils`는 `app.*`을 import하지 않는 최하위 공용 패키지다. Qt 위젯 파일에는 표시와 입력 전달만 두고, 재사용할 계산·검증·상태 경계는 `ui` 밖(주로 `presenters`)에 둔다. presenter는 UI가 구현하는 Host/View 프로토콜만 알고 Qt를 모른다. `tests/test_import_conventions.py`가 다음을 강제한다.

- `tkinter`는 어디서도 import하지 않는다. `PySide6`는 `app/ui/**`에서만 import한다.
- 패키지는 자기 패키지와 다음 `app` 패키지만 import한다(`ALLOWED_APP_PACKAGE_IMPORTS`): `domain` → `utils`, `utils` → 없음, `platform` → `domain`·`utils`, `storage` → `domain`·`utils`, `engine` → `domain`·`platform`·`utils`, `presenters` → `domain`·`engine`·`platform`·`storage`·`utils`, `ui` → 모두.
- OS 모듈(Quartz, AppKit, ApplicationServices, ScreenCaptureKit, objc, win32*, pywintypes*, mss, pynput, ctypes)은 `app/platform`·`app/engine`·`app/ui`에서만 import한다. `app/domain`·`app/presenters`·`app/storage`·`app/utils`는 `app/platform`을 거친다.
- 문자열 리터럴로 부르는 `importlib.import_module("X")`·`__import__("X")`도 import로 검사한다. 모듈 이름을 변수로 받는 동적 import는 `app/platform/system.py`·`app/engine/screen_backend.py`에서만 허용한다(`NON_LITERAL_DYNAMIC_IMPORT_ALLOWLIST`).

| 경로 | 책임 |
| --- | --- |
| `app/__main__.py` | GUI 진입점(`app.ui.application.main`) |
| `app/ui/application.py` | `QApplication` 생성, 앱 아이콘(`app/ui/assets/app_icon.svg`) 적용, 로그·예외 훅, 스타일 적용, SIGINT/SIGTERM 종료 |
| `app/ui/main_window.py` | 실행 창(대상 앱·실행·수정키 콤보, 상태 배지, 시작 버튼, ⚙ 메뉴, 접을 수 있는 "최근 입력" — 처음 실행하기 전에는 숨기고 접힘 여부는 `app_state.json`의 `recent_inputs_open`에 둔다). ⚙ "연습 화면…"은 연습 화면을 별도 프로세스(`python -m app.ui.practice_screen`)로 띄우고, 대상 목록에 나타나면 PID로 골라 실행 대상으로 둔다 |
| `app/ui/practice_screen.py` | 연습 화면 `PracticeWindow`: 색 패치 3개·10칸 게이지(버튼·stdin 명령으로만 변경), 받은 키 목록(지우기 버튼은 목록만 비우고 로그는 남긴다)·선택적 JSONL 로그·캡처 좌표 내보내기. `--state`를 주면 창 위치만 저장·복원한다(실행 창은 `app_state.json`과 따로 `practice_state.json`을 넘긴다. 앱과 함께 닫히며 같은 파일을 동시에 고쳐 쓰지 않게). 패치·게이지는 재현성을 위해 저장하지 않는다. 앱과 같은 프로세스에 띄우지 않는다(실행 대상 PID가 앱 자신이 되면 전역 단축키 listener가 주입 키를 받는다). stdin이 닫히면 닫힌다 |
| `app/presenters/practice_screen.py` | 연습 화면 상태(`PracticeState`)·stdin 명령(`parse_command`·`apply_command`)·키 로그 줄(`LogEntry`·`log_line`). E2E 스모크도 같은 형식을 쓴다 |
| `app/presenters/run_controller.py` | `RunController`: 설정·실행 대상 표시, 실행 구성, runtime toggle 세션, 시작/중지, 대상 재시작 추적, 게이지 값·최근 입력 전달, 상태 저장. `RunReadinessMixin`(공통 상태 `RunState` 상속)을 상속하고, 전역 입력 처리는 합성 객체 `input`(`RunInputController`)에 맡긴다 |
| `app/presenters/run_state.py` | `RunState`: `RunController`와 `RunReadinessMixin`이 함께 쓰는 실행 상태 속성 초기화(`__init__`). 입력 쪽 상태는 `RunInputController`가 갖는다 |
| `app/presenters/run_support.py` | 실행 창 공용 타입(`Readiness`, `RunSelection`, `RunHost`, `StatusAction`)과 순수 helper: 대상 프로세스 매칭(`match_process_index`, `process_index_for_pid`), 실행 가능 이벤트, 게이지 값 표시, 최근 입력 목록(`push_recent_input`·`recent_input_lines`), legacy 실행 프로필 마이그레이션 |
| `app/presenters/run_readiness.py` | `RunReadinessMixin`: 준비 상태(`readiness`), 시작/중지 키(`start_stop_key`), 단축키 안내 문구 |
| `app/presenters/run_input.py` | `RunInputController`(`RunController.input`, 합성): OS listener 연결·해제, 시작/중지·단축키 묶음 trigger 판정, macOS hotkey tap·폴링 폴백, 마우스 휠·버튼. 입력 쪽 상태(listener, 키 상태, 디바운스 시각, 실행 대상 `run_pid`)를 갖고, 실행 쪽은 `RunInputOwner` 프로토콜(설정·실행 상태 조회, 시작/중지·단축키 묶음 토글)로만 본다 |
| `app/platform/input_router.py` | OS listener 수명, App Nap 응답성 유지, `Dispatcher` 프로토콜(start/post/stop)로 메인 스레드 전달 |
| `app/ui/dispatcher.py` | Qt `Dispatcher`: Signal + QueuedConnection으로 메인 스레드 실행, `stop` 시 세대 번호로 남은 동작 폐기 |
| `app/engine/processor.py` | 실행 루프: capture → match(`screen_matcher`) → 사이클 판정(`cycle_decision`) → keystroke, 게이지·HexParty 기록, 대상 프로세스 확인, 화면 백엔드 교체. 이벤트 컴파일(`event_compiler`)·공용 캡처(`screen_probe`)와 역할을 분리하며 시간 간격·대기는 `time.monotonic()`으로 잰다 |
| `app/engine/event_compiler.py` | `EventData`, `CaptureGroup`, `CheckPoint`, `Rect`, `GaugeReading`, `HexPartyReading` 정의와 `compile_events`, 캡처 영역(`build_capture_rect`·`clamp_to_screen`·`build_capture_groups`), 게이지·HexParty 이벤트 데이터 빌더 |
| `app/engine/screen_matcher.py` | `extract_roi`, `check_event_match`, `read_gauge_frame`, `read_hexparty_frame`. processor가 모듈 로거를 `log=`로 넘겨 기존 로그 계약을 유지한다 |
| `app/engine/screen_probe.py` | 화면 백엔드 공용 캡처 helper(`full_screen_rect`, `clamp_rect_to_bounds`, `frame_rgb_sampler`, `grab_rect`). `gauge_probe`·`hexparty_probe`·`glance_probe`·정지 화면 선택 창이 함께 쓴다 |
| `app/engine/cycle_decision.py` | 한 사이클의 판정 순수 함수(lock·asyncio·OS 호출 없음): 조건 체인 해석(`resolve_effective_states`), 미매핑 HexParty 유닛 제외(`_unmapped_hexparty_units`), 그룹 우선순위(`select_by_group_priority`), 실행 중복 제거, 이를 묶은 `decide_cycle` |
| `app/engine/image_frame.py` | 캡처 프레임 `ImageFrame`(BGR/BGRX 버퍼 뷰)과 `pixel_from_object`. processor·화면 백엔드·점 위치 확인이 함께 쓴다 |
| `app/engine/modification_keys.py` | `ModificationKeyHandler`: 수정키가 눌린 동안 설정된 키를 대신 누름, `normalize_key_name` |
| `app/engine/repeated_error_log.py` | `RepeatedErrorLog`: 실행 루프 반복 오류 로그를 시간 간격으로 묶음 |
| `app/domain/models.py` | `EventModel`, `ProfileModel`, `UserSettings` 계약 |
| `app/engine/capturer.py` | 화면 캡처 스레드 |
| `app/engine/screen_backend.py` | 실행 루프 화면 백엔드. Windows는 mss, macOS는 SCStream |
| `app/engine/capture_session.py` | 캡처 스레드와 편집 UI 사이의 상태 경계 |
| `app/domain/capture_geometry.py` | 캡처 박스·미리보기·돋보기 좌표, HUD 회피 위치, 테두리 사각형, `CaptureResult` |
| `app/domain/capture_render.py` | 대상 픽셀 표시·돋보기 PIL 렌더 |
| `app/presenters/capture_controller.py` | 캡처 HUD 상태와 동작: 단일 모드(작업 공간의 화면 지정), 연속 모드(빠른 이벤트 → Quick 추가), ALT 이동·CTRL 고정 |
| `app/ui/capture_hud.py` | 캡처 HUD 창(항상 위) |
| `app/ui/capture_border.py` | 캡처 영역 테두리(박스 바깥 얇은 창 4개) |
| `app/ui/mac_window.py` | macOS 오버레이 창 level·collectionBehavior(전체화면·다른 Space 위 표시) |
| `app/storage/profile_storage.py` | `profiles/*.json` 파일 CRUD, `load_profile_checked`(단일 읽기·루트 dict 검증), 메타 캐시, 백업·마이그레이션, 프로필 표시 순서 |
| `app/storage/profile_codec.py` | `profiles/*.json` 스키마 상수, PNG base64 캐시, 값 보정·검증(`ConditionTarget`·`hexparty_action` 범위), `event_to_dict`·`event_from_dict`·`profile_to_dict`·`profile_from_dict` |
| `app/storage/modkey_sets_storage.py` | `modkey_sets.json` 수정키 세트 저장 |
| `app/storage/run_sets_storage.py` | `run_sets.json` 이름 있는 실행 세트 저장 |
| `app/domain/profile_events.py` | 이벤트 복사·조건 참조, 사용처(`events_using`: 이름을 조건·게이지 조건으로 쓰는 이벤트, 목록 순서), 상태/동작 묶음과 표시 순서(=우선순위), 되돌리기 스냅숏, 자동 저장 dirty fingerprint |
| `app/domain/validation.py` | 이름 중복·순환 조건·영역 경계·타이밍 검증, 숫자 입력·시작/중지 키 검증 |
| `app/domain/run_composition.py` | 다중 프로필 실행 시 이벤트/group 네임스페이스 합성 |
| `app/domain/runtime_toggle.py` | 단축키 묶음 trigger 정규화·표시·검증 |
| `app/domain/key_codes.py` | OS별 키 이름↔키 코드 표(`KeyCodes`). OS 호출 없음 |
| `app/platform/keys.py` | `KeyUtils`(`KeyCodes` 상속): 실제 키 눌림 상태 조회(Quartz/`GetAsyncKeyState`) |
| `app/platform/key_injector.py` | `KeySimulator`: OS 키 입력 주입(Windows `SendInput`, macOS Quartz `CGEventPost`). macOS는 이벤트 키의 마우스 값(`M_LEFT`·`M_RIGHT`·`M_MIDDLE`·`MB_3`·`MB_4`·`W_UP`·`W_DN`, `mouse_codes`)도 같은 press/release로 현재 커서 위치에 보내고, 주입하는 모든 CGEvent의 `kCGEventSourceUserData`에 `SYNTHETIC_EVENT_MARK`를 넣는다(이벤트 탭이 앱 입력을 거르는 계약) |
| `app/platform/system.py` | 모니터·프로세스·macOS 권한·App Nap·Windows AppUserModelID(작업 표시줄 아이콘) 등 OS 서비스 |
| `app/platform/global_input.py` | pynput 전역 키보드·마우스 리스너 생성과 Alt·Shift 키 값(`run_input`용) |
| `app/platform/mac_hotkey_tap.py`, `app/platform/mac_key_poll.py` | macOS 시작/중지·단축키 묶음 트리거(키·수정키 조합·휠·마우스 버튼) CGEventTap과 폴링 폴백. macOS에서는 pynput 리스너를 쓰지 않는다 |
| `app/storage/app_state.py` | `app_state.json`(최근 선택·창 위치) 읽기·쓰기 |
| `app/presenters/workspace_model.py` | `WorkspaceModel`: 아래 기반 클래스를 합친 작업 공간 상태와 동작. UI는 이 클래스와 `WorkspaceError`(`workspace_state`)·`BulkAction`(`workspace_events`)을 쓴다 |
| `app/presenters/workspace_state.py` | `WorkspaceState`: 공통 상태, `WorkspaceView`·`WorkspaceError`, 실행 중 편집 정책(`guard_running`), 되돌리기, 자동 저장(`_changed`·`_save`) |
| `app/presenters/workspace_catalog.py` | `WorkspaceCatalog`: 프로필·실행 세트 목록·열기·CRUD, 실행 세트 구성, 프로필 헤더·실행 옵션 |
| `app/presenters/workspace_events.py` | `WorkspaceEvents`·`BulkAction`: 이벤트 추가·복사·삭제, 일괄 동작·일괄 조건, 순서·정렬, 그룹, 다른 프로필로 복사 |
| `app/presenters/workspace_event_editing.py` | `WorkspaceEventEditing`: 단일 이벤트 필드, 조건, 사용처 행(`usage_rows`), 타이밍·매칭 방식, 캡처 적용·화면 지우기 |
| `app/presenters/workspace_gauge.py` | `WorkspaceGauge`: 게이지 편집(칸 수·끝점·빈 칸 색·급감), 점 위치 확인, 게이지 조건 |
| `app/presenters/workspace_hexparty.py` | `WorkspaceHexParty`: HexParty 격자 위치·오토 로케이트·테스트 프로브·조건·동작 편집 |
| `app/presenters/workspace_glance.py` | `WorkspaceGlance`·`GlanceImportPlan`: Glance 게이지 스캔 결과 검증·가져오기·기존 게이지 갱신 |
| `app/ui/workspace.py` | 작업 공간 창(사이드바·목록·상세 배치, `Addons ▾` 메뉴, `retranslate()`). 상세 패널 사용처 링크로 이벤트를 고르며, 검색에 가려 있으면 검색을 지운다 |
| `app/ui/workspace_tree.py` | 가운데 목록: 상태/동작 묶음, 드래그 순서 |
| `app/ui/workspace_detail.py` | 오른쪽 상세 패널 `EventDetailPanel(QScrollArea)`: 기본 편집기(이름·종류·키·그룹·사용·단축키 묶음), 조건 표·추가, 사용처(상태·게이지는 늘, 동작은 다른 이벤트가 쓸 때만 보이고 링크로 그 이벤트를 고른다), `retranslate()`. 아래 4개 독립 `QWidget` 섹션을 합성(composition)한다 |
| `app/ui/workspace_detail_base.py` | 상세 패널 공용 상수(`PANEL_WIDTH`, `PANEL_MIN_WIDTH`)와 위젯 helper(`pil_to_pixmap`, `section_label`, `error_label`, `set_message`, `configure_auto_height_table`, `resize_auto_height_table`) |
| `app/ui/workspace_detail_screen.py` | `ScreenSectionWidget`: 화면 지정 미리보기·지우기, HUD 캡처 연결(`open_capture`), 고급 설정(타이밍·반전·모드·영역 크기), `retranslate()` |
| `app/ui/workspace_detail_gauge.py` | `GaugeSectionWidget`: 게이지 편집·게이지 조건, 점 위치 확인, 정지 화면 선택 창 |
| `app/ui/workspace_detail_hexparty.py` | `HexPartySectionWidget`: HexParty 격자·자동 위치 탐색·조건·동작 편집 및 프로브 상태 표시 |
| `app/ui/workspace_detail_bulk.py` | `BulkSectionWidget`: 다중 선택 일괄 동작(사용·단축키 묶음·그룹·조건 추가/변경/제거, 조건 행렬·요약 표) |
| `app/ui/glance_import_dialog.py` | `GlanceImportDialog`: Glance 게이지 스캔 결과 미리보기·대상 선택·가져오기 대화상자 |
| `app/ui/workspace_panels.py` | 사이드바, 프로필 헤더(이름·즐겨찾기), 실행 옵션(단축키 묶음), 실행 세트 편집 |
| `app/presenters/workspace_sidebar.py` | 사이드바 항목 종류와 항목별 동작 목록(Quick 이름 변경·삭제 없음) |
| `app/presenters/quick_capture.py` | 빠른 이벤트를 Quick 프로필 뒤에 자동 번호로 추가 |
| `app/domain/display_text.py` | 목록 묶음 제목·설명, 조건 요약, 사용처 항목(`usage_text`), 행 배지, 실행 창 콤보 표시 문자열 |
| `app/domain/event_editing.py` | 이벤트 실행 불가 사유(게이지 포함), 캡처 적용·지우기, 영역 크기 보정 |
| `app/domain/gauge.py` | 게이지 칸 좌표 균등 분할, 칸 판정(채움·빈 칸·알 수 없음), 연속 채움 칸 수, 급감·게이지 조건 판정, 칸 수 변경 시 비율 조정, 표시 문자열 |
| `app/domain/hexparty.py` | HexParty 격자 탐색·디코딩(`find_hexparty_in_image`, `decode_hexparty_grid`), 조건·동작 평가(`hexparty_condition_matches`, `evaluate_hexparty_action`), 표시 문자열 |
| `app/domain/glance.py` | Glance 게이지 6원색 분류·행 탐색(`classify_glance_primary`, `find_glance_gauges_in_image`), `DetectedGlanceGauge` |
| `app/engine/gauge_probe.py` | 작업 공간 "점 위치 확인": 실행과 같은 화면 백엔드·칸 판정으로 측정점을 한 번 읽는다(작업 스레드). 캡처는 `screen_probe.grab_rect`를 쓴다 |
| `app/engine/hexparty_probe.py` | 작업 공간 HexParty 격자 자동 탐색·현재 값 프로브(`locate_hexparty_on_screen`, `probe_hexparty_at`) |
| `app/engine/glance_probe.py` | 작업 공간 Glance 게이지 화면 스캔(`scan_glance_on_screen`) |
| `app/presenters/gauge_point_picker.py` | 게이지 마지막 칸·빈 칸 고르기: 주 화면 한 장 캡처, 커서 위치 측정점 미리보기·돋보기 계산(툴킷 무관) |
| `app/ui/point_picker.py` | 정지 화면 선택 창(주 화면 전체, 항상 위). 클릭 한 번으로 고르고 Esc·오른쪽 클릭으로 취소. 캡처 HUD와 공유 상태 없음 |
| `app/presenters/settings_form.py`, `app/ui/settings_dialog.py` | 설정 검증·저장과 설정 창 |
| `app/presenters/modkeys_form.py`, `app/ui/modkeys_dialog.py` | 수정키 세트 편집과 편집 창 |
| `app/ui/dialogs.py` | 보조 창 공용 위젯(`KeyCaptureEdit`) |
| `app/utils/i18n.py` | 언어 상태, 언어 정규화와 `txt()` 선택 helper |
| `app/utils/sounds.py`, `app/utils/notification_sound_packs.py` | 알림음 재생(miniaudio)과 사운드 팩 정의·선택 |
| `app/utils/_classic_notification_sounds.py`, `app/utils/_soft_notification_sounds.py`, `app/utils/_toggle_notification_sounds.py`, `app/utils/sound_assets.py` | base64 오디오만 담은 데이터 모듈. 손으로 고치지 않는다(soft 계열은 `uv run -m scripts.generate_soft_notification_sounds`로 생성). 한 줄이 수만 자라 `.rgignore`로 ripgrep 검색에서 뺐다 |
| `app/utils/exception_hooks.py` | 처리되지 않은 예외(메인·스레드)를 로그로 남기는 훅 |
| `app/storage/json_objects.py` | JSON 객체를 문자열 키 dict로 바꾸는 저장소 공용 helper. 저장소의 상태 파일(프로필·설정·실행 세트·수정키 세트·`app_state.json`)은 여기의 `write_text_atomic`(같은 디렉터리 `<이름>.<pid>.<tid>.tmp`에 쓰고 교체, 부모 디렉터리는 호출부가 생성, Windows 일시 잠금은 짧게 재시도)으로 쓰고, 손상된 JSON 백업은 `backup_corrupt_file`을 공용으로 쓴다. |
| `app/ui/tokens.py` | 툴킷과 무관한 색상·간격·아이콘 토큰 |
| `app/ui/style.py` | Qt 스타일 적용, 상태 배지·시작 버튼 색, 멱등 `caption()` helper, `primary_screen()`(`QScreen | None` 반환). 일반 위젯은 플랫폼 기본 스타일과 시스템 라이트/다크를 따른다 |

실제 한국어/영어 UI 문자열은 각 호출부에 두고 `txt()`로 선택한다. 의미 있는 색(상태·테두리)은 호출부에 복제하지 않고 `app/ui/tokens.py`·`app/ui/style.py`를 사용한다.

## Processor 불변조건

- 한 loop의 판정은 `cycle_decision.decide_cycle` 하나로 한다. processor는 상태 스냅숏(`current_states`, runtime toggle)을 lock 안에서 떠서 넘기고 결과를 반영만 한다. `resolve_effective_states`가 조건 체인의 유효 상태를 해석한다. 판정 불변조건은 `tests/test_cycle_decision.py`(사이클 전체)와 `tests/test_resolve_effective_states.py`(조건 체인)가 순수 함수 입력→출력으로 고정한다.
- 같은 `group_id`에서 매칭된 동작이 여러 개면 `(priority, name)`이 가장 작은 것이 실행된다. 작업 공간 목록은 그룹 안에서 같은 순서로 보이며, 드래그로 순서를 바꿀 때만 그룹 안에서 0부터 `priority`를 다시 쓴다.
- `execute_action=False` 이벤트(UI 용어: 상태)는 조건 평가에는 참여하지만 키 입력을 실행하지 않는다. `execute_action=True`는 동작이다(UI 용어). 코드 식별자(`signal`, `rule`)는 그대로 둔다.
- `wait_action=True` 동작(UI: 키 드롭다운의 "대기")은 그룹 선택에는 참여하지만 키를 누르지 않는다. 그룹에서 선택되면 그 루프에는 아래 동작이 실행되지 않으므로, 상위 동작이 자원을 기다리는 동안 하위 동작이 끼어들지 않게 막는 데 쓴다. 대기와 `key_to_enter`는 둘 중 하나만 저장한다.
- `cooldown_ms`(UI: 고급의 "쿨다운", 초 단위·소수점 2자리로 입력하고 ms 정수로 저장, 0=없음)는 동작이 키를 뗀 시점부터 그 시간 동안 같은 동작을 다시 누르지 않게 한다. 쿨다운 중인 동작은 `decide_cycle(cooling=...)`에서 실행 후보에서만 빠진다. 유효 상태는 그대로라 다른 이벤트의 조건에는 영향이 없고, 같은 그룹의 다음 순위가 대신 실행될 수 있다. 남은 시간은 processor 인스턴스가 들고 있어 실행을 멈췄다 다시 시작하면 초기화되고, runtime toggle 전환으로는 초기화되지 않는다. 상태·대기 동작에서는 입력란을 비활성화한다.
- 화면 좌표가 없는 이벤트(`EventModel.is_screenless_input`)는 조건이 하나 이상일 때만 로드하고, raw match를 True로 둔 뒤 기존 조건 AND로 판정한다. 동작이면 키를 실행하고, 상태면 파생 상태(`is_derived_state`, 목록 배지 "파생")로서 다른 이벤트의 조건으로만 쓰인다. 공통 조건을 파생 상태 하나로 묶어 여러 동작이 참조하게 하는 용도다.
- 게이지(`match_mode="gauge"`, UI: ＋ 게이지)는 상태 전용이다. 키·조건·단축키 묶음 설정은 실행에서 무시한다. 첫 칸(`latest_position`+`clicked_position`)과 마지막 칸(`gauge_end_position`, 화면 절대 좌표) 사이를 `gauge_cells`로 균등 분할하고, 각 칸 중심 픽셀이 채움 색(`ref_pixel_value`)과 완전히 같으면 칠해진 칸이다. 빈 칸 색(`gauge_empty_value`, 선택)을 정했으면 칠해지지 않은 칸은 그 색과 완전히 같아야 하고, 둘 다 아닌 칸이 하나라도 있으면 값을 알 수 없다(게이지가 사라지거나 가려지거나 페이드 중). 빈 칸 색이 없으면 채움 색이 아닌 칸은 모두 빈 칸이라, 바가 통째로 사라지면 0으로 읽힌다. 첫 칸부터 연속으로 칠해진 칸 수가 값이며, 연속이 깨지거나 칸 좌표가 캡처 밖이면 값을 알 수 없다(`None`). 시작 직후 첫 값을 읽기 전도 알 수 없다. 칸 판정은 `classify_cell`/`gauge_value_from_states` 하나를 processor와 점 위치 확인이 함께 쓴다. 빈 칸 색이 채움 색과 같으면(`gauge_colors_clash`) 실행에 로드하지 않는다. 점 위치 확인은 실행 중에는 막는다(실행 루프와 화면 스트림을 동시에 열지 않는다).
- 게이지 첫 칸만 캡처 HUD(박스 이동·고정)로 고른다. 마지막 칸과 빈 칸 색은 작업 공간 창을 숨기고 주 화면을 한 장 찍어 덮은 정지 화면 선택 창에서 클릭 한 번으로 고른다(마지막 칸은 커서를 끝으로 가정한 측정점·판정 색을 미리 그린다). 고른 순간 측정점이 게이지처럼 보이지 않으면(`gauge_pick_issues`: 둘 다 아닌 칸·화면 밖, 첫 칸부터 연속이 아닌 채움, 칸 간격 3px 미만) 막지 않고 적용한 뒤 상태 줄에 경고한다. 캡처 HUD에 게이지 전용 동작을 넣지 않는다. 선택 창은 실행 중에는 열지 않고, 실행 시작·작업 공간 닫기 때 닫는다(정지 화면이 실행 루프의 화면을 가리지 않게). 어떤 실패에서도 작업 공간 창을 다시 보인다.
- 빈 칸 색이 없는 게이지는 바가 사라지면 0으로 읽힌다. 그래서 0에서 참이 되는 게이지 조건(`true_when_hidden`: 0에서 급감이거나 급감 창이 지난 뒤 참 — 0을 포함하는 범위, 급감, `drop=False`만 있는 조건. 빈 칸 색이 있으면 이때 `?`라 꺼진다)을 가진 이벤트가 있으면 게이지 섹션의 빈 칸 색 줄 아래에 그 이벤트 이름과 함께 경고한다(`hidden_gauge_risks`, `WorkspaceGauge.gauge_hidden_warning`). 실행 불가 사유(`gauge_issues`)가 아니므로 실행을 막거나 배지를 달지 않는다.
- 게이지 조건(`gauge_conditions`)은 `resolve_effective_states`에서 기존 조건과 AND로 판정한다. 값을 모르면 그 게이지를 쓰는 조건은 모두 거짓이다(`drop=False` 포함). 프로필에 없는 게이지를 가리키는 조건도 거짓이다. 게이지 이름은 bool 조건(`conditions`) 후보가 아니며, 복사·직접 편집으로 bool 조건이 게이지를 가리키면 그 조건은 늘 거짓이다(읽힘 여부로 판정하면 `!게이지`가 못 읽을 때 참이 된다). 알려진 한계: 게이지 조건으로 켜지는 파생 상태를 다른 이벤트가 꺼짐(`False`) 조건으로 쓰면, 게이지를 못 읽을 때 파생 상태가 거짓이라 그 조건은 참이 된다(알 수 없음을 파생 상태로 전파하지 않는다).
- 급감은 게이지마다 하나(`gauge_drop_window_ms`, `gauge_drop_cells`)다. 최근 창 안의 최고값(알 수 없는 프레임 제외) − 현재값 ≥ 칸 수면 참이고, 최고값이 창에서 빠질 때까지 참으로 남는다. 쿨다운이 없으므로 그동안 긴급 동작이 매 루프 다시 눌린다(합의된 동작). 회복(값 증가)은 급감이 아니다. 알 수 없는 프레임은 기록에 넣지 않지만 그 전 기록도 지우지 않으므로, 창 안에서 가려졌다가 낮은 값으로 다시 읽히면 급감이다(가려진 사이의 실제 감소를 잡기 위한 의도된 동작).
- 게이지 값은 캡처 그룹 평가 중에 모아 두고, 한 사이클의 모든 그룹을 읽었을 때만 반영한다(`_gauge_pending` → `_commit_gauge_readings`). 값이 바뀔 때만 `on_gauge_values` 콜백을 processor 스레드에서 부르며, `RunController`가 `router.post`로 메인 스레드에 넘겨 실행 창에 보인다. 중지했거나 다른 processor로 바뀐 뒤 도착한 값은 버린다.
- HexParty(`match_mode="hexparty"`)는 상태 전용 소스로, 자동 탐색(`hexparty_auto_locate`)을 켜면 격자 위치를 화면에서 찾는다. 일괄 편집(`bulk`), 조건 순환, 게이지 조건 후보에서는 HexParty 소스를 일반 조건·게이지 대상으로 다루지 않는다. `cycle_decision`은 `unit_keys`에 매핑되지 않은 유닛을 `_unmapped_hexparty_units`로 제외해 다음 매핑 유닛을 고르며(매핑 유닛이 없으면 거짓), runtime toggle 검증·충돌 검사도 `unit_keys`를 포함한다. `target_then_skill` 연속 키 입력은 `asyncio.Lock`으로 직렬화하고, `unit_cooldown_ms`가 있으면 같은 유닛 재시전만 제한하며 동일 동적 동작의 쿨다운은 원본 이벤트 기준으로 전파한다.
- 최근 입력: processor는 동작이 실제로 키·마우스를 누른 순간(`sim.press` 성공 직후)에만 `on_key_pressed(이름, 키)`를 processor 스레드에서 부른다. 대기 동작, 이미 눌린 키라 건너뛴 경우, 수정키 대체 입력은 알리지 않고, 콜백 예외는 키 떼기를 막지 않는다. `RunController.report_key_pressed`가 시각(`time.time()`)을 재 `router.post`로 넘기며, 중지했거나 바뀐 processor의 입력은 버린다. 목록은 최신이 앞이고 10줄이며, 직전 줄과 같은 동작·키면 합쳐 `×횟수`와 마지막 시각만 바꾼다. 실행을 멈춰도 남기고 다음 시작 때 비운다. 프로필 하나로 돌면 이름에서 프로필 접두사를 뺀다.
- 이벤트를 실행에 로드할 수 있는지는 `EventModel.has_processor_inputs()` 하나로 판정한다. 실행 창 시작 가능 여부(`events_with_processor_inputs`), processor 로드(`_init_event_data`), 작업 공간 배지(`event_issues`)가 이 기준을 함께 쓰며 `tests/test_processor_inputs_consistency.py`가 일치를 검사한다. 영역 모드는 여기에 더해 processor가 캡처본에서 기준 영역을 잘라낼 수 있어야 로드된다.
- 실행 구성 오류의 종류(중복 이벤트·단축키 묶음)는 `ComposedRunSession.error_kind`로 판단한다. 오류 문구를 문자열로 검사해 분기하지 않는다.
- runtime toggle의 활성 상태와 trigger 처리는 processor와 `RunController` 사이에서 일치해야 한다.
- key press duration과 loop delay는 stop 요청에 응답할 수 있어야 한다.

## 저장 계약

- 프로필의 canonical 저장 형식은 `profiles/*.json`이다.
- `held_screenshot`은 base64 PNG로 저장한다.
- 작업 공간에서 게이지 칸 수를 바꾸면 그 게이지를 쓰는 게이지 조건을 같은 비율로 옮긴다(`rescale_gauge_conditions`: 최소 올림·최대 내림, 뒤집히면 반올림). 스핀박스로 연달아 바꾸는 동안은 처음 값에서 다시 계산하고 되돌리기 한 단계로 묶는다. 급감 기준 칸 수는 새 칸 수를 넘지 않게 줄인다.
- 이벤트의 게이지 필드(`gauge_end_position`, `gauge_empty_value`, `gauge_cells`, `gauge_drop_window_ms`, `gauge_drop_cells`)와 `gauge_conditions`(`{게이지 이름: {"min": int|null, "max": int|null, "drop": bool|null}}`)는 모든 이벤트에 저장한다. 없으면 기본값으로 읽고, 범위 밖 숫자(칸 수 2~100, 급감 창 100~10000ms, 급감 칸 1~100)는 범위 안으로 줄여 읽는다. `gauge_conditions`의 칸 범위가 0~100 밖이거나 형식이 틀린 이벤트는 `conditions`와 같이 그 이벤트만 무시하고 `load_ignored_invalid_data`를 켠다. 이름 변경·삭제·복사·다른 프로필 복사·되돌리기·다중 프로필 네임스페이스는 `conditions`와 같은 경로에서 `gauge_conditions` 키도 함께 바꾼다.
- 이벤트의 `conditions`는 작업 공간 목록 표시 순서(상태 → 그룹별 동작 → 그룹 없는 동작, 묶음 안은 `(priority, name)`)로 정렬해 저장한다. 작업 공간 편집(`WorkspaceModel._changed`)과 다른 프로필로 복사할 때 `sort_conditions_by_display_order`를 적용한다. 변경 감지 fingerprint는 조건 순서를 보지 않으므로 순서만 다른 기존 파일은 다음 실제 편집 때 정렬된다.
- 알 수 없는 JSON 항목은 로딩 실패로 앱 전체를 중단시키지 않으며, 손상된 원본을 자동 덮어쓰지 않는다.
  - `load_profile`은 읽을 수 없는 파일을 빈 프로필로 돌려주므로, 불러와 다시 쓰는 곳은 `profile_file_problem`과 `load_ignored_invalid_data`를 먼저 확인한다.
  - 작업 공간은 손상된 프로필을 열지 않고 오류를 보인 뒤 보던 항목(없으면 Quick)에 머문다. 다른 프로필로 복사할 때 대상이 손상돼 있으면 복사를 거부한다.
  - Quick이 손상됐으면 원본을 `Quick.json.broken-<시각>`으로 옮기고 빈 Quick을 만든다.
- 수정키 세트는 `modkey_sets.json`에 프로필과 분리 저장한다.
- 이름 있는 실행 세트는 `run_sets.json`에 저장한다. 실행 창은 프로필과 실행 세트를 한 콤보에서 고르며, 프로필을 고르면 `app_state.json`의 `run_set`에 `__current__`를 쓴다(예전 저장값과 같은 형식).
- 최근 선택(프로필·실행 세트), 수정키 세트, 창 위치(메인·작업 공간·캡처 HUD), 실행 창 최근 입력 접힘 여부는 `app_state.json`에 저장한다. 프로필 파일은 편집 단위로 유지하고 실행 시에만 합성한다.
- 실행은 시작 시점에 불러온 프로필을 쓴다. 작업 공간은 실행 중에도 열리며 편집은 다음 시작부터 반영된다. 실행 중에는 프로필 이름 변경·삭제를 막는다.
- 작업 공간에서 연 프로필·실행 세트가 실행 창의 실행 대상이 된다. 실행 중에 연 항목은 중지한 뒤 실행 대상이 되며, 시작 직전에 예약된 자동 저장을 먼저 끝낸다.
- 다중 프로필 실행 시 이벤트 이름·group·조건 키는 `{profile}/{token}` 내부 네임스페이스로 격리한다.
- 프로필 JSON의 미사용/legacy 키(`modification_keys`, `independent_thread` 등)는 로드 시 무시하고, `load_profile(migrate=True)` 시 canonical 스키마로 다시 저장해 디스크에서 제거한다.
- 즐겨찾기 장식 문자열은 표시 전용이며 파일 작업에는 canonical 프로필 이름을 사용한다.

## UI 정책

사용자와 합의한 결정이다. 바꾸려면 먼저 합의한다.

- 캡처 HUD는 게임 화면과 비교하기 위해 topmost를 유지한다. 작업 공간·설정·수정키 창은 topmost가 아니다.
- 캡처 박스와 겹치면 HUD는 박스 바로 옆(같은 모니터 안의 가장 가까운 쪽)으로만 비킨다. ALT로 박스를 옮기는 동안 박스가 원래 자리에서 떨어지면 돌아오고, ALT를 놓은 뒤에는 움직이지 않는다. 위치 저장은 원래 자리 기준이다.
- 캡처 HUD에는 이름만 두고 키칸은 두지 않는다. ALT로 옮긴 위치는 CTRL로 고정하기 전까지 적용되지 않는다.
- 캡처 HUD의 크기칸은 고급 밖에 상시 둔다. 미리보기·돋보기 휠은 실시간 화면(고정 전)에서만 비율을 지켜 크기를 바꾸고(고정 후에는 크기칸을 쓴다), 크기칸은 클릭으로만 포커스를 받는다(포커스가 남으면 CTRL이 무시된다). 새 크기 프레임이 오기 전에는 고정하지 않으며, 고정한 뒤에는 화살표로 고른 픽셀을 1px(Shift 10px)씩 옮긴다. 고정 후 위치나 크기를 바꾸면 CTRL로 다시 고정하기 전까지 적용되지 않는다.
- 캡처 영역 테두리는 박스 바깥쪽 얇은 창 4개로 그리며 캡처본에 찍히면 안 된다.
- Quick 프로필은 삭제·이름 변경할 수 없다. 빠른 이벤트(연속 캡처)는 Quick 뒤에 자동 번호 이름으로 추가만 하고, 실행을 시작하면 HUD를 닫는다.
- 수정키 세트 선택은 프로필·실행 세트와 독립이다.
- 실행 세트를 고르면 그 세트의 현재 프로필만 실행한다. 남은 멤버가 없으면 마지막 프로필로 대신 실행하지 않고 시작을 막는다.
- 작업 공간은 자동 저장하며 확인 대화상자 대신 되돌리기를 쓴다. 삭제·순서·일괄 변경(조건 포함)·그룹 변경과 캡처 지우기·다시 캡처는 되돌리기 대상이다.
- 일괄 조건 추가·변경은 자기 자신이거나 순환이 생기는 이벤트를 건너뛰고 건너뛴 수를 상태 줄에 알린다. 바뀐 이벤트가 없으면 되돌리기 항목을 남기지 않는다.
- 화면 지우기나 일괄 조건 추가·행렬 칸 전환으로 화면 없는 상태가 파생 상태가 되면(실행에 로드되어 조건이 맞으면 켜짐) 상태 줄에 알린다.
- 다중 선택 조건 표는 선택이 `BULK_MATRIX_MAX_EVENTS`(5)개 이하면 조건×이벤트 행렬(칸을 누르면 그 이벤트만 켜짐 → 꺼짐 → 없음, 칸마다 되돌리기 한 단계), 넘으면 켜짐·꺼짐·없음 개수 요약 표로 바뀐다. 이벤트마다 값이 다르거나 빠진 조건 이름은 warn 색으로 칠한다. 색은 `style.status_colors`(켜짐 ready, 꺼짐 error)를 쓴다.
- 다중 선택에서 상태에 없는 항목(그룹·누름 시간·랜덤·쿨다운)은 선택이 모두 동작일 때만 켜고, 섞여 있으면 비활성화하고 안내한다. 사용·단축키 묶음·조건·복사·삭제는 종류와 상관없이 허용한다. 일괄 타이밍·쿨다운은 "적용" 버튼으로만 커밋하고, 값이 다르면 칸을 비우고 "여러 값"으로 보이며, 그 칸을 비운 채 적용하면 이벤트마다 그대로 둔다(그 밖의 빈 칸은 전역 타이밍·쿨다운 없음). 바뀐 이벤트가 없으면 되돌리기 항목을 남기지 않는다.
- 키나 화면이 빠진 불완전한 이벤트도 저장하고 배지로 표시한다. 실행 시 로드 단계에서 걸러진다.
- 메인(실행) 창은 Esc로 닫지 않는다. 보조 창은 Esc로 닫는다.
- macOS 시작/중지 트리거는 설정 창에서 직접 눌러 고른다(`UserSettings.mac_start_stop_trigger`, 기본 `ALT+SHIFT`). 키 하나, 수정키 2개 이상 조합(`CMD`·`CTRL`·`ALT`·`SHIFT`, 좌우 구분·Fn 없음, 수정키+일반 키 조합 없음), 휠 위/아래, 휠 클릭(`MB_2`)·추가 버튼(`MB_3`·`MB_4`)만 받고 좌·우 클릭은 받지 않는다. 규칙은 `normalize_mac_start_stop_trigger` 하나가 저장·입력·불러오기에 공통으로 쓴다. `toggle_start_stop_mac`은 켜고 끄기만 하고, Windows용 `start_stop_key`는 macOS에서 쓰지 않는다.
- macOS 시작/중지 트리거는 실행 대상 앱이나 KeySim 자신이 앞에 있을 때, 단축키 묶음 트리거는 실행 대상 앱이 앞에 있을 때만 발동하고, 그때 트리거 입력은 앞 앱에 전달하지 않는다(가로채기). 다른 앱이 앞에 있으면 그대로 전달하므로 트리거로 중지하려면 대상 앱이나 KeySim으로 돌아오거나 중지 버튼을 쓴다. 대상 pid는 실행 전에는 선택한 대상, 실행 중에는 실행 대상이다(`RunInputController.run_pid`). 앱이 보낸 입력(`SYNTHETIC_EVENT_MARK`)은 트리거로 보지 않는다. 손쉬운 사용 권한이 없어 폴링으로 돌아가면 가로채지 못하고 마우스 트리거는 감지하지 않는다.

## 실행 대상 프로세스

- 대상 앱은 "이름 (PID)"로 고르고 PID로 식별한다. 이름만으로 비교하지 않는 이유는 같은 이름의 여러 인스턴스 중 하나를 지정하는 경우를 지키기 위해서다.
- 목록을 다시 읽을 때의 선택 규칙은 `match_process_index` 하나다: 같은 PID가 있으면 유지, 없으면 같은 이름이 정확히 하나일 때만 새 PID로 따라감, 없거나 여럿이면 선택을 비워 시작을 막는다.
- 목록을 다시 읽는 때: 시작 직전, 대상 목록을 열 때, 선택이 비었고 실행 중이 아닐 때 실행 창이 다시 활성화될 때, 새로고침 버튼·상태 배지의 새로고침.
- 실행 중 대상이 앞에 없으면 processor가 1초마다 PID 생존을 확인한다(`ProcessUtils.is_process_alive`; Windows는 `os.kill`이 신호 0에도 프로세스를 죽이므로 `OpenProcess`/`GetExitCodeProcess`). 종료됐으면 `report_target_process_lost` → 메인 스레드 `follow_restarted_target`이 목록을 다시 읽고 새 PID를 processor와 `RunInputController.run_pid`에 넣는다. 앱이 다시 뜰 때까지 반복한다.
- 저장된 대상(`app_state.json`의 `process`, 이름만)이 꺼진 채 앱을 켜면 다른 앱을 고르지 않고 선택을 비운 채 "이름 (실행 중 아님)" placeholder를 보인다. 선택이 비어 있으면 `save_state`는 저장된 이름을 덮어쓰지 않는다.
- 알려진 한계: 같은 이름의 앱 두 개 중 지정한 쪽이 실행 중 죽고 하나만 남으면 그쪽으로 따라간다(막을지 정책 미정). 시작/중지 키가 휠이면(Windows) 옛 PID가 앞에 있어야 반응한다. 종료된 PID가 다른 프로세스에 재사용되면 따라가지 않는다.

## 화면 캡처 백엔드

- macOS는 감시 영역 전체를 덮는 SCStream 하나를 연다. 콜백은 버퍼만 붙잡고 읽을 때 필요한 영역만 복사한다. mss는 쓰지 않는다(픽셀값이 달라 SCStream 기준색 프로필이 매칭되지 않는다).
- macOS 스트림 fps를 루프 주기에 맞춰 낮추는 최적화는 이득이 없다. 실측(3440×1440 전체): 앱 CPU 30fps 1.7%, 10fps 0.8%.
- Windows는 mss 적응형 grab이다. 그룹이 둘 이상인 첫 grab에서 1회 비용을 보정하고(1×1 호출 단가 `C`, 주 모니터 전체 `U_full`), `N*C > U_full*1.05`이면 외접 영역 1회 grab 후 잘라 쓰고 아니면 그룹별 grab이다. 보정 실패 시 그룹별 grab. 미리보기(N=1)는 보정하지 않는다.
- 채택하지 않은 대안: 항상 외접 grab(멀리 떨어진 그룹 2개에서 약 2.5배 느려짐), 고정 문턱 `N>=5`(기기별 비용 차를 못 따름), DXGI 교체. 실측(2560×1440): `C`≈7ms, `U_full`≈28–38ms. 벤치 스크립트는 `scripts/bench_capture_*.py`.
- Windows 잔여 위험: 멀티 모니터에서 외접 영역이 다른 모니터를 넓게 덮으면 `U_full`이 낙관적일 수 있고, 해상도·DPI 변경 후에는 실행을 다시 시작해야 재보정된다.

## 변경 체크리스트

| 변경 종류 | 필수 구현 확인 | 최소 자동 테스트 | 필요 E2E |
| --- | --- | --- | --- |
| 이벤트 스키마·복사 | `app/domain/models.py` (`has_processor_inputs` 포함), `app/domain/profile_events.py` (`EVENT_DIRTY_FIELD_NAMES` / `event_fingerprint`), `app/storage/profile_storage.py`, `app/presenters/workspace_events.py`·`workspace_event_editing.py`, `app/ui/workspace_detail*.py`, `app/presenters/capture_controller.py`, `app/engine/processor.py` | `test_event_data_conversion.py`, `test_event_copy_sync.py`, `test_profile_json_storage.py`, `test_event_dirty_fingerprint.py`, `test_processor_inputs_consistency.py` | 캡처·편집 또는 실행 의미가 바뀌면 앱과 프로필, 실제 실행 |
| 게이지 | `app/domain/models.py` (`GaugeCondition`, `is_gauge`, `has_processor_inputs`), `app/domain/gauge.py`, `app/domain/profile_events.py`, `app/storage/profile_storage.py`·`profile_codec.py`, `app/domain/run_composition.py`, `app/engine/processor.py`·`event_compiler.py`·`screen_matcher.py`·`screen_probe.py`, `app/engine/cycle_decision.py` (`gauge_conditions_match`), `app/presenters/workspace_gauge.py`, `app/ui/workspace_detail.py`·`workspace_detail_gauge.py`, `app/presenters/run_controller.py` (`report_gauge_values`), `app/ui/main_window.py` | `test_gauge.py`, `test_processor_gauge.py`, `test_profile_json_storage.py`, `test_workspace_model.py`, `test_qt_workspace.py`, `test_run_controller.py` | 실제 실행 7 |
| HexParty·Glance | `app/domain/hexparty.py`·`glance.py`, `app/storage/profile_codec.py`, `app/engine/hexparty_probe.py`·`glance_probe.py`·`screen_probe.py`·`event_compiler.py`·`screen_matcher.py`·`cycle_decision.py`·`processor.py`, `app/domain/runtime_toggle.py`, `app/presenters/workspace_hexparty.py`·`workspace_glance.py`, `app/ui/workspace_detail_hexparty.py`·`glance_import_dialog.py` | `test_hexparty.py`, `test_glance.py`, `test_processor_key_execution.py`, `test_profile_json_storage.py`, `test_workspace_model.py`, `test_qt_workspace.py` | 실제 화면 탐색·캡처 |
| 작업 공간 목록·순서 | `app/domain/profile_events.py`, `app/domain/display_text.py`, `app/presenters/workspace_events.py`, `app/ui/workspace_tree.py`, `app/ui/workspace.py` | `test_workspace_order.py`, `test_workspace_model.py`, `test_display_text.py`, `test_qt_workspace.py` | 앱과 프로필, 조건·그룹과 사용처 |
| 설정 | `UserSettings` (incl. `notification_sound_pack`, `runtime_toggle_sound_pack`, `runtime_toggle_sound_enabled`), `app/storage/settings_storage.py`, `app/presenters/settings_form.py`, `app/ui/settings_dialog.py`, `app/utils/sounds.py` / `notification_sound_packs.py`, 설정 소비 경로 | `test_settings_storage.py`, `test_settings_form.py`, `test_qt_settings_dialog.py`, `test_notification_sound_packs.py`, `test_keystroke_sounds.py` | 표시·재시작 복원·실행 동작이 바뀌면 설정과 복원 |
| runtime toggle(단축키 묶음) | 모델·저장 필드, `app/domain/runtime_toggle.py`, `app/ui/workspace_panels.py`, `app/ui/workspace_detail.py`·`workspace_detail_bulk.py`, `app/presenters/run_controller.py`·`run_input.py`·`run_readiness.py`, `app/engine/processor.py`·`cycle_decision.py` | `test_profile_json_storage.py`, `test_resolve_effective_states.py`, `test_cycle_decision.py`, `test_condition_and_core_logic.py`, `test_run_controller.py` | 실제 실행; Windows system/hotkey 변경은 Windows 필수 |
| 프로필 경로·저장 | `app/storage/profile_storage.py`, `app/storage/profile_display.py`, `app/ui/main_window.py`, `app/presenters/workspace_catalog.py`·`workspace_state.py` | `test_profile_json_storage.py`, `test_profile_display.py`, `test_qt_main_window.py`, `test_workspace_model.py` | 앱과 프로필 |
| 캡처 UI | `app/engine/capturer.py`, `app/engine/capture_session.py`, `app/domain/capture_geometry.py`, `app/domain/capture_render.py`, `app/domain/event_editing.py`, `app/presenters/capture_controller.py`, `app/ui/capture_hud.py`, `app/ui/capture_border.py`, `app/ui/workspace_detail_screen.py`, processor 입력 형식 | `test_capturer.py`, `test_capture_session.py`, `test_capture_geometry.py`, `test_capture_controller.py`, `test_qt_capture_hud.py`, `test_event_editing.py`, `test_extract_roi_and_capture.py` | 앱과 프로필, 실제 화면 캡처 |
| 실행 대상 프로세스 | `app/presenters/run_support.py` (`match_process_index`), `app/presenters/run_controller.py` (`follow_restarted_target`, `save_state`), `app/ui/main_window.py` (`refresh_processes`, `_restore_state`), `app/engine/processor.py` (`_check_target_alive`), `app/platform/system.py` (`ProcessCollector`, `ProcessUtils`) | `test_run_controller.py`, `test_qt_main_window.py`, `test_processor_key_execution.py`, `test_keystroke_utils.py` | 실제 실행 6, 설정과 복원 4; Windows 변경은 Windows 필수 |
| OS listener·권한 | `app/platform/input_router.py`, `app/platform/global_input.py`, `app/ui/dispatcher.py`, `app/presenters/run_input.py`·`run_controller.py`, `app/platform/system.py`, 관련 설정과 main-thread UI 갱신 | `test_input_router.py`, `test_run_controller.py`, `test_mac_key_poll.py`, `test_keystroke_utils.py` | 실제 실행; 변경 대상 OS에서 수행하고 Windows system/hotkey 변경은 Windows 필수 |
| 키 입력 주입 | `app/platform/key_injector.py` (`KeySimulator`), `app/engine/processor.py` (`_press_key_async`), `app/engine/modification_keys.py` (`ModificationKeyHandler`) | `test_key_injector.py`, `test_processor_key_execution.py`, `test_modification_key_handler.py` | 실제 실행; Windows `SendInput` 변경은 Windows 필수 |
| 연습 화면·수동 E2E 보조 도구 | `app/ui/practice_screen.py`, `app/presenters/practice_screen.py`, `app/ui/main_window.py`(`open_practice_screen`), `tests/e2e/smoke_logic.py`(시나리오·기대값·프로필 변환), `tests/e2e/smoke.py`(processor 생성자·`start`·`stop`·`event_data_list`, `open_screen_backend`, `ProcessUtils.is_process_active`, `save_profile`·`load_profile`을 쓴다). `tests/e2e/`에는 `test_*.py`가 없어 unittest가 부르지 않는다 | `test_e2e_smoke_logic.py`, `test_qt_practice_screen.py`, `test_qt_main_window.py` | processor·게이지·키 주입 변경 시 `uv run -m tests.e2e.smoke`(실제 키 주입·화면 캡처, 로컬 전용) |

## 테스트·검증 규칙

- `uv run -m scripts.verify`는 unittest를 빈 임시 폴더를 작업 디렉터리로 삼아 실행하고, 끝난 뒤 그 폴더에 파일이 남으면 실패한다. 앱의 저장 경로(`app_state.json`, `user_settings.json`, `run_sets.json`, `modkey_sets.json`, `profiles/`, `logs/`)는 작업 디렉터리 기준 상대경로라서, 테스트는 임시 폴더로 `os.chdir`하거나 임시 경로를 넘겨야 한다. `os.chdir` 복귀는 setUp에서 `addCleanup`으로 등록해(임시 폴더 삭제 바로 다음) 테스트 본문이 등록한 cleanup(창 닫기 → 상태 저장)보다 늦게 돌게 한다. tearDown에서 복귀하면 cleanup이 저장소 루트에서 돈다.
- verify는 테스트 출력에서 loguru 로그와 offscreen Qt 경고를 끈다. 실패 원인을 볼 때는 `LOGURU_LEVEL=DEBUG QT_LOGGING_RULES= uv run -m scripts.verify`처럼 다시 켠다.
- Windows 실기 검증 기록이 없는 항목: PySide6 전환 후 E2E 전체, 실행 중 대상 재시작 추적(`is_process_alive` Windows 분기는 mock 테스트만 있다).
- 진단용 환경변수: `KEYSIM_PROFILE_PERF=1`은 프로필 로드·저장 시간과 processor 메인 루프 1회 시간을 `[perf]`로 출력한다. `KEYSIM_WIN_SCANCODE=1`은 Windows 키 입력을 scancode 경로(`KEYEVENTF_SCANCODE`)로 보낸다.

표의 자동 테스트는 시작점이다. Qt 위젯 테스트는 `tests/qt_support.py`가 `QT_QPA_PLATFORM=offscreen`으로 실행하므로 실제 창 배치·항상 위·전체화면 위 표시·포커스는 E2E로 확인한다. 공용 계약을 추가로 건드렸다면 해당 구현을 직접 검증하는 기존 테스트까지 확장한다.

`scripts.verify`는 unittest 종료 코드도 본다. 테스트가 OK여도 Python 종료 중 PySide 정리에서 segfault가 나면 실패한다(macOS 139·245, Windows 1). 예전 E2E fixture 창(현 `app/ui/practice_screen.py`)이 자식 위젯을 부모 없이 만들어, 아직 창에 붙지 않은 레이아웃에 넣었다가 나중에 붙이던 것이 원인이었다(2026-12-01). 같은 크래시가 나면 `python -X faulthandler -m unittest discover …`로 C 스택을 얻고 모듈별로 반복 실행해 좁힌다. 새 창의 자식 위젯은 만들 때 부모를 준다.
