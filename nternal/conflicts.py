"""Port conflict analysis.

A conflict is anything that stops a site from binding the port it declares,
or that makes two running processes fight over the same port.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .models import Conflict, Listener, Site


def _who(listener: Listener) -> str:
    name = listener.process or "unknown process"
    if listener.pid:
        return f"{name} (pid {listener.pid})"
    user = listener.user or "another user"
    return f"{name} owned by {user}"


def _list(names: list[str], limit: int = 4) -> str:
    if len(names) <= limit:
        return ", ".join(names)
    return ", ".join(names[:limit]) + f" and {len(names) - limit} more"


def detect_conflicts(
    sites: list[Site],
    entries: dict[str, dict[str, Any]],
    listeners: list[Listener],
) -> list[Conflict]:
    conflicts: list[Conflict] = []
    by_port: dict[int, list[Site]] = defaultdict(list)
    for site in sites:
        if site.enabled:
            by_port[site.port].append(site)

    # 1. Two sites configured for the same port.
    for port, group in sorted(by_port.items()):
        if len(group) < 2:
            continue
        conflicts.append(
            Conflict(
                id=f"duplicate-port:{port}",
                kind="duplicate-port",
                severity="critical",
                port=port,
                message=(
                    f"Port {port} is assigned to {len(group)} sites: "
                    f"{_list([s.name for s in group])}. Only one of them can bind it."
                ),
                site_ids=[s.id for s in group],
            )
        )

    # 2. A declared port already held by a process the site does not own.
    for site in sites:
        if not site.enabled or not site.command:
            continue
        entry = entries.get(site.id) or {}
        status = entry.get("status")
        own_pid = entry.get("pid")
        on_port = [item for item in listeners if item.port == site.port]
        if not on_port:
            continue
        foreign = [item for item in on_port if item.pid is None or item.pid != own_pid]
        healthy = bool(entry.get("healthy"))

        if status in ("stopped", "crashed"):
            if foreign:
                conflicts.append(
                    Conflict(
                        id=f"port-taken:{site.id}:{site.port}",
                        kind="port-taken",
                        severity="critical",
                        port=site.port,
                        message=(
                            f'Port {site.port} is already in use by {_who(foreign[0])}, '
                            f'so "{site.name}" cannot start.'
                        ),
                        site_ids=[site.id],
                        pids=sorted({item.pid for item in foreign if item.pid}),
                    )
                )
        elif status == "unresponsive" and foreign and not healthy:
            if own_pid not in {item.pid for item in on_port}:
                conflicts.append(
                    Conflict(
                        id=f"port-stolen:{site.id}:{site.port}",
                        kind="port-stolen",
                        severity="critical",
                        port=site.port,
                        message=(
                            f'"{site.name}" is running but its port {site.port} is '
                            f"held by {_who(foreign[0])}."
                        ),
                        site_ids=[site.id],
                        pids=sorted({item.pid for item in foreign if item.pid}),
                    )
                )
        elif status == "unresponsive":
            readable = _list([_who(item) for item in on_port], 2)
            conflicts.append(
                Conflict(
                    id=f"not-listening:{site.id}:{site.port}",
                    kind="not-listening",
                    severity="warning",
                    port=site.port,
                    message=(
                        f'"{site.name}" has a process but its probe on port '
                        f"{site.port} is not answering ({readable})."
                    ),
                    site_ids=[site.id],
                    pids=[own_pid] if own_pid else [],
                )
            )

    # 3. Several distinct processes listening on one port (SO_REUSEPORT).
    port_pids: dict[int, set[int]] = defaultdict(set)
    port_owner: dict[int, list[Listener]] = defaultdict(list)
    for item in listeners:
        if item.pid:
            port_pids[item.port].add(item.pid)
            port_owner[item.port].append(item)
    for port, pids in sorted(port_pids.items()):
        if len(pids) < 2:
            continue
        managed = [
            site for site in by_port.get(port, [])
            if (entries.get(site.id) or {}).get("healthy")
        ]
        severity = "info" if managed else "warning"
        holders = _list([_who(item) for item in port_owner[port]], 3)
        conflicts.append(
            Conflict(
                id=f"shared-port:{port}",
                kind="shared-port",
                severity=severity,
                port=port,
                message=(
                    f"{len(pids)} processes are listening on port {port}: {holders}. "
                    "Traffic may be split unpredictably."
                ),
                site_ids=[site.id for site in managed],
                pids=sorted(pids),
            )
        )

    conflicts.sort(key=lambda c: ({"critical": 0, "warning": 1, "info": 2}[c.severity], c.port))
    return conflicts
