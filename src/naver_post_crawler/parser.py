"""PostView HTML의 ``se-main-container``를 텍스트로 렌더링한다.

요소 개수 같은 휴리스틱 대신 스마트에디터 모듈(se-component)의 종류로
콘텐츠를 판별·렌더링한다. 텍스트 외 요소(이미지·링크카드·인용구)는
플레이스홀더로 표기해 본문의 순서와 맥락을 보존한다.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from selectolax.parser import HTMLParser, Node

from .enums import (
    AD_PORTAL_ID,
    CONTENT_MODULE_CLASSES,
    LEGACY_CONTAINER_SELECTOR,
    LEGACY_CONTENT_MODULE_CLASSES,
    MAIN_CONTAINER_SELECTOR,
    SE2_CONTAINER_SELECTOR,
    SMART_EDITOR_MARKER_SELECTOR,
    LegacyModuleClass,
    ModuleClass,
)
from .errors import ParseError

# 네이버가 빈 줄·공백에 쓰는 제로 폭 공백과 줄 끝 정리용 정규식.
_ZERO_WIDTH = re.compile(r"[​﻿]")
_TRAILING_WS = re.compile(r"[ \t]+\n")
_MANY_BLANK_LINES = re.compile(r"\n{3,}")
# 구버전 본문은 <br>로 줄을 나누므로 텍스트 추출 전에 줄바꿈으로 치환한다.
_BR_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
# 구버전 se_component 마커 클래스(언더스코어식).
_LEGACY_COMPONENT_CLASS = "se_component"

# 평문 폴백에서 블록 요소의 끝을 줄바꿈으로, <img>를 이미지 플레이스홀더로 바꾼다.
_BLOCK_END_TAG = re.compile(r"</(?:p|div|li|h[1-6]|tr|blockquote|section)>", re.IGNORECASE)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
# <img> 태그에서 이미지 URL을 뽑을 속성(우선순위 순). 앞에 (?<![\w-])로 속성 경계를
# 강제해, "src"가 "data-lazy-src"의 부분 문자열로 잘못 매칭되지 않게 한다.
_IMG_SRC_RES = tuple(
    re.compile(rf'(?<![\w-]){attr}\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
    for attr in ("data-lazy-src", "src")
)
# 평문 폴백에서 본문이 아닌 코드성 태그(내용까지 통째로 버린다).
_NON_CONTENT_TAGS = ["script", "style", "noscript"]
# 플레이스홀더·인라인 링크로 인정하는 웹 URL 접두사(about:·javascript:·data: 등 제외).
_WEB_URL_PREFIXES = ("http://", "https://", "//")


@dataclass(frozen=True, slots=True)
class ParsedBody:
    """렌더링된 본문과 콘텐츠 보유 여부."""

    text: str
    has_content: bool


def parse_post_body(html: str) -> ParsedBody:
    """PostView HTML에서 본문 텍스트를 추출한다.

    스마트에디터 ONE(``se-main-container``)을 먼저 시도하고, 없으면 구버전
    SE 3.0(``se3_view``), 그다음 SE 2.0(``#viewTypeSelector``) 포맷으로 폴백한다.
    셋 다 없을 때만 실패로 본다. SE 2.0 본문은 모듈 마커가 없는 평범한 HTML이라
    카페 단순 에디터와 같은 :func:`_parse_plain`으로 렌더링한다.

    Args:
        html: PostView 페이지 전체 HTML.

    Returns:
        렌더링된 본문 텍스트와, 실제 사용자 콘텐츠가 하나라도 있는지 여부.

    Raises:
        ParseError: 본문 컨테이너(se-main-container/se3_view/#viewTypeSelector)를
            모두 찾지 못한 경우.
    """
    tree = HTMLParser(html)
    container = tree.css_first(MAIN_CONTAINER_SELECTOR)
    if container is not None:
        return _parse_se_one(container)

    legacy = tree.css_first(LEGACY_CONTAINER_SELECTOR)
    if legacy is not None:
        return _parse_legacy(legacy)

    # SE-ONE 페이지도 같은 id 아래 se-viewer 헤더를 두므로, 스마트에디터 마커가
    # 있으면 main만 빠진 간헐 오류 응답이다. SE2로 오인하지 않고 ParseError로 올린다.
    se2 = tree.css_first(SE2_CONTAINER_SELECTOR)
    if se2 is not None and se2.css_first(SMART_EDITOR_MARKER_SELECTOR) is None:
        return _parse_plain(se2.html or "")

    raise ParseError(
        "본문 컨테이너(se-main-container/se3_view/#viewTypeSelector)를 찾을 수 없습니다."
    )


def parse_cafe_body(content_html: str) -> ParsedBody:
    """카페 글 API의 ``contentHtml``에서 본문 텍스트를 추출한다.

    카페 본문도 대부분 블로그와 같은 스마트에디터(SE)로 작성되므로, 블로그와
    동일하게 스마트에디터 ONE(``se-main-container``)·구버전 SE 3.0(``se3_view``)
    경로를 먼저 재사용한다. 둘 다 아닌 단순 에디터(SE 2.0/일반 HTML) 본문은
    :func:`_parse_plain`으로 텍스트와 이미지만 보존해 폴백한다.

    블로그의 :func:`parse_post_body`와 달리 컨테이너가 없어도 ``ParseError``를
    던지지 않는다. 응답 구조 자체가 잘못돼 ``contentHtml``이 비어 있는 경우의
    재시도는 상위(카페 클라이언트의 본문 조회)에서 담당한다.

    Args:
        content_html: 카페 글 API 응답의 ``result.article.contentHtml`` 조각.

    Returns:
        렌더링된 본문 텍스트와, 실제 콘텐츠가 하나라도 있는지 여부.
    """
    tree = HTMLParser(content_html)
    container = tree.css_first(MAIN_CONTAINER_SELECTOR)
    if container is not None:
        return _parse_se_one(container)

    legacy = tree.css_first(LEGACY_CONTAINER_SELECTOR)
    if legacy is not None:
        return _parse_legacy(legacy)

    return _parse_plain(content_html)


def _parse_plain(content_html: str) -> ParsedBody:
    """스마트에디터가 아닌 단순 HTML 본문에서 텍스트·이미지·동영상을 보존해 렌더링한다.

    script/style은 내용째 버리고, 동영상 임베드는 동영상 플레이스홀더로, 인라인
    링크는 ``텍스트(URL)``로 바꾼다. 그다음 블록 요소의 끝(``</p>``·``</div>`` 등)과
    ``<br>``을 줄바꿈으로, ``<img>``는 이미지 플레이스홀더로 바꾼 뒤 나머지 태그를
    걷어내 텍스트만 남긴다. 순서와 맥락을 최대한 보존하는 폴백이다.
    """
    tree = HTMLParser(content_html)
    tree.strip_tags(_NON_CONTENT_TAGS)
    _replace_media(tree)
    _inline_links(tree)
    marked = _BR_TAG.sub("\n", tree.html or "")
    marked = _BLOCK_END_TAG.sub("\n", marked)
    marked = _IMG_TAG.sub(_plain_image_placeholder, marked)
    text = _finalize(_clean(HTMLParser(marked).text()))
    return ParsedBody(text=text, has_content=bool(text))


def _replace_media(root: HTMLParser) -> None:
    """동영상 임베드를 SE-ONE의 se-video와 같은 ``[동영상: URL]`` 텍스트로 바꾼다.

    ``<video>``·``<object>``는 하위 ``<source>``·``<embed>``까지 한 덩어리로 바꿔
    같은 동영상이 두 번 표기되지 않게 한다. 웹 URL이 아니면(``about:blank`` 등)
    표기 없이 지운다. ``<audio>``는 동영상이 아니므로 건드리지 않는다.
    """
    for video in root.css("video"):
        source = video.css_first("source")
        alt = source.attributes.get("src") if source is not None else None
        _replace_with_video(video, video.attributes.get("src") or alt)
    for obj in root.css("object"):
        embed = obj.css_first("embed")
        alt = embed.attributes.get("src") if embed is not None else None
        _replace_with_video(obj, obj.attributes.get("data") or alt)
    for frame in root.css("iframe, embed"):
        attrs = frame.attributes
        _replace_with_video(frame, attrs.get("data-src") or attrs.get("src"))


def _replace_with_video(node: Node, src: str | None) -> None:
    src = (src or "").strip()
    node.replace_with(f"\n[동영상: {src}]\n" if src.startswith(_WEB_URL_PREFIXES) else "\n")


def _inline_links(root: HTMLParser | Node) -> None:
    """인라인 링크 뒤에 ``(URL)``을 덧붙여 본문에 ``텍스트(URL)``로 URL을 남긴다.

    앵커 자체는 교체하지 않으므로 앵커 안의 ``<br>``·블록 구조(줄바꿈)가 보존된다.
    웹 URL이 아닌 링크(``javascript:`` 등), 텍스트가 URL 그대로인 링크, 이미지를
    감싼 링크(이미지 플레이스홀더가 따로 표기됨)는 그대로 둔다.
    """
    for link in root.css("a"):
        href = (link.attributes.get("href") or "").strip()
        text = link.text().strip()
        if (
            not href.startswith(_WEB_URL_PREFIXES)
            or not text
            or text == href
            or link.css_first("img") is not None
        ):
            continue
        link.insert_after(f"({href})")


def _plain_image_placeholder(match: re.Match[str]) -> str:
    """평문 폴백에서 ``<img>`` 태그를 ``[이미지: URL]`` 플레이스홀더 텍스트로 바꾼다.

    ``data-lazy-src``를 먼저 보고, 그 값이 실제 URL이 아니면(placeholder ``data:``
    URI 등) ``src``로 넘어간다. 둘 다 쓸 만한 URL이 없으면 줄바꿈만 남긴다.
    """
    tag = match.group(0)
    for pattern in _IMG_SRC_RES:
        found = pattern.search(tag)
        if found:
            src = found.group(1).strip()
            if src and not src.startswith("data:"):
                return f"\n[이미지: {src}]\n"
    return "\n"


def _parse_se_one(container: Node) -> ParsedBody:
    """스마트에디터 ONE 본문(se-main-container)을 렌더링한다."""
    blocks: list[str] = []
    has_content = False
    for component in _iter_components(container):
        module = _module_of(component)
        if module is None:
            continue
        if module in CONTENT_MODULE_CLASSES:
            has_content = True
        rendered = _render(module, component)
        if rendered:
            blocks.append(rendered)

    return ParsedBody(text=_finalize("\n\n".join(blocks)), has_content=has_content)


def _iter_components(container: Node) -> Iterator[Node]:
    """본문 컨테이너의 se-component를 문서 순서대로, 광고 포털 직전까지 순회한다."""
    return _iter_components_by_marker(container, "se-component", stop_at_ad_portal=True)


def _iter_components_by_marker(
    container: Node, marker: str, *, stop_at_ad_portal: bool
) -> Iterator[Node]:
    """``marker`` 클래스를 가진 컴포넌트를 문서 순서대로 순회한다.

    네이버가 컴포넌트를 레이아웃 div로 감싸는 경우가 있어 직계 자식만 보면
    본문을 통째로 놓칠 수 있다. 따라서 깊이 우선으로 하위를 훑되, ``marker``
    컴포넌트를 만나면 그 하위로는 더 내려가지 않아 중첩 컴포넌트 중복을 피하고
    최상위 컴포넌트만 순서대로 돌려준다. ``stop_at_ad_portal``이면 광고 포털
    엘리먼트를 만나는 즉시 멈춘다(본문 끝 표식).
    """
    stopped = False

    def walk(node: Node) -> Iterator[Node]:
        nonlocal stopped
        for child in node.iter(include_text=False):
            if stopped:
                return
            if stop_at_ad_portal and child.attributes.get("id") == AD_PORTAL_ID:
                stopped = True
                return
            if marker in _classes(child):
                yield child
            else:
                yield from walk(child)

    yield from walk(container)


def _classes(node: Node) -> set[str]:
    return set((node.attributes.get("class") or "").split())


def _module_of(component: Node) -> ModuleClass | None:
    """se-component 노드의 모듈 종류를 식별한다."""
    classes = _classes(component)
    for module in ModuleClass:
        if module.value in classes:
            return module
    return None


def _render(module: ModuleClass, component: Node) -> str:
    """모듈 종류에 맞춰 텍스트 블록을 만든다."""
    match module:
        case ModuleClass.TEXT:
            return _render_text(component)
        case ModuleClass.IMAGE | ModuleClass.IMAGE_GROUP:
            return _render_images(component)
        case ModuleClass.OGLINK:
            return _render_oglink(component)
        case ModuleClass.QUOTATION:
            return _render_quotation(component)
        case ModuleClass.VIDEO | ModuleClass.OEMBED:
            return _render_media(component)
        case ModuleClass.CODE | ModuleClass.TABLE:
            return _clean(component.text())
        case ModuleClass.HORIZONTAL_LINE:
            return "─" * 10
        case _:
            return ""


def _render_text(component: Node) -> str:
    """se-text: 문단(.se-text-paragraph)을 줄 단위로 잇는다."""
    _inline_links(component)
    lines = [_clean(p.text()) for p in component.css(".se-text-paragraph")]
    return "\n".join(lines).strip("\n")


def _render_images(component: Node) -> str:
    """se-image / se-imageGroup: 이미지 URL과 캡션을 플레이스홀더로 표기한다."""
    parts: list[str] = []
    for img in component.css("img"):
        src = img.attributes.get("data-lazy-src") or img.attributes.get("src") or ""
        src = src.strip()
        if src:
            parts.append(f"[이미지: {src}]")
    # 캡션 클래스는 SE-ONE(하이픈)·구버전(언더스코어) 둘 다 대응한다.
    caption = component.css_first(".se-caption, .se_caption")
    if caption is not None:
        text = _clean(caption.text())
        if text:
            parts.append(text)
    return "\n".join(parts)


def _render_oglink(component: Node) -> str:
    """se-oglink: 링크 카드의 제목과 URL을 표기한다."""
    title_node = component.css_first(".se-oglink-title")
    link = component.css_first("a")
    title = _clean(title_node.text()) if title_node is not None else ""
    href = (link.attributes.get("href") or "").strip() if link is not None else ""
    return _format_link(title, href)


def _format_link(title: str, href: str) -> str:
    """링크 카드를 ``[링크: 제목 URL]`` 플레이스홀더로 표기한다."""
    if title and href:
        return f"[링크: {title} {href}]"
    if href:
        return f"[링크: {href}]"
    return f"[링크: {title}]" if title else ""


def _render_quotation(component: Node) -> str:
    """se-quotation: 인용 블록을 '> '로 들여쓴다."""
    container = component.css_first(".se-quotation-container") or component
    text = _clean(container.text())
    if not text:
        return ""
    return "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))


def _render_media(component: Node) -> str:
    """se-video / se-oembed: 가능한 경우 소스 URL을 표기한다."""
    source = component.css_first("iframe, video, source, a")
    if source is not None:
        url = (source.attributes.get("src") or source.attributes.get("href") or "").strip()
        if url:
            return f"[동영상: {url}]"
    return "[동영상]"


def _parse_legacy(container: Node) -> ParsedBody:
    """구버전 SE 3.0 본문(se3_view)을 렌더링한다.

    스마트에디터 ONE과 달리 본문이 여러 ``se_doc_viewer`` 블록에 나뉘어 담기고,
    제목도 ``se_documentTitle`` 컴포넌트로 함께 들어 있다. 제목 컴포넌트는
    걸러내고, 나머지 컴포넌트는 종류에 맞춰 렌더링한다. 알 수 없는 컴포넌트는
    텍스트라도 보존해 본문 누락을 막는다.
    """
    blocks: list[str] = []
    has_content = False
    for component in _iter_legacy_components(container):
        classes = _classes(component)
        # 제목 컴포넌트는 본문이 아니므로 종류 판별보다 먼저 걸러낸다.
        if LegacyModuleClass.DOCUMENT_TITLE in classes:
            continue
        # 빈 글 판정은 SE-ONE과 같은 기준(콘텐츠 모듈 집합)으로 한다.
        if classes & LEGACY_CONTENT_MODULE_CLASSES:
            has_content = True
        rendered = _render_legacy(classes, component)
        if rendered:
            blocks.append(rendered)

    return ParsedBody(text=_finalize("\n\n".join(blocks)), has_content=has_content)


def _iter_legacy_components(container: Node) -> Iterator[Node]:
    """se3_view의 se_component를 문서 순서대로 순회한다(광고 포털 표식 없음)."""
    return _iter_components_by_marker(container, _LEGACY_COMPONENT_CLASS, stop_at_ad_portal=False)


def _render_legacy(classes: set[str], component: Node) -> str:
    """구버전 컴포넌트를 클래스에 맞춰 텍스트 블록으로 만든다.

    제목(``se_documentTitle``)은 호출 전에 이미 걸러진다. 종류를 모르는
    컴포넌트는 텍스트라도 보존하되, 빈 글 판정에는 반영하지 않는다.
    """
    if LegacyModuleClass.TEXT in classes:
        return _render_legacy_text(component)
    if LegacyModuleClass.OGLINK in classes:
        return _render_legacy_oglink(component)
    if LegacyModuleClass.IMAGE in classes:
        return _render_images(component)
    if LegacyModuleClass.QUOTATION in classes:
        return _render_quotation(component)
    # 종류를 모르는 컴포넌트라도 텍스트가 있으면 보존한다.
    return _clean(component.text())


def _render_legacy_text(component: Node) -> str:
    """se_paragraph: se_textarea의 텍스트를 <br> 기준 줄바꿈으로 잇는다."""
    _inline_links(component)
    lines: list[str] = []
    for area in component.css(".se_textarea"):
        html = _BR_TAG.sub("\n", area.html or "")
        text = _clean(HTMLParser(html).text())
        if text:
            lines.append(text)
    return "\n".join(lines).strip("\n")


def _render_legacy_oglink(component: Node) -> str:
    """se_oglink: 링크 카드의 제목과 URL을 표기한다."""
    title_node = component.css_first(".se_og_tit")
    link = component.css_first("a.__se_link") or component.css_first("a")
    title = _clean(title_node.text()) if title_node is not None else ""
    href = (link.attributes.get("href") or "").strip() if link is not None else ""
    return _format_link(title, href)


def _clean(text: str) -> str:
    """제로 폭 공백·nbsp·잉여 공백을 정리한다."""
    text = _ZERO_WIDTH.sub("", text)
    text = text.replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def _finalize(text: str) -> str:
    """본문 전체의 줄 끝 공백과 과도한 빈 줄을 정리한다."""
    text = _TRAILING_WS.sub("\n", text)
    text = _MANY_BLANK_LINES.sub("\n\n", text)
    return text.strip()
