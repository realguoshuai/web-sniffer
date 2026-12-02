from __future__ import annotations

import asyncio
import html
import re
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse
from xml.sax.saxutils import escape as xml_escape

import httpx

from backend.security import validate_public_url

MAX_NOVEL_CHAPTERS = 500
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

META_CHARSET_RE = re.compile(
    rb"""charset\s*=\s*["']?([a-zA-Z0-9_-]+)""", re.IGNORECASE
)
CHAPTER_TITLE_RE = re.compile(
    r"(?:第\s*[零一二三四五六七八九十百千万两0-9]+\s*[章节回卷节集话幕部]"
    r"|^\s*(?:chapter|chap\.?|ch\.?)\s*\d+"
    r"|^\s*\d{1,4}\s*[\.、\-:：]\s*\S+"
    r"|^\s*(?:序章|序言|楔子|引子|前言|番外|尾声|终章|后记))",
    re.IGNORECASE,
)
SKIP_LINK_TEXT_RE = re.compile(
    r"^(?:首页|主页|目录|书架|登录|注册|搜索|排行|分类|全本|完本|推荐|收藏|投票|报错|上一页|下一页|上一章|下一章|返回目录|开始阅读|最新章节|TXT下载|下载)$",
    re.IGNORECASE,
)
JUNK_LINE_RE = re.compile(
    r"(?:^(?:目录|书签|书架|报错|设置|夜间|护眼|上一页|下一页|回目录)$|请记住本书首发域名|天才一秒记住|手机版阅读网址|笔趣阁|最快更新|无弹窗|章节错误|加入书签|投推荐票|上一章|下一章|返回目录|点击下一页继续阅读|热门推荐：|新书推荐：|版权所有|若您看到此段落|章节内容加载失败|请关闭浏览器的阅读模式|本章未完|请点击下一章继续阅读|请尝试点击右上角)",
    re.IGNORECASE,
)
ONCLICK_URL_RE = re.compile(
    r"""(?:location\.href|window\.location(?:\.href)?|open)\s*[=(]\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
FULL_TOC_LINK_RE = re.compile(
    r"(?:全部章节|完整目录|章节目录|全部目录|章节列表|查看全部章节|展开全部章节|完整章节)",
    re.IGNORECASE,
)
TOC_PAGE_OPT_RE = re.compile(
    r"(?:第\s*\d+\s*[-~—至]\s*\d+\s*章|\d+\s*[-~—]\s*\d+\s*章|第\s*\d+\s*页)",
    re.IGNORECASE,
)
MAX_TOC_PAGES = 20
MAX_CHAPTER_SUBPAGES = 6
CONTENT_HINT_RE = re.compile(
    r"(?:content|chapter|read|article|text|novel|booktext|post-body|entry-content|txt)",
    re.IGNORECASE,
)
TITLE_SUFFIX_RE = re.compile(
    r"[\s_\-|—]+(?:最新章节.*|全文阅读.*|免费阅读.*|无弹窗.*|小说网.*|笔趣阁.*|顶点.*|目录.*)$"
)
IGNORE_TAGS = {"script", "style", "noscript", "svg", "iframe", "nav", "header", "footer", "aside", "form", "button"}
BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "article", "section", "blockquote", "dd", "dt"}


@dataclass
class ChapterLink:
    index: int
    title: str
    url: str
    cached_paragraphs: list[str] | None = None

    def to_dict(self) -> dict:
        return {"index": self.index, "title": self.title, "url": self.url}


class _FetchHttpError(RuntimeError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"源站返回 HTTP {status_code}")


@dataclass
class NovelInspectResult:
    mode: str  # "book" | "single"
    title: str
    page_url: str
    chapters: list[ChapterLink] = field(default_factory=list)
    preview_text: str = ""

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "title": self.title,
            "page_url": self.page_url,
            "chapter_count": len(self.chapters),
            "chapters": [c.to_dict() for c in self.chapters],
            "preview_text": self.preview_text,
        }


def decode_text_bytes(raw: bytes, header_charset: str | None = None) -> str:
    """Reliably decode UTF-8 or legacy Chinese GBK/GB18030 text without mojibake."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")

    declared = (header_charset or "").strip().lower()
    if not declared:
        m = META_CHARSET_RE.search(raw[:4096])
        if m:
            declared = m.group(1).decode("ascii", errors="ignore").lower()

    if declared in {"gbk", "gb2312", "gb18030", "cp936"}:
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


