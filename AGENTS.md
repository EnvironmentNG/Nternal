# AGENTS.md - Nternal working brief

Read this before changing code. It is the short map of the project; deeper
details live in `README.md` and `docs/API.md`.

## What Nternal is

Nternal is a local-only dashboard for the TCP services running on one machine.
It lists every listening socket, guesses what software owns it, detects port
conflicts, and can start, stop, restart, adopt and watch managed sites. It runs
without admin rights and without a database.

Two rules matter more than anything else:

1. **Do not require admin/root.** Nternal may only inspect and control processes
   owned by the current user.
2. **Keep the core dependency-free.** Python 3.9+ standard library, vanilla
   HTML/CSS/JS, no Node, no bundler, no framework, no external service.

## Product and visual constraints

The dashboard is deliberately plain and utilitarian:

- Solid boxes, 1 px borders, square/2 px corners, light paper background.
- No gradients, glows, pills, decorative logos, emoji or icon fonts.
- Monospace only for ports, PIDs, commands, counts and log text.
- The page itself never scrolls. Only dialogs and the log pane may scroll
  internally.
- Listener boxes are the centre of the UI. Each `(port, pid)` gets one box.
- Colour highlights are optional and subtle; favourites are quiet, not flashy.
- Do not add a build step for the front end.

## Stack and platform support

| Area | Choice |
| --- | --- |
| Backend | Python 3.9+, standard library only |
| Frontend | Static `index.html`, `style.css`, `app.js` |
| Transport | JSON API + Server-Sent Events |
| Storage | Atomic JSON files under the user's config/state directories |
| Tray | ctypes on Windows; optional `pystray` + Pillow on Linux; GTK fallback |
| Targets | Linux, Windows 10/11; macOS listener scan exists but is less tested |

Optional Linux tray packages are in `requirements-tray.txt`. Everything else
must keep working when those packages are absent.

## First commands

```bash
# Run from source (use python3; this workspace has no `python` alias)
python3 -m nternal --no-open --no-tray

# Run the test suite
python3 -m unittest tests.test_core -v

# Quick syntax / asset sanity
python3 -m py_compile nternal/*.py tests/*.py
```

Useful runtime flags: `--config PATH`, `--port N`, `--host ADDR`, `--no-open`,
`--tray/--no-tray`, `--stop-on-exit`, `-v`.

For isolated manual testing, always use a temporary config:

```bash
python3 -m nternal --no-open --no-tray --port 8899 \
  --config /tmp/nternal-agent/config.json
```

Do not point a test server at the user's real config.

## Repository map

| Path | Responsibility |
| --- | --- |
| `nternal/cli.py` | Argument parsing and commands: `run`, `scan`, `list`, `ensure`, `add`, `remove`, `doctor`. |
| `nternal/server.py` | `App` wiring; embedded HTTP server, routing, auth/origin checks, SSE, static assets, tray entry actions. |
| `nternal/manager.py` | `SiteManager`: process lifecycle, probing, watchdog, log tailing, adoption, snapshots, listener actions. |
| `nternal/store.py` | Thread-safe JSON config and runtime state; sites, names, colours, favourites, watchdog. |
| `nternal/models.py` | `Site`, `Listener`, `Conflict`, validation and `derive_software()`. |
| `nternal/procs.py` | Listener discovery per OS, process details, process-tree termination, HTTP identification, caches. |
| `nternal/conflicts.py` | Conflict detection and human-readable conflict messages. |
| `nternal/tray.py` | Windows ctypes tray, pystray tray, GTK fallback, favourites menu. |
| `nternal/hub.py` | Fan-out queue for SSE clients. |
| `nternal/paths.py` | Locate web assets/icons in source and frozen builds. |
| `nternal/util.py` | Paths, atomic JSON writes, ports, time formatting, browser launch, version. |
| `nternal/web/` | Static dashboard. `app.js` holds all UI behaviour; no framework. |
| `tests/test_core.py` | Stdlib `unittest` suite; currently 49 tests. |
| `docs/API.md` | API contract and snapshot shape. |
| `README.md` | User-facing features, setup, CLI and troubleshooting. |
| `build.sh`, `build.ps1` | Local launchers, optional venv/tray install, optional PyInstaller bundle. |

## Runtime architecture

