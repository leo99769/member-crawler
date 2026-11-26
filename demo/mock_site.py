"""本地演示站点：登录 + 分类分页 + 详情 + 附件，全部用标准库实现。

它刻意包含了几种「真实站点会遇到的坏情况」，用来验证采集器的容错能力：
    * 需要登录才能看列表与详情
    * 第 2 页第 5 条详情返回 404（验证「失效」状态）
    * 技术分类第 1 页第 1 条第一次请求返回 429，重试后 200（验证重试）
    * 每页混入一条 /private/ 链接，被 robots.txt 禁止（验证合规跳过）
    * 详情里有广告 div、推荐模块、script、懒加载图片、广告文案段落
    * 有一条详情故意缺 h1 标题，只能靠 og:title 兜底
    * 有一条详情的时间只有文本没有 datetime 属性
"""

from __future__ import annotations

import html
import secrets
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

CATEGORIES = [
    ("tech", "技术文档"),
    ("design", "设计素材"),
    ("video", "视频教程"),
]
CATEGORY_NAMES = dict(CATEGORIES)

CSS = """
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;background:#f6f7f9;color:#222}
.wrap{max-width:860px;margin:0 auto;padding:24px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:16px;margin:12px 0}
.card-title{font-size:18px;color:#1a56db;text-decoration:none}
.card-desc{color:#555;margin:8px 0}
.card-cover{max-width:100%;border-radius:6px}
.card-date{color:#888;font-size:13px}
.pager{margin:24px 0}
.next-page{display:inline-block;padding:8px 16px;background:#1a56db;color:#fff;border-radius:6px;text-decoration:none}
.empty-tip{padding:32px;text-align:center;color:#888}
.article-title{font-size:26px;margin:8px 0}
.article-summary{color:#555;border-left:3px solid #1a56db;padding-left:12px}
.meta{color:#777;font-size:14px;margin:12px 0}
.tag-list a{display:inline-block;background:#eef2ff;color:#1a56db;padding:2px 8px;border-radius:10px;margin-right:6px;font-size:13px;text-decoration:none}
.article-content{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:20px;line-height:1.8}
.ad-block{background:#fff7ed;border:1px dashed #fb923c;padding:12px;color:#9a3412}
.recommend{background:#f0fdf4;border:1px dashed #4ade80;padding:12px}
"""

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 900 + b"\xff\xd9"
PDF = b"%PDF-1.4\n" + b"0" * 2048
ZIP = b"PK\x03\x04" + b"0" * 1024
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 900


class DemoServer:
    """可编程的本地演示站点。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 0,
                 pages: int = 4, per_page: int = 5, verbose: bool = False):
        self.host = host
        self.port = port
        self.pages = pages
        self.per_page = per_page
        self.verbose = verbose
        self.csrf = secrets.token_hex(8)
        self.sessions: set[str] = set()
        self.retried: set[str] = set()
        self.request_count = 0
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ 生命周期
    def start(self) -> str:
        app = self

        class Handler(_Handler):
            server_app = app

        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="demo-site", daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    # ------------------------------------------------------------ 数据生成
    def resource_ids(self) -> list[str]:
        return [f"r-{slug}-{page}-{idx}"
                for slug, _ in CATEGORIES
                for page in range(1, self.pages + 1)
                for idx in range(1, self.per_page + 1)]

    def valid_rid(self, rid: str) -> bool:
        parts = rid.split("-")
        if len(parts) != 4 or parts[0] != "r":
            return False
        slug, page, idx = parts[1], parts[2], parts[3]
        return (slug in CATEGORY_NAMES and page.isdigit() and idx.isdigit()
                and 1 <= int(page) <= self.pages and 1 <= int(idx) <= self.per_page)

    @staticmethod
    def is_missing(rid: str) -> bool:
        """每个分类第 2 页第 5 条 → 404。"""
        parts = rid.split("-")
        return len(parts) == 4 and parts[2] == "2" and parts[3] == "5"

    # ------------------------------------------------------------ 页面渲染
    def login_page(self, error: str = "") -> str:
        tip = f'<p style="color:#dc2626">{error}</p>' if error else ""
        return self._wrap("登录", f"""
