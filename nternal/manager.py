"""Site lifecycle: start, stop, probe, watchdog, adoption and snapshots."""

from __future__ import annotations

import http.client
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from .conflicts import detect_conflicts
from .models import ConflictError, Listener, NternalError, NotFound, Site, derive_software
from .procs import (
    PortScanner,
    WebProbe,
    is_descendant,
    pid_alive,
    process_create_time,
    process_details,
    terminate_pid,
    terminate_pid_tree,
)
from .store import Store
from .util import (
    ensure_dir,
    is_linux,
    is_windows,
    log_dir,
    monotonic,
    now,
    rel_time,
    strip_ansi,
)

log = logging.getLogger("nternal.manager")

LOG_LIMIT = 2000
_UNSAFE_SHELL = re.compile(r"[|;&<>`$\n\r]")
PLACEHOLDERS = ("{port}", "{name}", "{cwd}", "{python}", "{url}")


def _tcp_ok(port: int, timeout: float) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _http_ok(port: int, path: str, timeout: float) -> bool:
    for host in ("127.0.0.1", "::1"):
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", path or "/", headers={"User-Agent": "Nternal/1.0", "Connection": "close"})
            conn.getresponse()  # headers received = the server is alive
            return True
        except (OSError, http.client.HTTPException, ValueError):
            continue
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return False


