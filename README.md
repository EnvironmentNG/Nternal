# Nternal

**A fast, no-admin dashboard for the local sites running on your machine.**

Nternal shows every TCP listener on your computer, names the web apps behind
them, tells you which port conflicts will bite you, and lets you start, stop,
restart and adopt those sites. Managed sites keep running when you close the
dashboard, survive restarts, log to disk, and can be kept alive automatically.

- **No admin rights.** Everything lives in your user profile. Nternal only
  controls processes you own.
- **No dependencies.** The core is pure Python 3.9+ standard library plus a
  vanilla JS front-end. No Node, no build step for the UI, no database.
- **Fast.** Listener discovery is cached and read from `/proc` (Linux) or
  `netstat`/Win32 (Windows). The UI streams over Server-Sent Events.
- **Tray icon.** Built-in on Windows (ctypes), `pystray` on Linux, always
  optional.
- **One-command build.** `./build.sh` or `.\build.ps1` creates everything.

```
┌──────────────────────────────────────────────────────────────────┐
│  Nternal            ● live · host · linux       [Rescan] [+ Add] │
├──────────────────────────────────────────────────────────────────┤
│  3/4 running   1 conflict   9 listeners   watchdog on            │
├──────────────────────────────────────────────────────────────────┤
│  CRITICAL  Port 3000 is already in use by node (pid 4210),       │
│            so "Docs" cannot start.          [Stop blocker]       │
├──────────────────────────────────────────────────────────────────┤
│  ● running   Docs      :3000   pid 4210   up 12m   [Stop][Logs]  │
│  ● stopped   Api       :4000   not running         [Start]       │
├──────────────────────────────────────────────────────────────────┤
│  PORT  SITE / PROCESS              PID     USER     ADDRESS      │
│  3000  Docs · node server.js       4210    you      127.0.0.1    │
│  8080  Intranet wiki · Caddy       998     you      0.0.0.0      │
└──────────────────────────────────────────────────────────────────┘
```

---

## Quick start

### Linux

```bash
./build.sh          # creates .venv (optional), runs tests, writes bin/nternal
./bin/nternal       # dashboard at http://127.0.0.1:8787/
```

No build step at all? `./run.sh` or `python3 -m nternal` works too.

### Windows 11 / 12

```powershell
.\build.ps1         # creates .venv (optional), runs tests, writes .\nternal.cmd
.\nternal.cmd       # dashboard at http://127.0.0.1:8787/
```

No build step? `.\run.ps1` or `python -m nternal`.

The browser opens automatically. `--no-open` and `--no-tray` keep it headless.

---

## What it does

### 1. Sees everything listening

Every TCP socket in `LISTEN` state gets its own box with port, address, PID,
user and command line. For common dev ports (3000, 5173, 8000, 8080, ...)
Nternal also performs a tiny HTTP request and reports the site's `<title>` and
status. The name is guessed from the command (`python -m http.server` becomes
`http.server`); use **Rename** to give a port your own name - it is saved in the
config and survives restarts. Pick a colour from the dropdown to highlight a box
and tick **Pin** to keep it at the top. Boxes Nternal can control get an **Adopt**
button; boxes owned by another user are clearly marked and cannot be killed
without admin rights (Nternal will tell you instead of silently failing).

### 2. Finds port conflicts

| Conflict | Meaning |
| --- | --- |
| `duplicate-port` | Two configured sites declare the same port. |
| `port-taken` | A site's port is already held by a process it does not own, so it cannot start. |
| `port-stolen` | A site is running but the port is now held by someone else. |
| `shared-port` | Multiple processes listen on one port (SO_REUSEPORT); traffic may be split. |
| `not-listening` | A site has a process but its port is not answering. |

Each conflict includes a one-click **Stop blocker** or **Edit site** action.
Stopping a blocker terminates exactly that PID (after confirmation) and nothing
else.

### 3. Runs sites

A site is a name, a port, a start command and a working directory.
Nternal launches it in a new process group, writes its output to a log file,
watches it, and can stop the whole tree cleanly (SIGTERM, then SIGKILL; on
Windows `taskkill /T`).

- Commands may use `{port}`, `{name}`, `{cwd}`, `{python}` and `{url}`.
- `PORT`, `NTERNAL_PORT`, `NTERNAL_SITE` and `NTERNAL_URL` are added to the
  environment automatically.
- Managed output goes to a per-site file, so a site keeps working (and keeps
  logging) after Nternal is closed.
- **Keep running** enables the watchdog: crash detection, exponential backoff,
  a restart limit, and a manual-stop override so a site you stopped on purpose
  stays stopped.

### 4. Adopts existing servers

