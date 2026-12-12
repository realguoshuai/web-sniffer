from __future__ import annotations

import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.main import create_app
from backend.security import PinAuth, SSRFBlockedError, validate_public_url
from backend.ytdlp_engine import _build_presets

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
LARGE_PNG = TINY_PNG + b"\x00" * 4096
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x11" * 8192)
FAKE_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x00" * 1500)
FAKE_PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n" + (b" " * 1024)
FAKE_ZIP = b"PK\x03\x04" + (b"\x00" * 2048)
FAKE_TORRENT = b"d8:announce25:http://tracker.test/ann4:infod4:name4:teste" + (b" " * 256)
FAKE_GBK_TXT = "第一章 江湖初现\r\n风起云涌，少年仗剑行天下。\r\n".encode("gb18030")
SAMPLE_MAGNET = "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=DemoPack"
SAMPLE_M3U8 = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1920x1080\n"
    "1080p.m3u8\n"
)


class _MockSiteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/":
            html = (
                "<!doctype html><html><head><title>测试小众综合站</title></head><body>"
                '<video src="/media/demo.mp4" controls></video>'
                '<audio src="/media/bgm.mp3" controls></audio>'
                '<img src="/media/hd.png" width="600" height="400" />'
                '<img data-original="/media/lazy.png" width="800" height="600" />'
                '<img src="/media/pixel.png" width="1" height="1" />'
                '<a href="/files/report.pdf">年度报告 PDF</a>'
                '<a href="/files/bundle.zip">素材压缩包</a>'
                '<a href="/files/gbk_book.txt">GBK老小说.txt</a>'
                '<a href="/files/demo.torrent">种子文件</a>'
                f'<a href="{SAMPLE_MAGNET}">磁力资源</a>'
                '<iframe src="/embed"></iframe>'
                "<script>fetch('/media/master.m3u8'); fetch('/media/1080p.m3u8'); fetch('/beacon');</script>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/embed":
            html = (
                '<!doctype html><html><body>'
                '<img src="/media/iframe_pic.png" width="500" height="500" />'
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/protected":
            cookie = self.headers.get("Cookie", "")
            if "vip_demo=ok" not in cookie:
                self.send_response(403)
                self.end_headers()
                return
            html = (
                "<!doctype html><html><head><title>已登录资源页</title></head><body>"
                '<a href="/files/report.pdf">会员 PDF</a>'
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/media/demo.mp4":
            referer = self.headers.get("Referer", "")
            if "127.0.0.1" not in referer:
                self.send_response(403)
                self.end_headers()
                return
            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                spec = range_hdr[len("bytes="):].split(",")[0].strip()
                start_s, end_s = spec.split("-", 1)
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else len(FAKE_MP4) - 1
                end = min(end, len(FAKE_MP4) - 1)
                part = FAKE_MP4[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(FAKE_MP4)}")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(FAKE_MP4)))
            self.end_headers()
            self.wfile.write(FAKE_MP4)
            return

        if self.path == "/media/bgm.mp3":
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(FAKE_MP3)))
            self.end_headers()
            self.wfile.write(FAKE_MP3)
            return

        if self.path == "/files/report.pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(FAKE_PDF)))
            self.end_headers()
            self.wfile.write(FAKE_PDF)
            return

        if self.path == "/files/bundle.zip":
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="assets_pack.zip"')
            self.send_header("Content-Length", str(len(FAKE_ZIP)))
            self.end_headers()
            self.wfile.write(FAKE_ZIP)
            return

        if self.path == "/files/gbk_book.txt":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(FAKE_GBK_TXT)))
            self.end_headers()
            self.wfile.write(FAKE_GBK_TXT)
            return

        if self.path == "/files/demo.torrent":
            self.send_response(200)
            self.send_header("Content-Type", "application/x-bittorrent")
            self.send_header("Content-Length", str(len(FAKE_TORRENT)))
            self.end_headers()
            self.wfile.write(FAKE_TORRENT)
            return

        if self.path == "/novel/":
            # Legacy GBK novel TOC with a top reversed "最新章节" block before chronological chapters.
            gbk_html = (
                "<!doctype html><html><head><meta charset='gbk'>"
                "<title>雪中测试行_最新章节_笔趣阁</title></head><body>"
                "<h1>雪中测试行</h1>"
                '<div class="latest">'
                '<a href="/novel/ch3.html">第三章 终局</a>'
                '<a href="/novel/ch2.html">第二章 问剑</a>'
                "</div>"
                '<div class="list">'
                '<a href="/novel/ch1.html">第一章 初入江湖</a>'
                '<a href="/novel/ch2.html">第二章 问剑</a>'
                '<a href="/novel/ch3.html">第三章 终局</a>'
                "</div></body></html>"
            ).encode("gb18030")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=gbk")
            self.send_header("Content-Length", str(len(gbk_html)))
            self.end_headers()
            self.wfile.write(gbk_html)
            return

        if self.path in {"/novel/ch1.html", "/novel/ch2.html", "/novel/ch3.html"}:
            num = self.path[-6]
            ch_html = (
                f"<!doctype html><html><head><meta charset='gbk'><title>第{num}章</title></head><body>"
                f"<h1>第{num}章 正文标题</h1>"
                '<div id="content">'
                f"<p>这是第{num}章的第一段正文内容，用来测试中文GBK编码自动清洗与打包导出。</p>"
                f"<p>这是第{num}章的第二段精彩剧情，确保段落完整无乱码并且没有丢失任何文字。</p>"
                "<p>请记住本书首发域名：www.fake-ad.test</p>"
                "</div></body></html>"
            ).encode("gb18030")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=gbk")
            self.send_header("Content-Length", str(len(ch_html)))
            self.end_headers()
            self.wfile.write(ch_html)
            return

        if self.path == "/media/master.m3u8":
            body = SAMPLE_M3U8.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/media/1080p.m3u8":
            body = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:10.0,\nseg1.ts\n#EXTINF:15.5,\nseg2.ts\n#EXT-X-ENDLIST\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/beacon":
            body = b"01234567890"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/cf-block":
            html = b"<!doctype html><html><head><title>Just a moment...</title></head><body>Checking your browser...</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path in {"/media/hd.png", "/media/lazy.png", "/media/iframe_pic.png"}:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(LARGE_PNG)))
            self.end_headers()
            self.wfile.write(LARGE_PNG)
            return

        if self.path == "/media/pixel.png":
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(TINY_PNG)))
            self.end_headers()
            self.wfile.write(TINY_PNG)
            return

        if self.path == "/script-only":
            port = self.server.server_address[1]
            html = (
                "<!doctype html><html><head><title>脚本链接过滤测试</title></head><body>"
                "<script>"
                "const placeholder = 'https://example.com/fake-placeholder.mp4';"
                f"const dead = 'http://127.0.0.1:{port}/media/missing.mp4';"
                f"const fakeHtml = 'http://127.0.0.1:{port}/media/not_a_video.mp4';"
                f"play('http://127.0.0.1:{port}/media/demo.mp4');"
                "</script>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/media/not_a_video.mp4":
            body = b"<html><body>404 page wrapped in 200</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/ebook-page":
            html = (
                "<!doctype html><html><head><title>电子书详情页</title></head><body>"
                "<script>fetch('/assets/icons.ttf');</script>"
                '<a href="/dl/9988" class="btn-download">下载 PDF (电子书)</a>'
                '<a href="/dl/login-required" class="btn-download">需登录下载</a>'
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/assets/icons.ttf":
            body = b"\x00\x01\x00\x00" + b"\x00" * 4096
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/dl/9988":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="buffett_letters.pdf"')
            self.send_header("Content-Length", str(len(FAKE_PDF)))
            self.end_headers()
            self.wfile.write(FAKE_PDF)
            return

        if self.path == "/dl/login-required":
            body = b"<html><body>Please login to download</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/sitemap.txt":
            body = b"https://example.test/1.html\nhttps://example.test/2.html\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/mnovel/":
            html = (
                "<!doctype html><html><head><title>乱世客栈-笔趣阁</title></head><body>"
                "<h1>乱世客栈</h1>"
                '<a href="/sitemap.txt">SiteMap.txt</a>'
                '<a href="/mnovel/4.html">第4章 客栈爆满</a>'
                '<a href="/mnovel/3.html">第3章 开张</a>'
                '<a href="/mnovel/1/">全部章节目录</a>'
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/mnovel/1/":
            html = (
                "<!doctype html><html><head><title>乱世客栈章节列表</title></head><body>"
                "<h1>乱世客栈</h1>"
                "<select>"
                '<option value="/mnovel/1/">1 - 2章</option>'
                '<option value="/mnovel/2/">3 - 4章</option>'
                "</select>"
                "<ul>"
                """<li><a href="javascript:;" onclick="location.href='/mnovel/1.html'">第1章 黑店</a></li>"""
                """<li><a href="javascript:;" onclick="location.href='/mnovel/2.html'">第2章 系统</a></li>"""
                "</ul></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/mnovel/2/":
            html = (
                "<!doctype html><html><head><title>乱世客栈章节列表</title></head><body>"
                "<h1>乱世客栈</h1>"
                "<ul>"
                """<li><a href="javascript:;" onclick="location.href='/mnovel/3.html'">第3章 开张</a></li>"""
                """<li><a href="javascript:;" onclick="location.href='/mnovel/4.html'">第4章 客栈爆满</a></li>"""
                "</ul></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/mnovel/1.html":
            html = (
                "<!doctype html><html><head><title>第1章 黑店</title></head><body>"
                "<h1>第1章 黑店</h1>"
                '<div id="content">'
                "<p>第一章前半段精彩正文内容，少年推开客栈大门。</p>"
                "<p>若您看到此段落，代表章节内容加载失败，请关闭浏览器的阅读模式！</p>"
                "<p>本章未完，请点击下一章继续阅读！</p>"
                "</div>"
                """<a href="javascript:;" onclick="location.href='/mnovel/1_2.html'">下一章</a>"""
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/mnovel/1_2.html":
            html = (
                "<!doctype html><html><head><title>第1章 黑店</title></head><body>"
                "<h1>第1章 黑店</h1>"
                '<div id="content">'
                "<p>第一章后半段完整续页正文，风雪夜归人。</p>"
                "</div>"
                """<a href="javascript:;" onclick="location.href='/mnovel/2.html'">下一章</a>"""
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path in {"/mnovel/2.html", "/mnovel/3.html", "/mnovel/4.html"}:
            num = self.path[-6]
            html = (
                f"<!doctype html><html><head><title>第{num}章</title></head><body>"
                f"<h1>第{num}章</h1><div id='content'><p>这是第{num}章完整正文内容，用于验证分页目录抓取。</p></div>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/zhihu-403":
            # Bare httpx has no Sec-Fetch-Mode header -> simulate Zhihu HTTP 403; real Chromium sends Sec-Fetch-Mode.
            if not self.headers.get("Sec-Fetch-Mode"):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            html = (
                "<!doctype html><html><head><title>DeepSeek 昇腾推理对比分析 - 知乎</title></head><body>"
                "<h1>DeepSeek 昇腾推理对比分析</h1>"
                '<a href="/question/123">查看全部 128 个回答</a>'
                '<a href="/question/123/more">展开全部</a>'
                '<article class="Post-RichText">'
                "<p>这是一篇深度技术长文回答，详细对比了推理吞吐、显存带宽与算子优化细节。</p>"
                "<p>即便源站对裸 HTTP 请求返回 403，通过浏览器渲染兜底也能完整提取正文并导出电子书。</p>"
                "</article></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/short-bili":
            self.send_response(302)
            self.send_header("Location", "/video/BV1demo123/")
            self.end_headers()
            return

        if self.path == "/video/BV1demo123/":
            html = b"<!doctype html><html><head><title>Bili Demo</title></head><body><h1>Demo</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        self.send_response(404)
        self.end_headers()


@pytest.fixture(scope="module")
def mock_site_url() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}/"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://example.com/a.mp4",
        "http://127.0.0.1:7860/api/health",
        "http://localhost/admin",
        "http://192.168.1.1/router",
        "http://10.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:8000/",
        "http://service.internal/secret",
    ],
)
def test_ssrf_blocks_forbidden_urls(bad_url: str) -> None:
    import asyncio

    with pytest.raises(SSRFBlockedError):
        asyncio.run(validate_public_url(bad_url, allow_private=False))


def test_pin_auth_and_rate_limit(tmp_path: Path) -> None:
    cfg = Settings(access_pin="secret99", session_secret="test-secret", temp_dir=tmp_path)
    auth = PinAuth(cfg)
    assert auth.enabled is True
    assert auth.verify_pin("wrong", "1.2.3.4") is False
    assert auth.verify_pin("secret99", "1.2.3.4") is True

    token = auth.create_session_token()
    assert auth.verify_session_token(token) is True
    assert auth.verify_session_token(token + "tampered") is False

    for _ in range(10):
        auth.verify_pin("bad", "9.9.9.9")
    assert auth.is_rate_limited("9.9.9.9") is True
    assert auth.verify_pin("secret99", "9.9.9.9") is False


def test_ytdlp_preset_builder() -> None:
    sample_info = {
        "extractor_key": "Youtube",
        "title": "Sample Video",
        "webpage_url": "https://www.youtube.com/watch?v=abc",
        "duration": 125,
        "thumbnail": "https://i.ytimg.com/vi/abc/maxresdefault.jpg",
        "formats": [
            {"format_id": "137", "vcodec": "avc1", "acodec": "none", "height": 1080, "width": 1920, "ext": "mp4", "tbr": 3500, "filesize": 50_000_000},
            {"format_id": "22", "vcodec": "avc1", "acodec": "mp4a", "height": 720, "width": 1280, "ext": "mp4", "protocol": "https", "url": "https://cdn.example.org/720.mp4", "tbr": 1500, "filesize": 20_000_000},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128, "filesize": 2_000_000},
        ],
    }
    res = _build_presets(sample_info, sample_info["webpage_url"])
    assert res is not None
    assert len(res.videos) == 2
    assert res.videos[0].height == 1080
    assert res.videos[0].ytdlp_format is not None  # Split DASH needs merge
    assert res.videos[1].height == 720
    assert res.videos[1].ytdlp_format is None  # Progressive MP4 direct
    assert len(res.audios) == 1
    assert len(res.images) == 1

    assert _build_presets({"extractor_key": "generic", "title": "x"}, "https://x.com") is None


def test_auth_endpoints_enforced(tmp_path: Path) -> None:
    cfg = Settings(access_pin="my-pin-2026", temp_dir=tmp_path, allow_private_urls=False)
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/auth/status").json() == {
            "pin_required": True,
            "authenticated": False,
        }
        assert client.post("/api/sniff", json={"url": "https://example.com"}).status_code == 401
        assert client.post("/api/screenshot", json={"url": "https://example.com"}).status_code == 401

        assert client.post("/api/auth/login", json={"pin": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"pin": "my-pin-2026"}).status_code == 200
        assert client.get("/api/auth/status").json()["authenticated"] is True

        assert client.post("/api/sniff", json={"url": "http://127.0.0.1:7860/"}).status_code == 400
        assert client.post("/api/screenshot", json={"url": "http://127.0.0.1:7860/"}).status_code == 400


def test_end_to_end_sniff_video_audio_files_and_zip(
    tmp_path: Path, mock_site_url: str
) -> None:
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        res = client.post("/api/sniff", json={"url": mock_site_url})
        assert res.status_code == 200, res.text
        data = res.json()

        assert data["page_title"] == "测试小众综合站"
        video_urls = {v["url"]: v for v in data["videos"]}
        audio_urls = {a["url"]: a for a in data["audios"]}
        image_urls = {i["url"]: i for i in data["images"]}
        file_urls = {f["url"]: f for f in data["files"]}

        mp4_url = f"{mock_site_url}media/demo.mp4"
        hls_url = f"{mock_site_url}media/master.m3u8"
        assert mp4_url in video_urls
        assert hls_url in video_urls
        assert video_urls[hls_url]["is_hls"] is True
        assert video_urls[hls_url]["requires_job"] is True
        assert video_urls[hls_url]["width"] == 1920

        # Audio sniffed & downloadable.
        mp3_url = f"{mock_site_url}media/bgm.mp3"
        assert mp3_url in audio_urls
        mp3_resp = client.get(f"/api/media/{audio_urls[mp3_url]['id']}?download=1")
        assert mp3_resp.status_code == 200
        assert mp3_resp.content == FAKE_MP3

        # PDF, ZIP, GBK TXT, Torrent, Magnet sniffed & direct_ok accuracy checked.
        pdf_url = f"{mock_site_url}files/report.pdf"
        zip_url = f"{mock_site_url}files/bundle.zip"
        txt_url = f"{mock_site_url}files/gbk_book.txt"
        tor_url = f"{mock_site_url}files/demo.torrent"
        assert pdf_url in file_urls
        assert zip_url in file_urls
        assert txt_url in file_urls
        assert tor_url in file_urls
        assert SAMPLE_MAGNET in file_urls
        assert file_urls[SAMPLE_MAGNET]["ext"] == "magnet"
        assert file_urls[pdf_url]["direct_ok"] is True
        assert video_urls[mp4_url]["direct_ok"] is False  # Referer-protected MP4 cannot direct-download

        # GBK TXT auto-transcoded to UTF-8 when ?utf8=1.
        utf8_txt = client.get(f"/api/media/{file_urls[txt_url]['id']}?utf8=1")
        assert utf8_txt.status_code == 200
        assert "江湖初现" in utf8_txt.content.decode("utf-8")

        assert file_urls[zip_url]["filename"] == "assets_pack.zip"
        pdf_resp = client.get(f"/api/media/{file_urls[pdf_url]['id']}")
        assert pdf_resp.status_code == 200
        assert pdf_resp.content == FAKE_PDF

        # Images including lazy & iframe.
        assert f"{mock_site_url}media/hd.png" in image_urls
        assert f"{mock_site_url}media/lazy.png" in image_urls
        assert f"{mock_site_url}media/iframe_pic.png" in image_urls

        # Range streaming on Referer-protected MP4.
        mp4_id = video_urls[mp4_url]["id"]
        range_resp = client.get(f"/api/media/{mp4_id}", headers={"Range": "bytes=0-15"})
        assert range_resp.status_code == 206
        assert range_resp.content == FAKE_MP4[:16]

        # Multi-image ZIP bundle.
        img_ids = [
            image_urls[f"{mock_site_url}media/hd.png"]["id"],
            image_urls[f"{mock_site_url}media/iframe_pic.png"]["id"],
        ]
        zip_resp = client.post("/api/zip", json={"media_ids": img_ids, "archive_name": "gallery"})
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(BytesIO(zip_resp.content)) as zf:
            assert len(zf.namelist()) == 2


def test_direct_file_fastpath_cookie_and_screenshot(
    tmp_path: Path, mock_site_url: str
) -> None:
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        # Direct PDF URL fast-path (no browser needed).
        direct_res = client.post("/api/sniff", json={"url": f"{mock_site_url}files/report.pdf"})
        assert direct_res.status_code == 200
        direct_data = direct_res.json()
        assert len(direct_data["files"]) == 1
        assert direct_data["files"][0]["source"] == "direct"
        assert direct_data["files"][0]["ext"] == "pdf"

        # Custom Cookie in-memory passthrough for user's own logged-in page.
        no_cookie = client.post("/api/sniff", json={"url": f"{mock_site_url}protected"})
        assert no_cookie.status_code == 200
        assert no_cookie.json()["files"] == []

        with_cookie = client.post(
            "/api/sniff",
            json={"url": f"{mock_site_url}protected", "custom_cookie": "vip_demo=ok"},
        )
        assert with_cookie.status_code == 200
        assert len(with_cookie.json()["files"]) == 1

        # Full-page JPEG screenshot.
        shot_res = client.post("/api/screenshot", json={"url": mock_site_url})
        assert shot_res.status_code == 200, shot_res.text
        shot = shot_res.json()
        assert shot["source"] == "screenshot"
        assert shot["mime"] == "image/jpeg"
        img_bytes = client.get(f"/api/media/{shot['id']}").content
        assert img_bytes.startswith(b"\xff\xd8\xff")


def test_script_extracted_dead_and_fake_videos_filtered(
    tmp_path: Path, mock_site_url: str
) -> None:
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        res = client.post("/api/sniff", json={"url": f"{mock_site_url}script-only"})
        assert res.status_code == 200, res.text
        videos = res.json()["videos"]
        urls = [v["url"] for v in videos]

        assert "https://example.com/fake-placeholder.mp4" not in urls
        assert f"{mock_site_url}media/missing.mp4" not in urls
        assert f"{mock_site_url}media/not_a_video.mp4" not in urls
        assert urls == [f"{mock_site_url}media/demo.mp4"]
        assert videos[0]["size"] == len(FAKE_MP4)


def test_novel_gbk_directory_crawl_txt_and_epub(
    tmp_path: Path, mock_site_url: str
) -> None:
    import time

    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        insp = client.post("/api/novel/inspect", json={"url": f"{mock_site_url}novel/"})
        assert insp.status_code == 200, insp.text
        data = insp.json()
        assert data["mode"] == "book"
        assert data["title"] == "雪中测试行"
        assert data["chapter_count"] == 3
        # Verify chronological ordering (Chapter 1 first despite reversed "最新章节" block at top).
        assert [c["title"] for c in data["chapters"]] == [
            "第一章 初入江湖",
            "第二章 问剑",
            "第三章 终局",
        ]

        novel_id = data["novel_id"]

        # Export UTF-8 TXT.
        txt_job = client.post(
            "/api/novel/jobs",
            json={"novel_id": novel_id, "start_index": 1, "end_index": 3, "format": "txt"},
        ).json()
        for _ in range(30):
            dl = client.get(f"/api/jobs/{txt_job['id']}/file?download=1")
            if dl.status_code == 200:
                break
            time.sleep(0.1)
        assert dl.status_code == 200
        text = dl.content.decode("utf-8")
        assert "雪中测试行" in text
        assert "第1章的第一段正文内容" in text
        assert "第3章的第二段精彩剧情" in text
        assert "fake-ad.test" not in text

        # Export Apple Books compliant EPUB 3.
        epub_job = client.post(
            "/api/novel/jobs",
            json={"novel_id": novel_id, "start_index": 1, "end_index": 2, "format": "epub"},
        ).json()
        for _ in range(30):
            edl = client.get(f"/api/jobs/{epub_job['id']}/file?download=1")
            if edl.status_code == 200:
                break
            time.sleep(0.1)
        assert edl.status_code == 200
        with zipfile.ZipFile(BytesIO(edl.content)) as zf:
            names = zf.namelist()
            assert names[0] == "mimetype"
            assert "META-INF/container.xml" in names
            assert "OEBPS/content.opf" in names
            assert "OEBPS/ch_0001.xhtml" in names
            assert "OEBPS/ch_0002.xhtml" in names
            assert "第1章的第一段正文内容" in zf.read("OEBPS/ch_0001.xhtml").decode("utf-8")


def test_font_assets_ignored_and_extensionless_download_detected(
    tmp_path: Path, mock_site_url: str
) -> None:
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        res = client.post("/api/sniff", json={"url": f"{mock_site_url}ebook-page"})
        assert res.status_code == 200, res.text
        files = res.json()["files"]
        urls = [f["url"] for f in files]

        assert f"{mock_site_url}assets/icons.ttf" not in urls
        assert f"{mock_site_url}dl/login-required" not in urls
        assert urls == [f"{mock_site_url}dl/9988"]
        assert files[0]["filename"] == "buffett_letters.pdf"
        assert files[0]["ext"] == "pdf"
        assert files[0]["size"] == len(FAKE_PDF)


def test_live_probe_regressions_beacon_hls_size_cf_warning_and_article_mode(
    tmp_path: Path, mock_site_url: str
) -> None:
    from backend.novel_engine import parse_novel_directory

    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        # 1. Beacon 11-byte octet-stream ignored & HLS playlist hides text size + inherits duration.
        res = client.post("/api/sniff", json={"url": mock_site_url})
        assert res.status_code == 200
        data = res.json()
        file_urls = [f["url"] for f in data["files"]]
        assert f"{mock_site_url}beacon" not in file_urls

        hls_master = next(v for v in data["videos"] if v["url"] == f"{mock_site_url}media/master.m3u8")
        assert hls_master["size"] == int((2_800_000 / 8.0) * 25.5)
        assert hls_master["size_estimated"] is True
        assert hls_master["duration"] == 25.5
        hls_sub = next(v for v in data["videos"] if v["url"] == f"{mock_site_url}media/1080p.m3u8")
        assert hls_sub["size"] is None

        # 2. Anti-bot interstitial page emits a clear warning.
        cf_res = client.post("/api/sniff", json={"url": f"{mock_site_url}cf-block"})
        assert cf_res.status_code == 200
        assert any("人机验证" in w or "反爬" in w for w in cf_res.json()["warnings"])

    # 3. Long article with many same-directory wiki links must stay `single`, not `book`.
    wiki_links = "".join(f'<a href="/wiki/Topic_{i}">相关词条{i}</a> ' for i in range(15))
    long_prose = "<p>" + ("这是一段很长的百科正文内容，用来模拟维基百科或博客文章的真实阅读段落。" * 35) + "</p>"
    article_html = (
        f"<html><head><title>傲慢与偏见 - 百科</title></head><body>"
        f"<h1>傲慢与偏见</h1><article>{long_prose}<div>{wiki_links}</div></article></body></html>"
    )
    parsed = parse_novel_directory(article_html, "https://wiki.example.org/wiki/Pride")
    assert parsed.mode == "single"


def test_mobile_novel_paginated_toc_onclick_subpages_and_sitemap_filtered(
    tmp_path: Path, mock_site_url: str
) -> None:
    import time

    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        # 1. Normal sniff filters out sitemap.txt and emits a novel_hint banner.
        sres = client.post("/api/sniff", json={"url": f"{mock_site_url}mnovel/"})
        assert sres.status_code == 200
        sdata = sres.json()
        assert all("sitemap.txt" not in f["url"].lower() for f in sdata["files"])
        assert sdata["novel_hint"] is not None
        assert sdata["novel_hint"]["title"] == "乱世客栈"

        # 2. Novel inspect follows "全部章节目录", parses onclick links, merges <option> pages.
        ires = client.post("/api/novel/inspect", json={"url": f"{mock_site_url}mnovel/"})
        assert ires.status_code == 200, ires.text
        idata = ires.json()
        assert idata["mode"] == "book"
        assert [c["title"] for c in idata["chapters"]] == [
            "第1章 黑店",
            "第2章 系统",
            "第3章 开张",
            "第4章 客栈爆满",
        ]

        # 3. Chapter crawl stitches 1.html + 1_2.html and strips anti-reader-mode junk.
        job = client.post(
            "/api/novel/jobs",
            json={"novel_id": idata["novel_id"], "start_index": 1, "end_index": 2, "format": "txt"},
        ).json()
        for _ in range(30):
            dl = client.get(f"/api/jobs/{job['id']}/file?download=1")
            if dl.status_code == 200:
                break
            time.sleep(0.1)
        assert dl.status_code == 200
        txt = dl.content.decode("utf-8")
        assert "第一章前半段精彩正文内容" in txt
        assert "第一章后半段完整续页正文" in txt
        assert "代表章节内容加载失败" not in txt
        assert "本章未完" not in txt


def test_desktop_launcher_points_cookie_file_next_to_exe(tmp_path: Path) -> None:
    import desktop_launcher as dl

    exe_dir = tmp_path / "SaveFlow"
    exe_dir.mkdir()
    resolved = dl._resolve_cookie_file(exe_dir)
    # Desktop build reads cookie.txt next to SaveFlow.exe — the user just drops the file there.
    assert resolved == exe_dir / "cookie.txt"


def test_desktop_launcher_env_profile_and_early_exit_lifecycle(tmp_path: Path) -> None:
    import desktop_launcher as dl

    # 1. _clean_browser_env strips PyInstaller exe_dir/_MEIPASS and Python vars from child browser env.
    exe_dir = tmp_path / "SaveFlow"
    meipass = exe_dir / "_internal"
    sys_dir = tmp_path / "System32"
    raw_env = {
        "PATH": f"{exe_dir};{meipass};{sys_dir}",
        "_MEIPASS2": str(meipass),
        "PYTHONHOME": str(meipass),
        "PYTHONPATH": str(exe_dir),
        "SYSTEMROOT": r"C:\Windows",
    }
    cleaned = dl._clean_browser_env(base_env=raw_env, exe_dir=exe_dir, meipass=meipass)
    assert "_MEIPASS2" not in cleaned
    assert "PYTHONHOME" not in cleaned
    assert "PYTHONPATH" not in cleaned
    assert str(sys_dir) in cleaned["PATH"]
    assert str(exe_dir) not in cleaned["PATH"]
    assert str(meipass) not in cleaned["PATH"]

    # 2. _resolve_profile_dir skips unwritable candidates (simulated via file collision) and falls back cleanly.
    blocked_local = tmp_path / "blocked_file"
    blocked_local.write_text("not a directory", encoding="utf-8")
    good_temp = tmp_path / "good_temp"
    good_temp.mkdir()
    chosen, fell_back = dl._resolve_profile_dir(
        local_app_data=str(blocked_local),
        temp_dir=str(good_temp),
        exe_dir=exe_dir,
    )
    assert chosen == good_temp / "SaveFlow-AppProfile"
    assert chosen.is_dir()
    assert fell_back is False

    # 3. DesktopSessionTracker must NOT shut down when app_proc exits early (Edge Startup Boost handoff).
    tracker = dl.DesktopSessionTracker(started_at=100.0)
    # Browser launcher PID exits 0.5s after launch before page connects -> must stay alive!
    assert tracker.should_shutdown(now=100.5, app_proc_alive=False, disconnect_grace_sec=4.0, startup_timeout_sec=25.0) is False
    # Page opens and establishes SSE heartbeat -> stays alive even though launcher PID is gone.
    tracker.connect()
    assert tracker.should_shutdown(now=130.0, app_proc_alive=False, disconnect_grace_sec=4.0, startup_timeout_sec=25.0) is False
    # Page refreshes (F5): disconnects briefly at t=131.0, must NOT shut down during 4s grace window.
    tracker.disconnect(now=131.0)
    assert tracker.should_shutdown(now=133.0, app_proc_alive=False, disconnect_grace_sec=4.0, startup_timeout_sec=25.0) is False
    # Reconnects after F5 -> stays alive.
    tracker.connect()
    assert tracker.should_shutdown(now=140.0, app_proc_alive=False, disconnect_grace_sec=4.0, startup_timeout_sec=25.0) is False
    # User closes window -> disconnects at t=141.0 -> shuts down cleanly after 4s grace period.
    tracker.disconnect(now=141.0)
    assert tracker.should_shutdown(now=145.1, app_proc_alive=False, disconnect_grace_sec=4.0, startup_timeout_sec=25.0) is True

    # 4. If no window ever connects and launcher PID is gone, shut down after startup_timeout_sec (no zombie).
    orphan = dl.DesktopSessionTracker(started_at=200.0)
    assert orphan.should_shutdown(now=224.0, app_proc_alive=False, startup_timeout_sec=25.0) is False
    assert orphan.should_shutdown(now=226.0, app_proc_alive=False, startup_timeout_sec=25.0) is True


def test_zhihu_not_misclassified_as_novel_and_403_falls_back_to_browser(
    tmp_path: Path, mock_site_url: str
) -> None:
    import time
    from backend.novel_engine import detect_novel_hint

    # 1. Q&A page with "查看全部 / 展开全部" links must NOT trigger the serial novel hint banner.
    qa_html = (
        "<html><head><title>某竞品可能是谁？ - 知乎</title></head><body>"
        "<h1>某竞品可能是谁？</h1>"
        '<a href="/question/123">查看全部 128 个回答</a>'
        '<a href="/question/123/expand">展开全部</a>'
        "<article><p>这是一篇普通问答正文内容，并非连载小说。</p></article>"
        "</body></html>"
    )
    assert detect_novel_hint(qa_html, "https://www.zhihu.com/question/123/answer/456") is None

    # 2. Sniffing /zhihu-403 yields no false novel_hint, while explicit /api/novel/inspect + export
    #    falls back to Playwright on HTTP 403 and exports clean TXT using cached rendered paragraphs.
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        sres = client.post("/api/sniff", json={"url": f"{mock_site_url}zhihu-403"})
        assert sres.status_code == 200
        assert sres.json()["novel_hint"] is None

        ires = client.post("/api/novel/inspect", json={"url": f"{mock_site_url}zhihu-403"})
        assert ires.status_code == 200, ires.text
        idata = ires.json()
        assert idata["mode"] == "single"
        assert "DeepSeek 昇腾推理对比分析" in idata["title"]

        job = client.post(
            "/api/novel/jobs",
            json={"novel_id": idata["novel_id"], "start_index": 1, "end_index": 1, "format": "txt"},
        ).json()
        for _ in range(30):
            dl = client.get(f"/api/jobs/{job['id']}/file?download=1")
            if dl.status_code == 200:
                break
            time.sleep(0.1)
        assert dl.status_code == 200
        txt = dl.content.decode("utf-8")
        assert "深度技术长文回答" in txt
        assert "浏览器渲染兜底" in txt


def test_shortlink_redirect_expands_before_ytdlp_probe_and_ignores_fawkes_zip(
    tmp_path: Path, mock_site_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.sniffer as sniffer_mod
    from backend.ytdlp_engine import YtDlpExtractedItem, YtDlpResult

    seen_urls: list[str] = []

    async def fake_probe(url: str, *, custom_cookie: str | None = None, timeout_seconds: float = 15.0):
        seen_urls.append(url)
        if "/video/BV1demo123/" in url:
            return YtDlpResult(
                extractor="BiliBili",
                title="短链展开测试视频",
                page_url=url,
                videos=[
                    YtDlpExtractedItem(
                        kind="video",
                        url=url,
                        page_url=url,
                        mime="video/mp4",
                        ext="mp4",
                        label="720p · BiliBili",
                        ytdlp_format="bestvideo[height<=720]+bestaudio/best",
                        size=5_000_000,
                        width=720,
                        height=720,
                        duration=60.0,
                    )
                ],
            )
        return None

    monkeypatch.setattr(sniffer_mod, "probe_with_ytdlp", fake_probe)

    # 1. Internal CDN config bundle zip must be ignored by classifier.
    assert (
        sniffer_mod._classify_response(
            "https://i0.hdslb.com/bfs/fawkes/config/prod/web_main_223_1796119125992.zip",
            "application/zip",
            "",
        )
        is None
    )

    # 2. 302 shortlink must expand to /video/BV1demo123/ before probe_with_ytdlp is called.
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200
        res = client.post("/api/sniff", json={"url": f"{mock_site_url}short-bili"})
        assert res.status_code == 200, res.text
        data = res.json()
        assert any("/video/BV1demo123/" in u for u in seen_urls), f"Expected expanded URL in {seen_urls}"
        assert len(data["videos"]) == 1
        assert data["videos"][0]["label"] == "720p · BiliBili"


def test_ytdlp_ffmpeg_location_resolves_bare_command_from_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import shutil
    import yt_dlp
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    import backend.job_manager as jm

    fake_bin_dir = tmp_path / "fakebin"
    fake_bin_dir.mkdir()
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    fake_ffmpeg = fake_bin_dir / exe_name
    fake_ffmpeg.write_bytes(b"")
    if os.name != "nt":
        fake_ffmpeg.chmod(0o755)

    monkeypatch.setenv("PATH", f"{fake_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    # _resolve_ytdlp_ffmpeg_location resolves bare "ffmpeg" to the absolute binary path on PATH.
    resolved_fake = jm._resolve_ytdlp_ffmpeg_location("ffmpeg")
    assert resolved_fake is not None
    assert Path(resolved_fake).resolve() == fake_ffmpeg.resolve()

    # Non-existent bare command returns None so yt-dlp isn't given a bogus path.
    assert jm._resolve_ytdlp_ffmpeg_location("definitely_nonexistent_ffmpeg_xyz") is None

    # Verify bare "ffmpeg" breaks yt-dlp detection, while resolved path passes path validation.
    broken_ydl = yt_dlp.YoutubeDL({"quiet": True, "ffmpeg_location": "ffmpeg"})
    assert FFmpegPostProcessor(broken_ydl).available is False

    real_ffmpeg = None
    try:
        import imageio_ffmpeg
        cand = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if cand.is_file():
            real_ffmpeg = cand
    except Exception:
        pass
    if real_ffmpeg is None:
        sys_ff = shutil.which("ffmpeg")
        if sys_ff and Path(sys_ff).resolve() != fake_ffmpeg.resolve():
            real_ffmpeg = Path(sys_ff)
    if real_ffmpeg is not None:
        fixed_ydl = yt_dlp.YoutubeDL({"quiet": True, "ffmpeg_location": jm._resolve_ytdlp_ffmpeg_location(str(real_ffmpeg))})
        assert FFmpegPostProcessor(fixed_ydl).available is True


def test_signed_download_token_allows_cookie_free_safari_handoff(
    tmp_path: Path, mock_site_url: str
) -> None:
    cfg = Settings(access_pin="pin-safari-2026", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as authed, TestClient(app) as external_safari:
        assert authed.post("/api/auth/login", json={"pin": "pin-safari-2026"}).status_code == 200
        sniff = authed.post("/api/sniff", json={"url": f"{mock_site_url}files/report.pdf"})
        assert sniff.status_code == 200
        media_id = sniff.json()["files"][0]["id"]

        # Unauthenticated external Safari gets 401 without dl_token.
        assert external_safari.get(f"/api/media/{media_id}?download=1").status_code == 401

        # Authed PWA mints a resource-scoped signed download token.
        tok_resp = authed.get(f"/api/download-token?resource_id={media_id}")
        assert tok_resp.status_code == 200
        dl_token = tok_resp.json()["token"]
        assert dl_token

        # External Safari downloads cleanly with dl_token (no cookies needed).
        dl_ok = external_safari.get(f"/api/media/{media_id}?download=1&dl_token={dl_token}")
        assert dl_ok.status_code == 200
        assert dl_ok.content == FAKE_PDF

        # Token bound to media_id cannot be reused for another resource or tampered with.
        assert external_safari.get(f"/api/media/{media_id}?download=1&dl_token={dl_token}x").status_code == 401
        wrong_tok = authed.get("/api/download-token?resource_id=other_id_123").json()["token"]
        assert external_safari.get(f"/api/media/{media_id}?download=1&dl_token={wrong_tok}").status_code == 401


def test_ytdlp_bitrate_size_estimation_when_filesize_missing() -> None:
    sample_info = {
        "extractor_key": "Twitter",
        "title": "Long X Video",
        "webpage_url": "https://x.com/demo/status/999",
        "duration": 600,
        "formats": [
            {"format_id": "hls-1", "vcodec": "avc1", "acodec": "mp4a", "height": 1080, "width": 1920, "ext": "mp4", "protocol": "m3u8_native", "tbr": 2400},
        ],
    }
    res = _build_presets(sample_info, sample_info["webpage_url"])
    assert res is not None
    assert len(res.videos) == 1
    assert res.videos[0].size == int((2400 * 1000 / 8) * 600)  # 180 MB
    assert res.videos[0].size_estimated is True


def test_range_requests_on_media_and_job_files(
    tmp_path: Path, mock_site_url: str
) -> None:
    import time

    cfg = Settings(access_pin="pin-range-2026", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin-range-2026"}).status_code == 200

        # 1) Proxied media Range probe (0-0) & slice (4-15)
        sniff = client.post("/api/sniff", json={"url": mock_site_url})
        assert sniff.status_code == 200
        mp4_item = next(v for v in sniff.json()["videos"] if v["url"].endswith("/media/demo.mp4"))

        probe = client.get(f"/api/media/{mp4_item['id']}", headers={"Range": "bytes=0-0"})
        assert probe.status_code == 206
        assert probe.headers.get("content-range") == f"bytes 0-0/{len(FAKE_MP4)}"
        assert probe.content == FAKE_MP4[:1]

        chunk = client.get(f"/api/media/{mp4_item['id']}", headers={"Range": "bytes=4-15"})
        assert chunk.status_code == 206
        assert chunk.headers.get("content-range") == f"bytes 4-15/{len(FAKE_MP4)}"
        assert chunk.content == FAKE_MP4[4:16]

        # 2) Completed job FileResponse Range probe (0-0) & slice (4-15)
        insp = client.post("/api/novel/inspect", json={"url": f"{mock_site_url}novel/"})
        assert insp.status_code == 200
        novel_id = insp.json()["novel_id"]
        txt_job = client.post(
            "/api/novel/jobs",
            json={"novel_id": novel_id, "start_index": 1, "end_index": 2, "format": "txt"},
        ).json()
        full_bytes = b""
        for _ in range(30):
            r = client.get(f"/api/jobs/{txt_job['id']}/file")
            if r.status_code == 200:
                full_bytes = r.content
                break
            time.sleep(0.1)
        assert len(full_bytes) > 20

        jprobe = client.get(
            f"/api/jobs/{txt_job['id']}/file", headers={"Range": "bytes=0-0"}
        )
        assert jprobe.status_code == 206
        assert jprobe.headers.get("content-range") == f"bytes 0-0/{len(full_bytes)}"
        assert jprobe.content == full_bytes[:1]

        jchunk = client.get(
            f"/api/jobs/{txt_job['id']}/file", headers={"Range": "bytes=4-15"}
        )
        assert jchunk.status_code == 206
        assert jchunk.headers.get("content-range") == f"bytes 4-15/{len(full_bytes)}"
        assert jchunk.content == full_bytes[4:16]


def test_hls_playlist_parsing_and_directives() -> None:
    from backend.media_service import _pick_master_variant_url, parse_hls_media_playlist

    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
        "low/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3200000,RESOLUTION=1920x1080\n"
        "high/index.m3u8\n"
    )
    best, sep_audio = _pick_master_variant_url(master, "https://cdn.example.com/v/master.m3u8")
    assert sep_audio is False
    assert best == "https://cdn.example.com/v/high/index.m3u8"

    master_sep = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a1",NAME="zh",URI="audio.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=2000000,AUDIO="a1"\n'
        "video.m3u8\n"
    )
    best2, sep_audio2 = _pick_master_variant_url(master_sep, "https://cdn.example.com/v/master.m3u8")
    assert sep_audio2 is True
    assert best2 is None

    encrypted_media = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="../keys/k.key",IV=0x00000000000000000000000000000001\n'
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:5.5,\n"
        "seg1.m4s\n"
        "#EXTINF:4.5,\n"
        "seg2.m4s\n"
    )
    parsed = parse_hls_media_playlist(encrypted_media, "https://cdn.example.com/v/high/index.m3u8")
    assert parsed is not None
    assert parsed.has_key is True
    assert parsed.has_map is True
    assert parsed.key_urls == {"https://cdn.example.com/v/keys/k.key": "key_0.key"}
    assert parsed.map_urls == {"https://cdn.example.com/v/high/init.mp4": "init_0.mp4"}
    assert [s.url for s in parsed.segments] == [
        "https://cdn.example.com/v/high/seg1.m4s",
        "https://cdn.example.com/v/high/seg2.m4s",
    ]
    joined = "\n".join(parsed.lines)
    assert 'URI="key_0.key"' in joined
    assert 'URI="init_0.mp4"' in joined
    assert "#EXT-X-ENDLIST" in joined

    # Unsupported BYTERANGE / SAMPLE-AES should return None to trigger direct ffmpeg fallback.
    byterange_pl = "#EXTM3U\n#EXT-X-BYTERANGE:1000@0\n#EXTINF:2.0,\nseg.ts\n"
    assert parse_hls_media_playlist(byterange_pl, "https://cdn.example.com/a.m3u8") is None


def test_hls_concurrent_remux_and_stream_mp4_e2e(tmp_path: Path) -> None:
    import http.server
    import shutil
    import socketserver
    import subprocess
    import threading
    import time

    ffmpeg_bin = None
    for cand in (
        Path(r"D:\Apps\save-flow\app\_internal\bin\ffmpeg.exe"),
        Path(shutil.which("ffmpeg") or ""),
    ):
        if cand.is_file():
            ffmpeg_bin = str(cand)
            break
    if not ffmpeg_bin:
        try:
            import imageio_ffmpeg

            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pytest.skip("No executable ffmpeg available for E2E HLS test")

    # 1. Generate a real 4-second HLS stream (master + variant + .ts segments).
    hls_root = tmp_path / "hls_src"
    hls_root.mkdir()
    variant_m3u8 = hls_root / "variant.m3u8"
    gen = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=160x120:d=4",
            "-f", "lavfi", "-i", "sine=f=440:d=4",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-hls_time", "1", "-hls_list_size", "0",
            "-f", "hls", str(variant_m3u8),
        ],
        capture_output=True,
    )
    assert gen.returncode == 0, gen.stderr.decode("utf-8", "ignore")[-300:]
    (hls_root / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1200000\nvariant.m3u8\n",
        encoding="utf-8",
    )

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(hls_root), **kwargs)

        def log_message(self, format: str, *args) -> None:
            pass

    class ReusableTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    httpd = ReusableTCPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        work_temp = tmp_path / "app_temp"
        work_temp.mkdir()
        cfg = Settings(
            access_pin="pin-hls-2026",
            temp_dir=work_temp,
            allow_private_urls=True,
            ffmpeg_bin=ffmpeg_bin,
        )
        app = create_app(cfg)
        master_url = f"http://127.0.0.1:{port}/master.m3u8"

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"pin": "pin-hls-2026"}).status_code == 200
            sniff = client.post("/api/sniff", json={"url": master_url})
            assert sniff.status_code == 200
            hls_video = sniff.json()["videos"][0]
            assert hls_video["is_hls"] is True

            # A) 24-way concurrent HLS pull + local lossless faststart MP4 remux job
            job_resp = client.post(
                "/api/jobs", json={"media_id": hls_video["id"], "kind": "hls_mp4"}
            )
            assert job_resp.status_code == 200
            job_id = job_resp.json()["id"]

            mp4_bytes = b""
            dl_headers: dict[str, str] = {}
            for _ in range(60):
                r = client.get(f"/api/jobs/{job_id}/file?download=1")
                if r.status_code == 200:
                    mp4_bytes = r.content
                    dl_headers = dict(r.headers)
                    break
                time.sleep(0.15)
            assert len(mp4_bytes) > 5000
            assert b"ftyp" in mp4_bytes[:64]
            # Standard progressive +faststart MP4 (non-fragmented) for iOS Files/Photos full duration.
            assert b"moov" in mp4_bytes[:65536]
            assert b"moof" not in mp4_bytes
            assert int(dl_headers.get("content-length", "0")) == len(mp4_bytes)
            assert dl_headers.get("accept-ranges") == "bytes"
            # Temporary segment dir must be cleaned up automatically.
            assert not (work_temp / f"hls_job_{job_id}").exists()

            # B) Signed dl_token handoff for Safari without cookies
            tok = client.get(
                f"/api/download-token?resource_id={job_id}"
            ).json()["token"]

        with TestClient(app) as safari_client:
            unauth = safari_client.get(f"/api/jobs/{job_id}/file?download=1")
            assert unauth.status_code == 401
            ok_resp = safari_client.get(
                f"/api/jobs/{job_id}/file?download=1&dl_token={tok}"
            )
            assert ok_resp.status_code == 200
            assert ok_resp.content == mp4_bytes
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_hls_concurrent_remux_discontinuity_and_aes128_faststart_mp4(tmp_path: Path) -> None:
    import http.server
    import secrets
    import shutil
    import socketserver
    import subprocess
    import threading
    import time

    ffmpeg_bin = None
    for cand in (
        Path(r"D:\Apps\save-flow\app\_internal\bin\ffmpeg.exe"),
        Path(shutil.which("ffmpeg") or ""),
    ):
        if cand.is_file():
            ffmpeg_bin = str(cand)
            break
    if not ffmpeg_bin:
        try:
            import imageio_ffmpeg

            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pytest.skip("No executable ffmpeg available for E2E HLS test")

    hls_root = tmp_path / "hls_adv"
    hls_root.mkdir()

    # 1) Plain 4s H.264+AAC HLS with 4 keyframes -> 4 segments
    base_m3u8 = hls_root / "base.m3u8"
    gen = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "25", "-keyint_min", "25", "-sc_threshold", "0",
            "-c:a", "aac",
            "-hls_time", "1", "-hls_list_size", "0",
            "-hls_segment_filename", str(hls_root / "seg_%03d.ts"),
            str(base_m3u8),
        ],
        capture_output=True,
    )
    assert gen.returncode == 0, gen.stderr.decode("utf-8", "ignore")[-300:]

    ts_files = sorted(hls_root.glob("seg_*.ts"))
    assert len(ts_files) >= 4
    raw_ts_bytes = sum(p.stat().st_size for p in ts_files)
    assert raw_ts_bytes > 80_000

    # 1a) Discontinuity + disguised .jpg segment playlist
    disc_lines: list[str] = []
    seg_idx = 0
    for ln in base_m3u8.read_text(encoding="utf-8").splitlines():
        if ln.endswith(".ts"):
            if seg_idx == 2:
                disc_lines.append("#EXT-X-DISCONTINUITY")
                jpg_name = ln.replace(".ts", ".jpg")
                (hls_root / jpg_name).write_bytes((hls_root / ln).read_bytes())
                disc_lines.append(jpg_name)
            else:
                disc_lines.append(ln)
            seg_idx += 1
        else:
            disc_lines.append(ln)
    (hls_root / "disc.m3u8").write_text("\n".join(disc_lines) + "\n", encoding="utf-8")

    # 2) Real AES-128 encrypted 4s HLS playlist
    key_file = hls_root / "enc.key"
    key_file.write_bytes(secrets.token_bytes(16))
    key_info = tmp_path / "enc.keyinfo"
    key_info.write_text(f"enc.key\n{key_file}\n", encoding="utf-8")
    enc_m3u8 = hls_root / "enc.m3u8"
    gen_enc = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "25", "-keyint_min", "25", "-sc_threshold", "0",
            "-c:a", "aac",
            "-hls_time", "1", "-hls_list_size", "0",
            "-hls_key_info_file", str(key_info),
            "-hls_segment_filename", str(hls_root / "enc_%03d.ts"),
            str(enc_m3u8),
        ],
        capture_output=True,
    )
    assert gen_enc.returncode == 0, gen_enc.stderr.decode("utf-8", "ignore")[-300:]
    assert len(list(hls_root.glob("enc_*.ts"))) >= 4

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(hls_root), **kwargs)

        def log_message(self, format: str, *args) -> None:
            pass

    class ReusableTCPServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    httpd = ReusableTCPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        work_temp = tmp_path / "app_temp"
        work_temp.mkdir()
        cfg = Settings(
            access_pin="pin-hls-adv",
            temp_dir=work_temp,
            allow_private_urls=True,
            ffmpeg_bin=ffmpeg_bin,
        )
        app = create_app(cfg)

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"pin": "pin-hls-adv"}).status_code == 200

            for pl_name in ("disc.m3u8", "enc.m3u8"):
                pl_url = f"http://127.0.0.1:{port}/{pl_name}"
                sniff = client.post("/api/sniff", json={"url": pl_url})
                assert sniff.status_code == 200, sniff.text
                vid = sniff.json()["videos"][0]
                assert vid["is_hls"] is True

                job_resp = client.post(
                    "/api/jobs", json={"media_id": vid["id"], "kind": "hls_mp4"}
                )
                assert job_resp.status_code == 200
                job_id = job_resp.json()["id"]

                body = b""
                headers: dict[str, str] = {}
                for _ in range(60):
                    r = client.get(f"/api/jobs/{job_id}/file?download=1")
                    if r.status_code == 200:
                        body = r.content
                        headers = dict(r.headers)
                        break
                    time.sleep(0.15)
                assert len(body) > int(raw_ts_bytes * 0.5), (
                    f"{pl_name} remux truncated: got {len(body)} bytes vs raw_ts {raw_ts_bytes}"
                )
                assert int(headers.get("content-length", "0")) == len(body)
                assert b"ftyp" in body[:64]
                assert b"moov" in body[:65536]
                assert b"moof" not in body  # Must NOT be fragmented empty_moov fMP4!
                assert not (work_temp / f"hls_job_{job_id}").exists()

                # Verify full 4s duration & clean decode via ffmpeg.
                out_mp4 = tmp_path / f"out_{pl_name}.mp4"
                out_mp4.write_bytes(body)
                chk = subprocess.run(
                    [ffmpeg_bin, "-i", str(out_mp4), "-f", "null", "-"],
                    capture_output=True,
                )
                assert chk.returncode == 0, chk.stderr.decode("utf-8", "ignore")
                err_txt = chk.stderr.decode("utf-8", "ignore")
                assert "Duration: 00:00:04." in err_txt or "Duration: 00:00:03.9" in err_txt, err_txt[-400:]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_ytdlp_dedicated_extractor_fast_precheck() -> None:
    from backend.ytdlp_engine import has_dedicated_extractor

    assert has_dedicated_extractor("https://x.com/demo/status/1234567890") is True
    assert has_dedicated_extractor("https://www.bilibili.com/video/BV1xx411c7mD/") is True
    assert has_dedicated_extractor("https://example.com/niche-movie/play/123.html") is False
    assert has_dedicated_extractor("http://127.0.0.1:8000/page") is False
    assert has_dedicated_extractor("") is False


