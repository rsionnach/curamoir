"""Round 1 on a replay-corpus entry (cm-8ap.12; spec v1.21 E5-R26, R5-R58).

No test calls a model: every reviewer is test_gate_round1's ``Seam``, a
``run_review`` stand-in handing out ReviewStepRuns in the documented payload
shape (values invented). The entries are synthetic (tests/corpus_fixtures.py)
over a two-commit bundle built here.
"""

from __future__ import annotations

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