```text
browser
  ├─ GET /                 -> index.html with a per-process token
  ├─ GET /api/state        -> full JSON snapshot
  ├─ GET /api/events       -> SSE `state` frames
  └─ POST/PATCH/DELETE     -> token + same-origin required
        |
        v
server.App
  ├─ Store                 config.json + runtime.json
  ├─ PortScanner           cached OS listener scan
  ├─ WebProbe              cached HTTP title/status lookup
  ├─ SiteManager           processes, probes, adopt, logs, watchdog
  ├─ Hub                   SSE subscribers
  └─ tray                  menu actions into App
```

`App` owns one `Store`, `PortScanner`, `WebProbe`, `Hub` and `SiteManager`.
`SiteManager` snapshots are full state; the UI does not maintain a separate
database. Mutations usually return `{"ok": true, "state": ...}` so the browser
can update immediately, while SSE keeps other tabs current.

### Snapshot and naming rules

The listener name shown in the UI is chosen in this order:

1. saved custom name (`listener_names` in config)
2. `Nternal dashboard` for Nternal's own port
3. managed site name
4. derived software name (`python3 -m http.server` -> `http.server`)
5. HTTP page title
6. raw process name

`Listener.to_dict()` supplies the base fields. `SiteManager.snapshot()` adds
`site_id`, `is_self`, HTTP probe data, and finally custom metadata
(`custom_name`, `color`, `favorite`) so page titles cannot overwrite saved data.

Favourite ports sort before all other ports in the UI. Within each group, sort
by port number. Colours are exactly `red`, `orange`, `yellow`, `green`, `blue`,
`purple`; an empty value clears the highlight.

## Persistence

Config default path:

- Linux: `$XDG_CONFIG_HOME/nternal/config.json` (usually `~/.config/nternal/config.json`)
- Windows: `%APPDATA%\\Nternal\\config.json`

Runtime and logs:

- Linux state: `$XDG_STATE_HOME/nternal/` (usually `~/.local/state/nternal/`)
- Windows: `%APPDATA%\\Nternal\\state\\`
- Site logs: `state/logs/sites/<safe-site-id>.log`

Environment overrides: `NTERNAL_CONFIG`, `NTERNAL_HOME`, `NTERNAL_STATE`,
`NTERNAL_WEB`.

Important config fields:

```json
{
  "version": 1,
  "server": {"port": 8787, "host": "127.0.0.1"},
  "watchdog": {"enabled": true, "interval": 5.0, "probe_timeout": 1.5, "max_restarts": 6},
  "sites": [],
  "listener_names": {"8000": "Docs"},
  "listener_colors": {"8000": "green"},
  "favorite_ports": [8000]
}
```

`runtime.json` maps site IDs to `{pid, started_at}` so Nternal can re-attach
after a restart. Writes go through `atomic_write_json()`; never write config
files directly.

## Web UI notes

- `nternal/web/index.html` is a template. `server.py` replaces
  `__NTERNAL_TOKEN__` and `__NTERNAL_VERSION__` before serving it.
- `app.js` is an IIFE. It holds `state.data` and updates existing DOM nodes
  rather than rebuilding everything on each frame.
- All API writes send `X-Nternal-Token`; SSE uses `?token=`.
- Listener header controls are deliberately compact: a `Pin` checkbox and a
  `Colour` `<select>`. There is intentionally no star and no row of swatches.
- The listener card header is a fixed row of pin, port and colour. Status
  badges (`nternal`, `managed`, `http 200`) live on the title row below the
  header, so a badge can never push the colour control out of place.
- Favourites use a restrained border/tint, not a glow. Keep highlight styling
  subtle.
- `fitPorts()` sizes the listener grid and sets a density on
  `#listener-body[data-density]`. Densities are `full`, `tight`, `compact`,
  `dense`, `mini`, `micro`; CSS hides less important lines as space shrinks.
- A `ResizeObserver` and `requestAnimationFrame` re-run the fit. Preserve the
  no-overflow behaviour when changing the grid, site list or stats.
- Dialogs and the log pane may scroll; the document must not.

## API essentials

Full reference: `docs/API.md`.

- `GET /api/health`, `/api/state`, `/api/sites`, `/api/sites/<id>`,
  `/api/settings`, `/api/sites/<id>/logs`, `/api/events`.
- Mutations: create/update/delete/start/stop/restart sites, start/stop all,
  ensure, scan, adopt, probe, kill, create demo, update settings.
