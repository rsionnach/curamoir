"""`curamoir run replay` (cm-8ap.12): the corpus replay and the R5-R58
tripwire as a job.

No test calls a model or the network: the reviewers and the judge are one
``run_review`` stand-in set on replay_job's seam, and the bundle is served by
an opener stand-in from a two-commit bundle built here. The corpus is five
synthetic entries (tests/corpus_fixtures.py) in a fresh repository's
``fixtures/r5-replay/``.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from curamoir import gate_job, replay_job
from curamoir.cli import main
from curamoir.gate import lenses
from curamoir.gate.replay import JUDGE_PREFIX
from curamoir.scaffold import init_repo
from tests.corpus_fixtures import bundle_meta, first_round, make_bundle, write_entry
from tests.test_gate_bundles import Opener
from tests.test_gate_replay import _judge_run
from tests.test_gate_round1 import finding, good, malformed

NAMES = ("e1", "e2", "e3", "e4", "e5")
#: Each lens has a recorded first-review blocking finding somewhere.
RECORDED = [first_round(lens, "IMPORTANT") for lens in ("correctness", "edge_cases",
                                                        "provenance", "clarity")]


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _set_monthly(root, value):
    path = root / ".curamoir" / "curamoir.yaml"
    text = path.read_text(encoding="utf-8")
    assert "  monthly_ceiling_usd: 40\n" in text
    path.write_text(text.replace("  monthly_ceiling_usd: 40\n",
                                 f"  monthly_ceiling_usd: {value}\n"), encoding="utf-8")


class Reviewers:
    """The run_review seam: a reviewer answers by the lens its prompt names
    (``plan[lens]``, the last answer repeating); the judge, by its contract
    line, pairs nothing."""

    def __init__(self):
        # Each lens files one IMPORTANT finding, so no blocking lens is silent.
        self.plan = {name: [good(name, finding(name, path="a.py", start=1, end=2))]
                     for name in lenses.LENS_NAMES}
        self.calls: list = []
        self.judge = _judge_run(f'{JUDGE_PREFIX} {{"pairs": []}}', cost=0.01)

    def __call__(self, sandbox, prompt, model, **options):
        if JUDGE_PREFIX in prompt:
            self.calls.append(("judge", model, options))
            return self.judge
        lens = prompt.split("lens ", 1)[1].split(".", 1)[0]
        self.calls.append((lens, model, options))
        nth = sum(1 for c in self.calls if c[0] == lens) - 1
        runs = self.plan[lens]
        return runs[min(nth, len(runs) - 1)]

    def reviews(self):
        return [c for c in self.calls if c[0] != "judge"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    init_repo(root)
    _set_monthly(root, 1000)
    made = make_bundle(tmp_path / "bundle")
    corpus = root / "fixtures" / "r5-replay"
    corpus.mkdir(parents=True)
    (corpus / "bundles.json").write_text(json.dumps({
        "schema_version": 1, "repository": "x/y", "release_tag": "corpus-v1",
        "bundles": [{"repo": "demo", "asset": "demo.bundle", "sha256": made["sha256"],
                     "size": made["size"], "release_tag": "corpus-v1",
                     "url": "https://example.invalid/demo.bundle", "git_version": "2"}]}))
    for name in NAMES:
        write_entry(corpus, name, rounds=RECORDED, meta_extra=bundle_meta(made))
    write_entry(corpus, "e0-counts", rounds=RECORDED, fidelity="counts_only",
                meta_extra=bundle_meta(made))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    opener = Opener(made["data"])
    monkeypatch.setattr(replay_job, "OPENER", opener)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    reviewers = Reviewers()
    monkeypatch.setattr(replay_job, "RUN_REVIEW", reviewers)
    return SimpleNamespace(root=root, made=made, opener=opener, reviewers=reviewers,
                           corpus=corpus)


def replay(world, capsys, *extra):
    code = main(["run", "replay", "--repo", str(world.root), *extra])
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 1, out
    return code, json.loads(lines[0]), err


def ledger_lines(root):
    path = root / ".curamoir" / "state" / "ledger.jsonl"
    return [line for line in map(json.loads, path.read_text(encoding="utf-8").splitlines())
            if line.get("kind") == "job" and line.get("job") == "replay"]


def test_the_tripwire_runs_the_five_and_writes_its_verdict(world, capsys):
    code, state, _ = replay(world, capsys)
    assert (code, state["state"], state["mode"]) == (0, "PASSED", "tripwire"), state
    assert state["entries"] == list(NAMES)
    assert state["failures"] == []
    assert len(world.reviewers.reviews()) == 4 * 5
    assert sum(1 for c in world.reviewers.calls if c[0] == "judge") == 5
    out = world.root / state["output"]
    assert out.parent == world.root / ".curamoir" / "state" / "replay"
    verdict = json.loads((out / "tripwire.json").read_text())
    assert verdict["passed"] is True
    assert verdict["recall"]["e1"]["recorded"] == 4
    for name in NAMES:
        for file in ("round.json", "raw.json", "spend.json"):
            assert (out / name / file).is_file(), (name, file)
    _git(world.root, "check-ignore", "-q", state["output"] + "/tripwire.json")


def test_a_lens_with_no_usable_report_fails_the_tripwire(world, capsys):
    world.reviewers.plan["correctness"] = [malformed("correctness")]
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (1, "FAILED")
    assert state["failures"][0].startswith("e1: correctness gave no usable report")


def test_one_entry_runs_with_corpus_and_gives_no_verdict(world, capsys):
    code, state, _ = replay(world, capsys, "--corpus", "e3")
    assert (code, state["state"], state["mode"], state["entries"]) == (
        0, "REVIEWED", "entry", ["e3"])
    assert len(world.reviewers.calls) == 4
    out = world.root / state["output"]
    assert (out / "e3" / "round.json").is_file()
    assert not (out / "tripwire.json").exists()


def test_one_entry_may_be_named_by_its_path(world, capsys):
    code, state, _ = replay(world, capsys, "--corpus", str(world.corpus / "e0-counts"))
    assert (code, state["state"], state["entries"]) == (0, "REVIEWED", ["e0-counts"])


def test_an_unknown_entry_is_refused_with_nothing_spent(world, capsys):
    code, state, _ = replay(world, capsys, "--corpus", "nope")
    assert (code, state["state"]) == (3, "REFUSED")
    assert "nope" in state["reason"]
    assert world.reviewers.calls == [] and world.opener.calls == []
    assert all("cost_usd" not in line for line in ledger_lines(world.root))


def test_a_bundle_that_fails_verification_refuses_before_any_reviewer(world, capsys):
    world.opener.data = world.made["data"][:-1] + b"!"
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "REFUSED")
    assert "sha256" in state["reason"]
    assert world.reviewers.calls == []


def test_an_entry_whose_tree_differs_refuses_before_any_reviewer(world, capsys):
    meta = json.loads((world.corpus / "e4" / "meta.json").read_text())
    meta["tree_sha"] = world.made["base_tree"]
    (world.corpus / "e4" / "meta.json").write_text(json.dumps(meta))
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "REFUSED")
    assert "e4" in state["reason"]
    assert world.reviewers.calls == []


def test_a_month_that_cannot_hold_five_rounds_is_refused_by_the_guard(world, capsys):
    # 5 x the default gate.per_run_ceiling_usd ($15) is $75, over a $40 month.
    _set_monthly_back = world.root / ".curamoir" / "curamoir.yaml"
    text = _set_monthly_back.read_text(encoding="utf-8")
    _set_monthly_back.write_text(text.replace("  monthly_ceiling_usd: 1000\n",
                                              "  monthly_ceiling_usd: 40\n"), encoding="utf-8")
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "REFUSED")
    assert "budget" in state["reason"].lower()
    assert world.reviewers.calls == [] and world.opener.calls == []


def test_a_budget_refusal_midway_stops_the_run_and_keeps_what_ran(world, capsys, monkeypatch):
    real = gate_job.plan_round1
    seen = []

    def third_refused(*args, **kwargs):
        plan, estimate = real(*args, **kwargs)
        seen.append(1)
        if len(seen) == 3:
            plan = replace(plan, refusal="round 1 needs more than this run may spend")
        return plan, estimate

    monkeypatch.setattr(gate_job, "plan_round1", third_refused)
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "BUDGET")
    assert "e3" in state["reason"] and "needs more" in state["reason"]
    assert len(world.reviewers.reviews()) == 8
    out = world.root / state["output"]
    assert (out / "e1" / "round.json").is_file() and (out / "e2" / "round.json").is_file()
    assert not (out / "e3").exists()
    assert not (out / "tripwire.json").exists()
    assert ledger_lines(world.root)[-1]["cost_usd"] == pytest.approx(8 * 0.02 + 2 * 0.01)


def test_one_ledger_line_sums_every_call_and_names_the_deep_model(world, capsys):
    replay(world, capsys)
    lines = ledger_lines(world.root)
    assert len(lines) == 1
    assert lines[0]["model"] == "claude-opus-5"
    assert lines[0]["cost_usd"] == pytest.approx(20 * 0.02 + 5 * 0.01)


def test_every_reviewer_is_capped_and_the_judge_at_its_own_cap(world, capsys):
    replay(world, capsys, "--corpus", "e1")
    assert all(0 < c[2]["max_budget_usd"] <= 15 for c in world.reviewers.calls)
    replay(world, capsys)
    judged = [c for c in world.reviewers.calls if c[0] == "judge"]
    assert {c[2]["max_budget_usd"] for c in judged} == {0.50}
    assert {c[1] for c in judged} == {"claude-sonnet-5"}


def test_no_bead_record_is_written(world, capsys):
    replay(world, capsys)
    assert not (world.root / ".curamoir" / "state" / "r5").exists()


def test_the_run_directory_is_gone_after_the_run(world, capsys):
    replay(world, capsys)
    from curamoir.gate.worktrees import worktrees_root
    root = worktrees_root(world.root)
    assert not root.exists() or not any(p for p in root.rglob("*") if p.is_dir()
                                         and p.name != "standalone")


@pytest.mark.parametrize("extra, expected", [
    ((), "PASSED"), (("--corpus", "e2"), "REVIEWED"), (("--corpus", "zz"), "REFUSED"),
    (("--bead", "x"), "REFUSED"),
])
def test_the_state_line_is_printed_for_every_outcome(world, capsys, extra, expected):
    _, state, _ = replay(world, capsys, *extra)
    assert state["job"] == "replay" and state["state"] == expected


@pytest.mark.parametrize("extra", [(), ("--corpus", "e1")])
def test_a_stop_before_any_call_records_no_unmeasured_spend(world, capsys, monkeypatch, extra):
    real = gate_job.plan_round1

    def refused(*args, **kwargs):
        plan, estimate = real(*args, **kwargs)
        return replace(plan, refusal="round 1 needs more than this run may spend"), estimate

    monkeypatch.setattr(gate_job, "plan_round1", refused)
    code, state, _ = replay(world, capsys, *extra)
    assert (code, state["state"]) == (3, "BUDGET")
    assert world.reviewers.calls == []
    line = ledger_lines(world.root)[-1]
    assert "input_tokens" not in line and "output_tokens" not in line, line


def test_a_review_file_failure_before_any_call_records_no_unmeasured_spend(world, capsys,
                                                                           monkeypatch):
    from curamoir.gate import replay as replay_module
    from curamoir.gate import rounds as rounds_module

    def broken(*args, **kwargs):
        raise rounds_module.ReviewFileError("planted")

    monkeypatch.setattr(replay_module, "prepare_entry", broken)
    code, state, _ = replay(world, capsys, "--corpus", "e1")
    assert (code, state["state"]) == (1, "FAILED")
    assert "input_tokens" not in ledger_lines(world.root)[-1]


def test_a_round_in_which_no_reviewer_started_records_no_unmeasured_spend(world, capsys,
                                                                          monkeypatch):
    def never_started(*args, **kwargs):
        raise OSError("the reviewer could not be launched")

    monkeypatch.setattr(replay_job, "RUN_REVIEW", never_started)
    _, state, _ = replay(world, capsys, "--corpus", "e1")
    assert state["state"] == "REVIEWED"
    line = ledger_lines(world.root)[-1]
    assert "input_tokens" not in line and "output_tokens" not in line, line


def test_an_entry_with_no_started_call_leaves_the_runs_counts_measured():
    measured = SimpleNamespace(raw={"correctness": [{"payload": {"x": 1}}]}, cost_usd=0.5,
                               usage={"input_tokens": 100, "output_tokens": 10,
                                      "cache_creation_input_tokens": 0,
                                      "cache_read_input_tokens": 0})
    unstarted = SimpleNamespace(raw={"correctness": [{"payload": None}]}, cost_usd=0,
                                usage=dict.fromkeys(measured.usage))
    tally = replay_job._Tally()
    tally.add_round("e1", measured)
    tally.add_round("e2", unstarted)
    fields = gate_job.ledger_fields(tally.summary(), "deep")
    assert (fields["input_tokens"], fields["output_tokens"], fields["cost_usd"]) == (100, 10, 0.5)


def _edit_meta(world, name, change):
    path = world.corpus / name / "meta.json"
    meta = json.loads(path.read_text())
    change(meta)
    path.write_text(json.dumps(meta))


@pytest.mark.parametrize("change, said", [
    (lambda m: m.update(bundle=None, unavailable="no bundle was made"), "has no bundle"),
    (lambda m: m["bundle"].update(repo="other"), "lists no bundle for other"),
    (lambda m: m["bundle"].update(sha256="f" * 64), "is not the one"),
])
def test_an_entry_whose_bundle_cannot_be_matched_is_refused_with_nothing_fetched(
        world, capsys, change, said):
    _edit_meta(world, "e2", change)
    code, state, _ = replay(world, capsys, "--corpus", "e2")
    assert (code, state["state"]) == (3, "REFUSED")
    assert said in state["reason"]
    assert world.opener.calls == [] and world.reviewers.calls == []


# ---- the provenance read's gaps (R5 pass 3): each test pins one rule


def test_the_replay_estimate_is_five_gate_ceilings(world):
    from curamoir.job_guard import per_run_estimate_usd
    from curamoir.repo_config import strict_config
    config = strict_config(world.root)
    assert per_run_estimate_usd(config, "replay") == 5 * config["gate"]["per_run_ceiling_usd"]


def test_a_month_that_holds_four_rounds_but_not_five_is_refused(world, capsys):
    # 4 x $15 = $60 fits a $70 month; the tripwire's 5 x $15 = $75 does not.
    path = world.root / ".curamoir" / "curamoir.yaml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("  monthly_ceiling_usd: 1000\n", "  monthly_ceiling_usd: 70\n"),
                    encoding="utf-8")
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "REFUSED")
    assert "budget" in state["reason"].lower()
    assert world.reviewers.calls == [] and world.opener.calls == []


def test_a_corpus_with_fewer_than_five_eligible_entries_is_refused(world, capsys):
    import shutil
    shutil.rmtree(world.corpus / "e5")
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "REFUSED")
    assert state["reason"] == "the corpus has 4 entries the tripwire can take, not 5"
    assert world.reviewers.calls == [] and world.opener.calls == []


def test_an_unpriced_judge_model_refuses_the_tripwire_before_anything_runs(world, capsys):
    # Every lens on the deep tier, so the cheap model is the judge's alone.
    path = world.root / ".curamoir" / "curamoir.yaml"
    text = path.read_text(encoding="utf-8")
    assert "  cheap: claude-sonnet-5\n" in text
    text = text.replace("  cheap: claude-sonnet-5\n", "  cheap: claude-unpriced-1\n")
    text += "\ngate:\n  tiers:\n    clarity:\n      review: deep\n"
    path.write_text(text, encoding="utf-8")
    code, state, _ = replay(world, capsys, "--corpus", "e1")
    assert state["state"] == "REVIEWED", state  # one entry: no judge, so no refusal
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (3, "REFUSED")
    assert state["reason"].startswith("model 'claude-unpriced-1' is not in budget.prices")
    assert [c for c in world.reviewers.calls if c[0] == "judge"] == []


def test_an_oversized_reviewer_prompt_fails_the_entry_before_any_call(world, capsys,
                                                                      monkeypatch):
    from curamoir.gate import rounds as rounds_module
    monkeypatch.setattr(rounds_module, "MAX_PROMPT_BYTES", 100)
    code, state, _ = replay(world, capsys, "--corpus", "e1")
    assert (code, state["state"]) == (1, "FAILED")
    assert state["reason"].startswith("e1: the reviewer prompt is over the 100-byte bound")
    assert world.reviewers.calls == []


def test_an_unparsable_judge_reply_records_recall_as_unknown(world, capsys):
    world.reviewers.judge = _judge_run("They look the same to me.", cost=0.01)
    code, state, _ = replay(world, capsys)
    assert (code, state["state"]) == (0, "PASSED")
    verdict = json.loads((world.root / state["output"] / "tripwire.json").read_text())
    assert verdict["recall"]["e1"] == {
        "recorded": 4, "recalled": None,
        "unknown": f"the judge's reply does not end in a {JUDGE_PREFIX} line"}


def test_a_judge_call_that_never_started_leaves_the_ledger_measured(world, capsys):
    from curamoir.fix_step import FixStepRun, ReviewStepRun
    world.reviewers.judge = ReviewStepRun(FixStepRun(("claude",), None, "", ""), 0.0)
    replay(world, capsys)
    (line,) = ledger_lines(world.root)
    assert line["cost_usd"] == pytest.approx(20 * 0.02)
    assert isinstance(line["input_tokens"], int) and isinstance(line["output_tokens"], int)


def test_a_round_stopped_after_a_call_started_keeps_its_raw_output_and_unmeasured_spend(
        world, capsys, monkeypatch):
    import threading
    import time
    answered = threading.Event()
    reviewers = world.reviewers

    def interrupting(sandbox, prompt, model, **options):
        if "lens clarity" in prompt:
            answered.wait(30)
            time.sleep(0.3)  # correctness's attempt is kept by now
            raise KeyboardInterrupt
        run = reviewers(sandbox, prompt, model, **options)
        if "lens correctness" in prompt:
            answered.set()
        return run

    monkeypatch.setattr(replay_job, "RUN_REVIEW", interrupting)
    with pytest.raises(KeyboardInterrupt):
        main(["run", "replay", "--repo", str(world.root), "--corpus", "e1"])
    (line,) = capsys.readouterr().out.splitlines()
    state = json.loads(line)
    assert state["state"] == "FAILED" and state["reason"].startswith("KeyboardInterrupt")
    out = world.root / state["output"] / "e1"
    raw = json.loads((out / "raw.json").read_text())
    assert "R5-FINDINGS" in raw["correctness"][0]["report_text"]
    spend = json.loads((out / "spend.json").read_text())
    assert spend["stopped"] is True
    assert not (out / "round.json").exists()
    # A call started, so the spend is unmeasured, never $0 and never absent.
    (ledger,) = ledger_lines(world.root)
    assert (ledger["input_tokens"], ledger["output_tokens"]) == ("unrecorded", "unrecorded")
    assert ledger["model"] == "claude-opus-5" and "cost_usd" not in ledger
