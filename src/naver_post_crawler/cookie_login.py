"""앱 내 웹뷰 네이버 로그인 — 세션 쿠키(HttpOnly 포함) 수거.

pywebview를 별도 헬퍼 서브프로세스로 띄워 사용자가 직접 로그인하게 하고, 그 웹뷰
엔진의 네이티브 쿠키 저장소에서 naver.com 세션 쿠키(``NID_AUT``/``NID_SES`` 등,
HttpOnly 포함)를 읽어 부모(GUI)로 돌려준다. ``NID_AUT``는 HttpOnly라 JS
``document.cookie``로 못 읽으므로 네이티브 쿠키 저장소 접근이 필수다.

Flet(serious_python)은 CPython을 Flutter와 한 프로세스에 내장해 진짜 메인 스레드를
Flutter가 점유한다. pywebview는 메인 스레드를 요구하므로 인프로세스로 띄울 수 없어
**별도 프로세스**로 실행한다. 부모는 앱을 헬퍼 모드로 재실행하고, 헬퍼는 결과 JSON을
지정된 파일 경로에 쓴다::

    {"status": "captured|timeout|error", "cookies": [{"name","value","domain"}, ...]}

.. important::
    헬퍼 모드와 결과 경로는 **환경변수로만** 전달한다(:data:`HELPER_ENV`,
    :data:`HELPER_RESULT_ENV`). 명령행 인자를 쓰면 안 된다 — ``flet build``가 만드는
    Flutter 러너의 Dart 진입점은 **인자가 하나라도 있으면 "개발자 모드"** 로 판정해 그
    인자를 페이지 URL로 해석하고 파이썬을 아예 실행하지 않는다. 즉 배포본에서 앱을 인자와
    함께 재실행하면 로그인 창 대신 빈 창이 뜨고 헬퍼는 영영 결과를 쓰지 못한다.
    같은 이유로 헬퍼 진입 판정(:func:`is_helper_mode`)도 ``sys.argv``를 보지 않는다.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NoReturn

from .cookie import format_cookie_header

logger = logging.getLogger(__name__)

# 결과 파일을 열 때 심볼릭 링크를 따라가지 않는다. 공격자가 미리 링크를 놓아 두면 세션
# 쿠키가 그 링크 대상에 쓰인다. Windows에는 이 플래그가 없어 0(무효과)으로 떨어진다.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# 부모가 헬퍼 모드로 재실행할 때 세우는 환경변수와 그 값. gui.main()이 이걸 보고 분기한다.
# argv를 쓰지 않는 이유는 모듈 docstring 참고.
HELPER_ENV = "NAVER_POST_CRAWLER_MODE"
HELPER_MODE = "cookie-login-helper"
# 헬퍼가 결과 JSON을 써야 할 파일 경로를 넘기는 환경변수.
HELPER_RESULT_ENV = "NAVER_POST_CRAWLER_COOKIE_RESULT"
# 부모가 "나는 배포본이다"를 자식에게 직접 알리는 표시. 자식은 flet이 세우는 변수를 근거로
# 쓸 수 없다 — :func:`helper_env`가 ``FLET_`` 접두사를 통째로 지우고 넘기기 때문에, 자식이
# 그 값을 보려면 자기 러너가 파이썬 시작 전에 다시 세워 주기를 기대해야 한다. 그건 flet
# 버전·플랫폼에 달린 일이므로, 이미 답을 알고 있는 부모가 우리 변수로 못박아 넘긴다.
HELPER_BUNDLED_ENV = "NAVER_POST_CRAWLER_HELPER_BUNDLED"

# 네이버 로그인 페이지. 로그인 성공 후 naver.com으로 리다이렉트된다.
_LOGIN_URL = "https://nid.naver.com/nidlogin.login"
# 이 쿠키가 보이면 로그인 세션이 성립한 것으로 본다(HttpOnly).
_SESSION_MARKER = "NID_AUT"
# 로그인 대기 상한(초). 넘으면 timeout으로 종료한다.
_LOGIN_TIMEOUT_S = 300
# 로그인 감지 폴링 주기(초). loaded 이벤트가 SPA 리다이렉트를 놓칠 때의 보강.
_POLL_INTERVAL_S = 2.0

# Flutter 러너가 만드는 최상위 창의 윈도우 클래스 이름(Windows 배포본에서 실측).
_FLUTTER_WINDOW_CLASS = "FLUTTER_RUNNER_WIN32_WINDOW"
# ShowWindow의 nCmdShow 인자. 창을 감추고 작업 표시줄에서도 내린다.
_SW_HIDE = 0
# GetClassNameW에 넘길 버퍼 길이. 윈도우 클래스 이름은 256자를 넘지 않는다.
_CLASS_NAME_LEN = 256

# flet 러너가 자기 프로세스에 세우는 실행시 변수들의 접두사. 헬퍼 자식에게 물려주지 않는다
# (이유는 :func:`helper_env` 참고).
_RUNNER_ENV_PREFIX = "FLET_"
# 실패한 헬퍼의 stderr에서 로그로 옮길 마지막 글자 수. 트레이스백은 끝쪽이 원인이고,
# 통째로 옮기면 러너의 잡음이 로그를 덮는다.
_HELPER_STDERR_TAIL = 2000


def normalize_cookies(raw: object) -> list[tuple[str, str, str]]:
    """pywebview ``get_cookies()`` 반환을 ``(name, value, domain)`` 삼중쌍으로 정규화한다.

    pywebview 6.2.1은 쿠키당 ``http.cookies.SimpleCookie`` 하나를 담은 리스트를 준다
    (각 SimpleCookie는 ``name -> Morsel``, Morsel은 ``.value``·``["domain"]`` 보유).
    버전/백엔드에 따라 ``http.cookiejar.Cookie`` 형태일 수도 있어 둘 다 처리한다.
    """
    out: list[tuple[str, str, str]] = []
    for item in raw or []:  # type: ignore[union-attr]
        if hasattr(item, "items"):  # SimpleCookie: name -> Morsel
            for name, morsel in item.items():
                out.append((name, morsel.value, morsel["domain"]))
        elif hasattr(item, "name") and hasattr(item, "value"):  # http.cookiejar.Cookie
            out.append((item.name, item.value, getattr(item, "domain", "") or ""))
    return out


def parse_helper_output(returncode: int, stdout: str) -> str | None:
    """헬퍼 결과(JSON 문자열)를 naver 쿠키 헤더 문자열로 파싱한다(실패 시 ``None``).

    로그인이 성립하지 않았거나(타임아웃/``NID_AUT`` 없음), 헬퍼가 비정상 종료했거나,
    출력이 유효한 JSON이 아니면 ``None``을 돌려준다(예외 없이 부모 크래시 방지).
    """
    if returncode != 0:
        return None
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("status") != "captured":
        return None
    triples = [
        (str(c.get("name", "")), str(c.get("value", "")), str(c.get("domain", "")))
        for c in data.get("cookies") or []
        if isinstance(c, dict)
    ]
    # NID_AUT가 없으면 로그인 세션이 아니므로 로그인 미완료로 취급한다.
    if not any(name == _SESSION_MARKER for name, _, _ in triples):
        return None
    return format_cookie_header(triples) or None


def _is_bundled() -> bool:
    """``flet build`` 배포본에서 도는지 판정한다.

    러너가 프로덕션 실행에서 세우는 ``FLET_APP_STORAGE_DATA``를 신호로 쓴다.
    ``sys.frozen``은 PyInstaller가 세우는 값이라 ``flet build`` 번들에서는 서지 않는다 —
    그걸 근거로 쓰면 배포본이 개발용 분기(``python -m ...``)를 타고 실패한다.
    """
    return bool(os.environ.get("FLET_APP_STORAGE_DATA"))


def _helper_command() -> list[str]:
    """헬퍼 서브프로세스 실행 커맨드.

    **인자를 붙이지 않는다.** 헬퍼 모드와 결과 경로는 :func:`helper_env`가 만드는
    환경변수로 넘어간다(이유는 모듈 docstring 참고).
    """
    if _is_bundled():
        # 배포본: 앱 실행 파일 자신을 인자 없이 재실행한다.
        return [sys.executable]
    # 개발 실행: 패키지를 모듈로 실행한다(python -m naver_post_crawler).
    return [sys.executable, "-m", "naver_post_crawler"]


def helper_env(result_path: Path) -> dict[str, str]:
    """헬퍼에 넘길 환경변수 사전.

    현재 환경을 상속한 뒤 헬퍼 모드 표시와 결과 파일 경로를 얹는다. 상속하지 않으면
    ``PATH``·프록시·디스플레이 설정이 사라져 헬퍼가 아예 뜨지 못한다.

    다만 **부모 러너의 실행시 변수(**:data:`_RUNNER_ENV_PREFIX`\\ **)는 빼고 넘긴다.** 배포본
    헬퍼는 앱 실행 파일을 다시 띄우므로 자식도 자기 Flutter 러너를 갖는데, 부모의
    ``FLET_SERVER_PORT``·``FLET_PYTHON_CALLBACK_SOCKET_ADDR``가 환경에 남아 있으면 자식
    러너가 그 값을 그대로 재사용해 **부모의 Flet 서버 소켓을 공유**한다. 그러면 헬퍼가 끝나는
    순간 부모 앱까지 함께 종료된다(실측: 로그인 창을 닫자 부모 pid까지 사라졌고, 이 변수를
    빼자 부모가 그대로 살아남았다). 자식 러너는 이 값들을 스스로 세우므로 뺀다고 잃는 것이
    없다.
    """
    inherited = {k: v for k, v in os.environ.items() if not k.startswith(_RUNNER_ENV_PREFIX)}
    env = {**inherited, HELPER_ENV: HELPER_MODE, HELPER_RESULT_ENV: str(result_path)}
    # 위에서 flet 변수를 지웠으니 배포본 여부는 자식이 스스로 알 수 없다. 답을 아는 부모가
    # 못박아 넘긴다(:data:`HELPER_BUNDLED_ENV`). 개발 실행에서는 값이 남지 않게 지운다.
    env.pop(HELPER_BUNDLED_ENV, None)
    if _is_bundled():
        env[HELPER_BUNDLED_ENV] = "1"
    return env


def is_helper_mode() -> bool:
    """이 프로세스가 헬퍼 모드로 기동됐는지. 판정 근거는 환경변수뿐이다(``sys.argv`` 아님)."""
    return os.environ.get(HELPER_ENV) == HELPER_MODE


def _log_helper_failure(proc: object) -> None:
    """헬퍼가 쓸 만한 결과를 못 남겼을 때 자식의 진단 출력을 로그에 옮긴다.

    부모는 ``capture_output=True``로 자식의 출력을 받아 두고도 쓰지 않았다. 그래서 웹뷰
    백엔드를 못 띄우는 것 같은 실패가 "그냥 로그인이 안 된다"로만 보였다 — 이번 결함이
    제보에서 원인까지 오래 걸린 이유이기도 하다. 헬퍼 모드에서는 로깅이 설정되지 않아
    파이썬 트레이스백이 ``logging.lastResort``를 타고 stderr로 나오므로, 그 stderr가 유일한
    단서다.

    .. warning::
        **stdout은 옮기지 않는다.** 번들 러너가 기동할 때 **환경변수 전체를 이름=값으로**
        stdout에 찍는다(``TODO.md``). 그대로 로그에 복사하면 사용자 환경의 토큰·키까지 함께
        기록된다.
    """
    stderr = str(getattr(proc, "stderr", "") or "").strip()
    returncode = getattr(proc, "returncode", None)
    if not stderr:
        logger.warning("로그인 헬퍼가 쿠키를 남기지 못했습니다(종료 코드=%s).", returncode)
        return
    logger.warning(
        "로그인 헬퍼가 쿠키를 남기지 못했습니다(종료 코드=%s). 자식 stderr 마지막 %d자:\n%s",
        returncode,
        _HELPER_STDERR_TAIL,
        stderr[-_HELPER_STDERR_TAIL:],
    )


def login_and_capture(runner: Callable[..., object] = subprocess.run) -> str | None:
    """헬퍼 서브프로세스를 실행해 로그인 세션 쿠키 헤더를 얻는다(없으면 ``None``).

    ``runner``는 테스트에서 주입할 수 있게 열어 둔다(기본 :func:`subprocess.run`).
    헬퍼는 결과를 임시 파일에 쓰므로, webview가 stdout에 남길 수 있는 잡음과 분리된다.
    """
    with tempfile.TemporaryDirectory() as tmp:
        result_path = Path(tmp) / "cookies.json"
        try:
            # 헬퍼가 스스로 끝내지 못해도(교착 등) 부모가 무한 대기하지 않게 상한을 둔다.
            # 헬퍼 자체 타임아웃보다 넉넉히 크게 잡고, 초과 시 subprocess.run이 자식을 종료한다.
            proc = runner(
                _helper_command(),
                capture_output=True,
                text=True,
                timeout=_LOGIN_TIMEOUT_S + 30,
                env=helper_env(result_path),
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "로그인 헬퍼가 %d초 안에 끝나지 않아 종료했습니다", _LOGIN_TIMEOUT_S + 30
            )
            return None
        try:
            output = result_path.read_text(encoding="utf-8")
        except OSError:
            output = ""
        finally:
            # 읽자마자 지운다. 디렉터리 정리(컨텍스트 종료)에만 맡기면, 그 사이에 부모가
            # 죽었을 때 세션 쿠키가 평문으로 임시 디렉터리에 남는다. Windows %TEMP%는
            # 자동 정리가 사실상 없고 macOS는 재부팅 때만 정리한다.
            with contextlib.suppress(OSError):
                result_path.unlink()
    header = parse_helper_output(proc.returncode, output)  # type: ignore[attr-defined]
    if header is None:
        _log_helper_failure(proc)
    return header


def _write_result(out_path: Path, status: str, triples: list[tuple[str, str, str]]) -> None:
    """헬퍼 결과 JSON을 **소유자 전용 권한으로** 쓴다.

    이 파일에는 세션 쿠키가 평문으로 담긴다. ``write_text``는 0644에서 umask를 뺀 권한으로
    만들므로 같은 기기의 다른 사용자에게 열려 있을 수 있다. 부모가 만든 임시 디렉터리가
    0700이라 지금은 가려지지만, 디렉터리 권한에 기대지 않고 파일 자체를 좁힌다.
    ``O_EXCL``은 같은 경로가 미리 놓여 있을 때 그것을 덮어쓰지 않게 한다.
    """
    payload = json.dumps(
        {
            "status": status,
            "cookies": [{"name": n, "value": v, "domain": d} for n, v, d in triples],
        },
        ensure_ascii=False,
    )
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        fp.write(payload)


def _write_result_safely(out_path: Path, status: str, triples: list[tuple[str, str, str]]) -> None:
    """:func:`_write_result`를 부르되 **실패해도 예외를 올리지 않는다**.

    호출자는 이 뒤에 완료 플래그를 세우고 로그인 창을 닫는다. 여기서 예외가 나가면 그 둘이
    실행되지 않아 창이 열린 채로 남고, 부모가 상한(약 5분 30초)까지 기다린 뒤에야 실패로
    처리한다. 사용자에게는 아무 설명 없는 긴 정지로 보인다. 기록 실패 자체는 부모가 결과
    파일 부재로 이미 감지하므로, 여기서는 조용히 넘기고 창을 닫는 쪽이 낫다.
    """
    try:
        _write_result(out_path, status, triples)
    except OSError:
        logger.warning("헬퍼 결과 파일을 쓰지 못했습니다: %s", out_path, exc_info=True)


def exit_process(code: int) -> NoReturn:
    """이 프로세스를 **통째로** 끝낸다(헬퍼 종료 경로).

    ``sys.exit``/``SystemExit``으로는 부족하다. ``flet build`` 배포본에서 파이썬은 Flutter
    러너 프로세스에 임베드된 **한 스레드**로 돌기 때문에, 인터프리터가 끝나도 러너의 메인
    스레드가 메시지 루프를 계속 돌려 프로세스는 살아남는다. 부모는 :func:`login_and_capture`
    에서 ``subprocess.run``으로 **자식의 종료**를 기다리므로, 그대로 두면 쿠키를 제대로
    수거하고도 상한(약 5분 30초)까지 매달린 뒤 실패로 끝난다(실측: 로그인 창을 닫고 45초
    뒤에도 ``hasExited=False``).

    ``os._exit``는 버퍼를 비우지 않고 즉시 끝내므로 표준 출력을 먼저 내보낸다. 결과 파일은
    :func:`_write_result`가 이미 닫은 뒤라 이 경로의 영향을 받지 않는다.
    """
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(code)


def hide_host_windows(
    windows: Iterable[tuple[int, int, str]], pid: int, hide: Callable[[int], object]
) -> int:
    """``pid``가 소유한 Flutter 러너 창에 ``hide``를 적용하고 그 개수를 돌려준다.

    ``windows``는 ``(창 핸들, 소유 프로세스 id, 윈도우 클래스)`` 삼중쌍 열거다. 소유
    프로세스와 클래스를 **둘 다** 본다 — 사용자가 앱 본체를 따로 띄워 두었으면 그 창도 같은
    클래스라, pid를 확인하지 않으면 헬퍼가 부모 GUI 창까지 숨겨 버린다.
    """
    hidden = 0
    for handle, owner_pid, window_class in windows:
        if owner_pid == pid and window_class == _FLUTTER_WINDOW_CLASS:
            hide(handle)
            hidden += 1
    return hidden


def _hide_runner_windows() -> None:
    """(Windows 전용) 이 프로세스의 Flutter 러너 창을 열거해 숨긴다.

    ``EnumWindows``로 최상위 창을 훑으며 소유 pid와 클래스 이름을 모아
    :func:`hide_host_windows`에 넘긴다. 판정 로직을 그 순수 함수에 두는 이유는, 여기 ctypes
    배선은 실기기에서만 돌지만 "무엇을 숨기는가"는 테스트로 잠글 수 있어서다.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    pid = os.getpid()
    found: list[tuple[int, int, str]] = []
    # 버퍼는 콜백 밖에서 한 번만 잡는다. 값은 append하며 str로 복사되므로 재사용해도 된다.
    class_name = ctypes.create_unicode_buffer(_CLASS_NAME_LEN)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)  # type: ignore[misc]
    def collect(handle: int, _lparam: int) -> bool:
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(owner_pid))
        if owner_pid.value != pid:
            # 데스크톱의 최상위 창은 보통 수백 개다(메시지 전용·셸 창 포함). 우리 것이
            # 아니면 클래스 이름을 묻는 프로세스 간 호출까지 갈 필요가 없다 — 이 경로는
            # 로그인 창이 뜨기 직전에 돌기 때문에 낭비가 그대로 체감 지연이 된다.
            return True
        user32.GetClassNameW(handle, class_name, _CLASS_NAME_LEN)
        found.append((int(handle), int(owner_pid.value), class_name.value))
        return True

    user32.EnumWindows(collect, 0)
    hidden = hide_host_windows(found, pid, lambda handle: user32.ShowWindow(handle, _SW_HIDE))
    if hidden:
        logger.debug("러너 빈 창 %d개를 숨겼습니다", hidden)
    else:
        # 조용히 성공으로 넘기지 않는다. 창 클래스 이름은 한 flet 버전에서 실측한 리터럴이라
        # 업그레이드로 바뀔 수 있고, 그러면 사용자에게는 빈 흰 창이 그대로 돌아온다.
        logger.warning("숨길 러너 창을 찾지 못했습니다(클래스=%s)", _FLUTTER_WINDOW_CLASS)


