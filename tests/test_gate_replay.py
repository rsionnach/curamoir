"""Round 1 on a replay-corpus entry (cm-8ap.12; spec v1.21 E5-R26, R5-R58).

No test calls a model: every reviewer is test_gate_round1's ``Seam``, a
``run_review`` stand-in handing out ReviewStepRuns in the documented payload
shape (values invented). The entries are synthetic (tests/corpus_fixtures.py)
over a two-commit bundle built here.
"""

from __future__ import annotations

import json
import re
import subprocess
from types import SimpleNamespace

import pytest

from curamoir import gate_job
from curamoir.gate import lenses, rounds
from curamoir.gate.bundles import import_bundle, verify_entry
from curamoir.gate.corpus import load_entry
from curamoir.gate.replay import entry_dispatches, prepare_entry, run_entry
from curamoir.git_guard import prepare_sandbox
from curamoir.repo_config import strict_config
from curamoir.scaffold import init_repo
from tests.corpus_fixtures import bundle_meta, make_bundle, write_entry
from tests.test_gate_round1 import Seam, clean_plan, good, malformed

LOADED = lenses.load_all()
CAPS = dict.fromkeys(lenses.LENS_NAMES, 1.0)


@pytest.fixture
def config(tmp_path):
    root = tmp_path / "cfg"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    init_repo(root)
    return strict_config(root)


def _sandbox(tmp_path, made, entry):
    source = tmp_path / "source"
    import_bundle(made["path"], source)
    verify_entry(source, entry)
    return prepare_sandbox(source, entry.meta["synthetic_head"], parent=str(tmp_path))


@pytest.fixture
def made(tmp_path):
    return make_bundle(tmp_path / "bundle")


def _entry(tmp_path, made, brief=b"the bead's brief\n"):
    return load_entry(write_entry(tmp_path / "corpus", "e1", brief=brief,
                                  meta_extra=bundle_meta(made)))


class LensSeam(Seam):
    """Seam keyed by the lens named on the prompt's first line."""

    def __call__(self, sandbox, prompt, model, **options):
        name = prompt.split("lens ", 1)[1].split(".", 1)[0]
        self.prompts = getattr(self, "prompts", {})
        self.prompts.setdefault(name, prompt)
        return super().__call__(sandbox, f"for {name}", model, **options)


def _run(tmp_path, made, config, plan, brief=b"the bead's brief\n"):
    entry = _entry(tmp_path, made, brief=brief)
    sandbox = _sandbox(tmp_path, made, entry)
    try:
        base, head = entry.meta["synthetic_base"], entry.meta["synthetic_head"]
        given = prepare_entry(entry, sandbox.path, base=base, head=head)
        dispatches = entry_dispatches(entry, LOADED, config)
        seam = LensSeam(plan)
        result = run_entry(sandbox, dispatches, head=head, caps=CAPS, runner=None, timeout=5,
                           max_turns=3, run_review=seam)
        diff = (sandbox.path / rounds.REVIEW_DIFF_PATH).read_text()
        has_brief = (sandbox.path / rounds.REVIEW_BRIEF_PATH).exists()
    finally:
        sandbox.cleanup()
    return SimpleNamespace(entry=entry, given=given, seam=seam, result=result, diff=diff,
                           has_brief=has_brief, dispatches=dispatches)


def test_round1_runs_every_lens_on_the_entrys_head(tmp_path, made, config):
    out = _run(tmp_path, made, config, clean_plan())
    assert sorted(out.seam.prompts) == sorted(lenses.LENS_NAMES)
    assert all(made["head"] in p and made["base"] in p for p in out.seam.prompts.values())
    assert "+X = 1" in out.diff and "return 2" in out.diff
    assert out.result.unavailable == ()
    assert out.given == len(out.diff.encode()) + len(out.entry.brief.encode())


def test_the_entrys_brief_is_given_when_present_and_not_when_absent(tmp_path, made, config):
    with_brief = _run(tmp_path / "a", made, config, clean_plan())
    assert with_brief.has_brief
    assert all(rounds.REVIEW_BRIEF_PATH in p for p in with_brief.seam.prompts.values())
    without = _run(tmp_path / "b", made, config, clean_plan(), brief=None)
    assert not without.has_brief
    assert not any(rounds.REVIEW_BRIEF_PATH in p for p in without.seam.prompts.values())
    assert without.given == len(without.diff.encode())


def test_a_lens_whose_report_never_parses_is_unavailable_after_one_retry(tmp_path, made,
                                                                          config):
    plan = clean_plan()
    plan["correctness"] = [malformed("correctness")]
    out = _run(tmp_path, made, config, plan)
    assert out.result.unavailable == ("correctness",)
    assert out.seam.count("correctness") == 2


