"""Embedded HTTP server: static web UI plus a small JSON API."""

from __future__ import annotations

import json
import logging
import mimetypes
import queue
import secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import util
from .hub import Hub
from .manager import SiteManager
from .models import NternalError
from .paths import web_dir
from .procs import PortScanner, WebProbe
from .store import Store, demo_site

log = logging.getLogger("nternal.server")


class App:
    """Owns the store, the manager, the hub and the HTTP server."""

    def __init__(self, config_path: str | Path | None = None) -> None:
        self.store = Store(config_path)
        self.hub = Hub()
        self.scanner = PortScanner()
        self.probe = WebProbe()
        self.token = secrets.token_urlsafe(24)
        self.manager = SiteManager(
            self.store, self.scanner, self.probe, on_change=self.notify
        )
        self.httpd: NternalHTTPServer | None = None
        self.bind_host = "127.0.0.1"
        self.allow_remote = False
        self._change = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._index: bytes | None = None
        self.tray = None

    # -- urls -------------------------------------------------------------
    @property
    def port(self) -> int:
        return self.httpd.server_port if self.httpd else int(self.store.server_settings["port"])

    @property
    def url(self) -> str:
        host = self.bind_host or "127.0.0.1"
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}/"

    def host_allowed(self, name: str | None) -> bool:
        """Only serve loopback hostnames unless remote access was explicit."""
        value = (name or "").strip().lower().rstrip(".")
        if not value:
            return True
        if value == "localhost" or value == "::1" or value.startswith("127."):
            return True
        if not self.allow_remote:
            return False
        wildcard = self.bind_host in ("0.0.0.0", "::")
        return wildcard or value == (self.bind_host or "").lower()

    def notify(self) -> None:
        self._change.set()

    # -- lifecycle --------------------------------------------------------
    def bind(
        self, host: str | None = None, port: int | None = None, allow_remote: bool = False
    ) -> NternalHTTPServer:
        settings = self.store.server_settings
        host = host or settings.get("host") or "127.0.0.1"
        if not allow_remote and not util.is_loopback_host(host):
            raise NternalError(
                f"Refusing to bind to {host}: Nternal controls local processes and "
                "is loopback-only by default. Use --allow-remote to override."
            )
        self.bind_host = host
        self.allow_remote = allow_remote
        start_port = int(port or settings.get("port") or 8787)
        start_port = max(1024, min(start_port, 65000))
        last_error: Exception | None = None
        for candidate in range(start_port, min(start_port + 40, 65535)):
            try:
                httpd = NternalHTTPServer((host, candidate), self)
                httpd.app = self
                self.httpd = httpd
                self.manager.self_port = candidate
                return httpd
            except OSError as exc:
                last_error = exc
        raise NternalError(
            f"Could not find a free port near {start_port}. Last error: {last_error}"
        )

    def start(self, tray: bool = False) -> None:
        for target, name in (
            (self._broadcast_loop, "broadcast"),
        ):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        self.manager.start_watchdog()
        if tray:
            try:
                from .tray import start_tray

                self.tray = start_tray(self)
            except Exception:
                log.exception("tray failed to start")

    def open_ui(self) -> None:
        if not util.open_browser(self.url) and util.is_windows():
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(
                    None,
                    f"Open Nternal in a browser:\n\n{self.url}",
                    "Nternal",
                    0x40,  # MB_ICONINFORMATION
                )
            except Exception:
                pass

    def open_favourites(self) -> None:
        for port in sorted(self.store.favorite_ports()):
            util.open_browser(f"http://127.0.0.1:{port}/")

    def ensure_all(self, force: bool = True) -> dict:
        return self.manager.ensure_all(force=force)

    def shutdown(self, stop_sites: bool = False) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        self._change.set()
        self.manager.shutdown(stop_sites=stop_sites)
        self.hub.close()
        if self.httpd is not None:
            thread = threading.Thread(target=self.httpd.shutdown, name="shutdown", daemon=True)
            thread.start()
        tray = self.tray
        self.tray = None
        if tray is not None:
            try:
                stopper = threading.Thread(target=tray.stop, name="tray-stop", daemon=True)
                stopper.start()
                # Give the backend a moment to remove the icon before the
                # process exits, otherwise Windows can leave a ghost icon.
                stopper.join(1.5)
            except Exception:
                pass

    # -- broadcasting -----------------------------------------------------
    def _broadcast_loop(self) -> None:
        first = True
        while not self._stop.is_set():
            triggered = self._change.wait(2.5 if not first else 0.05)
            self._change.clear()
            if self._stop.is_set():
                break
            first = False
            if not triggered and self.hub.clients == 0:
                continue
            try:
                state = self.manager.snapshot()
            except Exception:
                log.exception("failed to build state snapshot")
                continue
            self.hub.publish("state", state)

    # -- ui ---------------------------------------------------------------
    def index_html(self) -> bytes:
        if self._index is None:
            template = (web_dir() / "index.html").read_text(encoding="utf-8")
            template = template.replace("__NTERNAL_TOKEN__", self.token)
            template = template.replace("__NTERNAL_VERSION__", util.VERSION)
            self._index = template.encode("utf-8")
        return self._index


class NternalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    disable_nagle_algorithm = True

    def __init__(self, address, app: App) -> None:
        self.app = app
        super().__init__(address, Handler)

    def handle_error(self, request, client_address) -> None:  # pragma: no cover
        exc = __import__("sys").exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        log.debug("request error from %s: %s", client_address, exc)


CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
}

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


class Handler(BaseHTTPRequestHandler):
    server_version = f"Nternal/{util.VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def version_string(self) -> str:
        return self.server_version

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def setup(self) -> None:
        super().setup()
        try:
            import socket

            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def _headers(self, status: int, content_type: str, length: int | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _json(self, payload, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(data))
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status=status)

    def _host_ok(self) -> bool:
        """Reject Host headers that are not this machine's loopback name.

        This stops DNS-rebinding pages from reaching the local API even when
        they are served from an attacker-controlled hostname.
        """
        raw = (self.headers.get("Host") or "").strip()
        if not raw:
            return True
        name = urlparse(f"//{raw}").hostname or ""
        return self.app.host_allowed(name)

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        port = self.app.port
        allowed = {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        }
        host = (self.headers.get("Host") or "").strip()
        if host:
            # Also allow the host the client actually used (e.g. --host 0.0.0.0
            # reached through a LAN address). Cross-site origins still fail.
            allowed.add(f"http://{host}")
            allowed.add(f"https://{host}")
        return origin in allowed

    def _token_ok(self, allow_query: bool = False) -> bool:
        token = self.headers.get("X-Nternal-Token") or ""
        if allow_query:
            token = token or (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
        return bool(token) and secrets.compare_digest(token, self.app.token)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 1_000_000:
            raise NternalError("Request body is too large.")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise NternalError(f"Invalid JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise NternalError("Request body must be a JSON object.")
        return payload

    def _action(self, fn) -> None:
        try:
            result = fn()
        except NternalError as exc:
            self.app.notify()
            self._json({"ok": False, "error": str(exc)}, status=exc.status)
            return
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("API action failed")
            self._json({"ok": False, "error": str(exc)}, status=500)
            return
        self.app.notify()
        payload = {"ok": True}
        if isinstance(result, dict):
            payload.update(result)
        elif hasattr(result, "to_dict"):
            payload["site"] = result.to_dict()
        try:
            payload["state"] = self.app.manager.snapshot()
        except Exception:
            log.exception("failed to attach state to response")
        self._json(payload)

    # -- routing ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._host_ok():
            self._error("Host not allowed.", 403)
            return
        if not self._origin_ok():
            self._error("Origin not allowed.", 403)
            return
        try:
            if path in ("/", "/index.html"):
                self._serve_index()
            elif path == "/api/health":
                self._json({"ok": True, "app": "nternal", "version": util.VERSION})
            elif path == "/api/state":
                self._json(self.app.manager.snapshot())
            elif path == "/api/events":
                self._serve_events(parse_qs(parsed.query))
            elif path == "/api/settings":
                self._json({"ok": True, "watchdog": self.app.store.watchdog})
            elif path == "/api/sites":
                self._json({"ok": True, "sites": [s.to_dict() for s in self.app.store.sites()]})
            elif path.startswith("/api/sites/"):
                self._get_site_route(path)
            elif path.startswith("/api/"):
                self._error("Unknown endpoint.", 404)
            else:
                self._serve_static(path)
        except NternalError as exc:
            self._error(str(exc), exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # pragma: no cover
            log.exception("GET %s failed", path)
            self._error(str(exc), 500)

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok():
            self._error("Host not allowed.", 403)
            return
        if not self._origin_ok() or not self._token_ok():
            self._error("Not authorized. Reload the Nternal page.", 403)
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/sites":
                payload = self._read_json()
                self._action(lambda: self.app.manager.create_site(payload))
            elif path == "/api/sites/adopt":
                payload = self._read_json()
                self._action(
                    lambda: {
                        "message": "Adopted running process.",
                        "site": self.app.manager.adopt(
                            payload.get("pid"), int(payload.get("port", 0) or 0), payload.get("name")
                        ).to_dict(),
                    }
                )
            elif path == "/api/sites/start-all":
                self._action(lambda: self.app.manager.start_all())
            elif path == "/api/sites/stop-all":
                self._action(lambda: self.app.manager.stop_all())
            elif path.startswith("/api/sites/"):
                self._post_site_route(path)
            elif path == "/api/ensure":
                self._action(lambda: self.app.manager.ensure_all(force=True))
            elif path == "/api/scan":
                self.app.scanner.all(force=True)
                self.app.probe.invalidate()
                self._action(lambda: {"message": "Scan complete."})
            elif path == "/api/listeners/name":
                payload = self._read_json()
                try:
                    port = int(payload.get("port", 0) or 0)
                except (TypeError, ValueError):
                    self._error("Port must be a number between 1 and 65535.")
                    return

                def rename() -> dict:
                    saved = self.app.store.set_listener_name(port, payload.get("name"))
                    return {
                        "message": (
                            f'Port {port} renamed to "{saved}".'
                            if saved
                            else f"Name cleared for port {port}."
                        )
                    }

                self._action(rename)
            elif path == "/api/listeners/color":
                payload = self._read_json()
                try:
                    port = int(payload.get("port", 0) or 0)
                except (TypeError, ValueError):
                    self._error("Port must be a number between 1 and 65535.")
                    return

                def recolour() -> dict:
                    saved = self.app.store.set_listener_color(port, payload.get("color"))
                    return {
                        "message": (
                            f"Port {port} highlighted {saved}."
                            if saved
                            else f"Highlight cleared for port {port}."
                        )
                    }

                self._action(recolour)
            elif path == "/api/listeners/favorite":
                payload = self._read_json()
                try:
                    port = int(payload.get("port", 0) or 0)
                except (TypeError, ValueError):
                    self._error("Port must be a number between 1 and 65535.")
                    return
                favorite = bool(payload.get("favorite"))

                def pin() -> dict:
                    saved = self.app.store.set_favorite(port, favorite)
                    return {
                        "message": (
                            f"Port {port} pinned to the top."
                            if saved
                            else f"Port {port} unpinned."
                        )
                    }

                self._action(pin)
            elif path == "/api/listeners/probe":
                payload = self._read_json()
                port = int(payload.get("port", 0) or 0)
                self._action(lambda: {"probe": self.app.manager.probe_listener(port)})
            elif path == "/api/listeners/kill":
                payload = self._read_json()
                port = int(payload.get("port", 0) or 0)
                pid = payload.get("pid")
                pid = int(pid) if pid else None
                self._action(lambda: self.app.manager.kill_listener(pid, port))
            elif path == "/api/demo":
                self._action(self._create_demo)
            elif path == "/api/settings":
                payload = self._read_json()
                updated = self.app.store.update_watchdog(payload)
                self.app.notify()
                self._json({"ok": True, "watchdog": updated})
            elif path == "/api/shutdown":
                payload = self._read_json()
                stop_sites = bool(payload.get("stop_sites", False))
                self._json(
                    {
                        "ok": True,
                        "message": (
                            "Nternal is shutting down and stopping managed sites."
                            if stop_sites
                            else "Nternal is shutting down. Managed sites keep running."
                        ),
                    }
                )
                threading.Thread(
                    target=lambda: (time.sleep(0.3), self.app.shutdown(stop_sites)),
                    daemon=True,
                ).start()
            else:
                self._error("Unknown endpoint.", 404)
        except NternalError as exc:
            self._error(str(exc), exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # pragma: no cover
            log.exception("POST %s failed", path)
            self._error(str(exc), 500)

    def do_PATCH(self) -> None:  # noqa: N802
        if not self._host_ok():
            self._error("Host not allowed.", 403)
            return
        if not self._origin_ok() or not self._token_ok():
            self._error("Not authorized. Reload the Nternal page.", 403)
            return
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/sites/"):
                site_id = path.split("/")[3]
                payload = self._read_json()
                self._action(lambda: self.app.manager.update_site(site_id, payload))
            else:
                self._error("Unknown endpoint.", 404)
        except NternalError as exc:
            self._error(str(exc), exc.status)
        except Exception as exc:  # pragma: no cover
            log.exception("PATCH %s failed", path)
            self._error(str(exc), 500)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._host_ok():
            self._error("Host not allowed.", 403)
            return
        if not self._origin_ok() or not self._token_ok():
            self._error("Not authorized. Reload the Nternal page.", 403)
            return
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/sites/"):
                site_id = path.split("/")[3]
                self._action(lambda: self.app.manager.delete_site(site_id))
            else:
                self._error("Unknown endpoint.", 404)
        except NternalError as exc:
            self._error(str(exc), exc.status)
        except Exception as exc:  # pragma: no cover
            log.exception("DELETE %s failed", path)
            self._error(str(exc), 500)

    # -- route helpers ----------------------------------------------------
    def _get_site_route(self, path: str) -> None:
        parts = [part for part in path.split("/") if part]
        # /api/sites/<id>/logs
        if len(parts) == 4 and parts[3] == "logs":
            query = parse_qs(urlparse(self.path).query)
            after = int((query.get("after") or ["0"])[0] or 0)
            self._json({"ok": True, **self.app.manager.logs(parts[2], after=after)})
            return
        if len(parts) == 3:
            site = self.app.store.get(parts[2])
            self._json({"ok": True, "site": site.to_dict()})
            return
        self._error("Unknown endpoint.", 404)

    def _post_site_route(self, path: str) -> None:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 4:
            self._error("Unknown endpoint.", 404)
            return
        site_id, action = parts[2], parts[3]
        if action == "start":
            self._action(lambda: self.app.manager.start(site_id))
        elif action == "stop":
            self._action(lambda: self.app.manager.stop(site_id))
        elif action == "restart":
            self._action(lambda: self.app.manager.restart(site_id))
        elif action == "logs" and len(parts) == 5 and parts[4] == "clear":
            self.app.manager.clear_logs(site_id)
            self._action(lambda: {"message": "Log buffer cleared."})
        else:
            self._error("Unknown action.", 404)

    def _create_demo(self) -> dict:
        directory = util.state_dir() / "demo"
        port = util.free_port(8000, 8199)
        site = demo_site(directory, port)
        created = self.app.manager.create_site(site.to_dict())
        return {
            "message": f'Created "{created.name}" on port {created.port}. Press Start to run it.',
            "site": created.to_dict(),
        }

    # -- static files -----------------------------------------------------
    def _serve_index(self) -> None:
        data = self.app.index_html()
        self._headers(200, "text/html; charset=utf-8", len(data))
        self.wfile.write(data)

    def _serve_static(self, path: str) -> None:
        name = path.lstrip("/")
        root = web_dir().resolve()
        target = (root / name).resolve()
        if root not in target.parents or not target.is_file():
            self._error("Not found.", 404)
            return
        data = target.read_bytes()
        content_type = CONTENT_TYPES.get(target.suffix.lower())
        if content_type is None:
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self._headers(200, content_type, len(data))
        self.wfile.write(data)

    # -- SSE --------------------------------------------------------------
    def _sse_send(self, event: str, data) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        chunk = f"event: {event}\ndata: {payload}\n\n".encode("utf-8")
        self.wfile.write(chunk)
        self.wfile.flush()

    def _serve_events(self, query: dict) -> None:
        if not self._token_ok(allow_query=True):
            self._error("Not authorized. Reload the Nternal page.", 403)
            return
        client = self.app.hub.subscribe()
        if client is None:
            self._error("Too many live connections.", 503)
            return
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.close_connection = True
            self._sse_send("state", self.app.manager.snapshot())
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event, data = client.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if event == "close":
                    break
                self._sse_send(event, data)
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            return
        finally:
            self.app.hub.unsubscribe(client)


def check_existing(host: str, port: int, timeout: float = 0.3) -> bool:
    """Is another Nternal already serving this port?"""
    import http.client

    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        body = response.read(4096)
        return response.status == 200 and b'"nternal"' in body
    except (OSError, http.client.HTTPException):
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def find_existing(host: str = "127.0.0.1", start: int = 8787, span: int = 20) -> int | None:
    """Return the port of a running Nternal in the usual port range, if any."""
    start = max(1024, start)
    for port in range(start, min(start + span, 65535)):
        if check_existing(host, port):
            return port
    return None
