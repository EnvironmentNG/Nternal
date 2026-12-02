"""Data models for sites, listeners and conflicts."""

from __future__ import annotations

import dataclasses
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

PROBES = ("auto", "http", "tcp", "none")
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}

_MODULE_ARG = re.compile(r"(?:^|\s)-m\s+([A-Za-z_][\w.]*)")
_SCRIPT_ARG = re.compile(r"(?:^|\s)(\S+\.(?:py|js|mjs|cjs|ts|rb|php))(?:\s|$)", re.I)


def derive_software(process: str, cmdline: str) -> str:
    """Best-effort software name from a process command line.

    ``python -m http.server`` is really ``http.server``, not ``python3``.
    """
    line = (cmdline or "").strip()
    if line:
        match = _MODULE_ARG.search(line)
        if match:
            name = match.group(1).strip(".")
            if name:
                return "Nternal" if name.lower() == "nternal" else name[:40]
        match = _SCRIPT_ARG.search(line)
        if match:
            return os.path.basename(match.group(1))[:40]
    return (process or "").strip()[:40]


class NternalError(Exception):
    """Base class for errors that should be shown to the user."""

    status = 400


class NotFound(NternalError):
    status = 404


class ConflictError(NternalError):
    status = 409


def new_site_id() -> str:
    return "s" + secrets.token_hex(6)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_env(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in value.items():
        key = str(key).strip()
        if not key or key in ("PATH", "PYTHONPATH"):
            # Never let a site silently rewrite the environment it inherits.
            continue
        out[key] = str(val)
    return out


@dataclass
class Site:
    """A local service Nternal can start, watch and stop."""

    id: str = field(default_factory=new_site_id)
    name: str = "New site"
    port: int = 8000
    command: str = ""
    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    health_path: str = "/"
    probe: str = "auto"
    keep_running: bool = False
    enabled: bool = True
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        self.id = str(self.id or new_site_id())
        self.name = str(self.name or "New site").strip()[:64] or "New site"
        self.port = _as_int(self.port, 8000)
        self.command = str(self.command or "").strip()[:4000]
        self.cwd = str(self.cwd or "").strip()
        self.health_path = str(self.health_path or "/").strip()
        if not self.health_path.startswith("/"):
            self.health_path = "/" + self.health_path
        self.probe = self.probe if self.probe in PROBES else "auto"
        self.env = _clean_env(self.env)
        self.enabled = bool(self.enabled)
        self.keep_running = bool(self.keep_running)
        try:
            self.created_at = float(self.created_at)
        except (TypeError, ValueError):
            self.created_at = time.time()

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Site":
        if not isinstance(raw, dict):
            raise ValueError("site must be an object")
        return cls(
            id=str(raw.get("id") or new_site_id()),
            name=raw.get("name", "New site"),
            port=raw.get("port", 8000),
            command=raw.get("command", ""),
            cwd=raw.get("cwd", ""),
            env=raw.get("env", {}),
            health_path=raw.get("health_path", "/"),
            probe=raw.get("probe", "auto"),
            keep_running=raw.get("keep_running", False),
            enabled=raw.get("enabled", True),
            created_at=raw.get("created_at", time.time()),
        )

    def validate(self) -> None:
        if not self.name.strip():
            raise NternalError("Site name is required.")
        if len(self.name) > 64:
            raise NternalError("Site name must be 64 characters or fewer.")
        if not 1 <= self.port <= 65535:
            raise NternalError("Port must be between 1 and 65535.")
        if not self.command and not self.id:
            raise NternalError("Command is required.")

    def merge(self, patch: dict[str, Any]) -> "Site":
        """Return a validated copy with ``patch`` applied (partial updates)."""
        data = self.to_dict()
        allowed = {
            "name", "port", "command", "cwd", "env", "health_path",
            "probe", "keep_running", "enabled",
        }
        for key, value in (patch or {}).items():
            if key in allowed:
                data[key] = value
        site = Site.from_dict(data)
        site.id = self.id
        site.created_at = self.created_at
        site.validate()
        return site


@dataclass
class Listener:
    """A TCP socket in LISTEN state, merged per (port, pid)."""

    port: int
    pid: int | None = None
    process: str = ""
    cmdline: str = ""
    cwd: str = ""
    user: str = ""
    uid: int | None = None
    family: str = "ipv4"
    addresses: list[str] = field(default_factory=list)
    can_kill: bool = True
    # Filled in by the web prober.
    web: bool = False
    title: str = ""
    status: str = ""

    @property
    def address(self) -> str:
        if not self.addresses:
            return "0.0.0.0"
        if "0.0.0.0" in self.addresses:
            return "0.0.0.0"
        if "::" in self.addresses:
            return "::"
        for candidate in self.addresses:
            if candidate not in ("127.0.0.1", "::1"):
                return candidate
        return self.addresses[0]

    @property
    def display_name(self) -> str:
        return self.title or self.software or self.process or "unknown process"

    @property
    def software(self) -> str:
        return derive_software(self.process, self.cmdline)

    def to_dict(self, site_id: str | None = None, self_port: int | None = None) -> dict[str, Any]:
        return {
            "key": f"{self.port}:{self.pid if self.pid is not None else self.user}",
            "port": self.port,
            "address": self.address,
            "addresses": list(self.addresses),
            "pid": self.pid,
            "process": self.process,
            "software": self.software,
            "name": self.display_name,
            "cmdline": self.cmdline,
            "cwd": self.cwd,
            "user": self.user,
            "family": self.family,
            "can_kill": self.can_kill,
            "web": self.web,
            "title": self.title,
            "status": self.status,
            "site_id": site_id,
            "is_self": bool(self_port and self.port == self_port and self.pid == _own_pid()),
        }


def _own_pid() -> int:
    import os

    return os.getpid()


@dataclass
class Conflict:
    id: str
    kind: str
    severity: str
    port: int
    message: str
    site_ids: list[str] = field(default_factory=list)
    pids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["rank"] = SEVERITY_ORDER.get(self.severity, 9)
        return data
