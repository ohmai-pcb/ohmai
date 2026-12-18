# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The OhmAI contributors
"""Fix-first review gate: failed findings are fixed by the author, not handed to the owner as a choice."""
from __future__ import annotations

import pytest
from test_cli import _review_proj, _write_review, proj  # noqa: F401

from ohmai.checks import FAIL, run
from ohmai.review import owner_category, start

RES_HDR = "| ID | Reviewer | Resolution | Ref | By | Reason |\n|---|---|---|---|---|---|\n"


@pytest.fixture
def reviewed(proj):  # noqa: F811
    p = _review_proj(proj)
    start(p, "constraints")
    _write_review(p, rows=["| L1 | parts/constraints/TPS63001.yaml | issue | signal on plane layer | p.4 |",
                           "| L2 | parts/constraints/TPS63001.yaml | issue | clearance above L1 not verified | p.4 |"] )
    return p


def _res(p, rows, extra_cols=False):
    hdr = RES_HDR if not extra_cols else (
        "| ID | Reviewer | Resolution | Ref | By | Reason | Category |\n|---|---|---|---|---|---|---|\n")
    (p.root / "reviews" / "constraints" / "resolutions.md").write_text(hdr + "".join(r + "\n" for r in rows))


def _check(p):
    return run(p, "review:constraints", {})


def test_unresolved_issue_says_fix_first(reviewed):
    r = _check(reviewed)
    assert r.status == FAIL
    assert r.details[0].startswith("fix first: 2 review finding(s)")
    assert "do not ask the owner which findings to fix" in r.details[0]


def test_pending_without_category_is_handed_back(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | pending | | owner | ask owner whether to fix |",
                    "| L2 | reviewer-a | pending | | owner | |"])
    r = _check(reviewed)
    assert r.status == FAIL
    assert any("L1: issue handed to the owner ('pending') without an owner-decision category" in d
               for d in r.details), r.details
    assert any("fix first" in d for d in r.details)


def test_pending_with_category_still_blocks_but_is_a_real_owner_decision(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | fixed | " + "0" * 0 + "abc1234 | author | rerouted |",
                    "| L2 | reviewer-a | pending | | owner | category: owner-check; enclosure clearance |"])
    r = _check(reviewed)
    assert r.status == FAIL   # an open owner decision still blocks the gate
    assert any("L2: issue pending owner decision (category: owner-check" in d for d in r.details), r.details
    assert not any("handed to the owner" in d or "fix first" in d for d in r.details), r.details


def test_category_column_and_unknown_category(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | pending | | owner | which outline | board outline |",
                    "| L2 | reviewer-a | pending | | owner | | convenience |"], extra_cols=True)
    r = _check(reviewed)
    assert any("L1: issue pending owner decision (category: board-outline" in d for d in r.details), r.details
    assert any("L2: issue handed to the owner ('pending') with unknown owner-decision category 'convenience'"
               in d for d in r.details), r.details


def test_choice_wording_in_resolution_is_flagged(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | pending | | owner | category: design-trade-off; fix or accept? |",
                    "| L2 | reviewer-a | fixed | abc1234 | author | ok |"])
    r = _check(reviewed)
    assert any("L1: the resolution asks the owner to choose between fixing and accepting" in d for d in r.details)


def test_status_open_question_offering_choice_fails(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | fixed | abc1234 | author | rerouted |",
                    "| L2 | reviewer-a | fixed | abc1234 | author | verified |"])
    assert _check(reviewed).status == "PASS"
    st = reviewed.root / "STATUS.md"
    st.write_text(st.read_text() + "\n- OQ-8.9: which findings to fix or accept: L1, L2?\n")
    r = _check(reviewed)
    assert r.status == FAIL
    assert any("STATUS.md open question offers review finding(s) L1, L2" in d for d in r.details), r.details


def test_accepted_needs_owner_evidence(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | accepted | | owner | within margin |",
                    "| L2 | reviewer-a | accepted | | owner | within margin |"])
    r = _check(reviewed)
    assert r.status == FAIL
    assert sum("'accepted' needs evidence of the owner's acceptance" in d for d in r.details) == 2, r.details


def test_accepted_with_decision_or_file_evidence_passes(reviewed):
    (reviewed.root / "docs").mkdir(exist_ok=True)
    (reviewed.root / "docs" / "decisions.md").write_text("# Decisions\n\n## D-007: owner accepts L1\n")
    (reviewed.root / "reviews" / "constraints" / "owner.md").write_text("owner sign-off: L2 accepted\n")
    _res(reviewed, ["| L1 | reviewer-a | accepted | D-007 | owner | owner accepted the margin |",
                    "| L2 | reviewer-a | accepted | | owner | accepted by owner, see reviews/constraints/owner.md |"])
    r = _check(reviewed)
    assert r.status == "PASS", r.details


def test_accepted_with_unknown_decision_or_commit_hash_fails(reviewed):
    (reviewed.root / "docs").mkdir(exist_ok=True)
    (reviewed.root / "docs" / "decisions.md").write_text("# Decisions\n\n## D-007: x\n")
    _res(reviewed, ["| L1 | reviewer-a | accepted | D-099 | owner | owner said so |",
                    "| L2 | reviewer-a | accepted | abc1234 | owner | owner said so |"])
    r = _check(reviewed)
    assert r.status == FAIL
    assert any("D-099 has no entry in docs/decisions.md" in d for d in r.details), r.details
    assert any("a commit hash does not show that the owner accepted it" in d for d in r.details), r.details


def test_accepted_without_by_owner_still_fails(reviewed):
    _res(reviewed, ["| L1 | reviewer-a | accepted | D-000 | author | fine |",
                    "| L2 | reviewer-a | fixed | abc1234 | author | ok |"])
    r = _check(reviewed)
    assert r.status == FAIL and any("'accepted' needs By = owner and a Reason" in d for d in r.details)


def test_question_pending_without_category_warns_only(proj):  # noqa: F811
    p = _review_proj(proj)
    start(p, "constraints")
    _write_review(p, rows=["| Q1 | parts/constraints/TPS63001.yaml | question | which value? | p.4 |"])
    _res(p, ["| Q1 | reviewer-a | pending | | owner | |"])
    r = _check(p)
    assert r.status != FAIL
    assert any("without an owner-decision category" in d for d in r.details), r.details


def test_category_aliases():
    assert owner_category({"reason": "category: Trade off; x"})[0] == "design-trade-off"
    assert owner_category({"category": "waiver"})[0] == "hard-requirement-waiver"
    assert owner_category({"reason": "no category here"}) == (None, None)
    assert owner_category({"reason": "category: later"})[1].startswith("unknown")


def test_templates_state_fix_first(reviewed):
    res = (reviewed.root / "reviews" / "constraints" / "resolutions.md").read_text()
    brief = (reviewed.root / "reviews" / "constraints" / "BRIEF.md").read_text()
    assert "Fix first" in res and "category: <name>" in res and "evidence of the owner's acceptance" in res
    assert "fix first" in brief
