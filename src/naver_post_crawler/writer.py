"""추출한 글을 txt 파일로 저장한다.

글 1개 → 파일 1개. 파일명은 ``0001_<날짜>_<제목>_<logNo>.txt`` 형식이다.
점두 번호로 과거→최근 순서를 보존하고, 끝의 logNo로 글을 고유하게 식별해
위치가 아닌 글 ID 기준으로 재개(증분 저장)할 수 있게 한다.
"""

from __future__ import annotations

import re
from pathlib import Path

from .models import Post, PostMeta

# 파일명에 쓸 수 없는 문자(윈도/리눅스 공통)와 제어 문자.
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")
# 파일명 끝의 ``_<logNo>.txt``에서 logNo를 뽑는 패턴.
_LOG_NO_RE = re.compile(r"_(\d+)\.txt$")
# 파일명 선두의 순번 접두사(``0001_...``)를 뽑는 패턴. 위 _LOG_NO_RE(말미 logNo)와는
# 다른 패턴이다 — 이 규칙 하나로 합본 자신(``_전체.txt``)과 순번 없는 파일
# (``cookies.txt``)을 동시에 걸러낸다.
_SEQ_PREFIX_RE = re.compile(r"^(\d+)_")

# 전체 합본 txt의 고정 파일명. 옵션으로 노출하지 않는다(사용자가 바꾸면 "합본 자신을
# 입력에서 제외" 판정이 사용자 입력에 의존하게 된다).
MERGED_FILENAME = "_전체.txt"
# 합본 구분선의 총 길이. 기존 render_document의 '='×60 헤더선과 폭을 맞춘다.
_SEPARATOR_WIDTH = 60

# 대부분의 파일시스템은 파일명을 255바이트로 제한한다. 한글은 UTF-8에서
# 글자당 3바이트라 글자 수로 자르면 한계를 넘을 수 있으므로 바이트로 자른다.
# 번호·날짜 접두사와 logNo·확장자 몫을 빼고 제목에 허용할 바이트 예산.
_MAX_TITLE_BYTES = 200


def sanitize_title(title: str) -> str:
    """제목을 파일명에 안전한 형태로 정제한다."""
    cleaned = _ILLEGAL_CHARS.sub(" ", title)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip()
    # 끝의 마침표·공백은 윈도에서 문제가 되므로 제거한다.
    cleaned = cleaned.rstrip(". ")
    cleaned = _truncate_bytes(cleaned, _MAX_TITLE_BYTES)
    return cleaned or "무제"


def _truncate_bytes(text: str, max_bytes: int) -> str:
    """UTF-8 바이트 길이가 ``max_bytes`` 이하가 되도록, 글자 경계에서 자른다."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    # 잘린 바이트열의 불완전한 마지막 글자는 버린다.
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def target_path(out_dir: Path, seq: int, meta: PostMeta) -> Path:
    """글 한 건이 저장될 경로를 만든다."""
    name = f"{seq:04d}_{meta.date_str}_{sanitize_title(meta.title)}_{meta.log_no}.txt"
    return out_dir / name


def find_by_log_no(out_dir: Path, log_no: int) -> Path | None:
    """해당 logNo로 이미 저장된 파일이 있으면 반환한다(재개용).

    파일명 끝에 logNo가 있으므로 순번·제목이 바뀌어도 글을 식별할 수 있다.
    """
    matches = sorted(out_dir.glob(f"*_{log_no}.txt"))
    return matches[0] if matches else None


def saved_log_nos(out_dir: Path) -> set[int]:
    """이미 저장된 파일들의 logNo 집합(분류·증분 판정을 한 번에 처리)."""
    result: set[int] = set()
    if not out_dir.exists():
        return result
    for path in out_dir.glob("*.txt"):
        match = _LOG_NO_RE.search(path.name)
        if match:
            result.add(int(match.group(1)))
    return result


def render_document(post: Post) -> str:
    """파일에 기록할 전체 문서 문자열을 만든다."""
    header = f"제목: {post.meta.title}\n날짜: {post.meta.date_str}\n주소: {post.url}\n"
    separator = "=" * 60
    return f"{header}{separator}\n\n{post.body}\n"


def write_post(out_dir: Path, seq: int, post: Post) -> Path:
    """글 한 건을 파일로 저장하고 경로를 반환한다.

    같은 순번의 옛 파일(제목 변경 전 또는 옛 파일명 형식)이 남아 중복되지
    않도록, 대상과 다른 ``{seq}_*`` 파일은 지운 뒤 기록한다. 쓰기 도중 중단돼도
    잘린 파일이 남지 않도록 임시 파일에 쓴 뒤 원자적으로 교체한다.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    path = target_path(out_dir, seq, post.meta)
    for stale in out_dir.glob(f"{seq:04d}_*.txt"):
        if stale != path:
            stale.unlink()
    tmp = path.with_name(f"{path.name}.part")
    tmp.write_text(render_document(post), encoding="utf-8")
    tmp.replace(path)  # 원자적 교체: 완성된 파일만 노출된다.
    return path


def _merge_separator(seq: int) -> str:
    """글 사이에 넣는 순번 구분선을 만든다.

    ``" [seq] "`` 라벨을 가운데 두고 좌우를 '─'로 채워 총 길이를 60자로 맞춘다.
    순번이 5자리를 넘어 라벨이 길어져도(``[10000]``) 좌우 채움을 그때그때
    다시 계산하므로 총 길이는 그대로 60자로 유지된다.
    """
    label = f" [{seq:04d}] "
    fill = _SEPARATOR_WIDTH - len(label)
    left = fill // 2
    right = fill - left
    return "─" * left + label + "─" * right


def write_merged(out_dir: Path) -> Path | None:
    """출력 폴더에 저장된 모든 글을 순번 오름차순으로 하나의 txt로 합친다.

    이번 실행에서 받은 글이 아니라 폴더에 현재 저장돼 있는 모든 글이 대상이다
    (증분 실행이라도 매번 폴더 전체를 다시 스캔한다). 선두에 순번 접두사가 있는
    txt만 대상으로 삼는 규칙 하나가 합본 자신과 순번 없는 파일을 함께 걸러낸다.
    대상 글이 하나도 없으면 아무 것도 만들지 않고 ``None``을 반환한다. 재실행
    시 이어붙이지 않고 덮어쓴다.
    """
    if not out_dir.exists():
        return None

    targets: list[tuple[int, Path]] = []
    for path in out_dir.glob("*.txt"):
        match = _SEQ_PREFIX_RE.match(path.name)
        if match:
            targets.append((int(match.group(1)), path))
    if not targets:
        return None
    targets.sort(key=lambda item: item[0])

    merged_path = out_dir / MERGED_FILENAME
    tmp = merged_path.with_name(f"{merged_path.name}.part")
    with tmp.open("w", encoding="utf-8") as dst:
        for i, (seq, path) in enumerate(targets):
            if i > 0:
                dst.write("\n" + _merge_separator(seq) + "\n\n")
            with path.open("r", encoding="utf-8") as src:
                for line in src:
                    dst.write(line)
    tmp.replace(merged_path)  # 원자적 교체: 완성된 파일만 노출된다.
    return merged_path
