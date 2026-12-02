"""Persistent config and runtime state for Nternal."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from .models import NternalError, NotFound, Site, new_site_id
from .util import atomic_write_json, home_dir, load_json

DEFAULT_WATCHDOG = {
    "enabled": True,
    "interval": 5.0,
    "probe_timeout": 1.5,
    "max_restarts": 6,
}

DEFAULT_SERVER = {"port": 8787, "host": "127.0.0.1"}

HIGHLIGHT_COLORS = ("red", "orange", "yellow", "green", "blue", "purple")


def default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "server": dict(DEFAULT_SERVER),
        "watchdog": dict(DEFAULT_WATCHDOG),
        "sites": [],
        "listener_names": {},
        "listener_colors": {},
        "favorite_ports": [],
    }


def _clean_port(value: Any) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise NternalError("Port must be a number between 1 and 65535.")
    if not 1 <= port <= 65535:
        raise NternalError("Port must be a number between 1 and 65535.")
    return port


class Store:
    """Thread-safe JSON store. Writes are atomic; no root privileges needed."""

    def __init__(self, path: str | Path | None = None) -> None:
        env_path = os.environ.get("NTERNAL_CONFIG")
        self.path = Path(path or env_path or (home_dir() / "config.json")).expanduser()
        self.runtime_path = self.path.parent / "runtime.json"
        self._lock = threading.RLock()
        self._data = default_config()
        self._runtime: dict[str, dict[str, Any]] = {}
        self.load()

    # -- config -----------------------------------------------------------
    def load(self) -> None:
        with self._lock:
            raw = load_json(self.path, None)
            if os.name != "nt":
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            data = default_config()
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if key != "sites":
                        data[key] = value
                sites: list[Site] = []
                seen: set[str] = set()
                for item in raw.get("sites") or []:
                    try:
                        site = Site.from_dict(item)
                        site.validate()
                    except (ValueError, NternalError):
                        continue
                    while site.id in seen or not site.id:
                        site.id = new_site_id()
                    seen.add(site.id)
                    sites.append(site)
                data["sites"] = sites
            self._data = data
            runtime = load_json(self.runtime_path, {})
            self._runtime = runtime if isinstance(runtime, dict) else {}

    def save(self) -> None:
        with self._lock:
            payload = dict(self._data)
            payload["sites"] = [s.to_dict() for s in self._data.get("sites", [])]
            atomic_write_json(self.path, payload)

    def save_runtime(self) -> None:
        with self._lock:
            atomic_write_json(self.runtime_path, self._runtime)

    # -- settings ---------------------------------------------------------
    @property
    def server_settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_SERVER)
        merged.update(self._data.get("server") or {})
        return merged

    @property
    def watchdog(self) -> dict[str, Any]:
        merged = dict(DEFAULT_WATCHDOG)
        merged.update(self._data.get("watchdog") or {})
        try:
            merged["interval"] = max(1.5, float(merged["interval"]))
            merged["probe_timeout"] = max(0.2, min(10.0, float(merged["probe_timeout"])))
            merged["max_restarts"] = max(0, int(merged["max_restarts"]))
        except (TypeError, ValueError):
            merged.update(DEFAULT_WATCHDOG)
        merged["enabled"] = bool(merged["enabled"])
        return merged

    def update_watchdog(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            current = dict(DEFAULT_WATCHDOG)
            current.update(self._data.get("watchdog") or {})
            for key in ("enabled", "interval", "probe_timeout", "max_restarts"):
                if key in patch:
                    current[key] = patch[key]
            self._data["watchdog"] = current
            self.save()
            return self.watchdog

    # -- listener names ---------------------------------------------------
    def listener_names(self) -> dict[str, str]:
        with self._lock:
            raw = self._data.get("listener_names")
            if not isinstance(raw, dict):
                return {}
            names: dict[str, str] = {}
            for key, value in raw.items():
                try:
                    port = int(key)
                except (TypeError, ValueError):
                    continue
                name = str(value or "").strip()[:64]
                if 1 <= port <= 65535 and name:
                    names[str(port)] = name
            return names

    def listener_name(self, port: int) -> str:
        return self.listener_names().get(str(port), "")

    def set_listener_name(self, port: int, name: str | None) -> str:
        port = _clean_port(port)
        name = str(name or "").strip().replace("\n", " ")[:64]
        with self._lock:
            names = self._data.get("listener_names")
            if not isinstance(names, dict):
                names = {}
                self._data["listener_names"] = names
            if name:
                names[str(port)] = name
            else:
                names.pop(str(port), None)
            self.save()
            return name

    # -- listener colours and favourites ----------------------------------
    def listener_colors(self) -> dict[str, str]:
        with self._lock:
            raw = self._data.get("listener_colors")
            if not isinstance(raw, dict):
                return {}
            colors: dict[str, str] = {}
            for key, value in raw.items():
                try:
                    port = int(key)
                except (TypeError, ValueError):
                    continue
                color = str(value or "").strip().lower()
                if 1 <= port <= 65535 and color in HIGHLIGHT_COLORS:
                    colors[str(port)] = color
            return colors

    def listener_color(self, port: int) -> str:
        return self.listener_colors().get(str(port), "")

    def set_listener_color(self, port: int, color: str | None) -> str:
        port = _clean_port(port)
        color = str(color or "").strip().lower()
        if color and color not in HIGHLIGHT_COLORS:
            raise NternalError(
                "Unknown colour. Use red, orange, yellow, green, blue or purple."
            )
        with self._lock:
            colors = self._data.get("listener_colors")
            if not isinstance(colors, dict):
                colors = {}
                self._data["listener_colors"] = colors
            if color:
                colors[str(port)] = color
            else:
                colors.pop(str(port), None)
            self.save()
            return color

    def favorite_ports(self) -> set[int]:
        with self._lock:
            raw = self._data.get("favorite_ports")
            if not isinstance(raw, list):
                return set()
            ports: set[int] = set()
            for value in raw:
                try:
                    port = int(value)
                except (TypeError, ValueError):
                    continue
                if 1 <= port <= 65535:
                    ports.add(port)
            return ports

    def is_favorite(self, port: int) -> bool:
        try:
            return int(port) in self.favorite_ports()
        except (TypeError, ValueError):
            return False

    def set_favorite(self, port: int, favorite: bool = True) -> bool:
        port = _clean_port(port)
        with self._lock:
            ports = self.favorite_ports()
            if favorite:
                ports.add(port)
            else:
                ports.discard(port)
            self._data["favorite_ports"] = sorted(ports)
            self.save()
            return bool(favorite)

    # -- sites ------------------------------------------------------------
    def sites(self) -> list[Site]:
        with self._lock:
            return list(self._data.get("sites", []))

    def get(self, site_id: str) -> Site:
        with self._lock:
            for site in self._data.get("sites", []):
                if site.id == site_id:
                    return site
        raise NotFound(f"No site with id {site_id!r}.")

    def find(self, name_or_id: str) -> Site:
        with self._lock:
            for site in self._data.get("sites", []):
                if site.id == name_or_id:
                    return site
            lowered = name_or_id.lower()
            for site in self._data.get("sites", []):
                if site.name.lower() == lowered:
                    return site
        raise NotFound(f"No site named {name_or_id!r}.")

    def add(self, site: Site) -> Site:
        site.validate()
        with self._lock:
            ids = {s.id for s in self._data.get("sites", [])}
            while site.id in ids or not site.id:
                site.id = new_site_id()
            self._data.setdefault("sites", []).append(site)
            self.save()
            return site

    def update(self, site_id: str, patch: dict[str, Any]) -> Site:
        with self._lock:
            sites = self._data.get("sites", [])
            for index, site in enumerate(sites):
                if site.id == site_id:
                    updated = site.merge(patch)
                    sites[index] = updated
                    self.save()
                    return updated
        raise NotFound(f"No site with id {site_id!r}.")

    def remove(self, site_id: str) -> Site:
        with self._lock:
            sites = self._data.get("sites", [])
            for index, site in enumerate(sites):
                if site.id == site_id:
                    sites.pop(index)
                    self._runtime.pop(site_id, None)
                    self.save()
                    self.save_runtime()
                    return site
        raise NotFound(f"No site with id {site_id!r}.")

    # -- runtime (pid bookkeeping for re-attaching after a restart) -------
    def runtime_for(self, site_id: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._runtime.get(site_id) or {})

    def set_runtime(self, site_id: str, value: dict[str, Any] | None) -> None:
        with self._lock:
            if value:
                self._runtime[site_id] = value
            else:
                self._runtime.pop(site_id, None)
            try:
                self.save_runtime()
            except OSError:
                pass

    def runtime_items(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [(key, dict(value)) for key, value in self._runtime.items()]


def demo_site(directory: Path, port: int) -> Site:
    """A harmless static file server used by the 'try it' button."""
    directory.mkdir(parents=True, exist_ok=True)
    index = directory / "index.html"
    if not index.exists():
        index.write_text(
            """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Nternal demo site</title>
<style>
  body{margin:0;min-height:100vh;display:grid;place-items:center;
    font-family:system-ui,sans-serif;background:#0b0f14;color:#e6edf3}
  main{text-align:center;padding:48px}
  h1{font-size:44px;margin:0 0 12px}
  p{color:#8b98a5;font-size:18px;margin:0}
  code{color:#4ade80}
</style></head>
<body><main><h1>It works.</h1>
<p>This page is served by a site managed with <code>Nternal</code>.</p></main></body></html>
""",
            encoding="utf-8",
        )
    command = (
        f'{{python}} -m http.server {{port}} --bind 127.0.0.1 '
        f'--directory "{directory}"'
    )
    return Site(
        name="Demo site",
        port=port,
        command=command,
        cwd=str(directory),
        health_path="/",
        probe="auto",
        keep_running=False,
        created_at=time.time(),
    )