Adopted sites are monitored and stoppable without relaunching them. Nternal
records the PID in `runtime.json`; after an app restart it re-attaches to the
process tree (including shell wrappers such as `sh -c`, `npm run`, `cmd /c`).

### 5. Live logs

Click **Logs** for a live tail with follow-mode and buffer clearing. Logs are
persisted per site under the state directory, so the last run's output is still
there after a restart.

### 6. Tray

- **Windows:** built into Nternal via `Shell_NotifyIcon` (ctypes). No packages.
- **Linux:** `pystray` + `Pillow` (optional). `./build.sh --tray` installs them.
  If `pystray` is missing but PyGObject (`python3-gi`) is present, a small GTK
  status-icon fallback is used. Otherwise the dashboard works normally.

Tray menu: Open Nternal · Ensure all running · Stop all running · Open
favourites · Quit (keep sites) · Stop all and quit. Double-click opens the
dashboard. The dashboard's **Quit** button offers the same two choices and
shuts down both the web server and the tray icon.

---

## Adding sites

Use **+ Add site** in the dashboard or the CLI:

```bash
nternal add --name "Docs" --port 8000 \
  --command "{python} -m http.server {port} --bind 127.0.0.1" \
  --cwd ~/projects/docs --keep
```

Common commands:

```bash
# Static files
python3 -m http.server {port} --bind 127.0.0.1 --directory {cwd}

# Vite / React
npm run dev -- --port {port}

# Next.js (honours PORT when the script does, or pass it)
npm run dev -- -p {port}

# PHP
php -S 127.0.0.1:{port} -t {cwd}/public

# Go
go run ./cmd/server          # read PORT from the environment

# Any command that reads the standard PORT variable
./start.sh
```

The "Try it" button on the empty dashboard creates a small static demo site
under your state directory on a free port — nothing outside your profile.

### CLI reference

```
nternal [command] [options]

  run (default)   start the dashboard
  scan            print sites, listeners and conflicts (--json)
  list            list configured sites (--json)
  ensure          start every enabled site, regardless of keep-running
  add             add a site
  remove          remove a site (stops it first if it is running)
  doctor          show environment, config paths and tray status

options
  --config PATH   alternate config file
  --port N        dashboard port (run) or site port (add)
  --host ADDR     bind address, default 127.0.0.1
  --allow-remote  allow a non-loopback bind (not recommended)
  --no-open       do not open a browser
  --tray/--no-tray
  --stop-on-exit  stop managed sites when the app exits
  --json          machine-readable output
  -v/--verbose    debug logging
```

Examples:

```bash
nternal --port 9000 --no-tray
nternal scan
nternal scan --json | jq '.conflicts'
nternal ensure
nternal remove --name Docs --yes
```

---

## Build and packaging

### `./build.sh`

| Flag | Effect |
| --- | --- |
| *(none)* | Create `.venv` if possible, generate icons, compile, run tests, write `bin/nternal`. |
| `--tray` | Install `pystray` + `Pillow` into `.venv` for the Linux tray. |
| `--bundle` | Build a single-file executable at `dist/nternal` with PyInstaller. |
| `--link` | Symlink `bin/nternal` into `~/.local/bin`. |
| `--clean` | Delete `.venv`, `build/`, `dist/` and generated launchers first. |
| `--no-tests` | Skip the test suite. |

The build never requires root. If `python3-venv` is missing, it falls back to
the system interpreter; the core app has no dependencies, so it still works.
`--bundle` and `--tray` need network access the first time (PyPI).

### `.\build.ps1`

| Flag | Effect |
| --- | --- |
| *(none)* | Create `.venv` if possible, generate icons, compile, run tests, write `nternal.cmd`. |
| `-Bundle` | Build `dist\nternal.exe` (windowed, icon embedded). |
| `-Clean` | Remove build artefacts first. |
| `-NoTests` | Skip the test suite. |

### pip

```bash
pip install .            # console script: nternal
pip install '.[tray]'    # plus Linux tray extras
```

### Releasing

`./release` runs the tests, creates and pushes tag `v<VERSION>` (read from
`nternal/util.py`), creates the GitHub release, uploads the source archive and
waits for `.github/workflows/release.yml`. That workflow builds and attaches
`nternal-linux-x86_64.tar.gz`, `nternal-windows-x86_64.zip` (single exe) and
`nternal-windows-x86_64-portable.zip` (folder build for environments that block
execution from `%TEMP%`) on real Linux and Windows runners. Use `--dry-run`
first; `--skip-tests`, `--no-watch` and `--move-tag` are available for
CI-driven runs and intentional tag updates.

### Development

```bash
make test      # unittest suite
make lint      # byte-compile everything
make icons     # regenerate nternal/web/icon.png, favicon.png, icon.ico
```

