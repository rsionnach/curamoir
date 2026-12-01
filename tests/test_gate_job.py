"""`curamoir run gate` (cm-8ap.29, E5-R23): the R5 gate's thin slice as a job.

The contract is the bead's (Rob's D4 and his ledger ruling, 2026-11-30): one
JSON state line on stdout for every outcome with ``verdict`` null; exit 0
when round 0 passed and round 1 ran, 1 on PREFLIGHT_FAILED or a failure, 3
on BUDGET and other refusals; round 0's steps only inside the OS sandbox
locally, a missing sandbox refusing; the record's rounds and the reviewers'
raw output beside it; one ledger line naming models.deep with the reviewers'
tokens summed.

No test calls a model: the reviewers' binary is a stand-in script
(gate_job.CLAUDE) printing tests/claude_payloads.py's documented shape, and
it appends one line per call to a marker file, which is how "never started"
is shown. Round 0's suite is a tiny pytest in a tiny repository, run in the
real OS sandbox (bwrap or sandbox-exec) through a proxy that records each
wrap, never this repository's own suite.
"""

from __future__ import annotations

import ast
import datetime
import json
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace

import pytest

from curamoir import budget, fix_step, gate_job, green_gate, os_sandbox, runner
from curamoir.cli import main
from curamoir.gate import record, rounds, worktrees
from curamoir.ledger import repo_ledger
from curamoir.scaffold import init_repo
from tests import claude_payloads
from tests.os_sandbox_stand_in import Absent
from tests.test_lint import needs_ast_grep

BEAD = "cm-test.1"
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"

CORE = 'def classify(spec):\n    return "gate" if spec.get("slos") else "api"\n'
TESTS = textwrap.dedent('''\
    from pkg.core import classify


    def test_gate():
        assert classify({"slos": [1]}) == "gate"
''')
CHANGED_TESTS = TESTS + textwrap.dedent('''\


    def test_api():
        assert classify({}) == "api"
''')


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def gate_config(*, steps=None, suite=PYTEST, accepted=(), tiers=None, per_run=None):
    steps = {"check": f"{sys.executable} -c pass"} if steps is None else steps
    lines = ["", "gate:"]
    if per_run is not None:
        lines += [f"  per_run_ceiling_usd: {per_run}"]
    if tiers is not None:
        lines += ["  tiers:"] + [f"    {lens}:\n      review: {tier}"
                                 for lens, tier in tiers.items()]
    lines += ["  round0:", "    steps:"]
    lines += [f"      {name}: {json.dumps(command)}" for name, command in steps.items()]
    lines += [f"    accepted_skips: {json.dumps(list(accepted))}"]
    lines += [f"    suite: {json.dumps(suite)}", "    timeout_seconds: 120",
              "  review:", "    max_turns: 3", "    timeout_seconds: 60", ""]
    return "\n".join(lines)


@pytest.fixture
def repo(tmp_path):
    """A tiny repository initialised with .curamoir/ and committed: `base`
    the first commit, `head` a second that changes the code and a test."""
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    _git(tmp_path, "init", "-q", "-b", "main", str(root))
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    (root / "pyproject.toml").write_text("[project]\nname = 'pkg'\n", encoding="utf-8")
    (root / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "pkg" / "core.py").write_text(CORE, encoding="utf-8")
    (root / "tests" / "test_core.py").write_text(TESTS, encoding="utf-8")
    init_repo(root)
    configure(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    (root / "src" / "pkg" / "core.py").write_text(CORE + "\n\nLIMIT = 3\n", encoding="utf-8")
    (root / "tests" / "test_core.py").write_text(CHANGED_TESTS, encoding="utf-8")
    _git(root, "commit", "-q", "-am", "head")
    return root


def configure(root, *, steps=None, suite=PYTEST, per_run=None, accepted=(), tiers=None,
              models=None):
    """Write the gate block (and, with `per_run`, a planted
    gate.per_run_ceiling_usd; with `tiers`, gate.tiers' review tier per lens;
    with `models`, the models block's ids by tier) into the scaffolded
    config. Without `per_run` the gate's ceiling is the default, $15 (Rob,
    2026-12-01)."""
    path = root / ".curamoir" / "curamoir.yaml"
    text = path.read_text(encoding="utf-8").split("\ngate:\n")[0]
    text += gate_config(steps=steps, suite=suite, accepted=accepted, tiers=tiers,
                        per_run=per_run)
    for tier, model in (models or {}).items():
        line = f"  {tier}: {SCAFFOLD_MODELS[tier]}\n"
        assert line in text
        text = text.replace(line, f"  {tier}: {model}\n")
    path.write_text(text, encoding="utf-8")


#: The scaffolded models block (scaffold.init_repo), which budget.prices prices.
SCAFFOLD_MODELS = {"cheap": "claude-sonnet-5", "deep": "claude-opus-5"}


def finding(lens):
    return {"lens": lens, "severity": "IMPORTANT", "path": "src/pkg/core.py", "start_line": 1,
            "end_line": 2, "claim": "the limit is never read", "evidence": "walked it",
            "verification_level": "walked"}


CACHE_COUNTS = ("cache_creation_input_tokens", "cache_read_input_tokens")


def payloads(no_usage=(), null_cache=(), no_cache=()):
    """The four reviewers' payloads: `no_usage` lenses report no usage
    object, `null_cache` ones null both cache counts, `no_cache` ones leave
    both cache keys out."""
    found = {}
    for lens in ("correctness", "edge_cases", "provenance", "clarity"):
        items = [finding(lens)] if lens == "correctness" else []
        payload = claude_payloads.success(f"Read it.\n\nR5-FINDINGS: {json.dumps(items)}\n")
        if lens in no_usage:
            del payload["usage"]
        # Source: https://docs.claude.com/en/api/messages ("usage"), cache counts nullable.
        # There cache_creation_input_tokens and cache_read_input_tokens are each
        # "integer or null": null_cache sets them to null, the documented shape;
        # no_cache leaves both keys out, read under the same rule (a count not
        # given is no count), as its own case.
        if lens in null_cache:
            payload["usage"].update(dict.fromkeys(CACHE_COUNTS))
        if lens in no_cache:
            for name in CACHE_COUNTS:
                del payload["usage"][name]
        found[lens] = payload
    return found


@pytest.fixture
def reviewers(tmp_path, monkeypatch):
    """Point gate_job.CLAUDE at a stand-in answering by the lens its prompt
    names: `.marker` is the file each call appends a JSON line to (with the
    brief file's text, or None, whether the prompt names that file, and the
    call's start and end in epoch seconds), and `.install(results)` replaces
    the answers."""
    marker = tmp_path / "calls.jsonl"

    def install(results, hold=0, stray=None):
        """`hold`: seconds each call sleeps, its payload's duration_ms then
        the time the call itself measured. `stray`: a file each call writes
        into its working directory (the review clone)."""
        script = tmp_path / "bin" / "reviewer"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            "started = time.time()\n"
            f"results = {results!r}\n"
            "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
            "lens = prompt.split('lens ')[1].split('.')[0]\n"
            f"time.sleep({hold!r})\n"
            f"if {stray!r} is not None:\n"
            f"    open({stray!r}, 'w', encoding='utf-8').write(lens + '\\n')\n"
            "payload = dict(results[lens])\n"
            "ended = time.time()\n"
            f"if {hold!r}:\n"
            "    payload['duration_ms'] = int((ended - started) * 1000)\n"
            "brief = None\n"
            "if os.path.isfile('.curamoir-review/brief.md'):\n"
            "    brief = open('.curamoir-review/brief.md', encoding='utf-8').read()\n"
            f"with open({str(marker)!r}, 'a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps({'lens': lens, 'brief': brief,\n"
            "        'brief_named': '`.curamoir-review/brief.md`' in prompt,\n"
            "        'diff': os.path.isfile('.curamoir-review/change.diff'),\n"
            "        'model': sys.argv[sys.argv.index('--model') + 1],\n"
            "        'cap': sys.argv[sys.argv.index('--max-budget-usd') + 1],\n"
            "        'started': started, 'ended': ended}) + '\\n')\n"
            "print(json.dumps(payload))\n", encoding="utf-8")
        script.chmod(0o755)
        monkeypatch.setattr(gate_job, "CLAUDE", str(script))

    install(payloads())
    return SimpleNamespace(marker=marker, install=install)


