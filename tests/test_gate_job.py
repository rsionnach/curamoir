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
import textwrap
import threading
import time
from types import SimpleNamespace

import pytest

from curamoir import fix_step, gate_job, green_gate, os_sandbox, runner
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


def gate_config(*, steps=None, suite=PYTEST, accepted=()):
    steps = {"check": f"{sys.executable} -c pass"} if steps is None else steps
    lines = ["", "gate:", "  round0:", "    steps:"]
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


def configure(root, *, steps=None, suite=PYTEST, per_run=None, accepted=()):
    """Write the gate block (and, with `per_run`, a planted per-run ceiling)
    into the scaffolded config."""
    path = root / ".curamoir" / "curamoir.yaml"
    text = path.read_text(encoding="utf-8").split("\ngate:\n")[0]
    text += gate_config(steps=steps, suite=suite, accepted=accepted)
    if per_run is not None:
        assert "per_run_ceiling_usd: 2\n" in text
        text = text.replace("per_run_ceiling_usd: 2\n", f"per_run_ceiling_usd: {per_run}\n")
    path.write_text(text, encoding="utf-8")


def finding(lens):
    return {"lens": lens, "severity": "IMPORTANT", "path": "src/pkg/core.py", "start_line": 1,
            "end_line": 2, "claim": "the limit is never read", "evidence": "walked it",
            "verification_level": "walked"}


def payloads(no_usage=(), no_cache=()):
    found = {}
    for lens in ("correctness", "edge_cases", "provenance", "clarity"):
        items = [finding(lens)] if lens == "correctness" else []
        payload = claude_payloads.success(f"Read it.\n\nR5-FINDINGS: {json.dumps(items)}\n")
        if lens in no_usage:
            del payload["usage"]
        if lens in no_cache:
            del payload["usage"]["cache_creation_input_tokens"]
            del payload["usage"]["cache_read_input_tokens"]
        found[lens] = payload
    return found


@pytest.fixture
def reviewers(tmp_path, monkeypatch):
    """Point gate_job.CLAUDE at a stand-in answering by the lens its prompt
    names: `.marker` is the file each call appends a JSON line to, and
    `.install(results)` replaces the answers."""
    marker = tmp_path / "calls.jsonl"

    def install(results):
        script = tmp_path / "bin" / "reviewer"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"results = {results!r}\n"
            "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
            "lens = prompt.split('lens ')[1].split('.')[0]\n"
            f"with open({str(marker)!r}, 'a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps({'lens': lens, 'brief': 'Bead brief:' in prompt,\n"
            "        'diff': os.path.isfile('.curamoir-review/change.diff'),\n"
            "        'model': sys.argv[sys.argv.index('--model') + 1]}) + '\\n')\n"
            "print(json.dumps(results[lens]))\n", encoding="utf-8")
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
        "status": "ok", "model": "claude-opus-5",
        "findings": {"CRITICAL": 0, "IMPORTANT": 1, "MINOR": 0}}
    assert round1["lenses"]["clarity"]["model"] == "claude-sonnet-5"
    assert round1["tokens"] == {"input_tokens": 4800, "output_tokens": 1360,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0}
    assert round1["cost_usd"] == pytest.approx(0.08) and round1["estimate_usd"] > 0
    assert "ran 'gate': success" in err

    saved = record_of(repo)
    assert (saved["branch"], saved["base"], saved["head"]) == ("feature", base, head)
    assert [(r["n"], r["kind"]) for r in saved["rounds"]] == [(1, "preflight"), (2, "review")]
    assert [s["name"] for s in saved["rounds"][0]["preflight"]["steps"]] == ["check", "suite"]
    assert "verdict" not in saved

    raw = repo / ".curamoir" / "state" / "r5" / BEAD / "round-2"
    assert sorted(p.name for p in raw.iterdir()) == sorted(
        f"{lens}-1.{kind}" for lens in ("correctness", "edge_cases", "provenance", "clarity")
        for kind in ("report.md", "payload.json"))
    assert "R5-FINDINGS" in (raw / "correctness-1.report.md").read_text(encoding="utf-8")

    made = calls(reviewers)
    assert sorted(c["lens"] for c in made) == ["clarity", "correctness", "edge_cases",
                                               "provenance"]
    assert all(c["brief"] and c["diff"] for c in made)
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
def test_a_reviewer_whose_usage_omits_the_cache_counts_is_recorded_as_the_sweep_records_it(
        repo, capsys, reviewers, sandbox):
    reviewers.install(payloads(no_cache=("clarity", "provenance")))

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
    assert "over the $0.01 remaining" in line["reason"]
    saved = record_of(repo)
    assert saved["verdict"]["state"] == "BUDGET"
    assert saved["verdict"]["head_sha"] == _git(repo, "rev-parse", "HEAD")
    assert saved["verdict"]["tree_sha"] == _git(repo, "rev-parse", "HEAD^{tree}")
    assert [r["kind"] for r in saved["rounds"]] == ["preflight"]
    assert calls(reviewers) == []
    (ledger,) = gate_lines(repo)
    assert (ledger["outcome"], ledger["reason"]) == ("refused", "budget")
    assert not {"input_tokens", "output_tokens", "model", "cost_usd"} & ledger.keys()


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
    assert line["state"] == "REFUSED" and f".curamoir/state/r5/{BEAD}/record.json" in line["reason"]
    assert path.read_text(encoding="utf-8") == '{"rounds": []}\n'
    assert sandbox.wrapped == [] and calls(reviewers) == []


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

@needs_ast_grep
def test_the_months_remainder_bounds_round_1_when_it_is_below_the_per_run_ceiling(
        repo, capsys, reviewers, sandbox):
    """With on_ceiling: warn the job guard lets the run through near the
    monthly ceiling, and the pre-check then uses what is left of the month
    ($0.10 of $15), not the per-run ceiling ($2)."""
    path = repo / ".curamoir" / "curamoir.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("on_ceiling: pause",
                                                             "on_ceiling: warn"),
                    encoding="utf-8")
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    # $14.90 on claude-sonnet-5 at $10 per million output tokens.
    repo_ledger(repo).record(kind="job", job="sweep", reason=None, message="earlier",
                             run_id="a1b2c3d4e5f6", outcome="success", started=now, ended=now,
                             at=now, model="claude-sonnet-5", input_tokens=0,
                             output_tokens=1_490_000)

    code, line, _ = gate(repo, capsys)

    assert code == runner.EXIT_REFUSED and line["state"] == "BUDGET"
    assert "over the $0.10 remaining" in line["reason"]
    assert calls(reviewers) == []
    assert_no_run_directory(repo)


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
        "correctness-1.payload.json", "correctness-1.report.md"]
    assert "R5-FINDINGS" in (raw / "correctness-1.report.md").read_text(encoding="utf-8")
    assert [c["lens"] for c in calls(reviewers)] == ["correctness"]
    # The calls that started spent money nobody measured: never $0.
    (ledger,) = gate_lines(repo)
    assert ledger["outcome"] == "failure"
    assert (ledger["input_tokens"], ledger["output_tokens"]) == ("unrecorded", "unrecorded")
    assert ledger["model"] == "claude-opus-5" and "cost_usd" not in ledger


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
