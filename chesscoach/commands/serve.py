"""``serve`` — localhost viewer + progress API (stdlib ``http.server`` only).

docs/DESIGN.md: a tiny local HTTP bridge instead of ``file://`` localStorage
hacks. Binds **127.0.0.1 by default and refuses anything routable** — this
process can write to ``data/`` and there is no authentication, so it must never
be reachable from the network.

Routes (docs/SCHEMAS.md "serve API")::

    GET  /               -> viewer/index.html
    GET  /<path>         -> static file under viewer/ (no traversal, no symlinks out)
    GET  /api/drills     -> data/drills/drills.json
    GET  /api/summary    -> data/patterns/summary.json
    GET  /api/progress   -> data/drills/progress.json
    POST /api/progress   -> append one attempt, atomically; echoes {"ok", "attempts"}

Everything is served ``Cache-Control: no-store`` so re-running ``drills`` shows
up on a plain refresh.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .. import paths
from ..jsonio import read_json, utc_now_iso, write_json_atomic

DEFAULT_PORT = 8642
DEFAULT_HOST = "127.0.0.1"

#: Only these may ever be bound — see the module docstring.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", ""})

VALID_RESULTS = frozenset({"pass", "fail", "timeout"})
MAX_BODY_BYTES = 64 * 1024

#: Host names a request may claim. Binding loopback is not enough on its own:
#: a page on any origin can point a DNS name at 127.0.0.1 and reach this server
#: with whatever Host it likes ("DNS rebinding"), so the Host header is checked
#: too and anything else is refused outright.
ALLOWED_HOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", ""})
#: Origins allowed to POST. A browser attaches Origin to cross-site writes, so
#: a foreign page cannot silently append attempts to progress.json.
ALLOWED_ORIGIN_HOSTS = ALLOWED_HOST_NAMES - {""}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".txt": "text/plain; charset=utf-8",
}

#: Serialized so two concurrent POSTs can't lose an attempt (read-modify-write).
_progress_lock = threading.Lock()


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Baseline flags, with our own port default (``__main__`` resolves conflicts)."""
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to listen on (default {DEFAULT_PORT})")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="loopback address to bind (default 127.0.0.1)")
    parser.add_argument("--open", action="store_true",
                        help="open the viewer in your browser")


# ------------------------------------------------------------------ progress


def read_progress() -> dict[str, Any]:
    data = read_json(paths.PROGRESS_PATH, default=None)
    if not isinstance(data, dict) or not isinstance(data.get("attempts"), list):
        return {"attempts": []}
    return data


def validate_attempt(raw: Any) -> dict[str, Any]:
    """Coerce one POSTed attempt to the schema shape, or raise ``ValueError``."""
    if not isinstance(raw, dict):
        raise ValueError("body must be a JSON object")
    drill_id = raw.get("drill_id")
    if not isinstance(drill_id, str) or not drill_id.strip():
        raise ValueError("drill_id must be a non-empty string")
    result = raw.get("result")
    if result not in VALID_RESULTS:
        raise ValueError(f"result must be one of {sorted(VALID_RESULTS)}")
    move_uci = raw.get("move_uci")
    if move_uci is not None and not isinstance(move_uci, str):
        raise ValueError("move_uci must be a string or null")
    try:
        ms = int(raw.get("ms") or 0)
    except (TypeError, ValueError):
        raise ValueError("ms must be an integer") from None
    ts = raw.get("ts")
    if not isinstance(ts, str) or not ts:
        ts = utc_now_iso()
    return {
        "drill_id": drill_id.strip()[:64],
        "ts": ts[:64],
        "result": result,
        "move_uci": (move_uci or None),
        "ms": max(0, ms),
    }


def host_is_local(host_header: str | None) -> bool:
    """Is a ``Host:`` header one of the loopback names? (port ignored)

    >>> host_is_local("127.0.0.1:8642"), host_is_local("localhost")
    (True, True)
    >>> host_is_local("[::1]:8642"), host_is_local("evil.example.com")
    (True, False)
    """
    return _host_name(host_header) in ALLOWED_HOST_NAMES


def origin_is_local(origin: str | None) -> bool:
    """Is an ``Origin:`` header a loopback origin? ``null`` and junk are not.

    >>> origin_is_local("http://localhost:8642"), origin_is_local("http://[::1]:1")
    (True, True)
    >>> origin_is_local("https://evil.example.com"), origin_is_local("null")
    (False, False)
    """
    if not origin:
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https"):
        return False
    return _host_name(parsed.netloc) in ALLOWED_ORIGIN_HOSTS


def _host_name(value: str | None) -> str:
    """Host portion of ``host[:port]`` / ``[v6]:port``, lowercased."""
    host = (value or "").strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end >= 0 else host
    return host.rsplit(":", 1)[0] if ":" in host else host


def append_attempt(attempt: dict[str, Any]) -> int:
    """Append one validated attempt; returns the new total. Atomic write."""
    with _progress_lock:
        progress = read_progress()
        progress["attempts"].append(attempt)
        write_json_atomic(paths.PROGRESS_PATH, progress)
        return len(progress["attempts"])


# -------------------------------------------------------------------- handler


