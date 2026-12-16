#!/usr/bin/env python3
"""serve.py：用 http 提供 client 網頁（瀏覽器不准 ES module 從 file:// 載入）。

接真的樹莓派時用這個（只用標準函式庫）：
  python3 client/serve.py                 # 開 http://localhost:8000/?ws=ws://<樹莓派 IP>:8765
  python3 client/serve.py --port 9000

mock_pi.py 也會用同一個 handler 自動開這個頁面。
"""

from __future__ import annotations

import argparse
import functools
import http.server
import socket
import threading
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parent


class Handler(http.server.SimpleHTTPRequestHandler):
    # Windows 的登錄檔可能把 .js 設成 text/plain，ES module 會載入失敗，所以自己指定（Python 3.9+ 優先用這個表）
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".woff2": "font/woff2",
        ".json": "application/json",
        ".svg": "image/svg+xml",
    }

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")  # 改了程式重新整理就生效
        super().end_headers()

    def log_message(self, format, *args):  # noqa: A002
        pass


def lan_ip() -> str | None:
    """這台電腦在區網的 IP（不會真的送封包）"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


def make_server(port: int, host: str = "0.0.0.0") -> http.server.ThreadingHTTPServer:
    handler = functools.partial(Handler, directory=str(CLIENT_DIR))
    return http.server.ThreadingHTTPServer((host, port), handler)


def start_in_thread(port: int, host: str = "0.0.0.0") -> http.server.ThreadingHTTPServer:
    httpd = make_server(port, host)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main():
    p = argparse.ArgumentParser(description="提供 EAI Demo client 網頁")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--host", default="0.0.0.0")
    a = p.parse_args()
    httpd = make_server(a.port, a.host)
    ip = lan_ip()
    print(f"client 網頁：http://localhost:{a.port}/")
    if ip:
        print(f"同網路的其他裝置：http://{ip}:{a.port}/（攝影機只能在 localhost 用）")
    print("網址加上 ?ws=ws://<樹莓派 IP>:8765 指定樹莓派，或開網頁後點右上角設定。Ctrl+C 結束。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