def calls(reviewers):
    marker = reviewers.marker
    if not marker.exists():
        return []
    return [json.loads(line) for line in marker.read_text(encoding="utf-8").splitlines()]


class Recording:
    """The real OS sandbox, recording every wrap and self-test."""

    def __init__(self):
        self.wrapped, self.self_tests = [], []

    def wrap(self, argv, **options):
        self.wrapped.append(list(argv))
        return os_sandbox.wrap(argv, **options)

    def self_test(self, clone, run_dir, **options):
        self.self_tests.append(str(clone))
        return os_sandbox.self_test(clone, run_dir, **options)


@pytest.fixture
def sandbox(monkeypatch):
    recording = Recording()
    monkeypatch.setattr(green_gate, "OS_SANDBOX", recording)
    return recording


def gate(repo, capsys, *extra, base="HEAD~1", head="HEAD"):
    code = main(["run", "gate", "--repo", str(repo), "--bead", BEAD, "--base", base,
                 "--head", head, *extra])
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 1, out
    return code, json.loads(lines[0]), err


def record_of(repo):
    return json.loads((repo / ".curamoir" / "state" / "r5" / BEAD / "record.json")
                      .read_text(encoding="utf-8"))


def gate_lines(repo):
    ledger = (repo / ".curamoir" / "state" / "ledger.jsonl").read_text(encoding="utf-8")
    return [line for line in map(json.loads, ledger.splitlines())
            if line.get("kind") == "job" and line.get("job") == "gate"]


def assert_no_run_directory(repo):
    """Both clones and the run directory are gone, and no orphan is left
    for doctor to report."""
    scope = worktrees.worktrees_root(repo) / BEAD
    assert scope.is_dir() and list(scope.iterdir()) == []
    assert worktrees.orphans(repo) == []


def status(repo):
    """The checkout's state, but for the ledger, which the runner writes for
    every job (committed in a real repository, new here)."""
    return (_git(repo, "status", "--porcelain", "--untracked-files=all", "--",
                 ":(exclude).curamoir/state/ledger.jsonl"),
            _git(repo, "rev-parse", "HEAD"))


# --- options -----------------------------------------------------------------------

def fallback(out):
    """The one line on stdout when the body never ran: everything null but
    the job, the state and the reason."""
    (line,) = [json.loads(text) for text in out.splitlines()]
    assert {key: value for key, value in line.items() if key not in ("state", "reason")} == {
        "job": "gate", "bead": None, "base": None, "head": None, "verdict": None,
        "record": None, "round0": None, "round1": None}
    return line


def test_the_gate_needs_bead_base_and_head_and_still_prints_its_state_line(repo, capsys):
    code = main(["run", "gate", "--repo", str(repo), "--base", "HEAD", "--head", "HEAD"])
    out, err = capsys.readouterr()
    assert code == runner.EXIT_NOT_A_JOB and "needs --bead" in err
    line = fallback(out)
    assert line["state"] == "REFUSED" and "needs --bead" in line["reason"]


def test_no_curamoir_directory_still_prints_the_state_line(tmp_path, capsys):
    bare = tmp_path / "bare"
    bare.mkdir()
    code = main(["run", "gate", "--repo", str(bare), "--bead", BEAD, "--base", "HEAD",
                 "--head", "HEAD"])
    out, _ = capsys.readouterr()
    assert code == runner.EXIT_UNUSABLE_ROOT
    line = fallback(out)
    assert line["state"] == "REFUSED" and "no .curamoir/" in line["reason"]


def test_a_guard_refusal_before_the_body_still_prints_the_state_line(repo, capsys, reviewers,
                                                                    sandbox):
    (repo / ".curamoir" / "PAUSE").write_text("", encoding="utf-8")

    code, out, err = _raw(repo, capsys)

    assert code == runner.EXIT_REFUSED and "refused (paused)" in err
    line = fallback(out)
    assert line["state"] == "REFUSED" and "paused" in line["reason"]
    assert sandbox.self_tests == [] and calls(reviewers) == []