- Listener metadata:
  - `POST /api/listeners/name` with `{"port": 3000, "name": "My app"}`
  - `POST /api/listeners/color` with `{"port": 3000, "color": "blue"}`
  - `POST /api/listeners/favorite` with `{"port": 3000, "favorite": true}`
- Empty name/colour clears the value. Invalid ports or colours return `400`.
- Mutations require the token and a same-origin request. Do not weaken this:
  the server binds loopback by default and controls local processes.

## Testing and QA

Run:

```bash
python3 -m unittest tests.test_core -v
```

The suite covers parsing, software-name derivation, store persistence, conflict
detection, process start/stop/probe, adoption, API auth, site CRUD and listener
metadata endpoints. It uses temporary directories and free high ports; no
external services are needed.

When changing the UI, also do a manual check:

1. Start with a temporary config and at least a few real listeners.
2. Check 1440x900, 1280x720, 1024x600, 800x600 and 640x480.
3. Confirm `document.documentElement.scrollHeight <= innerHeight` (and the same
   for width) at every size.
4. Check an empty state, many sites, many listeners, and mixed favourites.
5. Test rename, colour clear/set, pin/unpin, filtering, Adopt, Stop, logs and
   both dialogs.
6. On Linux check that the dashboard still works with no tray packages.

The current environment has WebKitGTK available for screenshots, but no Node,
Chromium, Firefox or Playwright. Do not add a front-end test dependency just
for local screenshots.

## Conventions and gotchas

- Keep line lengths and style consistent with the surrounding Python.
- Use `NternalError`, `NotFound` and `ConflictError` for expected failures so
  the HTTP layer can return the right status.
- Use `Store` methods instead of editing `_data` directly; preserve its lock
  discipline and atomic save.
- The manager is multi-threaded. Per-site operations use `_op_lock`; shared
  state uses `_lock`. Do not hold a lock while starting subprocesses or doing
  network probes unless the existing code already does.
- Don't use `shell=True` for managed sites unless the existing command path
  already requires it; commands support `{port}`, `{name}`, `{cwd}`,
  `{python}` and `{url}` placeholders.
- Preserve Windows behaviour: `taskkill /T`, `CREATE_NO_WINDOW`, ctypes tray and
  `netstat` parsing must remain behind platform checks.
- Avoid relying on `/proc` outside the Linux branch.
- Do not silently kill unrelated PIDs. Stop only the recorded process tree or
  the exact listener the user targeted.
- The repo is not a monorepo: `nternal/web` is packaged as package data via
  `pyproject.toml`.
- There is no `python` alias here; use `python3` in commands and docs.

## Current status

Last known good state:

- Initial git commit: `dcef6c3` (`Redesign dashboard and add tray, highlights,
  and pinned ports`).
- `python3 -m unittest tests.test_core -v`: **49 tests passing**.
- No-scroll layout was measured at 1440x900, 1280x720, 1024x600, 800x600 and
  640x480, including an artificial 22-listener stress test.
- The listener header now uses a subtle `Colour` select and a `Pin` checkbox
  instead of swatches and a star. The header is a fixed pin/port/colour row
  with badges on the title row, so every card lines up regardless of status.
  This was visually checked with a temporary 9-listener config at 1440x900,
  1280x720, 1024x600, 800x600 and 640x480, including long names and badges;
  there is no page overflow and no card action is clipped.
- Intranet hardening: non-loopback binds require `--allow-remote`, `Host`
  headers are validated against DNS rebinding, site placeholders are shell
  quoted, PID reuse is detected via process creation time, and POSIX state/log
  permissions are private. CI covers Windows and Linux on Python 3.9 and 3.12.
- Tray menus and the GTK fallback are implemented; real Windows and
  Wayland/GNOME tray behaviour still needs desktop verification.

## Definition of done for a change

- [ ] Behaviour works when tray extras are absent.
- [ ] No new required third-party dependency.
- [ ] Existing UI remains usable from 1440x900 down to 640x480 with no page
      scrolling or clipped controls.
- [ ] Mutations preserve token/origin checks and user-owned-process rules.
- [ ] Persistence survives a restart and corrupt-config recovery still works.
- [ ] `python3 -m unittest tests.test_core -v` passes.
- [ ] `README.md` and/or `docs/API.md` updated when user-visible behaviour,
      API fields or endpoints change.
