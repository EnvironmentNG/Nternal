"""Nternal test suite - stdlib unittest, no external services required."""

from __future__ import annotations

import http.client
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nternal.conflicts import detect_conflicts
from nternal.manager import SiteManager
from nternal.models import ConflictError, Listener, NternalError, Site, derive_software
from nternal.procs import (
    PortScanner,
    WebProbe,
    hex_to_ip,
    http_identify,
    is_descendant,
    pid_alive,
    pid_descendants,
    process_create_time,
    scan_listeners,
    split_host_port,
)
from nternal.server import App
from nternal.store import Store
from nternal.util import free_port, is_loopback_host, port_free


def quote_exe(path: str) -> str:
    """Quote a Python executable for the platform's shell used by sites."""
    if os.name == "nt":
        return f'"{path}"'
    return shlex.quote(path)


def make_tempdir(prefix: str) -> tempfile.TemporaryDirectory:
    """TemporaryDirectory that tolerates Windows file-handle release delays."""
    kwargs = {"prefix": prefix}
    if sys.version_info >= (3, 10):
        kwargs["ignore_cleanup_errors"] = True
    return tempfile.TemporaryDirectory(**kwargs)


def can_connect(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def listening_socket(port: int = 0, host: str = "127.0.0.1") -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(8)
    return sock, sock.getsockname()[1]


class TempStoreMixin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_tempdir(prefix="nternal-test-")
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "config.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()


class TestParsing(unittest.TestCase):
    def test_loopback_host_detection(self) -> None:
        for host in ("127.0.0.1", "127.9.9.9", "::1", "[::1]", "localhost"):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("0.0.0.0", "192.168.1.20", "example.com", "::"):
            self.assertFalse(is_loopback_host(host), host)

    def test_procs_imports_without_unix_pwd(self) -> None:
        # Windows has no `pwd` module; importing the app must not need it.
        code = (
            "import sys; sys.modules['pwd'] = None; "
            "import nternal.procs; import nternal.cli; print('ok')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ipv4_hex_little_endian(self) -> None:
        self.assertEqual(hex_to_ip("0100007F", "ipv4"), "127.0.0.1")
        self.assertEqual(hex_to_ip("00000000", "ipv4"), "0.0.0.0")

    def test_ipv6_hex(self) -> None:
        # ::1 in the /proc/net/tcp6 word-swapped representation.
        self.assertEqual(hex_to_ip("00000000000000000000000001000000", "ipv6"), "::1")
        self.assertEqual(hex_to_ip("00000000000000000000000000000000", "ipv6"), "::")

    def test_split_host_port(self) -> None:
        self.assertEqual(split_host_port("127.0.0.1:8080"), ("127.0.0.1", 8080))
        self.assertEqual(split_host_port("0.0.0.0:80"), ("0.0.0.0", 80))
        self.assertEqual(split_host_port("[::]:443"), ("::", 443))
        self.assertIsNone(split_host_port("nonsense"))
        self.assertIsNone(split_host_port(":8080"))

    def test_site_urls_and_validation(self) -> None:
        site = Site(name="  Blog  ", port=8000)
        self.assertEqual(site.name, "Blog")
        with self.assertRaises(NternalError):
            Site(name="X", port=0).validate()
        with self.assertRaises(NternalError):
            Site(name="X", port=70000).validate()
        self.assertEqual(Site(name="", port=80).name, "New site")

    def test_env_is_sanitised(self) -> None:
        site = Site(name="x", port=1, env={"A": "1", "PATH": "/evil"})
        self.assertEqual(site.env, {"A": "1"})

    def test_software_name_from_command(self) -> None:
        self.assertEqual(
            derive_software("python3", "/usr/bin/python3 -m http.server 8000"),
            "http.server",
        )
        self.assertEqual(
            derive_software("python3", "python3 -m uvicorn app:app --port 8000"),
            "uvicorn",
        )
        self.assertEqual(derive_software("node", "node /srv/server.js"), "server.js")
        self.assertEqual(derive_software("redis-server", "redis-server *:6379"), "redis-server")
        self.assertEqual(derive_software("python3", ""), "python3")


class TestStore(TempStoreMixin):
    def test_crud_and_reload(self) -> None:
        site = self.store.add(Site(name="Blog", port=8000, command="true"))
        self.assertEqual(len(self.store.sites()), 1)
        self.store.update(site.id, {"name": "Blog 2", "port": 8001})
        reloaded = Store(self.store.path)
        self.assertEqual(reloaded.sites()[0].name, "Blog 2")
        self.assertEqual(reloaded.sites()[0].port, 8001)
        reloaded.remove(site.id)
        self.assertEqual(Store(self.store.path).sites(), [])

    def test_find_by_name(self) -> None:
        self.store.add(Site(name="Intranet", port=8100, command="true"))
        self.assertEqual(self.store.find("intranet").port, 8100)

    def test_runtime_state(self) -> None:
        site = self.store.add(Site(name="X", port=8101, command="true"))
        self.store.set_runtime(site.id, {"pid": 1234, "started_at": 1.0})
        self.assertEqual(Store(self.store.path).runtime_for(site.id)["pid"], 1234)

    def test_watchdog_defaults_and_update(self) -> None:
        self.assertTrue(self.store.watchdog["enabled"])
        updated = self.store.update_watchdog({"interval": 2.5, "enabled": False})
        self.assertFalse(updated["enabled"])
        self.assertEqual(updated["interval"], 2.5)

    def test_listener_names_persist(self) -> None:
        self.store.set_listener_name(8000, "  My app  ")
        self.assertEqual(self.store.listener_name(8000), "My app")
        self.assertEqual(Store(self.store.path).listener_name(8000), "My app")
        self.store.set_listener_name(8000, "")
        self.assertEqual(self.store.listener_name(8000), "")
        with self.assertRaises(NternalError):
            self.store.set_listener_name(70000, "bad")

    def test_listener_colors_and_favorites_persist(self) -> None:
        self.store.set_listener_color(8000, "Green")
        self.store.set_favorite(8000, True)
        reloaded = Store(self.store.path)
        self.assertEqual(reloaded.listener_color(8000), "green")
        self.assertTrue(reloaded.is_favorite(8000))
        self.assertIn(8000, reloaded.favorite_ports())
        with self.assertRaises(NternalError):
            self.store.set_listener_color(8000, "taupe")
        reloaded.set_listener_color(8000, "")
        reloaded.set_favorite(8000, False)
        self.assertEqual(reloaded.listener_color(8000), "")
        self.assertFalse(reloaded.is_favorite(8000))

    def test_corrupt_config_recovers(self) -> None:
        self.store.path.write_text("{not json", encoding="utf-8")
        fresh = Store(self.store.path)
        self.assertEqual(fresh.sites(), [])


class TestConflicts(unittest.TestCase):
    def _site(self, name: str, port: int, sid: str) -> Site:
        return Site(id=sid, name=name, port=port, command="true")

    def test_duplicate_ports(self) -> None:
        sites = [self._site("A", 8000, "a"), self._site("B", 8000, "b")]
        entries = {s.id: {"status": "stopped", "pid": None, "healthy": False} for s in sites}
        conflicts = detect_conflicts(sites, entries, [])
        self.assertTrue(any(c.kind == "duplicate-port" for c in conflicts))
        self.assertTrue(all(c.severity == "critical" for c in conflicts if c.kind == "duplicate-port"))

    def test_port_taken_by_foreign_process(self) -> None:
        site = self._site("Blog", 8000, "a")
        entries = {"a": {"status": "stopped", "pid": None, "healthy": False}}
        listeners = [Listener(port=8000, pid=4242, process="node", user="dev")]
        conflicts = detect_conflicts([site], entries, listeners)
        taken = [c for c in conflicts if c.kind == "port-taken"]
        self.assertEqual(len(taken), 1)
        self.assertIn("node", taken[0].message)
        self.assertEqual(taken[0].pids, [4242])

    def test_shared_port(self) -> None:
        listeners = [
            Listener(port=9000, pid=1, process="a"),
            Listener(port=9000, pid=2, process="b"),
        ]
        conflicts = detect_conflicts([], {}, listeners)
        self.assertEqual([c.kind for c in conflicts], ["shared-port"])

    def test_healthy_site_port_not_conflict(self) -> None:
        site = self._site("Blog", 8000, "a")
        entries = {"a": {"status": "running", "pid": 10, "healthy": True}}
        listeners = [Listener(port=8000, pid=10, process="node")]
        self.assertEqual(detect_conflicts([site], entries, listeners), [])


class TestDiscovery(unittest.TestCase):
    def test_port_free_detects_bound_port(self) -> None:
        sock, port = listening_socket()
        try:
            self.assertFalse(port_free(port, host="127.0.0.1"))
        finally:
            sock.close()
            self.assertTrue(port_free(port, host="127.0.0.1"))

    def test_port_free_wildcard_and_specific(self) -> None:
        for bind_host, check_host in (
            ("0.0.0.0", "127.0.0.1"),
            ("127.0.0.1", "0.0.0.0"),
        ):
            sock, port = listening_socket(host=bind_host)
            try:
                self.assertFalse(port_free(port, host=check_host), (bind_host, check_host))
            finally:
                sock.close()
            self.assertTrue(port_free(port, host=check_host), (bind_host, check_host))

    def test_scan_finds_own_listener(self) -> None:
        sock, port = listening_socket()
        try:
            found = [item for item in scan_listeners() if item.port == port]
            self.assertTrue(found, "scanner did not see our listening socket")
            self.assertIn(os.getpid(), [item.pid for item in found])
        finally:
            sock.close()

    def test_pid_alive(self) -> None:
        self.assertTrue(pid_alive(os.getpid()))
        self.assertFalse(pid_alive(999_999_999))

    def test_process_create_time(self) -> None:
        created = process_create_time(os.getpid())
        self.assertIsNotNone(created)
        self.assertLess(abs(time.time() - created), 300)

    @unittest.skipUnless(sys.platform.startswith("linux"), "process tree is a Linux feature")
    def test_process_tree(self) -> None:
        import subprocess

        child = subprocess.Popen(["sleep", "5"])
        try:
            self.assertIn(child.pid, pid_descendants(os.getpid()))
            self.assertTrue(is_descendant(child.pid, os.getpid()))
            self.assertFalse(is_descendant(os.getpid(), child.pid))
        finally:
            child.terminate()
            child.wait(timeout=5)

    def test_http_identify(self) -> None:
        import http.server

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = b"<html><head><title>Hello Nternal</title></head><body>ok</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        port = free_port(9300, 9399)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = http_identify(port, timeout=2.0)
            self.assertTrue(result["web"])
            self.assertEqual(result["title"], "Hello Nternal")
            self.assertEqual(result["status"], 200)
        finally:
            server.shutdown()
            server.server_close()


class TestManager(TempStoreMixin):
    def setUp(self) -> None:
        super().setUp()
        self.manager = SiteManager(self.store, PortScanner(), WebProbe())
        self.port = free_port(9400, 9499)

    def tearDown(self) -> None:
        for site in self.store.sites():
            try:
                self.manager.stop(site.id)
            except Exception:
                pass
        self.manager.stop_watchdog()
        super().tearDown()

    def _python_server_site(self, name: str = "Test server") -> Site:
        command = f"{quote_exe(sys.executable)} -m http.server {{port}} --bind 127.0.0.1"
        return self.store.add(
            Site(name=name, port=self.port, command=command, cwd=str(self.root), keep_running=True)
        )

    def test_adoption_ignores_reused_pid(self) -> None:
        site = self.store.add(Site(name="Mine", port=self.port, command="true"))
        self.store.set_runtime(
            site.id,
            {"pid": os.getpid(), "started_at": time.time(), "create_time": 1.0},
        )
        manager = SiteManager(self.store, PortScanner(), WebProbe())
        self.assertEqual(manager.store.runtime_items(), [])
        manager.stop_watchdog()

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_log_files_are_private(self) -> None:
        site = self._python_server_site()
        self.manager.start(site.id)
        self.assertEqual(self.manager.log_file(site.id).stat().st_mode & 0o777, 0o600)

    def test_placeholder_arguments_are_quoted(self) -> None:
        site = Site(name="A & B", command="run {name} {cwd}", cwd="/tmp/a b")
        rendered = self.manager._substitute(site)
        if os.name == "nt":
            self.assertIn('"A & B"', rendered)
            self.assertIn('"/tmp/a b"', rendered)
        else:
            self.assertIn("'A & B'", rendered)
            self.assertIn("'/tmp/a b'", rendered)

    def test_start_probe_stop(self) -> None:
        site = self._python_server_site()
        self.manager.start(site.id)
        dead = time.time() + 8
        state = self.manager.snapshot()
        entry = next(item for item in state["sites"] if item["id"] == site.id)
        self.assertEqual(entry["status"], "running", entry)
        self.assertTrue(entry["healthy"])
        self.assertTrue(can_connect(self.port))

        self.manager.stop(site.id)
        self.assertFalse(can_connect(self.port), "port still accepts connections after stop")
        state = self.manager.snapshot()
        entry = next(item for item in state["sites"] if item["id"] == site.id)
        self.assertEqual(entry["status"], "stopped", entry)
        self.assertLess(time.time(), dead + 8)

    def test_port_conflict_blocks_start(self) -> None:
        sock, port = listening_socket()
        self.port = port
        self.addCleanup(sock.close)
        site = self._python_server_site("Conflicted")
        with self.assertRaises(ConflictError) as caught:
            self.manager.start(site.id)
        self.assertIn("in use", str(caught.exception))

    def test_ensure_all_starts_keep_running_sites(self) -> None:
        site = self._python_server_site("Ensured")
        report = self.manager.ensure_all(force=True)
        self.assertIn("Ensured", report["started"])
        self.assertTrue(report["ok"])
        self.assertTrue(self.manager._alive(site.id))

    def test_restart_changes_pid(self) -> None:
        site = self._python_server_site("Restartable")
        self.manager.start(site.id)
        first = self.manager._pid(site.id)
        self.manager.restart(site.id)
        second = self.manager._pid(site.id)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)

    def test_create_requires_command(self) -> None:
        with self.assertRaises(NternalError):
            self.manager.create_site({"name": "No command", "port": 1234})

    def test_invalid_port_is_rejected(self) -> None:
        with self.assertRaises(NternalError):
            self.manager.create_site({"name": "Bad port", "port": "abc", "command": "true"})
        with self.assertRaises(NternalError):
            self.manager.create_site({"name": "Bad port", "port": 99999, "command": "true"})

    def test_logs_are_captured(self) -> None:
        site = self.store.add(
            Site(
                name="Echo",
                port=self.port,
                command=(
                    f'{quote_exe(sys.executable)} -c '
                    f'"import time; print(\'hello-log\', flush=True); time.sleep(8)"'
                ),
            )
        )
        self.manager.start(site.id)
        time.sleep(0.6)
        data = self.manager.logs(site.id)
        self.assertIn("hello-log", "\n".join(line["text"] for line in data["lines"]))

    def test_snapshot_shape(self) -> None:
        self._python_server_site("Shape")
        state = self.manager.snapshot()
        for key in ("ts", "sites", "listeners", "conflicts", "summary", "system", "watchdog"):
            self.assertIn(key, state)
        self.assertIn("critical", state["summary"])
        json.dumps(state)  # must be serialisable


class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = make_tempdir(prefix="nternal-api-")
        cls.root = Path(cls.tmp.name)
        cls.app = App(cls.root / "config.json")
        cls.httpd = cls.app.bind("127.0.0.1", free_port(9500, 9599))
        cls.app.start(tray=False)
        cls.port = cls.httpd.server_port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.shutdown(stop_sites=True)
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def request(self, method, path, payload=None, token=True, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        body = json.dumps(payload).encode() if payload is not None else None
        head = dict(headers or {})
        if body is not None:
            head["Content-Type"] = "application/json"
        if token:
            head["X-Nternal-Token"] = self.app.token
        conn.request(method, path, body=body, headers=head)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, response, data

    def test_index_and_token(self) -> None:
        status, response, body = self.request("GET", "/", token=False)
        self.assertEqual(status, 200)
        self.assertIn(self.app.token.encode(), body)
        self.assertIn(b"Nternal", body)
        self.assertIn("Content-Security-Policy", response.headers)

    def test_state(self) -> None:
        status, _, body = self.request("GET", "/api/state", token=False)
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("sites", data)
        self.assertIn("summary", data)

    def test_rejects_foreign_host_header(self) -> None:
        status, _, _ = self.request(
            "GET", "/api/state", token=False, headers={"Host": "evil.example"}
        )
        self.assertEqual(status, 403)

    def test_rejects_dns_rebinding_mutation(self) -> None:
        status, _, _ = self.request(
            "POST",
            "/api/sites",
            {"name": "X", "port": 9700, "command": "true"},
            headers={"Host": "evil.example", "Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_mutation_requires_token(self) -> None:
        status, _, _ = self.request(
            "POST", "/api/sites", {"name": "X", "port": 9700, "command": "true"}, token=False
        )
        self.assertEqual(status, 403)

    def test_rejects_foreign_origin(self) -> None:
        status, _, _ = self.request(
            "POST",
            "/api/sites",
            {"name": "X", "port": 9700, "command": "true"},
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_create_start_stop_delete(self) -> None:
        port = free_port(9600, 9699)
        status, _, body = self.request(
            "POST",
            "/api/sites",
            {
                "name": "API site",
                "port": port,
                "command": f'{quote_exe(sys.executable)} -m http.server {{port}} --bind 127.0.0.1',
                "cwd": str(self.root),
            },
        )
        self.assertEqual(status, 200, body)
        site = json.loads(body)["site"]
        self.assertTrue(site["id"].startswith("s"))

        status, _, body = self.request("POST", f"/api/sites/{site['id']}/start")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["state"]["sites"][0]["status"], "running")

        status, _, body = self.request("POST", f"/api/sites/{site['id']}/stop")
        self.assertEqual(status, 200, body)

        status, _, body = self.request("DELETE", f"/api/sites/{site['id']}")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["state"]["sites"], [])

    def test_unknown_endpoint(self) -> None:
        status, _, _ = self.request("GET", "/api/nope", token=False)
        self.assertEqual(status, 404)

    def test_health(self) -> None:
        status, _, body = self.request("GET", "/api/health", token=False)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["app"], "nternal")

    def test_rename_listener_persists(self) -> None:
        status, _, body = self.request(
            "POST", "/api/listeners/name", {"port": 9711, "name": "  Docs  "}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self.app.store.listener_name(9711), "Docs")
        status, _, _ = self.request(
            "POST", "/api/listeners/name", {"port": 70000, "name": "bad"}
        )
        self.assertEqual(status, 400)

    def test_listener_color_and_favorite(self) -> None:
        status, _, body = self.request(
            "POST", "/api/listeners/color", {"port": 9711, "color": "blue"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self.app.store.listener_color(9711), "blue")
        status, _, _ = self.request(
            "POST", "/api/listeners/color", {"port": 9711, "color": "taupe"}
        )
        self.assertEqual(status, 400)
        status, _, body = self.request(
            "POST", "/api/listeners/favorite", {"port": 9711, "favorite": True}
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(self.app.store.is_favorite(9711))


class TestShutdownAPI(unittest.TestCase):
    def test_bind_refuses_non_loopback_by_default(self) -> None:
        tmp = make_tempdir(prefix="nternal-bind-")
        self.addCleanup(tmp.cleanup)
        app = App(Path(tmp.name) / "config.json")
        with self.assertRaises(NternalError):
            app.bind("0.0.0.0", free_port(9720, 9799))
        app.allow_remote = True
        app.bind_host = "192.168.1.20"
        self.assertTrue(app.host_allowed("192.168.1.20"))
        self.assertFalse(app.host_allowed("evil.example"))

    def test_shutdown_honours_stop_sites(self) -> None:
        tmp = make_tempdir(prefix="nternal-quit-")
        self.addCleanup(tmp.cleanup)
        app = App(Path(tmp.name) / "config.json")
        httpd = app.bind("127.0.0.1", free_port(9720, 9799))
        app.start(tray=False)
        port = httpd.server_port
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        time.sleep(0.2)

        def post(payload, token=True):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-Nternal-Token"] = app.token
            conn.request("POST", "/api/shutdown", body=json.dumps(payload), headers=headers)
            response = conn.getresponse()
            data = response.read()
            conn.close()
            return response.status, data

        status, _ = post({}, token=False)
        self.assertEqual(status, 403)
        status, body = post({"stop_sites": True})
        self.assertEqual(status, 200, body)
        self.assertIn("stopping managed sites", json.loads(body)["message"])
        for _ in range(60):
            if app._stop.is_set():
                break
            time.sleep(0.05)
        self.assertTrue(app._stop.is_set())
        thread.join(3)
        self.assertFalse(thread.is_alive())
        httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