def hide_helper_host_window() -> None:
    """헬퍼로 재실행된 앱 껍데기의 빈 창을 숨긴다(실패해도 로그인은 계속한다).

    배포본 헬퍼는 앱 실행 파일 자신을 인자 없이 재실행한다(:func:`_helper_command`). 그러면
    파이썬이 헬퍼 모드로 갈라지기 전에 Flutter 러너가 자기 창을 먼저 띄우는데, 그 창에는
    아무것도 그려지지 않는다 — 사용자에게는 제목만 앱 이름인 **흰 창**으로 보이고, 정작
    눌러야 할 로그인 창을 가리기도 한다.

    개발 실행에는 러너 자체가 없고 창을 찾는 수단도 win32 API라, **배포본 + Windows**에서만
    시도한다. 배포본 판정은 부모가 :data:`HELPER_BUNDLED_ENV`로 넘겨준 값으로 한다 —
    :func:`_is_bundled`가 보는 flet 변수는 :func:`helper_env`가 지우고 넘기므로 자식에서는
    근거가 될 수 없다. macOS 배포본에도 같은 빈 창이 있을 것으로 보이나 실기기로 확인하지
    못해 손대지 않는다(``TODO.md`` 참고) — 창을 잘못 골라 로그인 창을 숨기면 고치려던 것보다
    나쁘다.
    """
    if sys.platform != "win32" or os.environ.get(HELPER_BUNDLED_ENV) != "1":
        return
    try:
        _hide_runner_windows()
    except Exception:
        # 표시상의 개선일 뿐이다. 여기서 실패가 새어 나가면 로그인 자체가 못 뜬다.
        logger.warning("헬퍼 호스트 창을 숨기지 못했습니다", exc_info=True)


