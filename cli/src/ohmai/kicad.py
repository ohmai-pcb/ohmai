# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Thin wrapper around kicad-cli (headless KiCad 9.x)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path


def kicad_cli() -> str | None:
    return os.environ.get("KICAD_CLI") or shutil.which("kicad-cli")


def version() -> str | None:
    exe = kicad_cli()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else None


def setup_problem() -> str | None:
    """Why the pinned kicad-cli cannot run, with what to set; None when it runs (or KiCad is simply not installed
    and nothing points at an extracted package)."""
    exe = kicad_cli()
    if not exe:
        return ("kicad-cli not found on PATH (and KICAD_CLI is not set). For a KiCad installed outside the system "
                "prefix, add its bin directory to PATH or set KICAD_CLI=<kicad prefix>/usr/bin/kicad-cli")
    try:
        r = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=60)
    except OSError as e:
        return f"{exe} cannot be started: {e}"
    if r.returncode == 0 and r.stdout.strip():
        return None
    err = (r.stderr or "") + (r.stdout or "")
    m = re.search(r"error while loading shared libraries: ([^:]+): cannot open shared object file",
                  err, re.IGNORECASE)
    if m or r.returncode == 127:
        lib = m.group(1) if m else "a KiCad library"
        root = Path(exe).resolve().parent.parent
        libdir = root / "lib" / "x86_64-linux-gnu"
        return (f"{exe} was found but cannot start: {lib} is not found. This kicad-cli comes from a KiCad package "
                f"extracted outside the system prefix; set LD_LIBRARY_PATH={libdir}:{libdir}/kicad"
                f"${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}} and PYTHONPATH={root}/lib/python3/dist-packages"
                "${PYTHONPATH:+:$PYTHONPATH} (adjust lib/<arch> for your machine), then rerun")
    first = next((ln for ln in err.splitlines() if ln.strip()), f"exit {r.returncode}")
    return f"{exe} was found but `kicad-cli version` failed: {first.strip()}"


def run(args: list[str], log: Path | None = None, timeout: int = 600,
        cwd: Path | str | None = None) -> subprocess.CompletedProcess:
    exe = kicad_cli()
    if not exe:
        raise FileNotFoundError("kicad-cli not found (install KiCad 9.x, or set KICAD_CLI)")
    r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout,
                       cwd=str(cwd) if cwd is not None else None)
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"$ kicad-cli {' '.join(args)}\n{r.stdout}\n{r.stderr}", encoding="utf-8")
    return r


def load_failed(r: subprocess.CompletedProcess) -> bool:
    text = (r.stdout + r.stderr).lower()
    return r.returncode != 0 or "failed to load" in text
