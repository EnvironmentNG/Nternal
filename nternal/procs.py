"""Cross-platform discovery of listening TCP sockets and their processes.

Linux uses /proc (no external tools, no privileges beyond the current user).
Windows uses ``netstat -ano`` plus ctypes for process details.
macOS falls back to lsof. Everything is best-effort and cached.
"""

from __future__ import annotations

import html
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

from .models import Listener
from .util import is_linux, is_macos, is_windows

CREATE_NO_WINDOW = 0x08000000 if is_windows() else 0

# Ports that are almost always development web servers. Only these are probed
# automatically; anything else is probed on demand from the UI.
COMMON_WEB_PORTS = {
    80, 443, 1080, 3000, 3001, 3333, 4000, 4200, 4321, 5000, 5001, 5173,
    5174, 5500, 5555, 6000, 7000, 7070, 8000, 8001, 8008, 8080, 8081, 8082,
    8088, 8090, 8091, 8443, 8888, 9000, 9090, 9200, 9229, 10000,
}


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _run(cmd: list[str], timeout: float = 10.0) -> str:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
            errors="replace",
        )
        return proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def split_host_port(value: str) -> tuple[str, int] | None:
    """Split ``host:port`` handles ``0.0.0.0:80`` and ``[::]:80``."""
    value = (value or "").strip()
    if not value:
        return None
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port_text = rest.lstrip(":")
        try:
            return host, int(port_text)
        except ValueError:
            return None
    host, _, port_text = value.rpartition(":")
    if not host:
        return None
    try:
        return host, int(port_text)
    except ValueError:
        return None


def hex_to_ip(value: str, family: str) -> str:
    """Decode the hex addresses used by /proc/net/tcp{,6}."""
    raw = bytes.fromhex(value)
    if family == "ipv4" or len(raw) == 4:
        try:
            return socket.inet_ntoa(raw[::-1])
        except OSError:
            return value
    if len(raw) != 16:
        return value
    swapped = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
    try:
        ip = socket.inet_ntop(socket.AF_INET6, swapped)
    except OSError:
        return value
    # Render IPv4-mapped addresses the familiar way.
    if ip.startswith("::ffff:") and "." in ip:
        return ip[7:]
    return ip


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if is_windows():
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if is_linux():
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
            # Field 3 is the process state; field 2 (comm) may contain spaces.
            state = stat.rsplit(")", 1)[1].split()[0]
            if state == "Z":
                return False
        except (OSError, IndexError):
            pass
    return True


def _windows_pid_alive(pid: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return True


def _windows_can_kill(pid: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        PROCESS_TERMINATE = 0x0001
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def process_create_time(pid: int | None) -> float | None:
    """Best-effort process start time as a Unix timestamp (None if unknown)."""
    if not pid or pid <= 0:
        return None
    if is_windows():
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                created = wintypes.FILETIME()
                exited = wintypes.FILETIME()
                kernel = wintypes.FILETIME()
                user = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                ):
                    return None
                ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
                return ticks / 10_000_000.0 - 11644473600.0
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    if is_linux():
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
            field = stat.rsplit(")", 1)[1].split()[19]  # field 22 overall
            start_ticks = int(field)
            hz = os.sysconf("SC_CLK_TCK")
            btime = 0
            for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
            if btime:
                return btime + start_ticks / hz
        except (OSError, ValueError, IndexError):
            return None
    return None


def terminate_pid(pid: int | None, timeout: float = 6.0) -> tuple[bool, str]:
    """Gracefully then forcibly terminate a process. Returns (ok, message)."""
    if not pid or pid <= 0:
        return False, "No process id to terminate."
    if pid == os.getpid():
        return False, "Refusing to terminate Nternal itself."
    if not pid_alive(pid):
        return True, "Process already exited."

    if is_windows():
        # taskkill /T also stops child processes; no admin needed for own procs.
        # Without /F it often only posts a close request, so keep the grace
        # period short before forcing the tree down.
        _run(["taskkill", "/PID", str(pid), "/T"], timeout=min(timeout, 4))
        deadline = time.monotonic() + min(timeout, 1.5)
        while time.monotonic() < deadline:
            if not pid_alive(pid):
                return True, "Terminated."
            time.sleep(0.15)
        out = _run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=min(timeout, 4))
        time.sleep(0.2)
        if not pid_alive(pid):
            return True, "Force terminated."
        detail = out.strip().splitlines()
        return False, detail[-1] if detail else "Could not terminate process."

    try:
        os.kill(pid, signal.SIGTERM)
    except PermissionError:
        return False, "Permission denied - process belongs to another user (admin rights would be needed)."
    except ProcessLookupError:
        return True, "Process already exited."
    except OSError as exc:
        return False, str(exc)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True, "Terminated."
        time.sleep(0.12)
    try:
        os.kill(pid, signal.SIGKILL)
    except PermissionError:
        return False, "Permission denied while force-stopping."
    except OSError:
        pass
    time.sleep(0.25)
    if not pid_alive(pid):
        return True, "Force terminated."
    return False, "Process did not exit."


