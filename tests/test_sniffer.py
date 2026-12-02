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

# Minimal valid 1x1 PNG (67 bytes) and padded >3KB PNG payload for network filter tests.
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
LARGE_PNG = TINY_PNG + b"\x00" * 4096
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x11" * 8192)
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
                "<!doctype html><html><head><title>测试小众视频站</title></head><body>"
                '<video src="/media/demo.mp4" controls></video>'
                '<img src="/media/hd.png" width="600" height="400" />'
                '<img data-original="/media/lazy.png" width="800" height="600" />'
                '<img src="/media/pixel.png" width="1" height="1" />'
                '<iframe src="/embed"></iframe>'
                "<script>fetch('/media/master.m3u8');</script>"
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

        if self.path == "/media/demo.mp4":
            # Enforce Referer check to verify anti-hotlink header capture & proxy forwarding.
            referer = self.headers.get("Referer", "")
            if "127.0.0.1" not in referer:
                self.send_response(403)
                self.end_headers()
                return

            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes=0-15"):
                part = FAKE_MP4[:16]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", f"bytes 0-15/{len(FAKE_MP4)}")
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

        if self.path == "/media/master.m3u8":
            body = SAMPLE_M3U8.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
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
            html = (
                "<!doctype html><html><head><title>脚本链接过滤测试</title></head><body>"
                "<script>"
                "const placeholder = 'https://example.com/fake-placeholder.mp4';"
                "const dead = '" + f"http://127.0.0.1:{self.server.server_address[1]}/media/missing.mp4" + "';"
                "const fakeHtml = '" + f"http://127.0.0.1:{self.server.server_address[1]}/media/not_a_video.mp4" + "';"
                "play(" + f"'http://127.0.0.1:{self.server.server_address[1]}/media/demo.mp4');"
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

        bad_login = client.post("/api/auth/login", json={"pin": "wrong"})
        assert bad_login.status_code == 401

        ok_login = client.post("/api/auth/login", json={"pin": "my-pin-2026"})
        assert ok_login.status_code == 200
        assert client.get("/api/auth/status").json()["authenticated"] is True

        # SSRF still rejected after authentication.
        ssrf_res = client.post("/api/sniff", json={"url": "http://127.0.0.1:7860/"})
        assert ssrf_res.status_code == 400


def test_end_to_end_sniff_proxy_and_zip(tmp_path: Path, mock_site_url: str) -> None:
    cfg = Settings(access_pin="pin123", temp_dir=tmp_path, allow_private_urls=True)
    app = create_app(cfg)

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "pin123"}).status_code == 200

        res = client.post("/api/sniff", json={"url": mock_site_url})
        assert res.status_code == 200, res.text
        data = res.json()

        assert data["page_title"] == "测试小众视频站"
        video_urls = {v["url"]: v for v in data["videos"]}
        image_urls = {i["url"]: i for i in data["images"]}

        mp4_url = f"{mock_site_url}media/demo.mp4"
        hls_url = f"{mock_site_url}media/master.m3u8"
        assert mp4_url in video_urls
        assert hls_url in video_urls
        assert video_urls[hls_url]["is_hls"] is True
        assert video_urls[hls_url]["width"] == 1920
        assert video_urls[hls_url]["height"] == 1080

        # Verify DOM lazy image & iframe image captured.
        assert f"{mock_site_url}media/hd.png" in image_urls
        assert f"{mock_site_url}media/lazy.png" in image_urls
        assert f"{mock_site_url}media/iframe_pic.png" in image_urls

        # Verify anti-hotlink Referer proxy + Range partial streaming on MP4.
        mp4_id = video_urls[mp4_url]["id"]
        range_resp = client.get(f"/api/media/{mp4_id}", headers={"Range": "bytes=0-15"})
        assert range_resp.status_code == 206
        assert range_resp.content == FAKE_MP4[:16]

        dl_resp = client.get(f"/api/media/{mp4_id}?download=1")
        assert dl_resp.status_code == 200
        assert "attachment;" in dl_resp.headers["content-disposition"]
        assert dl_resp.content == FAKE_MP4

        # Verify multi-image ZIP download.
        img_ids = [
            image_urls[f"{mock_site_url}media/hd.png"]["id"],
            image_urls[f"{mock_site_url}media/iframe_pic.png"]["id"],
        ]
        zip_resp = client.post("/api/zip", json={"media_ids": img_ids, "archive_name": "gallery"})
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(BytesIO(zip_resp.content)) as zf:
            assert len(zf.namelist()) == 2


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