def test_a_crash_before_the_body_prints_a_failed_state_line(repo, capsys, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the guard layer broke")

    monkeypatch.setattr(runner, "run_guarded", broken)

    code, out, _ = _raw(repo, capsys)

    assert code == runner.EXIT_FAILURE
    line = fallback(out)
    assert line["state"] == "FAILED" and "the guard layer broke" in line["reason"]


def test_a_crash_in_the_body_prints_one_failed_state_line_and_exits_1(repo, capsys,
                                                                       monkeypatch):
    def broken(repo):
        raise RuntimeError("config exploded")

    monkeypatch.setattr(gate_job, "strict_config", broken)

    code, out, err = _raw(repo, capsys)

    assert code == runner.EXIT_FAILURE and "config exploded" in err
    (line,) = [json.loads(text) for text in out.splitlines()]
    assert line["state"] == "FAILED" and line["bead"] == BEAD
    assert line["reason"] == "RuntimeError: config exploded"
    assert gate_lines(repo)[0]["outcome"] == "failure"


def _raw(repo, capsys):
    code = main(["run", "gate", "--repo", str(repo), "--bead", BEAD, "--base", "HEAD~1",
                 "--head", "HEAD"])
    out, err = capsys.readouterr()
    return code, out, err


def test_branch_and_brief_are_the_gates_alone(repo, capsys):
    code = main(["run", "mutations", "--repo", str(repo), "--base", "HEAD", "--head", "HEAD",
                 "--brief", "b.md", "--bead", BEAD])
    _, err = capsys.readouterr()
    assert code == runner.EXIT_NOT_A_JOB and "takes no --bead" in err

    report = runner.run_job(repo, "gate", options={"bead": BEAD, "base": "HEAD",
                                                   "head": "HEAD", "colour": "red"})
    assert report.exit_code == runner.EXIT_NOT_A_JOB and "takes no --colour" in report.sentence


# --- a clean run ---------------------------------------------------------------------

@needs_ast_grep
def test_a_clean_run_records_both_rounds_and_the_raw_output_and_exits_0(
        repo, capsys, reviewers, sandbox, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("Add the limit.\n", encoding="utf-8")
    before = status(repo)
    base, head = _git(repo, "rev-parse", "HEAD~1"), _git(repo, "rev-parse", "HEAD")
    # Each reviewer takes a second and reports the time it measured.
    reviewers.install(payloads(), hold=1.0)

    code, line, err = gate(repo, capsys, "--branch", "feature", "--brief", str(brief))

    assert code == runner.EXIT_SUCCESS, err
    assert line["state"] == "REVIEWED" and line["verdict"] is None and line["reason"] is None
    assert (line["job"], line["bead"], line["base"], line["head"]) == ("gate", BEAD, base, head)
    assert line["record"] == f".curamoir/state/r5/{BEAD}/record.json"
    assert line["round0"] == {"passed": True, "failed_steps": [], "findings": 0}
    round1 = line["round1"]
    assert round1["fix_list"] == 1 and round1["unavailable"] == []
    assert round1["checkout_changed"] == ""
    assert round1["lenses"]["correctness"] == {
        "status": "ok", "model": "claude-opus-5", "reason": None,
        "findings": {"CRITICAL": 0, "IMPORTANT": 1, "MINOR": 0}}
    assert round1["lenses"]["clarity"]["model"] == "claude-sonnet-5"
    assert round1["tokens"] == {"input_tokens": 4800, "output_tokens": 1360,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0}
    assert round1["cost_usd"] == pytest.approx(0.08) and round1["estimate_usd"] > 0
    assert "ran 'gate': success" in err
    # The four calls overlapped, so the round's wall clock is under the sum of
    # the lenses' durations: the spec's acceptance comparison.
    made = calls(reviewers)
    assert max(c["started"] for c in made) < min(c["ended"] for c in made)
    assert round1["sum_duration_s"] >= 4.0
    assert round1["wall_clock_s"] < round1["sum_duration_s"]

    saved = record_of(repo)
    assert (saved["branch"], saved["base"], saved["head"]) == ("feature", base, head)
    assert [(r["n"], r["kind"]) for r in saved["rounds"]] == [(1, "preflight"), (2, "review")]
    assert [s["name"] for s in saved["rounds"][0]["preflight"]["steps"]] == ["check", "suite"]
    assert "verdict" not in saved

    raw = repo / ".curamoir" / "state" / "r5" / BEAD / "round-2"
    assert sorted(p.name for p in raw.iterdir()) == sorted(
        [f"{lens}-1.{kind}" for lens in ("correctness", "edge_cases", "provenance", "clarity")
         for kind in ("report.md", "payload.json")] + ["spend.json"])
    assert "R5-FINDINGS" in (raw / "correctness-1.report.md").read_text(encoding="utf-8")

    assert sorted(c["lens"] for c in made) == ["clarity", "correctness", "edge_cases",
                                               "provenance"]
    assert all(c["brief"] == "Add the limit.\n" and c["brief_named"] and c["diff"]
               for c in made)
    # Every round-0 step went through the OS sandbox, after its self-test.
    assert sandbox.self_tests and [argv[0] for argv in sandbox.wrapped] == [sys.executable] * 2

    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "success"
    assert (ledger["input_tokens"], ledger["output_tokens"]) == (4800, 1360)
    assert ledger["model"] == "claude-opus-5" and ledger["cost_usd"] == pytest.approx(0.08)
    assert "cache_creation_input_tokens" not in ledger

    # The real checkout is as it was: the record is ignored state.
    assert status(repo) == before
    assert_no_run_directory(repo)


#: One turn's headroom at the shipped prices (budget.turn_headroom): the
#: three deep lenses on claude-opus-5, clarity on claude-sonnet-5.
HEADROOM = {"correctness": 2.30, "edge_cases": 2.30, "provenance": 2.30, "clarity": 0.92}


def spend_file(repo):
    return json.loads((repo / ".curamoir" / "state" / "r5" / BEAD / "round-2" / "spend.json")
                      .read_text(encoding="utf-8"))


@needs_ast_grep
def test_every_reviewer_call_is_capped_at_its_share_after_the_headroom(
        repo, capsys, reviewers, sandbox):
    """Rob, 2026-12-01: with the default $15 gate.per_run_ceiling_usd and an
    empty month, $7.82 of headroom (3 x $2.30 + $0.92) is reserved and each
    of the four reviewers is started with `--max-budget-usd` $1.79, a
    quarter of the $7.18 left rounded down to the cent. The spend is written beside the record and
    summarised on the state line."""
    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED", err
    assert sorted(call["cap"] for call in calls(reviewers)) == ["1.7900"] * 4
    spend = line["round1"]["spend"]
    assert spend["caps"] == dict.fromkeys(HEADROOM, 1.79) and spend["degraded"] is False
    assert spend["headroom"] == {name: pytest.approx(usd) for name, usd in HEADROOM.items()}
    saved = spend_file(repo)
    assert saved["degraded"] is False and saved["why"] is None
    assert [(c["lens"], c["attempt"], c["cap"], c["stop"]) for c in saved["calls"]] == [
        (name, 1, 1.79, None) for name in ("correctness", "edge_cases", "provenance",
                                            "clarity")]
    assert saved["totals"]["remaining_usd"] == 15
    assert saved["estimate"]["total_usd"] == pytest.approx(line["round1"]["estimate_usd"])
    assert "degraded" not in err


@needs_ast_grep
def test_an_overshoot_past_the_headroom_is_degraded_on_the_state_line_and_in_spend_json(
        repo, capsys, reviewers, sandbox):
    """clarity stopped at its $1.79 cap having spent $3.00: $1.21 over it,
    past its $0.92 headroom. Its UNAVAILABLE reason is on its lens entry."""
    found = payloads()
    found["clarity"] = claude_payloads.real_max_budget(cost=3.0, model="claude-sonnet-5")
    reviewers.install(found)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED", err
    assert line["round1"]["spend"]["degraded"] is True
    assert line["round1"]["unavailable"] == ["clarity"]
    assert len([c for c in calls(reviewers) if c["lens"] == "clarity"]) == 1  # not retried
    saved = spend_file(repo)
    [clarity] = [c for c in saved["calls"] if c["lens"] == "clarity"]
    assert clarity["stop"] == "max_budget" and clarity["overshoot"] == pytest.approx(1.21)
    why = ("clarity attempt 1 overshot its $1.7900 cap by $1.2100, over its $0.9200 "
           "headroom")
    reason = ("budget cap reached, so it was not retried: a call stopped at its own limit "
              "is never retried")
    assert line["round1"]["lenses"]["clarity"]["reason"] == reason
    assert line["round1"]["lenses"]["correctness"]["reason"] is None
    assert saved["reasons"] == {"clarity": reason}
    assert saved["degraded"] is True and saved["why"] == why
    assert f"round 1's spend is degraded ({why})" in err


@needs_ast_grep
def test_an_overshoot_within_the_headroom_is_not_degraded(repo, capsys, reviewers, sandbox):
    found = payloads()
    found["clarity"] = claude_payloads.real_max_budget(cost=2.5, model="claude-sonnet-5")
    reviewers.install(found)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS, err
    assert line["round1"]["spend"]["degraded"] is False
    assert spend_file(repo)["degraded"] is False and "degraded" not in err


@needs_ast_grep
def test_a_reviewer_stopped_at_its_turn_limit_is_called_once(repo, capsys, reviewers, sandbox):
    found = payloads()
    found["correctness"] = claude_payloads.real_max_turns(cost=1.0)
    reviewers.install(found)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS, err
    assert line["round1"]["unavailable"] == ["correctness"]
    assert len([c for c in calls(reviewers) if c["lens"] == "correctness"]) == 1


@needs_ast_grep
def test_without_branch_the_record_names_the_checkouts_branch(repo, capsys, reviewers,
                                                              sandbox):
    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED"
    assert record_of(repo)["branch"] == "main"


@needs_ast_grep
def test_a_reviewer_that_changes_its_checkout_is_named_on_the_state_and_ledger_lines(
        repo, capsys, reviewers, sandbox):
    reviewers.install(payloads(), stray="stray.txt")

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED"
    changed = line["round1"]["checkout_changed"]
    assert "stray.txt" in changed
    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "success"
    assert ledger["message"].endswith(f"; a reviewer changed its checkout ({changed})")


@needs_ast_grep
def test_a_crash_after_the_round_was_reviewed_reports_failed_not_reviewed(
        repo, capsys, reviewers, sandbox, monkeypatch):
    """The state line never says REVIEWED for a run that then crashed (here
    on leaving the run directory, with a non-clean-up error)."""
    real = worktrees.RunWorktrees.__exit__

    def crash_on_leaving(self, *exc):
        real(self, *exc)
        raise RuntimeError("the run directory exploded")

    monkeypatch.setattr(worktrees.RunWorktrees, "__exit__", crash_on_leaving)

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_FAILURE
    assert line["state"] == "FAILED" and line["verdict"] is None
    assert line["reason"] == "RuntimeError: the run directory exploded"
    assert line["round1"]["fix_list"] == 1  # round 1 had run
    assert len(calls(reviewers)) == 4


@needs_ast_grep
def test_a_reviewer_that_reported_no_usage_makes_the_counts_unrecorded(
        repo, capsys, reviewers, sandbox):
    reviewers.install(payloads(no_usage=("clarity",)))

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS
    assert line["round1"]["tokens"]["input_tokens"] is None
    (ledger,) = gate_lines(repo)
    assert (ledger["input_tokens"], ledger["output_tokens"]) == ("unrecorded", "unrecorded")
    assert ledger["model"] == "claude-opus-5" and ledger["cost_usd"] == pytest.approx(0.08)


@needs_ast_grep
@pytest.mark.parametrize("shape", ["null_cache", "no_cache"])
def test_a_reviewer_whose_usage_omits_the_cache_counts_is_recorded_as_the_sweep_records_it(
        repo, capsys, reviewers, sandbox, shape):
    reviewers.install(payloads(**{shape: ("clarity", "provenance")}))

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS
    assert line["round1"]["tokens"] == {"input_tokens": 4800, "output_tokens": 1360,
                                        "cache_creation_input_tokens": 0,
                                        "cache_read_input_tokens": 0}
    (ledger,) = gate_lines(repo)
    assert (ledger["input_tokens"], ledger["output_tokens"]) == (4800, 1360)
    assert "cache_creation_input_tokens" not in ledger


@needs_ast_grep
def test_a_skip_the_config_accepts_is_minor_and_the_gate_goes_on_to_round_1(
        repo, capsys, reviewers, sandbox):
    reason = "no network in the sandbox"
    configure(repo, accepted=(reason,))
    (repo / "tests" / "test_core.py").write_text(
        CHANGED_TESTS + f"\n\n@__import__('pytest').mark.skipif(True, reason={reason!r})\n"
                        "def test_online():\n    assert False\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "a skipped test")

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED"
    assert line["round0"] == {"passed": True, "failed_steps": [], "findings": 1}
    (minor,) = record_of(repo)["rounds"][0]["lenses"]["provenance"]["findings"]
    assert minor["severity"] == "MINOR" and minor["claim"].endswith(f"accepted reason: {reason}")


# --- round 0 failing, the budget, refusals ------------------------------------------

@needs_ast_grep
def test_a_failing_round_0_ends_preflight_failed_and_dispatches_nothing(
        repo, capsys, reviewers, sandbox):
    configure(repo, steps={"check": f"{sys.executable} -c 'raise SystemExit(3)'"})

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_FAILURE and "ran 'gate': failure" in err
    assert line["state"] == "PREFLIGHT_FAILED" and line["verdict"] is None
    assert line["round0"]["failed_steps"] == ["check"] and line["round1"] is None
    saved = record_of(repo)
    assert saved["verdict"]["state"] == "PREFLIGHT_FAILED"
    assert [r["kind"] for r in saved["rounds"]] == ["preflight"]
    assert saved["rounds"][0]["preflight"]["steps"][0]["exit"] == 3
    assert calls(reviewers) == []
    assert not (repo / ".curamoir" / "state" / "r5" / BEAD / "round-2").exists()
    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "failure"
    assert not {"input_tokens", "output_tokens", "model", "cost_usd"} & ledger.keys()
    assert_no_run_directory(repo)


@needs_ast_grep
def test_an_over_budget_round_is_refused_with_the_budget_verdict_before_any_dispatch(
        repo, capsys, reviewers, sandbox):
    configure(repo, per_run=0.01)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and "refused (budget)" in err
    assert line["state"] == "BUDGET" and line["verdict"] is None
    assert line["reason"].startswith(
        "round 1 may spend $0.01, less $7.82 reserved as one turn's headroom per lens "
        "(correctness $2.3000, edge_cases $2.3000, provenance $2.3000, clarity $0.9200), "
        "which leaves each lens a share of $0.0000; share against floor: "
        "correctness $0.0000 < $")
    assert line["reason"].endswith(
        "per deep lens ($0.02 per KB of the diff and brief, measured on the one real gate "
        "run, 2026-12-01), so nothing was dispatched")
    saved = record_of(repo)
    assert saved["verdict"]["state"] == "BUDGET"
    assert saved["verdict"]["head_sha"] == _git(repo, "rev-parse", "HEAD")
    assert saved["verdict"]["tree_sha"] == _git(repo, "rev-parse", "HEAD^{tree}")
    assert [r["kind"] for r in saved["rounds"]] == ["preflight"]
    assert calls(reviewers) == []
    (ledger,) = gate_lines(repo)
    assert (ledger["outcome"], ledger["reason"]) == ("refused", "budget")
    assert not {"input_tokens", "output_tokens", "model", "cost_usd"} & ledger.keys()

    # The BUDGET record stays; the next run is refused saying how to recover.
    code, line, _ = gate(repo, capsys)
    assert code == runner.EXIT_REFUSED and line["reason"] == RECORD_EXISTS
    assert record_of(repo) == saved


@pytest.mark.parametrize(("tiers", "models", "unpriced"), [
    # No lens reviews on the deep tier, so only the price check names models.deep.
    (dict.fromkeys(("correctness", "edge_cases", "provenance", "clarity"), "cheap"),
     {"deep": "mystery-deep"}, "mystery-deep"),
    (None, {"cheap": "mystery-cheap"}, "mystery-cheap"),
], ids=["deep", "a-lens-tier"])
def test_an_unpriced_model_is_a_budget_refusal_before_anything_runs(
        repo, capsys, reviewers, sandbox, tiers, models, unpriced):
    configure(repo, tiers=tiers, models=models)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and "refused (budget)" in err
    assert line["state"] == "REFUSED" and line["record"] is None
    assert line["reason"] == (f"model {unpriced!r} is not in budget.prices, so round 1 cannot "
                              "be priced before it runs")
    assert not (repo / ".curamoir" / "state" / "r5" / BEAD).exists()
    assert sandbox.wrapped == [] and sandbox.self_tests == [] and calls(reviewers) == []
    (ledger,) = gate_lines(repo)
    assert (ledger["outcome"], ledger["reason"]) == ("refused", "budget")


def test_no_os_sandbox_refuses_and_runs_nothing(repo, capsys, reviewers, monkeypatch):
    absent = Absent()
    monkeypatch.setattr(green_gate, "OS_SANDBOX", absent)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and "refused (sandbox)" in err
    assert line["state"] == "REFUSED" and line["record"] is None and line["round0"] is None
    assert absent.self_tests and absent.wrapped == []
    assert not (repo / ".curamoir" / "state" / "r5" / BEAD).exists()
    assert calls(reviewers) == []


def test_an_existing_record_is_refused_and_kept(repo, capsys, reviewers, sandbox):
    path = repo / ".curamoir" / "state" / "r5" / BEAD / "record.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"rounds": []}\n', encoding="utf-8")

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED
    assert line["state"] == "REFUSED" and line["reason"] == RECORD_EXISTS
    assert path.read_text(encoding="utf-8") == '{"rounds": []}\n'
    assert sandbox.wrapped == [] and calls(reviewers) == []


RECOVERY = (f"to run the gate for {BEAD} again from the start, remove its record directory "
            f".curamoir/state/r5/{BEAD}/")
RECORD_EXISTS = (f"a gate record for {BEAD} already exists at "
                 f".curamoir/state/r5/{BEAD}/record.json; this slice does not replace one: "
                 + RECOVERY)


def test_raw_output_left_from_an_earlier_run_without_its_record_is_refused(
        repo, capsys, reviewers, sandbox):
    """The record and its raw output live together: a round-2/ left behind
    when only record.json was removed would mix with the new run's."""
    directory = repo / ".curamoir" / "state" / "r5" / BEAD
    (directory / "round-2").mkdir(parents=True)
    (directory / "round-2" / "clarity-2.report.md").write_text("old\n", encoding="utf-8")
    (directory / record.LOCK_NAME).write_text("", encoding="utf-8")

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and line["state"] == "REFUSED"
    assert line["reason"] == (f".curamoir/state/r5/{BEAD}/ holds round-2 from an earlier run "
                              "but no record, and a new run's raw output would be mixed with "
                              "it: " + RECOVERY)
    assert (directory / "round-2" / "clarity-2.report.md").read_text(encoding="utf-8") == "old\n"
    assert sandbox.wrapped == [] and sandbox.self_tests == [] and calls(reviewers) == []


@pytest.mark.parametrize("shape", ["a file", 0o000, 0o600, 0o300])
def test_a_record_directory_that_cannot_be_read_is_refused_not_a_crash(
        repo, capsys, reviewers, sandbox, shape):
    """A file where the bead's record directory should be, or a directory
    the run cannot search (0o000, 0o600: Path.exists() on record.json raises
    on Python 3.12) or list (0o300): each is a refusal with its recovery,
    never a traceback (cm-8ap.29, correctness)."""
    directory = repo / ".curamoir" / "state" / "r5" / BEAD
    directory.parent.mkdir(parents=True, exist_ok=True)
    if shape == "a file":
        directory.write_text("not a directory\n", encoding="utf-8")
    else:
        directory.mkdir()
        directory.chmod(shape)
    try:
        code, line, _ = gate(repo, capsys)
    finally:
        if shape != "a file":
            directory.chmod(0o700)

    assert code == runner.EXIT_REFUSED and line["state"] == "REFUSED"
    assert line["reason"].startswith(f"the record directory .curamoir/state/r5/{BEAD}/ cannot "
                                     "be read (")
    assert line["reason"].endswith("): " + RECOVERY)
    assert ("Not a directory" if shape == "a file" else "Permission denied") in line["reason"]
    assert sandbox.wrapped == [] and sandbox.self_tests == [] and calls(reviewers) == []


def test_existence_is_absent_only_for_no_such_file(tmp_path):
    """_exists raises for a directory it cannot search on every Python
    version, where Path.exists() returns False on 3.14: only "no such file"
    is absent (cm-8ap.29, correctness)."""
    assert gate_job._exists(tmp_path / "absent" / "record.json") is False
    (tmp_path / "present").write_text("", encoding="utf-8")
    assert gate_job._exists(tmp_path / "present") is True
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0o600)
    try:
        with pytest.raises(PermissionError):
            gate_job._exists(closed / "record.json")
    finally:
        closed.chmod(0o700)


def test_only_the_records_lock_is_not_a_leftover(tmp_path):
    (tmp_path / record.LOCK_NAME).write_text("", encoding="utf-8")
    assert gate_job._leftovers(tmp_path) == []
    assert gate_job._leftovers(tmp_path / "absent") == []
    (tmp_path / "round-2").mkdir()
    (tmp_path / "notes.txt").write_text("", encoding="utf-8")
    assert gate_job._leftovers(tmp_path) == ["notes.txt", "round-2"]


def test_a_prompt_over_the_argv_bound_is_refused_before_anything_runs(
        repo, capsys, reviewers, sandbox, monkeypatch):
    monkeypatch.setattr(rounds, "MAX_PROMPT_BYTES", 100)

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and line["state"] == "REFUSED"
    assert "over the 100-byte bound" in line["reason"]
    assert "nothing was dispatched" in line["reason"]
    assert sandbox.wrapped == [] and sandbox.self_tests == [] and calls(reviewers) == []
    assert not (repo / ".curamoir" / "state" / "r5").exists()


def plant_review_links(repo, outside, *, whole_directory):
    """Commit, on top of HEAD, `.curamoir-review` tracked as a symlink to the
    directory `outside` (`whole_directory`), or `.curamoir-review/brief.md`
    and `.curamoir-review/change.diff` as symlinks to files in it, each
    holding ORIGINAL. Returns those outside files (cm-8ap.29 edge-cases
    5cfb3d0e06a82ff4: the gate wrote through them, outside the clone)."""
    outside.mkdir()
    victims = [outside / rounds.REVIEW_BRIEF_NAME, outside / rounds.REVIEW_DIFF_NAME]
    for victim in victims:
        victim.write_text("ORIGINAL\n", encoding="utf-8")
    planted = repo / rounds.REVIEW_DIR
    if whole_directory:
        planted.symlink_to(outside, target_is_directory=True)
    else:
        planted.mkdir()
        for victim in victims:
            (planted / victim.name).symlink_to(victim)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "plant the review files")
    return victims


@pytest.mark.parametrize("whole_directory", [False, True], ids=["files", "directory"])
def test_a_head_that_tracks_the_review_directory_is_refused_before_anything_runs(
        repo, capsys, reviewers, sandbox, tmp_path, whole_directory):
    victims = plant_review_links(repo, tmp_path / "outside", whole_directory=whole_directory)
    brief = tmp_path / "brief.md"
    brief.write_text("PLANTED BRIEF\n", encoding="utf-8")

    code, line, _ = gate(repo, capsys, "--brief", str(brief), base="HEAD~2")

    assert code == runner.EXIT_REFUSED and line["state"] == "REFUSED"
    assert f"HEAD tracks {rounds.REVIEW_DIR}" in line["reason"]
    assert "will not overwrite a tracked path" in line["reason"]
    assert sandbox.wrapped == [] and sandbox.self_tests == [] and calls(reviewers) == []
    assert not (repo / ".curamoir" / "state" / "r5").exists()
    assert [v.read_text(encoding="utf-8") for v in victims] == ["ORIGINAL\n"] * 2


@needs_ast_grep
@pytest.mark.parametrize("whole_directory", [False, True], ids=["files", "directory"])
def test_review_files_that_would_follow_a_link_fail_the_run_before_any_reviewer(
        repo, capsys, reviewers, sandbox, tmp_path, monkeypatch, whole_directory):
    """The second layer: with the HEAD check out of the way, the writers
    themselves refuse the planted directory, and nothing outside is written."""
    victims = plant_review_links(repo, tmp_path / "outside", whole_directory=whole_directory)
    monkeypatch.setattr(gate_job, "_tracked_review_paths", lambda repo, head: [])
    brief = tmp_path / "brief.md"
    brief.write_text("PLANTED BRIEF\n", encoding="utf-8")

    code, line, _ = gate(repo, capsys, "--brief", str(brief), base="HEAD~2")

    assert code == runner.EXIT_FAILURE and line["state"] == "FAILED", line
    assert "review files were not written" in line["reason"]
    assert f"{rounds.REVIEW_DIR} is already in the review clone" in line["reason"]
    assert calls(reviewers) == []
    assert [v.read_text(encoding="utf-8") for v in victims] == ["ORIGINAL\n"] * 2


def test_a_file_whose_name_only_starts_like_the_review_directory_is_not_refused(repo):
    (repo / f"{rounds.REVIEW_DIR}-notes").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "notes")

    assert gate_job._tracked_review_paths(repo, _git(repo, "rev-parse", "HEAD")) == []


