"""Command line entry point for Nternal."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler

from . import util
from .models import NternalError
from .paths import web_dir
from .procs import PortScanner, WebProbe
from .server import App, find_existing
from .store import Store
from .util import VERSION

log = logging.getLogger("nternal")

BANNER = """\
  _  _ _____ _____ ___ _____ _
 | \\| |_   _| ___| _ \\_   _/ |
 | .` | | | | _||   / | |/ / |
 |_|\\_| |_| |___|_|\\_\\ |_/_/  v{version}
 local site manager
"""


def setup_logging(verbose: bool, quiet: bool = False) -> None:
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    root = logging.getLogger("nternal")
    root.setLevel(level)
    root.handlers.clear()
    formatter = logging.Formatter("%(message)s" if not verbose else "%(levelname)s %(name)s: %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)
    try:
        util.ensure_dir(util.log_dir())
        file_handler = RotatingFileHandler(
            util.log_dir() / "nternal.log", maxBytes=512_000, backupCount=2, encoding="utf-8"
        )
        file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        file_handler.setLevel(logging.INFO)
        root.addHandler(file_handler)
    except OSError:
        pass


def color(text: str, code: str) -> str:
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return text
    return f"\033[{code}m{text}\033[0m"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nternal",
        description="Nternal - manage the local intranet sites running on this machine.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  nternal                          start the dashboard (default)\n"
            "  nternal --no-tray --no-open      run headless\n"
            "  nternal scan                     show listening ports and conflicts\n"
            '  nternal add --name Blog --port 8000 --command "{python} -m http.server {port}"\n'
            "  nternal ensure                   start every enabled site\n"
        ),
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "serve", "scan", "list", "ensure", "add", "remove", "doctor"],
        help="action to perform (default: run)",
    )
    parser.add_argument("--config", metavar="PATH", help="alternate config file")
    parser.add_argument("--port", type=int, help="dashboard port (run) or site port (add)")
    parser.add_argument("--host", default=None, help="bind address (default 127.0.0.1)")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow binding a non-loopback address (not recommended)",
    )
    parser.add_argument("--no-open", action="store_true", help="do not open a browser")
    parser.add_argument("--tray", dest="tray", action="store_true", default=None, help="force tray icon")
    parser.add_argument("--no-tray", dest="tray", action="store_false", help="disable tray icon")
    parser.add_argument("--stop-on-exit", action="store_true", help="stop managed sites when quitting")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--name", help="site name (add)")
    parser.add_argument("--command", dest="site_command", help="site start command (add)")
    parser.add_argument("--cwd", help="working directory (add)")
    parser.add_argument("--health", default="/", help="health check path (add)")
    parser.add_argument("--probe", choices=["auto", "http", "tcp", "none"], default="auto")
    parser.add_argument("--keep", action="store_true", help="keep the site running (watchdog)")
    parser.add_argument("--yes", "-y", action="store_true", help="skip confirmation prompts")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("--version", action="version", version=f"Nternal {VERSION}")
    return parser


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def cmd_run(args: argparse.Namespace) -> int:
    app = App(args.config)
    preferred = args.port or int(app.store.server_settings.get("port") or 8787)
    existing = find_existing("127.0.0.1", preferred, span=20)
    if existing:
        url = f"http://127.0.0.1:{existing}/"
        print(f"Nternal is already running at {url}")
        if not args.no_open:
            util.open_browser(url)
        return 0

    httpd = app.bind(args.host, args.port, allow_remote=args.allow_remote)
    url = app.url
    if app.allow_remote and not util.is_loopback_host(app.bind_host):
        print(
            "  WARNING    remote access enabled; anyone who can reach this port "
            "can control your sites."
        )
    print(BANNER.format(version=VERSION))
    print(f"  dashboard  {color(url, '36')}")
    print(f"  config     {app.store.path}")
    print(f"  assets     {web_dir()}")
    app.start(tray=(args.tray is not False))
    if app.tray is not None:
        print(f"  tray       {app.tray.kind}")
    elif util.is_windows():
        print("  tray       unavailable (see the app log)")
    else:
        print("  tray       unavailable (pip install pystray pillow)")
    print("\n  Press Ctrl+C to quit. Managed sites keep running unless --stop-on-exit.\n")

    if not args.no_open:
        opened = util.open_browser(url)
        if not opened and app.tray is None and util.is_windows():
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(
                    None,
                    f"Nternal is running, but no browser could be opened.\n\n{url}",
                    "Nternal",
                    0x40,  # MB_ICONINFORMATION
                )
            except Exception:
                pass

    stop_requested = threading.Event()

    def handle_signal(signum, frame):  # pragma: no cover - signal path
        if stop_requested.is_set():
            return
        stop_requested.set()
        print("\n  Shutting down...")
        threading.Thread(
            target=lambda: app.shutdown(stop_sites=args.stop_on_exit), daemon=True
        ).start()

    try:
        signal.signal(signal.SIGTERM, handle_signal)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, handle_signal)
    except (OSError, ValueError):
        pass

    exit_code = 0
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n  Shutting down...")
    except Exception as exc:  # pragma: no cover
        log.exception("server crashed")
        print(f"Server error: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        app.shutdown(stop_sites=args.stop_on_exit)
        try:
            httpd.server_close()
        except OSError:
            pass
        if args.stop_on_exit:
            app.manager.stop_all()
    return exit_code


# ---------------------------------------------------------------------------
# read-only commands
# ---------------------------------------------------------------------------

def _state(args: argparse.Namespace) -> dict:
    import json

    from .manager import SiteManager

    store = Store(args.config)
    manager = SiteManager(store, PortScanner(), WebProbe())
    return manager.snapshot()


def _print_state(state: dict) -> None:
    summary = state["summary"]
    print(
        f"{summary['running']}/{summary['enabled']} sites running  |  "
        f"{summary['listeners']} listeners  |  {summary['conflicts']} conflicts"
    )
    if state["sites"]:
        print("\nSITES")
        for site in state["sites"]:
            status = site["status"]
            colour = {"running": "32", "starting": "33", "crashed": "31", "unresponsive": "33"}.get(status)
            label = color(f"{status:<12}", colour) if colour else f"{status:<12}"
            print(f"  {label} {site['name']}  :{site['port']}  {site['uptime']}".rstrip())
    if state["listeners"]:
        print("\nLISTENERS")
        print(f"  {'PORT':<6} {'PID':<8} {'PROCESS':<18} {'USER':<10} ADDRESS")
        for item in state["listeners"]:
            site = f"  [{site['name']}]" if (site := _find_site(state, item.get("site_id"))) else ""
            pid = str(item["pid"]) if item["pid"] else "-"
            print(
                f"  {item['port']:<6} {pid:<8} {(item['process'] or '?')[:18]:<18} "
                f"{(item['user'] or '-')[:10]:<10} {item['address']}{site}"
            )
    if state["conflicts"]:
        print("\nCONFLICTS")
        for conflict in state["conflicts"]:
            colour = {"critical": "31", "warning": "33", "info": "36"}[conflict["severity"]]
            print(f"  {color(conflict['severity'].upper(), colour)}  {conflict['message']}")
    else:
        print("\nNo port conflicts detected.")


def _find_site(state: dict, site_id) -> dict | None:
    if not site_id:
        return None
    for site in state["sites"]:
        if site["id"] == site_id:
            return site
    return None


def cmd_scan(args: argparse.Namespace) -> int:
    if args.json:
        logging.getLogger("nternal").setLevel(logging.ERROR)
    state = _state(args)
    if args.json:
        print(__import__("json").dumps(state, indent=2))
    else:
        _print_state(state)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    store = Store(args.config)
    sites = store.sites()
    if args.json:
        print(__import__("json").dumps([site.to_dict() for site in sites], indent=2))
        return 0
    if not sites:
        print("No sites configured. Add one with: nternal add --name ... --port ... --command ...")
        return 0
    print(f"{'NAME':<24} {'PORT':<7} {'KEEP':<6} COMMAND")
    for site in sites:
        print(f"{site.name[:24]:<24} {site.port:<7} {'yes' if site.keep_running else 'no':<6} {site.command[:60]}")
    return 0


def cmd_ensure(args: argparse.Namespace) -> int:
    from .manager import SiteManager

    store = Store(args.config)
    manager = SiteManager(store, PortScanner(), WebProbe())
    report = manager.ensure_all(force=True)
    if args.json:
        print(__import__("json").dumps(report, indent=2))
    else:
        if report["started"]:
            print("Started: " + ", ".join(report["started"]))
        for failure in report["failed"]:
            print(f"FAILED {failure['name']}: {failure['error']}")
        if not report["started"] and not report["failed"]:
            print("Nothing to start.")
    return 0 if report["ok"] else 1


def cmd_add(args: argparse.Namespace) -> int:
    store = Store(args.config)
    port = args.port
    if port is None:
        port = util.free_port(8000, 8999)
    command = args.site_command
    if not command:
        print("A --command is required. Example:", file=sys.stderr)
        print('  nternal add --name Blog --port 8000 --command "{python} -m http.server {port}"', file=sys.stderr)
        return 2
    from .models import Site

    site = Site(
        name=args.name or f"Site {port}",
        port=port,
        command=command,
        cwd=args.cwd or "",
        health_path=args.health,
        probe=args.probe,
        keep_running=args.keep,
    )
    try:
        site.validate()
    except NternalError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    store.add(site)
    print(f'Added "{site.name}" on port {site.port} ({site.id}).')
    print("Start it with: nternal ensure   (or from the dashboard)")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    from .manager import SiteManager

    store = Store(args.config)
    if not args.name:
        print("Specify the site with --name NAME (or its id).", file=sys.stderr)
        return 2
    try:
        site = store.find(args.name)
    except NternalError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not args.yes:
        answer = input(f'Remove "{site.name}" (port {site.port})? [y/N] ').strip().lower()
        if answer not in ("y", "yes"):
            print("Cancelled.")
            return 0
    was_alive = False
    try:
        manager = SiteManager(store, PortScanner(), WebProbe())
        was_alive = manager._alive(site.id)
        manager.delete_site(site.id)
    except NternalError as exc:
        print(f"Could not remove the site: {exc}", file=sys.stderr)
        return 1
    suffix = " Its process was stopped." if was_alive else ""
    print(f'Removed "{site.name}".{suffix}')
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    import getpass

    store = Store(args.config)
    scanner = PortScanner()
    listeners = scanner.all(force=True)
    tray_note = "unavailable"
    if util.is_windows():
        tray_note = "built-in (win32)"
    else:
        try:
            import pystray  # noqa: F401
            from PIL import Image  # noqa: F401

            tray_note = "pystray"
        except Exception:
            tray_note = "install with: pip install pystray pillow"
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    rows = [
        ("Nternal", VERSION),
        ("Python", f"{sys.version.split()[0]} ({sys.executable})"),
        ("Platform", sys.platform),
        ("User", user),
        ("Config", str(store.path)),
        ("State", str(util.state_dir())),
        ("Web assets", str(web_dir())),
        ("Tray", tray_note),
        ("Sites", str(len(store.sites()))),
        ("Listening sockets", str(len(listeners))),
    ]
    for key, value in rows:
        print(f"{key:<18} {value}")
    return 0


COMMANDS = {
    "run": cmd_run,
    "serve": cmd_run,
    "scan": cmd_scan,
    "list": cmd_list,
    "ensure": cmd_ensure,
    "add": cmd_add,
    "remove": cmd_remove,
    "doctor": cmd_doctor,
}


def main(argv: list[str] | None = None) -> int:
    # PyInstaller --windowed builds have no stdio; never crash on print().
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose)
    try:
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    handler = COMMANDS.get(args.command)
    if handler is None:
        parser.error(f"unknown command {args.command!r}")
    try:
        return handler(args)
    except NternalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
