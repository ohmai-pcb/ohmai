# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Hermetic Git/LFS homes and JDK: tests must not depend on the runner's accounts, repos, or java."""

import os
import stat

import pytest


@pytest.fixture(autouse=True)
def isolated_git_home(tmp_path, monkeypatch):
    home = tmp_path / 'test-home'
    home.mkdir()
    # The pinned KiCad library cache defaults to ~/.cache: keep the real one visible under the scratch
    # HOME, or import-time `needs kicad-libs` markers (real HOME) disagree with the runs (scratch HOME).
    monkeypatch.setenv('OHMAI_KICAD_LIBS', os.environ.get('OHMAI_KICAD_LIBS')
                       or os.path.expanduser('~/.cache/ohmai/kicad-libs'))
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(home / '.gitconfig'))
    monkeypatch.setenv('GIT_CONFIG_SYSTEM', str(home / 'system.gitconfig'))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_ATTR_NOSYSTEM', '1')
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
        monkeypatch.delenv(key, raising=False)
    # Accidental unscoped git/lfs calls must run in scratch, never the real repo.
    monkeypatch.chdir(tmp_path)


# A stub JDK 25 `java` that every test sees first on PATH, so lock, check toolchain, autoroute
# preparation, upgrade and known-bad never pick up whatever host java (e.g. JDK 21 on CI) is installed.
# Tests of JDK discovery replace PATH, JAVA_HOME or FREEROUTING_JAVA themselves and are unaffected.
_STUB_JAVA = '#!/bin/sh\necho \'openjdk version "25.0.4.1" 2026-08-18\' >&2\n'


@pytest.fixture(scope="session")
def pinned_jdk_bin(tmp_path_factory):
    d = tmp_path_factory.mktemp("pinned-jdk25-bin")
    java = d / "java"
    java.write_text(_STUB_JAVA, encoding="utf-8")
    java.chmod(java.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return d


@pytest.fixture(autouse=True)
def pinned_jdk_on_path(pinned_jdk_bin, monkeypatch):
    for key in ("FREEROUTING_JAVA", "OHMAI_FREEROUTING_JAVA", "JAVA_HOME", "OHMAI_JDK_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PATH", str(pinned_jdk_bin) + os.pathsep + os.environ.get("PATH", ""))