def pid_descendants(pid: int | None, max_depth: int = 10) -> set[int]:
    """Return ``pid`` plus all of its descendants (Linux via /proc)."""
    if not pid or pid <= 0:
        return set()
    if not is_linux():
        return {pid}
    parents: dict[int, int] = {}
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return {pid}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry.name}/stat").read_text(encoding="ascii", errors="replace")
            after = stat.rsplit(")", 1)[1].split()
            parents[int(entry.name)] = int(after[1])
        except (OSError, IndexError, ValueError):
            continue
    result = {pid}
    frontier = {pid}
    for _ in range(max_depth):
        children = {
            child for child, parent in parents.items()
            if parent in frontier and child not in result
        }
        if not children:
            break
        result |= children
        frontier = children
    return result


def is_descendant(pid: int | None, ancestor: int | None) -> bool:
    if not pid or not ancestor:
        return False
    return pid in pid_descendants(ancestor)


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_pid_tree(pid: int | None, timeout: float = 6.0) -> tuple[bool, str]:
    """Terminate a process group when the pid leads its own group."""
    if not pid or pid <= 0:
        return False, "No process id to terminate."
    if is_windows():
        return terminate_pid(pid, timeout=timeout)
    if not pid_alive(pid):
        # The leader may be gone while children live on in its group.
        try:
            pgid = os.getpgid(pid)
        except OSError:
            return True, "Process already exited."
    else:
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return True, "Process already exited."
        except OSError:
            return terminate_pid(pid, timeout=timeout)
    try:
        own = os.getpgid(0)
    except OSError:
        own = -1
    if pgid != pid or pgid == own:
        return terminate_pid(pid, timeout=timeout)
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "Process already exited."
    except PermissionError:
        return False, "Permission denied - process belongs to another user."
    except OSError as exc:
        return False, str(exc)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _group_exists(pgid):
            return True, "Stopped."
        time.sleep(0.12)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    time.sleep(0.3)
    if not _group_exists(pgid):
        return True, "Force stopped."
    return False, "Process group did not exit."


# ---------------------------------------------------------------------------
# Process details
# ---------------------------------------------------------------------------

_proc_info_cache: dict[int, tuple[float, dict]] = {}
_proc_info_lock = threading.Lock()


def process_details(pid: int | None) -> dict[str, str]:
    """Name, cmdline, cwd and user for a pid. Cached for a few seconds."""
    if not pid:
        return {"process": "", "cmdline": "", "cwd": "", "user": "", "uid": None}
    now = time.monotonic()
    with _proc_info_lock:
        hit = _proc_info_cache.get(pid)
        if hit and now - hit[0] < 3.0:
            return dict(hit[1])
    data = _process_details_uncached(pid)
    with _proc_info_lock:
        _proc_info_cache[pid] = (now, dict(data))
        if len(_proc_info_cache) > 1024:
            _proc_info_cache.clear()
    return data


def _process_details_uncached(pid: int) -> dict[str, str]:
    if is_linux():
        return _linux_process_details(pid)
    if is_windows():
        return {
            "process": _windows_process_name(pid),
            "cmdline": _windows_process_path(pid),
            "cwd": "",
            "user": "",
            "uid": None,
        }
    name = _run(["ps", "-p", str(pid), "-o", "comm="], timeout=2).strip()
    cmdline = _run(["ps", "-p", str(pid), "-o", "args="], timeout=2).strip()
    user = _run(["ps", "-p", str(pid), "-o", "user="], timeout=2).strip()
    return {"process": name, "cmdline": cmdline, "cwd": "", "user": user, "uid": None}


