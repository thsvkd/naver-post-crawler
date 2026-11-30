"""Flet 기반 데스크톱 GUI.

CLI와 동일한 코어(:class:`Crawler` 제너레이터, :class:`FailureStore`,
:func:`resolve_blog_id`)를 재사용하는 얇은 표현 계층이다. 크롤링은 백그라운드
스레드에서 돌리고, 진행바·집계·최근 결과 로그를 실시간으로 갱신한다.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

import flet as ft
from rich.console import Console

from . import __version__, velopack_update
from .blog_id import resolve_blog_id
from .cafe_client import NaverCafeClient
from .cafe_ref import is_cafe_reference, resolve_cafe_reference
from .client import NaverBlogClient
from .cookie import (
    CookieMigration,
    app_data_dir,
    load_cookie,
    migrate_legacy_cookie,
    migration_advice,
    parse_cookie_file,
    save_cookie,
)
from .cookie_login import exit_process, is_helper_mode, login_and_capture, run_helper
from .crawler import Crawler, Outcome
from .errors import (
    CrawlerError,
    CredentialStoreError,
    InvalidBlogReference,
    InvalidCafeReference,
    InvalidCookieFile,
)
from .failures import FailureStore
from .log import setup_logging
from .parser import parse_cafe_body
from .source import PostSource
from .writer import write_merged

logger = logging.getLogger(__name__)

# GUI는 자체 결과 로그를 보여주지만, 터미널에서 실행한 경우 자세한 로그를 함께
# 보고 싶을 수 있으므로 stderr 콘솔에도 출력한다. 패키지된 창 모드 앱은 stderr가
# 없을 수 있으므로(None) 그때는 콘솔 출력을 끄고 파일에만 기록한다.
_console = Console(stderr=True) if sys.stderr is not None else None

# 창의 초기 크기. SSOT 주의: scripts/flet_template.py가 네이티브 러너의 첫 창 크기를
# 패치할 때 이 모듈을 import하지 않고(그러면 flet까지 딸려 온다) 소스를 정규식
# ``^_WINDOW_(WIDTH|HEIGHT)\s*=\s*(\d+)\b``로 직접 읽는다. 이름·형식을 바꾸면 그
# 스크립트의 정규식도 함께 고쳐야 한다.
_WINDOW_WIDTH = 760
_WINDOW_HEIGHT = 720

# 결과 종류별 (라벨, 색).
_OUTCOME_STYLE: dict[Outcome, tuple[str, str]] = {
    Outcome.WRITTEN: ("저장", ft.Colors.GREEN),
    Outcome.SKIPPED_EXISTING: ("기존", ft.Colors.CYAN),
    Outcome.SKIPPED_EMPTY: ("빈 글", ft.Colors.AMBER),
    Outcome.SKIPPED_FAILED: ("이전 실패", ft.Colors.PURPLE),
    Outcome.FAILED: ("실패", ft.Colors.RED),
}
# GUI가 기억하는 설정(마지막으로 고른 출력 폴더 등)을 담는 파일 이름. 앱 데이터 아래에
# 두어 업데이트가 설치 폴더를 통째로 교체해도 살아남게 한다.
_SETTINGS_FILE = "gui_settings.json"
# 출력 폴더 기본값을 놓을 사용자 폴더 아래 경로. GUI는 바로가기로 실행돼 cwd가 보장되지
# 않으므로 "output" 같은 상대 경로를 기본값으로 쓸 수 없다(설치본에서는 업데이트로 교체되는
# 설치 폴더 안에 쌓인다). CLI는 터미널에서 cwd 상대가 자연스러워 그대로 둔다.
_DEFAULT_OUTPUT_DIRNAME = "naver-post-crawler"

# 로그 ListView에 유지할 최대 줄 수(메모리 보호).
_MAX_LOG_ROWS = 200
# 상태 텍스트 렌더 틱 주기(초). 수집 카운트처럼 빠르게 바뀌는 값의 변경을 이 창
# 안에서 한 번으로 합쳐 화면이 밀리지 않게 한다.
_UI_TICK_SECONDS = 0.2


def _default_output_dir() -> str:
    """출력 폴더 기본값(사용자 폴더 아래 절대 경로).

    설치본은 바로가기로 실행돼 cwd가 어디인지 보장되지 않고, Velopack 업데이트는 설치
    폴더를 통째로 교체한다. 상대 경로를 기본값으로 두면 백업 결과물이 그 안에 쌓였다가
    업데이트 한 번에 사라진다. 앱 데이터가 아니라 **사용자 폴더**에 두는 이유는, 백업
    결과물은 사용자가 직접 열어 보는 산출물이기 때문이다.
    """
    return str(Path.home() / "Documents" / _DEFAULT_OUTPUT_DIRNAME)


def _gui_settings_path() -> Path:
    """GUI 설정 파일 경로(앱 데이터 아래)."""
    return app_data_dir() / _SETTINGS_FILE


def _load_gui_settings() -> dict[str, str]:
    """저장된 GUI 설정을 읽는다. 없거나 깨졌으면 빈 사전(기본값으로 동작)."""
    try:
        data = json.loads(_gui_settings_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def _save_gui_settings(settings: dict[str, str]) -> None:
    """GUI 설정을 저장한다. 설정 저장 실패가 앱 동작을 막으면 안 되므로 조용히 넘긴다."""
    try:
        _gui_settings_path().write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.debug("GUI 설정 저장 실패", exc_info=True)


class CrawlerGUI:
    """GUI 상태와 이벤트 처리를 담는 컨트롤러."""

    def __init__(self, page: ft.Page) -> None:
        self.page = page
        self._stop = threading.Event()
        # 상태 텍스트는 백그라운드 스레드가 값만 기록(이벤트)하고, 렌더 틱이
        # 0.2초마다 일괄 반영한다. _status_lock으로 메시지·색을 한 쌍으로 보호하고,
        # _status_dirty로 변경을 알린다.
        self._status_lock = threading.Lock()
        self._status_dirty = threading.Event()
        self._app_closing = threading.Event()
        self._status_msg = "대기 중"
        self._status_color: str | None = None
        # 업데이트 확인으로 발견한 Velopack UpdateInfo. None 이면 아직 확인 안 됐거나 최신.
        self._pending_update: object | None = None
        # 적용(다운로드~재시작) 진행 중 버튼 재클릭으로 중복 실행되는 것을 막는 재진입 가드.
        self._applying = False
        # 시작 확인과 버튼 확인이 겹치지 않게 한다(_check_updates 참고).
        self._check_lock = threading.Lock()
        self._build()
        # 데몬 스레드라 창을 닫으면 함께 종료된다.
        self._render_thread = threading.Thread(
            target=self._ui_ticker, name="gui-render-tick", daemon=True
        )
        self._render_thread.start()
        # 시작 시 비대화형으로 업데이트를 확인하고 결과를 표시한다. 네트워크는 백그라운드로 돌린다.
        self.page.run_thread(self._auto_check_updates)

    # -- UI 구성 ---------------------------------------------------------
    def _build(self) -> None:
        page = self.page
        page.title = "네이버 블로그/카페 백업"
        page.theme_mode = ft.ThemeMode.SYSTEM
        page.padding = 20
        page.window.width = _WINDOW_WIDTH
        page.window.height = _WINDOW_HEIGHT
        page.window.min_width = 560
        page.window.min_height = 520
        page.on_close = self._on_close

        # 포커스 전에는 label("블로그 아이디 또는 URL")이, 포커스하면 hint(예시 형식)가
        # 보인다. 둘 다 입력값과 구분되도록 연하게 표시하고, hint는 특정 블로그가 아닌
        # 일반적인 형식 예시로 둔다.
        _muted_color = ft.Colors.with_opacity(0.6, ft.Colors.ON_SURFACE)
        self._muted_color = _muted_color  # 쿠키 상태 등 메서드에서 재사용한다.
        _muted = ft.TextStyle(color=_muted_color)
        self.blog_field = ft.TextField(
            label="블로그 아이디/URL 또는 카페 주소",
            label_style=_muted,
            hint_text="예: myblog  또는  https://cafe.naver.com/mycafe",
            hint_style=_muted,
            expand=True,
            on_submit=lambda _e: self._start(),
        )
        self.out_field = ft.TextField(
            label="출력 폴더",
            # 마지막으로 고른 폴더를 복원한다. 한 번도 고른 적이 없으면 사용자 폴더 기본값.
            value=_load_gui_settings().get("output_dir") or _default_output_dir(),
            expand=True,
            on_change=lambda _e: self._refresh_failures(),
        )
        self.file_picker = ft.FilePicker()
        page.services.append(self.file_picker)
        self.browse_btn = ft.Button(
            "찾아보기", icon=ft.Icons.FOLDER_OPEN, on_click=self._pick_folder
        )

        self.retry_cb = ft.Checkbox(label="이전 실패 글 다시 시도", value=True, visible=False)

        # 현재 버전 표시 + 업데이트 확인/적용 버튼. 확인 결과에 따라 라벨이 바뀐다.
        self.update_status = ft.Text(f"현재 버전 v{__version__}", size=12, color=_muted_color)
        self.update_btn = ft.Button(
            "업데이트 확인",
            icon=ft.Icons.REFRESH,
            on_click=lambda _e: self._on_update_click(),
        )

        self.start_btn = ft.Button(
            "시작", icon=ft.Icons.PLAY_ARROW, on_click=lambda _e: self._start()
        )
        self.stop_btn = ft.Button(
            "중단", icon=ft.Icons.STOP, on_click=lambda _e: self._stop.set(), disabled=True
        )
        self.open_btn = ft.Button(
            "폴더 열기", icon=ft.Icons.FOLDER, on_click=self._open_folder, disabled=True
        )

        # 고급 옵션(접이식).
        self.delay_field = ft.TextField(label="딜레이(초)", value="0.5", width=130)
        self.retries_field = ft.TextField(label="최대 재시도", value="3", width=130)
        self.force_cb = ft.Checkbox(label="이미 저장된 글도 다시 받기", value=False)
        self.loglevel_dd = ft.Dropdown(
            label="로그 레벨",
            value="INFO",
            width=160,
            options=[ft.dropdown.Option(x) for x in ("DEBUG", "INFO", "WARNING", "ERROR")],
        )
        # 카페에서 특정 게시판만 받을 때의 menuId(선택). 비우면 접근 가능한 게시판 전체.
        self.menu_field = ft.TextField(label="카페 게시판 menuId (선택)", width=200)
        # 카페 로그인/등급 제한 게시판용 세션 쿠키. 블로그·공개 카페는 비워 둔다.
        # 직접 입력하거나, '쿠키 업데이트' 버튼으로 파일에서 불러와 내부에 저장한다.
        self.cookie_field = ft.TextField(
            label="카페 세션 쿠키 (직접 입력, 선택)",
            hint_text="NID_AUT=...; NID_SES=...  또는 아래 '쿠키 업데이트'로 파일에서 불러오기",
            password=True,
            can_reveal_password=True,
            expand=True,
        )
        # 앱 안에서 웹뷰로 직접 로그인해 세션 쿠키를 자동 수거한다(확장/파일 불필요).
        self.cookie_login_btn = ft.Button(
            "네이버 로그인", icon=ft.Icons.LOGIN, on_click=self._cookie_login
        )
        self.cookie_update_btn = ft.Button(
            "쿠키 업데이트", icon=ft.Icons.UPLOAD_FILE, on_click=self._pick_cookie_file
        )
        self.cookie_status = ft.Text(size=12, color=_muted_color)
        advanced = ft.ExpansionTile(
            title=ft.Text("고급 옵션"),
            controls=[
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Row([self.delay_field, self.retries_field, self.loglevel_dd]),
                            self.force_cb,
                            self.menu_field,
                            # 쿠키: 직접 입력칸 + 파일에서 불러오는 버튼 + 저장 상태.
                            ft.Column(
                                [
                                    self.cookie_field,
                                    ft.Row(
                                        [
                                            self.cookie_login_btn,
                                            self.cookie_update_btn,
                                            self.cookie_status,
                                        ],
                                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                        spacing=12,
                                    ),
                                ],
                                spacing=6,
                            ),
                        ],
                        spacing=10,
                    ),
                    # 상단 여백을 넉넉히 둬 첫 입력칸의 떠오른 label("딜레이(초)")이
                    # ExpansionTile 타이틀 행에 가려지지 않게 한다(controls_padding 기본 0).
                    padding=ft.Padding(left=16, top=20, right=16, bottom=12),
                )
            ],
        )

        self.progress = ft.ProgressBar(value=0)
        self.status = ft.Text("대기 중", size=13)
        self.counts_text = ft.Text("", size=13, color=ft.Colors.GREY)
        self.log_view = ft.ListView(expand=True, spacing=2, auto_scroll=True)

        page.add(
            ft.Column(
                [
                    ft.Text("네이버 블로그 크롤러", size=22, weight=ft.FontWeight.BOLD),
                    # 현재 버전과 업데이트 버튼을 한 줄에 양 끝으로 배치한다.
                    ft.Row(
                        [self.update_status, self.update_btn],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    # 블로그 아이디와 출력 폴더는 하나의 입력 묶음이므로 사이 간격을
                    # 좁혀(6) 시각적으로 묶고, 바깥 간격(12)과 구분한다.
                    ft.Column(
                        [
                            self.blog_field,
                            ft.Row(
                                [self.out_field, self.browse_btn],
                                # 출력 폴더 입력칸과 찾아보기 버튼을 상하 중앙 정렬한다.
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                        ],
                        spacing=6,
                    ),
                    self.retry_cb,
                    advanced,
                    ft.Row([self.start_btn, self.stop_btn, self.open_btn]),
                    self.progress,
                    # 상태·집계 텍스트도 SelectionArea로 감싸 드래그로 선택·복사할 수
                    # 있게 한다(에러 메시지 등을 그대로 복사하기 위함).
                    ft.SelectionArea(content=ft.Column([self.status, self.counts_text], spacing=4)),
                    # 결과 로그 영역에도 입력칸 라벨과 같은 형식(같은 muted 색)의 제목을
                    # 달아 출력 폴더·블로그 아이디 입력칸과 일관성을 준다.
                    ft.Column(
                        [
                            ft.Text("결과 로그", size=12, color=_muted_color),
                            ft.Container(
                                # SelectionArea로 감싸 드래그 선택·복사를 가능하게 한다.
                                content=ft.SelectionArea(content=self.log_view),
                                expand=True,
                                border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
                                border_radius=8,
                                padding=8,
                            ),
                        ],
                        spacing=6,
                        expand=True,
                    ),
                ],
                spacing=12,
                expand=True,
            )
        )
        self._refresh_failures()
        # v0.1.1까지 쓰던 평문 쿠키 파일을 OS 보관소로 옮기고 지운다. 앱 시작 시점에 하되
        # (OTA 업데이트는 새 설치가 아니라 설치 훅으로는 기존 사용자를 놓친다, 핸드오프
        # D-6) **화면을 만들 수 있는 여기서** 한다. main()에서 하면 이관은 로깅 설정보다
        # 앞서 실행되어, 실패해도 로그에도 화면에도 아무 흔적이 남지 않는다.
        self._migration = migrate_legacy_cookie()
        self._refresh_cookie_status()

    # -- 이벤트 ----------------------------------------------------------
    async def _pick_folder(self, _e: ft.ControlEvent) -> None:
        path = await self.file_picker.get_directory_path(dialog_title="출력 폴더 선택")
        if path:
            self.out_field.value = path
            self.out_field.update()
            # 다음 실행에서 같은 폴더로 이어받을 수 있게 기억한다.
            _save_gui_settings({**_load_gui_settings(), "output_dir": path})
            self._refresh_failures()

    async def _pick_cookie_file(self, _e: ft.ControlEvent) -> None:
        """쿠키 파일을 골라 파싱·저장한다('쿠키 업데이트' 버튼)."""
        result = await self.file_picker.pick_files(
            dialog_title="쿠키 파일 선택 (cookies.txt 또는 JSON)",
            allow_multiple=False,
        )
        path = _first_picked_path(result)
        if path:
            self._update_cookie(Path(path))

    def _update_cookie(self, path: Path) -> None:
        """쿠키 파일을 파싱해 내부 저장소에 저장하고 상태를 갱신한다."""
        try:
            cookie = parse_cookie_file(path)
        except InvalidCookieFile as exc:
            self._set_cookie_status(f"쿠키 파일 오류: {exc}", ft.Colors.RED)
            return
        try:
            save_cookie(cookie)
        except CredentialStoreError as exc:
            # 파싱은 됐으나 OS 보관소 기록에 실패(접근 거부·한도 초과 등).
            # 조용히 넘기면 사용자가 로그인됐다고 오해하므로 알린다.
            logger.error("쿠키 저장 실패", exc_info=True)
            self._set_cookie_status(f"쿠키 저장 실패: {exc}", ft.Colors.RED)
            return
        # 파일에서 저장했으면 직접 입력칸은 비워, 저장된 쿠키를 쓰도록 한다.
        self.cookie_field.value = ""
        if self.cookie_field.page is not None:
            self.cookie_field.update()
        self._refresh_cookie_status("쿠키 저장됨 — 카페 백업에 자동 사용됩니다. ✓")

    def _cookie_login(self, _e: ft.ControlEvent) -> None:
        """'네이버 로그인' 버튼 — 로그인 웹뷰 헬퍼를 오프스레드로 띄운다.

        헬퍼(pywebview)는 별도 프로세스에서 몇 분간 블로킹될 수 있으므로 UI 스레드가
        아니라 백그라운드에서 실행한다(크롤링과 동일한 page.run_thread 패턴). 진행 중
        재클릭은 로그인 창이 여러 개 뜨지 않도록 무시한다(_on_update_click의 재진입 가드와 동일).
        """
        if getattr(self, "_cookie_login_busy", False):
            return
        self._cookie_login_busy = True
        self.page.run_thread(self._run_cookie_login)

    def _run_cookie_login(self) -> None:
        """헬퍼로 로그인 세션 쿠키를 받아 저장한다(백그라운드 스레드).

        헤더를 얻으면 내부 저장소에 저장하고, 실패/취소면 저장하지 않아 기존 쿠키를
        보존한다. 파일 경로(_update_cookie)와 같은 상태 텍스트로 결과를 알린다.
        """
        try:
            header = login_and_capture()
            if header:
                try:
                    save_cookie(header)
                except CredentialStoreError as exc:
                    # 로그인은 됐는데 보관소 기록이 실패한 경우. 성공으로 표시하면
                    # 사용자는 백업이 왜 안 되는지 알 수 없다.
                    logger.error("로그인 쿠키 저장 실패", exc_info=True)
                    self._set_cookie_status(f"쿠키 저장 실패: {exc}", ft.Colors.RED)
                    return
                self._refresh_cookie_status(
                    "네이버 로그인 완료 — 쿠키를 저장했습니다. 카페 백업에 자동 사용됩니다. ✓"
                )
            else:
                self._set_cookie_status(
                    "네이버 로그인이 취소되었거나 실패했습니다. 기존 쿠키는 그대로 둡니다.",
                    ft.Colors.RED,
                )
        finally:
            # 다음 클릭이 다시 로그인 창을 띄울 수 있도록 진행 플래그를 해제한다.
            self._cookie_login_busy = False

    def _refresh_cookie_status(self, success: str | None = None) -> None:
        """쿠키 상태를 한곳에서 판정해 상태 텍스트에 반영한다.

        ``success``는 방금 저장에 성공한 경우의 문구다. **성공 문구보다 이관 경고가
        우선한다** — 저장이 잘 됐다고 초록 문구를 띄우면, 평문 파일이 아직 디스크에 남아
        있다는 경고를 덮어 사용자가 문제가 해결됐다고 오해한다. 모든 경로가 이 메서드를
        지나게 해서 그 우선순위를 한 곳에서만 결정한다.

        평문 파일이 실제로 사라졌으면 노출 경고는 저절로 걷힌다. 새 쿠키를 저장하면 손실
        안내도 마찬가지다.
        """
        result = self._migration
        if result.exposed and not result.path.exists():
            # 사용자가 직접 지웠다. 더 이상 노출이 아니다.
            result = replace(result, exposed=False)
        stored = success is not None or load_cookie() is not None
        if stored and result.outcome is CookieMigration.LOST:
            # 방금 저장에 성공했다면 "로그인이 풀렸다"는 더 이상 사실이 아니다. 낡은 문구가
            # 이미 한 일을 다시 하라고 시키면 사용자는 로그인이 안 먹은 줄 안다.
            result = replace(result, outcome=CookieMigration.NOTHING)
        advice = migration_advice(result)

        if result.exposed:
            # exposed면 migration_advice는 항상 문구를 돌려준다(빈 화면이 나올 수 없다).
            assert advice is not None
            self._set_cookie_status(advice, ft.Colors.RED)
        elif success is not None:
            self._set_cookie_status(success, ft.Colors.GREEN)
        elif stored:
            self._set_cookie_status("저장된 쿠키: 있음 ✓", ft.Colors.GREEN)
        elif advice is not None:
            self._set_cookie_status(advice, ft.Colors.RED)
        else:
            self._set_cookie_status("저장된 쿠키: 없음", self._muted_color)

    def _set_cookie_status(self, message: str, color: str | None) -> None:
        self.cookie_status.value = message
        self.cookie_status.color = color
        if self.cookie_status.page is not None:
            self.cookie_status.update()

    # -- 업데이트 --------------------------------------------------------
    def _set_update_status(self, message: str, color: str | None) -> None:
        self.update_status.value = message
        self.update_status.color = color
        if self.update_status.page is not None:
            self.update_status.update()

    def _auto_check_updates(self) -> None:
        """시작 워커 — 설치본 유지보수를 먼저 하고, 이어서 업데이트를 확인한다.

        유지보수(``App().run()``)를 건너뛰면 업데이트할 때마다 이전 전체 패키지가 그대로
        쌓인다. velopack은 네이티브 모듈이라 import만으로도 느려서 이 워커 스레드에서만 부른다.
        """
        velopack_update.run_startup_maintenance()
        self._check_updates(manual=False)

    def _on_update_click(self) -> None:
        """업데이트 버튼 클릭 — 아직 미확인이면 확인을, 새 버전이 있으면 적용한다."""
        if self._pending_update is None:
            self.page.run_thread(lambda: self._check_updates(manual=True))
            return
        if self._applying:
            # 적용이 이미 진행 중이면 재클릭으로 중복 다운로드/적용을 시작하지 않는다.
            return
        self._applying = True
        self.update_btn.disabled = True
        if self.update_btn.page is not None:
            self.update_btn.update()
        self.page.run_thread(self._download_and_apply)

    def _check_updates(self, manual: bool) -> None:
        """새 릴리스를 확인해 버튼·상태를 갱신한다(백그라운드 스레드에서 호출).

        설치본이 아니면 확인 자체를 하지 않는다. Velopack의 ``UpdateManager``는 생성 시점에
        설치 컨텍스트를 요구해서, 개발 실행에서는 ``RuntimeError("This application is not
        properly installed")``로 죽는다 — 그걸 "업데이트 확인 실패"로 보여 주면 사용자에게는
        고장으로 보인다(실측 확인). 이 안내는 버튼을 눌렀을 때(``manual``)만 띄운다.

        설치본에서는 시작 시 확인이든 버튼이든 결과(새 버전·최신·실패)를 **항상** 화면에
        남긴다. 시작 시 결과를 "새 버전"일 때만 보여 주면, 실패했을 때 "현재 버전 vX"만 남아
        사용자는 최신으로 착각하고 버튼을 눌러야 그제서야 새 버전을 보게 된다.

        확인은 한 번에 하나만 돈다. 시작 확인이 느린 네트워크에 묶인 동안 버튼으로 두 번째
        확인이 겹치면, 늦게 끝난 쪽이 "다운로드 중…" 같은 더 최신 상태를 덮어쓴다. 이미
        "확인 중…"이 떠 있으므로 겹친 호출은 아무것도 하지 않고 돌아간다.
        """
        if not self._check_lock.acquire(blocking=False):
            return
        try:
            self._check_updates_once(manual)
        finally:
            self._check_lock.release()

    def _check_updates_once(self, manual: bool) -> None:
        if not velopack_update.is_installed():
            if manual:
                self._set_update_status(
                    f"설치본이 아닙니다 (개발 실행, v{__version__}). "
                    "자동 업데이트는 설치 프로그램으로 설치한 앱에서 동작합니다.",
                    self._muted_color,
                )
            return
        self._set_update_status("업데이트 확인 중…", self._muted_color)
        try:
            info = velopack_update.check()
        except Exception as exc:
            logger.warning("업데이트 확인 실패", exc_info=True)
            self._set_update_status(f"업데이트 확인 실패: {exc}", ft.Colors.AMBER)
            return
        if info is not None:
            version = velopack_update.target_version(info)
            self._pending_update = info
            # ft.Button에는 text 필드가 없다 — .content 를 갱신해야 라벨이 실제로 바뀐다.
            self.update_btn.content = f"v{version} 로 업데이트 후 재시작"
            self.update_btn.icon = ft.Icons.SYSTEM_UPDATE
            if self.update_btn.page is not None:
                self.update_btn.update()
            self._set_update_status(
                f"새 버전 v{version} 사용 가능 (현재 v{__version__})", ft.Colors.GREEN
            )
        else:
            self._set_update_status(f"최신 버전입니다 (v{__version__}).", self._muted_color)

    def _reset_applying(self) -> None:
        """적용 시도가 중단·실패했을 때 재시도할 수 있도록 버튼·재진입 가드를 되돌린다."""
        self._applying = False
        self.update_btn.disabled = False
        if self.update_btn.page is not None:
            self.update_btn.update()

    def _download_and_apply(self) -> None:
        """새 릴리스를 내려받아 적용하고 앱을 재시작한다(Velopack이 교체를 담당한다)."""
        info = self._pending_update
        if info is None:
            self._reset_applying()
            return
        # Velopack 설치 컨텍스트가 아니면 교체할 대상이 없다(개발 실행, 또는 macOS에서
        # .app 번들 밖으로 꺼내 실행한 경우). 플랫폼을 가리지 않는 하나의 조건이다.
        if not velopack_update.is_installed():
            self._set_update_status(
                "설치본이 아니어서 자동 업데이트를 적용할 수 없습니다. "
                "릴리스 페이지에서 설치 프로그램을 받아 주세요.",
                ft.Colors.AMBER,
            )
            self._pending_update = None
            self._reset_applying()
            return
        try:
            self._set_update_status("다운로드 중… 0%", None)
            velopack_update.download(info, self._download_progress)
        except Exception as exc:
            logger.error("업데이트 다운로드 실패", exc_info=True)
            self._set_update_status(f"업데이트 실패: {exc}", ft.Colors.RED)
            self._pending_update = None
            self._reset_applying()
            return
        self._set_update_status("업데이트를 적용하고 재시작합니다…", ft.Colors.GREEN)
        try:
            self.page.update()
        except Exception:
            logger.debug("페이지 갱신 실패(창 종료 중일 수 있음)", exc_info=True)
        # 상태 문구가 화면에 반영될 짧은 여유를 주고 교체·재시작을 시작한다.
        time.sleep(0.4)
        try:
            velopack_update.apply_and_restart(info)
        except Exception as exc:
            # 여기까지 오면 Velopack이 프로세스를 재시작해야 정상이다. 예외가 났다는 건
            # 적용을 시작하지 못했다는 뜻이므로 재시도할 수 있게 되돌린다.
            logger.error("업데이트 적용 실패", exc_info=True)
            self._set_update_status(f"업데이트 적용 실패: {exc}", ft.Colors.RED)
            self._reset_applying()

    def _download_progress(self, frac: float) -> None:
        self._set_update_status(f"다운로드 중… {int(frac * 100)}%", None)

    def _open_folder(self, _e: ft.ControlEvent) -> None:
        path = Path(self.out_field.value.strip() or _default_output_dir()).resolve()
        if not path.exists():
            return
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False)

    def _on_close(self, _e: ft.ControlEvent) -> None:
        """창이 닫히면 렌더 틱 스레드를 깨워 깔끔히 종료시킨다."""
        self._app_closing.set()
        self._status_dirty.set()

    def _refresh_failures(self) -> None:
        """현재 출력 폴더의 이전 실패 건수에 따라 재시도 체크박스를 보인다."""
        out_dir = Path(self.out_field.value.strip() or _default_output_dir())
        try:
            count = len(FailureStore.load(out_dir))
        except CrawlerError:
            count = 0
        self.retry_cb.visible = count > 0
        self.retry_cb.label = f"이전 실패 {count}건 다시 시도"
        if self.retry_cb.page is not None:
            self.retry_cb.update()

    def _start(self) -> None:
        if not self.blog_field.value.strip():
            # 검증 실패는 사용자가 방금 누른 단발 이벤트이자 UI 스레드 위에서
            # 일어나므로, 백그라운드 렌더 틱으로 넘기지 않고 곧바로 반영해 지연
            # 없이 보이게 한다(틱 핸드오프는 수집 루프의 고빈도 갱신 전용).
            self._set_status_now("블로그 아이디/URL 또는 카페 주소를 입력하세요.", ft.Colors.RED)
            return
        self._stop.clear()
        self.page.run_thread(self._crawl)

    # -- 크롤링(백그라운드 스레드) ---------------------------------------
    def _crawl(self) -> None:
        # 시작과 동시에 이전 실행의 결과·에러 표시를 모두 비운다. status도 함께
        # 초기화해야 직전 에러 문구(예: "블로그 아이디를 입력하세요")가 수집이
        # 시작될 때까지 빨갛게 남아 보이지 않는다.
        self.log_view.controls.clear()
        self.progress.value = 0
        self.counts_text.value = ""
        self.status.value = "시작 준비 중…"
        self.status.color = None
        # 입력 비활성화와 위 초기화를 page.update로 한 번에 반영한다.
        self._set_running(True)
        try:
            options = self._read_options()
        except ValueError as exc:
            self._set_status(str(exc), ft.Colors.RED)
            self._set_running(False)
            return

        setup_logging(options["log_dir"], level=options["log_level"], console=_console)

        out_dir: Path = options["out_dir"]
        try:
            client, crawler, failures = self._build_source(self.blog_field.value, options, out_dir)
        except (InvalidBlogReference, InvalidCafeReference) as exc:
            self._set_status(str(exc), ft.Colors.RED)
            self._set_running(False)
            return

        counts: Counter[Outcome] = Counter()
        interrupted = False
        try:
            with client:
                # 수집은 전체 건수를 미리 알 수 없으므로 진행바를 indeterminate로 두고
                # 모은 글 수를 실시간으로 보여준다.
                self.progress.value = None
                self.progress.update()
                self._set_status("글 목록 수집 중… 0개")
                plan = crawler.build_plan(on_collect=self._on_collect)
                total = plan.total
                self.progress.value = 0
                self.progress.update()
                self._set_status(f"대상 {total}건 백업 중…")
                for done, result in enumerate(crawler.run(plan), start=1):
                    if self._stop.is_set():
                        interrupted = True
                        break
                    counts[result.outcome] += 1
                    self._on_result(done, total, result, counts)
                failures.save()
        except CrawlerError as exc:
            # 수집 단계 실패(예: 존재하지 않는 블로그)면 진행바가 수집용
            # indeterminate(스피너) 상태로 멈춰 있을 수 있다. 초기 상태(0)로
            # 되돌려 멈춘 스피너가 남지 않게 한다.
            self.progress.value = 0
            self._set_status(f"오류: {exc}", ft.Colors.RED)
            self._set_running(False)
            return

        # 이번 실행 대상이 아니라 출력 폴더의 현재 상태 전체를 합친다(D-2). 중지
        # 시에도 이 지점에 도달하므로 진행분만으로도 합본이 만들어진다(D-8).
        # 합본은 파생물이다(D-11) — 실패해도 개별 글은 이미 저장돼 있으므로 여기서
        # 예외가 새면 _finish에 닿지 못해 시작 버튼이 앱 재시작까지 고착된다.
        # `_check_updates`/`_download_and_apply`와 같은 패턴으로 잡아 상태만 알린다.
        try:
            merged_path = write_merged(out_dir)
            merge_error: Exception | None = None
        except Exception as exc:
            logger.warning("합본 생성 실패", exc_info=True)
            merged_path = None
            merge_error = exc
        self._finish(counts, interrupted, merged_path, merge_error)

    def _read_options(self) -> dict[str, object]:
        try:
            delay = float(self.delay_field.value)
            max_retries = int(self.retries_field.value)
        except (TypeError, ValueError) as exc:
            raise ValueError("딜레이·최대 재시도 값이 올바르지 않습니다.") from exc
        menu_raw = (self.menu_field.value or "").strip()
        if menu_raw and not menu_raw.isdigit():
            raise ValueError("카페 게시판 menuId는 숫자여야 합니다.")
        return {
            "out_dir": Path(self.out_field.value.strip() or _default_output_dir()),
            "delay": delay,
            "max_retries": max_retries,
            "force": bool(self.force_cb.value),
            "cookie": (self.cookie_field.value or "").strip(),
            "menu_id": int(menu_raw) if menu_raw else None,
            # 로그는 앱 데이터 아래 절대 경로다 — cwd가 보장되지 않고, 설치 폴더는
            # 업데이트 때 통째로 교체된다.
            "log_dir": app_data_dir() / "logs",
            "log_level": logging.getLevelNamesMapping()[self.loglevel_dd.value],
        }

    def _build_source(
        self, target: str, options: dict[str, object], out_dir: Path
    ) -> tuple[PostSource, Crawler, FailureStore]:
        """입력에 따라 블로그/카페 클라이언트와 크롤러를 구성한다.

        카페 주소면 카페 본문 파서(:func:`parse_cafe_body`)와 세션 쿠키를 주입하고,
        아니면 기존 블로그 경로를 그대로 쓴다.

        Raises:
            InvalidBlogReference: 블로그 아이디/URL을 인식하지 못한 경우.
            InvalidCafeReference: 카페 주소를 인식하지 못한 경우.
        """
        failures = FailureStore.load(out_dir)
        client: PostSource
        if is_cafe_reference(target):
            ref = resolve_cafe_reference(target)
            # 직접 입력한 쿠키가 있으면 그것을, 없으면 '쿠키 업데이트'로 저장한 쿠키를 쓴다.
            cookie = str(options["cookie"]) or load_cookie()
            menu_id = options["menu_id"]
            client = NaverCafeClient(
                ref,
                cookie=cookie,
                menu_id=menu_id if isinstance(menu_id, int) else None,
                delay=float(options["delay"]),  # type: ignore[arg-type]
                max_retries=int(options["max_retries"]),  # type: ignore[arg-type]
            )
            crawler = Crawler(
                client,
                out_dir,
                failures,
                force=bool(options["force"]),
                retry_failed=self.retry_cb.value,
                parse_body=parse_cafe_body,
            )
        else:
            blog_id = resolve_blog_id(target)
            client = NaverBlogClient(
                blog_id,
                delay=float(options["delay"]),  # type: ignore[arg-type]
                max_retries=int(options["max_retries"]),  # type: ignore[arg-type]
            )
            crawler = Crawler(
                client,
                out_dir,
                failures,
                force=bool(options["force"]),
                retry_failed=self.retry_cb.value,
            )
        return client, crawler, failures

    # -- UI 갱신 헬퍼(스레드에서 호출) -----------------------------------
    def _on_collect(self, count: int) -> None:
        """글 목록 수집 진행 콜백 — 모은 건수를 실시간으로 보여준다."""
        self._set_status(f"글 목록 수집 중… {count}개")

    def _on_result(self, done: int, total: int, result: object, counts: Counter[Outcome]) -> None:
        outcome = result.outcome  # type: ignore[attr-defined]
        label, color = _OUTCOME_STYLE[outcome]
        seq = result.seq  # type: ignore[attr-defined]
        title = result.meta.title[:48]  # type: ignore[attr-defined]
        row = ft.Row(
            [
                ft.Text(f"{seq:04d}", size=12, color=ft.Colors.GREY, width=46),
                ft.Text(label, size=12, color=color, width=72),
                ft.Text(title, size=12, expand=True, no_wrap=True),
            ],
            spacing=8,
        )
        self.log_view.controls.append(row)
        if len(self.log_view.controls) > _MAX_LOG_ROWS:
            del self.log_view.controls[0]
        self.progress.value = done / total if total else None
        self.counts_text.value = self._counts_line(counts)
        # 페이지 전체가 아니라 바뀐 컨트롤만 갱신해 한 건씩 즉시(실시간) 반영한다.
        # (page.update()는 전체를 스캔/전송해 무겁고, 빠른 연속 호출 시 뭉쳐 보인다.)
        self.log_view.update()
        self.progress.update()
        self.counts_text.update()

    def _counts_line(self, counts: Counter[Outcome]) -> str:
        parts = [
            f"{label} {counts.get(outcome, 0)}"
            for outcome, (label, _color) in _OUTCOME_STYLE.items()
        ]
        return "  ·  ".join(parts)

    def _finish(
        self,
        counts: Counter[Outcome],
        interrupted: bool,
        merged_path: Path | None,
        merge_error: Exception | None = None,
    ) -> None:
        # 합본이 실제로 만들어졌을 때만 위치를 덧붙인다 — 없는 파일 경로를
        # 안내하면 혼동만 준다. 실패했을 때는 사유를 알린다(D-11) — 개별 글은
        # 이미 저장돼 있으므로 크롤링 자체의 완료/중단 문구는 그대로 보여 준다.
        if merge_error is not None:
            merged_note = f" (전체 합본 생성 실패: {merge_error})"
        elif merged_path is not None:
            merged_note = f" (전체 합본: {merged_path})"
        else:
            merged_note = ""
        if interrupted:
            self._set_status(
                "중단됨 — 받은 글은 저장되었습니다. 다시 시작하면 이어서 진행합니다." + merged_note,
                ft.Colors.AMBER,
            )
        else:
            self._set_status("완료" + merged_note, ft.Colors.GREEN)
        self.counts_text.value = self._counts_line(counts)
        self.open_btn.disabled = False
        self._set_running(False)

    def _set_running(self, running: bool) -> None:
        self.start_btn.disabled = running
        self.stop_btn.disabled = not running
        # 실행 중에는 입력·출력 폴더 선택을 잠가 진행 중인 작업과 어긋나지 않게 한다.
        for control in (self.blog_field, self.out_field, self.browse_btn, self.force_cb):
            control.disabled = running
        self.page.update()

    def _set_status(self, message: str, color: str | None = None) -> None:
        """상태 텍스트 갱신을 예약한다.

        실제 반영은 렌더 틱(:meth:`_ui_ticker`, 0.2초)에서 일괄 처리한다. 수집
        루프처럼 초당 수십~수백 번 호출돼도 화면 갱신은 0.2초마다 한 번으로
        합쳐져(최신 값만 반영) 화면이 밀리지 않는다.
        """
        with self._status_lock:
            self._status_msg = message
            self._status_color = color
        self._status_dirty.set()

    def _set_status_now(self, message: str, color: str | None = None) -> None:
        """상태 텍스트를 즉시 반영한다(UI 스레드의 단발 이벤트 전용).

        :meth:`_set_status`와 달리 렌더 틱(:meth:`_ui_ticker`)을 거치지 않고 바로
        :meth:`_flush_status`를 호출한다. 시작 버튼 검증처럼 사용자가 방금 일으킨
        이벤트는 백그라운드 틱으로 넘길 때 생기는 핸드오프 지연 없이 즉시 보여야
        한다. 반드시 UI 스레드(이벤트 핸들러)에서만 호출한다 — 백그라운드 스레드의
        고빈도 갱신은 :meth:`_set_status`로 틱에 모아야 화면이 밀리지 않는다.
        """
        with self._status_lock:
            self._status_msg = message
            self._status_color = color
        self._flush_status()

    def _ui_ticker(self) -> None:
        """상태 변경을 즉시 반영하고, 직후의 연속 변경만 묶는 렌더 루프.

        변경이 없으면 :attr:`_status_dirty`에서 블록해 유휴 시 깨어나지 않는다.
        변경이 들어오면 dirty를 내린 뒤 **곧바로 반영**(leading edge)하고, 그 다음
        0.2초를 쉬어 그 창 안의 추가 변경을 모은다(throttle). 이렇게 해야 시작 버튼
        검증 에러처럼 단발성 변경이 0.2초 지연 없이 즉시 보이고, 수집 루프처럼 초당
        수십~수백 번 들어오는 변경은 0.2초마다 최신 값 하나로 합쳐진다. dirty를
        flush·sleep 전에 내려야, 쉬는 동안 들어온 변경이 dirty를 다시 세워 다음
        루프에서 누락 없이 반영된다. 데몬 스레드이므로 창이 닫히면 함께 종료되며,
        종료 직전 마지막 상태를 한 번 더 반영(drain)해 완료·중단 문구가 누락되지
        않게 한다.
        """
        while not self._app_closing.is_set():
            self._status_dirty.wait()
            if self._app_closing.is_set():
                break
            self._status_dirty.clear()
            self._flush_status()
            time.sleep(_UI_TICK_SECONDS)
        self._flush_status()

    def _flush_status(self) -> None:
        """예약된 최신 상태 텍스트를 실제 컨트롤에 반영한다(렌더 틱 전용)."""
        with self._status_lock:
            message, color = self._status_msg, self._status_color
        if self.status.page is None:
            return
        self.status.value = message
        self.status.color = color
        try:
            self.status.update()
        except Exception:
            # 창 종료 중 컨트롤/연결이 해제되면 update가 실패할 수 있다. 데몬
            # 스레드가 조용히 죽어 이후 상태 갱신이 멈추는 것을 막고자 흡수하되,
            # 원인 추적이 가능하도록 디버그 로그로 남긴다(조용한 무시 아님).
            logger.debug("상태 텍스트 갱신 실패(창 종료 중일 수 있음)", exc_info=True)


def _first_picked_path(result: object) -> str | None:
    """FilePicker.pick_files 결과에서 첫 파일의 경로를 꺼낸다.

    flet 버전에 따라 결과가 파일 리스트이거나 ``.files``를 가진 이벤트일 수 있어
    두 형태를 모두 방어적으로 처리한다.
    """
    if result is None:
        return None
    files = getattr(result, "files", None)
    if files is None:
        files = result if isinstance(result, list) else None
    if not files:
        return None
    return getattr(files[0], "path", None)


def _view(page: ft.Page) -> None:
    CrawlerGUI(page)


def main() -> None:
    """GUI 실행 진입점(``naver-post-crawler-gui``).

    헬퍼 모드(:data:`~naver_post_crawler.cookie_login.HELPER_ENV`)로 재실행되면 GUI
    대신 로그인 웹뷰 헬퍼를 띄운다. 개발 실행·배포본 모두 이 진입점을 통과하므로 여기서
    한 번에 분기한다. 판정은 ``sys.argv``가 아니라 환경변수로 한다 — 배포본의 Flutter
    러너가 인자를 보면 파이썬을 아예 실행하지 않기 때문이다(cookie_login 모듈 참고).

    헬퍼는 일이 끝나면 :func:`~naver_post_crawler.cookie_login.exit_process`로 **프로세스째**
    끝낸다. ``SystemExit``으로 끝내면 배포본에서는 파이썬 스레드만 죽고 러너가 프로세스를
    붙잡고 있어, 자식의 종료를 기다리는 부모가 상한까지 매달린다(그 모듈 참고).
    """
    if is_helper_mode():
        # 무슨 일이 있어도 종료까지 간다. ``finally``인 이유: ``except Exception``만 두면
        # ``BaseException``(``SystemExit``·``KeyboardInterrupt``)이 그대로 빠져나가
        # ``exit_process``에 도달하지 못한다. 그러면 파이썬 스레드만 죽고 러너가 프로세스를
        # 붙잡아, 고치려던 5분 30초 정지가 그대로 돌아온다.
        #
        # 기본값 1은 "쓸 만한 결과를 못 남겼다"는 뜻이다. 수거에 성공한 뒤 정리 단계에서만
        # 터진 경우는 run_helper가 스스로 0을 돌려준다 — 여기서 1로 끝내면 부모가 이미
        # 기록된 쿠키를 returncode 때문에 버린다(cookie_login.parse_helper_output).
        code = 1
        try:
            code = run_helper()
        except Exception:
            logger.exception("로그인 헬퍼가 실패했습니다")
        finally:
            exit_process(code)
    # 평문 쿠키 이관은 CrawlerGUI.__init__에서 한다 — 결과를 사용자에게 보여줘야 하므로
    # 화면을 만들 수 있는 곳이어야 한다. 헬퍼 모드는 위에서 이미 갈라져 나가므로 로그인
    # 창을 띄우는 자식 프로세스가 이관을 중복 실행하지 않는다.
    ft.run(_view)


if __name__ == "__main__":
    main()
