"""The `claude -p --output-format json` result objects the stand-in `claude`
scripts print, in one place, so the tests' payloads are shaped by the CLI's
contract and not by what the parser happens to read.

**Provenance.** The shape is from the Claude Code CLI docs, not captured
from a run: https://code.claude.com/docs/en/headless ("Output formats",
the json result object), the page src/curamoir/fix_step.py already cites for
`total_cost_usd`. The repository holds no copy of that page and no recorded
output, so the field set below (type, subtype, is_error, duration_ms,
duration_api_ms, num_turns, result, session_id, total_cost_usd, usage) is the
documented one, and the values are invented. A run that hits `--max-turns`
ends with `subtype: "error_max_turns"`, `is_error: true`, and no `result`.
No test here calls a model.
"""

#: An example `usage` object, in the Messages API's token-count fields.
USAGE = {"input_tokens": 1200, "output_tokens": 340,
         "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}

_COMMON = {"type": "result", "duration_ms": 2310, "duration_api_ms": 2050,
           "session_id": "00000000-0000-4000-8000-000000000000"}


def success(result, cost=0.02, usage=None, num_turns=3):
    """A run that finished: `subtype: "success"`, `is_error: false`."""
    return {**_COMMON, "subtype": "success", "is_error": False, "num_turns": num_turns,
            "result": result, "total_cost_usd": cost,
            "usage": dict(USAGE if usage is None else usage)}


def is_error(result, cost=0.02):
    """A run the CLI reports as an error although it exited 0 and gave a
    `result` (its text is the error)."""
    return {**success(result, cost), "is_error": True}


def error_max_turns(cost=0.02, num_turns=30):
    """A run stopped at `--max-turns`: no `result` at all."""
    return {**_COMMON, "subtype": "error_max_turns", "is_error": True,
            "num_turns": num_turns, "total_cost_usd": cost, "usage": dict(USAGE)}


#: The keys the real CLI's payload carries beyond the documented set
#: (CLI 2.1.333, the one real gate run of 2026-12-01, cm-8ap.29): taken from
#: `.claude/r5-reports/cm-8ap.29-real-run/round-2/correctness-1.payload.json`,
#: a real `error_max_turns` payload kept beside that run's record (local,
#: not committed). The keys and the kinds of their values are that
#: payload's; every value here is invented.
_REAL_EXTRAS = {
    "credential_expires_at": "2026-01-01T00:00:00.000Z",
    "fast_mode_disabled_reason": "sdk_opt_in_required", "fast_mode_state": "off",
    "permission_denials": [], "queued_turn_count": 0, "result_index": 0, "safety_stops": 0,
    "subagent_stats": {"completed": 0, "failed": 0, "spawned": 0},
    "uuid": "00000000-0000-4000-8000-000000000001",
}


def real_stop(subtype, terminal_reason, error, cost=1.5, num_turns=41, model="claude-opus-5",
              stop_reason="tool_use"):
    """A stop at one of the call's own limits as the real CLI reports it:
    the documented fields, no `result`, and the real payload's extra keys
    (_REAL_EXTRAS), with `stop_reason`, `terminal_reason`, `errors` and a
    `modelUsage` entry for `model` (contextWindow and maxOutputTokens as
    the 2026-12-01 probes measured them under `claude -p`)."""
    return {**_COMMON, **_REAL_EXTRAS, "subtype": subtype, "is_error": True,
            "num_turns": num_turns, "total_cost_usd": cost, "usage": dict(USAGE),
            "stop_reason": stop_reason, "terminal_reason": terminal_reason, "errors": [error],
            "modelUsage": {model: {"inputTokens": 80, "outputTokens": 900, "costUSD": cost,
                                   "contextWindow": 1_000_000, "maxOutputTokens": 64_000}}}


def real_max_turns(**options):
    """`--max-turns` reached, keyed as the real payload is: subtype
    `error_max_turns`, terminal_reason `max_turns`."""
    return real_stop("error_max_turns", "max_turns", "Reached maximum number of turns (40)",
                     **options)


def real_max_budget(cost=0.17, num_turns=1, **options):
    """`--max-budget-usd` reached, as a probe of it gave (cm-8ap.29's notes,
    2026-12-01: claude-sonnet-5, a $0.01 cap): subtype
    `error_max_budget_usd`, terminal_reason `budget_exhausted`, is_error
    true, stop_reason `end_turn`, one turn, `errors` naming the cap, no
    `result`, and a cost far over the cap (the first turn always runs).
    The CLI exited 1. On the real payload's other keys; values invented.
    The probe's payload is kept, git-ignored and private, at
    .claude/r5-reports/cm-8ap.29-probes/out-budget.json."""
    return real_stop("error_max_budget_usd", "budget_exhausted",
                     "Reached maximum budget ($0.01)", cost=cost, num_turns=num_turns,
                     stop_reason="end_turn", **options)
