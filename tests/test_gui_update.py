"""GUI 업데이트 계층(Velopack 전환) 검증.

커스텀 사이드카 업데이터를 Velopack 래퍼로 갈아 끼우면서 세 가지가 바뀐다.

1. 시작 워커가 **유지보수를 먼저** 부른다(오래된 nupkg를 지우는 지점이 거기뿐이다).
2. macOS에서도 자동 적용이 막히지 않는다(구 구현은 Windows 전용 사이드카였다).
3. 새 버전을 찾으면 버튼 라벨이 실제로 바뀐다 — flet 0.85의 ``ft.Button``에는 ``text``
   필드가 없어서 ``.text`` 대입은 아무 효과가 없었다(현재 살아 있는 버그).
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from naver_post_crawler import gui as gui_mod
from naver_post_crawler.gui import CrawlerGUI


def _update_gui() -> CrawlerGUI:
    """업데이트 흐름이 건드리는 속성만 갖춘 인스턴스(``__init__`` 우회)."""
    gui = object.__new__(CrawlerGUI)
    gui.page = SimpleNamespace(run_thread=lambda fn: None, update=lambda: None)  # type: ignore[assignment]
    gui.update_btn = SimpleNamespace(content="업데이트 확인", icon=None, disabled=False, page=None)  # type: ignore[assignment]
    gui.update_status = SimpleNamespace(value="", color=None, page=None)  # type: ignore[assignment]
    gui._muted_color = None  # type: ignore[assignment]
    gui._pending_update = None  # type: ignore[assignment]
    gui._applying = False  # type: ignore[assignment]
    gui._check_lock = threading.Lock()  # type: ignore[assignment]
    gui._set_update_status = lambda msg, color=None: None  # type: ignore[method-assign]
    return gui


def test_startup_worker_runs_maintenance_before_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-20
    order: list[str] = []
    monkeypatch.setattr(
        gui_mod.velopack_update, "run_startup_maintenance", lambda: order.append("maintenance")
    )
    gui = _update_gui()
    monkeypatch.setattr(
        gui_mod.CrawlerGUI, "_check_updates", lambda _self, manual: order.append("check")
    )

    gui._auto_check_updates()

    assert order == ["maintenance", "check"], (
        "오래된 nupkg 정리는 App().run()에서만 일어난다 — 확인보다 먼저 불러야 한다"
    )


def test_new_version_updates_button_content(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-21
    info = object()
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: True)
    monkeypatch.setattr(gui_mod.velopack_update, "check", lambda: info)
    monkeypatch.setattr(gui_mod.velopack_update, "target_version", lambda _i: "0.2.0")
    gui = _update_gui()

    gui._check_updates(manual=True)

    assert gui._pending_update is info
    assert "0.2.0" in gui.update_btn.content, (
        "ft.Button에는 text 필드가 없다 — .content를 갱신해야 라벨이 실제로 바뀐다"
    )


def test_apply_path_is_not_blocked_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-22
    calls: list[str] = []
    monkeypatch.setattr(gui_mod.sys, "platform", "darwin")
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: True)
    monkeypatch.setattr(
        gui_mod.velopack_update, "download", lambda _i, _cb=None: calls.append("download")
    )
    monkeypatch.setattr(
        gui_mod.velopack_update, "apply_and_restart", lambda _i: calls.append("apply")
    )
    monkeypatch.setattr(gui_mod.time, "sleep", lambda _s: None)
    gui = _update_gui()
    gui._pending_update = object()  # type: ignore[assignment]

    gui._download_and_apply()

    assert calls == ["download", "apply"]


def test_non_installed_context_does_not_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-23
    calls: list[str] = []
    messages: list[str] = []
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: False)
    monkeypatch.setattr(
        gui_mod.velopack_update, "download", lambda _i, _cb=None: calls.append("download")
    )
    monkeypatch.setattr(
        gui_mod.velopack_update, "apply_and_restart", lambda _i: calls.append("apply")
    )
    gui = _update_gui()
    gui._pending_update = object()  # type: ignore[assignment]
    gui._set_update_status = lambda msg, color=None: messages.append(msg)  # type: ignore[method-assign]

    gui._download_and_apply()

    assert calls == []
    assert messages, "왜 적용하지 않는지 사용자에게 알려야 한다"
    assert gui._applying is False, "재시도할 수 있게 가드가 풀려야 한다"


def test_reclick_while_applying_starts_no_worker() -> None:
    # covers: Test-24
    started: list[object] = []
    gui = _update_gui()
    gui.page = SimpleNamespace(run_thread=started.append, update=lambda: None)  # type: ignore[assignment]
    gui._pending_update = object()  # type: ignore[assignment]
    gui._applying = True  # type: ignore[assignment]

    gui._on_update_click()

    assert started == []


def test_dev_run_does_not_attempt_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-23
    # 실측 버그: 개발 실행(uv run python scripts/run.py)에서 velopack UpdateManager 생성이
    # RuntimeError("This application is not properly installed")로 죽어 화면에
    # "업데이트 확인 실패 + 트레이스백"이 떴다. 설치본이 아니면 확인 자체를 하지 않는다.
    messages: list[str] = []
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: False)

    def boom():
        raise RuntimeError("This application is not properly installed")

    monkeypatch.setattr(gui_mod.velopack_update, "check", boom)
    gui = _update_gui()
    gui._set_update_status = lambda msg, color=None: messages.append(msg)  # type: ignore[method-assign]

    gui._check_updates(manual=True)

    assert gui._pending_update is None
    assert messages, "왜 확인하지 않는지 알려야 한다"
    assert not any("실패" in m for m in messages), f"실패로 보이면 안 된다: {messages}"


def test_installed_run_still_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-23 (가드가 설치본까지 막아버리면 자동 업데이트가 죽는다)
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: True)
    monkeypatch.setattr(gui_mod.velopack_update, "check", lambda: None)
    calls: list[str] = []
    monkeypatch.setattr(
        gui_mod.velopack_update, "target_version", lambda _i: calls.append("v") or "0.2.0"
    )
    gui = _update_gui()

    gui._check_updates(manual=True)  # 예외 없이 "최신" 경로로 끝나야 한다


# -- 시작 시 자동 확인의 결과 표시 -----------------------------------------------------------
# 실측 증상: 시작 시 확인 결과가 "새 버전 있음"일 때만 화면에 나왔다. 실패하거나 최신이면
# 아무것도 바뀌지 않아 "현재 버전 vX"만 남고, 사용자는 최신으로 착각한다. 버튼을 눌러야
# 그제서야 새 버전이 보였다. 시작 시에도 결과를 항상 화면에 남겨야 한다.


def _recording_gui(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> CrawlerGUI:
    """상태 문구와 확인 호출을 한 줄 순서로 기록하는 GUI(설치본 시작 시나리오)."""
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: True)
    gui = _update_gui()
    gui._set_update_status = lambda msg, color=None: events.append(f"status:{msg}")  # type: ignore[method-assign]
    return gui


def test_startup_check_failure_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-O1
    events: list[str] = []
    gui = _recording_gui(monkeypatch, events)

    def offline():
        raise OSError("network unreachable")

    monkeypatch.setattr(gui_mod.velopack_update, "check", offline)

    gui._check_updates(manual=False)

    assert events, "시작 시 확인이 실패해도 화면에 알려야 한다"
    assert "업데이트 확인 실패" in events[-1], f"마지막 상태가 실패를 알려야 한다: {events}"
    assert gui._pending_update is None


def test_startup_up_to_date_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-O2
    events: list[str] = []
    gui = _recording_gui(monkeypatch, events)
    monkeypatch.setattr(gui_mod.velopack_update, "check", lambda: None)

    gui._check_updates(manual=False)

    assert events, "시작 시 최신이어도 확인 결과를 화면에 남겨야 한다"
    assert "최신 버전입니다" in events[-1], f"마지막 상태가 최신임을 알려야 한다: {events}"


def test_startup_shows_checking_before_network_call(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-O3
    events: list[str] = []
    gui = _recording_gui(monkeypatch, events)
    monkeypatch.setattr(gui_mod.velopack_update, "check", lambda: events.append("check"))

    gui._check_updates(manual=False)

    assert "check" in events
    before = events[: events.index("check")]
    assert any("업데이트 확인 중" in e for e in before), (
        f"네트워크 확인 전에 '확인 중'을 보여야 한다: {events}"
    )


def test_startup_dev_run_stays_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-O4 (개발 실행에서는 확인하지 않으며, 시작할 때마다 안내 문구를 띄우지 않는다)
    events: list[str] = []
    monkeypatch.setattr(gui_mod.velopack_update, "is_installed", lambda: False)
    monkeypatch.setattr(gui_mod.velopack_update, "check", lambda: events.append("check"))
    gui = _update_gui()
    gui._set_update_status = lambda msg, color=None: events.append(f"status:{msg}")  # type: ignore[method-assign]

    gui._check_updates(manual=False)

    assert events == []


def test_overlapping_check_starts_no_second_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: Test-O5
    # 시작 확인이 느린 네트워크에 묶인 동안 버튼을 누르면 두 번째 확인이 동시에 돌았다.
    # 늦게 끝난 쪽이 "다운로드 중…"이나 "새 버전 사용 가능"을 실패/최신 문구로 덮어쓴다.
    events: list[str] = []
    gui = _recording_gui(monkeypatch, events)

    def slow_check():
        events.append("check")
        if events.count("check") == 1:
            gui._check_updates(manual=True)  # 시작 확인이 진행 중일 때 버튼 클릭
        return None

    monkeypatch.setattr(gui_mod.velopack_update, "check", slow_check)

    gui._check_updates(manual=False)

    assert events.count("check") == 1, f"확인은 한 번에 하나만 돌아야 한다: {events}"
    assert "최신 버전입니다" in events[-1], f"진행 중이던 확인의 결과는 그대로 표시: {events}"

    gui._check_updates(manual=True)  # 앞 확인이 끝난 뒤의 클릭은 다시 확인해야 한다

    assert events.count("check") == 2, f"끝난 확인이 다음 확인을 막으면 안 된다: {events}"
