"""cm-8ap.29's per-call spend cap (Rob, 2026-12-01): every model call is
started with `claude --max-budget-usd`, the reply is bounded by
CLAUDE_CODE_MAX_OUTPUT_TOKENS, the cap sits a turn's headroom below what
remains (budget.turn_headroom), and a call its own cap or turn limit
stopped is told apart (FixStepRun.stop_reason).

No test calls a model. The stand-in `claude` here logs its argv and the
one environment variable under test, and prints a payload from
tests/claude_payloads.py: the documented shape, or the real CLI's keys
(claude_payloads.real_stop, from the one real gate run's payload) with
invented values.
"""

import json
import math
import sys

import pytest

from curamoir import budget
from curamoir.budget import (
    FRESH_TOKENS_PER_TURN,
    OUTPUT_CAP_TOKENS,
    REVIEW_CONTEXT_TOKENS,
    PriceTable,
    UnknownModel,
    turn_headroom,
)
from curamoir.config import DEFAULTS
from curamoir.fix_step import (
    MAX_BUDGET,
    MAX_TURNS,
    OUTPUT_TOKENS_VARIABLE,
    FixStepRun,
    ReviewStepRun,
    budget_flag_value,
    fix_step_argv,
    run_fix_step,
    run_review_step,
)
from curamoir.sweep_job import budget_refusal, call_cap, spent_on
from curamoir.tier1 import FAILED, NO_CANDIDATES, SCANNED, Tier1Scan
from tests import claude_payloads

SHIPPED = PriceTable(DEFAULTS["budget"]["prices"])


def value_after(argv, flag):
    return argv[argv.index(flag) + 1]


# --- the headroom ----------------------------------------------------------------------

@pytest.mark.parametrize("model, expected", [("claude-opus-5", 2.30),
                                             ("claude-sonnet-5", 0.92)])
def test_the_turn_headroom_at_the_shipped_prices(model, expected):
    """Rob's figures (2026-12-01): a 1M context at the cache-read rate, 100K
    fresh at the 1-hour cache-write rate, 32K out at the output rate. For
    claude-opus-5 (input 5, output 25): 0.50 + 1.00 + 0.80."""
    assert (REVIEW_CONTEXT_TOKENS, FRESH_TOKENS_PER_TURN, OUTPUT_CAP_TOKENS) == (
        1_000_000, 100_000, 32_000)
    assert turn_headroom(SHIPPED, model) == pytest.approx(expected)


def test_the_headroom_honours_explicit_cache_rates():
    """An entry's own `cache_read` and `cache_write_1h` replace the
    multipliers, as they do for the ledger (PriceTable.cost)."""
    prices = PriceTable({"m": {"input": 5.0, "output": 25.0, "cache_read": 1.0,
                               "cache_write_1h": 3.0, "cache_write": 99.0}})

    assert turn_headroom(prices, "m") == pytest.approx(1.0 + 0.3 + 0.8)


@pytest.mark.parametrize("prices", [{}, {"m": {"input": 5.0}}],
                         ids=["absent", "malformed"])
def test_an_unpriced_model_has_no_headroom(prices):
    with pytest.raises(UnknownModel):
        turn_headroom(PriceTable(prices), "m")


# --- the flag --------------------------------------------------------------------------

@pytest.mark.parametrize("cap, written", [(4.08, "4.0800"), (2, "2.0000"),
                                          (0.123456, "0.1235"), (1e-9, "0.0001"),
                                          (1e20, "100000000000000000000.0000")])
def test_the_argv_carries_the_cap_in_fixed_point(tmp_path, cap, written):
    argv = fix_step_argv("p", "m", tmp_path, max_budget_usd=cap)

    assert value_after(argv, "--max-budget-usd") == written
    assert "e" not in written.lower()
    # Before --output-format, as the other bounds are; the prompt stays first.
    assert argv.index("--max-budget-usd") == argv.index("--max-turns") + 2
    assert argv[1:3] == ["-p", "p"]


def test_the_cap_is_required(tmp_path):
    with pytest.raises(TypeError, match="max_budget_usd"):
        fix_step_argv("p", "m", tmp_path)


@pytest.mark.parametrize("cap", [0, 0.0, -0.01, -5, math.nan, math.inf, -math.inf, True,
                                 False, None, "1.0", 10**400],
                         ids=lambda value: repr(value)[:12])
def test_a_cap_that_is_not_a_finite_amount_above_0_is_refused(tmp_path, cap):
    with pytest.raises(ValueError, match="max_budget_usd"):
        fix_step_argv("p", "m", tmp_path, max_budget_usd=cap)
    with pytest.raises(ValueError, match="max_budget_usd"):
        budget_flag_value(cap)


