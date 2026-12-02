"""Small, dependency-free helpers shared across Nternal."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from typing import Any

APP_NAME = "Nternal"
VERSION = "1.0.3"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_SAFE_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")


def is_windows() -> bool:
    return os.name == "nt"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_loopback_host(host: str | None) -> bool:
    """True for localhost, 127.0.0.0/8 and ::1."""
    import ipaddress

    value = (host or "").strip().lower().rstrip(".")
    if value in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(value.strip("[]")).is_loopback
    except ValueError:
        return False


def home_dir() -> Path:
    """Per-user config directory. No admin rights, no system-wide writes."""
    override = os.environ.get("NTERNAL_HOME")
    if override:
        return Path(override).expanduser()
    if is_windows():
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "nternal"


def state_dir() -> Path:
    if is_windows():
        return home_dir() / "state"
    override = os.environ.get("NTERNAL_STATE")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "nternal"


def log_dir() -> Path:
    return state_dir() / "logs"


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    """Write JSON atomically so a crash never leaves a half-written config."""
    path = Path(path)
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        # Real-time antivirus scanners on Windows can briefly lock the temp
        # file; retry the atomic replace instead of failing the save.
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def port_free(port: int, host: str = "0.0.0.0", timeout: float = 0.2) -> bool:
    """True when nothing is listening on ``port`` for the given host."""
    # Windows can allow a wildcard bind even when 127.0.0.1 is already in use,
    # so probe loopback actively before trusting bind().
    for probe_host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((probe_host, port), timeout=min(timeout, 0.15)):
                return False
        except OSError:
            continue
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            # Prevent another socket from stealing the port during the check.
            option = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if option is not None:
                sock.setsockopt(socket.SOL_SOCKET, option, 1)
        else:
            # SO_REUSEADDR on Windows lets a second socket bind a port that is
            # already in use, which makes this check lie.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(timeout)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def free_port(start: int = 8000, end: int = 65535, host: str = "127.0.0.1") -> int:
    for port in range(max(1024, start), min(end, 65535) + 1):
        if port_free(port, host=host):
            return port
    raise RuntimeError("no free TCP port found")


def now() -> float:
    return time.time()


def monotonic() -> float:
    return time.monotonic()


def rel_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m" if seconds == 0 else f"{minutes}m {seconds}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text).replace("\r", "")


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def valid_site_id(value: str) -> bool:
    return bool(_SAFE_ID_RE.match(value or ""))


def site_url(port: int, path: str = "/") -> str:
    path = path or "/"
    if not path.startswith("/"):
        path = "/" + path
    return f"http://localhost:{port}{path}"


def open_browser(url: str) -> bool:
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:  # pragma: no cover - browser launch is best-effort
        return False


def executable() -> str:
    """Path to the Python interpreter, quoted for use inside a shell command."""
    exe = sys.executable or "python3"
    if " " in exe:
        return f'"{exe}"'
    return exe


def json_dumps(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)
