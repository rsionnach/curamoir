"""R5-R51's review sibling of the fix step (cm-8ap.29): run_review_step and
ReviewStepRun. No test calls a model: each `claude` is a stand-in script that
logs its argv and prints a payload shaped by tests/claude_payloads.py (the
documented `--output-format json` object; the values are invented).
"""

import json
import sys
from types import SimpleNamespace

import pytest

from curamoir.fix_step import (
    REVIEW_MAX_TURNS,
    REVIEW_TIMEOUT,
    REVIEW_TOOLS,
    FixStepRun,
    ReviewStepRun,
    run_review_step,
)
from curamoir.git_guard import GitGuardError, verify_git_state
from tests import claude_payloads


def stand_in(tmp_path, stdout=None, payload=None, exit_code=0, sleep=0):
    """A stand-in `claude`: logs its argv, prints `stdout` (or `payload` as
    JSON), exits `exit_code`. Returns (script, log)."""
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "bin" / "review.json"
    text = json.dumps(payload) if stdout is None else stdout
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        f"time.sleep({sleep})\n"
        f"open({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        f"sys.stdout.write({text!r})\n"
        f"sys.exit({exit_code})\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script), log


def review(sandboxed, claude, **options):
    return run_review_step(sandboxed, "review this", "some-model", claude=claude, **options,
                           max_budget_usd=1.0)


def value_after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_the_review_argv_is_read_only_and_bounded(sandboxed, tmp_path):
    claude, log = stand_in(tmp_path, payload=claude_payloads.success("ok"))

    run = review(sandboxed, claude)

    argv = json.loads(log.read_text(encoding="utf-8"))
    assert argv[:2] == ["-p", "review this"]
    assert value_after(argv, "--tools") == "Read,Grep,Glob" == ",".join(REVIEW_TOOLS)
    assert value_after(argv, "--model") == "some-model"
    assert value_after(argv, "--max-turns") == str(REVIEW_MAX_TURNS) == "80"
    assert value_after(argv, "--output-format") == "json"
    rules = value_after(argv, "--allowedTools") if "--allowedTools" in argv else ""
    assert "Edit" not in rules and "Bash" not in rules
    assert REVIEW_TIMEOUT == 1200
    assert run.run.argv[0] == claude


def test_max_turns_and_timeout_are_passed_through(sandboxed, tmp_path):
    claude, log = stand_in(tmp_path, payload=claude_payloads.success("ok"))

    review(sandboxed, claude, max_turns=7)

    assert value_after(json.loads(log.read_text(encoding="utf-8")), "--max-turns") == "7"


def test_payload_fields_are_read_from_a_documented_success(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.success("the report", cost=0.05))

    run = review(sandboxed, claude)

    assert run.failure() is None
    assert run.report_text() == "the report"
    assert run.cost_usd() == 0.05
    assert run.usage() == claude_payloads.USAGE
    assert run.duration_s() == 2.31
    assert run.payload()["num_turns"] == 3


def test_unusable_numbers_are_not_reported(sandboxed, tmp_path):
    payload = claude_payloads.success("r", cost=-1, usage={
        "input_tokens": 5, "output_tokens": True, "cache_read_input_tokens": -2})
    payload["duration_ms"] = "slow"
    claude, _ = stand_in(tmp_path, payload=payload)

    run = review(sandboxed, claude)

    assert run.cost_usd() is None and run.duration_s() is None
    assert run.usage() == {"input_tokens": 5}


def test_wall_clock_is_measured(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.success("ok"), sleep=1)

    run = review(sandboxed, claude)

    assert 1 <= run.wall_clock_s < 30


def test_the_review_leaves_the_clone_as_it_was(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.success("ok"))

    run = review(sandboxed, claude)

    assert run.run.git_state is not None
    verify_git_state(run.run.git_state)


def test_failure_not_started(sandboxed, tmp_path):
    run = review(sandboxed, str(tmp_path / "no-such-claude"))

    assert run.failure() == "not started"
    assert run.report_text() is None and run.cost_usd() is None and run.usage() == {}


def test_failure_timeout(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.success("ok"), sleep=30)

    run = review(sandboxed, claude, timeout=1)

    assert run.run.timed_out
    assert run.failure().startswith("timed out after ")


def test_failure_non_zero_exit(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.success("ok"), exit_code=3)

    assert review(sandboxed, claude).failure() == "exit 3"


@pytest.mark.parametrize("stdout", ["not json", "[1, 2]", ""])
def test_failure_no_json_payload(sandboxed, tmp_path, stdout):
    claude, _ = stand_in(tmp_path, stdout=stdout)

    assert review(sandboxed, claude).failure() == "no JSON payload"


def test_failure_is_error_payload(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.is_error("boom"))

    assert review(sandboxed, claude).failure() == "is_error: success"


def test_failure_max_turns_is_an_error_not_a_missing_result(sandboxed, tmp_path):
    claude, _ = stand_in(tmp_path, payload=claude_payloads.error_max_turns())

    # Named as the limit it is (cm-8ap.29): the gate does not retry it.
    assert review(sandboxed, claude).failure() == "turn limit reached"


@pytest.mark.parametrize("result", [None, 5], ids=["absent", "not-a-string"])
def test_failure_no_result_text(sandboxed, tmp_path, result):
    payload = claude_payloads.success("x")
    del payload["result"]
    if result is not None:
        payload["result"] = result
    claude, _ = stand_in(tmp_path, payload=payload)

    run = review(sandboxed, claude)

    assert run.failure() == "no result text" and run.report_text() is None


def test_a_non_sandbox_is_refused_and_nothing_runs(sandboxed, tmp_path):
    claude, log = stand_in(tmp_path, payload=claude_payloads.success("ok"))

    with pytest.raises(GitGuardError, match="sandbox"):
        run_review_step(sandboxed.source, "p", "m", claude=claude, max_budget_usd=1.0)
    assert not log.exists()


def test_model_is_required():
    with pytest.raises(TypeError):
        run_review_step(SimpleNamespace(), "p", max_budget_usd=1.0)


def test_the_accessors_need_no_process():
    run = ReviewStepRun(FixStepRun((), 0, json.dumps(claude_payloads.success("r")), ""), 2.0)

    assert run.failure() is None and run.wall_clock_s == 2.0