class _PageStructureParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignore_depth = 0
        self._in_title = False
        self._in_h1 = False
        self._in_a = False
        self._in_option = False
        self._cur_href: str | None = None
        self._cur_a_text: list[str] = []
        self._cur_opt_val: str | None = None
        self._cur_opt_text: list[str] = []

        self.page_title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.options: list[tuple[str, str]] = []

        # Track nested containers for content scoring.
        self._stack: list[dict] = []
        self.containers: list[dict] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if t in IGNORE_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return

        if t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True
        elif t == "a":
            self._in_a = True
            href = attr_map.get("href", "").strip()
            if not href or href.lower().startswith("javascript:"):
                href = attr_map.get("data-href", "").strip() or attr_map.get("data-url", "").strip()
                if not href:
                    onclick = attr_map.get("onclick", "")
                    m = ONCLICK_URL_RE.search(onclick)
                    if m:
                        href = m.group(1).strip()
            self._cur_href = href
            self._cur_a_text = []
        elif t == "option":
            self._in_option = True
            self._cur_opt_val = attr_map.get("value", "").strip()
            self._cur_opt_text = []

        if t in {"article", "main", "div", "section", "body"}:
            hint_str = f"{attr_map.get('id', '')} {attr_map.get('class', '')}"
            node = {
                "tag": t,
                "hint": bool(CONTENT_HINT_RE.search(hint_str)),
                "chunks": [],
                "link_chars": 0,
                "text_chars": 0,
            }
            self._stack.append(node)
        elif t in BLOCK_TAGS and self._stack:
            self._stack[-1]["chunks"].append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in IGNORE_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return

        if t == "title":
            self._in_title = False
        elif t == "h1":
            self._in_h1 = False
        elif t == "a":
            if self._cur_href:
                text = " ".join("".join(self._cur_a_text).split())
                if text:
                    self.links.append((self._cur_href, text))
            self._in_a = False
            self._cur_href = None
            self._cur_a_text = []
        elif t == "option":
            if self._cur_opt_val:
                opt_text = " ".join("".join(self._cur_opt_text).split())
                self.options.append((self._cur_opt_val, opt_text))
            self._in_option = False
            self._cur_opt_val = None
            self._cur_opt_text = []

        if t in BLOCK_TAGS and self._stack:
            self._stack[-1]["chunks"].append("\n")

        if t in {"article", "main", "div", "section", "body"} and self._stack:
            node = self._stack.pop()
            self.containers.append(node)
            if self._stack:
                parent = self._stack[-1]
                parent["chunks"].extend(node["chunks"])
                parent["chunks"].append("\n")
                parent["link_chars"] += node["link_chars"]
                parent["text_chars"] += node["text_chars"]

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0 or not data:
            return
        if self._in_title:
            self.page_title_parts.append(data)
            return
        if self._in_option:
            self._cur_opt_text.append(data)
            return
        if self._in_h1:
            self.h1_parts.append(data)
        if self._in_a:
            self._cur_a_text.append(data)

        cleaned = data.replace("\u3000", " ").replace("\xa0", " ")
        if self._stack:
            node = self._stack[-1]
            node["chunks"].append(cleaned)
            stripped_len = len(cleaned.strip())
            node["text_chars"] += stripped_len
            if self._in_a:
                node["link_chars"] += stripped_len