<div class="wrap">
  <h1>请先登录</h1>
  <p>演示站点：账号 <code>demo</code> / 密码 <code>demo1234</code></p>
  {tip}
  <form method="post" action="/login">
    <input type="hidden" name="csrf_token" value="{self.csrf}">
    <p><label>账号 <input name="username" autocomplete="username"></label></p>
    <p><label>密码 <input type="password" name="password" autocomplete="current-password"></label></p>
    <p><button type="submit">登录</button></p>
  </form>
</div>""")

    def account_page(self) -> str:
        return self._wrap("会员中心", """
<div class="wrap">
  <h1>会员中心</h1>
  <p>你已登录，以下是可访问的分类：</p>
  <ul>
    <li><a href="/category/tech/page/1">技术文档</a></li>
    <li><a href="/category/design/page/1">设计素材</a></li>
    <li><a href="/category/video/page/1">视频教程</a></li>
  </ul>
</div>""")

    def listing_page(self, slug: str, page: int) -> str:
        name = CATEGORY_NAMES[slug]
        if page > self.pages:
            cards = '<div class="empty-tip">暂无内容</div>'
            pager = ""
        else:
            cards = "".join(self._card(slug, page, idx) for idx in range(1, self.per_page + 1))
            if page == 1:
                cards += (f'<div class="card"><a class="card-title" '
                          f'href="/private/hidden-{slug}">内部资料（robots 禁止）</a>'
                          f'<p class="card-desc">此链接用于验证 robots.txt 合规跳过</p></div>')
            pager = (f'<div class="pager"><a class="next-page" '
                     f'href="/category/{slug}/page/{page + 1}">下一页</a></div>')

        return self._wrap(f"{name} 第 {page} 页", f"""
<div class="wrap">
  <h1>{name} · 第 {page} 页</h1>
  <div class="list">{cards}</div>
  {pager}
</div>""")

    def _card(self, slug: str, page: int, idx: int) -> str:
        rid = f"r-{slug}-{page}-{idx}"
        n = (page - 1) * self.per_page + idx
        date = self._date(n).strftime("%Y-%m-%d")
        return f"""
<div class="card">
  <a class="card-title" href="/resource/{rid}">{CATEGORY_NAMES[slug]}示例资源 {n:02d}</a>
  <p class="card-desc">这是 {CATEGORY_NAMES[slug]} 分类下的第 {n} 条演示资源，仅用于本地采集验证。</p>
  <img class="card-cover" src="/static/img/{rid}-cover.jpg" alt="封面">
  <span class="card-date">{date}</span>
</div>"""

    def search_page(self, keyword: str, page: int, per_page: int = 5) -> str:
        """按关键词过滤演示资源，用于验证关键词模式。"""
        keyword = (keyword or "").strip()
        matches = []
        if keyword:
            needle = keyword.lower()
            for slug, name in CATEGORIES:
                for p in range(1, self.pages + 1):
                    for idx in range(1, self.per_page + 1):
                        n = (p - 1) * self.per_page + idx
                        title = f"{name}示例资源 {n:02d}"
                        if needle in f"{title} {name} {slug}".lower():
                            matches.append((slug, p, idx, n, name, title))

        total = len(matches)
        start = max(0, (page - 1) * per_page)
        chunk = matches[start:start + per_page]

        if chunk:
            cards = "".join(self._search_card(slug, p, idx, n, name, title)
                            for slug, p, idx, n, name, title in chunk)
        else:
            cards = '<div class="empty-tip">没有找到相关内容</div>'

        pager = ""
        if start + per_page < total:
            pager = (f'<div class="pager"><a class="next-page" '
                     f'href="/search?q={quote(keyword)}&amp;page={page + 1}">下一页</a></div>')

        return self._wrap(f"搜索 {keyword}", f"""
<div class="wrap">
  <h1>搜索：{html.escape(keyword)}</h1>
  <p class="card-desc">共 {total} 条结果，第 {page} 页</p>
  <div class="list">{cards}</div>
  {pager}
</div>""")

    def _search_card(self, slug: str, page: int, idx: int, n: int,
                     name: str, title: str) -> str:
        rid = f"r-{slug}-{page}-{idx}"
        date = self._date(n).strftime("%Y-%m-%d")
        return f"""
<div class="search-result">
  <a class="result-title" href="/resource/{rid}">{title}</a>
  <p class="result-desc">这是 {name} 分类下的第 {n} 条演示资源，命中关键词。</p>
  <span class="result-date">{date}</span>