@needs_ast_grep
def test_a_brief_over_the_single_argument_limit_reaches_every_reviewer_as_a_file(
        repo, capsys, reviewers, sandbox, tmp_path):
    """Linux refuses one argv string over 128 KiB (E2BIG): a brief that size
    embedded in the prompt would fail every call to start."""
    # The brief's bytes count in the floor: $0.02 per KB, about $4.1 per deep
    # lens, over the default $15 ceiling's $1.79 share and under $30's $5.54.
    configure(repo, per_run=30)
    text = "Add the limit.\n" + "x" * (200 << 10) + "\n"
    brief = tmp_path / "brief.md"
    brief.write_text(text, encoding="utf-8")

    code, line, err = gate(repo, capsys, "--brief", str(brief))

    assert code == runner.EXIT_SUCCESS, err
    assert line["state"] == "REVIEWED" and line["round1"]["unavailable"] == []
    assert line["round1"]["checkout_changed"] == ""
    made = calls(reviewers)
    assert len(made) == 4 and all(c["brief"] == text and c["brief_named"] for c in made)


@pytest.mark.parametrize(("extra", "why"), [
    (("--bead", "../x"), "cannot name a record directory"),
    (("--base", "f" * 40), "does not name a commit"),
    (("--brief", "/nonexistent/brief.md"), "cannot be read"),
])
def test_bad_inputs_are_refused_before_anything_is_made(repo, capsys, reviewers, sandbox,
                                                        extra, why):
    arguments = {"--bead": BEAD, "--base": "HEAD~1", "--head": "HEAD"}
    arguments.update(dict(zip(extra[::2], extra[1::2], strict=True)))
    code = main(["run", "gate", "--repo", str(repo),
                 *[part for pair in arguments.items() for part in pair]])
    out, _ = capsys.readouterr()

    line = json.loads(out)
    assert code == runner.EXIT_REFUSED and line["state"] == "REFUSED" and why in line["reason"]
    assert sandbox.wrapped == [] and sandbox.self_tests == [] and calls(reviewers) == []
    assert not (repo / ".curamoir" / "state" / "r5").exists()


