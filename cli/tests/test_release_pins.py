# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Release pins (pinned-tools.yaml) are enforced by check toolchain, lock, and layout autoroute."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
import yaml

from ohmai import kicadlibs, pins
from ohmai import toolchain as tc
from ohmai.checks import run
from ohmai.cli import main
from ohmai.layout import steps
from ohmai.project import find_project

FR_SHA = "f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7"


@pytest.fixture
def proj(tmp_path, monkeypatch):
    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "x", "--no-git"]) == 0
    monkeypatch.chdir(d)
    monkeypatch.delenv("OHMAI_ALLOW_UNPINNED", raising=False)
    monkeypatch.delenv("OHMAI_FREEROUTING_JAR", raising=False)
    monkeypatch.delenv("FREEROUTING_JAR", raising=False)
    # Hermetic KiCad libraries: never depend on ~/.cache/ohmai/kicad-libs of the runner.
    libs = tmp_path / "libs"
    for sub in ("kicad-symbols-9.0.9.1", "kicad-footprints-9.0.9.1"):
        (libs / sub).mkdir(parents=True)
    (libs / "kicad-symbols-9.0.9.1" / "Device.kicad_sym").write_text("(kicad_symbol_lib)\n")
    (libs / "kicad-footprints-9.0.9.1" / "Resistor_SMD.pretty").mkdir()
    monkeypatch.setenv("OHMAI_KICAD_LIBS", str(libs))
    monkeypatch.setenv("OHMAI_CACHE", str(tmp_path / "cache"))
    p = find_project(d)
    kicadlibs.write_tables(p)
    return p


def _jar(path: Path, version: str) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", f"Manifest-Version: 1.0\nImplementation-Version: {version}\n")
    return path


def _fake(**over):
    out = {n: None for n in tc.tool_names()}
    out.update({
        "kicad-app": {"version": "9.0.2", "sha256": "a" * 64, "hash_scope": "machine"},
        "kicad-libs": {"version": "9.0.9.1", "sha256": "b" * 64, "hash_scope": "portable", "files": 2},
        "python": {"version": "3.12.1"}, "ohmai": {"version": "0.3.1"}, "git": {"version": "2.47.3"},
        "rsvg-convert": {"version": "2.60.0"},
        "jdk": {"version": "25.0.5.1"},
        "easyeda2kicad": None,
    })
    out.update(over)
    return {"toolchain": out}


def _lock(p, **tools):
    data, changes, problems = tc.make_lock(p, _fake())
    assert not changes and not problems, (changes, problems)
    data["tools"].update(tools)
    tc.write_lock(p, data)
    return find_project(p.root)


def test_check_passes_when_pins_match_including_kicad_patch_and_jdk_patch(proj):
    p = _lock(proj, **{"kicad-app": {"tier": 1, "version": "9.0.9"},
                       "freerouting": {"tier": 1, "version": "2.5.0", "sha256": FR_SHA}})
    opts = _fake(**{
        "kicad-app": {"version": "9.0.9", "sha256": "a" * 64, "hash_scope": "machine"},
        "freerouting": {"version": "2.5.0", "sha256": FR_SHA},
        "jdk": {"version": "25.0.5.1"},
        "easyeda2kicad": {"version": "1.0.1"},
    })
    r = run(p, "toolchain", opts)
    assert r.status == "PASS", (r.summary, r.details)


def test_absent_optional_tools_do_not_fail(proj):
    p = _lock(proj)
    r = run(p, "toolchain", _fake(freerouting=None, jdk=None, easyeda2kicad=None))
    assert r.status == "PASS", (r.summary, r.details)
    assert not any("release pin" in d for d in r.details)


@pytest.mark.parametrize("tool,over,needle", [
    ("freerouting", {"freerouting": {"version": "2.2.4", "sha256": "0" * 64}}, "freerouting: installed 2.2.4"),
    ("kicad", {"kicad-app": {"version": "8.0.9"}}, "kicad: installed 8.0.9"),
    ("easyeda2kicad", {"easyeda2kicad": {"version": "0.9.0"}}, "easyeda2kicad: installed 0.9.0"),
    ("jdk", {"jdk": {"version": "21.0.1"}}, "jdk: installed 21.0.1"),
])
def test_installed_mismatch_fails(proj, tool, over, needle):
    p = _lock(proj)
    r = run(p, "toolchain", _fake(**over))
    assert r.status == "FAIL", (tool, r.summary, r.details)
    assert any(needle in d and "ohmai setup" in d and "OHMAI_ALLOW_UNPINNED=1" in d for d in r.details), r.details


def test_locked_freerouting_mismatch_fails_even_if_installed_matches(proj):
    p = _lock(proj, freerouting={"tier": 1, "version": "2.2.4"})
    r = run(p, "toolchain", _fake(freerouting={"version": "2.5.0", "sha256": FR_SHA}))
    assert r.status == "FAIL"
    assert any("freerouting: locked 2.2.4" in d and "2.5.0" in d for d in r.details), r.details


