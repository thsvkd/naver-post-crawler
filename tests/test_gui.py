"""GUI 상태 갱신(렌더 틱 코얼레싱) 동작 테스트.

Flet 런타임 없이 ``_set_status``/``_flush_status``의 계약만 검증한다: 백그라운드에서
들어온 상태 변경은 즉시 컨트롤에 쓰지 않고 예약만 하며(deferred), 렌더 틱이 호출하는
``_flush_status``에서 최신 값 하나만 반영(coalescing)된다.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import flet as ft
import pytest

import naver_post_crawler.cookie_login as cookie_login_mod
import naver_post_crawler.gui as gui_mod
from naver_post_crawler.cookie import CookieMigration, MigrationResult, app_data_dir
from naver_post_crawler.crawler import CrawlPlan, Outcome, PostResult
from naver_post_crawler.errors import CredentialStoreError
from naver_post_crawler.failures import FailureStore
from naver_post_crawler.gui import CrawlerGUI, _first_picked_path
from naver_post_crawler.models import Post, PostMeta
from naver_post_crawler.writer import MERGED_FILENAME, write_post


def _helper_const(name: str) -> str:
    """W-4가 ``cookie_login``에 신설할 상수를 읽는다(수집 오류 대신 단언 실패로 드러나게)."""
    assert hasattr(cookie_login_mod, name), (
        f"cookie_login에 {name} 상수가 있어야 한다 — 헬퍼 모드는 환경변수로 전달한다(W-4)."
    )
    return getattr(cookie_login_mod, name)


class _FakeText:
    """``ft.Text`` 대역 — value/color/page와 update 호출 횟수만 흉내 낸다."""

    def __init__(self) -> None:
        self.value: str | None = None
        self.color: str | None = None
        self.page: object | None = object()  # None이면 flush가 건너뛰는 가드를 탄다
        self.updates = 0

    def update(self) -> None:
        self.updates += 1


def _bare_gui() -> CrawlerGUI:
    """``__init__``(``_build``·렌더 스레드)을 거치지 않고 상태 필드만 갖춘 인스턴스."""
    gui = object.__new__(CrawlerGUI)
    gui._status_lock = threading.Lock()
    gui._status_dirty = threading.Event()
    gui._app_closing = threading.Event()
    gui._status_msg = "대기 중"
    gui._status_color = None
    gui.status = _FakeText()  # type: ignore[assignment]
    return gui


def test_set_status_defers_until_flush() -> None:
    gui = _bare_gui()

    gui._set_status("수집 중… 3개", "red")

    # 예약만 하고 컨트롤에는 아직 쓰지 않는다.
    assert gui.status.value is None  # type: ignore[attr-defined]
    assert gui.status.updates == 0  # type: ignore[attr-defined]
    assert gui._status_dirty.is_set()

    gui._flush_status()

    assert gui.status.value == "수집 중… 3개"  # type: ignore[attr-defined]
    assert gui.status.color == "red"  # type: ignore[attr-defined]
    assert gui.status.updates == 1  # type: ignore[attr-defined]


def test_set_status_now_applies_immediately_without_tick() -> None:
    gui = _bare_gui()

    gui._set_status_now("블로그 아이디 또는 URL을 입력하세요.", "red")

    # 렌더 틱을 거치지 않고 곧바로 컨트롤에 반영된다.
    assert gui.status.value == "블로그 아이디 또는 URL을 입력하세요."  # type: ignore[attr-defined]
    assert gui.status.color == "red"  # type: ignore[attr-defined]
    assert gui.status.updates == 1  # type: ignore[attr-defined]
    # 틱을 쓰지 않으므로 dirty도 세우지 않는다(백그라운드 틱 스레드를 깨우지 않음).
    assert not gui._status_dirty.is_set()


def test_flush_coalesces_to_latest_value() -> None:
    gui = _bare_gui()

    for count in range(1, 101):
        gui._set_status(f"수집 중… {count}개")

    # 100번의 변경이 한 번의 flush로 합쳐져 최신 값만 반영된다.
    gui._flush_status()

    assert gui.status.value == "수집 중… 100개"  # type: ignore[attr-defined]
    assert gui.status.updates == 1  # type: ignore[attr-defined]


def test_flush_skips_when_control_not_on_page() -> None:
    gui = _bare_gui()
    gui.status.page = None  # type: ignore[attr-defined]

    gui._set_status("완료", "green")
    gui._flush_status()

    # 페이지에 붙지 않은 컨트롤은 건드리지 않는다(가드).
    assert gui.status.value is None  # type: ignore[attr-defined]
    assert gui.status.updates == 0  # type: ignore[attr-defined]


def test_ui_ticker_applies_latest_and_terminates(monkeypatch: pytest.MonkeyPatch) -> None:
    # 렌더 틱을 0초로 줄여 루프가 즉시 한 바퀴 돌게 한다(테스트 자체의 sleep은 보존).
    monkeypatch.setattr(gui_mod, "_UI_TICK_SECONDS", 0.0)
    gui = _bare_gui()

    thread = threading.Thread(target=gui._ui_ticker, daemon=True)
    thread.start()
    try:
        gui._set_status("수집 중… 42개")
        deadline = time.monotonic() + 2.0
        while gui.status.value != "수집 중… 42개" and time.monotonic() < deadline:  # type: ignore[attr-defined]
            time.sleep(0.01)
        assert gui.status.value == "수집 중… 42개"  # type: ignore[attr-defined]
    finally:
        # 종료 신호 + dirty로 wait()를 깨워 루프를 끝낸다.
        gui._app_closing.set()
        gui._status_dirty.set()
        thread.join(timeout=2.0)

    assert not thread.is_alive()


def test_ui_ticker_flushes_before_throttle_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    # 단발 상태 변경은 0.2초 throttle을 기다리지 않고 즉시 반영돼야 한다(leading edge).
    # 실제 sleep 없이 flush와 sleep의 호출 순서만 결정적으로 검증한다.
    gui = _bare_gui()
    events: list[str] = []

    def fake_sleep(_seconds: float) -> None:
        events.append("sleep")
        gui._app_closing.set()  # 한 바퀴 돈 뒤 루프를 끝낸다

    monkeypatch.setattr(gui_mod.time, "sleep", fake_sleep)
    original_flush = gui._flush_status

    def tracking_flush() -> None:
        events.append("flush")
        original_flush()

    monkeypatch.setattr(gui, "_flush_status", tracking_flush)

    gui._set_status("즉시 반영", "red")
    gui._ui_ticker()

    # flush가 throttle sleep보다 먼저 일어나고, 값도 곧바로 반영된다.
    assert events[0] == "flush"
    assert "sleep" in events
    assert events.index("flush") < events.index("sleep")
    assert gui.status.value == "즉시 반영"  # type: ignore[attr-defined]


class _FakePicked:
    def __init__(self, path: str | None) -> None:
        self.path = path


def test_first_picked_path_from_list() -> None:
    assert _first_picked_path([_FakePicked("/x/cookies.txt")]) == "/x/cookies.txt"


def test_first_picked_path_from_files_event() -> None:
    class _Event:
        files = [_FakePicked("/y/cookies.json")]

    assert _first_picked_path(_Event()) == "/y/cookies.json"


def test_first_picked_path_none_and_empty() -> None:
    assert _first_picked_path(None) is None
    assert _first_picked_path([]) is None

    class _Empty:
        files: list[object] = []

    assert _first_picked_path(_Empty()) is None


def test_ui_ticker_drains_final_status_on_shutdown() -> None:
    gui = _bare_gui()
    gui._set_status("완료", "green")
    # 이미 종료 신호가 선 상태로 진입하면 루프 본문은 건너뛰고 마지막 drain flush만
    # 수행돼야 한다(완료/중단 문구 누락 방지). 동기 호출이라 타이밍 경합이 없다.
    gui._app_closing.set()

    gui._ui_ticker()

    assert gui.status.value == "완료"  # type: ignore[attr-defined]
    assert gui.status.color == "green"  # type: ignore[attr-defined]


# -- 앱 내 웹뷰 네이버 로그인 버튼 배선 ---------------------------------------------------
# 실제 ft.Page 없이 실제 컨트롤을 만들면 미부착 컨트롤의 ``.page`` 접근이 예외를
# 던지므로(RuntimeError), _build()가 건드리는 표면만 흉내 내는 대역 페이지를 쓴다.


class _FakeWindow:
    """``page.window`` 대역 — 폭/높이 등 속성 대입만 받는다."""


class _FakeBuildPage:
    """``ft.Page`` 대역 — ``_build()``가 건드리는 표면(속성 대입·``services``·``add``)만
    흉내 낸다. 진짜 페이지 연결이 없으면 실제 컨트롤의 ``.page`` 접근 자체가 예외를
    던지므로, ``_build()`` 끝의 ``_refresh_failures``/``_refresh_cookie_status``(파일·
    환경을 건드림)는 호출부(테스트)에서 개별적으로 no-op 처리한다.
    """

    def __init__(self) -> None:
        self.services: list[object] = []
        self.window = _FakeWindow()
        self.added: tuple[object, ...] = ()

    def add(self, *controls: object) -> None:
        self.added = controls


def _bare_gui_with_build() -> CrawlerGUI:
    """``_build()``까지 실제로 실행해 컨트롤 배선을 검증하되, 파일/환경을 건드리는
    새로고침 호출은 no-op으로 막은 인스턴스를 만든다.

    ``__init__``을 건너뛰므로 ``_build()``는 영속 설정을 스스로 읽어야 한다
    (:func:`gui_mod._load_gui_settings`). 이 호출자는 앱을 새로 여는 것과 같다.
    """
    gui = object.__new__(CrawlerGUI)
    gui.page = _FakeBuildPage()  # type: ignore[assignment]
    gui._refresh_failures = lambda: None  # type: ignore[method-assign]
    gui._refresh_cookie_status = lambda: None  # type: ignore[method-assign]
    gui._build()
    return gui


def _walk_controls(node: object, seen: set[int] | None = None):
    """``page.add``에 넘긴 컨트롤 트리를 재귀 순회해 모든 컨트롤을 낸다.

    버튼을 만들기만 하고 트리에 붙이지 않으면 화면에 안 보이므로, 실제 마운트
    여부를 확인하려면 존재·배선만이 아니라 트리 도달 가능성을 봐야 한다.
    """
    if seen is None:
        seen = set()
    if node is None or isinstance(node, str) or id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_controls(item, seen)
        return
    yield node
    for attr in ("controls", "content", "title", "subtitle", "leading", "trailing", "actions"):
        yield from _walk_controls(getattr(node, attr, None), seen)


def test_advanced_options_has_naver_login_button_wired_to_handler() -> None:
    # covers: Test-7
    gui = _bare_gui_with_build()

    assert hasattr(gui, "_cookie_login")
    assert gui.cookie_login_btn.content == "네이버 로그인"  # type: ignore[attr-defined]
    assert gui.cookie_login_btn.on_click == gui._cookie_login  # type: ignore[attr-defined]
    # 버튼이 실제로 빌드된 컨트롤 트리(고급 옵션)에 마운트됐는지 — 존재·배선만으로는
    # "만들었지만 안 붙임"을 못 잡으므로 트리 도달 가능성을 단언한다.
    mounted = list(_walk_controls(gui.page.added))  # type: ignore[attr-defined]
    assert any(c is gui.cookie_login_btn for c in mounted)  # type: ignore[attr-defined]


class _FakeRunThreadPage:
    """``page.run_thread`` 대역 — 대상 콜러블을 기록만 하고 실행하지 않는다.

    실제로 실행해 버리면 오프스레드 디스패치인지(동기 호출이 아닌지) 구분할 수
    없으므로, 호출을 기록만 하는 것이 검증의 핵심이다.
    """

    def __init__(self) -> None:
        self.run_thread_calls: list[object] = []

    def run_thread(self, target: object, *args: object) -> None:
        self.run_thread_calls.append(target)


def _bare_gui_with_run_thread_page() -> tuple[CrawlerGUI, _FakeRunThreadPage]:
    gui = object.__new__(CrawlerGUI)
    fake_page = _FakeRunThreadPage()
    gui.page = fake_page  # type: ignore[assignment]
    # 저장 성공 경로가 _refresh_cookie_status를 지나므로 이관 결과가 필요하다.
    gui._migration = MigrationResult(
        CookieMigration.NOTHING, exposed=False, path=Path("/nonexistent/cafe.txt")
    )
    gui._muted_color = None
    return gui, fake_page


def test_cookie_login_dispatches_off_thread_without_synchronous_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: Test-8
    gui, fake_page = _bare_gui_with_run_thread_page()
    login_calls: list[object] = []
    save_calls: list[object] = []
    monkeypatch.setattr(gui_mod, "login_and_capture", lambda *a, **kw: login_calls.append(1))
    monkeypatch.setattr(gui_mod, "save_cookie", lambda *a, **kw: save_calls.append(a))

    gui._cookie_login(object())

    # 오프스레드로 _run_cookie_login 하나만 예약하고, UI 스레드에서 캡처/저장을
    # 동기 실행하지 않는다.
    assert fake_page.run_thread_calls == [gui._run_cookie_login]
    assert login_calls == []
    assert save_calls == []


def test_run_cookie_login_saves_and_reports_success_when_header_captured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: Test-8
    gui, _ = _bare_gui_with_run_thread_page()
    status_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        gui, "_set_cookie_status", lambda msg, color: status_calls.append((msg, color))
    )
    save_calls: list[str] = []
    monkeypatch.setattr(gui_mod, "login_and_capture", lambda *a, **kw: "NID_AUT=a; NID_SES=b")
    monkeypatch.setattr(gui_mod, "save_cookie", lambda cookie, *a, **kw: save_calls.append(cookie))

    gui._run_cookie_login()

    assert save_calls == ["NID_AUT=a; NID_SES=b"]
    assert status_calls, "성공 상태 갱신이 있어야 한다"
    assert status_calls[-1][1] == ft.Colors.GREEN


def test_run_cookie_login_skips_save_and_reports_failure_when_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: Test-8
    gui, _ = _bare_gui_with_run_thread_page()
    status_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        gui, "_set_cookie_status", lambda msg, color: status_calls.append((msg, color))
    )
    save_calls: list[str] = []
    monkeypatch.setattr(gui_mod, "login_and_capture", lambda *a, **kw: None)
    monkeypatch.setattr(gui_mod, "save_cookie", lambda cookie, *a, **kw: save_calls.append(cookie))

    gui._run_cookie_login()

    # None이면 저장하지 않아 기존 쿠키를 보존한다.
    assert save_calls == []
    assert status_calls, "실패/취소 상태 갱신이 있어야 한다"
    assert status_calls[-1][1] == ft.Colors.RED


def test_cookie_login_ignores_reentrant_click_while_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: Test-9 (R3 반영 — 진행 중 재클릭이 로그인 창을 또 띄우지 않게 재진입 가드)
    gui, fake_page = _bare_gui_with_run_thread_page()
    monkeypatch.setattr(gui_mod, "login_and_capture", lambda *a, **kw: None)
    monkeypatch.setattr(gui_mod, "save_cookie", lambda *a, **kw: None)

    gui._cookie_login(object())
    # 첫 클릭이 아직 진행 중(fake run_thread가 _run_cookie_login을 실행하지 않아 플래그
    # 미해제)일 때의 재클릭은 무시돼 두 번째 디스패치가 없어야 한다.
    gui._cookie_login(object())

    assert fake_page.run_thread_calls == [gui._run_cookie_login]


# -- 헬퍼 진입 판정(W-4) ----------------------------------------------------------------
# 주의: 여기부터의 covers 태그는 docs/handoff-velopack-migration.md §5 번호다. 위쪽
# 테스트들의 Test-7~9는 앱 내 웹뷰 로그인 기능의 이전 핸드오프 번호이며 별개 체계다.
#
# main()은 GUI와 로그인 웹뷰 헬퍼가 갈라지는 유일한 지점이다. 배포본에서는 argv를 쓸 수
# 없으므로(flet 러너의 '인자 있으면 개발자 모드' 분기) 환경변수만 보고 갈라져야 한다.


class _Exited(BaseException):
    """``exit_process`` 대역이 던지는 신호 — 진짜 종료처럼 뒤 코드를 실행시키지 않는다.

    ``BaseException``을 상속하는 이유: ``main()``이 헬퍼 실패를 삼키려고 ``Exception``을
    잡는데, 그 안에 걸리면 "종료했다"는 사실이 테스트에서 흐려진다.
    """


def _record_exit(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """``gui.exit_process``를 기록 대역으로 바꾸고 그 호출 인자 목록을 돌려준다."""
    codes: list[int] = []

    def fake_exit(code: int) -> None:
        codes.append(code)
        raise _Exited

    assert hasattr(gui_mod, "exit_process"), (
        "gui가 exit_process를 써야 한다 — SystemExit은 임베드된 인터프리터만 끝낸다"
    )
    monkeypatch.setattr(gui_mod, "exit_process", fake_exit)
    return codes


def test_main_enters_helper_when_env_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-29, helper-exit/Test-1
    # 헬퍼는 GUI 대신 로그인 웹뷰를 돌리고, 끝나면 **프로세스째** 종료해야 한다.
    # SystemExit으로 끝내면 배포본에서는 파이썬 스레드만 죽고 Flutter 러너가 살아남아,
    # 자식의 종료를 기다리는 부모가 상한(약 5분 30초)까지 매달린다.
    monkeypatch.setenv(_helper_const("HELPER_ENV"), _helper_const("HELPER_MODE"))
    monkeypatch.setattr(gui_mod, "run_helper", lambda *_a, **_kw: 7)
    monkeypatch.setattr(
        gui_mod.ft, "run", lambda *_a, **_kw: pytest.fail("헬퍼 모드에서 GUI를 띄우면 안 된다")
    )
    codes = _record_exit(monkeypatch)

    with pytest.raises(_Exited):
        gui_mod.main()

    assert codes == [7], "run_helper의 반환값을 그대로 프로세스 종료 코드로 넘겨야 한다"


def test_main_exits_the_process_even_when_the_helper_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: helper-exit/Test-2
    # 웹뷰 백엔드를 못 띄우는 등으로 run_helper가 예외를 던지면, 예전 코드에서는 파이썬
    # 스레드만 죽고 러너 프로세스가 남았다. 사용자에게는 아무 설명 없는 흰 창과 5분 30초
    # 정지로 보인다. 어떤 실패든 부모가 즉시 알 수 있게 0이 아닌 코드로 끝내야 한다.
    monkeypatch.setenv(_helper_const("HELPER_ENV"), _helper_const("HELPER_MODE"))

    def boom(*_a: object, **_kw: object) -> int:
        raise RuntimeError("웹뷰 백엔드를 찾지 못했다")

    monkeypatch.setattr(gui_mod, "run_helper", boom)
    monkeypatch.setattr(
        gui_mod.ft, "run", lambda *_a, **_kw: pytest.fail("헬퍼 모드에서 GUI를 띄우면 안 된다")
    )
    codes = _record_exit(monkeypatch)

    with pytest.raises(_Exited):
        gui_mod.main()

    assert codes and codes[0] != 0, "헬퍼가 실패했으면 0이 아닌 코드로 프로세스를 끝내야 한다"


def test_main_exits_the_process_on_a_base_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: helper-exit/Test-2
    # `except Exception`만으로는 부족하다. BaseException(SystemExit·KeyboardInterrupt)이
    # 그대로 빠져나가면 exit_process에 도달하지 못하고, 파이썬 스레드만 죽은 채 러너가
    # 프로세스를 붙잡아 부모가 상한까지 매달린다 — 고치려던 정지가 그대로 돌아온다.
    monkeypatch.setenv(_helper_const("HELPER_ENV"), _helper_const("HELPER_MODE"))

    def interrupted(*_a: object, **_kw: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(gui_mod, "run_helper", interrupted)
    monkeypatch.setattr(
        gui_mod.ft, "run", lambda *_a, **_kw: pytest.fail("헬퍼 모드에서 GUI를 띄우면 안 된다")
    )
    codes = _record_exit(monkeypatch)

    with pytest.raises(_Exited):
        gui_mod.main()

    assert codes and codes[0] != 0, "BaseException이 나도 프로세스는 끝내야 한다"


def test_main_ignores_legacy_flag_in_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-29 (argv는 더 이상 판정 근거가 아니다)
    monkeypatch.delenv(_helper_const("HELPER_ENV"), raising=False)
    monkeypatch.setattr(gui_mod.sys, "argv", ["app", "--__cookie-login", "/tmp/cookies.json"])
    monkeypatch.setattr(
        gui_mod, "run_helper", lambda *_a, **_kw: pytest.fail("argv로 헬퍼에 진입하면 안 된다")
    )
    run_calls: list[object] = []
    monkeypatch.setattr(gui_mod.ft, "run", lambda view, *_a, **_kw: run_calls.append(view))

    gui_mod.main()

    assert run_calls == [gui_mod._view]


# -- 경로 정책(W-5): 로그·출력 폴더 -----------------------------------------------------
# Velopack 설치본은 바로가기로 실행돼 cwd가 보장되지 않고, 업데이트가 설치 폴더를 통째로
# 교체한다. 로그는 앱 데이터 아래 절대 경로로, 출력 폴더 기본값은 사용자 폴더로 간다(D-12).


def _options_gui(out_value: str) -> CrawlerGUI:
    """``_read_options()``가 읽는 입력 컨트롤만 대역으로 갖춘 인스턴스."""
    gui = object.__new__(CrawlerGUI)
    gui.delay_field = SimpleNamespace(value="1.0")  # type: ignore[assignment]
    gui.retries_field = SimpleNamespace(value="3")  # type: ignore[assignment]
    gui.menu_field = SimpleNamespace(value="")  # type: ignore[assignment]
    gui.out_field = SimpleNamespace(value=out_value)  # type: ignore[assignment]
    gui.force_cb = SimpleNamespace(value=False)  # type: ignore[assignment]
    gui.cookie_field = SimpleNamespace(value="")  # type: ignore[assignment]
    gui.loglevel_dd = SimpleNamespace(value="INFO")  # type: ignore[assignment]
    return gui


def test_log_dir_is_absolute_under_app_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-26
    storage = tmp_path / "storage"
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(storage))

    log_dir = _options_gui(str(tmp_path / "out"))._read_options()["log_dir"]

    assert isinstance(log_dir, Path)
    assert log_dir != Path("logs"), "cwd 상대 'logs' 하드코딩은 설치본에서 업데이트마다 소실된다"
    assert log_dir.is_absolute()
    assert log_dir == app_data_dir() / "logs"


def test_log_dir_does_not_follow_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-26 (cwd를 옮겨도 같은 절대 경로여야 한다)
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(tmp_path / "storage"))
    first = _options_gui(str(tmp_path / "out"))._read_options()["log_dir"]
    assert isinstance(first, Path)
    # 상대 경로면 이 시점(현재 cwd)의 해석과 chdir 이후의 해석이 달라진다.
    first_resolved = first.resolve()

    workdir = tmp_path / "elsewhere"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    second = _options_gui(str(tmp_path / "out"))._read_options()["log_dir"]
    assert isinstance(second, Path)

    assert first == second
    assert first_resolved == second.resolve(), (
        "cwd가 바뀌면 가리키는 곳이 달라지는 상대 경로다 — 설치본에서 로그가 흩어진다"
    )


def test_default_output_dir_is_absolute_user_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-27
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(tmp_path / "storage"))

    default = gui_mod._default_output_dir()

    assert default != "output", "cwd 상대 기본값은 설치본에서 current\\output에 쌓인다"
    assert Path(default).is_absolute()
    # 사용자 폴더 기반이어야 한다(앱 데이터/설치 폴더 안이 아님).
    assert Path(default).is_relative_to(Path.home())


def test_gui_settings_live_under_app_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-27 (영속 위치가 앱 데이터 아래여야 업데이트로 교체돼도 살아남는다)
    storage = tmp_path / "storage"
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(storage))

    assert gui_mod._gui_settings_path().parent == app_data_dir()

    gui_mod._save_gui_settings({"output_dir": str(tmp_path / "backup")})

    assert gui_mod._gui_settings_path().is_file()
    assert gui_mod._load_gui_settings()["output_dir"] == str(tmp_path / "backup")


class _FakeDirectoryPicker:
    """``ft.FilePicker`` 대역 — 폴더 선택 대화상자가 고른 경로를 그대로 돌려준다."""

    def __init__(self, path: str | None) -> None:
        self._path = path

    async def get_directory_path(self, **_kwargs: object) -> str | None:
        return self._path


def test_output_dir_defaults_then_persists_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-27
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(tmp_path / "storage"))

    # 한 번도 고른 적이 없으면 사용자 폴더 기반 절대 경로가 기본값이다.
    first = _bare_gui_with_build()
    assert first.out_field.value == gui_mod._default_output_dir()

    # 사용자가 폴더를 고른다. out_field는 실제 페이지에 붙지 않은 컨트롤이라
    # update() 호출이 예외를 던지므로 대역으로 바꾼다.
    picked = str(tmp_path / "내 백업")
    first.out_field = SimpleNamespace(value="", update=lambda: None)  # type: ignore[assignment]
    first.file_picker = _FakeDirectoryPicker(picked)  # type: ignore[assignment]
    asyncio.run(first._pick_folder(None))  # type: ignore[arg-type]

    assert first.out_field.value == picked

    # 앱을 다시 연다 — 직전 선택이 복원돼야 한다.
    second = _bare_gui_with_build()
    assert second.out_field.value == picked


# -- 자격증명 보관소 실패와 이관 결과 안내 -----------------------------------
# 주의: 여기부터의 covers 태그는 ``cred/`` 접두사를 붙여 docs/handoff-credential-storage.md
# 의 인수 기준 번호임을 밝힌다. 이 파일 위쪽의 Test-3~27은 별개 핸드오프의 번호 체계라,
# 접두사 없이 쓰면 같은 번호가 서로 다른 기준을 가리켜 추적이 불가능해진다.
#
# 저장 실패를 성공으로 표시하면 사용자는 백업이 왜 안 되는지 알 수 없고, 이관 실패를
# 알리지 않으면 업데이트 후 갑자기 로그아웃된 이유를 알 방법이 없다. 두 분기 모두
# 화면 문구가 유일한 전달 수단이므로 여기서 고정한다.


def _raise_store_error(*_args: object, **_kwargs: object) -> None:
    raise CredentialStoreError("보관소 접근 거부")


def test_update_cookie_reports_store_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-5
    gui = _bare_gui()
    status_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        gui, "_set_cookie_status", lambda msg, color: status_calls.append((msg, color))
    )
    monkeypatch.setattr(gui_mod, "parse_cookie_file", lambda _p: "NID_AUT=a")
    monkeypatch.setattr(gui_mod, "save_cookie", _raise_store_error)

    gui._update_cookie(tmp_path / "cookies.txt")

    assert status_calls, "저장 실패를 알려야 한다"
    assert status_calls[-1][1] == ft.Colors.RED
    assert "저장" in status_calls[-1][0]


def test_run_cookie_login_reports_store_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-5 (로그인은 됐는데 저장이 실패한 경우 — 성공으로 표시하면 안 된다)
    gui, _ = _bare_gui_with_run_thread_page()
    status_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        gui, "_set_cookie_status", lambda msg, color: status_calls.append((msg, color))
    )
    monkeypatch.setattr(gui_mod, "login_and_capture", lambda *a, **kw: "NID_AUT=a; NID_SES=b")
    monkeypatch.setattr(gui_mod, "save_cookie", _raise_store_error)

    gui._run_cookie_login()

    assert status_calls[-1][1] == ft.Colors.RED
    assert not gui._cookie_login_busy, "실패해도 재진입 가드는 풀려야 한다"


def _result(
    outcome: CookieMigration = CookieMigration.NOTHING,
    *,
    exposed: bool = False,
    path: Path | None = None,
) -> MigrationResult:
    return MigrationResult(outcome, exposed=exposed, path=path or Path("/nonexistent/cafe.txt"))


def _cookie_status_gui(monkeypatch: pytest.MonkeyPatch, migration: MigrationResult):
    gui = _bare_gui()
    gui._migration = migration
    gui._muted_color = None
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(gui, "_set_cookie_status", lambda msg, color: calls.append((msg, color)))
    return gui, calls


def test_cookie_status_warns_after_a_lost_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-12b
    gui, calls = _cookie_status_gui(monkeypatch, _result(CookieMigration.LOST))
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: None)

    gui._refresh_cookie_status()

    assert calls[-1][1] == ft.Colors.RED
    assert "네이버 로그인" in calls[-1][0], "무엇을 해야 하는지 알려야 한다"


def test_cookie_status_stays_neutral_when_nothing_was_migrated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: cred/Test-12b (평문 파일이 없던 대부분의 실행에서 경고를 띄우면 안 된다)
    gui, calls = _cookie_status_gui(monkeypatch, _result())
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: None)

    gui._refresh_cookie_status()

    assert calls[-1][1] != ft.Colors.RED
    assert calls[-1][0] == "저장된 쿠키: 없음"


def test_cookie_status_drops_the_warning_once_a_cookie_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: cred/Test-12b (재로그인하면 안내가 저절로 사라져야 한다)
    gui, calls = _cookie_status_gui(monkeypatch, _result(CookieMigration.LOST))
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: "NID_AUT=a")

    gui._refresh_cookie_status()

    assert calls[-1][1] == ft.Colors.GREEN


def test_build_runs_the_legacy_cookie_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-8
    # 이관 호출부를 gui.main()에서 _build()로 옮겼다. "여전히 불리는가"를 고정하지 않으면
    # 이 변경의 존재 이유를 지워도 스위트가 통과한다(실제로 뮤테이션이 생존했다).
    calls: list[int] = []

    def fake() -> CookieMigration:
        calls.append(1)
        return CookieMigration.NOTHING

    monkeypatch.setattr(gui_mod, "migrate_legacy_cookie", fake)

    gui = _bare_gui_with_build()

    assert calls == [1], "창을 만들 때 이관을 정확히 한 번 실행해야 한다"
    assert gui._migration is CookieMigration.NOTHING, "결과를 보관해야 화면에 반영할 수 있다"


def test_cookie_status_warns_about_a_leftover_plaintext_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-12b
    # 평문을 지우지 못하면 보관소 저장이 성공했더라도 자격증명이 디스크에 남는다.
    leftover = tmp_path / "cafe_cookie.txt"
    leftover.write_text("NID_AUT=a", encoding="utf-8")
    gui, calls = _cookie_status_gui(
        monkeypatch, _result(CookieMigration.MOVED, exposed=True, path=leftover)
    )
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: "NID_AUT=a")

    gui._refresh_cookie_status()

    assert calls[-1][1] == ft.Colors.RED
    assert "직접 삭제" in calls[-1][0]
    assert str(leftover) in calls[-1][0], "어느 파일을 지워야 하는지 알려야 한다"


def test_leftover_warning_clears_once_the_file_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-12b (사용자가 직접 지우면 경고가 저절로 걷혀야 한다)
    gui, calls = _cookie_status_gui(
        monkeypatch,
        _result(CookieMigration.MOVED, exposed=True, path=tmp_path / "already-deleted.txt"),
    )
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: "NID_AUT=a")

    gui._refresh_cookie_status()

    assert calls[-1][1] == ft.Colors.GREEN


def test_exposure_warning_survives_a_successful_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-12b
    # 사용자가 빨간 경고를 보고 '네이버 로그인'을 눌러 저장에 성공하면, 초록 성공 문구가
    # 경고를 덮어 문제가 해결됐다고 오해하게 된다. 평문은 그대로 디스크에 있다.
    leftover = tmp_path / "cafe_cookie.txt"
    leftover.write_text("NID_AUT=a", encoding="utf-8")
    gui, calls = _cookie_status_gui(
        monkeypatch, _result(CookieMigration.MOVED, exposed=True, path=leftover)
    )
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: "NID_AUT=a")

    gui._refresh_cookie_status("네이버 로그인 완료 — 쿠키를 저장했습니다. ✓")

    assert calls[-1][1] == ft.Colors.RED, "저장 성공 문구가 노출 경고를 덮으면 안 된다"


def test_exposure_and_loss_together_tell_the_user_to_log_in_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-12b
    # 노출과 손실이 겹치면, 안내대로 파일부터 지운 사용자는 다음 실행에서 이관될 수도
    # 있었던 **유일한 쿠키 사본**을 없앤다. 순서를 뒤집어 안내해야 한다.
    leftover = tmp_path / "cafe_cookie.txt"
    leftover.write_text("NID_AUT=a", encoding="utf-8")
    gui, calls = _cookie_status_gui(
        monkeypatch, _result(CookieMigration.LOST, exposed=True, path=leftover)
    )
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: None)

    gui._refresh_cookie_status()

    message = calls[-1][0]
    assert calls[-1][1] == ft.Colors.RED
    assert "네이버 로그인" in message, "로그인이 풀렸다는 사실이 사라지면 안 된다"
    assert message.index("네이버 로그인") < message.index("지워"), "재로그인이 삭제보다 먼저다"


def test_successful_save_routes_through_the_status_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-12b
    # 성공 문구를 _set_cookie_status로 직접 쓰면 노출 경고보다 뒤에 덮어써진다. 우선순위가
    # 한 곳(_refresh_cookie_status)에서만 결정되도록 배선 자체를 고정한다.
    gui = _bare_gui()
    gui.cookie_field = _FakeText()  # type: ignore[assignment]
    gui.cookie_field.page = None
    seen: list[str | None] = []
    monkeypatch.setattr(gui, "_refresh_cookie_status", lambda success=None: seen.append(success))
    monkeypatch.setattr(gui_mod, "parse_cookie_file", lambda _p: "NID_AUT=a")
    monkeypatch.setattr(gui_mod, "save_cookie", lambda *a, **kw: None)

    gui._update_cookie(tmp_path / "cookies.txt")

    assert seen and seen[0] is not None, "성공 문구도 상태 판정을 거쳐야 한다"


def test_successful_login_routes_through_the_status_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: cred/Test-12b
    gui, _ = _bare_gui_with_run_thread_page()
    seen: list[str | None] = []
    monkeypatch.setattr(gui, "_refresh_cookie_status", lambda success=None: seen.append(success))
    monkeypatch.setattr(gui_mod, "login_and_capture", lambda *a, **kw: "NID_AUT=a")
    monkeypatch.setattr(gui_mod, "save_cookie", lambda *a, **kw: None)

    gui._run_cookie_login()

    assert seen and seen[0] is not None, "성공 문구도 상태 판정을 거쳐야 한다"


def test_stale_loss_notice_disappears_after_a_successful_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-12b
    # 노출+손실 상태에서 재로그인에 성공했는데도 "로그인도 풀렸습니다"가 그대로 나오면,
    # 이미 한 일을 다시 하라는 말이 되어 사용자는 로그인이 안 먹은 줄 안다.
    leftover = tmp_path / "cafe_cookie.txt"
    leftover.write_text("NID_AUT=a", encoding="utf-8")
    gui, calls = _cookie_status_gui(
        monkeypatch, _result(CookieMigration.LOST, exposed=True, path=leftover)
    )
    monkeypatch.setattr(gui_mod, "load_cookie", lambda: "NID_AUT=new")

    gui._refresh_cookie_status()

    message = calls[-1][0]
    assert calls[-1][1] == ft.Colors.RED, "평문은 아직 남아 있으므로 경고는 유지된다"
    assert "풀렸습니다" not in message, "방금 로그인했는데 로그인이 풀렸다고 하면 안 된다"
    assert str(leftover) in message, "지워야 할 파일은 계속 알려야 한다"


# -- 전체 합본 txt(merged) 생성 배선 -----------------------------------------------
# docs/handoff-merged-txt.md §4 인수 기준. covers 태그는 그 문서의 Test-N.
# _crawl()이 완료 직전(_finish 호출 전)에 write_merged를 부르는지를, 실제 파일을
# 남기는 가짜 크롤러로 _crawl()을 직접 호출해(스레드 디스패치는 건너뛴다) 검증한다.


class _FakeCrawlPage:
    """``_crawl()``이 건드리는 ``page.update()``만 흉내내는 대역."""

    def update(self) -> None:
        return None


class _FakeSource:
    """``with client:``만 통과시키는 대역 — 실제 네트워크는 만들지 않는다."""

    def __enter__(self) -> _FakeSource:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


_MERGE_META_BASE_MS = 1692576000000  # 2023-08-21 09:00 KST


def _gui_meta(log_no: int, title: str) -> PostMeta:
    return PostMeta(
        log_no=log_no, title=title, add_date_ms=_MERGE_META_BASE_MS, is_anniversary=False
    )


class _GuiScriptedCrawler:
    """``_crawl()``이 기대하는 최소 인터페이스(``build_plan(on_collect=)``·``run``)를
    흉내내며, 실제로 ``write_post``로 파일을 남기는 가짜 크롤러.
    """

    def __init__(
        self,
        out_dir: Path,
        posts: list[Post],
        *,
        stop_after: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._out_dir = out_dir
        self._posts = posts
        self._stop_after = stop_after
        self._stop_event = stop_event

    def build_plan(self, on_collect: object = None) -> CrawlPlan:
        return CrawlPlan(targets=[p.meta for p in self._posts], skipped_anniversary=0)

    def run(self, plan: CrawlPlan):
        for seq, meta in enumerate(plan.targets, start=1):
            post = next(p for p in self._posts if p.meta.log_no == meta.log_no)
            if self._stop_after is not None and seq == self._stop_after + 1:
                # 중지 버튼을 누른 상황을 흉내낸다. 실제 Crawler._process_one
                # (crawler.py:177-179)처럼 파일은 이미 쓴 뒤에 결과를 yield한다 —
                # _crawl()의 바깥 루프가 이 결과를 받자마자 중단 플래그를 보고
                # counts에서는 버리지만, 디스크에는 이 글이 이미 남아 있다.
                assert self._stop_event is not None
                path = write_post(self._out_dir, seq, post)
                self._stop_event.set()
                yield PostResult(seq, plan.total, meta, Outcome.WRITTEN, path=path)
                return
            path = write_post(self._out_dir, seq, post)
            yield PostResult(seq, plan.total, meta, Outcome.WRITTEN, path=path)


def _crawl_ready_gui(out_dir: Path) -> CrawlerGUI:
    """``_crawl()``을 직접 호출하는 데 필요한 컨트롤만 갖춘 인스턴스.

    합본 배선(``gui.py:679`` ``self._finish(...)`` 직전)을 검증하려면 실제 크롤링
    흐름(``_crawl``)을 타야 하므로, 스레드 디스패치(``_start``)는 건너뛰고 이 헬퍼로
    준비한 인스턴스에서 ``_crawl()``을 직접 호출한다.
    """
    gui = object.__new__(CrawlerGUI)
    gui.page = _FakeCrawlPage()  # type: ignore[assignment]
    gui._status_lock = threading.Lock()
    gui._status_dirty = threading.Event()
    gui._app_closing = threading.Event()
    gui._status_msg = "대기 중"
    gui._status_color = None
    gui.status = _FakeText()  # type: ignore[assignment]
    gui._stop = threading.Event()
    gui.log_view = SimpleNamespace(controls=[], update=lambda: None)  # type: ignore[assignment]
    gui.progress = SimpleNamespace(value=0, update=lambda: None)  # type: ignore[assignment]
    gui.counts_text = SimpleNamespace(value="", update=lambda: None)  # type: ignore[assignment]
    gui.open_btn = SimpleNamespace(disabled=True)  # type: ignore[assignment]
    gui.start_btn = SimpleNamespace(disabled=False)  # type: ignore[assignment]
    gui.stop_btn = SimpleNamespace(disabled=True)  # type: ignore[assignment]
    gui.blog_field = SimpleNamespace(value="테스트블로그", disabled=False)  # type: ignore[assignment]
    gui.out_field = SimpleNamespace(value=str(out_dir), disabled=False)  # type: ignore[assignment]
    gui.browse_btn = SimpleNamespace(disabled=False)  # type: ignore[assignment]
    gui.force_cb = SimpleNamespace(value=False, disabled=False)  # type: ignore[assignment]
    gui.delay_field = SimpleNamespace(value="0")  # type: ignore[assignment]
    gui.retries_field = SimpleNamespace(value="0")  # type: ignore[assignment]
    gui.menu_field = SimpleNamespace(value="")  # type: ignore[assignment]
    gui.cookie_field = SimpleNamespace(value="")  # type: ignore[assignment]
    gui.loglevel_dd = SimpleNamespace(value="INFO")  # type: ignore[assignment]
    gui.retry_cb = SimpleNamespace(value=True)  # type: ignore[assignment]
    return gui


class _GuiAllSkippedCrawler:
    """이번 실행에서 새로 쓴 글이 하나도 없는(전부 ``SKIPPED_EXISTING``) 상황을 흉내낸다.

    글 자체는 ``_crawl()`` 호출 전에 ``write_post``로 폴더에 미리 심어 둔다.
    """

    def __init__(self, posts: list[Post]) -> None:
        self._posts = posts

    def build_plan(self, on_collect: object = None) -> CrawlPlan:
        return CrawlPlan(targets=[p.meta for p in self._posts], skipped_anniversary=0)

    def run(self, plan: CrawlPlan):
        for seq, meta in enumerate(plan.targets, start=1):
            yield PostResult(seq, plan.total, meta, Outcome.SKIPPED_EXISTING)


class _GuiEmptyCrawler:
    """이번 실행에서 저장된 글이 하나도 없는 상황(대상도 없고 폴더도 빈)을 흉내낸다."""

    def build_plan(self, on_collect: object = None) -> CrawlPlan:
        return CrawlPlan(targets=[], skipped_anniversary=0)

    def run(self, plan: CrawlPlan):
        return iter(())


def test_crawl_creates_merged_file_after_normal_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-18
    monkeypatch.setattr(gui_mod, "setup_logging", lambda *a, **kw: None)
    posts = [Post(meta=_gui_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in range(1, 4)]
    crawler = _GuiScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)
    gui = _crawl_ready_gui(tmp_path)
    monkeypatch.setattr(
        gui, "_build_source", lambda target, options, out_dir: (_FakeSource(), crawler, failures)
    )

    gui._crawl()

    merged = tmp_path / MERGED_FILENAME
    assert merged.exists()
    content = merged.read_text(encoding="utf-8")
    for i in range(1, 4):
        assert f"본문{i}" in content


def test_crawl_creates_merged_file_from_partial_progress_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-19
    monkeypatch.setattr(gui_mod, "setup_logging", lambda *a, **kw: None)
    posts = [Post(meta=_gui_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in range(1, 6)]
    gui = _crawl_ready_gui(tmp_path)
    crawler = _GuiScriptedCrawler(tmp_path, posts, stop_after=2, stop_event=gui._stop)
    failures = FailureStore.load(tmp_path)
    monkeypatch.setattr(
        gui, "_build_source", lambda target, options, out_dir: (_FakeSource(), crawler, failures)
    )

    gui._crawl()

    # 실제 Crawler._process_one(crawler.py:177-179)처럼 중지 시점의 글도 파일은
    # 이미 쓴 뒤 GUI 루프가 stop_event를 보고 결과(counts)만 버린다. 그 글은
    # 디스크에 남으므로 D-2("출력 폴더에 저장된 모든 글")에 따라 합본에 들어가는
    # 것이 올바른 동작이다 — GUI 카운터와 합본 건수가 1 차이 나는 것은 결함이
    # 아니라 기존 GUI 동작이다. 그래서 고정된 범위 대신 디스크의 실제 상태와
    # 합본 내용을 대조한다.
    saved_seqs = {int(p.name[:4]) for p in tmp_path.glob("[0-9]*.txt")}
    assert saved_seqs == {1, 2, 3}, "중지 시점에 이미 쓰인 글까지 디스크에 남아 있어야 한다"

    merged = (tmp_path / MERGED_FILENAME).read_text(encoding="utf-8")
    for i in saved_seqs:
        assert f"본문{i}" in merged, f"디스크에 저장된 {i}번째 글은 합본에 있어야 한다"
    for i in (4, 5):
        assert f"본문{i}" not in merged, f"저장되지 않은 {i}번째 글이 합본에 들어가면 안 된다"


def test_crawl_updates_merged_file_when_this_run_writes_nothing_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-7 / Test-8 (D-2) 배선 레벨 — 두 번째 증분 실행이 전부
    # SKIPPED_EXISTING이어도, 폴더에 이미 저장된 글로 합본이 생성·갱신돼야 한다.
    monkeypatch.setattr(gui_mod, "setup_logging", lambda *a, **kw: None)
    posts = [Post(meta=_gui_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in (1, 2, 3)]
    for seq, post in enumerate(posts, start=1):
        write_post(tmp_path, seq, post)  # 이미 저장돼 있던 글을 미리 심어 둔다.
    crawler = _GuiAllSkippedCrawler(posts)
    failures = FailureStore.load(tmp_path)
    gui = _crawl_ready_gui(tmp_path)
    monkeypatch.setattr(
        gui, "_build_source", lambda target, options, out_dir: (_FakeSource(), crawler, failures)
    )

    gui._crawl()

    merged = tmp_path / MERGED_FILENAME
    assert merged.exists(), "새로 쓴 글이 0건이어도 폴더에 저장된 글로 합본이 만들어져야 한다"
    content = merged.read_text(encoding="utf-8")
    for i in (1, 2, 3):
        assert f"본문{i}" in content


def test_crawl_completion_status_mentions_the_merged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-20 (GUI)
    monkeypatch.setattr(gui_mod, "setup_logging", lambda *a, **kw: None)
    posts = [Post(meta=_gui_meta(1, "글 하나"), url="u1", body="본문1")]
    crawler = _GuiScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)
    gui = _crawl_ready_gui(tmp_path)
    monkeypatch.setattr(
        gui, "_build_source", lambda target, options, out_dir: (_FakeSource(), crawler, failures)
    )

    gui._crawl()
    gui._flush_status()  # 렌더 틱 없이 예약된 상태를 즉시 반영한다.

    assert MERGED_FILENAME in gui.status.value, (
        "완료 상태 표시에서 합본 위치를 확인할 수 있어야 한다"
    )


def test_crawl_completion_status_omits_the_merged_file_when_nothing_was_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-20 (GUI, 부정 케이스) — D-9: 저장된 글이 0건이면 합본을 만들지
    # 않는다. 파일명 상수의 부분 문자열만 확인하는 구현은 합본 생성 여부와 무관하게
    # 안내를 찍어 이 케이스를 놓친다.
    monkeypatch.setattr(gui_mod, "setup_logging", lambda *a, **kw: None)
    crawler = _GuiEmptyCrawler()
    failures = FailureStore.load(tmp_path)
    gui = _crawl_ready_gui(tmp_path)
    monkeypatch.setattr(
        gui, "_build_source", lambda target, options, out_dir: (_FakeSource(), crawler, failures)
    )

    gui._crawl()
    gui._flush_status()  # 렌더 틱 없이 예약된 상태를 즉시 반영한다.

    assert not (tmp_path / MERGED_FILENAME).exists()
    assert MERGED_FILENAME not in gui.status.value, "합본이 없는데 합본 위치를 안내하면 안 된다"


def test_crawl_restores_the_ui_when_merge_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-22 — D-11(R3 리뷰 H-1). ``_crawl()``은 ``page.run_thread``
    # (gui.py:620)로 도는 백그라운드 스레드다. write_merged가 예외를 던지면
    # ``self._finish(...)``에 도달하지 못해 ``_set_running(False)``가 실행되지
    # 않고, 시작 버튼이 비활성 상태로 앱을 재시작할 때까지 고착된다. 예외를
    # 삼키기만 하고 버튼·상태를 복원하지 않는 구현도 통과하지 못하도록, 버튼
    # 상태와 상태 문구를 직접 단언한다.
    monkeypatch.setattr(gui_mod, "setup_logging", lambda *a, **kw: None)
    posts = [Post(meta=_gui_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in (1, 2)]
    crawler = _GuiScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)
    gui = _crawl_ready_gui(tmp_path)
    monkeypatch.setattr(
        gui, "_build_source", lambda target, options, out_dir: (_FakeSource(), crawler, failures)
    )

    def _boom(out_dir: Path) -> Path | None:
        raise OSError("디스크 가득 참")

    monkeypatch.setattr(gui_mod, "write_merged", _boom)

    # "예외가 안 난다"만 확인하면 부족하다 — 예외를 조용히 삼키기만 해도 이
    # 형태로는 통과해버린다. 그래서 버튼·상태 단언을 반드시 뒤따르게 한다.
    raised: list[BaseException] = []
    try:
        gui._crawl()
    except Exception as exc:  # pragma: no cover - RED 상태에서만 걸린다
        raised.append(exc)

    assert not raised, f"_crawl()이 예외를 밖으로 던지면 안 된다: {raised!r}"
    # _set_running(False)에 도달했는지 — 시작 버튼 재활성화·중지 버튼 비활성화.
    assert gui.start_btn.disabled is False, "합본 실패로 시작 버튼이 고착되면 안 된다"
    assert gui.stop_btn.disabled is True, "합본 실패로 중지 버튼이 고착되면 안 된다"
    gui._flush_status()  # 렌더 틱 없이 예약된 상태를 즉시 반영한다.
    assert "합본" in gui.status.value, "상태 문구가 합본 실패를 알려야 한다"
    # 이미 저장된 개별 글 파일은 그대로 남아 있다(데이터 손실 없음).
    assert list(tmp_path.glob("0001_*.txt")), "합본이 실패해도 개별 글 파일은 남아 있어야 한다"
    assert list(tmp_path.glob("0002_*.txt")), "합본이 실패해도 개별 글 파일은 남아 있어야 한다"