def test_a_suite_with_nothing_to_run_cannot_be_detected_and_is_refused(
        repo, capsys, reviewers, sandbox):
    configure(repo, suite="")
    (repo / "pyproject.toml").unlink()
    _git(repo, "commit", "-q", "-am", "no marker")

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and "no suite to run" in line["reason"]
    assert sandbox.wrapped == [] and line["record"] is None


# --- the review's fix round: the budget's month, raw output, the ledger, quoting ------

def set_on_ceiling(repo, value):
    path = repo / ".curamoir" / "curamoir.yaml"
    text = path.read_text(encoding="utf-8")
    assert "on_ceiling: pause" in text
    path.write_text(text.replace("on_ceiling: pause", f"on_ceiling: {value}"), encoding="utf-8")


def spend(repo, output_tokens):
    """A sweep line this month: claude-sonnet-5 at $10 per million output
    tokens, so 3_990_000 is $39.90 (the scaffold's monthly ceiling is $40)."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    repo_ledger(repo).record(kind="job", job="sweep", reason=None, message="earlier",
                             run_id="a1b2c3d4e5f6", outcome="success", started=now, ended=now,
                             at=now, model="claude-sonnet-5", input_tokens=0,
                             output_tokens=output_tokens)


def remaining(repo, on_ceiling):
    config = gate_job.strict_config(repo)
    config["budget"]["on_ceiling"] = on_ceiling
    notices = []
    run = SimpleNamespace(ledger=repo_ledger(repo),
                          now=lambda: datetime.datetime.now(datetime.timezone.utc))
    found = gate_job._remaining(run, config, budget.PriceTable(config["budget"]["prices"]),
                                notices.append)
    return found, notices


@needs_ast_grep
def test_under_warn_the_months_remainder_does_not_bound_round_1(
        repo, capsys, reviewers, sandbox):
    """With on_ceiling: warn the job guard lets the run through near the
    monthly ceiling, and so does the pre-check: only the per-run ceiling
    ($15, gate.per_run_ceiling_usd) bounds round 1, not what is left of the
    month ($0.10 of $40), and a notice says the monthly ceiling is passed."""
    set_on_ceiling(repo, "warn")
    spend(repo, 3_990_000)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED", err
    assert ("the $40.00 monthly ceiling is passed, or would be by this run (month-to-date "
            "$39.90); budget.on_ceiling is warn, so only the $15.00 per-run ceiling "
            "(gate.per_run_ceiling_usd) bounds round 1") in err
    assert len(calls(reviewers)) == 4


def test_under_warn_a_month_over_its_ceiling_leaves_the_per_run_ceiling(repo):
    spend(repo, 4_100_000)  # $41.00 of $40

    (found, notices) = remaining(repo, "warn")

    assert found == (15, None)
    assert len(notices) == 1 and "monthly ceiling is passed" in notices[0]


def test_under_pause_the_months_remainder_bounds_round_1(repo):
    spend(repo, 3_990_000)

    ((left, why), notices) = remaining(repo, "pause")

    assert left == pytest.approx(0.10) and why is None and notices == []


@pytest.mark.parametrize("tokens", [4_000_000, 4_100_000], ids=["at", "over"])
def test_under_pause_a_month_at_or_over_its_ceiling_is_refused_saying_so(repo, tokens):
    spend(repo, tokens)

    ((left, why), notices) = remaining(repo, "pause")

    assert left == 0 and notices == []
    spent = tokens / 100_000
    assert why == (f"month-to-date spend ${spent:.2f} is already at or over the $40.00 "
                   "monthly ceiling")
    refusal = rounds.plan_caps({"clarity": 0.5}, left, {"clarity": 0.92},
                               exhausted=why).refusal
    assert refusal == (f"round 1 may spend $0.00 ({why}), less $0.92 reserved as one turn's "
                       "headroom per lens (clarity $0.9200), which leaves each lens a share "
                       "of $0.0000; share against floor: clarity $0.0000 < $0.5000; a share "
                       "under its floor cannot pay for the review, so nothing was dispatched")
    assert "-" not in refusal.replace("month-to-date", "")


def test_a_month_under_its_ceiling_by_more_than_a_run_leaves_the_per_run_ceiling(repo):
    assert remaining(repo, "pause") == ((15, None), [])


@pytest.mark.parametrize("on_ceiling", ["pause", "warn"])
def test_a_month_that_cannot_be_totalled_leaves_the_per_run_ceiling(repo, on_ceiling):
    """A ledger line naming a model budget.prices does not price: the month
    cannot be totalled (budget.UnknownModel), so only the per-run ceiling
    bounds round 1, with no notice."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    repo_ledger(repo).record(kind="job", job="sweep", reason=None, message="earlier",
                             run_id="a1b2c3d4e5f6", outcome="success", started=now, ended=now,
                             at=now, model="mystery-model", input_tokens=10,
                             output_tokens=10)

    assert remaining(repo, on_ceiling) == ((15, None), [])