def _linux_process_details(pid: int) -> dict[str, str]:
    base = f"/proc/{pid}"
    name = ""
    try:
        name = Path(base, "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    cmdline = ""
    try:
        raw = Path(base, "cmdline").read_bytes()
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        pass
    cwd = ""
    try:
        cwd = os.readlink(f"{base}/cwd")
    except OSError:
        pass
    user = ""
    uid = None
    try:
        import pwd

        uid = os.stat(base).st_uid
        user = pwd.getpwuid(uid).pw_name
    except (OSError, KeyError, ImportError):
        pass
    return {"process": name, "cmdline": cmdline, "cwd": cwd, "user": user, "uid": uid}


_win_names: dict[int, str] = {}
_win_lock = threading.Lock()


def _windows_process_name(pid: int) -> str:
    with _win_lock:
        if pid in _win_names:
            return _win_names[pid]
    name = _windows_process_path(pid)
    name = os.path.basename(name) if name else ""
    with _win_lock:
        _win_names[pid] = name
    return name


def _windows_process_path(pid: int) -> str:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Listener backends
# ---------------------------------------------------------------------------

def _linux_inode_pids() -> dict[int, int]:
    """Map socket inode -> pid by walking /proc/<pid>/fd (own processes)."""
    mapping: dict[int, int] = {}
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return mapping
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        fd_dir = f"/proc/{entry.name}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                try:
                    mapping[int(target[8:-1])] = pid
                except ValueError:
                    continue
    return mapping


def _listeners_linux() -> list[Listener]:
    import pwd

    inode_pids = _linux_inode_pids()
    merged: dict[tuple[int, int | None, int], Listener] = {}
    users: dict[int, str] = {}
    for path, family in (("/proc/net/tcp", "ipv4"), ("/proc/net/tcp6", "ipv6")):
        try:
            text = Path(path).read_text(encoding="ascii", errors="replace")
        except OSError:
            continue
        for line in text.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":
                continue
            try:
                addr_hex, port_hex = parts[1].rsplit(":", 1)
                port = int(port_hex, 16)
                uid = int(parts[7])
                inode = int(parts[9])
            except (ValueError, IndexError):
                continue
            if port <= 0:
                continue
            pid = inode_pids.get(inode)
            address = hex_to_ip(addr_hex, family)
            key = (port, pid, uid if pid is None else 0)
            item = merged.get(key)
            if item is None:
                if uid not in users:
                    try:
                        users[uid] = pwd.getpwuid(uid).pw_name
                    except KeyError:
                        users[uid] = str(uid)
                item = Listener(
                    port=port,
                    pid=pid,
                    user=users[uid],
                    uid=uid,
                    family=family,
                    can_kill=bool(pid) and uid == os.getuid(),
                )
                if pid:
                    details = process_details(pid)
                    item.process = details["process"]
                    item.cmdline = details["cmdline"]
                    item.cwd = details["cwd"]
                merged[key] = item
            if address not in item.addresses:
                item.addresses.append(address)
            if family == "ipv4":
                item.family = "ipv4"
    return list(merged.values())


def _listeners_windows() -> list[Listener]:
    text = _run(["netstat", "-ano", "-p", "TCP"], timeout=12)
    merged: dict[tuple[int, int | None], Listener] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        # A listening socket has a remote port of 0. Filtering on that is
        # locale-independent (netstat localises the state word on some builds).
        remote = split_host_port(parts[2])
        if not remote or remote[1] != 0:
            continue
        parsed = split_host_port(parts[1])
        if not parsed:
            continue
        address, port = parsed
        if port <= 0:
            continue
        try:
            pid: int | None = int(parts[4])
        except ValueError:
            pid = None
        key = (port, pid)
        item = merged.get(key)
        if item is None:
            item = Listener(
                port=port,
                pid=pid,
                family="ipv6" if address and ":" in address else "ipv4",
                can_kill=bool(pid) and _windows_can_kill(pid),
            )
            if pid:
                details = process_details(pid)
                item.process = details["process"]
                item.cmdline = details["cmdline"]
            merged[key] = item
        if address not in item.addresses:
            item.addresses.append(address)
    return list(merged.values())


def _listeners_macos() -> list[Listener]:
    output = _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"], timeout=10)
    merged: dict[tuple[int, int | None], Listener] = {}
    pid: int | None = None
    command = ""
    for line in output.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p":
            try:
                pid = int(value)
            except ValueError:
                pid = None
            command = ""
        elif tag == "c":
            command = value
        elif tag == "n":
            parsed = split_host_port(value)
            if not parsed:
                continue
            address, port = parsed
            key = (port, pid)
            item = merged.get(key)
            if item is None:
                details = process_details(pid) if pid else {}
                item = Listener(
                    port=port,
                    pid=pid,
                    process=command or details.get("process", ""),
                    cmdline=details.get("cmdline", ""),
                    user=details.get("user", ""),
                    family="ipv6" if ":" in address else "ipv4",
                )
                merged[key] = item
            if address not in item.addresses:
                item.addresses.append(address)
    return list(merged.values())


def _listeners_unsupported() -> list[Listener]:
    return []


def scan_listeners() -> list[Listener]:
    if is_linux():
        return _listeners_linux()
    if is_windows():
        return _listeners_windows()
    if is_macos():
        return _listeners_macos()
    return _listeners_unsupported()


class PortScanner:
    """Short-lived cache around the platform listener scan."""

    def __init__(self, ttl: float = 1.2) -> None:
        self.ttl = ttl
        self._lock = threading.Lock()
        self._items: list[Listener] = []
        self._at = 0.0

    def all(self, force: bool = False) -> list[Listener]:
        now = time.monotonic()
        with self._lock:
            if not force and self._items and now - self._at < self.ttl:
                return list(self._items)
        items = scan_listeners()
        items.sort(key=lambda x: (x.port, x.pid or 0))
        with self._lock:
            self._items = items
            self._at = time.monotonic()
        return list(items)

    def on_port(self, port: int, force: bool = True) -> list[Listener]:
        return [item for item in self.all(force=force) if item.port == port]

    def invalidate(self) -> None:
        with self._lock:
            self._at = 0.0


# ---------------------------------------------------------------------------
# HTTP probing: what is this listener, really?
# ---------------------------------------------------------------------------

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_text(value: str, limit: int = 80) -> str:
    value = _TAG_RE.sub(" ", value or "")
    value = html.unescape(value)
    value = _WS_RE.sub(" ", value).strip()
    return value[:limit]


def http_identify(port: int, timeout: float = 0.7) -> dict:
    """Return {'web': bool, 'title': str, 'status': int, 'server': str}."""
    import http.client

    last_error = ""
    for host in ("127.0.0.1", "::1"):
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request(
                "GET",
                "/",
                headers={
                    "User-Agent": "Nternal/1.0 (local site manager)",
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Connection": "close",
                },
            )
            response = conn.getresponse()
            content_type = response.getheader("content-type", "") or ""
            status = int(response.status)
            server = (response.getheader("server") or "").strip()
            body = b""
            try:
                body = response.read(24576)
            except (OSError, http.client.HTTPException):
                # Headers arrived; a slow body must not hide a live web server.
                pass
            title = ""
            if body and ("html" in content_type.lower() or body.lstrip()[:1] == b"<"):
                text = body.decode("utf-8", "replace")
                match = _TITLE_RE.search(text)
                if match:
                    title = clean_text(match.group(1))
                else:
                    match = _H1_RE.search(text)
                    if match:
                        title = clean_text(match.group(1))
            if not title:
                reason = (response.reason or "").strip()
                title = reason if status < 400 else ""
            return {
                "web": True,
                "title": title,
                "status": status,
                "server": server,
            }
        except (OSError, http.client.HTTPException, ValueError) as exc:
            last_error = str(exc)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return {"web": False, "title": "", "status": 0, "server": "", "error": last_error}


class WebProbe:
    """Cached HTTP identification for listeners."""

    def __init__(self, ttl: float = 20.0) -> None:
        self.ttl = ttl
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[float, dict]] = {}

    def get(self, port: int, force: bool = False) -> dict:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(port)
            if hit and not force and now - hit[0] < self.ttl:
                return dict(hit[1])
        result = http_identify(port)
        with self._lock:
            self._cache[port] = (time.monotonic(), dict(result))
        return result

    def invalidate(self, port: int | None = None) -> None:
        with self._lock:
            if port is None:
                self._cache.clear()
            else:
                self._cache.pop(port, None)

    @staticmethod
    def auto_inspect(port: int) -> bool:
        return port in COMMON_WEB_PORTS


if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    for listener in scan_listeners():
        print(f"{listener.port:5d}  {listener.address:16s}  {listener.pid!s:>7}  "
              f"{listener.process}  {listener.cmdline[:70]}")