def test_static_html_dplayer_fastpath_skips_playwright(
    tmp_path: Path, mock_site_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Settings(access_pin="pin-static-2026", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    # Assert Playwright _sniff_isolated is NEVER called for /script-only (static HTML with valid video, no iframe).
    import backend.sniffer as sn

    async def _fail_if_playwright_called(*args, **kwargs):
        raise AssertionError("Playwright should be skipped when static HTML fast-path succeeds")

    monkeypatch.setattr(sn.SnifferEngine, "_sniff_isolated", _fail_if_playwright_called)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin-static-2026"}).status_code == 200
        res = client.post("/api/sniff", json={"url": f"{mock_site_url}script-only"})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["page_title"] == "脚本链接过滤测试"
        assert [v["url"] for v in data["videos"]] == [f"{mock_site_url}media/demo.mp4"]
        assert data["videos"][0]["source"] == "static"
        assert data["videos"][0]["size"] == len(FAKE_MP4)


def test_client_js_ts_to_mp4_bframes_and_aes128_faststart(tmp_path: Path) -> None:
    import json
    import secrets
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js not available")

    ffmpeg_bin = None
    for cand in (
        Path(r"D:\Apps\save-flow\app\_internal\bin\ffmpeg.exe"),
        Path(shutil.which("ffmpeg") or ""),
    ):
        if cand.is_file():
            ffmpeg_bin = str(cand)
            break
    if not ffmpeg_bin:
        try:
            import imageio_ffmpeg

            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pytest.skip("No executable ffmpeg available")

    # Generate 4s B-frame H.264 (Main profile, bf=2) + AAC + AES-128 encrypted HLS
    key_file = tmp_path / "k.key"
    key_file.write_bytes(secrets.token_bytes(16))
    key_info = tmp_path / "k.keyinfo"
    key_info.write_text(f"k.key\n{key_file}\n", encoding="utf-8")
    m3u8 = tmp_path / "index.m3u8"
    gen = subprocess.run(
        [
            ffmpeg_bin,
            "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=480x270:rate=25:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-c:v", "libx264", "-profile:v", "main", "-bf", "2", "-pix_fmt", "yuv420p",
            "-g", "25", "-keyint_min", "25", "-sc_threshold", "0",
            "-c:a", "aac", "-b:a", "128k",
            "-hls_time", "1", "-hls_list_size", "0",
            "-hls_key_info_file", str(key_info),
            "-hls_segment_filename", str(tmp_path / "seg_%03d.ts"),
            str(m3u8),
        ],
        capture_output=True,
    )
    assert gen.returncode == 0, gen.stderr.decode("utf-8", "ignore")[-300:]

    out_mp4 = tmp_path / "client_remuxed.mp4"
    repo_root = Path(__file__).resolve().parents[1]
    js_mod = (repo_root / "frontend" / "ts_to_mp4.js").as_uri()
    node_script = f"""
import fs from 'node:fs';
import path from 'node:path';
import {{ TsToMp4Remuxer, parseMediaPlaylistClient, importAes128Key, decryptAes128Cbc }} from {json.dumps(js_mod)};

const dir = {json.dumps(str(tmp_path))};
const m3u8Text = fs.readFileSync(path.join(dir, 'index.m3u8'), 'utf8');
const segs = parseMediaPlaylistClient(m3u8Text, 'https://cdn.example.test/v/index.m3u8');
const rawKey = new Uint8Array(fs.readFileSync(path.join(dir, 'k.key')));
const cryptoKey = await importAes128Key(rawKey);
const remuxer = new TsToMp4Remuxer();
for (const s of segs) {{
  const fname = path.basename(new URL(s.url).pathname);
  let buf = new Uint8Array(fs.readFileSync(path.join(dir, fname)));
  if (s.keyUrl) buf = await decryptAes128Cbc(buf, cryptoKey, s.iv);
  remuxer.pushSegment(buf);
}}
const parts = remuxer.buildMp4Parts();
const out = Buffer.concat(parts.map(p => Buffer.from(p.buffer, p.byteOffset, p.byteLength)));
fs.writeFileSync({json.dumps(str(out_mp4))}, out);
if (remuxer.videoWidth !== 480 || remuxer.videoHeight !== 270) {{
  throw new Error('Unexpected dims: ' + remuxer.videoWidth + 'x' + remuxer.videoHeight);
}}
"""
    rn = subprocess.run([node_bin, "--input-type=module", "-e", node_script], capture_output=True, text=True)
    assert rn.returncode == 0, rn.stderr

    mp4_bytes = out_mp4.read_bytes()
    assert len(mp4_bytes) > 50_000
    assert b"ftyp" in mp4_bytes[:32]
    assert b"moov" in mp4_bytes[:65536]
    assert b"moof" not in mp4_bytes

    chk = subprocess.run([ffmpeg_bin, "-i", str(out_mp4), "-f", "null", "-"], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr[-400:]
    assert "Duration: 00:00:04." in chk.stderr or "Duration: 00:00:03.9" in chk.stderr, chk.stderr[-400:]


def test_index_html_disables_stale_ios_cache(tmp_path: Path) -> None:
    cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    with TestClient(app) as client:
        res = client.get("/")
        assert res.status_code == 200
        cc = res.headers.get("cache-control", "").lower()
        assert "no-store" in cc and "no-cache" in cc, f"Expected no-store/no-cache, got: {cc!r}"


def test_bg_queue_multi_tasks_abort_protection_reshare_and_redownload(tmp_path: Path) -> None:
    import json
    import socket
    import threading
    import time
    import uvicorn
    from playwright.sync_api import sync_playwright

    # Pick an ephemeral free port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                user_agent=(
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Mobile/15E148 Safari/604.1"
                ),
            )
            page = ctx.new_page()
            # Stub iOS Web Share API + simulate unexpected browser AbortError on first vid_1 fetch.
            page.add_init_script(
                """
                window.__shareCalls = [];
                window.__sharePlan = ["NotAllowedError", "NotAllowedError", "ok", "AbortError", "ok"];
                navigator.canShare = (data) => Boolean(data && data.files && data.files.length > 0);
                navigator.share = async (data) => {
                  const f = data?.files?.[0] || null;
                  window.__shareCalls.push({ file: f, name: f?.name || "", size: f?.size || 0 });
                  const action = window.__sharePlan.shift() || "ok";
                  if (action === "NotAllowedError") {
                    const e = new Error("Not allowed");
                    e.name = "NotAllowedError";
                    throw e;
                  }
                  if (action === "AbortError") {
                    const e = new Error("Share canceled");
                    e.name = "AbortError";
                    throw e;
                  }
                };
                window.__vid1FetchCount = 0;
                const origFetch = window.fetch.bind(window);
                window.fetch = async (input, init) => {
                  const u = typeof input === "string" ? input : input.url;
                  if (u.includes("/api/media/vid_1")) {
                    window.__vid1FetchCount += 1;
                    if (window.__vid1FetchCount === 1) {
                      const e = new Error("Suspended by iOS");
                      e.name = "AbortError";
                      throw e;
                    }
                  }
                  return origFetch(input, init);
                };
                """
            )

            sniff_idx = {"n": 0}
            media_hits = {"vid_1": 0, "vid_2": 0, "vid_3": 0}

            def handle_sniff(route):
                sniff_idx["n"] += 1
                n = sniff_idx["n"]
                payload = {
                    "page_url": f"https://example.com/v{n}",
                    "page_title": f"Page {n}",
                    "elapsed_ms": 80,
                    "warnings": [],
                    "videos": [
                        {
                            "id": f"vid_{n}",
                            "kind": "video",
                            "url": f"https://cdn.example.com/v{n}.mp4",
                            "mime": "video/mp4",
                            "ext": "mp4",
                            "is_hls": False,
                            "requires_job": False,
                            "direct_ok": False,
                            "size": 2048,
                            "size_estimated": False,
                            "source": "network",
                            "filename": f"video_{n}.mp4",
                        }
                    ],
                    "audios": [],
                    "images": [],
                    "files": [],
                }
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            def handle_media(route):
                url = route.request.url
                for key in media_hits:
                    if f"/api/media/{key}" in url:
                        media_hits[key] += 1
                route.fulfill(
                    status=200,
                    content_type="video/mp4",
                    headers={"Content-Length": "2048"},
                    body=b"M" * 2048,
                )

            page.route("**/api/sniff", handle_sniff)
            page.route("**/api/media/**", handle_media)
            page.route(
                "**/api/download-token**",
                lambda r: r.fulfill(status=200, content_type="application/json", body='{"token":"tok"}'),
            )

            page.goto(f"http://127.0.0.1:{port}/")

            # Enqueue 3 videos across 3 sniffs.
            for idx in (1, 2, 3):
                page.fill("#url-input", f"https://example.com/v{idx}")
                page.click("#sniff-btn")
                page.wait_for_selector(f".media-name:has-text('video_{idx}.mp4')")
                page.click(".js-photos")
                page.wait_for_timeout(120)

            # Wait for queue to settle (vid_1 failed by non-user AbortError, vid_2 & vid_3 done).
            page.wait_for_timeout(1000)

            cards = page.locator("#bg-tasks-list .bg-task-item")
            assert cards.count() == 3, f"Expected all 3 queued cards preserved, got {cards.count()}"
            names = [cards.nth(i).locator(".bg-task-name").inner_text() for i in range(3)]
            assert names == ["video_1.mp4", "video_2.mp4", "video_3.mp4"], f"Unexpected order: {names}"
            assert "(3)" in page.locator("#bg-tasks-summary").inner_text()
            assert cards.nth(0).locator(".js-bg-retry").count() == 1

            # Test repeated "保存到「文件」/ 相册" clicks on video_2 (card index 1):
            # 1st click succeeds ("ok"), 2nd click gets AbortError and must show toast + pass fresh File object.
            save_btn = cards.nth(1).locator("button.btn-success")
            save_btn.click()
            page.wait_for_timeout(150)
            save_btn.click()
            page.wait_for_timeout(150)

            distinct_files = page.evaluate(
                """() => {
                  const calls = window.__shareCalls.filter(c => c.name === "video_2.mp4");
                  if (calls.length < 3) return { ok: false, count: calls.length };
                  const uniqueRefs = new Set(calls.map(c => c.file));
                  return { ok: uniqueRefs.size === calls.length, count: calls.length, unique: uniqueRefs.size };
                }"""
            )
            assert distinct_files["ok"], f"Expected fresh File instance per share call: {distinct_files}"
            toast_text = page.locator("#toast").inner_text()
            assert "取消" in toast_text or "再次点击" in toast_text, f"AbortError swallowed silently; toast={toast_text!r}"

            # Test "重新下载" on completed card video_2.
            before_hits = media_hits["vid_2"]
            redl_btn = cards.nth(1).locator(".js-bg-redownload")
            assert redl_btn.count() == 1, "Completed card must offer a '重新下载' button"
            redl_btn.click()
            page.wait_for_timeout(600)
            assert media_hits["vid_2"] > before_hits, "Clicking '重新下载' must re-fetch the media"

            # Test one-click "重试" on video_1 (which failed due to non-user AbortError).
            before_v1_hits = media_hits["vid_1"]
            cards.nth(0).locator(".js-bg-retry").click()
            page.wait_for_timeout(600)
            assert media_hits["vid_1"] > before_v1_hits, "Clicking '重试' must retry video_1"
            assert "done" in (cards.nth(0).get_attribute("class") or "")

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_sniff_returns_more_than_10_videos_and_probes_all_direct_ok(tmp_path: Path) -> None:
    total_videos = 15

    class _MultiVideoHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/gallery":
                tags = "".join(
                    f'<video src="/clip/{i:02d}.mp4" controls></video>'
                    for i in range(1, total_videos + 1)
                )
                body = (
                    f"<!doctype html><html><head><title>多视频合集页</title></head>"
                    f"<body>{tags}</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/clip/") and self.path.endswith(".mp4"):
                range_hdr = self.headers.get("Range")
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[len("bytes="):].split(",")[0].strip()
                    start_s, end_s = spec.split("-", 1)
                    start = int(start_s) if start_s else 0
                    end = min(int(end_s) if end_s else len(FAKE_MP4) - 1, len(FAKE_MP4) - 1)
                    part = FAKE_MP4[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(FAKE_MP4)}")
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(FAKE_MP4)))
                self.end_headers()
                self.wfile.write(FAKE_MP4)
                return

            self.send_response(404)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MultiVideoHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
        app = create_app(cfg)
        with TestClient(app) as client:
            res = client.post("/api/sniff", json={"url": f"http://127.0.0.1:{port}/gallery"})
            assert res.status_code == 200, res.text
            data = res.json()
            videos = data["videos"]
            assert len(videos) == total_videos, f"Expected {total_videos} videos, got {len(videos)}"
            assert all(v["direct_ok"] for v in videos), (
                f"Expected all {total_videos} videos to be direct_ok, got "
                f"{sum(1 for v in videos if v['direct_ok'])}/{len(videos)}"
            )
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_douyin_filters_probe_clip_pairs_dash_audio_and_muxes_mp4(tmp_path: Path) -> None:
    import http.server
    import shutil
    import socketserver
    import subprocess
    import threading
    import time

    from backend.sniffer import MediaItem, _classify_response

    # 1. Douyin's 1-second HEVC probe clip must be ignored.
    probe_url = "https://lf-douyin-pc-web.douyinstatic.com/obj/douyin-pc-web/uuu_265.mp4"
    assert _classify_response(probe_url, "video/mp4") is None

    # 2. Douyin DASH audio track (even with video/mp4 Content-Type) must classify as audio, not video.
    audio_track_url = (
        "https://v26-web.douyinvod.com/abc/123/video/tos/cn/tos-cn-vd-0026/a1/"
        "media-audio-und-mp4a/?l=20261206155033ABC&mime_type=video_mp4"
    )
    video_track_url = (
        "https://v26-web.douyinvod.com/def/123/video/tos/cn/tos-cn-vd-0026/v1/"
        "media-video-avc1/?l=20261206155033ABC&mime_type=video_mp4"
    )
    assert _classify_response(audio_track_url, "video/mp4") == ("audio", False)
    assert _classify_response(video_track_url, "video/mp4") == ("video", False)

    # 3. DASH pairing & Douyin blocked-page warning helper.
    from backend.sniffer import _build_douyin_warning, _pair_dash_tracks

    raw_videos = [
        (
            {
                "kind": "video",
                "url": video_track_url,
                "mime": "video/mp4",
                "ext": "mp4",
                "is_hls": False,
                "size": 10_000_000,
                "width": None,
                "height": None,
                "duration": None,
                "poster": None,
                "source": "network",
                "direct_ok": True,
            },
            {"Referer": "https://www.douyin.com/"},
        )
    ]
    raw_audios = [
        (
            {
                "kind": "audio",
                "url": audio_track_url,
                "mime": "audio/mp4",
                "ext": "m4a",
                "is_hls": False,
                "size": 1_500_000,
                "width": None,
                "height": None,
                "duration": None,
                "poster": None,
                "source": "network",
                "direct_ok": False,
            },
            {"Referer": "https://www.douyin.com/"},
        )
    ]
    _pair_dash_tracks(raw_videos, raw_audios)
    paired_meta = raw_videos[0][0]
    assert paired_meta.get("audio_url") == audio_track_url
    assert paired_meta.get("size") == 11_500_000
    assert paired_meta.get("direct_ok") is False
    assert "音画合成" in (paired_meta.get("label") or "")

    warn_desktop = _build_douyin_warning("https://www.douyin.com/video/123", mobile_mode=False)
    assert warn_desktop and "Cookie" in warn_desktop
    warn_mobile = _build_douyin_warning("https://www.iesdouyin.com/share/video/123/", mobile_mode=True)
    assert warn_mobile and "模拟手机页面" in warn_mobile

    # 4. E2E dash_mux job + extract_mp3 from paired audio_url via local HTTP server.
    ffmpeg_bin = None
    for cand in (
        Path(r"D:\Apps\save-flow\app\_internal\bin\ffmpeg.exe"),
        Path(shutil.which("ffmpeg") or ""),
    ):
        if cand.is_file():
            ffmpeg_bin = str(cand)
            break
    if not ffmpeg_bin:
        try:
            import imageio_ffmpeg

            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pytest.skip("No executable ffmpeg available for DASH mux test")

    src_dir = tmp_path / "dash_src"
    src_dir.mkdir()
    v_file = src_dir / "video_only.mp4"
    a_file = src_dir / "audio_only.m4a"
    r_v = subprocess.run(
        [
            ffmpeg_bin, "-y",
            "-f", "lavfi", "-i", "color=c=green:s=160x120:d=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(v_file),
        ],
        capture_output=True,
    )
    assert r_v.returncode == 0, r_v.stderr.decode("utf-8", "ignore")[-300:]
    r_a = subprocess.run(
        [
            ffmpeg_bin, "-y",
            "-f", "lavfi", "-i", "sine=f=440:d=2",
            "-c:a", "aac", "-vn", str(a_file),
        ],
        capture_output=True,
    )
    assert r_a.returncode == 0, r_a.stderr.decode("utf-8", "ignore")[-300:]

    class _DashHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if "/media-video-avc1/" in self.path:
                data = v_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if "/media-audio-und-mp4a/" in self.path:
                data = a_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args) -> None:
            pass

    class _ReusableServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    httpd = _ReusableServer(("127.0.0.1", 0), _DashHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        work_temp = tmp_path / "app_temp"
        work_temp.mkdir()
        cfg = Settings(
            access_pin="",
            temp_dir=work_temp,
            allow_private_urls=True,
            ffmpeg_bin=ffmpeg_bin,
        )
        app = create_app(cfg)
        item = MediaItem(
            id="douyin_dash_test_01",
            kind="video",
            url=f"http://127.0.0.1:{port}/media-video-avc1/?l=TEST1",
            audio_url=f"http://127.0.0.1:{port}/media-audio-und-mp4a/?l=TEST1",
            mime="video/mp4",
            ext="mp4",
            size=v_file.stat().st_size + a_file.stat().st_size,
            source="network",
            filename="douyin_demo.mp4",
            label="音画合成 MP4",
        )
        assert item.to_dict()["requires_job"] is True
        app.state.store.register(item, {"Referer": "https://www.douyin.com/"})

        with TestClient(app) as client:
            job_resp = client.post(
                "/api/jobs", json={"media_id": item.id, "kind": "dash_mux"}
            )
            assert job_resp.status_code == 200, job_resp.text
            job_id = job_resp.json()["id"]

            muxed_bytes = b""
            for _ in range(60):
                r = client.get(f"/api/jobs/{job_id}/file?download=1")
                if r.status_code == 200:
                    muxed_bytes = r.content
                    break
                time.sleep(0.15)
            assert len(muxed_bytes) > v_file.stat().st_size
            assert b"ftyp" in muxed_bytes[:64]
            assert not (work_temp / f"dash_job_{job_id}").exists()

            # Verify output MP4 actually has both Video and Audio tracks via ffmpeg -i.
            muxed_path = tmp_path / "verified_mux.mp4"
            muxed_path.write_bytes(muxed_bytes)
            probe = subprocess.run([ffmpeg_bin, "-i", str(muxed_path)], capture_output=True)
            probe_txt = probe.stderr.decode("utf-8", "ignore")
            assert "Video:" in probe_txt and "Audio:" in probe_txt, probe_txt

            # Verify extract_mp3 on paired DASH video extracts audio from audio_url (not silent video track).
            mp3_resp = client.post(
                "/api/jobs", json={"media_id": item.id, "kind": "extract_mp3"}
            )
            assert mp3_resp.status_code == 200
            mp3_id = mp3_resp.json()["id"]
            mp3_bytes = b""
            for _ in range(60):
                r = client.get(f"/api/jobs/{mp3_id}/file?download=1")
                if r.status_code == 200:
                    mp3_bytes = r.content
                    break
                time.sleep(0.15)
            assert len(mp3_bytes) > 2000
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_session_secret_derived_stably_from_access_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    monkeypatch.delenv("ACCESS_PIN", raising=False)
    s1 = Settings(access_pin="pin-alpha")
    s2 = Settings(access_pin="pin-alpha")
    s3 = Settings(access_pin="pin-beta")
    assert s1.session_secret == s2.session_secret
    assert s1.session_secret != s3.session_secret
    assert s1.max_concurrent_jobs == 2


def test_ytdlp_cookiejar_injection_and_preview_warning() -> None:
    import yt_dlp
    from backend.ytdlp_engine import (
        _build_presets,
        apply_cookie_header_to_ydl,
        translate_ytdlp_warnings,
    )

    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        apply_cookie_header_to_ydl(
            ydl,
            "https://www.bilibili.com/video/BV1KkB2YLEXh",
            "SESSDATA=tok_999; bili_jct=csrf_111",
        )
        bili_cookies = {
            c.name: c.value
            for c in ydl.cookiejar
            if "bilibili.com" in c.domain
        }
        assert bili_cookies.get("SESSDATA") == "tok_999"
        assert bili_cookies.get("bili_jct") == "csrf_111"

    warnings = translate_ytdlp_warnings(
        ["This is a supporter-only video, only the preview will be extracted: 充电专属"]
    )
    assert warnings and any("试看" in w for w in warnings)

    res = _build_presets(
        {
            "extractor_key": "BiliBili",
            "title": "试看测试",
            "webpage_url": "https://www.bilibili.com/video/BV1test",
            "duration": 1505,
            "formats": [
                {
                    "format_id": "32",
                    "url": "https://cdn.example.com/preview.mp4",
                    "ext": "mp4",
                    "protocol": "https",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "height": 480,
                    "tbr": 500,
                }
            ],
        },
        "https://www.bilibili.com/video/BV1test",
        warnings=warnings,
    )
    assert res is not None
    assert res.warnings == warnings


def test_job_manager_force_redownload_concurrency_and_ffmpeg_stall_timeout(
    tmp_path: Path,
) -> None:
    import asyncio
    import sys

    from backend.job_manager import JobManager, JobState
    from backend.sniffer import MediaItem, StoredMedia

    async def _run() -> None:
        cfg = Settings(
            access_pin="",
            temp_dir=tmp_path,
            allow_private_urls=True,
            max_concurrent_jobs=1,
        )
        jm = JobManager(cfg)

        # 1. force=True bypasses completed job cache and starts a new job.
        item = MediaItem(
            id="media_force_1",
            kind="video",
            url="https://example.com/v.m3u8",
            mime="video/mp4",
            ext="mp4",
            is_hls=True,
            filename="clip.mp4",
        )
        stored = StoredMedia(item=item, headers={})
        old_file = tmp_path / "old_job.mp4"
        old_file.write_bytes(b"OLD_DATA")
        old_job = JobState(
            id="old_job",
            media_id=item.id,
            kind="hls_mp4",
            filename="clip.mp4",
            mime="video/mp4",
            status="done",
            progress=100,
            output_path=old_file,
        )
        jm._jobs[old_job.id] = old_job

        reused = jm.create_job(stored, "hls_mp4")
        assert reused.id == "old_job"

        active_now = 0
        max_active = 0

        async def _fake_run(self_jm, job: JobState, _stored: StoredMedia) -> None:
            nonlocal active_now, max_active
            async with self_jm._job_semaphore:
                active_now += 1
                max_active = max(max_active, active_now)
                await asyncio.sleep(0.15)
                out = tmp_path / f"{job.id}.mp4"
                out.write_bytes(b"NEW_DATA")
                job.output_path = out
                job.size = 8
                job.status = "done"
                active_now -= 1

        jm._run_job = lambda j, s: _fake_run(jm, j, s)  # type: ignore[method-assign]

        forced = jm.create_job(stored, "hls_mp4", force=True)
        assert forced.id != "old_job"

        item2 = MediaItem(
            id="media_force_2",
            kind="video",
            url="https://example.com/v2.m3u8",
            mime="video/mp4",
            ext="mp4",
            is_hls=True,
            filename="clip2.mp4",
        )
        job2 = jm.create_job(StoredMedia(item=item2, headers={}), "hls_mp4")
        assert forced.task is not None and job2.task is not None
        await asyncio.gather(forced.task, job2.task)
        assert max_active == 1

        # 2. _run_ffmpeg_with_progress aborts a stalled subprocess when stdout produces no output.
        stall_job = JobState(
            id="stall_job",
            media_id="m_stall",
            kind="hls_mp4",
            filename="stall.mp4",
            mime="video/mp4",
        )
        with pytest.raises(RuntimeError, match="超时"):
            await jm._run_ffmpeg_with_progress(
                stall_job,
                [sys.executable, "-c", "import time; time.sleep(30)"],
                duration=10.0,
                phase_label="测试转码",
                read_timeout=0.4,
            )

    asyncio.run(_run())


def test_cleanup_temp_files_removes_stale_dirs_and_prunes_hls_locks(tmp_path: Path) -> None:
    import asyncio
    import os
    import time

    from backend.media_service import MediaService

    cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
    svc = MediaService(cfg)

    stale_file = tmp_path / "stale.mp4"
    stale_file.write_bytes(b"123")
    stale_hls_dir = tmp_path / "hls_job_old123"
    stale_hls_dir.mkdir()
    (stale_hls_dir / "seg_00000.ts").write_bytes(b"abc")
    stale_dash_dir = tmp_path / "dash_job_old456"
    stale_dash_dir.mkdir()
    (stale_dash_dir / "video.mp4").write_bytes(b"def")

    fresh_dir = tmp_path / "hls_job_fresh789"
    fresh_dir.mkdir()
    (fresh_dir / "seg_00000.ts").write_bytes(b"xyz")

    old_ts = time.time() - 3600
    for p in (stale_file, stale_hls_dir, stale_dash_dir):
        os.utime(p, (old_ts, old_ts))

    svc._hls_locks["stale_media_id"] = asyncio.Lock()
    removed = svc.cleanup_temp_files(max_age_seconds=60)
    assert removed >= 3
    assert not stale_file.exists()
    assert not stale_hls_dir.exists()
    assert not stale_dash_dir.exists()
    assert fresh_dir.exists()
    assert "stale_media_id" not in svc._hls_locks


def test_force_browser_sniff_ytdlp_warnings_and_force_job_api(tmp_path: Path) -> None:
    from backend.job_manager import JobState
    from backend.sniffer import SnifferEngine, MediaStore
    from backend.ytdlp_engine import YtDlpExtractedItem, YtDlpResult

    class _DynamicVideoHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/hybrid":
                body = (
                    "<!doctype html><html><head><title>混合页</title></head><body>"
                    '<video src="/promo.mp4" controls></video>'
                    "<script>fetch('/real_js_video.mp4');</script>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path in {"/promo.mp4", "/real_js_video.mp4"}:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(FAKE_MP4)))
                self.end_headers()
                self.wfile.write(FAKE_MP4)
                return

            self.send_response(404)
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _DynamicVideoHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
        # 1. Verify _register_ytdlp_result propagates warnings.
        eng = SnifferEngine(cfg, MediaStore())
        yt_res = YtDlpResult(
            extractor="BiliBili",
            title="充电试看",
            page_url="https://www.bilibili.com/video/BV1test",
            videos=[
                YtDlpExtractedItem(
                    kind="video",
                    url="https://cdn.example.com/p.mp4",
                    page_url="https://www.bilibili.com/video/BV1test",
                    mime="video/mp4",
                    ext="mp4",
                    label="480p · BiliBili",
                )
            ],
            warnings=["该视频为付费/充电/会员专属内容，当前仅提取到试看片段"],
        )
        reg = eng._register_ytdlp_result(yt_res, ua="UA", custom_cookie=None, started=0.0)
        assert reg.warnings == yt_res.warnings

        # 2. Verify /api/sniff force_browser=True bypasses static fast-path and catches JS video.
        app = create_app(cfg)
        with TestClient(app) as client:
            r_fast = client.post("/api/sniff", json={"url": f"http://127.0.0.1:{port}/hybrid"})
            assert r_fast.status_code == 200
            fast_urls = [v["url"] for v in r_fast.json()["videos"]]
            assert any(u.endswith("/promo.mp4") for u in fast_urls)
            assert all(not u.endswith("/real_js_video.mp4") for u in fast_urls)

            r_deep = client.post(
                "/api/sniff",
                json={"url": f"http://127.0.0.1:{port}/hybrid", "force_browser": True},
            )
            assert r_deep.status_code == 200
            deep_urls = [v["url"] for v in r_deep.json()["videos"]]
            assert any(u.endswith("/real_js_video.mp4") for u in deep_urls), deep_urls

            # 3. Verify /api/jobs honors force=True instead of returning cached job id.
            vid_id = r_fast.json()["videos"][0]["id"]
            old_out = tmp_path / "cached_job.mp3"
            old_out.write_bytes(FAKE_MP3)
            app.state.job_manager._jobs["cached_job"] = JobState(
                id="cached_job",
                media_id=vid_id,
                kind="extract_mp3",
                filename="x.mp3",
                mime="audio/mpeg",
                status="done",
                progress=100,
                output_path=old_out,
            )
            j_cached = client.post("/api/jobs", json={"media_id": vid_id, "kind": "extract_mp3"})
            assert j_cached.status_code == 200
            assert j_cached.json()["id"] == "cached_job"

            j_forced = client.post(
                "/api/jobs", json={"media_id": vid_id, "kind": "extract_mp3", "force": True}
            )
            assert j_forced.status_code == 200
            assert j_forced.json()["id"] != "cached_job"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_frontend_static_label_deep_sniff_magnet_xss_force_redownload_and_novel_sse_reconnect(
    tmp_path: Path,
) -> None:
    import json
    import socket
    import threading
    import time
    import uvicorn
    from playwright.sync_api import sync_playwright

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 412, "height": 892})

            sniff_requests: list[dict] = []
            job_requests: list[dict] = []
            novel_sse_hits = {"n": 0}

            evil_magnet = (
                'magnet:?xt=urn:btih:1234567890ABCDEF1234567890ABCDEF12345678'
                '&dn=" onmouseover="window.__xss=1'
            )

            def handle_sniff(route):
                body = json.loads(route.request.post_data or "{}")
                sniff_requests.append(body)
                payload = {
                    "page_url": "https://example.com/post/1",
                    "page_title": "静态测试页",
                    "elapsed_ms": 150,
                    "warnings": [],
                    "videos": [
                        {
                            "id": "vid_static_1",
                            "kind": "video",
                            "url": "https://cdn.example.com/clip.mp4",
                            "mime": "video/mp4",
                            "ext": "mp4",
                            "is_hls": False,
                            "requires_job": False,
                            "direct_ok": False,
                            "size": 1024,
                            "size_estimated": False,
                            "source": "static",
                            "filename": "clip.mp4",
                        }
                    ],
                    "audios": [],
                    "images": [],
                    "files": [
                        {
                            "id": "mag_1",
                            "kind": "file",
                            "url": evil_magnet,
                            "mime": "text/plain",
                            "ext": "magnet",
                            "source": "magnet",
                            "filename": "Demo",
                            "label": "磁力链接",
                            "direct_ok": True,
                        }
                    ],
                }
                route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            def handle_jobs(route):
                body = json.loads(route.request.post_data or "{}")
                job_requests.append(body)
                jid = f"job_{len(job_requests)}"
                snap = {
                    "id": jid,
                    "media_id": body["media_id"],
                    "kind": body["kind"],
                    "status": "done",
                    "progress": 100,
                    "message": "完成",
                    "filename": "clip.mp3",
                    "mime": "audio/mpeg",
                    "size": 512,
                    "error": None,
                    "download_url": f"/api/jobs/{jid}/file",
                }
                route.fulfill(status=200, content_type="application/json", body=json.dumps(snap))

            def handle_novel_inspect(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "novel_id": "nov_sess_1",
                            "title": "测试小说",
                            "page_url": "https://example.com/book",
                            "mode": "single",
                            "chapter_count": 1,
                            "max_chapters": 500,
                            "chapters": [{"index": 1, "title": "第1章", "url": "https://example.com/c1"}],
                            "preview_text": "正文预览",
                        }
                    ),
                )

            def handle_novel_jobs(route):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "id": "nov_job_1",
                            "media_id": "novel_1",
                            "kind": "novel_txt",
                            "status": "running",
                            "progress": 5,
                            "message": "抓取中...",
                            "filename": "book.txt",
                            "mime": "text/plain; charset=utf-8",
                            "size": None,
                            "error": None,
                            "download_url": None,
                        }
                    ),
                )

            def handle_novel_sse(route):
                novel_sse_hits["n"] += 1
                if novel_sse_hits["n"] == 1:
                    route.abort("failed")
                    return
                snap = {
                    "id": "nov_job_1",
                    "status": "done",
                    "progress": 100,
                    "message": "打包完成",
                    "filename": "book.txt",
                    "mime": "text/plain; charset=utf-8",
                    "size": 128,
                    "download_url": "/api/jobs/nov_job_1/file",
                }
                route.fulfill(
                    status=200,
                    content_type="text/event-stream",
                    body=f"data: {json.dumps(snap)}\n\n",
                )

            page.route("**/api/sniff", handle_sniff)
            page.route("**/api/jobs", handle_jobs)
            page.route("**/api/novel/inspect", handle_novel_inspect)
            page.route("**/api/novel/jobs", handle_novel_jobs)
            page.route("**/api/jobs/nov_job_1/events", handle_novel_sse)
            page.route(
                "**/api/jobs/*/file**",
                lambda r: r.fulfill(
                    status=200, content_type="application/octet-stream", body=b"X" * 128
                ),
            )
            page.route(
                "**/api/download-token**",
                lambda r: r.fulfill(status=200, content_type="application/json", body='{"token":"tok"}'),
            )

            page.goto(f"http://127.0.0.1:{port}/")
            page.fill("#url-input", "https://example.com/post/1")
            page.click("#sniff-btn")
            page.wait_for_selector(".media-card")

            # 1. Static source label must be Chinese "极速静态", not raw "static".
            tags_text = page.locator("#videos-list .media-tags").inner_text()
            assert "极速静态" in tags_text and "static" not in tags_text, tags_text

            # 2. Deep-sniff button must be visible and send force_browser=True.
            deep_btn = page.locator("#deep-sniff-btn")
            assert deep_btn.is_visible(), "#deep-sniff-btn must be visible after static sniff"
            deep_btn.click()
            page.wait_for_timeout(200)
            assert any(req.get("force_browser") is True for req in sniff_requests), sniff_requests

            # 3. Magnet link must not inject onmouseover attribute via raw template interpolation.
            page.click(".tab-btn[data-tab='files']")
            mag_link = page.locator("#files-list a.js-file-magnet")
            assert mag_link.count() == 1
            assert mag_link.get_attribute("onmouseover") is None
            assert (mag_link.get_attribute("href") or "").startswith("magnet:")

            # 4. Clicking "重新下载" on a backend job must send force=True to POST /api/jobs.
            page.click(".tab-btn[data-tab='videos']")
            page.click(".js-mp3")
            page.wait_for_selector("#bg-tasks-list .js-bg-redownload")
            page.click("#bg-tasks-list .js-bg-redownload")
            page.wait_for_timeout(300)
            assert len(job_requests) >= 2 and job_requests[-1].get("force") is True, job_requests

            # 5. Novel SSE export must survive a transient first-connect failure via auto-reconnect.
            page.click("#novel-btn")
            page.wait_for_selector("#novel-export-txt-btn")
            page.click("#novel-export-txt-btn")
            page.wait_for_timeout(1600)
            assert novel_sse_hits["n"] >= 2, f"Novel SSE did not reconnect: hits={novel_sse_hits['n']}"
            assert "准备就绪" in page.locator("#novel-progress-box").inner_text()

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)






















