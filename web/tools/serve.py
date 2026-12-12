"""Serve web/dist on 127.0.0.1 with the same headers as web/vercel.json (standard library only).

Usage (from the project root, after building):
    uv run python web/tools/serve.py --port 8765

Mirrors the parts of Vercel's static hosting the site relies on:
* every header rule in web/vercel.json ("source" patterns such as "/(.*)" and "/assets/(.*)"),
  so the production Content-Security-Policy is enforced locally;
* cleanUrls: "/foo" serves foo.html and "/foo.html" redirects (308) to "/foo";
* trailingSlash false: "/foo/" redirects (308) to "/foo";
* unknown paths answer 404 with 404.html; no directory listings; GET and HEAD only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

WEB = Path(__file__).resolve().parent.parent
DEFAULT_DIST = WEB / "dist"
VERCEL = WEB / "vercel.json"

TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml",
    ".woff2": "font/woff2",
    ".webmanifest": "application/manifest+json",
}


def source_to_regex(source: str) -> re.Pattern[str]:
    """Vercel "source" patterns used here are path-to-regexp with regex groups; ':name' becomes one segment."""
    pattern = re.sub(r":([A-Za-z_]\w*)\*", r"(?P<\1>.*)", source)
    pattern = re.sub(r":([A-Za-z_]\w*)", r"(?P<\1>[^/]+)", pattern)
    return re.compile(pattern)


def load_rules(path: Path) -> tuple[list[tuple[re.Pattern[str], list[tuple[str, str]]]], dict]:
    config = json.loads(path.read_text(encoding="utf-8"))
    rules = []
    for rule in config.get("headers", []):
        headers = [(h["key"], h["value"]) for h in rule.get("headers", [])]
        rules.append((source_to_regex(rule["source"]), headers))
    return rules, config


def make_handler(root: Path, rules, config):
    clean_urls = bool(config.get("cleanUrls"))
    trailing_slash = config.get("trailingSlash")

    class Handler(SimpleHTTPRequestHandler):
        server_version = "fixveri-local"
        sys_version = ""
        extensions_map = {**SimpleHTTPRequestHandler.extensions_map, **TYPES}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        # -- headers
        def end_headers(self) -> None:
            path = urlsplit(self.path).path or "/"
            applied: dict[str, str] = {}
            for regex, headers in rules:
                if regex.fullmatch(path):
                    for key, value in headers:
                        applied[key] = value
            for key, value in applied.items():
                self.send_header(key, value)
            if "Cache-Control" not in applied:
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def guess_type(self, path):  # noqa: D401 - stdlib signature
            return TYPES.get(Path(str(path)).suffix.lower(), "application/octet-stream")

        # -- routing
        def _resolve(self, url_path: str) -> Path | None:
            rel = unquote(url_path).lstrip("/")
            candidate = (root / rel).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                return None
            if candidate.is_file():
                return candidate
            if candidate.is_dir() and (candidate / "index.html").is_file():
                return candidate / "index.html"
            if clean_urls and not rel.endswith("/"):
                html_file = Path(str(candidate) + ".html")
                if html_file.is_file():
                    return html_file
            return None

        def _redirect(self, location: str) -> None:
            self.send_response(HTTPStatus.PERMANENT_REDIRECT)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_file(self, file: Path, status: int = 200, head: bool = False) -> None:
            body = file.read_bytes()
            self.send_response(status)
            self.send_header("Content-Type", self.guess_type(file))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _handle(self, head: bool) -> None:
            parts = urlsplit(self.path)
            path = parts.path or "/"
            query = f"?{parts.query}" if parts.query else ""
            if trailing_slash is False and path != "/" and path.endswith("/"):
                return self._redirect(path.rstrip("/") + query)
            if clean_urls and path.endswith(".html"):
                target = path[: -len(".html")]
                if target.endswith("/index"):
                    target = target[: -len("index")]
                return self._redirect((target or "/") + query)
            file = self._resolve(path)
            if file is None:
                not_found = root / "404.html"
                if not_found.is_file():
                    return self._send_file(not_found, 404, head)
                self.send_error(404)
                return None
            return self._send_file(file, 200, head)

        def do_GET(self) -> None:  # noqa: N802
            self._handle(head=False)

        def do_HEAD(self) -> None:  # noqa: N802
            self._handle(head=True)

        def _method_not_allowed(self) -> None:
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _method_not_allowed  # noqa: N815

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write("[serve] %s %s\n" % (self.address_string(), fmt % args))

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve web/dist locally with the production headers.")
    parser.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (0 picks a free port)")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIST, help="directory to serve (default web/dist)")
    parser.add_argument("--config", type=Path, default=VERCEL, help="vercel.json with the header rules")
    args = parser.parse_args(argv)

    root = args.dir.resolve()
    if not (root / "index.html").is_file():
        print(f"[serve] {root} has no index.html; run: uv run python web/build.py --allow-pending", file=sys.stderr)
        return 1
    rules, config = load_rules(args.config)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(root, rules, config))
    host, port = server.server_address[:2]
    print(f"[serve] http://{host}:{port}/ (serving {root})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
