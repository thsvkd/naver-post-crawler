"""CLI 재시도 결정 로직·중단 처리·쿠키 출처 우선순위 테스트."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

import naver_post_crawler.cli as cli_mod
from naver_post_crawler.cli import _decide_retry, _resolve_cli_cookie, _run, main
from naver_post_crawler.cookie import CookieMigration, MigrationResult
from naver_post_crawler.crawler import CrawlPlan, Outcome, PostResult
from naver_post_crawler.failures import FailureStore
from naver_post_crawler.models import Post, PostMeta
from naver_post_crawler.writer import MERGED_FILENAME, write_post


def test_decide_retry_force_is_false() -> None:
    assert _decide_retry(None, 3, force=True) is False


def test_decide_retry_no_pending_is_false() -> None:
    assert _decide_retry(True, 0, force=False) is False


def test_decide_retry_flag_takes_priority() -> None:
    assert _decide_retry(True, 3, force=False) is True
    assert _decide_retry(False, 3, force=False) is False


def test_decide_retry_non_interactive_defaults_false() -> None:
    # pytest는 비대화형(콘솔 비-TTY)이므로 플래그 미지정 시 건너뛴다.
    assert _decide_retry(None, 3, force=False) is False


class _Plan:
    total = 5


class _InterruptingCrawler:
    """두 건을 처리한 뒤 Ctrl-C가 들어온 상황을 흉내낸다."""

    def run(self, plan: object) -> Iterator[PostResult]:
        meta = PostMeta(log_no=1, title="글", add_date_ms=1692576000000, is_anniversary=False)
        yield PostResult(1, 5, meta, Outcome.WRITTEN)
        yield PostResult(2, 5, meta, Outcome.WRITTEN)
        raise KeyboardInterrupt


def test_run_handles_interrupt_and_keeps_partial_results() -> None:
    counts, failed, interrupted = _run(_InterruptingCrawler(), _Plan())
    assert interrupted is True
    assert counts[Outcome.WRITTEN] == 2  # 중단 전까지의 결과는 보존
    assert failed == []


def test_resolve_cli_cookie_prefers_string(monkeypatch: pytest.MonkeyPatch) -> None:
    # 문자열 쿠키가 있으면 파일·저장된 쿠키를 보지 않는다.
    monkeypatch.setattr(cli_mod, "load_cookie", lambda: "STORED")
    assert _resolve_cli_cookie("NID_SES=x", Path("ignored.txt")) == "NID_SES=x"


def test_resolve_cli_cookie_reads_file(tmp_path: Path) -> None:
    path = tmp_path / "cookies.txt"
    path.write_text(".naver.com\tTRUE\t/\tTRUE\t0\tNID_SES\tFROMFILE\n", encoding="utf-8")
    assert _resolve_cli_cookie(None, path) == "NID_SES=FROMFILE"


def test_resolve_cli_cookie_bad_file_raises_bad_parameter(tmp_path: Path) -> None:
    path = tmp_path / "bad.txt"
    path.write_text(".google.com\tTRUE\t/\tFALSE\t0\tX\tY\n", encoding="utf-8")
    with pytest.raises(click.BadParameter):
        _resolve_cli_cookie(None, path)


def test_resolve_cli_cookie_falls_back_to_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_mod, "load_cookie", lambda: "STORED")
    assert _resolve_cli_cookie(None, None) == "STORED"


def test_since_after_until_raises_usage_error() -> None:
    """--since가 --until보다 늦으면 UsageError로 즉시 중단한다."""
    runner = CliRunner()
    result = runner.invoke(main, ["--since", "2023-12-31", "--until", "2023-01-01", "target"])
    assert result.exit_code != 0
    assert "--since가 --until보다" in result.output


# -- 평문 쿠키 이관 배선 ------------------------------------------------------
# 이 변경의 존재 이유는 평문 파일을 없애는 것이다. 결과를 받은 뒤의 분기만 검증하고
# **호출 자체**를 검증하지 않으면, 이관을 통째로 지워도 스위트가 초록색으로 남는다.
# covers 태그의 번호는 docs/handoff-credential-storage.md의 인수 기준이다.


def _spy_migration(
    monkeypatch: pytest.MonkeyPatch,
    outcome: CookieMigration = CookieMigration.NOTHING,
    *,
    exposed: bool = False,
) -> list[int]:
    calls: list[int] = []
    result = MigrationResult(outcome, exposed=exposed, path=Path("/tmp/cafe_cookie.txt"))

    def fake() -> MigrationResult:
        calls.append(1)
        return result

    monkeypatch.setattr(cli_mod, "migrate_legacy_cookie", fake)
    monkeypatch.setattr(cli_mod, "_check_update", lambda: None)
    return calls


def test_cli_runs_the_legacy_cookie_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-8
    calls = _spy_migration(monkeypatch)

    result = CliRunner().invoke(main, ["--check-update"])

    assert result.exit_code == 0, result.output
    assert calls == [1], "CLI 시작 시 이관을 정확히 한 번 실행해야 한다"


def test_cli_reports_a_lost_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-12b
    _spy_migration(monkeypatch, CookieMigration.LOST)

    result = CliRunner().invoke(main, ["--check-update"])

    # rich가 폭에 맞춰 줄을 접으므로 공백을 지우고 비교한다.
    assert "네이버로그인" in "".join(result.output.split()), (
        "쿠키를 잃었으면 무엇을 해야 하는지 알려야 한다"
    )


def test_cli_reports_a_leftover_plaintext_file(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-12b (지우지 못했으면 평문이 그대로 남아 있다)
    _spy_migration(monkeypatch, CookieMigration.MOVED, exposed=True)

    result = CliRunner().invoke(main, ["--check-update"])

    compact = "".join(result.output.split())
    assert "직접삭제해주세요" in compact
    assert "cafe_cookie.txt" in compact, "어느 파일을 지워야 하는지 알려야 한다"


def test_leftover_path_survives_rich_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    # covers: cred/Test-12b
    # 안내를 f-string으로 마크업에 두르면 rich가 경로의 대괄호를 태그로 해석해 조용히
    # 지운다(예외도 없다). 지워야 할 경로를 정확히 알리는 것이 이 문구의 존재 이유다.
    bracketed = Path("/tmp/te[st]/cafe_cookie.txt")
    result_obj = MigrationResult(CookieMigration.MOVED, exposed=True, path=bracketed)
    monkeypatch.setattr(cli_mod, "migrate_legacy_cookie", lambda: result_obj)
    monkeypatch.setattr(cli_mod, "_check_update", lambda: None)

    result = CliRunner().invoke(main, ["--check-update"])

    assert "te[st]" in "".join(result.output.split()), "경로의 대괄호가 사라졌다"


# -- 전체 합본 txt(merged) 생성 배선 -----------------------------------------------
# docs/handoff-merged-txt.md §4 인수 기준. covers 태그는 그 문서의 Test-N.
# _backup()이 크롤링 루프 종료 직후·_print_summary 호출 전에 write_merged를 부르는지를,
# main() 전체를 실행해(_build_blog만 가짜로 바꿔) 검증한다 — 실제 파일이 디스크에
# 남아야 "합본이 폴더의 현재 상태를 반영한다"를 의미 있게 확인할 수 있기 때문이다.


class _FakeClient:
    """``with client:``만 통과시키는 대역 — 실제 네트워크는 만들지 않는다."""

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


_MERGE_META_BASE_MS = 1692576000000  # 2023-08-21 09:00 KST


def _cli_meta(log_no: int, title: str) -> PostMeta:
    return PostMeta(
        log_no=log_no, title=title, add_date_ms=_MERGE_META_BASE_MS, is_anniversary=False
    )


class _ScriptedCrawler:
    """``_backup()``이 기대하는 최소 인터페이스(``build_plan``·``run``·``retry_failed``)를
    흉내내며, 실제로 ``write_post``로 파일을 남기는 가짜 크롤러.

    합본이 디스크의 실제 상태를 반영하는지 검증하려면 가짜 크롤러도 진짜 파일을
    남겨야 한다 — counts만 흉내 내면 "글이 저장됐다"는 전제 자체가 거짓이 된다.
    """

    def __init__(
        self,
        out_dir: Path,
        posts: list[Post],
        *,
        stop_after: int | None = None,
        fail_log_nos: frozenset[int] = frozenset(),
    ) -> None:
        self._out_dir = out_dir
        self._posts = posts
        self._stop_after = stop_after
        self._fail_log_nos = fail_log_nos

    def build_plan(self, *, since: object = None, until: object = None) -> CrawlPlan:
        return CrawlPlan(targets=[p.meta for p in self._posts], skipped_anniversary=0)

    def run(self, plan: CrawlPlan) -> Iterator[PostResult]:
        for seq, meta in enumerate(plan.targets, start=1):
            if self._stop_after is not None and seq > self._stop_after:
                raise KeyboardInterrupt
            if meta.log_no in self._fail_log_nos:
                yield PostResult(seq, plan.total, meta, Outcome.FAILED, error="주입된 실패")
                continue
            post = next(p for p in self._posts if p.meta.log_no == meta.log_no)
            path = write_post(self._out_dir, seq, post)
            yield PostResult(seq, plan.total, meta, Outcome.WRITTEN, path=path)


def _invoke_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crawler: _ScriptedCrawler,
    failures: FailureStore,
):
    """가짜 크롤러로 ``main()``을 끝까지 실행한다(``_build_blog``만 가짜로 바꾼다)."""
    # setup_logging을 스텁하지 않으면 실제 main()이 naver_post_crawler 로거에
    # RotatingFileHandler·RichHandler를 붙이고 propagate=False로 만들어, 이후
    # caplog 기반 테스트가 세션 내 실행 순서에 따라 깨진다(tests/test_gui.py가
    # gui_mod.setup_logging을 no-op으로 패치하는 기존 패턴을 그대로 따른다).
    monkeypatch.setattr(cli_mod, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr(
        cli_mod,
        "_build_blog",
        lambda target, out_dir, *, delay, max_retries: (
            "[bold]테스트 백업[/bold]",
            _FakeClient(),
            crawler,
            failures,
        ),
    )
    monkeypatch.setattr(
        cli_mod,
        "migrate_legacy_cookie",
        lambda: MigrationResult(CookieMigration.NOTHING, exposed=False, path=Path("/nonexistent")),
    )
    args = ["-o", str(tmp_path), "--log-dir", str(tmp_path / "logs"), "타깃"]
    return CliRunner().invoke(main, args)


def test_backup_creates_merged_file_after_a_normal_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-15
    posts = [Post(meta=_cli_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in (1, 2)]
    crawler = _ScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    merged = tmp_path / MERGED_FILENAME
    assert merged.exists()
    content = merged.read_text(encoding="utf-8")
    assert "본문1" in content
    assert "본문2" in content


def test_backup_creates_merged_file_from_partial_progress_after_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-16
    posts = [Post(meta=_cli_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in range(1, 11)]
    crawler = _ScriptedCrawler(tmp_path, posts, stop_after=4)
    failures = FailureStore.load(tmp_path)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    merged = (tmp_path / MERGED_FILENAME).read_text(encoding="utf-8")
    for i in range(1, 5):
        assert f"본문{i}" in merged, f"중단 전에 받은 {i}번째 글은 합본에 있어야 한다"
    for i in range(5, 11):
        assert f"본문{i}" not in merged, f"중단 후 못 받은 {i}번째 글이 합본에 들어가면 안 된다"


def test_backup_creates_merged_file_from_successful_posts_when_some_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-17
    posts = [Post(meta=_cli_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in range(1, 6)]
    crawler = _ScriptedCrawler(tmp_path, posts, fail_log_nos=frozenset({2, 4}))
    failures = FailureStore.load(tmp_path)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    merged = (tmp_path / MERGED_FILENAME).read_text(encoding="utf-8")
    for i in (1, 3, 5):
        assert f"본문{i}" in merged, f"성공한 {i}번째 글은 합본에 있어야 한다"
    for i in (2, 4):
        assert f"본문{i}" not in merged, f"실패한 {i}번째 글이 합본에 들어가면 안 된다"


class _AllSkippedCrawler:
    """이번 실행에서 새로 쓴 글이 하나도 없는(전부 ``SKIPPED_EXISTING``) 상황을 흉내낸다.

    글 자체는 ``_invoke_backup`` 호출 전에 ``write_post``로 폴더에 미리 심어 둔다 —
    이번 실행은 그것들을 다시 만나 건너뛸 뿐, 아무 파일도 새로 쓰지 않는다.
    """

    def __init__(self, posts: list[Post]) -> None:
        self._posts = posts

    def build_plan(self, *, since: object = None, until: object = None) -> CrawlPlan:
        return CrawlPlan(targets=[p.meta for p in self._posts], skipped_anniversary=0)

    def run(self, plan: CrawlPlan) -> Iterator[PostResult]:
        for seq, meta in enumerate(plan.targets, start=1):
            yield PostResult(seq, plan.total, meta, Outcome.SKIPPED_EXISTING)


def test_backup_updates_merged_file_when_this_run_writes_nothing_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-7 / Test-8 (D-2) 배선 레벨 — 두 번째 증분 실행이 전부
    # SKIPPED_EXISTING이어도, 폴더에 이미 저장된 글로 합본이 생성·갱신돼야 한다.
    # ``write_merged(out_dir) if counts.get(Outcome.WRITTEN, 0) else None`` 같은
    # 구현은 이 케이스에서 합본을 만들지 않아 실패한다.
    posts = [Post(meta=_cli_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in (1, 2, 3)]
    for seq, post in enumerate(posts, start=1):
        write_post(tmp_path, seq, post)  # 이미 저장돼 있던 글을 미리 심어 둔다.
    crawler = _AllSkippedCrawler(posts)
    failures = FailureStore.load(tmp_path)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    merged = tmp_path / MERGED_FILENAME
    assert merged.exists(), "새로 쓴 글이 0건이어도 폴더에 저장된 글로 합본이 만들어져야 한다"
    content = merged.read_text(encoding="utf-8")
    for i in (1, 2, 3):
        assert f"본문{i}" in content


def test_backup_summary_mentions_the_merged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-20 (CLI)
    posts = [Post(meta=_cli_meta(1, "글 하나"), url="u1", body="본문1")]
    crawler = _ScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    compact = "".join(result.output.split())
    assert MERGED_FILENAME in compact, "완료 요약에서 합본 파일의 위치를 확인할 수 있어야 한다"


class _EmptyCrawler:
    """이번 실행에서 저장된 글이 하나도 없는 상황(대상도 없고 폴더도 빈)을 흉내낸다."""

    def build_plan(self, *, since: object = None, until: object = None) -> CrawlPlan:
        return CrawlPlan(targets=[], skipped_anniversary=0)

    def run(self, plan: CrawlPlan) -> Iterator[PostResult]:
        return iter(())


def test_backup_summary_omits_the_merged_file_when_nothing_was_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-20 (CLI, 부정 케이스) — D-9: 저장된 글이 0건이면 합본을 만들지
    # 않는다. 파일명 상수의 부분 문자열만 확인하는 구현은 합본 생성 여부와 무관하게
    # 안내를 찍어 이 케이스를 놓친다.
    crawler = _EmptyCrawler()
    failures = FailureStore.load(tmp_path)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    assert not (tmp_path / MERGED_FILENAME).exists()
    compact = "".join(result.output.split())
    assert MERGED_FILENAME not in compact, "합본이 없는데 합본 안내를 찍으면 안 된다"


def test_backup_summary_survives_when_merge_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-21 — D-11(R3 리뷰 H-1). write_merged는 쓰기 실패 시 예외를
    # 전파하도록 설계됐지만(Test-13), _backup()이 그 예외를 받지 않으면 글은 이미
    # 전부 저장됐는데도 트레이스백만 남고 결과 요약·저장 위치 안내가 통째로
    # 사라진다. 합본은 파생물이므로 그 실패가 크롤링 자체의 성공 보고를 막아서는
    # 안 된다.
    posts = [Post(meta=_cli_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in (1, 2)]
    crawler = _ScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)

    def _boom(out_dir: Path) -> Path | None:
        raise OSError("디스크 가득 참")

    monkeypatch.setattr(cli_mod, "write_merged", _boom)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    assert result.exception is None, "합본 생성 실패가 트레이스백으로 죽으면 안 된다"
    compact = "".join(result.output.split())
    # 백업 결과표와 저장 위치가 정상 출력됐는지 — 합본 실패가 요약 출력을 막지
    # 않았음을 확인한다.
    assert "백업결과" in compact, "합본 실패와 무관하게 결과표가 출력돼야 한다"
    assert f"저장위치:{tmp_path.resolve()}" in compact, "저장 위치 안내가 나와야 한다"
    # 합본 생성 실패가 경고로 안내되는지 — 기존 패턴(f"...실패: {exc}")처럼 주입한
    # OSError의 메시지가 그대로 노출돼야 무엇이 실패했는지 알 수 있다.
    assert "디스크가득참" in compact, "합본 생성 실패 사유가 안내에 나와야 한다"
    # 이미 저장된 개별 글 파일은 그대로 남아 있다(데이터 손실 없음).
    assert list(tmp_path.glob("0001_*.txt")), "합본이 실패해도 개별 글 파일은 남아 있어야 한다"
    assert list(tmp_path.glob("0002_*.txt")), "합본이 실패해도 개별 글 파일은 남아 있어야 한다"


# -- 합본 안내 문구의 rich 마크업 회귀 ------------------------------------------
# R3 적대적 리뷰 HIGH: cli.py:502(합본 경로 안내)·cli.py:385(합본 실패 사유 안내)가
# f-string으로 값을 마크업에 두르면, rich가 값 안의 대괄호를 태그로 오인해 조용히
# 지운다(예외 없음) — cli.py:174-177의 markup=False 우회가 필요했던 이유와 같은
# 버그 클래스다. 새 인수 기준이 아니라 Test-20/Test-21의 단언을 강화하는 회귀다.


def test_backup_merged_path_survives_rich_markup_in_bracketed_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-20 (CLI, 마크업 회귀) — 출력 폴더 경로 자체에 대괄호가 있으면
    # (예: "te[st]") 합본이 성공할 때마다 "전체 합본: [bold]{경로}[/bold]" 안내에서
    # 그 부분이 지워진 경로가 노출된다.
    out_dir = tmp_path / "te[st]"
    out_dir.mkdir()
    posts = [Post(meta=_cli_meta(1, "글 하나"), url="u1", body="본문1")]
    crawler = _ScriptedCrawler(out_dir, posts)
    failures = FailureStore.load(out_dir)

    result = _invoke_backup(out_dir, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    compact = "".join(result.output.split())
    expected_path = str((out_dir / MERGED_FILENAME).resolve())
    assert expected_path in compact, "합본 경로의 대괄호가 마크업에 지워지면 안 된다"


def test_backup_merge_failure_reason_survives_rich_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-21 (마크업 회귀) — write_merged가 던진 예외 메시지에 대괄호가
    # 있으면(예: PermissionError의 파일명) "전체 합본 생성 실패: [yellow]...[/yellow]
    # {exc}" 안내에서 그 부분이 지워진 메시지가 노출된다. 기존 Test-21의 보장
    # (D-11: 결과표·저장 위치는 여전히 출력되고 exit_code는 0)도 함께 지켜지는지
    # 확인한다.
    posts = [Post(meta=_cli_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}") for i in (1, 2)]
    crawler = _ScriptedCrawler(tmp_path, posts)
    failures = FailureStore.load(tmp_path)
    bracketed_message = "쓰기 실패: /tmp/te[st]/out"

    def _boom(out_dir: Path) -> Path | None:
        raise OSError(bracketed_message)

    monkeypatch.setattr(cli_mod, "write_merged", _boom)

    result = _invoke_backup(tmp_path, monkeypatch, crawler, failures)

    assert result.exit_code == 0, result.output
    assert result.exception is None, "합본 생성 실패가 트레이스백으로 죽으면 안 된다"
    compact = "".join(result.output.split())
    assert "te[st]" in compact, "합본 실패 사유의 대괄호가 마크업에 지워지면 안 된다"
    # 기존 Test-21의 보장이 마크업 우회 후에도 유지되는지 함께 확인한다.
    assert "백업결과" in compact, "합본 실패와 무관하게 결과표가 출력돼야 한다"
    assert f"저장위치:{tmp_path.resolve()}" in compact, "저장 위치 안내가 나와야 한다"
