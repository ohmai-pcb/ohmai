# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Review references: commit hashes always; date+evidence and D-NNN only when `anonymous: true`."""
from __future__ import annotations

import shutil
import subprocess

import pytest
import yaml
from test_cli import _review_proj, _write_review

from ohmai.checks import FAIL, WARN, run
from ohmai.project import find_project
from ohmai.review import check_ref, is_anonymous, start

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git missing")
RES_HDR = "| ID | Reviewer | Resolution | Ref | By | Reason |\n|---|---|---|---|---|---|\n"


def _git_head(root):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "HOME": str(root), "PATH": __import__("os").environ["PATH"]}
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=env)
    (root / ".gitignore").write_text("out/\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init\n\nOhmAI-Author: name=OhmAI; kind=agent; vendor=V; model=M; instructions=x"], cwd=root, check=True, env=env)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def _set_anonymous(p, value):
    cfg = p.root / "ohmai.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["anonymous"] = value
    cfg.write_text(yaml.safe_dump(data, sort_keys=False))
    return find_project(p.root)


@pytest.fixture
def gitproj(proj):
    p = _review_proj(proj)
    sha = _git_head(p.root)
    ev = p.root / "reviews" / "evidence"
    ev.mkdir(parents=True)
    (ev / "x.md").write_text("evidence\n")
    (p.root / "docs").mkdir(exist_ok=True)
    (p.root / "docs" / "decisions.md").write_text("| D-001 | something | owner |\n")
    return p, sha


@pytest.fixture
def proj(tmp_path, monkeypatch):
    from ohmai.cli import main

    d = tmp_path / "demo"
    assert main(["new", str(d), "--idea", "A USB-C PD power bank", "--no-git"]) == 0
    monkeypatch.chdir(d)
    return find_project(d)


def test_is_anonymous_flag(gitproj):
    p, _ = gitproj
    assert not is_anonymous(p)
    assert is_anonymous(_set_anonymous(p, True))
    assert not is_anonymous(_set_anonymous(p, False))


def test_commit_hash_valid_in_both_modes(gitproj):
    p, sha = gitproj
    assert check_ref(p, sha) == (None, "commit")
    assert check_ref(p, sha[:9]) == (None, "commit")
    assert check_ref(_set_anonymous(p, True), f"`{sha}`") == (None, "commit")


def test_unresolvable_hash_error_suggests_alternatives(gitproj):
    p, _ = gitproj
    err, kind = check_ref(p, "deadbeef1234")
    assert kind == "invalid" and "not found" in err and "anonymous: true" in err
    err, _ = check_ref(_set_anonymous(p, True), "deadbeef1234")
    assert "not found" in err and "YYYY-MM-DD" in err and "D-NNN" in err


def test_non_anonymous_rejects_alternatives(gitproj):
    p, _ = gitproj
    for ref in ("2026-12-04 reviews/evidence/x.md", "D-001"):
        err, kind = check_ref(p, ref)
        assert kind == "invalid" and "anonymous: true" in err


def test_anonymous_accepts_date_and_evidence(gitproj):
    p = _set_anonymous(gitproj[0], True)
    assert check_ref(p, "2026-12-04 reviews/evidence/x.md") == (None, "evidence")
    assert check_ref(p, "`2026-12-04 reviews/evidence/x.md`") == (None, "evidence")
    assert "does not exist" in check_ref(p, "2026-12-04 reviews/evidence/nope.md")[0]
    assert "invalid date" in check_ref(p, "2026-13-45 reviews/evidence/x.md")[0]
    assert "repo-relative" in check_ref(p, "2026-12-04 /etc/passwd")[0]
    assert "repo-relative" in check_ref(p, "2026-12-04 ../x.md")[0]
    assert "accepted formats" in check_ref(p, "2026-12-04")[0]


def test_anonymous_decision_ids(gitproj):
    p = _set_anonymous(gitproj[0], True)
    assert check_ref(p, "D-001") == (None, "decision")
    assert "no entry in docs/decisions.md" in check_ref(p, "D-002")[0]
    (p.root / "docs" / "decisions.md").unlink()
    err, kind = check_ref(p, "D-002")
    assert kind == "invalid" and err and "docs/decisions.md does not exist" in err