def test_one_raw_file_that_cannot_be_encoded_does_not_stop_the_others(tmp_path):
    """A lone surrogate (a JSON \\ud800 escape in a reviewer's reply) is
    written escaped, and a file that still cannot be written is one notice
    naming it; the lenses after it are written."""
    raw = {"correctness": [{"report_text": "ok \ud800 R5-FINDINGS: []\n",
                            "payload": {"result": "ok \ud800"}}],
           "edge_cases": [{"report_text": "fine\n", "payload": {"result": "fine"}}],
           "clarity": [{"report_text": "also fine\n", "payload": None}]}
    notices = []

    gate_job._write_raw(tmp_path, raw, notices.append)

    target = tmp_path / "round-2"
    assert sorted(p.name for p in target.iterdir()) == [
        "clarity-1.report.md", "correctness-1.payload.json", "correctness-1.report.md",
        "edge_cases-1.payload.json", "edge_cases-1.report.md"]
    assert (target / "correctness-1.report.md").read_text(encoding="utf-8") == (
        "ok \\ud800 R5-FINDINGS: []\n")
    assert json.loads((target / "correctness-1.payload.json").read_text(
        encoding="utf-8")) == {"result": "ok \ud800"}
    assert notices == []


def test_raw_files_that_cannot_be_written_are_one_notice_naming_each(tmp_path):
    (tmp_path / "round-2" / "correctness-1.report.md").mkdir(parents=True)  # a write fails
    raw = {"correctness": [{"report_text": "x\n", "payload": {"bad": {1, 2}}}],
           "edge_cases": [{"report_text": "fine\n", "payload": {"result": "fine"}}]}
    notices = []

    gate_job._write_raw(tmp_path, raw, notices.append)

    target = tmp_path / "round-2"
    assert (target / "edge_cases-1.report.md").read_text(encoding="utf-8") == "fine\n"
    assert (target / "edge_cases-1.payload.json").exists()
    assert not (target / "correctness-1.payload.json").exists()
    (notice,) = notices
    assert notice.startswith(f"round 1's raw output could not all be written to {target}; "
                             "skipped: correctness-1.report.md (IsADirectoryError")
    assert "correctness-1.payload.json (TypeError" in notice


