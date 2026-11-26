"""解析层单元测试：广告过滤、字段兜底、媒体抽取。"""

from __future__ import annotations

import pytest

from crawler.config import load_config
from crawler.exceptions import ParseError
from crawler.parser import Parser
from crawler.models import MediaKind

CONFIG = "config/config.yaml"
SELECTORS = "config/selectors.yaml"


@pytest.fixture(scope="module")
def parser():
    cfg, sel = load_config(CONFIG, SELECTORS)
    return Parser(sel, "https://demo.test", cfg)


LISTING_HTML = """
<html><body>
<div class="list">
  <div class="card">
    <a class="card-title" href="/resource/a">标题 A</a>
    <p class="card-desc">简介 A</p>
    <img class="card-cover" data-src="/img/a.jpg">
    <span class="card-date">2025-03-01</span>
  </div>
  <div class="card">
    <a class="card-title" href="/resource/b">标题 B</a>
    <p class="card-desc">简介 B</p>
  </div>
  <div class="card"><a class="card-title" href="/resource/a">重复 A</a></div>
</div>
<a class="next-page" href="/category/tech/page/2">下一页</a>
</body></html>
"""

DETAIL_HTML = """
<html><head>
<meta property="og:title" content="OG 标题">
<meta property="og:description" content="OG 简介">
<meta name="keywords" content="标签A, 标签B">
</head><body>
<h1 class="article-title">页面标题</h1>
<div class="article-summary">列表摘要</div>
<time class="pub-time" datetime="2025-03-04T10:20:30"></time>
<span class="author-name">作者甲</span>
<a class="cat-link" href="/c/1">技术文档</a>
<div class="tag-list"><a>标签C</a><a>标签D</a></div>
<div class="article-content">
  <p>第一段正文，包含一些内容。</p>
  <div class="ad-block">这是广告，应该被删除</div>
  <p>第二段正文，<a href="/download/manual.pdf">附件 PDF</a>。</p>
  <p><img data-src="/img/lazy.jpg" src="data:image/gif;base64,xxx"></p>
  <div class="recommend">推荐模块，应该被删除</div>
  <p>点击下载APP，体验更好</p>
  <video><source src="/media/clip.mp4"></video>
  <iframe src="https://player.example.com/embed/1"></iframe>
  <script>console.log(1)</script>
</div>
</body></html>
"""


def test_listing_parse_and_dedupe(parser):
    result = parser.parse_listing(LISTING_HTML, "https://demo.test/category/tech/page/1")
    assert len(result.items) == 2
    assert result.items[0].url == "https://demo.test/resource/a"
    assert result.items[0].title == "标题 A"
    assert result.items[0].published_at == "2025-03-01T00:00:00"
    assert result.items[0].cover == "https://demo.test/img/a.jpg"
    assert result.has_next is True
    assert result.next_url == "https://demo.test/category/tech/page/2"


def test_listing_empty(parser):
    result = parser.parse_listing("<html><body><div class='empty-tip'>空</div></body></html>",
                                  "https://demo.test/category/tech/page/9")
    assert len(result.items) == 0
    assert result.has_next is False


def test_detail_fields_and_ad_filter(parser):
    res = parser.parse_detail(DETAIL_HTML, "https://demo.test/resource/a", category="技术文档")
    assert res.title == "页面标题"
    assert res.author == "作者甲"
    assert res.published_at == "2025-03-04T10:20:30"
    assert res.tags == ["标签C", "标签D"]
    assert res.category == "技术文档"
    assert "第一段正文" in res.content_text
    assert "第二段正文" in res.content_text
    assert "广告" not in res.content_text
    assert "推荐模块" not in res.content_text
    assert "点击下载APP" not in res.content_text
    assert "script" not in res.content_html.lower()
    assert res.content_hash


def test_detail_media_extraction(parser):
    res = parser.parse_detail(DETAIL_HTML, "https://demo.test/resource/a")
    kinds = {m.kind for m in res.media}
    urls = {m.url for m in res.media}
    assert MediaKind.IMAGE in kinds
    assert MediaKind.FILE in kinds
    assert MediaKind.VIDEO in kinds
    assert MediaKind.EMBED in kinds
    assert "https://demo.test/img/lazy.jpg" in urls
    assert "https://demo.test/download/manual.pdf" in urls


def test_detail_title_fallback_to_og(parser):
    html = DETAIL_HTML.replace('<h1 class="article-title">页面标题</h1>', "")
    res = parser.parse_detail(html, "https://demo.test/resource/a")
    assert res.title == "OG 标题"


def test_detail_missing_content_raises(parser):
    with pytest.raises(ParseError):
        parser.parse_detail("<html><body><p>短</p></body></html>", "https://demo.test/x")


def test_relative_links_are_absolutized(parser):
    res = parser.parse_detail(DETAIL_HTML, "https://demo.test/resource/a")
    assert 'href="https://demo.test/download/manual.pdf"' in res.content_html
    assert 'src="https://demo.test/img/lazy.jpg"' in res.content_html