def env_stand_in(tmp_path, payload=None, exit_code=0):
    """A stand-in `claude`: logs its argv and CLAUDE_CODE_MAX_OUTPUT_TOKENS
    (or None), prints `payload` (a documented success by default) and
    exits `exit_code`."""
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "bin" / "call.json"
    payload = claude_payloads.success("ok") if payload is None else payload
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], "
        f"'output_cap': os.environ.get({OUTPUT_TOKENS_VARIABLE!r})}}))\n"
        f"print(json.dumps({payload!r}))\n"
        f"sys.exit({exit_code})\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script), log


@pytest.mark.parametrize("inherited", [None, "128000", ""], ids=["unset", "higher", "empty"])
@pytest.mark.parametrize("step", ["fix", "review"])
def test_every_call_bounds_its_reply_and_carries_its_cap(sandboxed, tmp_path, monkeypatch,
                                                         step, inherited):
    """The headroom assumes a reply of at most OUTPUT_CAP_TOKENS, so the
    variable is set on the fix step's and a reviewer's call alike, over
    whatever the runner's own environment held."""
    if inherited is None:
        monkeypatch.delenv(OUTPUT_TOKENS_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(OUTPUT_TOKENS_VARIABLE, inherited)
    claude, log = env_stand_in(tmp_path)

    if step == "fix":
        run_fix_step(sandboxed, "p", model="m", claude=claude, max_budget_usd=3.21)
    else:
        run_review_step(sandboxed, "p", "m", claude=claude, max_budget_usd=3.21)

    call = json.loads(log.read_text(encoding="utf-8"))
    assert call["output_cap"] == str(OUTPUT_CAP_TOKENS) == "32000"
    assert value_after(call["argv"], "--max-budget-usd") == "3.2100"


@pytest.mark.parametrize("step", ["fix", "review"])
def test_a_refused_cap_starts_no_call(sandboxed, tmp_path, step):
    claude, log = env_stand_in(tmp_path)

    with pytest.raises(ValueError, match="max_budget_usd"):
        if step == "fix":
            run_fix_step(sandboxed, "p", model="m", claude=claude, max_budget_usd=0)
        else:
            run_review_step(sandboxed, "p", "m", claude=claude, max_budget_usd=0)
    assert not log.exists()


def test_run_fix_step_and_run_review_step_require_the_cap(sandboxed, tmp_path):
    claude, log = env_stand_in(tmp_path)

    with pytest.raises(TypeError, match="max_budget_usd"):
        run_fix_step(sandboxed, "p", model="m", claude=claude)
    with pytest.raises(TypeError, match="max_budget_usd"):
        run_review_step(sandboxed, "p", "m", claude=claude)
    assert not log.exists()


# --- the stop reason -------------------------------------------------------------------

def run_of(payload, exit_code=0):
    return FixStepRun(("claude",), exit_code, json.dumps(payload), "")


@pytest.mark.parametrize("payload, expected", [
    (claude_payloads.real_max_turns(), MAX_TURNS),
    (claude_payloads.real_max_budget(), MAX_BUDGET),
    (claude_payloads.error_max_turns(), MAX_TURNS),
    # Either key alone is enough.
    ({**claude_payloads.real_max_turns(), "subtype": "error_during_execution"}, MAX_TURNS),
    ({**claude_payloads.real_max_turns(), "terminal_reason": None}, MAX_TURNS),
    ({**claude_payloads.real_max_budget(), "terminal_reason": "other"}, MAX_BUDGET),
    # The probe's terminal_reason alone (2026-12-01).
    ({**claude_payloads.real_max_budget(), "subtype": "error_during_execution"}, MAX_BUDGET),
    # Only the probed spellings: a near spelling is no stop (R5 provenance,
    # cm-8ap.29's fix: a guessed spelling traces to no artefact).
    ({**claude_payloads.real_max_budget(), "subtype": "error_max_budget",
      "terminal_reason": None}, None),
    ({**claude_payloads.real_max_turns(), "subtype": "x", "terminal_reason": "max_budget"},
     None),
    # The budget is named over the turns when a payload says both.
    ({**claude_payloads.real_max_turns(), "terminal_reason": "budget_exhausted"}, MAX_BUDGET),
    (claude_payloads.success("ok"), None),
    (claude_payloads.is_error("boom"), None),
    ({**claude_payloads.real_max_turns(), "subtype": 7, "terminal_reason": ["max_turns"]},
     None),
    ({**claude_payloads.real_max_turns(), "subtype": "ERROR_MAX_TURNS",
      "terminal_reason": "completed"}, None),
    ({**claude_payloads.real_max_budget(), "subtype": "ERROR_MAX_BUDGET_USD",
      "terminal_reason": "BUDGET_EXHAUSTED"}, None),
], ids=["real-turns", "real-budget", "documented-turns", "turns-by-terminal-reason",
        "turns-by-subtype", "budget-by-subtype", "budget-by-terminal-reason",
        "near-budget-subtype", "near-budget-terminal", "budget-over-turns", "success",
        "is-error", "not-strings", "other-case", "other-case-budget"])
def test_the_stop_reason_is_read_from_the_payload(payload, expected):
    assert run_of(payload).stop_reason() == expected
    assert ReviewStepRun(run_of(payload), 1.0).stop_reason() == expected


@pytest.mark.parametrize("stdout", ["", "not json", "[1]"])
def test_no_payload_is_no_stop_reason(stdout):
    assert FixStepRun(("claude",), 0, stdout, "").stop_reason() is None


@pytest.mark.parametrize("payload, failure", [
    (claude_payloads.real_max_budget(), "budget cap reached"),
    (claude_payloads.real_max_turns(), "turn limit reached"),
    (claude_payloads.error_max_turns(), "turn limit reached"),
])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_review_stopped_by_its_own_limit_names_it(payload, failure, exit_code):
    """Whatever the exit code: the gate does not retry such a call, so its
    reason must say which limit stopped it (Rob, 2026-12-01)."""
    assert ReviewStepRun(run_of(payload, exit_code), 1.0).failure() == failure


def test_a_stopped_review_run_end_to_end_names_its_cap(sandboxed, tmp_path):
    # Exit 1, as the CLI exits on a budget stop (the probe, 2026-12-01).
    claude, _ = env_stand_in(tmp_path, claude_payloads.real_max_budget(cost=1.7), exit_code=1)

    run = run_review_step(sandboxed, "p", "m", claude=claude, max_budget_usd=1.0)

    assert run.failure() == "budget cap reached" and run.stop_reason() == MAX_BUDGET
    assert run.cost_usd() == 1.7


# --- the sweep's caps (sweep_job, "The call's cap") ------------------------------------

def test_a_calls_cap_is_the_ceiling_less_the_spend_less_the_headroom():
    assert call_cap(5, 0.0, 0.92) == 4.08
    assert call_cap(5, 0.02, 0.92) == 4.06


def test_a_remainder_that_is_float_noise_is_no_cap():
    """5 - 4.08 - 0.92 is not exactly 0 in floats; at the flag's four
    places it is, so the caller refuses it rather than start a call with
    a cap of $0.0000."""
    assert call_cap(5, 4.08, 0.92) == 0
    assert call_cap(5, 4.5, 0.92) < 0


def test_an_earlier_calls_spend_is_its_cost_or_its_whole_cap():
    base = {"base": "b" * 40, "candidates": ("a.py",)}

    assert spent_on(Tier1Scan(SCANNED, cost_usd=0.4, **base), 4.08) == 0.4
    assert spent_on(Tier1Scan(SCANNED, cost_usd=0.0, **base), 4.08) == 0.0
    assert spent_on(Tier1Scan(FAILED, cost_usd=None, **base), 4.08) == 4.08
    assert spent_on(Tier1Scan(FAILED, started=False, **base), 4.08) == 0.0
    assert spent_on(Tier1Scan(NO_CANDIDATES, base="b" * 40), 4.08) == 0.0


def test_the_refusal_says_which_call_and_why():
    message = budget_refusal("the fix step", "claude-sonnet-5", 5, 4.5, 0.92)

    assert message.startswith("the fix step was not started: ")
    assert "$5.00 per-run ceiling" in message and "budget.per_run_ceiling_usd" in message
    assert "leaves $0.50" in message and "($4.50," in message
    assert "$0.92 one turn of 'claude-sonnet-5'" in message


def test_a_refusal_after_spending_past_the_ceiling_leaves_nothing_never_a_negative():
    """A scan that reported more than the ceiling (an overshoot past its
    headroom) leaves $0.00, not a negative amount."""
    message = budget_refusal("the fix step", "claude-sonnet-5", 5, 5.5, 0.92)

    assert "leaves $0.00" in message and "($5.50," in message
    assert "$-" not in message and "-0." not in message


def test_the_shipped_ceilings():
    """Rob, 2026-12-01: the sweep's per-run ceiling is raised to $5, so a
    sweep on the cheap model has a cap above $0 for its calls."""
    assert DEFAULTS["budget"]["per_run_ceiling_usd"] == 5
    assert budget.turn_headroom(SHIPPED, DEFAULTS["models"]["cheap"]) < 5