def test_locked_kicad_jdk_easyeda_mismatch(proj):
    p = _lock(proj, **{
        "kicad-app": {"tier": 1, "version": "8.0.8"},
        "freerouting": {"tier": 1, "version": "2.5.0", "java": "21.0.2"},
        "easyeda2kicad": {"tier": 1, "version": "0.8.0"},
    })
    r = run(p, "toolchain", _fake(
        **{"kicad-app": {"version": "9.0.2"}},
        freerouting={"version": "2.5.0", "sha256": FR_SHA},
        jdk={"version": "25.0.4.1"},
        easyeda2kicad={"version": "1.0.1"},
    ))
    assert r.status == "FAIL"
    text = "\n".join(r.details)
    assert "kicad: locked 8.0.8" in text
    assert "jdk: locked 21.0.2" in text
    assert "easyeda2kicad: locked 0.8.0" in text


def test_freerouting_sha_mismatch_fails(proj):
    p = _lock(proj)
    r = run(p, "toolchain", _fake(freerouting={"version": "2.5.0", "sha256": "1" * 64}))
    assert r.status == "FAIL"
    assert any("sha256 mismatch" in d for d in r.details), r.details


def test_allow_unpinned_turns_pin_mismatch_into_warning(proj, monkeypatch):
    p = _lock(proj, freerouting={"tier": 1, "version": "2.2.4"})
    monkeypatch.setenv("OHMAI_ALLOW_UNPINNED", "1")
    r = run(p, "toolchain", _fake(freerouting={"version": "2.2.4", "sha256": "0" * 64}))
    assert r.status == "WARN", (r.summary, r.details)
    assert any("freerouting" in d and "2.2.4" in d for d in r.details)


def test_lock_refuses_installed_unpinned_freerouting(proj, tmp_path, monkeypatch, capsys):
    jar = _jar(tmp_path / "freerouting-2.2.4.jar", "unspecified")
    monkeypatch.setenv("FREEROUTING_JAR", str(jar))
    monkeypatch.delenv("OHMAI_FREEROUTING_JAR", raising=False)
    assert main(["lock"]) == 1
    err = capsys.readouterr().err
    # the refusal must be the Freerouting pin, not an unrelated environment problem (e.g. missing KiCad libraries)
    assert "freerouting: installed 2.2.4" in err and "2.5.0" in err, err
    assert "OHMAI_ALLOW_UNPINNED=1" in err, err
    assert "KiCad libraries" not in err, err
    assert not (proj.root / tc.LOCK_NAME).exists()


def test_lock_writes_unpinned_when_allowed(proj, tmp_path, monkeypatch):
    jar = _jar(tmp_path / "freerouting-2.2.4.jar", "unspecified")
    monkeypatch.setenv("FREEROUTING_JAR", str(jar))
    monkeypatch.setenv("OHMAI_ALLOW_UNPINNED", "1")
    assert main(["lock"]) == 0
    lock = yaml.safe_load((proj.root / tc.LOCK_NAME).read_text())
    assert lock["tools"]["freerouting"]["version"] == "2.2.4"


def test_autoroute_refuses_old_jar_from_env(proj, tmp_path, monkeypatch):
    jar = _jar(tmp_path / "freerouting-2.2.4.jar", "unspecified")
    monkeypatch.setenv("FREEROUTING_JAR", str(jar))
    monkeypatch.delenv("OHMAI_FREEROUTING_JAR", raising=False)
    monkeypatch.delenv("OHMAI_ALLOW_UNPINNED", raising=False)
    work = tmp_path / "work"
    work.mkdir()
    raw = work / "board-raw.dsn"
    raw.write_text("(pcb x)\n", encoding="utf-8")
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    cfg = {
        "board": str(board), "work_dir": str(work), "planes": {},
        "signal_layers": ["F.Cu", "B.Cu"], "copper": ["F.Cu", "B.Cu"],
        "autoroute": {"passes": 1, "opt_passes": 0, "timeout": "00:01:00", "via_costs": 50},
    }
    with pytest.raises(RuntimeError, match="FREEROUTING_JAR") as ei:
        steps.prepare_autoroute(cfg, dsn_in=raw)
    msg = str(ei.value)
    assert "2.2.4" in msg and "2.5.0" in msg and "ohmai setup" in msg and "OHMAI_ALLOW_UNPINNED=1" in msg

    monkeypatch.setenv("OHMAI_ALLOW_UNPINNED", "1")
    res = steps.prepare_autoroute(cfg, dsn_in=raw)
    assert Path(res["jar"]).name == "freerouting-2.2.4.jar"


def test_autoroute_refuses_wrong_java(proj, tmp_path, monkeypatch):
    java = tmp_path / "java"
    java.write_text("#!/bin/sh\necho 'openjdk version \"21.0.1\" 2026-01-01' >&2\n")
    java.chmod(0o755)
    monkeypatch.setenv("FREEROUTING_JAVA", str(java))
    import os
    env = os.environ.get("FREEROUTING_JAR") or os.environ.get("OHMAI_FREEROUTING_JAR")
    pinned = Path(env) if env else pins.freerouting_cache_jar()
    if not pinned.is_file():
        pytest.skip("pinned freerouting jar not available")
    err = pins.autoroute_pin_error(pinned, str(java), proj.root)
    assert err and "FREEROUTING_JAVA" in err and "21.0.1" in err and "25" in err