def run_helper(result_path: str | None = None) -> int:
    """헬퍼 프로세스 본체 — pywebview로 로그인 창을 띄우고 쿠키를 수거해 파일에 쓴다.

    ``NID_AUT``가 보이면 즉시 수거하고 창을 닫는다. 시간 내 로그인이 없으면 timeout.
    pywebview는 여기서만 지연 임포트한다(앱 전체가 pywebview에 하드 의존하지 않도록).
    """
    import webview  # 지연 임포트: 헬퍼 모드에서만 필요하다.

    if result_path is None:
        # 부모가 환경변수로 넘긴다(argv를 쓰면 배포본에서 파이썬이 아예 안 뜬다).
        result_path = os.environ.get(HELPER_RESULT_ENV) or "cookies.json"
    out_path = Path(result_path)

    done = threading.Event()
    lock = threading.Lock()

    def write(status: str, triples: list[tuple[str, str, str]]) -> None:
        _write_result_safely(out_path, status, triples)

    window = webview.create_window(
        "네이버 로그인",
        _LOGIN_URL,
        width=520,
        height=780,
    )

    def capture() -> bool:
        """세션 쿠키가 보이면 수거·기록하고 창을 닫는다. 아직이면 False.

        ``get_cookies()``는 GUI 스레드로 마샬링되는 블로킹 호출이라, lock을 쥔 채
        부르면 GUI 스레드에서 도는 다른 capture()와 교착할 수 있다. 쿠키 수거는 락
        밖에서 하고, 락은 done 판정·기록에만 짧게 잡는다.
        """
        if done.is_set():
            return True
        try:
            triples = normalize_cookies(window.get_cookies())
        except Exception:
            return False
        if not any(name == _SESSION_MARKER for name, _, _ in triples):
            return False
        with lock:
            if done.is_set():
                return True
            write("captured", triples)
            done.set()
        window.destroy()
        return True

    def on_loaded(*_args: object) -> None:
        # 로그인 페이지에는 NID_AUT가 없다 → capture가 False로 무시하고, 성립 후 로드에서 수거.
        # get_cookies가 GUI 스레드를 블로킹하지 않도록 별도 스레드에서 수거한다.
        threading.Thread(target=capture, daemon=True).start()

    def poll() -> None:
        while not done.wait(_POLL_INTERVAL_S):
            if capture():
                return

    def timeout() -> None:
        if done.wait(_LOGIN_TIMEOUT_S):
            return
        with lock:
            if done.is_set():
                return
            write("timeout", [])
            done.set()
        with contextlib.suppress(Exception):
            window.destroy()

    window.events.loaded += on_loaded
    threading.Thread(target=poll, daemon=True).start()
    threading.Thread(target=timeout, daemon=True).start()
    # 러너의 빈 창은 **여기서** 숨긴다. 아래 start()는 창이 닫힐 때까지 블록하므로, 그
    # 뒤로 밀면 로그인 내내 빈 창이 그대로 보인다.
    hide_helper_host_window()
    try:
        # private_mode(기본값)로 로그인 세션을 디스크에 영속하지 않는다(인메모리). 창이
        # 닫힐 때까지 블록하며 메인 스레드를 점유한다.
        webview.start(private_mode=True)
    except Exception:
        # 이미 결과를 남긴 뒤(수거 완료·타임아웃 기록) 정리 단계에서만 터진 것이라면 그건
        # 성공이다. 여기서 예외를 올려 보내면 호출자가 0이 아닌 코드로 끝내고, 부모는
        # returncode만 보고 **이미 기록된 쿠키를 버린다**(:func:`parse_helper_output`).
        # 사용자에게는 로그인이 됐는데 실패했다고 보이고 다시 로그인하게 된다.
        if not done.is_set():
            raise
        logger.warning("로그인 창이 비정상 종료했지만 결과는 이미 기록됐습니다", exc_info=True)
    return 0