---

## Files and paths

| What | Linux | Windows |
| --- | --- | --- |
| Config | `~/.config/nternal/config.json` | `%APPDATA%\Nternal\config.json` |
| Runtime PIDs | next to the config | next to the config |
| Site logs | `~/.local/state/nternal/logs/sites/*.log` | `%APPDATA%\Nternal\state\logs\sites\*.log` |
| App log | `~/.local/state/nternal/logs/nternal.log` | same state dir |

`XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `NTERNAL_HOME`, `NTERNAL_STATE`,
`NTERNAL_CONFIG`, `NTERNAL_WEB` and `--config` override these for portable or
test setups.

### Start at login (optional, no admin)

Linux (systemd user unit, `~/.config/systemd/user/nternal.service`):

```ini
[Unit]
Description=Nternal local site manager
After=network.target

[Service]
ExecStart=%h/OpenCode/Nternal/bin/nternal --no-open
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now nternal
```

Windows: press `Win+R`, run `shell:startup`, and drop a shortcut to
`nternal.cmd` there.

---

## How it works

- **Linux discovery:** parses `/proc/net/tcp` and `/proc/net/tcp6` for sockets
  in state `0A` (LISTEN), then maps socket inodes to PIDs by walking
  `/proc/*/fd`. Process names, command lines, cwd and owners come from `/proc`
  and `pwd`. A scan is typically a few milliseconds.
- **Windows discovery:** parses `netstat -ano -p TCP` and resolves process names
  with `OpenProcess` + `QueryFullProcessImageNameW` via ctypes. No PowerShell
  or WMI dependency.
- **macOS:** best-effort `lsof` fallback. macOS is not a primary target.
- **Conflicts** are computed from the union of configured sites, live listeners
  and each site's own process tree.
- **The UI** is a single static page (`nternal/web/`). The server binds
  `127.0.0.1` only, injects a per-run token into the page, requires that token
  plus a same-origin header on every mutation, and sends state over SSE with a
  polling fallback.
- **The watchdog** runs in a daemon thread and never overlaps a start/stop
  operation (per-site locks). Retries use 2^n backoff capped at 60 seconds.

See [`docs/API.md`](docs/API.md) for the JSON API.

---

## Security notes

Nternal is a local control panel: it can start and stop processes **that you
own**. It is designed accordingly.

- Listens on loopback only (`127.0.0.1`) by default. A non-loopback bind is
  refused unless `--allow-remote` is passed; anyone who can reach the port can
  control your sites.
- The `Host` header is validated against loopback names, so DNS-rebinding
  pages cannot reach the local API.
- A random token, embedded in the served HTML, is required for all mutations
  and for the event stream. Cross-origin requests are rejected.
- Security headers (`CSP`, `no-store`, `nosniff`, `no-referrer`) are sent on
  every page and API response; the server does not advertise its Python version.
- Logs are written under the per-user state directory; on POSIX the log
  directory is mode `0700` and per-site logs are `0600`.
- A rotating diagnostic log is written to `state/logs/nternal.log`; site output
  logs live alongside it. Nothing is sent off the machine.
- Site commands run through the user's shell (`cmd.exe` on Windows). Corporate
  application-control policies must allow the shell and the commands you add.
- Windows builds are unsigned. Use the portable folder build when AppLocker or
  SRP blocks programs that extract into `%TEMP%`, and sign/deploy according to
  your organisation's policy.
- Nternal is designed for single-user workstations. On a shared machine another
  local user could reach the loopback port; do not run it on multi-user hosts
  unless that is acceptable.
- No telemetry, no analytics, no outbound connections. HTTP probes go to
  `127.0.0.1`/`::1` only.
- Processes owned by other users cannot be terminated without admin rights;
  Nternal surfaces the permission error rather than escalating.
- The site config can execute commands by design. Treat `config.json` as code.

---

## Project layout

```
nternal/
  __main__.py          python -m nternal
  cli.py               argument parsing and commands
  server.py            HTTP server, static UI, JSON API, SSE
  manager.py           site lifecycle, probing, watchdog, logs, adoption
  procs.py             cross-platform socket/process discovery
  conflicts.py         conflict analysis
  store.py             config + runtime persistence
  models.py            Site / Listener / Conflict models
  tray.py              Windows ctypes tray + Linux pystray tray
  hub.py               SSE fan-out
  web/                 index.html, app.js, style.css, icons
tests/                 stdlib unittest suite (49 tests)
scripts/               icon generator, PyInstaller entry point
docs/                  JSON API reference
build.sh build.ps1     one-command builds
```

## License

MIT. See [LICENSE](LICENSE).