</div>"""

    def detail_page(self, rid: str) -> str:
        parts = rid.split("-")
        slug, page, idx = parts[1], int(parts[2]), int(parts[3])
        name = CATEGORY_NAMES[slug]
        n = (page - 1) * self.per_page + idx
        published = self._date(n)
        author = ["张三", "李四", "王五"][n % 3]
        tags = ["示例", name, f"标签{n % 5}"]

        # 故意缺 h1，只能靠 og:title 兜底
        title_html = "" if rid == "r-design-3-2" else \
            f'<h1 class="article-title">{name}示例资源 {n:02d}</h1>'

        # 故意只给文本时间，没有 datetime 属性
        if rid == "r-video-2-3":
            time_html = f'<time class="pub-time">{published.strftime("%Y-%m-%d %H:%M")}</time>'
        else:
            time_html = (f'<time class="pub-time" datetime="{published.isoformat()}">'
                         f'{published.strftime("%Y-%m-%d")}</time>')

        tag_html = "".join(f'<a href="/tag/{html.escape(t)}">{html.escape(t)}</a>' for t in tags)
        summary = f"这是 {name} 分类下的第 {n} 条演示资源，包含图片、附件与内嵌视频。"

        return self._wrap(f"{name}示例资源 {n:02d}", f"""<div class="wrap">
  <div class="meta">
    <a class="cat-link" href="/category/{slug}/page/1">{name}</a>
    {time_html}
    <span class="author-name">{author}</span>
  </div>
  {title_html}
  <div class="article-summary">{summary}</div>
  <div class="tag-list">{tag_html}</div>

  <div class="article-content">
    <p>本资源属于「{name}」分类，编号 {rid}。这一段用于验证正文抽取、空白归一与段落顺序。</p>
    <p>第二段包含中文标点、English words、数字 12345，以及&nbsp;不换行空格，用来测试清洗逻辑。</p>
    <div class="ad-block">广告：扫码关注公众号，领取限时优惠（这一段应被过滤）</div>
    <p>第三段正文。下方是两张图片，其中一张使用 data-src 懒加载。</p>
    <p>
      <img src="/static/img/{rid}-a.jpg" alt="示意图 A">
      <img data-src="/static/img/{rid}-b.jpg" alt="示意图 B">
    </p>
    <p>附件下载：
      <a href="/download/{rid}.pdf">PDF 说明文档</a>
      <a href="/download/{rid}.zip">ZIP 素材包</a>
    </p>
    <div class="recommend">推荐阅读：其它相关内容（这一段应被过滤）</div>
    <p>点击下载APP，体验更好的阅读效果（这一行应被广告关键词过滤）。</p>
    <video controls poster="/static/img/{rid}-cover.jpg">
      <source src="/media/{rid}.mp4" type="video/mp4">
    </video>
    <iframe src="https://player.example.com/embed/{rid}" width="640" height="360"></iframe>
    <script>console.log("tracking");</script>
  </div>
