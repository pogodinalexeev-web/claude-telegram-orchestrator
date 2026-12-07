"""Run the existing mini-app handler independently of the Telegram polling loop."""
import argparse
import http.server
import json
import urllib.parse

from botctx import TOKEN
from vaultio import allowlist_owner
import pult


class PultHandler(http.server.BaseHTTPRequestHandler):
    """Мини-приложение пульта (08.10.2026): GET отдаёт страницу, POST …/api принимает
    initData от Telegram и действие. Вход проверяет подпись initData токеном бота
    и allowlist, дальше та же запись, что у кнопок /model (pult.apply)."""

    def _out(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path.endswith("/api"):
            self._out(405, b"POST only", "text/plain; charset=utf-8")
            return
        self._out(200, pult.PAGE_HTML.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not path.endswith("/api"):
            self._out(404, b"not found", "text/plain; charset=utf-8")
            return
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n > 1048576:  # 19.10.2026: было 16 КБ, сохранение документа из «Показа» не влезало
                raise ValueError("too big")
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("not an object")
            # 21.10.2026: пульт только хозяину. Allowlist пускает друзей поговорить с ботом,
            # а пульт меняет модель и движок и показывает метрики хозяина (слово хозяина после
            # того, как чужой человек нашёл бота поиском и открыл пульт).
            _owner = allowlist_owner()
            code, payload = pult.webapp_api(body, TOKEN, {_owner} if _owner else set())
        except Exception as e:
            code, payload = 400, {"ok": False, "error": f"bad request: {e}"}
        self._out(code, json.dumps(payload, ensure_ascii=False).encode(),
                  "application/json; charset=utf-8")

    def log_message(self, fmt, *args):
        pass  # запросы страницы журнал не засоряют, действия пишет pult.webapp_api


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=3069)
    args = parser.parse_args()
    http.server.ThreadingHTTPServer(("127.0.0.1", args.port), PultHandler).serve_forever()
