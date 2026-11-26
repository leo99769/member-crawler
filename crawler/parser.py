"""页面解析：列表页 + 详情页。

容错策略（对应「详情页容错解析并过滤广告与冗余节点」）：
    1. 每个字段独立 try，任何单字段失败不影响其它字段
    2. 标题/简介/时间/作者/标签 全部有 meta / OG / JSON-LD 兜底
    3. 正文容器按选择器顺序挑「文本最多」的那个，再退回 <article> / <body>
    4. 广告节点先按选择器删，再按 class/id 关键词删，最后按正文行关键词过滤
    5. 必要字段（正文）彻底拿不到才抛 ParseError，由调度层标记「待补爬」
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from bs4.element import Comment, Tag

from .cleaner import (absolute_url, canonical_url, clean_inline, clean_text,
                      guess_media_kind, md5_id, parse_datetime, short_hash,
                      text_length, truncate)
from .exceptions import ParseError
from .logger import get_logger
from .models import ListingItem, MediaItem, MediaKind, PageResult, Resource, Status

#: class / id 中命中即视为广告或冗余模块（前后必须是分隔符，避免误伤 loader 之类）
_AD_ATTR = re.compile(
    r"(^|[-_])(ad|ads|adv|advert|advertisement|banner|promo|sponsor|recommend|related|"
    r"share|social|comment|qrcode|popup|modal|toolbar|sidebar)([-_]|$)",
    re.I,
)

#: 这些标签前后视为换行，其余行内标签用空格连接
_BLOCK_TAGS = ("p", "div", "li", "section", "article", "h1", "h2", "h3", "h4",
               "h5", "h6", "blockquote", "tr", "figure", "pre", "table", "ul", "ol")


def _as_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


class Parser:
    def __init__(self, sel, base_url: str, cfg=None):
        self.sel = sel
        self.cfg = cfg
        self.base_url = base_url.rstrip("/")
        self.log = get_logger("parser")
        self.image_exts = {str(e).lower().lstrip(".") for e in sel.get("media.image_exts", []) or []}
        self.file_exts = {str(e).lower().lstrip(".") for e in sel.get("media.file_exts", []) or []}
        self.embed_domains = [str(d).lower() for d in sel.get("media.embed_allow_domains", []) or []]
        self.ad_keywords = [str(k) for k in sel.get("detail.ad_keywords", []) or []]
        self.remove_selectors = _as_list(sel.get("detail.remove"))
        # 这两个参数属于行为配置，优先从主配置读，兼容只有选择器文件的用法
        self.max_media = int(cfg.get("crawl.max_media_per_item", 30) if cfg else 30) or 30
        self.max_content_chars = int(cfg.get("crawl.max_content_chars", 200000) if cfg else 200000) or 200000

    # ============================================================ 列表页
    def _listing_opt(self, key: str, profile: str | None, default=None):
        """优先用 profile（如 search）下的同名配置，其次回落到 listing。"""
        if profile:
            conf = self.sel.get(profile)
            if isinstance(conf, dict) and key in conf:
                return conf[key]
        return self.sel.get(f"listing.{key}", default)

    def parse_listing(self, html: str, page_url: str, profile: str | None = None) -> PageResult:
        soup = self._soup(html)
        item_sel = str(self._listing_opt("item", profile, "") or "")
        if not item_sel:
            raise ParseError("未配置 listing.item 选择器")

        try:
            nodes = soup.select(item_sel)
        except Exception as exc:
            raise ParseError(f"列表选择器语法错误「{item_sel}」：{exc}") from exc

        link_sel = str(self._listing_opt("link", profile, "") or "")
        title_sel = str(self._listing_opt("title", profile, "") or "")
        summary_sel = str(self._listing_opt("summary", profile, "") or "")
        cover_sel = str(self._listing_opt("cover", profile, "") or "")
        date_sel = str(self._listing_opt("date", profile, "") or "")
        skip_patterns = [re.compile(p, re.I)
                         for p in _as_list(self._listing_opt("skip_url_patterns", profile))]

        items: list[ListingItem] = []
        seen: set[str] = set()

        for node in nodes:
            try:
                item = self._parse_listing_item(
                    node, page_url, link_sel, title_sel, summary_sel, cover_sel, date_sel)
            except Exception as exc:  # 单条坏掉不影响整页
                self.log.debug("列表条目解析失败：%s", exc)
                continue
            if not item:
                continue
            if any(p.search(item.url) for p in skip_patterns):
                continue
            if item.url in seen:
                continue
            seen.add(item.url)
            items.append(item)

        next_url = ""
        has_next = False
        next_sel = str(self._listing_opt("next_page", profile, "") or "")
        if next_sel:
            try:
                next_node = soup.select_one(next_sel)
            except Exception:
                next_node = None
            if next_node is not None and next_node.get("href"):
                next_url = canonical_url(absolute_url(page_url, next_node["href"]))
                has_next = bool(next_url)

        signature = short_hash(",".join(sorted(seen)), 16)
        return PageResult(items=items, next_url=next_url, has_next=has_next, signature=signature)

    def _parse_listing_item(self, node: Tag, page_url: str, link_sel: str, title_sel: str,
                            summary_sel: str, cover_sel: str, date_sel: str) -> ListingItem | None:
        link_node = None
        if link_sel:
            link_node = node.select_one(link_sel)
        if link_node is None:
            link_node = node.find("a", href=True)
        if link_node is None or not link_node.get("href"):
            return None

        url = canonical_url(absolute_url(page_url, link_node["href"]))
        if not url or canonical_url(page_url) == url:
            return None

        title = self._node_text(node, title_sel) or clean_inline(link_node.get("title")) \
            or clean_inline(link_node.get_text(" "))
        if not title:
            return None

        cover = ""
        if cover_sel:
            img = node.select_one(cover_sel)
            if img is not None:
                cover = self._img_src(img, page_url)

        date_raw = self._node_text(node, date_sel) if date_sel else ""
        return ListingItem(
            url=url,
            title=truncate(title, 300),
            summary=truncate(self._node_text(node, summary_sel), 500) if summary_sel else "",
            cover=cover,
            published_at=parse_datetime(date_raw),
        )

    # ============================================================ 详情页
    def parse_detail(self, html: str, url: str, category: str = "",
                     fallback_title: str = "") -> Resource:
        soup = self._soup(html)

        # 0) JSON-LD 先读：后面 script 会被整段删掉
        ld = self._read_jsonld(soup)

        # 1) 标题
        title = self._node_text(soup, self.sel.get("detail.title")) \
            or clean_inline(ld.get("headline")) \
            or self._meta(soup, "og:title", "twitter:title") \
            or clean_inline(soup.title.get_text() if soup.title else "") \
            or fallback_title
        title = truncate(title, 300)
        if not title:
            raise ParseError("标题提取失败")

        # 去掉站点前缀，例如 Commons 的 "File : xxx.jpg"
        strip_regex = str(self.sel.get("detail.title_strip_regex", "") or "").strip()
        if strip_regex:
            try:
                stripped = re.sub(strip_regex, "", title).strip()
                title = stripped or title
            except re.error:
                self.log.warning("title_strip_regex 非法：%s", strip_regex)

        # 2) 取出正文容器（在删除广告之前定位，避免容器被误删）
        content_node = self._pick_content(soup)
        if content_node is None:
            raise ParseError("未找到正文容器")

        # 3) 内嵌播放器 / 视频源要先收集，之后 iframe 会被清掉
        embeds = self._collect_embeds(content_node, url)

        # 4) 删除广告与冗余节点（只处理正文子树，避免把正文的父容器一起删掉）
        self._strip_noise(content_node)

        # 5) 正文文本
        content_text = clean_text(self._block_text(content_node), self.max_content_chars)
        content_text = self._filter_ad_lines(content_text)
        if text_length(content_text) < 10:
            # 正文极短时，允许退化为整页文本（有些站点正文就是裸 <body>）
            fallback = clean_text(self._block_text(soup), self.max_content_chars)
            if text_length(fallback) > text_length(content_text):
                content_text = self._filter_ad_lines(fallback)
        if text_length(content_text) < 10:
            raise ParseError("正文内容过短，疑似空页或权限页")

        # 6) 其余字段
        summary = self._node_text(soup, self.sel.get("detail.summary")) \
            or clean_inline(ld.get("description")) \
            or self._meta(soup, "og:description", "description") \
            or truncate(content_text.split("\n")[0] if content_text else "", 160)

        author = self._node_text(soup, self.sel.get("detail.author")) \
            or clean_inline(ld.get("author")) \
            or self._meta(soup, "author", "article:author")

        date_raw = self._node_attr(soup, self.sel.get("detail.published_at"),
                                   str(self.sel.get("detail.published_at_attr", "") or "")) \
            or self._node_text(soup, self.sel.get("detail.published_at")) \
            or clean_inline(ld.get("datePublished")) \
            or self._meta(soup, "article:published_time", "og:updated_time", "datePublished")

        tags = self._node_texts(soup, self.sel.get("detail.tags"))
        if not tags:
            raw_kw = self._meta(soup, "keywords", "article:tag")
            tags = [t for t in re.split(r"[,，、|]", raw_kw) if t.strip()]
        if not tags and ld.get("keywords"):
            keys = ld["keywords"]
            tags = keys if isinstance(keys, list) else re.split(r"[,，、|]", str(keys))

        cat_name = self._node_text(soup, self.sel.get("detail.category")) or category

        # 7) 媒体
        media = self._collect_media(content_node, url)
        cover = self._meta(soup, "og:image")
        if cover:
            cover_url = canonical_url(absolute_url(url, cover))
            if cover_url and all(m.url != cover_url for m in media):
                media.insert(0, MediaItem(kind=MediaKind.IMAGE, url=cover_url))
        media.extend(embeds)
        media = self._dedupe_media(media)[: self.max_media]

        content_html = self._sanitize_html(content_node, url)

        return Resource(
            url=url,
            resource_id=md5_id(url),
            title=title,
            summary=truncate(summary, 500),
            author=truncate(author, 100),
            category=clean_inline(cat_name),
            tags=tags[:20],
            published_at=parse_datetime(date_raw),
            content_text=content_text,
            content_html=content_html,
            media=media,
            status=Status.DONE,
            content_hash=short_hash(content_text + title, 32),
        )

    # ------------------------------------------------------------ 内容定位
    def _pick_content(self, soup: BeautifulSoup) -> Tag | None:
        candidates = _as_list(self.sel.get("detail.content"))
        best: Tag | None = None
        best_len = 0
        for selector in candidates:
            try:
                nodes = soup.select(selector)
            except Exception as exc:
                self.log.warning("正文选择器无效「%s」：%s", selector, exc)
                continue
            for node in nodes:
                length = text_length(node.get_text(" "))
                if length > best_len:
                    best, best_len = node, length
        if best is not None:
            return best

        # 兜底：常见容器名
        for selector in ("article", "div#content", "div.content", "div.post-content", "main"):
            node = soup.select_one(selector)
            if node is not None and text_length(node.get_text(" ")) > 50:
                self.log.debug("正文使用兜底选择器：%s", selector)
                return node
        return soup.body if soup.body is not None and text_length(soup.body.get_text(" ")) > 50 else None

    # ------------------------------------------------------------ 文本
    def _block_text(self, node: Tag) -> str:
        """块级标签换行、行内标签空格，避免把一句话拆成好几行。

        用哨兵字符标记块边界，先把源码里的排版换行压平，再还原块边界，
        否则 HTML 里为了好看加的缩进换行会被当成段落分隔。
        """
        mark = "\x00"
        for br in node.find_all("br"):
            br.replace_with(mark)
        for block in node.find_all(_BLOCK_TAGS):
            block.insert_after(mark)
        text = node.get_text(" ")
        text = text.replace("\r", " ").replace("\n", " ")
        return text.replace(mark, "\n")

    # ------------------------------------------------------------ 降噪
    def _strip_noise(self, root: Tag, selectors_only: bool = False) -> None:
        for selector in self.remove_selectors:
            try:
                for node in root.select(selector):
                    node.decompose()
            except Exception:
                continue
        if selectors_only:
            return

        for node in list(root.find_all(True)):
            try:
                if node.decomposed:
                    continue
                if self._is_hidden(node) or self._is_ad_node(node):
                    node.decompose()
            except Exception:
                continue

        # 清理注释与空标签
        for comment in root.find_all(string=lambda s: isinstance(s, Comment)):
            comment.extract()
        for node in list(root.find_all(["p", "div", "span", "section", "li"])):
            if not node.get_text(strip=True) and not node.find(["img", "video", "source"]):
                node.decompose()

    def _is_hidden(self, node: Tag) -> bool:
        if node.has_attr("hidden") or str(node.get("aria-hidden", "")).lower() == "true":
            return True
        style = str(node.get("style", "")).replace(" ", "").lower()
        return "display:none" in style or "visibility:hidden" in style

    def _is_ad_node(self, node: Tag) -> bool:
        attrs: list[str] = []
        attrs.extend(node.get("class") or [])
        if node.get("id"):
            attrs.append(str(node["id"]))
        for value in attrs:
            if _AD_ATTR.search(str(value)):
                return True
        return False

    def _filter_ad_lines(self, text: str) -> str:
        if not self.ad_keywords or not text:
            return text
        kept = []
        for line in text.split("\n"):
            if len(line) < 200 and any(k in line for k in self.ad_keywords):
                continue
            kept.append(line)
        return "\n".join(kept)

    # ------------------------------------------------------------ 媒体
    def _collect_media(self, content: Tag, page_url: str) -> list[MediaItem]:
        found: list[MediaItem] = []

        for img in content.find_all("img"):
            src = self._img_src(img, page_url)
            if src:
                found.append(MediaItem(kind=MediaKind.IMAGE, url=canonical_url(src)))

        for video in content.find_all(["video", "audio"]):
            src = video.get("src") or ""
            if not src:
                source = video.find("source")
                src = source.get("src") if source is not None else ""
            if src:
                found.append(MediaItem(kind=MediaKind.VIDEO,
                                       url=canonical_url(absolute_url(page_url, src))))

        for a in content.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            if not href:
                continue
            kind = guess_media_kind(href, self.file_exts, self.image_exts)
            if not kind and a.get("data-file") is not None:
                kind = MediaKind.FILE
            if kind:
                found.append(MediaItem(kind=kind, url=canonical_url(href)))

        return self._dedupe_media(found)

    def _collect_embeds(self, content: Tag, page_url: str) -> list[MediaItem]:
        found: list[MediaItem] = []
        for iframe in content.find_all("iframe"):
            src = absolute_url(page_url, iframe.get("src") or iframe.get("data-src"))
            if not src:
                continue
            host = (urlsplit(src).hostname or "").lower()
            if self.embed_domains and not any(host.endswith(d) for d in self.embed_domains):
                continue
            found.append(MediaItem(kind=MediaKind.EMBED, url=canonical_url(src)))
        return found

    def _dedupe_media(self, items: list[MediaItem]) -> list[MediaItem]:
        seen: set[str] = set()
        out: list[MediaItem] = []
        for item in items:
            if not item.url or item.url in seen:
                continue
            seen.add(item.url)
            out.append(item)
        return out

    def _img_src(self, img: Tag, page_url: str) -> str:
        for attr in ("src", "data-src", "data-original", "data-lazy-src", "data-echo"):
            value = img.get(attr)
            if value and not str(value).startswith("data:"):
                url = absolute_url(page_url, str(value))
                if url:
                    return url
        srcset = img.get("srcset")
        if srcset:
            first = str(srcset).split(",")[0].strip().split(" ")[0]
            return absolute_url(page_url, first)
        return ""

    # ------------------------------------------------------------ HTML 清洗
    def _sanitize_html(self, content: Tag, page_url: str) -> str:
        fragment = BeautifulSoup(str(content), "lxml")

        for tag in fragment.find_all(True):
            try:
                # 懒加载图转正
                if tag.name == "img":
                    src = self._img_src(tag, page_url)
                    if src:
                        tag["src"] = src
                if tag.name == "a" and tag.get("href"):
                    href = absolute_url(page_url, tag["href"])
                    if href:
                        tag["href"] = href
                        tag["rel"] = "noopener noreferrer"
                for attr in list(tag.attrs):
                    low = attr.lower()
                    if low.startswith("on") or low in ("style", "class", "id", "srcset", "data-src"):
                        del tag[attr]
            except Exception:
                continue

        html = str(fragment.body.decode_contents()) if fragment.body is not None else str(fragment)
        html = re.sub(r"\n{3,}", "\n\n", html)
        if len(html) > self.max_content_chars:
            html = html[: self.max_content_chars] + "\n<!-- truncated -->"
        return html

    # ------------------------------------------------------------ 兜底读取
    def _soup(self, html: str) -> BeautifulSoup:
        try:
            return BeautifulSoup(html or "", "lxml")
        except Exception:  # pragma: no cover - lxml 缺失时退化
            return BeautifulSoup(html or "", "html.parser")

    def _node_text(self, root, selector) -> str:
        selector = str(selector or "").strip()
        if not selector:
            return ""
        try:
            node = root.select_one(selector)
        except Exception:
            return ""
        if node is None:
            return ""
        return clean_inline(node.get_text(" "))

    def _node_texts(self, root, selector) -> list[str]:
        selector = str(selector or "").strip()
        if not selector:
            return []
        try:
            nodes = root.select(selector)
        except Exception:
            return []
        out = []
        for node in nodes:
            text = clean_inline(node.get_text(" ")).strip("#,，、 ")
            if text:
                out.append(text)
        return out

    def _node_attr(self, root, selector, attr: str) -> str:
        selector = str(selector or "").strip()
        if not selector or not attr:
            return ""
        try:
            node = root.select_one(selector)
        except Exception:
            return ""
        if node is None:
            return ""
        return clean_inline(node.get(attr, ""))

    def _meta(self, soup: BeautifulSoup, *names: str) -> str:
        for name in names:
            node = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
            if node is not None and node.get("content"):
                return clean_inline(node["content"])
        return ""

    def _read_jsonld(self, soup: BeautifulSoup) -> dict:
        """从 JSON-LD 里捞标题/时间/作者，作为结构化兜底。"""
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            raw = script.string or script.get_text() or ""
            if not raw.strip():
                continue
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            for obj in self._walk_jsonld(data):
                if not isinstance(obj, dict):
                    continue
                author = obj.get("author")
                if isinstance(author, dict):
                    author = author.get("name")
                elif isinstance(author, list) and author:
                    first = author[0]
                    author = first.get("name") if isinstance(first, dict) else first
                out = {
                    "headline": obj.get("headline") or obj.get("name") or "",
                    "description": obj.get("description") or "",
                    "datePublished": obj.get("datePublished") or obj.get("dateCreated") or "",
                    "author": author or "",
                    "keywords": obj.get("keywords") or "",
                }
                if any(out.values()):
                    return out
        return {}

    def _walk_jsonld(self, data):
        if isinstance(data, list):
            for item in data:
                yield from self._walk_jsonld(item)
        elif isinstance(data, dict):
            yield data
            graph = data.get("@graph")
            if isinstance(graph, list):
                for item in graph:
                    yield from self._walk_jsonld(item)