@needs_ast_grep
def test_a_stopped_round_1_keeps_the_raw_output_of_the_attempts_that_finished(
        repo, capsys, reviewers, sandbox, monkeypatch):
    real = rounds.run_round1
    answered = threading.Event()

    def interrupting(*args, **options):
        def review(sandbox_, prompt, model, **call):
            if "lens clarity" in prompt:
                answered.wait(30)
                time.sleep(0.5)  # correctness's attempt is kept by now
                raise KeyboardInterrupt
            if "lens correctness" not in prompt:
                # Past the stop: the call that starts now is killed at once
                # (rounds._Calls.started), and no retry follows it.
                time.sleep(1.5)
            run = fix_step.run_review_step(sandbox_, prompt, model, **call)
            answered.set()
            return run
        return real(*args, run_review=review, **options)

    monkeypatch.setattr(rounds, "run_round1", interrupting)

    with pytest.raises(KeyboardInterrupt):
        main(["run", "gate", "--repo", str(repo), "--bead", BEAD, "--base", "HEAD~1",
              "--head", "HEAD"])

    raw = repo / ".curamoir" / "state" / "r5" / BEAD / "round-2"
    assert sorted(p.name for p in raw.iterdir()) == [
        "correctness-1.payload.json", "correctness-1.report.md", "spend.json"]
    assert "R5-FINDINGS" in (raw / "correctness-1.report.md").read_text(encoding="utf-8")
    assert [c["lens"] for c in calls(reviewers)] == ["correctness"]
    # What is known of the stopped round's spend is kept too: correctness's
    # reported cost, and the killed calls' unreported ones, so no total.
    saved = spend_file(repo)
    assert saved["stopped"] is True and saved["reasons"] == {}
    [answered] = [c for c in saved["calls"] if c["lens"] == "correctness"]
    assert (answered["attempt"], answered["cap"], answered["cost"]) == (1, 1.79, 0.02)
    assert saved["totals"]["cost_usd"] is None
    # The calls that started spent money nobody measured: never $0.
    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "failure"
    assert (ledger["input_tokens"], ledger["output_tokens"]) == ("unrecorded", "unrecorded")
    assert ledger["model"] == "claude-opus-5" and "cost_usd" not in ledger

    # The record has round 0 and no verdict; the next run is refused, saying
    # how to recover, and the record and raw output are kept.
    saved = record_of(repo)
    assert [r["kind"] for r in saved["rounds"]] == ["preflight"] and "verdict" not in saved
    capsys.readouterr()  # the stopped run's own state line
    code, line, _ = gate(repo, capsys)
    assert code == runner.EXIT_REFUSED and line["reason"] == RECORD_EXISTS
    assert record_of(repo) == saved and (raw / "correctness-1.report.md").exists()


