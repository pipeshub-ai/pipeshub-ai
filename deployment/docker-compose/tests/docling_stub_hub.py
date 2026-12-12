"""A stand-in for the Hugging Face Hub that answers 404 to everything and appends each request line to a log file.
Used by docling_offline_first_parse.sh: an empty log proves no request was made; a non-empty one proves the stub
records what it is asked.

    python docling_stub_hub.py PORT LOGFILE
"""
from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def handler(log_path: str) -> type[BaseHTTPRequestHandler]:
    class Stub(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            with open(log_path, "a", encoding="utf-8") as log:
                log.write(f"{self.command} {self.path}\n")
            body = b'{"error":"not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_HEAD = do_POST = _answer

        def log_message(self, *args: object) -> None:
            pass

    return Stub


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), handler(sys.argv[2])).serve_forever()