def _clean_title(raw_title: str) -> str:
    t = " ".join(raw_title.split())
    t = TITLE_SUFFIX_RE.sub("", t).strip(" _-|—")
    return t or "未命名小说"


def extract_clean_content(html_text: str) -> tuple[str, list[str]]:
    """Extract clean (title, paragraphs) from a single novel chapter or article webpage."""
    parser = _PageStructureParser()
    parser.feed(html_text)
    parser.close()

    h1_text = " ".join("".join(parser.h1_parts).split())
    title_text = " ".join("".join(parser.page_title_parts).split())
    title = _clean_title(h1_text or title_text)

    best_node = None
    best_score = -1.0
    for node in parser.containers:
        total = node["text_chars"]
        min_chars = 15 if node["hint"] else 60
        if total < min_chars:
            continue
        link_ratio = node["link_chars"] / max(total, 1)
        if link_ratio > 0.35:
            continue
        raw_text = "".join(node["chunks"])
        para_count = sum(1 for ln in raw_text.splitlines() if len(ln.strip()) >= 12)
        bonus = 1.6 if node["hint"] else (1.3 if node["tag"] in {"article", "main"} else 1.0)
        # Prefer focused inner containers over huge wrapper bodies.
        score = (total * (1.0 - link_ratio) + para_count * 40) * bonus
        if node["tag"] == "body":
            score *= 0.65
        if score > best_score:
            best_score = score
            best_node = node

    if best_node is None:
        return title, []

    raw_lines = "".join(best_node["chunks"]).splitlines()
    paragraphs: list[str] = []
    for line in raw_lines:
        clean = " ".join(line.split()).strip()
        if not clean:
            continue
        if len(clean) < 2:
            continue
        if JUNK_LINE_RE.search(clean) and len(clean) < 80:
            continue
        if paragraphs and paragraphs[-1] == clean:
            continue
        paragraphs.append(clean)

    return title, paragraphs