def test_x_cookie_lands_on_api_x_com_for_twitter_and_x_urls() -> None:
    import yt_dlp
    from backend.ytdlp_engine import apply_cookie_header_to_ydl

    # yt-dlp TwitterIE reads auth_token / ct0 from https://api.x.com/1.1/ regardless of the input host.
    for page_url in (
        "https://twitter.com/heimao221/status/2131338771505508657",
        "https://x.com/heimao221/status/2131338771505508657/video/1",
        "https://mobile.twitter.com/heimao221/status/2131338771505508657",
    ):
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            apply_cookie_header_to_ydl(ydl, page_url, "auth_token=tok_x; ct0=csrf_x")
            for api_url in ("https://api.x.com/1.1/guest/activate.json", "https://x.com/i/api/graphql/abc"):
                got = {c.name: c.value for c in ydl.cookiejar.get_cookies_for_url(api_url)}
                assert got.get("auth_token") == "tok_x", (page_url, api_url, got)
                assert got.get("ct0") == "csrf_x", (page_url, api_url, got)


def test_ytdlp_x_sensitive_tweet_error_surfaces_login_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import yt_dlp
    from backend.ytdlp_engine import probe_with_ytdlp

    def _raise_tombstone(self, url, *args, **kwargs):
        raise yt_dlp.utils.DownloadError(
            "ERROR: [twitter] 2131338771505508657: No video could be found in this tweet"
        )

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", _raise_tombstone)
    url = "https://x.com/heimao221/status/2131338771505508657/video/1"

    res = asyncio.run(probe_with_ytdlp(url))
    assert res is not None, "yt-dlp failure reason must not be swallowed"
    assert not res.videos and not res.audios
    assert any("auth_token" in w and "ct0" in w for w in res.warnings), res.warnings

    res_cookie = asyncio.run(probe_with_ytdlp(url, custom_cookie="auth_token=a; ct0=b"))
    assert res_cookie is not None
    assert any("过期" in w for w in res_cookie.warnings), res_cookie.warnings

    def _raise_nsfw(self, url, *args, **kwargs):
        raise yt_dlp.utils.DownloadError(
            "ERROR: [twitter] 1: NSFW tweet requires authentication. Use --cookies"
        )

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", _raise_nsfw)
    res_nsfw = asyncio.run(probe_with_ytdlp(url))
    assert res_nsfw is not None
    assert any("敏感" in w for w in res_nsfw.warnings), res_nsfw.warnings