class Handler(BaseHTTPRequestHandler):
    server_version = "chesscoach"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    quiet = False

    # ------------------------------------------------------------- plumbing

    def log_message(self, fmt: str, *fmt_args: Any) -> None:  # noqa: A003
        if not self.quiet:
            sys.stderr.write("  %s %s\n" % (self.address_string(), fmt % fmt_args))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # regenerating drills must show up on a refresh, so nothing is cached
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _json_file(self, path: Path, empty: Any) -> None:
        """Stream a data file, falling back to *empty* when it isn't generated yet."""
        if not path.exists():
            self._json(empty)
            return
        try:
            body = path.read_bytes()
        except OSError as exc:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
            return
        self._send(HTTPStatus.OK, body, "application/json; charset=utf-8")

    # ------------------------------------------------------------------ GET

    def _reject_foreign_host(self) -> bool:
        """403 + True when the request claims a non-loopback ``Host``."""
        if host_is_local(self.headers.get("Host")):
            return False
        self._error(HTTPStatus.FORBIDDEN, "this server only answers to localhost")
        return True

    def do_GET(self) -> None:  # noqa: N802
        if self._reject_foreign_host():
            return
        route = unquote(urlparse(self.path).path)
        if route == "/api/drills":
            return self._json_file(
                paths.DRILLS_PATH,
                {"generated_at": None, "engine_id": None, "drills": []},
            )
        if route == "/api/summary":
            return self._json_file(paths.SUMMARY_PATH, {})
        if route == "/api/progress":
            return self._json_file(paths.PROGRESS_PATH, {"attempts": []})
        if route.startswith("/api/"):
            return self._error(HTTPStatus.NOT_FOUND, f"no such endpoint: {route}")
        return self._static(route)

    do_HEAD = do_GET

    def _static(self, route: str) -> None:
        if route in ("", "/"):
            route = "/index.html"
        target = (paths.VIEWER / route.lstrip("/")).resolve()
        root = paths.VIEWER.resolve()
        if target != root and root not in target.parents:
            return self._error(HTTPStatus.FORBIDDEN, "path outside viewer/")
        if not target.is_file():
            return self._error(HTTPStatus.NOT_FOUND, f"not found: {route}")
        try:
            body = target.read_bytes()
        except OSError as exc:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
        ctype = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send(HTTPStatus.OK, body, ctype)

    # ----------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        if self._reject_foreign_host():
            return
        route = unquote(urlparse(self.path).path)
        if route != "/api/progress":
            return self._error(HTTPStatus.NOT_FOUND, f"no such endpoint: {route}")
        # An Origin header means a browser considered this a cross-context write;
        # only our own viewer may make it. No Origin at all (curl, same-origin
        # form-less fetch in older browsers) is left alone deliberately.
        origin = self.headers.get("Origin")
        if origin is not None and not origin_is_local(origin):
            return self._error(HTTPStatus.FORBIDDEN, f"origin not allowed: {origin}")
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return self._error(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json"
            )
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "bad Content-Length")
        if length <= 0:
            return self._error(HTTPStatus.BAD_REQUEST, "empty body")
        if length > MAX_BODY_BYTES:
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
        try:
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._error(HTTPStatus.BAD_REQUEST, f"invalid JSON: {exc}")
        try:
            attempt = validate_attempt(raw)
        except ValueError as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        try:
            total = append_attempt(attempt)
        except OSError as exc:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
        self._json({"ok": True, "attempts": total, "attempt": attempt})


# --------------------------------------------------------------------- main


def build_server(host: str, port: int, *, quiet: bool = False) -> ThreadingHTTPServer:
    """Bind a loopback-only server; raises ``ValueError`` for non-loopback hosts."""
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"refusing to bind {host!r}: serve writes to data/ and has no auth, "
            "so it is loopback-only (127.0.0.1 / ::1 / localhost)."
        )
    handler = type("BoundHandler", (Handler,), {"quiet": quiet})
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    return ThreadingHTTPServer((host or DEFAULT_HOST, int(port)), handler)


def main(args: argparse.Namespace) -> int:
    host = getattr(args, "host", DEFAULT_HOST) or DEFAULT_HOST
    port = int(getattr(args, "port", DEFAULT_PORT) or DEFAULT_PORT)

    if not (paths.VIEWER / "index.html").is_file():
        print(f"error: {paths.rel(paths.VIEWER / 'index.html')} is missing", file=sys.stderr)
        return 1
    if not paths.DRILLS_PATH.exists():
        print(
            f"warning: {paths.rel(paths.DRILLS_PATH)} not found — the viewer will be empty.\n"
            "  run: python -m chesscoach drills",
            file=sys.stderr,
        )

    try:
        httpd = build_server(host, port, quiet=not getattr(args, "verbose", False))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        extra = "  (another serve already running? try --port)" if _in_use(exc) else ""
        print(f"error: cannot bind {host}:{port}: {exc}\n{extra}".rstrip(), file=sys.stderr)
        return 1

    url = f"http://{'127.0.0.1' if host in ('', '::1') else host}:{httpd.server_address[1]}/"
    print(f"serving {paths.rel(paths.VIEWER)} at {url}")
    print("  GET /api/drills   GET /api/summary   GET|POST /api/progress")
    print("  Ctrl-C to stop")

    if getattr(args, "open", False):
        import webbrowser

        threading.Timer(0.3, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


def _in_use(exc: OSError) -> bool:
    import errno

    return exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None))


def free_port(host: str = DEFAULT_HOST) -> int:
    """An OS-assigned free port — used by tests and by ``/chess-practice``."""
    with socket.socket() as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