def parse_novel_directory(
    html_text: str, page_url: str, *, min_pattern_chapters: int = 3
) -> NovelInspectResult:
    """Inspect a webpage to determine whether it is a multi-chapter TOC or a single article."""
    parser = _PageStructureParser()
    parser.feed(html_text)
    parser.close()

    h1_text = " ".join("".join(parser.h1_parts).split())
    title_text = " ".join("".join(parser.page_title_parts).split())
    book_title = _clean_title(h1_text or title_text)
    base_host = (urlparse(page_url).hostname or "").lower()

    resolved_links: list[tuple[str, str]] = []
    for href, text in parser.links:
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        if SKIP_LINK_TEXT_RE.match(text):
            continue
        abs_url = urljoin(page_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme.lower() not in {"http", "https"}:
            continue
        if (parsed.hostname or "").lower() != base_host:
            continue
        if abs_url.rstrip("/") == page_url.rstrip("/"):
            continue
        resolved_links.append((abs_url, text))

    # Deduplicate keeping LAST occurrence so top "Latest 12 Chapters" reversed blocks don't precede Chapter 1.
    seen_rev: set[str] = set()
    dedup_links: list[tuple[str, str]] = []
    for u, txt in reversed(resolved_links):
        if u not in seen_rev:
            seen_rev.add(u)
            dedup_links.append((u, txt))
    dedup_links.reverse()

    # Strategy 1: Links explicitly matching chapter naming patterns.
    pattern_matches = [(u, t) for u, t in dedup_links if CHAPTER_TITLE_RE.search(t)]

    # Strategy 2: Largest same-directory link cluster (only when page is NOT already a long standalone article).
    single_title, paragraphs = extract_clean_content(html_text)
    prose_chars = sum(len(p) for p in paragraphs)

    by_dir: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for u, t in dedup_links:
        path = urlparse(u).path
        parent = str(Path(path).parent)
        if len(t) >= 2 and len(t) <= 80:
            by_dir[parent].append((u, t))

    largest_cluster: list[tuple[str, str]] = []
    if by_dir:
        largest_cluster = max(by_dir.values(), key=len)

    chosen: list[tuple[str, str]] = []
    if len(pattern_matches) >= min_pattern_chapters:
        chosen = pattern_matches
    elif len(largest_cluster) >= 8 and prose_chars < 1200:
        chosen = largest_cluster

    if chosen:
        chapters = [
            ChapterLink(index=i + 1, title=txt, url=u)
            for i, (u, txt) in enumerate(chosen)
        ]
        return NovelInspectResult(
            mode="book",
            title=book_title,
            page_url=page_url,
            chapters=chapters,
        )

    # Fallback: single chapter / standalone article extraction.
    preview = "\n".join(paragraphs[:3])[:260]
    return NovelInspectResult(
        mode="single",
        title=single_title or book_title,
        page_url=page_url,
        chapters=[
            ChapterLink(
                index=1,
                title=single_title or book_title,
                url=page_url,
                cached_paragraphs=paragraphs or None,
            )
        ],
        preview_text=preview,
    )


async def fetch_html_safe(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    allow_private: bool = False,
) -> tuple[str, str]:
    """Fetch HTML with per-hop SSRF validation and automatic Chinese charset decoding."""
    current_url = url
    for _ in range(5):
        await validate_public_url(current_url, allow_private=allow_private)
        resp = await client.get(current_url, headers=headers)
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = resp.headers.get("location")
            if not location:
                raise RuntimeError("页面返回无效重定向")
            current_url = urljoin(current_url, location)
            continue
        if resp.status_code >= 400:
            raise _FetchHttpError(resp.status_code)

        ct = resp.headers.get("content-type", "")
        header_charset = None
        m = re.search(r"charset=([^\s;]+)", ct, re.IGNORECASE)
        if m:
            header_charset = m.group(1)
        text = decode_text_bytes(resp.content, header_charset=header_charset)
        return current_url, text
    raise RuntimeError("页面重定向次数过多")


def _find_full_toc_url(html_text: str, page_url: str) -> str | None:
    parser = _PageStructureParser()
    parser.feed(html_text)
    parser.close()
    base_host = (urlparse(page_url).hostname or "").lower()
    for href, text in parser.links:
        if not href or href.startswith(("#", "javascript:")):
            continue
        if FULL_TOC_LINK_RE.search(text):
            abs_url = urljoin(page_url, href)
            parsed = urlparse(abs_url)
            if (
                parsed.scheme.lower() in {"http", "https"}
                and (parsed.hostname or "").lower() == base_host
                and abs_url.rstrip("/") != page_url.rstrip("/")
            ):
                return abs_url
    return None


def _find_toc_pagination_urls(html_text: str, page_url: str) -> list[str]:
    parser = _PageStructureParser()
    parser.feed(html_text)
    parser.close()
    base_host = (urlparse(page_url).hostname or "").lower()
    urls: list[str] = []
    seen: set[str] = set()
    for val, text in parser.options:
        if not val or val.startswith(("#", "javascript:")):
            continue
        if not TOC_PAGE_OPT_RE.search(text) and not re.search(r"/\d+/?$", val):
            continue
        abs_url = urljoin(page_url, val)
        parsed = urlparse(abs_url)
        if parsed.scheme.lower() not in {"http", "https"}:
            continue
        if (parsed.hostname or "").lower() != base_host:
            continue
        if abs_url not in seen:
            seen.add(abs_url)
            urls.append(abs_url)
        if len(urls) >= MAX_TOC_PAGES:
            break
    return urls


def _find_next_subpage_url(html_text: str, current_url: str, base_stem: str, base_ext: str) -> str | None:
    """Detect intra-chapter pagination links like /1.html -> /1_2.html -> /1_3.html."""
    parser = _PageStructureParser()
    parser.feed(html_text)
    parser.close()
    cur_parsed = urlparse(current_url)
    base_host = (cur_parsed.hostname or "").lower()
    base_dir = str(Path(cur_parsed.path).parent)
    sub_re = re.compile(rf"^{re.escape(base_stem)}[_-](\d+){re.escape(base_ext)}$", re.IGNORECASE)

    # Determine current subpage number (1 for base chapter URL, N for stem_N).
    cur_name = Path(cur_parsed.path).name
    m_cur = sub_re.match(cur_name)
    cur_num = int(m_cur.group(1)) if m_cur else 1

    for href, _ in parser.links:
        if not href or href.startswith(("#", "javascript:")):
            continue
        abs_url = urljoin(current_url, href)
        p = urlparse(abs_url)
        if (p.hostname or "").lower() != base_host:
            continue
        if str(Path(p.path).parent) != base_dir:
            continue
        m_next = sub_re.match(Path(p.path).name)
        if m_next and int(m_next.group(1)) == cur_num + 1:
            return abs_url
    return None


def detect_novel_hint(html_text: str, page_url: str) -> dict | None:
    """Fast zero-network check during normal sniff to suggest novel packaging to user."""
    res = parse_novel_directory(html_text, page_url)
    has_full_toc = _find_full_toc_url(html_text, page_url) is not None
    if res.mode == "book":
        return {
            "title": res.title,
            "chapter_count": len(res.chapters),
            "has_more_pages": has_full_toc,
            "url": page_url,
        }
    if has_full_toc:
        # Require at least one chapter-shaped link alongside the explicit TOC button
        # so generic docs/Q&A pages never trigger a false serial-novel banner.
        parser = _PageStructureParser()
        parser.feed(html_text)
        parser.close()
        if any(CHAPTER_TITLE_RE.search(t) for _, t in parser.links):
            return {
                "title": res.title,
                "chapter_count": len(res.chapters),
                "has_more_pages": True,
                "url": page_url,
            }
    return None


async def inspect_novel_url(
    url: str,
    *,
    custom_cookie: str | None = None,
    allow_private: bool = False,
    html_fallback: Callable[[str], Awaitable[tuple[str, str]]] | None = None,
) -> NovelInspectResult:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if custom_cookie:
        headers["Cookie"] = custom_cookie

    timeout = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, verify=False) as client:
        try:
            final_url, html_text = await fetch_html_safe(
                client, url, headers=headers, allow_private=allow_private
            )
        except _FetchHttpError as exc:
            if exc.status_code in {403, 406, 412, 429} and html_fallback is not None:
                final_url, html_text = await html_fallback(url)
            else:
                raise
        initial = parse_novel_directory(html_text, final_url)

        # Follow explicit "全部章节目录" link on mobile book intro pages.
        toc_url = final_url
        toc_html = html_text
        if len(initial.chapters) < 30:
            full_toc = _find_full_toc_url(html_text, final_url)
            if full_toc:
                try:
                    toc_url, toc_html = await fetch_html_safe(
                        client, full_toc, headers=headers, allow_private=allow_private
                    )
                    followed = parse_novel_directory(toc_html, toc_url)
                    if followed.mode == "book" and len(followed.chapters) >= len(initial.chapters):
                        initial = NovelInspectResult(
                            mode="book",
                            title=initial.title or followed.title,
                            page_url=toc_url,
                            chapters=followed.chapters,
                        )
                except Exception:
                    pass

        # Merge paginated TOC pages (<option value="...">1 - 100章</option> etc.).
        page_urls = _find_toc_pagination_urls(toc_html, toc_url)
        if len(page_urls) >= 2:
            sem = asyncio.Semaphore(4)

            async def fetch_toc_page(p_url: str) -> list[ChapterLink]:
                if p_url.rstrip("/") == toc_url.rstrip("/"):
                    parsed_cur = parse_novel_directory(
                        toc_html, toc_url, min_pattern_chapters=1
                    )
                    return parsed_cur.chapters if parsed_cur.mode == "book" else []
                async with sem:
                    try:
                        resolved_u, p_html = await fetch_html_safe(
                            client, p_url, headers=headers, allow_private=allow_private
                        )
                        parsed_p = parse_novel_directory(
                            p_html, resolved_u, min_pattern_chapters=1
                        )
                        return parsed_p.chapters if parsed_p.mode == "book" else []
                    except Exception:
                        return []

            page_lists = await asyncio.gather(*(fetch_toc_page(u) for u in page_urls))
            merged: list[ChapterLink] = []
            seen_ch: set[str] = set()
            for ch_list in page_lists:
                for ch in ch_list:
                    if ch.url not in seen_ch:
                        seen_ch.add(ch.url)
                        merged.append(
                            ChapterLink(index=len(merged) + 1, title=ch.title, url=ch.url)
                        )
            if len(merged) >= len(initial.chapters):
                return NovelInspectResult(
                    mode="book",
                    title=initial.title,
                    page_url=toc_url,
                    chapters=merged,
                )

    return initial