def _issue_review(p, ref, resolution="fixed"):
    start(p, "constraints")
    _write_review(p, rows=["| F1 | parts/constraints/TPS63001.yaml | issue | VCC cap wrong | p.4 |"])
    (p.root / "reviews" / "constraints" / "resolutions.md").write_text(
        RES_HDR + f"| F1 | reviewer-a | {resolution} | {ref} | author | |\n")
    return run(p, "review:constraints", {})


def test_gate_non_anonymous_requires_hash(gitproj):
    p, sha = gitproj
    r = _issue_review(p, "2026-12-04 reviews/evidence/x.md")
    assert r.status == FAIL and any("anonymous: true" in d for d in r.details), r.details
    r = _issue_review(p, "deadbeef1234")
    assert r.status == FAIL and any("not found" in d and "anonymous: true" in d for d in r.details)
    assert _issue_review(p, "D-001").status == FAIL
    # a real hash passes as before
    r = _issue_review(p, sha)
    assert not any("Ref" in d for d in r.details), r.details


def test_gate_anonymous_accepts_evidence_and_decision(gitproj):
    p = _set_anonymous(gitproj[0], True)
    for ref in ("2026-12-04 reviews/evidence/x.md", "D-001"):
        r = _issue_review(p, ref)
        assert not any("Ref" in d for d in r.details), (ref, r.details)
        assert "0 unresolved" in r.summary
    r = _issue_review(p, "2026-12-04 reviews/evidence/missing.md")
    assert r.status == FAIL and any("does not exist" in d for d in r.details)
    r = _issue_review(p, "D-099")
    assert r.status == FAIL and any("D-099" in d for d in r.details)
    r = _issue_review(p, "deadbeef1234")
    assert r.status == FAIL and any("YYYY-MM-DD" in d and "D-NNN" in d for d in r.details)


def test_gate_nit_fix_accepts_evidence_ref_when_anonymous(gitproj):
    p = _set_anonymous(gitproj[0], True)
    c = p.root / "parts" / "constraints"
    start(p, "constraints")
    _write_review(p, rows=["| R1 | parts/constraints/TPS63001.yaml | issue | [nit] cite label | p.4 |"])
    (p.root / "reviews" / "constraints" / "resolutions.md").write_text(
        RES_HDR + "| R1 | reviewer-a | fixed-post-review | 2026-12-04 reviews/evidence/x.md | author | |\n")
    f = c / "TPS63001.yaml"
    f.write_text(f.read_text() + "\n# cite fixed after review\n")
    r = run(p, "review:constraints", {})
    assert r.status == WARN and any("nit" in d for d in r.details), r.details


def test_reviewer_head_field_checked(gitproj):
    p, sha = gitproj
    start(p, "constraints")
    f = _write_review(p, rows=["| F1 | parts/constraints/TPS63001.yaml | OK | | |"])
    f.write_text(f.read_text().replace("date: 2026-10-15", "date: 2026-10-15\nhead: deadbeef1234", 1))
    r = run(p, "review:constraints", {})
    assert any("head:" in d and "not found" in d for d in r.details), r.details
    f.write_text(f.read_text().replace("deadbeef1234", sha))
    assert not any("head:" in d for d in run(p, "review:constraints", {}).details)
    f.write_text(f.read_text().replace(sha, "2026-12-04 reviews/evidence/x.md"))
    assert any("head:" in d and "anonymous: true" in d for d in run(p, "review:constraints", {}).details)
    p = _set_anonymous(p, True)
    assert not any("head:" in d for d in run(p, "review:constraints", {}).details)


def test_resolutions_template_documents_ref_formats(gitproj):
    p, _ = gitproj
    t = start(p, "constraints").parent.joinpath("resolutions.md").read_text()
    assert "anonymous: true" in t and "commit hash" in t
    p = _set_anonymous(p, True)
    (p.root / "reviews" / "constraints" / "resolutions.md").unlink()
    t = start(p, "constraints").parent.joinpath("resolutions.md").read_text()
    assert "YYYY-MM-DD" in t and "D-NNN" in t and "git history" in t