@needs_ast_grep
def test_a_round_1_that_crashes_leaves_unrecorded_spend_on_the_line(
        repo, capsys, reviewers, sandbox, monkeypatch):
    def crash(*args, **options):
        raise RuntimeError("the merge fell over")

    monkeypatch.setattr(rounds, "run_round1", crash)

    code, line, _ = gate(repo, capsys)

    assert code != runner.EXIT_SUCCESS and "the merge fell over" in line["reason"]
    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "failure"
    assert (ledger["input_tokens"], ledger["output_tokens"]) == ("unrecorded", "unrecorded")
    assert ledger["model"] == "claude-opus-5" and "cost_usd" not in ledger


@needs_ast_grep
def test_a_round_1_where_no_call_started_drops_the_provisional_cost(
        repo, capsys, reviewers, sandbox, monkeypatch, tmp_path):
    monkeypatch.setattr(gate_job, "CLAUDE", str(tmp_path / "no-such-claude"))

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and len(line["round1"]["unavailable"]) == 4
    (ledger,) = gate_lines(repo)
    assert not {"input_tokens", "output_tokens", "model", "cost_usd"} & ledger.keys()


@needs_ast_grep
def test_a_spend_file_that_cannot_be_written_is_a_notice_and_the_round_stands(
        repo, capsys, reviewers, sandbox, monkeypatch):
    """_write_spend: a directory where round-2/spend.json goes makes the
    write fail. That is one notice naming the file; the round is still
    REVIEWED, its record appended and the raw output written. The directory
    is made once the raw output is written, just before the spend (a
    round-2 left before the run is refused as an earlier run's)."""
    raw = repo / ".curamoir" / "state" / "r5" / BEAD / "round-2"
    real = gate_job._write_raw

    def then_block_the_spend_file(directory, raw_, notice):
        real(directory, raw_, notice)
        (directory / "round-2" / "spend.json").mkdir()

    monkeypatch.setattr(gate_job, "_write_raw", then_block_the_spend_file)

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS and line["state"] == "REVIEWED", err
    assert f"round 1's spend could not be written to {raw / 'spend.json'}: " in err
    assert [r["kind"] for r in record_of(repo)["rounds"]] == ["preflight", "review"]
    assert len(list(raw.glob("*.payload.json"))) == 4
    assert (raw / "spend.json").is_dir()


@needs_ast_grep
def test_a_failed_append_keeps_the_raw_output_and_the_spend(repo, capsys, reviewers, sandbox,
                                                           monkeypatch):
    real = record.append_round

    def refuse_round_2(repo_, bead, round_):
        if round_["kind"] == "review":
            raise record.RecordError("disk full")
        return real(repo_, bead, round_)

    monkeypatch.setattr(record, "append_round", refuse_round_2)

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_FAILURE and line["state"] == "FAILED"
    assert "disk full" in line["reason"]
    raw = repo / ".curamoir" / "state" / "r5" / BEAD / "round-2"
    assert len(list(raw.glob("*.payload.json"))) == 4
    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "failure" and ledger["input_tokens"] == 4800
    assert_no_run_directory(repo)


def test_no_reviewer_call_that_started_writes_no_cost_fields():
    raised = {"report_text": None, "payload": None, "stderr_tail": "",
              "failure": "raised OSError: no such binary"}
    result = rounds.Round1(round={}, raw={"correctness": [raised, raised]}, wall_clock_s=0.1,
                           sum_duration_s=0.0, cost_usd=0,
                           usage=dict.fromkeys(gate_job.TOKEN_FIELDS),
                           unavailable=("correctness",), checkout_changed="")

    assert gate_job.ledger_fields(result, "claude-opus-5") == {}


def test_a_started_call_with_no_payload_is_unrecorded_not_free():
    timed_out = {"report_text": None, "payload": None, "stderr_tail": "",
                 "failure": "timed out"}
    result = rounds.Round1(round={}, raw={"correctness": [timed_out]}, wall_clock_s=1,
                           sum_duration_s=1, cost_usd=None,
                           usage=dict.fromkeys(gate_job.TOKEN_FIELDS),
                           unavailable=("correctness",), checkout_changed="")

    assert gate_job.ledger_fields(result, "claude-opus-5") == {
        "input_tokens": "unrecorded", "output_tokens": "unrecorded", "model": "claude-opus-5"}


@needs_ast_grep
def test_round_0_reads_the_suites_junit_from_a_scratch_directory_with_a_space(
        repo, capsys, reviewers, sandbox, tmp_path, monkeypatch):
    """Each step's scratch directory (and so the JUnit file in it) is made
    under the temporary directory; one whose path holds a space must still
    reach pytest as one --junitxml argument, so the run checks see the
    changed test."""
    spaced = tmp_path / "temp dir"
    spaced.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spaced))

    code, line, err = gate(repo, capsys)

    assert code == runner.EXIT_SUCCESS, err
    # No finding: the JUnit XML was read and the changed test_api is in it.
    assert line["round0"] == {"passed": True, "failed_steps": [], "findings": 0}
    (suite,) = [s for s in record_of(repo)["rounds"][0]["preflight"]["steps"]
                if s["name"] == "suite"]
    assert suite["exit"] == 0


def test_the_suite_steps_junit_and_rootdir_survive_a_space_in_the_path(tmp_path):
    checkout = tmp_path / "a checkout"
    checkout.mkdir()
    show = (sys.executable, "-c", "import os, shlex; "
            "print(shlex.split(os.environ['PYTEST_ADDOPTS']))")
    step = rounds.Step("suite", show, 30, suite=True)

    # The hosted path launches argv as it is; the environment is the same.
    done = gate_job.step_runner(tmp_path, hosted=True)(step, checkout)

    assert done.exit == 0
    words = ast.literal_eval(done.output.decode().strip())
    assert words[1] == f"--rootdir={checkout}"
    assert words[0].startswith("--junitxml=") and words[0].endswith("junit.xml")
