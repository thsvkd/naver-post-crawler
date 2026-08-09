"""웹뷰 헬퍼 쿠키 정규화 및 부모↔헬퍼 계약 파서 테스트.

pywebview 6.2.1 스파이크 실증(핸드오프 §4)에 따르면 ``get_cookies()``는
``list[http.cookies.SimpleCookie]``를 돌려주고, 헬퍼 서브프로세스는 결과를 stdout에
JSON 한 줄로 반환한다(핸드오프 §2). 이 두 계약을 검증한다.

여기에 더해 ``flet build`` 배포본을 위한 헬퍼 기동 계약(W-4)을 잠근다. flet 러너의
Dart 진입점은 **명령행 인자가 하나라도 있으면 개발자 모드**로 판정해 파이썬을 아예
실행하지 않으므로, 헬퍼 모드와 결과 파일 경로를 argv가 아니라 환경변수로 넘겨야 한다.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from collections.abc import Callable
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace

import pytest

import naver_post_crawler.cookie_login as cookie_login_mod
from naver_post_crawler.cookie import format_cookie_header
from naver_post_crawler.cookie_login import (
    login_and_capture,
    normalize_cookies,
    parse_helper_output,
)

# 재설계 이전(argv 방식)에 쓰던 헬퍼 플래그. 상수 자체는 사라질 수 있으므로 임포트하지
# 않고 문자열로 고정해 둔다 — "이 문자열이 커맨드에 다시 나타나면 안 된다"가 계약이다.
_LEGACY_HELPER_FLAG = "--__cookie-login"

# W-4가 신설할 이름들. 아직 없을 때 모듈 수집 자체가 깨지지 않도록 모듈 속성으로 접근한다
# (수집 오류는 "무엇을 단언하려 했는지"를 가린다).
_HELPER_ENV = "HELPER_ENV"  # 헬퍼 모드를 알리는 환경변수 이름을 담은 상수의 이름
_HELPER_MODE = "HELPER_MODE"  # 그 환경변수에 넣을 값
_HELPER_RESULT_ENV = "HELPER_RESULT_ENV"  # 결과 파일 경로를 넘기는 환경변수 이름


def _const(name: str) -> str:
    """``cookie_login``이 정의해야 할 상수를 읽는다(없으면 그 사실이 그대로 실패로 드러난다)."""
    assert hasattr(cookie_login_mod, name), (
        f"cookie_login에 {name} 상수가 있어야 한다 — 헬퍼 모드는 환경변수로 전달한다(W-4)."
    )
    return getattr(cookie_login_mod, name)


def _simple_cookie(name: str, value: str, domain: str) -> SimpleCookie:
    """pywebview의 ``get_cookies()``가 돌려주는 형태 — 쿠키 1개당 SimpleCookie 1개."""
    sc: SimpleCookie = SimpleCookie()
    sc[name] = value
    sc[name]["domain"] = domain
    return sc


# -- normalize_cookies: pywebview SimpleCookie 리스트 -> (name, value, domain) 삼중쌍 ---


def test_normalize_cookies_converts_simplecookie_list_to_triples() -> None:
    # covers: Test-3
    raw = [
        _simple_cookie("NID_AUT", "AUTVALUE", ".naver.com"),
        _simple_cookie("NID_SES", "SESVALUE", ".naver.com"),
    ]

    assert normalize_cookies(raw) == [
        ("NID_AUT", "AUTVALUE", ".naver.com"),
        ("NID_SES", "SESVALUE", ".naver.com"),
    ]


def test_normalize_cookies_empty_input_returns_empty_list() -> None:
    # covers: Test-3
    assert normalize_cookies([]) == []


# -- parse_helper_output: 헬퍼 stdout(JSON 한 줄) -> naver 헤더 문자열 or None -----------


def test_parse_helper_output_captured_returns_naver_header() -> None:
    # covers: Test-4
    cookies = [
        {"name": "NID_AUT", "value": "AUTVALUE", "domain": ".naver.com"},
        {"name": "NID_SES", "value": "SESVALUE", "domain": ".naver.com"},
        {"name": "OTHER", "value": "X", "domain": ".google.com"},  # naver 아님 -> 제외
    ]
    stdout = json.dumps({"status": "captured", "cookies": cookies})
    expected = format_cookie_header([(c["name"], c["value"], c["domain"]) for c in cookies])

    result = parse_helper_output(0, stdout)

    assert result == expected
    assert result == "NID_AUT=AUTVALUE; NID_SES=SESVALUE"


def test_parse_helper_output_returns_none_when_status_timeout() -> None:
    # covers: Test-5
    stdout = json.dumps({"status": "timeout", "cookies": []})
    assert parse_helper_output(0, stdout) is None


def test_parse_helper_output_returns_none_when_captured_without_nid_aut() -> None:
    # covers: Test-5 (status는 captured여도 NID_AUT가 없으면 로그인 미완료로 취급)
    stdout = json.dumps(
        {
            "status": "captured",
            "cookies": [{"name": "NID_SES", "value": "SESVALUE", "domain": ".naver.com"}],
        }
    )
    assert parse_helper_output(0, stdout) is None


def test_parse_helper_output_returns_none_for_nonzero_returncode() -> None:
    # covers: Test-6 (헬퍼 프로세스 자체가 실패 종료한 경우 — 내용이 유효해도 무시)
    stdout = json.dumps(
        {
            "status": "captured",
            "cookies": [{"name": "NID_AUT", "value": "A", "domain": ".naver.com"}],
        }
    )
    assert parse_helper_output(1, stdout) is None


def test_parse_helper_output_returns_none_for_invalid_json() -> None:
    # covers: Test-6 (예외를 던지지 않고 None으로 부모 크래시를 막는다)
    assert parse_helper_output(0, "not json") is None


def test_parse_helper_output_returns_none_for_empty_stdout() -> None:
    # covers: Test-6
    assert parse_helper_output(0, "") is None


# -- login_and_capture: 부모↔헬퍼 서브프로세스 배선(R3 리뷰 반영) -----------------------


def _helper_result_path(kwargs: dict[str, object]) -> Path:
    """runner에 넘어온 env에서 헬퍼가 써야 할 결과 파일 경로를 꺼낸다."""
    env = kwargs["env"]
    assert isinstance(env, dict), "부모는 헬퍼에 env를 넘겨야 한다(결과 경로 전달 수단)"
    return Path(env[_const(_HELPER_RESULT_ENV)])


def test_login_and_capture_parses_helper_result_file() -> None:
    # covers: Test-10 (R3 추가 — 헬퍼가 결과 파일에 쓴 JSON을 읽어 헤더로 파싱한다)
    def fake_runner(_cmd: list[str], **kwargs: object) -> object:
        # 헬퍼 대역: 환경변수로 지정된 결과 경로에 captured JSON을 쓴다.
        _helper_result_path(kwargs).write_text(
            json.dumps(
                {
                    "status": "captured",
                    "cookies": [
                        {"name": "NID_AUT", "value": "a", "domain": ".naver.com"},
                        {"name": "NID_SES", "value": "b", "domain": ".naver.com"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    assert login_and_capture(runner=fake_runner) == "NID_AUT=a; NID_SES=b"


def test_login_and_capture_returns_none_when_helper_writes_nothing() -> None:
    # covers: Test-10 (헬퍼가 결과 파일을 안 남기면(크래시/취소) None)
    def fake_runner(_cmd: list[str], **_kwargs: object) -> object:
        return SimpleNamespace(returncode=0)  # 결과 파일 미기록

    assert login_and_capture(runner=fake_runner) is None


def test_login_and_capture_returns_none_on_subprocess_timeout() -> None:
    # covers: Test-11 (R3 M1 — 헬퍼가 시간 내 안 끝나면 부모가 타임아웃으로 None)
    def fake_runner(cmd: list[str], **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd, float(kwargs.get("timeout", 0)))  # type: ignore[arg-type]

    assert login_and_capture(runner=fake_runner) is None


# -- 헬퍼 기동 계약: argv -> 환경변수(W-4) ----------------------------------------------
# 주의: 여기부터의 covers 태그는 docs/handoff-velopack-migration.md §5 번호다. 위쪽
# 테스트들의 Test-3~11은 앱 내 웹뷰 로그인 기능의 이전 핸드오프 번호이며 별개 체계다.
#
# flet 러너의 Dart 진입점은 인자가 하나라도 있으면 개발자 모드로 판정해 파이썬을 실행하지
# 않는다. 그래서 헬퍼 모드/결과 경로는 argv가 아니라 환경변수로만 전달해야 하고, 헬퍼
# 진입 판정도 같은 환경변수를 읽어야 한다. 실제 로그인 창이 뜨는지는 Test-43(실기) 몫이다.


def test_helper_command_carries_no_flag_in_bundled_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-29
    # flet build 배포본 신호(FLET_APP_STORAGE_DATA)가 선 상태 — sys.frozen은 PyInstaller
    # 전용이라 flet build에서는 서지 않으므로 판정 근거로 쓰면 안 된다.
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(tmp_path / "storage"))
    monkeypatch.delenv(_const(_HELPER_ENV), raising=False)

    cmd = cookie_login_mod._helper_command()

    assert cmd, "헬퍼 실행 커맨드가 비어 있으면 안 된다"
    assert all(_LEGACY_HELPER_FLAG not in part for part in cmd), (
        f"argv에 헬퍼 플래그가 남아 있으면 flet 러너가 개발자 모드로 빠진다: {cmd}"
    )
    assert all(_const(_HELPER_MODE) not in part for part in cmd), (
        f"헬퍼 모드는 argv가 아니라 환경변수로만 전달해야 한다: {cmd}"
    )


def test_helper_command_carries_no_flag_in_dev_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: Test-29
    monkeypatch.delenv("FLET_APP_STORAGE_DATA", raising=False)
    monkeypatch.delenv(_const(_HELPER_ENV), raising=False)

    cmd = cookie_login_mod._helper_command()

    assert all(_LEGACY_HELPER_FLAG not in part for part in cmd), (
        f"개발 실행에서도 헬퍼 플래그를 argv로 넘기지 않는다: {cmd}"
    )


def test_helper_env_carries_mode_and_result_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-29
    monkeypatch.setenv("NPC_TEST_SENTINEL", "keep-me")
    result_path = tmp_path / "cookies.json"

    env = cookie_login_mod.helper_env(result_path)

    assert env[_const(_HELPER_ENV)] == _const(_HELPER_MODE)
    assert env[_const(_HELPER_RESULT_ENV)] == str(result_path)
    # 기존 환경을 상속해야 한다(PATH·프록시 등이 사라지면 헬퍼가 뜨지 못한다).
    assert env["NPC_TEST_SENTINEL"] == "keep-me"


def test_helper_env_drops_the_parent_runner_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: helper-exit/Test-8
    # 헬퍼는 앱 실행 파일을 다시 띄우므로 자식도 자기 Flutter 러너를 갖는다. 부모의
    # FLET_* 실행시 변수(서버 포트·콜백 소켓 등)를 물려주면 자식 러너가 그 값을 그대로
    # 재사용해 **부모의 Flet 서버 소켓을 공유**한다. 그러면 헬퍼가 끝나는 순간 부모 앱까지
    # 함께 종료된다(실측: 로그인 창을 닫자 부모 pid까지 사라짐). 자식 러너는 이 값들을
    # 스스로 세우므로 물려주지 않는 것이 옳다.
    monkeypatch.setenv("FLET_SERVER_PORT", "13650")
    monkeypatch.setenv("FLET_PYTHON_CALLBACK_SOCKET_ADDR", "127.0.0.1:13651")
    monkeypatch.setenv("FLET_APP_CONSOLE", r"C:\console.log")
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(tmp_path / "storage"))
    monkeypatch.setenv("NPC_TEST_SENTINEL", "keep-me")

    env = cookie_login_mod.helper_env(tmp_path / "cookies.json")

    leaked = sorted(k for k in env if k.startswith("FLET_"))
    assert leaked == [], f"부모 러너 변수를 물려주면 안 된다: {leaked}"
    # 러너와 무관한 환경은 그대로 남아야 한다 — 통째로 비우면 헬퍼가 아예 못 뜬다.
    assert env["NPC_TEST_SENTINEL"] == "keep-me"
    assert env[_const(_HELPER_ENV)] == _const(_HELPER_MODE)


def test_is_helper_mode_reads_env_not_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-29
    helper_env_name = _const(_HELPER_ENV)
    monkeypatch.setattr(sys, "argv", ["app", _LEGACY_HELPER_FLAG, "/tmp/cookies.json"])
    monkeypatch.delenv(helper_env_name, raising=False)

    # argv에 옛 플래그가 있어도 헬퍼로 진입하지 않는다(판정 근거는 환경변수뿐).
    assert cookie_login_mod.is_helper_mode() is False

    monkeypatch.setenv(helper_env_name, _const(_HELPER_MODE))
    assert cookie_login_mod.is_helper_mode() is True

    monkeypatch.setenv(helper_env_name, "some-other-mode")
    assert cookie_login_mod.is_helper_mode() is False


def test_login_and_capture_passes_helper_env_to_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: Test-29 (부모가 실제로 환경변수 경로로 헬퍼를 기동한다)
    monkeypatch.delenv(_const(_HELPER_ENV), raising=False)
    seen: list[tuple[list[str], dict[str, object]]] = []

    def fake_runner(cmd: list[str], **kwargs: object) -> object:
        seen.append((cmd, kwargs))
        _helper_result_path(kwargs).write_text(
            json.dumps(
                {
                    "status": "captured",
                    "cookies": [{"name": "NID_AUT", "value": "a", "domain": ".naver.com"}],
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    assert login_and_capture(runner=fake_runner) == "NID_AUT=a"

    cmd, kwargs = seen[0]
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert env[_const(_HELPER_ENV)] == _const(_HELPER_MODE)
    assert all(_LEGACY_HELPER_FLAG not in part for part in cmd)
    # 결과 경로는 argv가 아니라 환경변수에만 있다.
    assert all(env[_const(_HELPER_RESULT_ENV)] not in part for part in cmd)


# -- 결과 파일의 노출 최소화 --------------------------------------------------
# 주의: 여기부터의 covers 태그는 ``cred/`` 접두사로 docs/handoff-credential-storage.md
# 의 번호임을 밝힌다. 이 파일에는 이미 두 개의 번호 체계가 섞여 있다(위 참고).
#
# 결과 파일에는 세션 쿠키가 평문으로 담긴다. 보관은 OS 자격증명 보관소로 옮겼지만
# 이 취득 순간의 파일은 남아 있으므로, 권한과 수명을 좁히는 것이 유일한 방어다.


def test_result_file_is_removed_as_soon_as_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-6
    # 임시 디렉터리 정리에만 맡기면, 읽은 뒤 부모가 죽었을 때 평문 쿠키가 남는다.
    # Windows %TEMP%는 자동 정리가 사실상 없고 macOS는 재부팅 때만 정리한다.
    class _KeepDir:
        """정리하지 않는 TemporaryDirectory 대역 — 명시적 삭제 여부를 관찰하려면 필요하다."""

        def __enter__(self) -> str:
            return str(tmp_path)

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(cookie_login_mod.tempfile, "TemporaryDirectory", lambda: _KeepDir())
    seen: list[Path] = []

    def fake_runner(_cmd: list[str], **kwargs: object) -> object:
        path = _helper_result_path(kwargs)
        seen.append(path)
        path.write_text(
            json.dumps(
                {
                    "status": "captured",
                    "cookies": [{"name": "NID_AUT", "value": "a", "domain": ".naver.com"}],
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    assert login_and_capture(runner=fake_runner) == "NID_AUT=a"

    assert seen, "헬퍼 대역이 결과 경로를 받지 못했다"
    assert not seen[0].exists(), "결과 파일을 읽은 즉시 지워야 한다"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 권한 비트가 없는 플랫폼")
def test_helper_writes_the_result_file_owner_only(tmp_path: Path) -> None:
    # covers: cred/Test-6
    # write_text는 0644에서 umask를 뺀 권한으로 만든다. 세션 쿠키가 담기는 파일이므로
    # 디렉터리 권한에 기대지 않고 파일 자체를 소유자 전용으로 만든다.
    result = tmp_path / "cookies.json"

    cookie_login_mod._write_result(result, "captured", [("NID_AUT", "a", ".naver.com")])

    assert result.stat().st_mode & 0o777 == 0o600


def test_result_write_failure_does_not_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-6
    # 기록 실패가 예외로 새어 나가면 완료 플래그가 서지 않아 로그인 창이 닫히지 않고,
    # 부모가 상한(약 5분 30초)까지 기다린 뒤에야 실패로 처리한다. 무증상 정지가 된다.
    def boom(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("잠김")

    monkeypatch.setattr(cookie_login_mod, "_write_result", boom)

    cookie_login_mod._write_result_safely(tmp_path / "c.json", "captured", [])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 심볼릭 링크 동작")
def test_result_file_refuses_to_follow_a_symlink(tmp_path: Path) -> None:
    # covers: cred/Test-6
    # 공격자가 결과 경로에 링크를 미리 놓아 두면 세션 쿠키가 그 대상에 쓰인다.
    target = tmp_path / "attacker.json"
    link = tmp_path / "cookies.json"
    link.symlink_to(target)

    with pytest.raises(OSError):
        cookie_login_mod._write_result(link, "captured", [("NID_AUT", "a", ".naver.com")])

    assert not target.exists(), "링크 대상에 자격증명이 쓰이면 안 된다"


def test_run_helper_writes_through_the_non_raising_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: cred/Test-6
    # _write_result_safely 자체가 예외를 삼키는지는 위에서 검증했지만, run_helper가 그것을
    # **쓰는지**는 별개다. 배선을 _write_result로 되돌리면 무증상 5분 30초 정지가 그대로
    # 돌아오는데, 그 회귀를 잡는 것은 이 테스트뿐이다.
    used: list[str] = []
    monkeypatch.setattr(
        cookie_login_mod,
        "_write_result_safely",
        lambda path, status, triples: used.append(status),
    )
    monkeypatch.setenv(_const(_HELPER_RESULT_ENV), str(tmp_path / "cookies.json"))

    captured = threading.Event()

    class _Signal:
        """``events.loaded += handler`` 를 받는 최소 대역."""

        def __init__(self) -> None:
            self.handlers: list[object] = []

        def __iadd__(self, handler: object) -> _Signal:
            self.handlers.append(handler)
            return self

    class _Window:
        def __init__(self) -> None:
            self.events = SimpleNamespace(loaded=_Signal())
            self.destroyed = False

        def get_cookies(self) -> list[SimpleCookie]:
            return [_simple_cookie("NID_AUT", "a", ".naver.com")]

        def destroy(self) -> None:
            self.destroyed = True
            captured.set()

    window = _Window()

    def fake_start(**kwargs: object) -> None:
        # private_mode를 떼면 웹뷰 엔진이 로그인 세션을 자기 프로필 저장소에 영구 기록한다.
        # 우리가 만들지도 지우지도 권한을 통제하지도 않는 위치라, 좁혀 놓은 결과 파일 옆에
        # 훨씬 오래 남는 두 번째 사본이 조용히 생긴다.
        assert kwargs.get("private_mode") is True, "로그인 세션을 디스크에 남기면 안 된다"
        # 실제 웹뷰가 로그인 페이지를 다 그렸을 때처럼 loaded 핸들러를 부른다.
        for handler in window.events.loaded.handlers:
            handler()
        assert captured.wait(5.0), "수거 경로가 끝나지 않았다"

    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(create_window=lambda *a, **kw: window, start=fake_start),
    )

    assert cookie_login_mod.run_helper() == 0

    assert used == ["captured"], "run_helper는 예외를 삼키는 래퍼를 거쳐 기록해야 한다"
    assert window.destroyed


# -- 헬퍼 프로세스 종료 / 러너 빈 창 (helper-exit) -------------------------------------
# docs/handoff-login-helper-exit.md §4 번호다.
#
# 배포본 헬퍼는 앱 실행 파일 자신을 재실행하므로(_helper_command), 파이썬이 헬퍼로
# 갈라지기 전에 Flutter 러너가 자기 창을 먼저 띄우고 그 러너가 프로세스의 주인이 된다.
# 그래서 (1) 인터프리터만 끝내는 SystemExit으로는 프로세스가 죽지 않고, (2) 아무것도
# 그려지지 않는 흰 창이 로그인 창 옆에 남는다.


class _Signal:
    """``events.loaded += handler``를 받아 두는 최소 대역."""

    def __init__(self) -> None:
        self.handlers: list[object] = []

    def __iadd__(self, handler: object) -> _Signal:
        self.handlers.append(handler)
        return self


class _CapturingWindow:
    """수거가 **성립하는** 웹뷰 창 대역.

    수거가 성립하지 않는 대역을 쓰면 ``run_helper``가 띄운 ``poll``·``timeout`` 데몬 스레드가
    ``done``을 기다리며 테스트가 끝난 뒤에도 살아남는다. 그 스레드는 5분 뒤 모듈 전역
    ``_write_result_safely``를 부르는데, 그 시각에 다른 테스트가 그것을 자기 기록기로
    monkeypatch해 두었으면 엉뚱한 테스트가 간헐적으로 깨진다.
    """

    def __init__(self) -> None:
        self.events = SimpleNamespace(loaded=_Signal())
        self.destroyed = threading.Event()

    def get_cookies(self) -> list[SimpleCookie]:
        return [_simple_cookie("NID_AUT", "a", ".naver.com")]

    def destroy(self) -> None:
        self.destroyed.set()


def _webview_stub(window: _CapturingWindow, on_start: Callable[[], None]) -> SimpleNamespace:
    """``webview`` 모듈 대역. ``start``는 실제처럼 수거가 끝날 때까지 블록한다."""

    def fake_start(**_kwargs: object) -> None:
        on_start()
        for handler in window.events.loaded.handlers:
            handler()
        assert window.destroyed.wait(5.0), "수거 경로가 끝나지 않았다"

    return SimpleNamespace(create_window=lambda *a, **kw: window, start=fake_start)


class _RecordingStream:
    """``flush`` 호출을 기록하는 표준 스트림 대역.

    ``write``도 갖춘다. ``sys.stdout``/``sys.stderr``는 프로세스 전역이라, 이 테스트가 도는
    동안 다른 코드(경고, 핸들러가 없을 때의 ``logging.lastResort``)가 여기에 쓸 수 있다.
    ``write``가 없으면 그 쓰기가 ``AttributeError``로 터져, 실제로 쓴 쪽이 아니라 이 테스트가
    설명 없이 실패한 것처럼 보인다.
    """

    def __init__(self, name: str, flushed: list[str]) -> None:
        self.name = name
        self.flushed = flushed

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        self.flushed.append(self.name)


def test_exit_process_kills_the_process_not_just_the_interpreter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: helper-exit/Test-3
    # sys.exit(=SystemExit)은 임베드된 인터프리터만 끝낸다. 러너의 메인 스레드는 메시지
    # 루프를 계속 돌리므로 프로세스는 살아 있고, 자식의 종료를 기다리는 부모는 상한까지
    # 매달린다. 프로세스 자체를 끝내는 os._exit여야 한다.
    calls: list[int] = []
    monkeypatch.setattr(cookie_login_mod.os, "_exit", lambda code: calls.append(code))
    monkeypatch.setattr(
        cookie_login_mod.sys, "exit", lambda *_a: pytest.fail("sys.exit으로는 프로세스가 안 죽는다")
    )

    flushed: list[str] = []
    monkeypatch.setattr(cookie_login_mod.sys, "stdout", _RecordingStream("stdout", flushed))
    monkeypatch.setattr(cookie_login_mod.sys, "stderr", _RecordingStream("stderr", flushed))

    cookie_login_mod.exit_process(3)

    assert calls == [3], "종료 코드를 그대로 os._exit에 넘겨야 한다"
    # os._exit는 버퍼를 비우지 않고 즉시 끝낸다 — 먼저 내보내지 않으면 헬퍼가 남긴 진단
    # 출력이 통째로 사라져 실패 원인을 사후에 알 수 없다.
    assert set(flushed) == {"stdout", "stderr"}, "종료 전에 표준 출력을 비워야 한다"


def test_hide_host_windows_only_touches_our_runner_window() -> None:
    # covers: helper-exit/Test-4
    # 소유 프로세스와 창 클래스를 **둘 다** 봐야 한다. 사용자가 앱 본체를 따로 띄워 두었으면
    # 그 창도 같은 클래스라, pid를 안 보면 헬퍼가 부모 GUI 창을 숨겨 버린다.
    windows = [
        (101, 7, "FLUTTER_RUNNER_WIN32_WINDOW"),  # 우리 러너 창 — 숨긴다
        (102, 7, "WindowsForms10.Window.8"),  # 우리 로그인 웹뷰 창 — 남긴다
        (103, 9, "FLUTTER_RUNNER_WIN32_WINDOW"),  # 따로 띄운 앱 본체 — 남긴다
        (104, 7, "IME"),  # 부속 창 — 남긴다
    ]
    hidden: list[int] = []

    count = cookie_login_mod.hide_host_windows(windows, pid=7, hide=hidden.append)

    assert hidden == [101]
    assert count == 1


def test_run_helper_hides_the_runner_window_before_the_webview_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: helper-exit/Test-5
    # 순서가 계약이다. webview.start() 뒤로 밀리면 그 호출이 창이 닫힐 때까지 블록하므로
    # 로그인 내내 빈 창이 그대로 보인다.
    monkeypatch.setenv(_const(_HELPER_RESULT_ENV), str(tmp_path / "cookies.json"))
    order: list[str] = []
    monkeypatch.setattr(cookie_login_mod, "hide_helper_host_window", lambda: order.append("hide"))
    window = _CapturingWindow()
    monkeypatch.setitem(
        sys.modules, "webview", _webview_stub(window, lambda: order.append("start"))
    )

    assert cookie_login_mod.run_helper() == 0

    assert order == ["hide", "start"], "빈 창은 웹뷰를 띄우기 전에 숨겨야 한다"


def test_run_helper_survives_a_failed_hide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: helper-exit/Test-6
    # 창 숨김은 표시상의 개선일 뿐이다. 여기서 실패가 새어 나가면 고치려던 것보다 나쁜
    # 결과(로그인 자체가 못 뜬다)가 된다.
    #
    # 플랫폼·배포본 가드를 **통과시켜 놓아야** 실패 경로가 실제로 돌아간다. 그러지 않으면
    # 테스트를 돌리는 개발 머신(win32 아님)에서 가드가 먼저 return해, 예외를 삼키는 코드를
    # 통째로 지워도 통과하는 무의미한 테스트가 된다(뮤테이션으로 확인).
    monkeypatch.setattr(cookie_login_mod.sys, "platform", "win32")
    monkeypatch.setenv(_const("HELPER_BUNDLED_ENV"), "1")
    monkeypatch.setenv(_const(_HELPER_RESULT_ENV), str(tmp_path / "cookies.json"))
    started: list[str] = []
    attempted: list[str] = []

    def boom() -> None:
        attempted.append("hide")
        raise OSError("user32를 못 불렀다")

    monkeypatch.setattr(cookie_login_mod, "_hide_runner_windows", boom)
    window = _CapturingWindow()
    monkeypatch.setitem(
        sys.modules, "webview", _webview_stub(window, lambda: started.append("start"))
    )

    assert cookie_login_mod.run_helper() == 0
    assert attempted == ["hide"], "가드를 통과했으니 숨김을 실제로 시도해야 한다"
    assert started == ["start"], "창을 못 숨겨도 로그인 창은 떠야 한다"


def test_hide_helper_host_window_is_a_noop_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: helper-exit/Test-7
    # 빈 창은 Windows 러너에서 실측한 것이고, 창을 찾는 방법도 win32 API다. 다른 플랫폼에서
    # 그 경로를 타면 그냥 깨진다 — 배포본 판정과 플랫폼 판정을 둘 다 통과해야만 시도한다.
    bundled = _const("HELPER_BUNDLED_ENV")
    calls: list[str] = []
    monkeypatch.setattr(cookie_login_mod, "_hide_runner_windows", lambda: calls.append("hide"))

    monkeypatch.setattr(cookie_login_mod.sys, "platform", "darwin")
    monkeypatch.setenv(bundled, "1")
    cookie_login_mod.hide_helper_host_window()
    assert calls == [], "win32가 아니면 창을 찾지 않는다"

    monkeypatch.setattr(cookie_login_mod.sys, "platform", "win32")
    monkeypatch.delenv(bundled, raising=False)
    cookie_login_mod.hide_helper_host_window()
    assert calls == [], "개발 실행에는 러너 창 자체가 없다"

    monkeypatch.setenv(bundled, "1")
    cookie_login_mod.hide_helper_host_window()
    assert calls == ["hide"], "배포본 + win32에서만 숨긴다"


def test_hide_guard_does_not_read_the_stripped_flet_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # covers: helper-exit/Test-9
    # 배포본 판정을 flet 변수로 하면 안 된다. helper_env가 FLET_ 접두사를 통째로 지우고
    # 넘기므로, 자식은 자기 러너가 그 값을 파이썬 시작 전에 다시 세워 줄 때만 배포본으로
    # 보인다 — flet 버전·플랫폼에 달린 일이라 근거로 쓸 수 없다.
    calls: list[str] = []
    monkeypatch.setattr(cookie_login_mod, "_hide_runner_windows", lambda: calls.append("hide"))
    monkeypatch.setattr(cookie_login_mod.sys, "platform", "win32")
    monkeypatch.delenv(_const("HELPER_BUNDLED_ENV"), raising=False)
    monkeypatch.setenv("FLET_APP_STORAGE_DATA", "C:\\storage")

    cookie_login_mod.hide_helper_host_window()

    assert calls == [], "flet 변수만 서 있는 것으로는 숨기지 않는다"


def test_helper_env_tells_the_child_it_was_launched_from_a_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: helper-exit/Test-9
    bundled = _const("HELPER_BUNDLED_ENV")

    monkeypatch.setenv("FLET_APP_STORAGE_DATA", str(tmp_path / "storage"))
    assert cookie_login_mod.helper_env(tmp_path / "cookies.json")[bundled] == "1"

    # 개발 실행에서는 값이 남으면 안 된다 — 자식이 러너 창을 찾으러 가 헛돌게 된다.
    monkeypatch.delenv("FLET_APP_STORAGE_DATA", raising=False)
    monkeypatch.setenv(bundled, "1")  # 부모 환경에 남아 있어도
    assert bundled not in cookie_login_mod.helper_env(tmp_path / "cookies.json")


def test_run_helper_keeps_a_captured_result_when_teardown_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: helper-exit/Test-10
    # 수거가 끝난 뒤 정리 단계에서만 터진 것은 성공이다. 여기서 예외를 올려 보내면 호출자가
    # 0이 아닌 코드로 끝내고, 부모는 returncode만 보고 이미 기록된 쿠키를 버린다.
    result_path = tmp_path / "cookies.json"
    monkeypatch.setenv(_const(_HELPER_RESULT_ENV), str(result_path))
    window = _CapturingWindow()

    def fake_start(**_kwargs: object) -> None:
        for handler in window.events.loaded.handlers:
            handler()
        assert window.destroyed.wait(5.0), "수거 경로가 끝나지 않았다"
        raise RuntimeError("웹뷰 정리 중 터졌다")

    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(create_window=lambda *a, **kw: window, start=fake_start),
    )

    assert cookie_login_mod.run_helper() == 0, "수거에 성공했으면 0으로 끝나야 한다"
    assert "NID_AUT" in result_path.read_text(encoding="utf-8")


def test_run_helper_reports_a_failure_that_happened_before_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: helper-exit/Test-10
    # 반대쪽 경계: 아무것도 수거하지 못한 채 터졌으면 그 실패는 그대로 드러나야 한다.
    # 그래야 호출자가 0이 아닌 코드로 끝내고 부모가 즉시 실패로 처리한다.
    monkeypatch.setenv(_const(_HELPER_RESULT_ENV), str(tmp_path / "cookies.json"))

    def boom(**_kwargs: object) -> None:
        raise RuntimeError("웹뷰 백엔드를 못 띄웠다")

    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(create_window=lambda *a, **kw: _CapturingWindow(), start=boom),
    )

    with pytest.raises(RuntimeError):
        cookie_login_mod.run_helper()


def test_login_and_capture_logs_the_child_stderr_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # covers: helper-exit/Test-11
    # 부모는 자식의 출력을 받아 두고도 쓰지 않았다. 그래서 "그냥 로그인이 안 된다"만 남고
    # 원인은 어디에도 없었다. 실패했을 때는 자식의 stderr를 로그로 옮겨야 한다.
    #
    # stdout은 옮기면 안 된다 — 번들 러너가 기동할 때 환경변수 전체를 stdout에 찍으므로
    # 사용자 환경의 토큰까지 로그에 복사된다.
    def fake_runner(_cmd: list[str], **_kwargs: object) -> object:
        return SimpleNamespace(
            returncode=1,
            stdout="env_var: GITHUB_TOKEN=super-secret",
            stderr="Traceback (most recent call last):\nRuntimeError: 웹뷰 백엔드 없음",
        )

    with caplog.at_level(logging.WARNING, logger=cookie_login_mod.logger.name):
        assert login_and_capture(runner=fake_runner) is None

    logged = caplog.text
    assert "RuntimeError: 웹뷰 백엔드 없음" in logged, "자식 stderr가 로그에 남아야 한다"
    assert "super-secret" not in logged, "stdout(환경변수 덤프)은 옮기면 안 된다"


def test_login_and_capture_does_not_log_stderr_on_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # covers: helper-exit/Test-11
    # 성공 경로에서는 아무것도 경고로 남기지 않는다(러너는 정상 실행에서도 stderr에 잡음을
    # 낸다 — 그것을 매번 경고로 올리면 진짜 실패가 묻힌다).
    def fake_runner(_cmd: list[str], **kwargs: object) -> object:
        _helper_result_path(kwargs).write_text(
            json.dumps(
                {
                    "status": "captured",
                    "cookies": [{"name": "NID_AUT", "value": "a", "domain": ".naver.com"}],
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="EGL 경고 같은 잡음")

    with caplog.at_level(logging.WARNING, logger=cookie_login_mod.logger.name):
        assert login_and_capture(runner=fake_runner) == "NID_AUT=a"

    assert "잡음" not in caplog.text