def test_build_presets_twitter_progressive_mp4_with_unknown_codecs_is_direct() -> None:
    res = _build_presets(
        {
            "extractor_key": "Twitter",
            "title": "x demo",
            "webpage_url": "https://x.com/u/status/1",
            "duration": 61.1,
            "formats": [
                {"format_id": "hls-audio-128000-Audio", "url": "https://video.twimg.com/a.m3u8",
                 "ext": "mp4", "protocol": "m3u8_native", "vcodec": "none", "acodec": None, "tbr": 128},
                {"format_id": "http-832", "url": "https://video.twimg.com/vid/360.mp4",
                 "ext": "mp4", "protocol": "https", "vcodec": None, "acodec": None, "height": 360, "tbr": 832},
                {"format_id": "http-2176", "url": "https://video.twimg.com/vid/720.mp4",
                 "ext": "mp4", "protocol": "https", "vcodec": None, "acodec": None, "height": 720, "tbr": 2176},
                {"format_id": "hls-679", "url": "https://video.twimg.com/v.m3u8",
                 "ext": "mp4", "protocol": "m3u8_native", "vcodec": "avc1.640028", "acodec": "none",
                 "height": 720, "tbr": 679},
            ],
        },
        "https://x.com/u/status/1",
    )
    assert res is not None
    top = res.videos[0]
    assert top.height == 720
    # Progressive twimg MP4 (audio+video muxed, codecs unreported) must be a direct link, not a server merge job.
    assert top.ytdlp_format is None
    assert top.url == "https://video.twimg.com/vid/720.mp4"


