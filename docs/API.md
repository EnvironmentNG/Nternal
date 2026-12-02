# Nternal JSON API

The dashboard is a static page talking to this API. Everything is served from
`http://127.0.0.1:<port>/api`. Requests and responses are JSON (except the SSE
stream). Unknown fields are ignored.

## Authentication

`GET` endpoints are open on loopback. Every mutating request
(`POST`/`PATCH`/`DELETE`) must send:

```
X-Nternal-Token: <token from the meta tag in index.html>
```

Requests with a foreign `Origin` header are rejected with `403`, as are
mutations without a valid token. Requests whose `Host` header is not a loopback
name (or the explicitly allowed bind address) are rejected too, which blocks
DNS-rebinding attacks. The event stream also accepts `?token=<token>` because
`EventSource` cannot set headers.

Errors look like:

```json
{ "ok": false, "error": "Port 8000 is already in use by node (pid 4210)." }
```

## GET endpoints

| Path | Description |
| --- | --- |
| `/api/health` | `{"ok":true,"app":"nternal","version":"1.0.4"}` |
| `/api/state` | Full snapshot (sites, listeners, conflicts, summary, system). |
| `/api/sites` | Configured sites without runtime state. |
| `/api/sites/<id>` | One configured site. |
| `/api/sites/<id>/logs?after=<seq>` | Log lines with `seq > after` (max 2000). |
| `/api/settings` | Watchdog settings. |
| `/api/events?token=...` | SSE stream. `event: state` frames carry snapshots; comments are heartbeats. |

### Snapshot shape

```json
{
  "ts": 1796138404.53,
  "version": "1.0.4",
  "system": {
    "hostname": "Jupiter", "platform": "linux", "python": "3.12.3",
    "pid": 383612, "manager_uptime": "5s",
    "self_url": "http://127.0.0.1:8787/", "user": "jupiter"
  },
  "sites": [{
    "id": "sdd617ca721c9", "name": "Docs", "port": 8000,
    "url": "http://127.0.0.1:8000/", "command": "python3 -m http.server {port}",
    "cwd": "/home/jupiter/docs", "probe": "auto", "health_path": "/",
    "keep_running": true, "enabled": true,
    "status": "running", "alive": true, "pid": 383738, "port_pid": 383739,
    "uptime": "4m", "uptime_seconds": 241.2, "restarts": 0, "healthy": true,
    "last_error": "", "last_exit": null, "logs": 12,
    "listening": true, "retry_in": 0, "manual_stop": false,
    "created_at": 1796138390.0, "conflicts": []
  }],
  "listeners": [{
    "key": "8000:383739", "port": 8000, "address": "127.0.0.1",
    "addresses": ["127.0.0.1"], "pid": 383739, "process": "python3",
    "software": "http.server", "name": "Nternal demo site",
    "custom_name": "", "color": "green", "favorite": true,
    "cmdline": "python3 -m http.server 8000",
    "cwd": "/tmp", "user": "jupiter", "family": "ipv4",
    "can_kill": true, "web": true, "title": "Nternal demo site",
    "status": "200", "http_status": 200, "site_id": "sdd617ca721c9",
    "is_self": false
  }],
  "conflicts": [{
    "id": "port-taken:sdd617ca721c9:8000", "kind": "port-taken",
    "severity": "critical", "port": 8000,
    "message": "Port 8000 is already in use by node (pid 4210), so \"Docs\" cannot start.",
    "site_ids": ["sdd617ca721c9"], "pids": [4210], "rank": 0
  }],
  "summary": {
    "sites": 1, "enabled": 1, "running": 1, "starting": 0, "stopped": 0,
    "crashed": 0, "unresponsive": 0, "conflicts": 0, "critical": 0,
    "listeners": 8, "web": 1
  },
  "watchdog": { "enabled": true, "interval": 5.0, "max_restarts": 6 }
}
```

