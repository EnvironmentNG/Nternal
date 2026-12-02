"""Locate the web UI and icon assets, both from source and bundled builds."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def web_dir() -> Path:
    env = os.environ.get("NTERNAL_WEB")
    here = Path(__file__).resolve().parent
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    candidates.append(here / "web")  # source layout / installed package data
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None)
        if base:
            candidates.append(Path(base) / "nternal" / "web")
            candidates.append(Path(base) / "web")
        candidates.append(Path(sys.executable).resolve().parent / "web")
    candidates.append(here.parent / "web")  # legacy repo layout
    candidates.append(Path.cwd() / "web")
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return candidates[0]


def icon_path() -> Path | None:
    for name in ("icon.png", "favicon.png"):
        path = web_dir() / name
        if path.is_file():
            return path
    return None


def index_template() -> str:
    return (web_dir() / "index.html").read_text(encoding="utf-8")