def test_sniff_appends_ytdlp_login_hint_when_no_videos_found(
    tmp_path: Path, mock_site_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.sniffer as sn
    from backend.ytdlp_engine import YtDlpResult

    hint = "X_LOGIN_HINT_FOR_TEST"

    async def fake_probe(url: str, *, custom_cookie: str | None = None, timeout_seconds: float = 10.0):
        return YtDlpResult(extractor="Twitter", title="", page_url=url, warnings=[hint])

    playwright_calls: list[str] = []

    async def fake_isolated(self, url, *, mobile_mode=False, custom_cookie=None, started=0.0):
        playwright_calls.append(url)
        return sn.SniffResult(
            page_url=url, page_title="X", elapsed_ms=1, videos=[], audios=[], images=[], files=[]
        )

    monkeypatch.setattr(sn, "probe_with_ytdlp", fake_probe)
    monkeypatch.setattr(sn.SnifferEngine, "_sniff_isolated", fake_isolated)

    cfg = Settings(access_pin="pin-x-hint", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin-x-hint"}).status_code == 200
        res = client.post("/api/sniff", json={"url": f"{mock_site_url}video/BV1demo123/"})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["videos"] == []
        # A failed yt-dlp probe (hint only, no media) must still fall through to the generic sniffer.
        assert playwright_calls, "generic Playwright sniff must still run after a failed yt-dlp probe"
        assert hint in data["warnings"], data["warnings"]


def test_ytdlp_x_missing_ct0_csrf_error_surfaces_ct0_hint() -> None:
    from backend.ytdlp_engine import translate_ytdlp_error

    msg = (
        "ERROR: [twitter] 2131338771505508657: Error(s) while querying API: "
        "This request requires a matching csrf cookie and header."
    )
    hint = translate_ytdlp_error(
        "https://x.com/heimao221/status/2131338771505508657", msg, has_cookie=True
    )
    assert hint is not None and "ct0" in hint and "缺少" in hint, hint


def test_ytdlp_x_underage_viewer_error_surfaces_age_hint() -> None:
    from backend.ytdlp_engine import translate_ytdlp_error

    hint = translate_ytdlp_error(
        "https://x.com/heimao221/status/2131338771505508657",
        "ERROR: [twitter] 2131338771505508657: NsfwViewerIsUnderage",
        has_cookie=True,
    )
    assert hint is not None and "出生日期" in hint and "18" in hint, hint


def test_no_spurious_login_warning_from_ytdlp_cookie_header_deprecation() -> None:
    """yt-dlp prints a 'cookies as a header' deprecation when we inject Cookie; it must NOT look like a login hint."""
    from backend.ytdlp_engine import translate_ytdlp_warnings

    deprecation = (
        "Deprecated Feature: Passing cookies as a header is a potential security risk; "
        "they will be scoped to the domain of the downloaded urls. "
        "Please consider loading cookies from a file or browser instead."
    )
    ffmpeg_noise = (
        "ffmpeg not found. The downloaded format may not be the best available. "
        "Installing ffmpeg is strongly recommended: https://github.com/yt-dlp/yt-dlp#dependencies"
    )
    assert translate_ytdlp_warnings([deprecation]) == []
    assert translate_ytdlp_warnings([ffmpeg_noise]) == []
    assert translate_ytdlp_warnings([deprecation, ffmpeg_noise]) == []

    # Real login-required warnings must still be translated.
    real = "This video requires login to view, please use --cookies"
    assert translate_ytdlp_warnings([real]) != []


def test_cookie_vault_scopes_builtin_cookie_to_its_domain() -> None:
    from backend.cookie_vault import CookieVault, normalize_cookie, parse_cookie_source

    # Messy pasted text is normalized exactly like the frontend does.
    assert normalize_cookie("Cookie: a=1;\nb=2\n\n") == "a=1; b=2"
    # JSON map and "domain cookie" lines are both accepted; comments are ignored.
    assert parse_cookie_source('{"x.com": "auth_token=tok; ct0=csrf"}') == [
        ("x.com", "auth_token=tok; ct0=csrf")
    ]
    assert parse_cookie_source(
        "# comment\n// also a comment\n\nx.com auth_token=tok; ct0=csrf\n"
    ) == [("x.com", "auth_token=tok; ct0=csrf")]

    vault = CookieVault.build(
        "x.com auth_token=tok; ct0=csrf\napi.x.com auth_token=api_token",
        None,
    )
    # Domain scoping: the X cookie never leaks to an unrelated site.
    assert vault.for_url("https://x.com/a/status/1") == "auth_token=tok; ct0=csrf"
    assert vault.for_url("https://example.com/") is None
    assert vault.for_url("https://mobile.twitter.com/a") is None
    # Most specific domain wins.
    assert vault.for_url("https://api.x.com/1.1/guest/activate.json") == "auth_token=api_token"
    # An explicit request cookie always wins; blank falls back to the built-in one.
    assert vault.merge("https://x.com/a", "mine=1") == "mine=1"
    assert vault.merge("https://x.com/a", "   ") == "auth_token=tok; ct0=csrf"
    # The UI may only ever learn the configured domains, never the values.
    assert vault.domains == ["api.x.com", "x.com"]


def test_cookie_file_is_loaded_and_env_overrides_it(tmp_path: Path) -> None:
    from backend.cookie_vault import CookieVault

    cookie_file = tmp_path / "cookie.txt"
    cookie_file.write_text("x.com from_file=1\n", encoding="utf-8")
    assert CookieVault.build(None, cookie_file).for_url("https://x.com/a") == "from_file=1"
    # DEFAULT_COOKIE (hosted platform) wins over a cookie.txt shipped next to the exe.
    assert (
        CookieVault.build("x.com from_env=1", cookie_file).for_url("https://x.com/a")
        == "from_env=1"
    )
    # A missing file must never raise on a fresh install.
    assert CookieVault.build(None, tmp_path / "nope.txt").for_url("https://x.com/a") is None


def test_settings_expose_default_cookie_and_cookie_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEFAULT_COOKIE", "  x.com a=1  ")
    monkeypatch.setenv("COOKIE_FILE", str(tmp_path / "cookie.txt"))
    cfg = Settings(access_pin="")
    assert cfg.default_cookie == "x.com a=1"
    assert cfg.cookie_file == tmp_path / "cookie.txt"

    monkeypatch.delenv("DEFAULT_COOKIE")
    monkeypatch.delenv("COOKIE_FILE")
    cfg2 = Settings(access_pin="")
    assert cfg2.default_cookie == ""
    assert cfg2.cookie_file is not None and cfg2.cookie_file.name == "cookie.txt"


def test_builtin_cookie_is_used_and_domain_gated_on_sniff(
    tmp_path: Path, mock_site_url: str
) -> None:
    # Built-in cookie for the mock host: a sniff with no pasted cookie still logs in.
    cfg = Settings(
        access_pin="pin-cookie",
        temp_dir=tmp_path,
        allow_private_urls=True,
        default_cookie="127.0.0.1 vip_demo=ok",
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin-cookie"}).status_code == 200
        auto = client.post("/api/sniff", json={"url": f"{mock_site_url}protected"})
        assert auto.status_code == 200, auto.text
        assert len(auto.json()["files"]) == 1, auto.json()

    # A cookie scoped to another site must never be attached to the mock host.
    cfg_other = Settings(
        access_pin="pin-cookie",
        temp_dir=tmp_path,
        allow_private_urls=True,
        default_cookie="example.com vip_demo=ok",
    )
    app_other = create_app(cfg_other)
    with TestClient(app_other) as client:
        assert client.post("/api/auth/login", json={"pin": "pin-cookie"}).status_code == 200
        blocked = client.post("/api/sniff", json={"url": f"{mock_site_url}protected"})
        assert blocked.status_code == 200, blocked.text
        assert blocked.json()["files"] == []


def test_cookie_status_endpoint_only_reveals_domains(
    tmp_path: Path, mock_site_url: str
) -> None:
    cfg = Settings(
        access_pin="pin-cookie-status",
        temp_dir=tmp_path,
        allow_private_urls=True,
        default_cookie="x.com auth_token=SECRET_TOKEN; ct0=SECRET_CSRF",
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        # Auth-gated like every other API.
        assert client.get("/api/cookie/status").status_code == 401
        assert client.post("/api/auth/login", json={"pin": "pin-cookie-status"}).status_code == 200
        res = client.get("/api/cookie/status")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["builtin"] is True
        assert data["domains"] == ["x.com"]
        # The cookie value itself must never leave the server.
        assert "SECRET_TOKEN" not in res.text and "SECRET_CSRF" not in res.text

    app_empty = create_app(
        Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True, cookie_file=None)
    )
    with TestClient(app_empty) as client:
        empty = client.get("/api/cookie/status")
        assert empty.status_code == 200
        assert empty.json() == {"builtin": False, "domains": []}


def test_frontend_shows_builtin_cookie_badge_and_does_not_require_pasting(
    tmp_path: Path,
) -> None:
    import socket
    import threading
    import time

    import uvicorn
    from playwright.sync_api import sync_playwright

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    cfg = Settings(
        access_pin="",
        temp_dir=tmp_path,
        allow_private_urls=True,
        default_cookie="x.com auth_token=SECRET; ct0=SECRET2",
    )
    app = create_app(cfg)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_context(viewport={"width": 412, "height": 892}).new_page()
            page.goto(f"http://127.0.0.1:{port}/")
            page.wait_for_selector("#cookie-builtin-badge", state="attached")
            page.wait_for_timeout(400)

            # A user opening the app for the first time sees that a cookie is already built in.
            assert page.locator("#cookie-builtin-badge").is_visible(), (
                "built-in cookie must be advertised so the user never pastes one"
            )
            badge_text = page.text_content("#cookie-builtin-badge") or ""
            assert "x.com" in badge_text, badge_text
            assert "SECRET" not in page.content(), "cookie values must never reach the page"
            # The pill is marked too, so the state is visible while the drawer stays collapsed.
            assert "has-cookie" in (page.get_attribute("#cookie-toggle-btn", "class") or "")
            assert not page.locator("#cookie-drawer").is_visible()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_cookie_is_persisted_and_prefilled_without_clicking(
    tmp_path: Path,
) -> None:
    import json
    import socket
    import threading
    import time
    import uvicorn
    from playwright.sync_api import sync_playwright

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    cfg = Settings(access_pin="", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 412, "height": 892})
            page = ctx.new_page()

            sniff_bodies: list[dict] = []

            def handle_sniff(route):
                sniff_bodies.append(json.loads(route.request.post_data or "{}"))
                page_payload = {
                    "page_url": "https://example.com/p",
                    "page_title": "页",
                    "elapsed_ms": 10,
                    "warnings": [],
                    "videos": [],
                    "audios": [],
                    "images": [],
                    "files": [],
                }
                route.fulfill(status=200, content_type="application/json", body=json.dumps(page_payload))

            page.route("**/api/sniff", handle_sniff)
            page.goto(f"http://127.0.0.1:{port}/")

            cookie_value = "auth_token=abc123; ct0=def456"

            # 1. First visit: drawer starts collapsed, sniff without cookie sends null.
            page.fill("#url-input", "https://example.com/p")
            page.click("#sniff-btn")
            page.wait_for_timeout(200)
            assert sniff_bodies, "sniff request must be sent"
            # Without any saved cookie the request must carry null, not an empty string.
            assert sniff_bodies[0].get("custom_cookie") in (None, ""), sniff_bodies[0]

            # 2. Paste the cookie once (single click to open the drawer, then type).
            #    The pasted text is deliberately messy: devtools "Cookie:" prefix + line breaks + quotes.
            page.click("#cookie-toggle-btn")
            page.fill(
                "#custom-cookie-input",
                'Cookie: auth_token=abc123;\nct0=def456\n\n',
            )
            page.wait_for_timeout(150)
            assert page.locator("#cookie-saved-badge").is_visible(), "saved badge must appear right after typing"
            # Normalization happens on blur so what runs is what the user sees.
            page.locator("#url-input").click()
            page.wait_for_timeout(150)
            assert page.input_value("#custom-cookie-input") == cookie_value, page.input_value(
                "#custom-cookie-input"
            )

            # 3. A full page reload must restore the value, so the user never re-pastes.
            page.reload()
            page.wait_for_selector("#custom-cookie-input", state="attached")
            restored = page.input_value("#custom-cookie-input")
            assert restored == cookie_value, f"cookie must survive reload, got {restored!r}"
            # The drawer stays collapsed on purpose (keeps the phone UI compact), but the pill is marked.
            assert not page.locator("#cookie-drawer").is_visible(), "drawer should stay collapsed after reload"
            assert "has-cookie" in (page.get_attribute("#cookie-toggle-btn", "class") or ""), (
                "cookie pill must be marked when a cookie is remembered"
            )

            # 4. Sniffing again must automatically reuse the saved cookie without re-entering it.
            page.fill("#url-input", "https://example.com/p")
            page.click("#sniff-btn")
            page.wait_for_timeout(300)
            assert len(sniff_bodies) >= 2, sniff_bodies
            assert sniff_bodies[-1].get("custom_cookie") == cookie_value, sniff_bodies[-1]

            # 5. Clearing must wipe storage so the next visit is back to a clean state.
            page.click("#cookie-toggle-btn")
            page.click("#cookie-clear-btn")
            page.wait_for_timeout(150)
            assert page.input_value("#custom-cookie-input") == ""
            page.reload()
            page.wait_for_selector("#custom-cookie-input", state="attached")
            assert page.input_value("#custom-cookie-input") == ""
            assert "has-cookie" not in (page.get_attribute("#cookie-toggle-btn", "class") or "")

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