def test_the_dispatches_are_the_gates(tmp_path, made, config):
    """The replay builds its dispatches with the gate's own function, so a
    lens, tier, model or prompt change reaches both."""
    entry = _entry(tmp_path, made)
    base, head = entry.meta["synthetic_base"], entry.meta["synthetic_head"]
    assert entry_dispatches(entry, LOADED, config) == gate_job.review_dispatches(
        LOADED, config, bead="e1", base=base, head=head, brief=True)


def test_dispatch_building_and_the_precheck_are_shared_with_the_gate(tmp_path, monkeypatch):
    """gate_job._prepare's dispatches are review_dispatches' for the same
    inputs, and its pre-check is plan_round1's."""
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.invalid"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    init_repo(root)
    (root / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    state = {"base": None, "head": None}
    settings = gate_job._prepare(root, None, state, bead="cm-x.1", base=head, head=head,
                                 brief=None)
    assert settings["dispatches"] == gate_job.review_dispatches(
        LOADED, strict_config(root), bead="cm-x.1", base=head, head=head, brief=False)


def test_plan_round1_refuses_a_share_under_its_floor_and_caps_otherwise(config):
    from curamoir import budget

    class Run:
        ledger = SimpleNamespace(entries=lambda: [])

        @staticmethod
        def now():
            import datetime
            return datetime.datetime(2026, 12, 6, tzinfo=datetime.timezone.utc)

    prices = budget.PriceTable(config["budget"]["prices"])
    dispatches = gate_job.review_dispatches(LOADED, config, bead="b", base="a" * 40,
                                            head="c" * 40, brief=False)
    plan, estimate = gate_job.plan_round1(Run, config, prices, dispatches, 1000, print)
    assert plan.refusal is None and set(plan.caps) == set(lenses.LENS_NAMES)
    assert estimate.total_usd > 0
    huge, _ = gate_job.plan_round1(Run, config, prices, dispatches, 50_000_000, print)
    assert huge.refusal is not None


def test_good_is_a_usable_report():
    # Guards the stand-in itself: a clean plan's report parses.
    assert good("correctness").report_text().rstrip().endswith("[]")


# ---- the tripwire (R5-R58): three checks, recall as telemetry

from curamoir.fix_step import FixStepRun, ReviewStepRun  # noqa: E402
from curamoir.gate.replay import (  # noqa: E402
    JUDGE_CAP_USD,
    EntryRun,
    check_tripwire,
    judge,
    judge_prompt,
    recall,
)
from tests import claude_payloads  # noqa: E402
from tests.corpus_fixtures import first_round  # noqa: E402


def _lens(status="ok", severities=(), prose=0):
    return {"status": status,
            "findings": [{"lens": "x", "severity": s, "path": "a.py", "start_line": 1,
                          "end_line": 2, "claim": f"c{i}"} for i, s in enumerate(severities)],
            "prose_unfiled": [{"heading": "Important", "text": "t"}] * prose}


def _round1(reasons=None, **lens_entries):
    entries = {name: _lens() for name in lenses.LENS_NAMES}
    entries.update(lens_entries)
    return SimpleNamespace(round={"lenses": entries}, reasons=reasons or {},
                           unavailable=tuple(n for n, e in entries.items()
                                             if e["status"] == "UNAVAILABLE"))


def _entries(tmp_path, recorded_lenses=("correctness", "edge_cases", "provenance")):
    rounds_ = [first_round(lens, "IMPORTANT") for lens in recorded_lenses]
    return [load_entry(write_entry(tmp_path / "c", f"e{i}", rounds=rounds_))
            for i in range(1, 3)]


def _runs(entries, *round1s):
    return [EntryRun(entry=e.name, round1=r, refusal=None, spend=None)
            for e, r in zip(entries, round1s, strict=True)]


def _speaking():
    return {lens: _lens(severities=("IMPORTANT",)) for lens in
            ("correctness", "edge_cases", "provenance")}


def test_a_clean_run_passes(tmp_path):
    entries = _entries(tmp_path)
    verdict = check_tripwire(_runs(entries, _round1(**_speaking()), _round1()), entries)
    assert verdict.passed and verdict.failures == ()


def test_an_unavailable_lens_fails_the_tripwire_naming_entry_and_lens(tmp_path):
    entries = _entries(tmp_path)
    second = _round1(reasons={"edge_cases": "turn limit"},
                     edge_cases=_lens(status="UNAVAILABLE"))
    verdict = check_tripwire(_runs(entries, _round1(**_speaking()), second), entries)
    assert not verdict.passed
    assert verdict.failures == ("e2: edge_cases gave no usable report (turn limit)",)


def test_prose_unfiled_fails_the_tripwire(tmp_path):
    entries = _entries(tmp_path)
    second = _round1(clarity=_lens(prose=2))
    verdict = check_tripwire(_runs(entries, _round1(**_speaking()), second), entries)
    assert verdict.failures == ("e2: clarity filed 2 finding(s) as prose only",)


def test_a_silent_blocking_lens_fails_the_tripwire(tmp_path):
    entries = _entries(tmp_path)
    speaking = _speaking()
    speaking["provenance"] = _lens(severities=("MINOR",))
    verdict = check_tripwire(_runs(entries, _round1(**speaking), _round1()), entries)
    assert verdict.failures == (
        "provenance is silent: no CRITICAL or IMPORTANT across e1, e2, where the recorded "
        "first reviews had 2",)


def test_a_lens_the_recorded_reviews_never_flagged_may_be_quiet(tmp_path):
    entries = _entries(tmp_path, recorded_lenses=("correctness",))
    speaking = {"correctness": _lens(severities=("CRITICAL",))}
    assert check_tripwire(_runs(entries, _round1(**speaking), _round1()), entries).passed


def test_a_quiet_clarity_never_fails_the_tripwire(tmp_path):
    entries = _entries(tmp_path, recorded_lenses=("correctness", "edge_cases", "provenance",
                                                  "clarity"))
    assert check_tripwire(_runs(entries, _round1(**_speaking()), _round1()), entries).passed


def test_a_lens_unavailable_everywhere_is_reported_once(tmp_path):
    entries = _entries(tmp_path)
    speaking = _speaking()
    speaking["correctness"] = _lens(status="UNAVAILABLE")
    verdict = check_tripwire(
        _runs(entries, _round1(reasons={"correctness": "budget"}, **speaking),
              _round1(reasons={"correctness": "budget"}, correctness=_lens(status="UNAVAILABLE"))),
        entries)
    assert verdict.failures == ("e1: correctness gave no usable report (budget)",
                                "e2: correctness gave no usable report (budget)")


def test_an_entry_round_1_did_not_run_for_fails_the_tripwire(tmp_path):
    entries = _entries(tmp_path)
    runs = _runs(entries, _round1(**_speaking()), None)
    runs[1] = EntryRun(entry="e2", round1=None, refusal="BUDGET: no room", spend=None)
    assert check_tripwire(runs, entries).failures == (
        "e2: round 1 did not run (BUDGET: no room)",)


def test_the_tripwire_telemetry_counts_each_lens(tmp_path):
    entries = _entries(tmp_path)
    verdict = check_tripwire(_runs(entries, _round1(**_speaking()), _round1()), entries)
    assert verdict.telemetry["recorded_first_review"] == {
        "correctness": 2, "edge_cases": 2, "provenance": 2, "clarity": 0}
    assert verdict.telemetry["entries"]["e1"]["correctness"] == {
        "status": "ok", "CRITICAL": 0, "IMPORTANT": 1, "MINOR": 0}


def _f(lens, severity="IMPORTANT", path="a.py", start=1, end=2, claim="c"):
    return {"lens": lens, "severity": severity, "path": path, "start_line": start,
            "end_line": end, "claim": claim}


def test_recall_counts_location_mismatch_and_severity_shift():
    recorded = [_f("correctness", claim="r0"), _f("provenance", claim="r1"),
                _f("edge_cases", path=None, start=None, end=None, claim="r2"),
                _f("clarity", claim="r3")]
    raised = [_f("correctness", claim="x0"), _f("provenance", start=9, end=9, claim="x1"),
              _f("edge_cases", severity="MINOR", claim="x2"), _f("correctness", claim="new"),
              _f("clarity", severity="MINOR", claim="new minor")]
    out = recall(recorded, raised, [[0, 0], [1, 1], [2, 2]])
    assert out == {"recorded": 4, "recalled": 3,
                   "location_mismatch": [{"recorded": 1, "raised": 1},
                                         {"recorded": 2, "raised": 2}],
                   "severity_shift": [{"recorded": 2, "raised": 2}],
                   "new_blocking": 1}


def test_a_pair_against_a_recorded_finding_with_no_location_is_a_location_mismatch():
    # Both unlocated: equal locations, still a mismatch, since there is nothing to match.
    recorded = [_f("correctness", path=None, start=None, end=None, claim="r0")]
    raised = [_f("correctness", path=None, start=None, end=None, claim="x0")]
    assert recall(recorded, raised, [[0, 0]])["location_mismatch"] == [
        {"recorded": 0, "raised": 0}]


def _judge_run(text, cost=0.01):
    payload = claude_payloads.success(text, cost=cost)
    return ReviewStepRun(FixStepRun(("claude",), 0, json.dumps(payload), ""), 0.1)


class JudgeSeam:
    def __init__(self, run):
        self.run, self.calls = run, []

    def __call__(self, sandbox, prompt, model, **options):
        self.calls.append((prompt, model, options))
        return self.run


_BAD_PAIR = r"the judge's pair .* is out of range, malformed or repeated"


@pytest.mark.parametrize("text, said", [
    ("They look the same to me.", r"does not end in a R5-EQUIVALENCE: line"),
    ("R5-EQUIVALENCE: {pairs}", r"R5-EQUIVALENCE: line is not JSON"),
    ("R5-EQUIVALENCE: [1]", r"has no pairs list"),
    ('R5-EQUIVALENCE: {"pairs": 5}', r"has no pairs list"),
    ('R5-EQUIVALENCE: {"pairs": [[0, 5]]}', _BAD_PAIR),
    ('R5-EQUIVALENCE: {"pairs": [[5, 0]]}', _BAD_PAIR),
    ('R5-EQUIVALENCE: {"pairs": [[0, 0], [0, 0]]}', _BAD_PAIR),
    ('R5-EQUIVALENCE: {"pairs": [[0, 0], [0, 1]]}', _BAD_PAIR),
    ('R5-EQUIVALENCE: {"pairs": [[0, 0], [1, 0]]}', _BAD_PAIR),
    ('R5-EQUIVALENCE: {"pairs": [[true, 0]]}', _BAD_PAIR),
    ('R5-EQUIVALENCE: {"pairs": [[0]]}', _BAD_PAIR),
])
def test_a_judge_reply_that_does_not_parse_leaves_recall_unknown(text, said):
    # Two of each, so a repeat of one index alone is in range.
    recorded = [_f("correctness", claim="r0"), _f("provenance", claim="r1")]
    raised = [_f("correctness", claim="x0"), _f("provenance", claim="x1")]
    judged = judge(recorded, raised, None, "model-cheap", runner=None,
                   run_review=JudgeSeam(_judge_run(text)))
    assert judged.pairs is None and judged.call is not None
    assert judged.reason is not None and re.search(said, judged.reason), judged.reason


def test_a_judge_reply_in_the_contract_gives_its_pairs():
    seam = JudgeSeam(_judge_run('Done.\nR5-EQUIVALENCE: {"pairs": [[0, 0]]}\n'))
    judged = judge([_f("correctness")], [_f("correctness")], None, "model-cheap",
                   runner=None, run_review=seam)
    assert judged.pairs == [[0, 0]] and judged.reason is None


def test_a_judge_call_that_raises_leaves_recall_unknown():
    def broken(*a, **k):
        raise OSError("no claude")
    judged = judge([_f("correctness")], [_f("correctness")], None, "m", runner=None,
                   run_review=broken)
    assert judged.pairs is None and "no claude" in judged.reason and judged.call is None


def test_the_judge_is_capped_and_sees_no_reviewer_prose():
    sentinel = "SENTINEL-PROSE-7f3a"
    recorded = [{**_f("correctness"), "evidence": sentinel, "fix": sentinel}]
    raised = [{**_f("correctness"), "evidence": sentinel, "fix": sentinel}]
    seam = JudgeSeam(_judge_run('R5-EQUIVALENCE: {"pairs": []}'))
    judge(recorded, raised, None, "model-cheap", runner=None, run_review=seam)
    prompt, model, options = seam.calls[0]
    assert options["max_budget_usd"] == JUDGE_CAP_USD == 0.50
    assert model == "model-cheap"
    assert sentinel not in prompt and sentinel not in judge_prompt(recorded, raised)
    assert "R5-EQUIVALENCE" in prompt


@pytest.mark.parametrize("text", [
    'ok\n  R5-EQUIVALENCE: {"pairs": [[0, 0]]}',
    'ok\n```\nR5-EQUIVALENCE: {"pairs": [[0, 0]]}\n```\n',
    'R5-EQUIVALENCE: {"pairs": [[0, 0]]}\t\n\n',
])
def test_a_judge_line_with_blank_around_it_or_a_closing_fence_is_read(text):
    judged = judge([_f("correctness")], [_f("correctness")], None, "m", runner=None,
                   run_review=JudgeSeam(_judge_run(text)))
    assert judged.pairs == [[0, 0]], judged.reason