</div>""", og_image=f"/static/img/{rid}-a.jpg")

    def _wrap(self, title: str, body: str,
              og_image: str = "/static/img/cover-default.jpg") -> str:
        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{html.escape(title)} - 演示站点</title>
<meta property="og:title" content="{html.escape(title)}">
<meta property="og:description" content="本地演示站点的资源详情页">
<meta property="og:image" content="{og_image}">
<meta name="author" content="演示站点">
<style>{CSS}</style>
</head><body>{body}</body></html>"""

    @staticmethod
    def _date(n: int) -> datetime:
        return datetime(2025, 1, 1, 9, 30) + timedelta(days=n * 3, hours=n % 7)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DemoSite/1.0"
    server_app: DemoServer

    # ------------------------------------------------------------ 基础
    @property
    def app(self) -> DemoServer:
        return self.server_app

    def log_message(self, fmt, *args):  # 安静一点
        if self.app.verbose:
            super().log_message(fmt, *args)

    def do_GET(self):
        self._route_get()

    def do_POST(self):
        self._route_post()

    def _send(self, status: int, body: str = "", ctype: str = "text/html; charset=utf-8",
              headers: dict | None = None, raw: bytes | None = None) -> None:
        payload = raw if raw is not None else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _redirect(self, location: str, cookie: str = "") -> None:
        self.send_response(302)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        out: dict[str, str] = {}
        for part in raw.split(";"):
            if "=" in part:
                key, _, value = part.partition("=")
                out[key.strip()] = value.strip()
        return out

    def _auth_ok(self) -> bool:
        sid = self._cookies().get("sid", "")
        if not sid:
            return False
        with self.app._lock:
            return sid in self.app.sessions

    # ------------------------------------------------------------ GET
    def _route_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        with self.app._lock:
            self.app.request_count += 1

        if path == "/robots.txt":
            body = ("User-agent: *\n"
                    "Disallow: /private/\n"
                    "Crawl-delay: 0\n"
                    "Allow: /\n")
            self._send(200, body, "text/plain; charset=utf-8")
            return

        if path == "/login":
            self._send(200, self.app.login_page())
            return

        if path == "/":
            self._redirect("/account" if self._auth_ok() else "/login")
            return

        if path == "/account":
            if not self._auth_ok():
                self._redirect("/login")
                return
            self._send(200, self.app.account_page())
            return

        if path == "/search":
            if not self._auth_ok():
                self._redirect("/login")
                return
            query = parse_qs(parsed.query)
            keyword = (query.get("q") or [""])[0]
            try:
                page_no = max(1, int((query.get("page") or ["1"])[0]))
            except ValueError:
                page_no = 1
            self._send(200, self.app.search_page(keyword, page_no))
            return

        if path.startswith("/category/"):
            if not self._auth_ok():
                self._redirect("/login")
                return
            segments = path.strip("/").split("/")
            if len(segments) != 4 or segments[0] != "category" or segments[2] != "page":
                self._send(404, "<h1>404</h1>")
                return
            slug = segments[1]
            if slug not in CATEGORY_NAMES or not segments[3].isdigit():
                self._send(404, "<h1>404</h1>")
                return
            self._send(200, self.app.listing_page(slug, int(segments[3])))
            return

        if path.startswith("/resource/"):
            if not self._auth_ok():
                self._redirect("/login")
                return
            rid = path.rsplit("/", 1)[-1]
            if not self.app.valid_rid(rid) or self.app.is_missing(rid):
                self._send(404, "<h1>404 资源不存在或已下架</h1>")
                return
            # 429 一次，验证重试
            with self.app._lock:
                needs_429 = rid == "r-tech-1-1" and rid not in self.app.retried
                if needs_429:
                    self.app.retried.add(rid)
            if needs_429:
                self._send(429, "<h1>请求过于频繁</h1>", headers={"Retry-After": "1"})
                return
            self._send(200, self.app.detail_page(rid))
            return

        if path.startswith("/private/"):
            self._send(200, "<h1>内部资料</h1><p>robots.txt 已禁止抓取此目录。</p>")
            return

        if path.startswith("/static/img/"):
            self._send(200, "", "image/jpeg", raw=JPEG)
            return

        if path.startswith("/download/"):
            name = path.rsplit("/", 1)[-1]
            if name.endswith(".pdf"):
                self._send(200, "", "application/pdf", raw=PDF)
            elif name.endswith(".zip"):
                self._send(200, "", "application/zip", raw=ZIP)
            else:
                self._send(404, "<h1>404</h1>")
            return

        if path.startswith("/media/"):
            self._send(200, "", "video/mp4", raw=MP4)
            return

        self._send(404, "<h1>404</h1>")

    # ------------------------------------------------------------ POST
    def _route_post(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/login":
            self._send(404, "<h1>404</h1>")
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        form = parse_qs(raw)
        token = form.get("csrf_token", [""])[0]
        username = form.get("username", [""])[0]
        password = form.get("password", [""])[0]

        if token != self.app.csrf:
            self._send(200, self.app.login_page("页面已过期，请重试"))
            return
        if username != "demo" or password != "demo1234":
            self._send(200, self.app.login_page("用户名或密码错误"))
            return

        sid = secrets.token_hex(8)
        with self.app._lock:
            self.app.sessions.add(sid)
        self._redirect("/account", cookie=f"sid={sid}; Path=/; HttpOnly")


def serve(port: int = 0) -> DemoServer:
    """便捷函数：启动并返回服务器实例。"""
    server = DemoServer(port=port)
    server.start()
    return server
