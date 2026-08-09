"""파일명 정제·경로·문서 렌더링·재개 탐지·전체 합본 txt 테스트."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from naver_post_crawler.models import Post, PostMeta
from naver_post_crawler.writer import (
    MERGED_FILENAME,
    find_by_log_no,
    render_document,
    sanitize_title,
    saved_log_nos,
    target_path,
    write_merged,
    write_post,
)

# 2023-08-21 09:00 KST = 1692576000000 ms
_META = PostMeta(log_no=123, title="제목/테스트", add_date_ms=1692576000000, is_anniversary=False)


def _meta(log_no: int, title: str, *, is_anniversary: bool = False) -> PostMeta:
    """``_META``에서 logNo·제목만 바꾼 메타(날짜는 공용 기준일을 그대로 쓴다)."""
    return PostMeta(
        log_no=log_no, title=title, add_date_ms=_META.add_date_ms, is_anniversary=is_anniversary
    )


def test_sanitize_replaces_illegal_chars() -> None:
    assert "/" not in sanitize_title('a/b:c*d?e"f')


def test_sanitize_collapses_whitespace_and_strips_dot() -> None:
    assert sanitize_title("  여러   공백  .") == "여러 공백"


def test_sanitize_truncates_long_title_by_bytes() -> None:
    result = sanitize_title("가" * 200)
    # 바이트 예산(200) 이하이며, 글자 경계가 깨지지 않아야 한다.
    assert len(result.encode("utf-8")) <= 200
    assert "가" * len(result) == result


def test_sanitize_empty_falls_back() -> None:
    assert sanitize_title("///") == "무제"


def test_target_path_format() -> None:
    path = target_path(Path("/out"), 7, _META)
    assert path.name == "0007_2023-08-21_제목 테스트_123.txt"


def test_render_document_has_header_and_body() -> None:
    post = Post(meta=_META, url="https://m.blog.naver.com/x/123", body="본문 내용")
    doc = render_document(post)
    assert doc.startswith("제목: 제목/테스트\n")
    assert "날짜: 2023-08-21" in doc
    assert "본문 내용" in doc


def test_write_and_find_by_log_no_roundtrip(tmp_path: Path) -> None:
    post = Post(meta=_META, url="https://m.blog.naver.com/x/123", body="본문")
    written = write_post(tmp_path, 3, post)
    assert written.exists()
    # logNo로 순번·제목과 무관하게 찾을 수 있어야 한다.
    assert find_by_log_no(tmp_path, 123) == written
    assert find_by_log_no(tmp_path, 999) is None


def test_write_leaves_no_temp_file(tmp_path: Path) -> None:
    post = Post(meta=_META, url="https://m.blog.naver.com/x/123", body="본문")
    write_post(tmp_path, 3, post)
    # 원자적 교체 후 임시(.part) 파일이 남지 않아야 한다.
    assert list(tmp_path.glob("*.part")) == []
    assert "본문" in (tmp_path / "0003_2023-08-21_제목 테스트_123.txt").read_text(encoding="utf-8")


def test_find_by_log_no_ignores_seq_and_title(tmp_path: Path) -> None:
    # 같은 글이 다른 순번·제목으로 저장돼 있어도 logNo로 찾는다.
    saved = tmp_path / "0500_2023-08-21_옛 제목_123.txt"
    saved.write_text("내용", encoding="utf-8")
    assert find_by_log_no(tmp_path, 123) == saved


def test_write_removes_stale_same_seq_file(tmp_path: Path) -> None:
    # 같은 순번의 옛 파일(제목이 바뀌기 전)을 미리 만들어 둔다.
    stale = tmp_path / "0003_2023-08-21_옛 제목_123.txt"
    stale.write_text("옛 내용", encoding="utf-8")

    post = Post(meta=_META, url="https://m.blog.naver.com/x/123", body="본문")
    written = write_post(tmp_path, 3, post)

    assert written.exists()
    assert not stale.exists()
    # 순번 3에 대한 파일은 하나만 남아야 한다.
    assert len(list(tmp_path.glob("0003_*.txt"))) == 1


# -- 전체 합본 txt(merged) ---------------------------------------------------
# docs/handoff-merged-txt.md §4 인수 기준. covers 태그는 그 문서의 Test-N.


def test_merge_orders_posts_by_ascending_sequence(tmp_path: Path) -> None:
    # covers: Test-1
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="본문1"))
    write_post(tmp_path, 3, Post(meta=_meta(3, "글 셋"), url="u3", body="본문3"))
    write_post(tmp_path, 2, Post(meta=_meta(2, "글 둘"), url="u2", body="본문2"))

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    assert merged.index("본문1") < merged.index("본문2") < merged.index("본문3")


def test_merge_preserves_each_post_content_byte_for_byte(tmp_path: Path) -> None:
    # covers: Test-2
    write_post(
        tmp_path,
        1,
        Post(meta=_meta(1, "글 A"), url="https://blog.naver.com/x/1", body="첫 글 본문"),
    )
    write_post(
        tmp_path,
        2,
        Post(meta=_meta(2, "글 B"), url="https://blog.naver.com/x/2", body="두 번째 본문"),
    )
    original_a = (tmp_path / "0001_2023-08-21_글 A_1.txt").read_text(encoding="utf-8")
    original_b = (tmp_path / "0002_2023-08-21_글 B_2.txt").read_text(encoding="utf-8")

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    # 원본 파일 내용이 한 글자도 다르지 않게, 정확한 경계로 한 번씩만 들어있어야 한다.
    assert merged.startswith(original_a)
    assert merged.count(original_a) == 1
    assert merged.count(original_b) == 1


def test_merge_inserts_separator_before_every_post_but_the_first(tmp_path: Path) -> None:
    # covers: Test-3
    # 글 2건만으로는 "간격마다 구분선을 새로 넣는지" vs "구분선 하나를 모든 간격에
    # 재사용하는지"를 구분할 수 없다. 3건 이상으로 두 간격 모두를 검증한다.
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="본문1"))
    write_post(tmp_path, 2, Post(meta=_meta(2, "글 둘"), url="u2", body="본문2"))
    write_post(tmp_path, 3, Post(meta=_meta(3, "글 셋"), url="u3", body="본문3"))
    content1 = (tmp_path / "0001_2023-08-21_글 하나_1.txt").read_text(encoding="utf-8")
    content2 = (tmp_path / "0002_2023-08-21_글 둘_2.txt").read_text(encoding="utf-8")
    content3 = (tmp_path / "0003_2023-08-21_글 셋_3.txt").read_text(encoding="utf-8")

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    assert not merged.startswith("─"), "첫 글 앞에는 구분선이 없어야 한다"

    separator_re = re.compile(r"^─+ \[(\d+)\] ─+$")
    separators = [line for line in merged.splitlines() if separator_re.match(line)]
    assert len(separators) == 2, "글이 3건이면 구분선은 정확히 2개(간격마다 하나)여야 한다"
    for line in separators:
        assert len(line) == 60, "구분선 총 길이는 60자여야 한다"
    labels = [separator_re.match(line).group(1) for line in separators]  # type: ignore[union-attr]
    assert labels == ["0002", "0003"], (
        "각 구분선 라벨은 뒤따르는 글의 순번과 순서대로 각각 일치해야 한다"
    )

    # §2가 확정한 결합부(``"\n" + 구분선 + "\n\n"``)를 그대로 이어붙인 결과와 정확히
    # 같아야 한다 — 앞 개행 누락, 뒤 빈 줄 누락, 구분선 재사용 같은 이탈을 잡아낸다.
    expected = (
        content1
        + "\n"
        + separators[0]
        + "\n\n"
        + content2
        + "\n"
        + separators[1]
        + "\n\n"
        + content3
    )
    assert merged == expected


def test_merge_separator_label_matches_following_files_sequence(tmp_path: Path) -> None:
    # covers: Test-4
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="본문1"))
    write_post(tmp_path, 7, Post(meta=_meta(7, "글 일곱"), url="u7", body="본문7"))

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    assert "[0007]" in merged
    # 구분선 뒤에 그 글(0007)의 본문이 바로 이어져야 한다.
    assert merged.index("[0007]") < merged.index("본문7")


def test_merge_sorts_numerically_beyond_four_digits(tmp_path: Path) -> None:
    # covers: Test-5
    write_post(tmp_path, 10000, Post(meta=_meta(10000, "글 일만"), url="u10000", body="본문일만"))
    write_post(
        tmp_path, 9999, Post(meta=_meta(9999, "글 구구구구"), url="u9999", body="본문구구구구")
    )

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    # 숫자 크기순이면 9999가 10000보다 앞선다. 사전순이면 "10000" < "9999"라 반대가 된다.
    assert merged.index("본문구구구구") < merged.index("본문일만")

    # D-6: 순번이 5자리가 되어 라벨(``[10000]``)이 길어져도 구분선 총 길이는 60자를
    # 유지해야 한다. 고정 폭 패딩(4자리 기준)이면 61자가 되는 회귀가 있었다.
    separator_line = next(line for line in merged.splitlines() if "[10000]" in line)
    assert len(separator_line) == 60, "5자리 순번에서도 구분선 총 길이는 60자를 유지해야 한다"


def test_merge_writes_utf8_with_emoji_and_hangul(tmp_path: Path) -> None:
    # covers: Test-6
    body = "한글 본문 😀🎉 테스트"
    write_post(tmp_path, 1, Post(meta=_meta(1, "이모지 😀 제목"), url="u1", body=body))

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    # 로케일에 의존하지 않는 단언: macOS/Linux는 로케일 기본 인코딩이 대개 UTF-8이라
    # ``encoding=``을 아예 생략한 구현도 텍스트 비교로는 통과해 버린다. 실제 UTF-8
    # 바이트 시퀀스가 파일에 그대로 있는지 확인하면, cp949 등 다른 인코딩으로 쓰인
    # 파일은 반드시 실패한다(이 프로젝트는 Windows 설치본도 배포한다).
    raw = merged_path.read_bytes()
    assert body.encode("utf-8") in raw
    assert "😀".encode() in raw

    merged = merged_path.read_text(encoding="utf-8")
    assert body in merged
    assert "😀" in merged


def test_merge_includes_pre_existing_files_not_just_new_ones(tmp_path: Path) -> None:
    # covers: Test-7
    # 이미 저장된 글(기존 실행분)을 흉내낸다.
    for i in range(1, 11):
        write_post(
            tmp_path, i, Post(meta=_meta(i, f"기존 글 {i}"), url=f"u{i}", body=f"기존본문{i}")
        )
    # 이번 실행에서 새로 받은 글.
    for i in range(11, 14):
        write_post(tmp_path, i, Post(meta=_meta(i, f"새 글 {i}"), url=f"u{i}", body=f"새본문{i}"))

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    for i in range(1, 11):
        assert f"기존본문{i}" in merged, f"기존 글 {i}이 합본에 없다"
    for i in range(11, 14):
        assert f"새본문{i}" in merged, f"새 글 {i}이 합본에 없다"


def test_merge_ignores_any_notion_of_this_runs_targets(tmp_path: Path) -> None:
    # covers: Test-8
    # write_merged은 이번 실행의 크롤링 대상(CrawlPlan.targets)을 인자로 받지 않는다 —
    # --limit/--since/--until로 대상이 줄었다고 가정해도, 출력 폴더에 흩어진 순번의
    # 파일이 전부 스캔 대상이 된다.
    for i in (1, 2, 5, 8, 13):
        write_post(tmp_path, i, Post(meta=_meta(i, f"글 {i}"), url=f"u{i}", body=f"본문{i}"))

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    for i in (1, 2, 5, 8, 13):
        assert f"본문{i}" in merged


def test_merge_excludes_the_merged_file_itself_from_its_own_input(tmp_path: Path) -> None:
    # covers: Test-9
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="유일한본문"))
    first = write_merged(tmp_path)
    assert first is not None

    second = write_merged(tmp_path)

    assert second is not None
    merged = second.read_text(encoding="utf-8")
    assert merged.count("유일한본문") == 1, "합본을 다시 만들 때 자기 자신이 입력에 섞이면 안 된다"


def test_merge_excludes_txt_files_without_a_sequence_prefix(tmp_path: Path) -> None:
    # covers: Test-10
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="본문1"))
    (tmp_path / "cookies.txt").write_text("NID_SES=이건포함되면안된다", encoding="utf-8")

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    assert "본문1" in merged
    assert "이건포함되면안된다" not in merged


def test_merge_path_is_output_dir_slash_merged_filename(tmp_path: Path) -> None:
    # covers: Test-11
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="본문1"))

    merged_path = write_merged(tmp_path)

    assert MERGED_FILENAME == "_전체.txt"
    assert merged_path == tmp_path / MERGED_FILENAME
    # 기존 순번 파일 스캔 로직(saved_log_nos)에 걸리지 않는다 — 합본이 글로 오인되면 안 된다.
    assert saved_log_nos(tmp_path) == {1}


def test_merge_overwrites_rather_than_appends(tmp_path: Path) -> None:
    # covers: Test-12
    # 이어붙이는 구현이면 걸러지지 않을, 이전 실행의 낡은 합본 흔적을 미리 심어 둔다.
    stale_merged = tmp_path / MERGED_FILENAME
    stale_merged.write_text("이전 실행의 낡은 합본 내용", encoding="utf-8")
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="현재본문"))

    merged_path = write_merged(tmp_path)

    assert merged_path is not None
    merged = merged_path.read_text(encoding="utf-8")
    assert "현재본문" in merged
    assert "이전 실행의 낡은 합본 내용" not in merged, "덮어쓰지 않고 이어붙이면 낡은 내용이 남는다"


def test_merge_leaves_no_partial_file_when_the_write_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # covers: Test-13
    write_post(tmp_path, 1, Post(meta=_meta(1, "글 하나"), url="u1", body="온전한이전합본"))
    first = write_merged(tmp_path)
    assert first is not None
    previous_content = first.read_text(encoding="utf-8")

    # 두 번째 합본 생성을 유도하되, 원자적 교체(Path.replace, write_post와 같은 패턴) 단계에서
    # 예외를 주입해 쓰기가 끊긴 상황을 흉내낸다.
    write_post(tmp_path, 2, Post(meta=_meta(2, "글 둘"), url="u2", body="중단된새내용"))

    def _boom(self: Path, target: object) -> None:
        raise OSError("디스크 가득 참")

    monkeypatch.setattr(Path, "replace", _boom)

    with pytest.raises(OSError):
        write_merged(tmp_path)

    # 직전의 온전한 합본이 그대로 있고, 잘린/중단된 내용이 그 경로에 노출되지 않는다.
    assert first.read_text(encoding="utf-8") == previous_content
    assert "중단된새내용" not in first.read_text(encoding="utf-8")


def test_merge_returns_none_and_creates_nothing_when_no_posts_are_saved(tmp_path: Path) -> None:
    # covers: Test-14
    # 출력 폴더 자체가 없는 경우.
    missing = tmp_path / "nonexistent"
    assert write_merged(missing) is None
    assert not missing.exists(), (
        "대상이 없다고 판정하려고 스캔 전에 폴더를 미리 만들면 안 된다"
        "(오타 경로를 준 사용자 디스크에 빈 폴더가 조용히 생긴다)"
    )

    # 폴더는 있지만 순번 접두사가 있는 글 파일이 하나도 없는 경우.
    (tmp_path / "cookies.txt").write_text("무관한 파일", encoding="utf-8")
    assert write_merged(tmp_path) is None
    assert not (tmp_path / MERGED_FILENAME).exists()