`status` is one of `running`, `starting`, `stopped`, `crashed`,
`unresponsive`, `disabled`. `alive` reflects the process, independent of the
status label. `pid` is the process Nternal started (often a shell wrapper);
`port_pid` is the process actually holding the socket.

For listeners, `software` is guessed from the command line (`python -m
http.server` gives `http.server`), `custom_name` is what the user saved for that
port, and `name` prefers the custom name, then the page title or software name.
`color` is one of `red`, `orange`, `yellow`, `green`, `blue`, `purple` (or
empty), and `favorite` pins the box to the top.

## Mutations

All successful mutations return `{"ok":true, ...}` and usually include a fresh
`state` snapshot, so a client can update without waiting for the SSE frame.

| Method | Path | Body | Effect |
| --- | --- | --- | --- |
| POST | `/api/sites` | site fields | Create a site. |
| PATCH | `/api/sites/<id>` | partial fields | Update. Port changes require the site to be stopped. |
| DELETE | `/api/sites/<id>` | — | Stop (best effort) and remove. |
| POST | `/api/sites/<id>/start` | — | Start. Returns `409` if the port is taken. |
| POST | `/api/sites/<id>/stop` | — | Stop the process tree. |
| POST | `/api/sites/<id>/restart` | — | Stop, then start. |
| POST | `/api/sites/<id>/logs/clear` | — | Clear the in-memory buffer. |
| POST | `/api/sites/start-all` | — | Start every enabled site. |
| POST | `/api/sites/stop-all` | — | Stop every running site. |
| POST | `/api/sites/adopt` | `{"pid":4210,"port":3000}` | Attach an existing listener as a monitored site. |
| POST | `/api/ensure` | — | Start every enabled site, reporting failures. |
| POST | `/api/scan` | — | Force a port rescan. |
| POST | `/api/listeners/kill` | `{"pid":4210,"port":3000}` | Terminate an unmanaged process (owned by you). |
| POST | `/api/listeners/probe` | `{"port":3000}` | HTTP-identify a port now. |
| POST | `/api/listeners/name` | `{"port":3000,"name":"My app"}` | Save a custom port name; empty name clears it. |
| POST | `/api/listeners/color` | `{"port":3000,"color":"green"}` | Highlight a port box; empty colour clears it. |
| POST | `/api/listeners/favorite` | `{"port":3000,"favorite":true}` | Pin or unpin a port box; pinned boxes sort first. |
| POST | `/api/demo` | — | Create the bundled static demo site. |
| POST | `/api/settings` | `{"enabled":true,"interval":5,"max_restarts":6}` | Update the watchdog. |
| POST | `/api/shutdown` | `{"stop_sites":false}` | Shut down the dashboard and tray. With `stop_sites:true`, stop managed sites first. |

Site fields: `name`, `port`, `command`, `cwd`, `env` (object), `health_path`,
`probe` (`auto`/`http`/`tcp`/`none`), `keep_running`, `enabled`.

### Examples

```bash
TOKEN=$(curl -s http://127.0.0.1:8787/ | sed -n 's/.*nternal-token" content="\([^"]*\).*/\1/p')

curl -s -X POST -H "X-Nternal-Token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Docs","port":8000,"command":"python3 -m http.server {port}","cwd":"/srv/docs","keep_running":true}' \
  http://127.0.0.1:8787/api/sites

curl -s -X POST -H "X-Nternal-Token: $TOKEN" \
  http://127.0.0.1:8787/api/sites/<id>/start

curl -s http://127.0.0.1:8787/api/state | jq '.conflicts'

curl -sN "http://127.0.0.1:8787/api/events?token=$TOKEN"
```

## Status codes

| Code | Meaning |
| --- | --- |
| 200 | Success. |
| 400 | Validation error (bad port, missing command, bad JSON). |
| 403 | Missing/incorrect token or foreign origin. |
| 404 | Unknown site or endpoint. |
| 409 | Conflict (already running, port taken, port change while running). |
| 500 | Unexpected server error (details in the app log). |
