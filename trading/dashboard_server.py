"""Single-file static server for the enhanced paper-trading dashboard.

Serves only ``data/paper_dashboard_enhanced.html`` — never exposes the rest of
the data directory (which contains private trade history and state files).

Usage:
    python -m trading.dashboard_server                # default port 8765
    python -m trading.dashboard_server --port 8765
"""

from __future__ import annotations

import argparse
import http.server
import socketserver
import sys
from pathlib import Path


ROUTES: dict[str, Path] = {
    "/":           Path("data/paper_dashboard_enhanced.html"),
    "/index.html": Path("data/paper_dashboard_enhanced.html"),
    "/v1":         Path("data/paper_dashboard_enhanced.html"),
    "/v2":         Path("data/paper_dashboard_v2_enhanced.html"),
}


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        target = ROUTES.get(path)
        if target is not None:
            try:
                content = target.read_bytes()
            except FileNotFoundError:
                self.send_error(503, "Dashboard not yet generated")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(content)
        elif path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok\n")
        else:
            self.send_error(404)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        # Quieter access log; cloudflared health checks would otherwise spam.
        if args and args[0] not in ("GET /healthz HTTP/1.1",):
            sys.stderr.write(
                "[%s] %s\n" % (self.log_date_time_string(), fmt % args)
            )


class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    with ReusableTCPServer((args.host, args.port), DashboardHandler) as httpd:
        print(f"Serving dashboard on http://{args.host}:{args.port}/", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("Shutting down.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
