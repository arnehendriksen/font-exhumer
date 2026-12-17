"""Opt-in end-to-end coverage for Playwright browser capture."""

import os
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import font_exhumer as exhumer

from test_core import make_font


@contextmanager
def runtime_font_server(font_data):
    page = b"""<!doctype html><body>A<script>
      setTimeout(async () => {
        const style = document.createElement('style');
        style.textContent = `@font-face { font-family: RuntimeFont;
          src: url('/runtime-font') format('truetype'); }`;
        document.head.appendChild(style);
        document.body.style.fontFamily = 'RuntimeFont';
        await document.fonts.load('16px RuntimeFont');
      }, 100);
    </script></body>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/":
                status, content_type, body = 200, "text/html", page
            elif self.path == "/runtime-font":
                status, content_type, body = 200, "font/ttf", font_data
            else:
                status, content_type, body = 404, "text/plain", b"not found"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@unittest.skipUnless(
    os.environ.get("FONT_EXHUMER_BROWSER_TEST") == "1",
    "set FONT_EXHUMER_BROWSER_TEST=1 for the Playwright integration test",
)
class BrowserCaptureTests(unittest.TestCase):
    def test_captures_font_injected_by_javascript(self):
        with tempfile.TemporaryDirectory() as temporary:
            font_path = Path(temporary) / "runtime.ttf"
            output = Path(temporary) / "output"
            make_font(font_path)
            with runtime_font_server(font_path.read_bytes()) as page_url:
                result = exhumer.main([
                    page_url,
                    "--browser",
                    "--browser-wait", "1",
                    "--output", str(output),
                ])
            self.assertEqual(result, 0)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["mode"], "browser+static")
            self.assertEqual(manifest["tool_version"], "3.0.0")
            self.assertEqual(manifest["summary"]["files"], 1)
            source = manifest["fonts"][0]["sources"][0]
            self.assertEqual(source["method"], "browser-network")
            self.assertTrue(source["url"].endswith("/runtime-font"))


if __name__ == "__main__":
    unittest.main()