async def crawl_novel_chapters(
    chapters: list[ChapterLink],
    *,
    referer: str,
    custom_cookie: str | None = None,
    allow_private: bool = False,
    on_progress: Callable[[int, int, str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[tuple[str, list[str]]]:
    """Fetch selected chapters politely, automatically stitching intra-chapter subpages (_2, _3...)."""
    if len(chapters) > MAX_NOVEL_CHAPTERS:
        raise ValueError(f"单次最多打包 {MAX_NOVEL_CHAPTERS} 章，请分批选择范围")

    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": referer,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if custom_cookie:
        headers["Cookie"] = custom_cookie

    sem = asyncio.Semaphore(4)
    total = len(chapters)
    done_count = 0
    results: list[tuple[str, list[str]] | None] = [None] * total

    timeout = httpx.Timeout(connect=10.0, read=15.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, verify=False) as client:
        async def fetch_one(pos: int, ch: ChapterLink) -> None:
            nonlocal done_count
            async with sem:
                if is_cancelled and is_cancelled():
                    return
                if ch.cached_paragraphs:
                    results[pos] = (ch.title, list(ch.cached_paragraphs))
                    done_count += 1
                    if on_progress:
                        on_progress(done_count, total, ch.title)
                    return
                try:
                    cur_url, body_html = await fetch_html_safe(
                        client, ch.url, headers=headers, allow_private=allow_private
                    )
                    extracted_title, paras = extract_clean_content(body_html)
                    final_title = ch.title or extracted_title

                    # Stitch intra-chapter subpages (e.g. 1.html -> 1_2.html -> 1_3.html).
                    p_obj = Path(urlparse(cur_url).path)
                    base_stem = re.sub(r"[_-]\d+$", "", p_obj.stem)
                    base_ext = p_obj.suffix
                    visited_sub = {cur_url}
                    for _ in range(MAX_CHAPTER_SUBPAGES):
                        if is_cancelled and is_cancelled():
                            break
                        next_sub = _find_next_subpage_url(body_html, cur_url, base_stem, base_ext)
                        if not next_sub or next_sub in visited_sub:
                            break
                        visited_sub.add(next_sub)
                        try:
                            cur_url, body_html = await fetch_html_safe(
                                client, next_sub, headers=headers, allow_private=allow_private
                            )
                            _, sub_paras = extract_clean_content(body_html)
                            for sp in sub_paras:
                                if not paras or paras[-1] != sp:
                                    paras.append(sp)
                        except Exception:
                            break

                    results[pos] = (final_title, paras or ["（本章未能提取到正文内容）"])
                except Exception as exc:
                    results[pos] = (ch.title, [f"（本章抓取失败：{exc}）"])
                done_count += 1
                if on_progress:
                    on_progress(done_count, total, ch.title)
                if total > 5:
                    await asyncio.sleep(0.18)

        await asyncio.gather(*(fetch_one(i, ch) for i, ch in enumerate(chapters)))

    return [r for r in results if r is not None]


def build_txt_file(book_title: str, chapters: list[tuple[str, list[str]]], out_path: Path) -> Path:
    lines: list[str] = [book_title, "=" * min(40, max(12, len(book_title) * 2)), ""]
    for ch_title, paragraphs in chapters:
        lines.append(ch_title)
        lines.append("")
        for p in paragraphs:
            lines.append(f"    {p}")
        lines.append("")
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def build_epub_file(book_title: str, chapters: list[tuple[str, list[str]]], out_path: Path) -> Path:
    """Build a valid EPUB 3 archive compatible with Apple Books and WeRead using stdlib zipfile."""
    book_id = f"urn:uuid:{uuid.uuid4()}"
    safe_book_title = xml_escape(book_title or "未命名小说")

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )
    style_css = (
        "body { font-family: -apple-system, 'PingFang SC', serif; line-height: 1.85; padding: 0 4%; }\n"
        "h1 { font-size: 1.3em; margin: 1.2em 0 0.8em; }\n"
        "p { text-indent: 2em; margin: 0.65em 0; }\n"
    )

    manifest_items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine_items: list[str] = []
    nav_li: list[str] = []
    ncx_points: list[str] = []
    chapter_files: list[tuple[str, str]] = []

    for idx, (ch_title, paragraphs) in enumerate(chapters, 1):
        cid = f"ch_{idx:04d}"
        href = f"{cid}.xhtml"
        esc_title = xml_escape(ch_title or f"第 {idx} 章")
        p_html = "\n".join(f"  <p>{xml_escape(html.unescape(p))}</p>" for p in paragraphs)
        xhtml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN" lang="zh-CN">\n'
            f"<head><meta charset=\"UTF-8\"/><title>{esc_title}</title>"
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
            f"<body>\n  <h1>{esc_title}</h1>\n{p_html}\n</body>\n</html>\n"
        )
        chapter_files.append((f"OEBPS/{href}", xhtml))
        manifest_items.append(f'<item id="{cid}" href="{href}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="{cid}"/>')
        nav_li.append(f'      <li><a href="{href}">{esc_title}</a></li>')
        ncx_points.append(
            f'    <navPoint id="np-{idx}" playOrder="{idx}">'
            f"<navLabel><text>{esc_title}</text></navLabel>"
            f'<content src="{href}"/></navPoint>'
        )

    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN">\n'
        f"<head><meta charset=\"UTF-8\"/><title>{safe_book_title}</title></head>\n"
        "<body>\n  <nav epub:type=\"toc\" id=\"toc\">\n"
        f"    <h1>{safe_book_title}</h1>\n    <ol>\n"
        + "\n".join(nav_li)
        + "\n    </ol>\n  </nav>\n</body>\n</html>\n"
    )
    toc_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        f'  <head><meta name="dtb:uid" content="{book_id}"/></head>\n'
        f"  <docTitle><text>{safe_book_title}</text></docTitle>\n"
        "  <navMap>\n"
        + "\n".join(ncx_points)
        + "\n  </navMap>\n</ncx>\n"
    )
    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="uid">{book_id}</dc:identifier>\n'
        f"    <dc:title>{safe_book_title}</dc:title>\n"
        "    <dc:language>zh-CN</dc:language>\n"
        "    <dc:creator>SaveFlow</dc:creator>\n"
        "  </metadata>\n"
        "  <manifest>\n    "
        + "\n    ".join(manifest_items)
        + "\n  </manifest>\n"
        '  <spine toc="ncx">\n    '
        + "\n    ".join(spine_items)
        + "\n  </spine>\n</package>\n"
    )

    with zipfile.ZipFile(out_path, "w") as zf:
        # EPUB spec requires `mimetype` to be the first entry and stored uncompressed.
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", style_css, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", toc_ncx, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        for arcname, content in chapter_files:
            zf.writestr(arcname, content, compress_type=zipfile.ZIP_DEFLATED)

    return out_path