class SiteManager:
    def __init__(
        self,
        store: Store,
        scanner: PortScanner | None = None,
        probe: WebProbe | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.scanner = scanner or PortScanner()
        self.probe = probe or WebProbe()
        self.on_change = on_change or (lambda: None)

        self._lock = threading.RLock()
        self._op_locks: dict[str, threading.Lock] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._adopted: dict[str, int] = {}
        self._adopted_root: dict[str, int] = {}
        self._started_at: dict[str, float] = {}
        self._restarts: dict[str, int] = {}
        self._retry_at: dict[str, float] = {}
        self._manual_stop: set[str] = set()
        self._stopping: set[str] = set()
        self._exit: dict[str, dict[str, Any]] = {}
        self._last_error: dict[str, str] = {}
        self._logs: dict[str, deque[tuple[int, str]]] = {}
        self._log_seq: dict[str, int] = {}
        self._log_global = 0
        self._log_positions: dict[str, int] = {}
        self._log_pending: dict[str, bytes] = {}
        self._log_tracked: set[str] = set()
        self._tail_stop = threading.Event()
        self._tail_thread: threading.Thread | None = None
        self._probe_cache: dict[str, tuple[tuple, float, bool]] = {}
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self.started_at = now()
        self.self_port: int | None = None
        try:
            self.log_dir = ensure_dir(log_dir() / "sites")
        except OSError:  # pragma: no cover - read-only home
            self.log_dir = ensure_dir(Path.home() / ".nternal" / "logs" / "sites")
        self._adopt_existing()
        self._load_logs_from_disk()

    # -- helpers ----------------------------------------------------------
    def _op_lock(self, site_id: str) -> threading.Lock:
        with self._lock:
            lock = self._op_locks.get(site_id)
            if lock is None:
                lock = threading.Lock()
                self._op_locks[site_id] = lock
            return lock

    def _changed(self) -> None:
        self.scanner.invalidate()
        try:
            self.on_change()
        except Exception:  # pragma: no cover - never break the manager on a UI hook
            log.exception("on_change hook failed")

    def _pid(self, site_id: str) -> int | None:
        with self._lock:
            proc = self._procs.get(site_id)
            if proc is not None:
                return proc.pid
            return self._adopted.get(site_id)

    def _alive(self, site_id: str) -> bool:
        with self._lock:
            proc = self._procs.get(site_id)
            if proc is not None:
                return proc.poll() is None
            pid = self._adopted.get(site_id)
        return bool(pid) and pid_alive(pid)

    def _log_path(self, site_id: str) -> deque[tuple[int, str]]:
        with self._lock:
            lines = self._logs.get(site_id)
            if lines is None:
                lines = deque(maxlen=LOG_LIMIT)
                self._logs[site_id] = lines
            return lines

    def _append_log(self, site_id: str, text: str) -> None:
        text = strip_ansi(text).rstrip()
        if not text:
            return
        with self._lock:
            lines = self._logs.get(site_id)
            if lines is None:
                lines = deque(maxlen=LOG_LIMIT)
                self._logs[site_id] = lines
            self._log_global += 1
            lines.append((self._log_global, text))
            self._log_seq[site_id] = self._log_global

    # -- per-site log files ----------------------------------------------
    def log_file(self, site_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", site_id)[:80] or "site"
        return self.log_dir / f"{safe}.log"

    def _prepare_log_file(self, site_id: str) -> Path | None:
        """Truncate a site's log and reset its in-memory view."""
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if not is_windows():
                try:
                    os.chmod(self.log_dir, 0o700)
                except OSError:
                    pass
            path = self.log_file(site_id)
            with open(path, "wb"):
                pass
            if not is_windows():
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
        except OSError:
            path = None
        with self._lock:
            self._logs[site_id] = deque(maxlen=LOG_LIMIT)
            self._log_positions[site_id] = 0
            self._log_pending[site_id] = b""
            if path is None:
                self._log_tracked.discard(site_id)
            else:
                self._log_tracked.add(site_id)
        self._ensure_tailer()
        return path

    def _load_logs_from_disk(self) -> None:
        for site in self.store.sites():
            path = self.log_file(site.id)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            try:
                with open(path, "rb") as handle:
                    start = max(0, size - 65_536)
                    handle.seek(start)
                    data = handle.read()
            except OSError:
                continue
            lines = data.split(b"\n")
            if start > 0 and lines:
                lines = lines[1:]  # drop a partial first line
            for raw in lines:
                self._append_log(site.id, raw.decode("utf-8", "replace"))
            with self._lock:
                self._log_positions[site.id] = size
                self._log_pending[site.id] = b""
                self._log_tracked.add(site.id)
        if self._log_tracked:
            self._ensure_tailer()

    def _read_log_file(self, site_id: str) -> None:
        path = self.log_file(site_id)
        try:
            size = path.stat().st_size
        except OSError:
            return
        with self._lock:
            position = self._log_positions.get(site_id, 0)
            if size < position:  # file was truncated
                position = 0
                self._log_pending[site_id] = b""
        if size <= position:
            return
        try:
            with open(path, "rb") as handle:
                handle.seek(position)
                chunk = handle.read(2_000_000)
                new_position = handle.tell()
        except OSError:
            return
        with self._lock:
            self._log_positions[site_id] = new_position
            pending = self._log_pending.get(site_id, b"") + chunk
            parts = pending.split(b"\n")
            remainder = parts.pop() if parts else b""
            self._log_pending[site_id] = remainder
        for raw in parts:
            self._append_log(site_id, raw.decode("utf-8", "replace"))

    def _ensure_tailer(self) -> None:
        if self._tail_thread is not None and self._tail_thread.is_alive():
            return
        self._tail_stop.clear()
        self._tail_thread = threading.Thread(target=self._tail_loop, name="log-tail", daemon=True)
        self._tail_thread.start()

    def _tail_loop(self) -> None:
        while not self._tail_stop.wait(0.4):
            with self._lock:
                site_ids = list(self._log_tracked)
            for site_id in site_ids:
                try:
                    self._read_log_file(site_id)
                except Exception:  # pragma: no cover - never kill the tailer
                    log.exception("log tail failed for %s", site_id)

    # -- adoption across restarts ----------------------------------------
    def _adopt_existing(self) -> None:
        listeners = self.scanner.all(force=True)
        for site_id, info in self.store.runtime_items():
            try:
                site = self.store.get(site_id)
            except NotFound:
                continue
            try:
                root_pid = int(info.get("pid") or 0)
            except (TypeError, ValueError):
                root_pid = 0
            if not root_pid or not pid_alive(root_pid):
                self.store.set_runtime(site_id, None)
                continue
            try:
                recorded_created = float(info.get("create_time") or 0)
            except (TypeError, ValueError):
                recorded_created = 0.0
            if recorded_created:
                actual_created = process_create_time(root_pid)
                if actual_created is None or abs(actual_created - recorded_created) > 2.0:
                    # The PID now belongs to a different process (PID reuse).
                    self.store.set_runtime(site_id, None)
                    continue
            on_port = [item for item in listeners if item.port == site.port and item.pid]
            match = next(
                (item for item in on_port if is_descendant(item.pid, root_pid)), None
            )
            if match is None and not recorded_created:
                # Legacy runtime entry without a creation time: only trust the
                # recorded PID when it owns the port. Never adopt "whatever is
                # on the port now".
                match = next((item for item in on_port if item.pid == root_pid), None)
                if match is None:
                    self.store.set_runtime(site_id, None)
                    continue
            with self._lock:
                if site_id not in self._procs:
                    self._adopted[site_id] = match.pid if match else root_pid
                    self._adopted_root[site_id] = root_pid
                    try:
                        self._started_at[site_id] = float(info.get("started_at") or now())
                    except (TypeError, ValueError):
                        self._started_at[site_id] = now()
                    log.info("re-attached to %s (pid %s)", site.name, match.pid if match else root_pid)

    # -- probing ----------------------------------------------------------
    def _probe_site(self, site: Site, timeout: float) -> bool:
        signature = (site.port, site.probe, site.health_path)
        cached = self._probe_cache.get(site.id)
        if cached and cached[0] == signature and monotonic() - cached[1] < 1.5:
            return cached[2]
        if site.probe == "none":
            result = True
        elif site.probe == "http":
            result = _http_ok(site.port, site.health_path, timeout)
        else:  # auto / tcp: a listening socket is enough
            result = _tcp_ok(site.port, timeout)
        self._probe_cache[site.id] = (signature, monotonic(), result)
        return result

    def _probe_many(self, sites: list[Site], timeout: float) -> dict[str, bool]:
        if not sites:
            return {}
        results: dict[str, bool] = {}
        workers = min(8, len(sites))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="probe") as pool:
            futures = {pool.submit(self._probe_site, site, timeout): site for site in sites}
            for future in as_completed(futures):
                site = futures[future]
                try:
                    results[site.id] = bool(future.result())
                except Exception:
                    results[site.id] = False
        return results

    # -- snapshot ---------------------------------------------------------
    def _reap(self) -> None:
        changed = False
        with self._lock:
            for site_id, pid in list(self._adopted.items()):
                if not pid_alive(pid):
                    self._adopted.pop(site_id, None)
                    self._adopted_root.pop(site_id, None)
                    self._started_at.pop(site_id, None)
                    try:
                        self.store.set_runtime(site_id, None)
                    except OSError:
                        pass
                    self._exit[site_id] = {"code": None, "requested": False, "at": now()}
                    if not self._last_error.get(site_id):
                        self._last_error[site_id] = "Process exited unexpectedly."
                    self._schedule_retry(site_id)
                    changed = True
        if changed:
            self._changed()

    def _schedule_retry(self, site_id: str) -> None:
        with self._lock:
            count = self._restarts.get(site_id, 0) + 1
            self._restarts[site_id] = count
            delay = min(60.0, float(2 ** min(count, 6)))
            self._retry_at[site_id] = monotonic() + delay

    def _entries(self, sites: list[Site], listeners: list[Listener]) -> tuple[list[dict], dict[str, dict]]:
        timeout = float(self.store.watchdog["probe_timeout"])
        alive_ids = {site.id for site in sites if self._alive(site.id)}
        probe_sites = [site for site in sites if site.id in alive_ids and site.enabled]
        probes = self._probe_many(probe_sites, timeout)
        by_port: dict[int, list[Listener]] = {}
        for item in listeners:
            by_port.setdefault(item.port, []).append(item)

        entries: list[dict] = []
        index: dict[str, dict] = {}
        for site in sites:
            pid = self._pid(site.id)
            alive = site.id in alive_ids
            started = self._started_at.get(site.id)
            uptime_seconds = max(0.0, now() - started) if alive and started else 0.0
            healthy = bool(probes.get(site.id, False)) if alive else False

            if not site.enabled:
                status = "disabled"
            elif alive:
                if healthy:
                    status = "running"
                elif uptime_seconds < 30:
                    status = "starting"
                else:
                    status = "unresponsive"
            else:
                info = self._exit.get(site.id) or {}
                if info and not info.get("requested") and info.get("code") not in (0, None):
                    status = "crashed"
                elif info and not info.get("requested") and info.get("code") is None and self._last_error.get(site.id):
                    status = "crashed"
                else:
                    status = "stopped"

            port_listeners = by_port.get(site.port, [])
            entry = {
                "id": site.id,
                "name": site.name,
                "port": site.port,
                "url": f"http://127.0.0.1:{site.port}/",
                "command": site.command,
                "cwd": site.cwd,
                "health_path": site.health_path,
                "probe": site.probe,
                "keep_running": site.keep_running,
                "enabled": site.enabled,
                "status": status,
                "alive": alive,
                "pid": pid,
                "port_pid": next((item.pid for item in port_listeners if item.pid), None),
                "uptime": rel_time(uptime_seconds) if alive else "",
                "uptime_seconds": round(uptime_seconds, 1),
                "restarts": self._restarts.get(site.id, 0),
                "healthy": healthy,
                "last_error": self._last_error.get(site.id, ""),
                "last_exit": self._exit.get(site.id),
                "logs": len(self._log_path(site.id)),
                "listening": bool(port_listeners),
                "retry_in": max(0, int(self._retry_at.get(site.id, 0) - monotonic())),
                "manual_stop": site.id in self._manual_stop,
                "created_at": site.created_at,
            }
            entries.append(entry)
            index[site.id] = entry

        entries.sort(key=lambda item: (not item["enabled"], item["name"].lower()))
        return entries, index

    def snapshot(self) -> dict[str, Any]:
        self._reap()
        sites = self.store.sites()
        listeners = self.scanner.all()
        entries, index = self._entries(sites, listeners)

        conflicts = detect_conflicts(sites, index, listeners)
        conflict_by_site: dict[str, list[str]] = {}
        for conflict in conflicts:
            for site_id in conflict.site_ids:
                conflict_by_site.setdefault(site_id, []).append(conflict.id)

        # Annotate listeners with the managed site that owns them.
        running_ports = {
            entry["port"]: entry["id"]
            for entry in entries
            if entry["status"] == "running"
        }
        listener_dicts = []
        for item in listeners:
            site_id = running_ports.get(item.port)
            if site_id is None:
                site_id = next(
                    (
                        entry["id"]
                        for entry in entries
                        if entry["port"] == item.port and entry["pid"] and entry["pid"] == item.pid
                    ),
                    None,
                )
            data = item.to_dict(site_id=site_id, self_port=self.self_port)
            listener_dicts.append(data)

        self._attach_web_titles(listeners, listener_dicts, sites)

        # Custom metadata is attached last so a page title cannot overwrite it.
        names = self.store.listener_names()
        colors = self.store.listener_colors()
        favorites = self.store.favorite_ports()
        for data in listener_dicts:
            key = str(data["port"])
            custom = names.get(key, "")
            data["custom_name"] = custom
            data["color"] = colors.get(key, "")
            data["favorite"] = data["port"] in favorites
            if custom:
                data["name"] = custom

        for entry in entries:
            entry["conflicts"] = conflict_by_site.get(entry["id"], [])

        running = sum(1 for entry in entries if entry["status"] == "running")
        summary = {
            "sites": len(entries),
            "enabled": sum(1 for entry in entries if entry["enabled"]),
            "running": running,
            "starting": sum(1 for entry in entries if entry["status"] == "starting"),
            "stopped": sum(1 for entry in entries if entry["status"] == "stopped"),
            "crashed": sum(1 for entry in entries if entry["status"] == "crashed"),
            "unresponsive": sum(1 for entry in entries if entry["status"] == "unresponsive"),
            "conflicts": len(conflicts),
            "critical": sum(1 for conflict in conflicts if conflict.severity == "critical"),
            "listeners": len(listener_dicts),
            "web": sum(1 for item in listener_dicts if item["web"]),
        }
        watchdog = self.store.watchdog
        return {
            "ts": now(),
            "version": _version(),
            "system": {
                "hostname": socket.gethostname(),
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "pid": os.getpid(),
                "manager_uptime": rel_time(now() - self.started_at),
                "self_url": f"http://127.0.0.1:{self.self_port}/" if self.self_port else "",
                "user": _user(),
            },
            "sites": entries,
            "listeners": listener_dicts,
            "conflicts": [conflict.to_dict() for conflict in conflicts],
            "summary": summary,
            "watchdog": {
                "enabled": watchdog["enabled"],
                "interval": watchdog["interval"],
                "max_restarts": watchdog["max_restarts"],
            },
        }

    def _attach_web_titles(
        self, listeners: list[Listener], listener_dicts: list[dict], sites: list[Site]
    ) -> None:
        managed_ports = {site.port for site in sites}
        candidates = []
        seen = set()
        for item, data in zip(listeners, listener_dicts):
            if item.port in seen:
                continue
            if item.port in managed_ports or self.probe.auto_inspect(item.port):
                candidates.append(item)
                seen.add(item.port)
        if not candidates:
            return
        results: dict[int, dict] = {}
        with ThreadPoolExecutor(max_workers=min(8, len(candidates)), thread_name_prefix="webprobe") as pool:
            futures = {pool.submit(self.probe.get, item.port): item.port for item in candidates}
            for future in as_completed(futures):
                port = futures[future]
                try:
                    results[port] = future.result()
                except Exception:
                    results[port] = {"web": False, "title": "", "status": 0}
        by_port = {item.port: item for item in candidates}
        for data in listener_dicts:
            hit = results.get(data["port"])
            if not hit:
                continue
            data["web"] = bool(hit.get("web"))
            data["title"] = hit.get("title", "")
            data["http_status"] = hit.get("status", 0)
            if data["title"]:
                data["name"] = data["title"]
            if hit.get("web") and not data["process"]:
                data["process"] = hit.get("server", "")
            source = by_port.get(data["port"])
            if source is not None:
                source.web = data["web"]
                source.title = data["title"]
                source.status = data.get("status", "")
                if data["title"]:
                    source.title = data["title"]

    # -- lifecycle --------------------------------------------------------
    def _substitute(self, site: Site) -> str:
        cwd = site.cwd or os.getcwd()
        command = site.command
        replacements = {
            "{port}": str(site.port),
            "{name}": _quote_arg(site.name),
            "{cwd}": _quote_arg(cwd),
            "{python}": _quoted_python(),
            "{url}": f"http://localhost:{site.port}",
        }
        for key, value in replacements.items():
            command = command.replace(key, value)
        return command

    def start(self, site_id: str, force: bool = False) -> dict[str, Any]:
        site = self.store.get(site_id)
        if not site.command:
            raise NternalError(
                "This site has no start command (it was adopted from a running process)."
            )
        if not site.enabled:
            raise NternalError("This site is disabled. Enable it before starting.")
        lock = self._op_lock(site_id)
        lock.acquire()
        try:
            if self._alive(site_id):
                raise ConflictError(f'"{site.name}" is already running.')

            blockers = [
                item for item in self.scanner.all(force=True)
                if item.port == site.port
            ]
            if blockers:
                first = blockers[0]
                owner = first.process or "another process"
                if first.pid:
                    owner += f" (pid {first.pid})"
                message = (
                    f'Port {site.port} is already in use by {owner}. '
                    f'Stop that process or give "{site.name}" another port.'
                )
                with self._lock:
                    self._last_error[site_id] = message
                raise ConflictError(message)

            cwd = site.cwd or None
            if cwd and not os.path.isdir(cwd):
                raise NternalError(f"Working directory does not exist: {cwd}")

            env = os.environ.copy()
            env.update(site.env)
            env.update({
                "PORT": str(site.port),
                "NTERNAL_PORT": str(site.port),
                "NTERNAL_SITE": site.name,
                "NTERNAL_URL": f"http://localhost:{site.port}",
                "PYTHONUNBUFFERED": "1",
            })
            command = self._substitute(site)
            creationflags = 0
            if is_windows():
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000
            log_file = self._prepare_log_file(site_id)
            header = f"$ {command}\n".encode("utf-8", "replace")
            if log_file is not None:
                try:
                    with open(log_file, "ab", buffering=0) as handle:
                        handle.write(header)
                except OSError:
                    pass
            output = subprocess.DEVNULL
            try:
                if log_file is not None:
                    output = open(log_file, "ab", buffering=0)
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=not is_windows(),
                    creationflags=creationflags,
                )
            except OSError as exc:
                raise NternalError(f"Could not start process: {exc}") from exc
            finally:
                if output is not subprocess.DEVNULL:
                    try:
                        output.close()
                    except OSError:
                        pass

            with self._lock:
                self._procs[site_id] = proc
                self._adopted.pop(site_id, None)
                self._adopted_root.pop(site_id, None)
                self._started_at[site_id] = now()
                self._manual_stop.discard(site_id)
                self._retry_at.pop(site_id, None)
                self._exit.pop(site_id, None)
                self._last_error.pop(site_id, None)
            self.store.set_runtime(
                site_id,
                {
                    "pid": proc.pid,
                    "started_at": now(),
                    "create_time": process_create_time(proc.pid) or 0,
                    "command": command,
                },
            )
            threading.Thread(
                target=self._watch_proc, args=(site_id, proc), name=f"watch-{site_id}", daemon=True
            ).start()

            # Surface instant failures (bad command, missing binary) right away.
            deadline = monotonic() + 0.45
            while monotonic() < deadline and proc.poll() is None:
                time.sleep(0.03)
            if proc.poll() is not None:
                code = proc.returncode
                tail = self.logs(site_id, after=0, limit=30)["lines"]
                message = f"Process exited immediately with code {code}."
                if tail:
                    message += " " + tail[-1]["text"][:300]
                with self._lock:
                    self._procs.pop(site_id, None)
                    self._started_at.pop(site_id, None)
                    self._exit[site_id] = {"code": code, "requested": False, "at": now()}
                    self._last_error[site_id] = message
                    self.store.set_runtime(site_id, None)
                raise NternalError(message)
            self._changed()
            return {"ok": True, "message": f'Started "{site.name}" on port {site.port}.', "pid": proc.pid}
        finally:
            lock.release()

    def _watch_proc(self, site_id: str, proc: subprocess.Popen) -> None:
        code = proc.wait()
        with self._lock:
            if self._procs.get(site_id) is not proc:
                return
            self._procs.pop(site_id, None)
            self._started_at.pop(site_id, None)
            requested = site_id in self._stopping or site_id in self._manual_stop
            self._stopping.discard(site_id)
            self._exit[site_id] = {"code": code, "requested": requested, "at": now()}
            try:
                self.store.set_runtime(site_id, None)
            except OSError:
                pass
            if not requested and code not in (0, None):
                self._last_error[site_id] = f"Process exited with code {code}."
                self._schedule_retry(site_id)
        marker = f"[nternal] process exited with code {code}"
        with self._lock:
            tracked = site_id in self._log_tracked
        if tracked:
            try:
                with open(self.log_file(site_id), "ab", buffering=0) as handle:
                    handle.write(f"\n{marker}\n".encode("utf-8", "replace"))
            except OSError:
                self._append_log(site_id, marker)
        else:
            self._append_log(site_id, marker)
        self._changed()

    def _terminate_tree(self, proc: subprocess.Popen) -> tuple[bool, str]:
        if proc.poll() is not None:
            return True, "Process already exited."
        if is_windows():
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T"],
                    capture_output=True,
                    timeout=4,
                    creationflags=0x08000000,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            # taskkill without /F often just posts a close request to console
            # apps, so do not wait long before forcing the tree down.
            for _ in range(15):
                if proc.poll() is not None:
                    return True, "Stopped."
                time.sleep(0.1)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=4,
                    creationflags=0x08000000,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return proc.poll() is not None, "Force stopped." if proc.poll() is not None else "Could not stop."

        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            return True, "Process already exited."
        except OSError:
            pgid = None
        # Never signal our own process group.
        if pgid and pgid != os.getpgid(0):
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError:
                pass
        else:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=6)
            return True, "Stopped."
        except subprocess.TimeoutExpired:
            pass
        if pgid and pgid != os.getpgid(0):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
            return True, "Force stopped."
        except subprocess.TimeoutExpired:
            return False, "Process did not exit."

    def stop(self, site_id: str, timeout: float = 8.0) -> dict[str, Any]:
        site = self.store.get(site_id)
        lock = self._op_lock(site_id)
        if not lock.acquire(blocking=False):
            raise ConflictError("Another action is already running for this site.")
        try:
            with self._lock:
                proc = self._procs.pop(site_id, None)
                adopted = self._adopted.pop(site_id, None)
                adopted_root = self._adopted_root.pop(site_id, None)
                pid = proc.pid if proc is not None else adopted
                self._started_at.pop(site_id, None)
                self._manual_stop.add(site_id)
                self._stopping.add(site_id)
                self._retry_at.pop(site_id, None)

            if proc is not None:
                ok, message = self._terminate_tree(proc)
            elif adopted_root:
                ok, message = terminate_pid_tree(adopted_root, timeout=timeout)
                if not ok and pid and pid != adopted_root:
                    ok, message = terminate_pid(pid, timeout=timeout)
            elif pid:
                ok, message = terminate_pid(pid, timeout=timeout)
            else:
                ok, message = True, "Already stopped."

            with self._lock:
                self._stopping.discard(site_id)
                self._exit[site_id] = {"code": 0, "requested": True, "at": now()}
                self._last_error.pop(site_id, None)
                try:
                    self.store.set_runtime(site_id, None)
                except OSError:
                    pass
            self._changed()
            if not ok:
                raise NternalError(message)
            return {"ok": True, "message": f'Stopped "{site.name}". {message}'.strip()}
        finally:
            lock.release()

    def restart(self, site_id: str) -> dict[str, Any]:
        site = self.store.get(site_id)
        if self._alive(site_id):
            self.stop(site_id)
        with self._lock:
            self._manual_stop.discard(site_id)
            self._restarts.pop(site_id, None)
        time.sleep(0.15)
        return self.start(site_id)
    # -- bulk operations --------------------------------------------------
    def ensure_all(self, force: bool = False) -> dict[str, Any]:
        watchdog = self.store.watchdog
        report: dict[str, Any] = {"started": [], "failed": [], "skipped": [], "ok": True}
        listeners = self.scanner.all(force=True)
        for site in self.store.sites():
            if not site.enabled:
                continue
            if not site.command:
                report["skipped"].append({"name": site.name, "reason": "no start command"})
                continue
            if not force and not site.keep_running:
                continue
            if not force and site.id in self._manual_stop:
                report["skipped"].append({"name": site.name, "reason": "stopped manually"})
                continue
            if self._alive(site.id):
                started = self._started_at.get(site.id)
                if started and now() - started > 30:
                    with self._lock:
                        self._restarts.pop(site.id, None)
                        self._retry_at.pop(site.id, None)
                continue
            if not force:
                retry_at = self._retry_at.get(site.id, 0)
                if retry_at > monotonic():
                    continue
                if self._restarts.get(site.id, 0) > int(watchdog["max_restarts"]):
                    report["skipped"].append(
                        {"name": site.name, "reason": "restart limit reached"}
                    )
                    continue
            blockers = [item for item in listeners if item.port == site.port]
            if blockers:
                first = blockers[0]
                owner = f"{first.process or 'another process'}"
                if first.pid:
                    owner += f" (pid {first.pid})"
                message = f"Port {site.port} is held by {owner}."
                with self._lock:
                    self._last_error[site.id] = message
                report["failed"].append({"name": site.name, "error": message})
                if not force:
                    self._schedule_retry(site.id)
                continue
            if force:
                with self._lock:
                    self._manual_stop.discard(site.id)
                    self._restarts.pop(site.id, None)
            try:
                self.start(site.id, force=force)
                report["started"].append(site.name)
            except NternalError as exc:
                with self._lock:
                    self._last_error[site.id] = str(exc)
                report["failed"].append({"name": site.name, "error": str(exc)})
                if not force:
                    self._schedule_retry(site.id)
        report["ok"] = not report["failed"]
        if report["started"] or report["failed"]:
            self._changed()
        return report

    def start_all(self) -> dict[str, Any]:
        return self.ensure_all(force=True)

    def stop_all(self, include_manual: bool = True) -> dict[str, Any]:
        stopped, failed = [], []
        for site in self.store.sites():
            if not self._alive(site.id):
                continue
            try:
                self.stop(site.id)
                stopped.append(site.name)
            except NternalError as exc:
                failed.append({"name": site.name, "error": str(exc)})
        return {"ok": not failed, "stopped": stopped, "failed": failed}

    # -- CRUD -------------------------------------------------------------
    @staticmethod
    def _coerce_port(payload: dict[str, Any]) -> None:
        if "port" not in payload:
            return
        try:
            value = int(payload["port"])
        except (TypeError, ValueError):
            raise NternalError("Port must be a number between 1 and 65535.")
        if not 1 <= value <= 65535:
            raise NternalError("Port must be a number between 1 and 65535.")
        payload["port"] = value

    def create_site(self, payload: dict[str, Any]) -> Site:
        data = dict(payload or {})
        data.pop("id", None)
        self._coerce_port(data)
        site = Site.from_dict(data)
        site.validate()
        if not site.command and not payload.get("allow_empty"):
            raise NternalError("A start command is required.")
        site = self.store.add(site)
        self._changed()
        return site

    def update_site(self, site_id: str, payload: dict[str, Any]) -> Site:
        site = self.store.get(site_id)
        patch = dict(payload or {})
        patch.pop("id", None)
        self._coerce_port(patch)
        if "env" in patch and not isinstance(patch["env"], dict):
            raise NternalError("env must be an object of NAME: value pairs.")
        if patch.get("port", site.port) != site.port and self._alive(site_id):
            raise ConflictError("Stop the site before changing its port.")
        updated = self.store.update(site_id, patch)
        self._changed()
        return updated

    def delete_site(self, site_id: str) -> Site:
        site = self.store.get(site_id)
        if self._alive(site_id):
            try:
                self.stop(site_id)
            except NternalError:
                pass
        removed = self.store.remove(site_id)
        with self._lock:
            self._logs.pop(site_id, None)
            self._started_at.pop(site_id, None)
            self._procs.pop(site_id, None)
            self._adopted.pop(site_id, None)
            self._adopted_root.pop(site_id, None)
            self._exit.pop(site_id, None)
            self._last_error.pop(site_id, None)
            self._probe_cache.pop(site_id, None)
            self._manual_stop.discard(site_id)
            self._log_tracked.discard(site_id)
            self._log_positions.pop(site_id, None)
            self._log_pending.pop(site_id, None)
        try:
            self.log_file(site_id).unlink(missing_ok=True)
        except OSError:
            pass
        self._changed()
        return removed

    def adopt(self, pid: int | None, port: int, name: str | None = None) -> Site:
        listeners = [item for item in self.scanner.all(force=True) if item.port == port]
        if pid:
            listeners = [item for item in listeners if item.pid == pid] or listeners
        if not listeners:
            raise NotFound(f"Nothing is listening on port {port} right now.")
        target = listeners[0]
        details = process_details(target.pid)
        title = ""
        try:
            title = self.probe.get(port, force=True).get("title", "")
        except Exception:
            title = ""
        custom = self.store.listener_name(port)
        software = derive_software(target.process, target.cmdline)
        guess = software if software and software != target.process else title
        site_name = (name or custom or guess or target.process or f"Site on {port}").strip()[:64]
        existing = {site.name.lower() for site in self.store.sites()}
        base = site_name
        counter = 2
        while site_name.lower() in existing:
            site_name = f"{base} {counter}"
            counter += 1
        cmdline = (details.get("cmdline") or target.cmdline or "").strip()
        command = cmdline if cmdline and not _UNSAFE_SHELL.search(cmdline) else ""
        site = Site(
            name=site_name,
            port=port,
            command=command,
            cwd=details.get("cwd") or target.cwd or "",
            probe="auto",
            keep_running=False,
        )
        with self._lock:
            # Ensure the pid is still the port owner before attaching.
            if target.pid and pid_alive(target.pid):
                self._adopted[site.id] = target.pid
                self._adopted_root[site.id] = target.pid
                self._started_at[site.id] = now()
            else:
                raise NternalError("That process exited before it could be adopted.")
            try:
                self.store.add(site)
                self._log_tracked.add(site.id)
                self._ensure_tailer()
            except Exception:
                self._adopted.pop(site.id, None)
                self._adopted_root.pop(site.id, None)
                self._started_at.pop(site.id, None)
                raise
            self.store.set_runtime(
            site.id,
            {
                "pid": target.pid,
                "started_at": now(),
                "create_time": process_create_time(target.pid) or 0,
            },
        )
        self._changed()
        return site

    # -- listeners --------------------------------------------------------
    def probe_listener(self, port: int) -> dict[str, Any]:
        result = self.probe.get(port, force=True)
        self._changed()
        return result

    def kill_listener(self, pid: int | None, port: int) -> dict[str, Any]:
        listeners = [item for item in self.scanner.all(force=True) if item.port == port]
        target = next((item for item in listeners if item.pid == pid), None) if pid else None
        if target is None:
            target = listeners[0] if listeners else None
        if target is None:
            return {"ok": True, "message": f"Nothing is listening on port {port} anymore."}
        target_pid = target.pid or pid

        # If this is a Nternal-managed process tree, stop it cleanly.
        managed_id = None
        with self._lock:
            for site_id, proc in self._procs.items():
                if proc.pid == target_pid:
                    managed_id = site_id
                    break
        if managed_id:
            try:
                site = self.store.get(managed_id)
            except NotFound:
                site = None
            self.stop(managed_id)
            name = site.name if site else managed_id
            return {"ok": True, "message": f'Stopped managed site "{name}".'}

        if target_pid is None:
            raise NternalError(
                "Nternal cannot see which process owns this socket (it belongs to another user)."
            )
        if not target.can_kill and target.pid != os.getpid():
            raise NternalError(
                f"Permission denied: {target.process or 'the process'} (pid {target_pid}) "
                "belongs to another user. Admin rights would be required."
            )
        ok, message = terminate_pid(target_pid)
        if not ok:
            raise NternalError(message)
        self.probe.invalidate(port)
        self._changed()
        return {"ok": True, "message": f"Terminated {target.process or 'process'} (pid {target_pid}). {message}".strip()}

    # -- logs -------------------------------------------------------------
    def logs(self, site_id: str, after: int = 0, limit: int = LOG_LIMIT) -> dict[str, Any]:
        self.store.get(site_id)  # 404 for unknown sites
        if site_id in self._log_tracked:
            self._read_log_file(site_id)
        with self._lock:
            lines = list(self._logs.get(site_id) or [])
        selected = [(seq, text) for seq, text in lines if seq > after]
        if limit and len(selected) > limit:
            selected = selected[-limit:]
        next_seq = selected[-1][0] if selected else after
        return {
            "site_id": site_id,
            "lines": [{"seq": seq, "text": text} for seq, text in selected],
            "next": next_seq,
            "total": len(selected),
        }

    def clear_logs(self, site_id: str) -> None:
        self.store.get(site_id)
        with self._lock:
            self._logs[site_id] = deque(maxlen=LOG_LIMIT)

    # -- watchdog ---------------------------------------------------------
    def start_watchdog(self) -> None:
        if self._watch_thread and self._watch_thread.is_alive():
            return
        self._watch_stop.clear()

        def loop() -> None:
            log.debug("watchdog started")
            while not self._watch_stop.is_set():
                interval = float(self.store.watchdog["interval"])
                if self._watch_stop.wait(interval):
                    break
                try:
                    if not self.store.watchdog["enabled"]:
                        continue
                    for site in self.store.sites():
                        if not site.enabled or not self._alive(site.id):
                            continue
                        started = self._started_at.get(site.id)
                        if started and now() - started > 30 and self._restarts.get(site.id):
                            with self._lock:
                                self._restarts.pop(site.id, None)
                                self._retry_at.pop(site.id, None)
                    self.ensure_all(force=False)
                except Exception:
                    log.exception("watchdog tick failed")

        self._watch_thread = threading.Thread(target=loop, name="watchdog", daemon=True)
        self._watch_thread.start()

    def stop_watchdog(self) -> None:
        self._watch_stop.set()

    def shutdown(self, stop_sites: bool = False) -> None:
        self.stop_watchdog()
        self._tail_stop.set()
        if stop_sites:
            try:
                self.stop_all()
            except Exception:
                log.exception("failed to stop sites on shutdown")


def _quote_arg(value: str) -> str:
    """Quote a placeholder value for cmd.exe (Windows) or a POSIX shell."""
    value = str(value)
    if is_windows():
        return f'"{value}"'
    import shlex

    return shlex.quote(value)


def _quoted_python() -> str:
    exe = sys.executable or "python3"
    return f'"{exe}"' if is_windows() or " " in exe else exe


def _version() -> str:
    from .util import VERSION

    return VERSION


def _user() -> str:
    try:
        import getpass

        return getpass.getuser()
    except Exception:
        return ""
