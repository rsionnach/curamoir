"""Round 1 on a replay-corpus entry, and the R5-R58 tripwire (cm-8ap.12;
spec v1.21 E5-R26, R5-R58).

**Round 1 on an entry.** The entry's repository comes from its bundle
(gate/bundles.py: imported, then the entry's synthetic base and head
verified against the recorded trees), and the reviewers work in a git_guard
sandbox cloned from it at the synthetic head, the same kind of clone the
gate reviews in. The review files are the gate's: the diff, from git,
synthetic base..head with function context (rounds.write_review_diff), and
the entry's ``brief.md`` when it has one (rounds.write_review_brief). The
dispatches are built by the gate's own function (gate_job.review_dispatches),
with the entry's name where the gate names the bead, and the round is
rounds.run_round1, so a lens, prompt, retry or merge change reaches the
replay unchanged. Nothing here calls a model itself; ``run_review`` is the
seam the tests stub, as for run_round1.

The budget pre-check sits between the two halves, because the caps depend
on how many bytes the reviewers are given: ``prepare_entry`` writes the
files and returns that size, the caller runs gate_job.plan_round1, and
``run_entry`` runs the round under the caps it gave.

**The tripwire** (R5-R58 v1.21). Over the five entries
(corpus.tripwire_entries) it fails on three things only: a lens with no
usable report (UNAVAILABLE after its retry, for any reason); any
``prose_unfiled`` on any lens, clarity included; and a silent blocking lens
(findings.BLOCKING_LENSES: correctness, edge cases, provenance), one with
no CRITICAL or IMPORTANT finding across all five entries where the recorded
first reviews of that lens had one. Clarity, advisory since 2026-11-12, is
held to the first two only (Rob's D4). A lens UNAVAILABLE on every entry is
reported by the first check and not again as silent. An entry whose round 1
did not run at all fails it too: the tripwire is a verdict on five rounds.

**Recall is telemetry** and never fails it. A cheap-tier call that has seen
neither run (``judge``) pairs the recorded first-review blocking findings
with the round's findings by claim equivalence; it is given the claims,
lenses, severities, paths and line ranges only, never a reviewer's evidence,
fix or report prose, and is capped at JUDGE_CAP_USD (an agent-set default,
Rob's D6). ``recall`` then counts what was recalled, ``location_mismatch``
(an equivalent claim at another path or range, or against a recorded
finding with none) and ``severity_shift`` (an equivalent claim filed MINOR),
and the blocking findings the recorded gate never raised. A judge call that
fails, or a reply that is not the contract's JSON, leaves recall unknown
with the reason.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from curamoir import fix_step
from curamoir.gate import findings, rounds
from curamoir.gate.corpus import Entry, first_review_blocking

#: The round number run_round1 gives an entry's round: the replay has no
#: round 0 and no record.
REPLAY_ROUND = 1

#: The judge's hard cap per call (Rob's D6: an agent-set default).
JUDGE_CAP_USD = 0.50
#: The judge answers from its prompt alone; a few turns are plenty.
JUDGE_MAX_TURNS = 3
JUDGE_PREFIX = "R5-EQUIVALENCE:"
LOCATION_KEYS = ("path", "start_line", "end_line")


@dataclass(frozen=True)
class EntryRun:
    """One entry's round 1 in a replay: its Round1, or the refusal that
    kept it from running, and its spend (rounds.round1_spend)."""

    entry: str
    round1: rounds.Round1 | None
    refusal: str | None
    spend: dict | None


@dataclass(frozen=True)
class Tripwire:
    passed: bool
    failures: tuple
    telemetry: dict


@dataclass(frozen=True)
class Judged:
    """A judge call: its pairs ([recorded index, raised index], ...), or
    None with the reason; ``call`` is its ReviewStepRun (for the spend),
    None when it raised before a run came back."""

    pairs: list | None
    reason: str | None
    call: object


def entry_dispatches(entry: Entry, loaded: dict, config: dict) -> list:
    """Round 1's dispatches for ``entry``: the gate's (gate_job.review_dispatches)."""
    from curamoir import gate_job  # gate_job imports the gate package; late to avoid a cycle
    return gate_job.review_dispatches(loaded, config, bead=entry.name,
                                      base=entry.meta["synthetic_base"],
                                      head=entry.meta["synthetic_head"],
                                      brief=entry.brief is not None)


def prepare_entry(entry: Entry, sandbox_path: Path, *, base: str, head: str) -> int:
    """Write the review files into the sandbox before any reviewer starts;
    returns the bytes the reviewers are given (diff, plus brief when there
    is one). rounds.ReviewFileError or GitGuardError on failure."""
    _, given = rounds.write_review_diff(sandbox_path, base, head)
    if entry.brief is not None:
        given += rounds.write_review_brief(sandbox_path, entry.brief)[1]
    return given


def run_entry(sandbox, dispatches, *, head: str, caps: dict, runner, timeout, max_turns,
              run_review: Callable = fix_step.run_review_step, claude=None, kept=None,
              kept_calls=None) -> rounds.Round1:
    """Round 1 on the prepared sandbox, every lens at once under ``caps``."""
    return rounds.run_round1(sandbox, dispatches, head=head, n=REPLAY_ROUND,
                             run_review=run_review, runner=runner, timeout=timeout,
                             max_turns=max_turns, caps=caps, claude=claude, kept=kept,
                             kept_calls=kept_calls)


def _counts(entry: dict) -> dict:
    counts = dict.fromkeys(findings.SEVERITIES, 0)
    for found in entry.get("findings") or ():
        if found.get("severity") in counts:
            counts[found["severity"]] += 1
    return counts


def check_tripwire(runs: list, entries: list) -> Tripwire:
    """R5-R58's verdict over the entries' round-1 runs (module docstring,
    "The tripwire"); failures are one sentence each, in entry then lens
    order, then the silent lenses."""
    failures: list = []
    telemetry: dict = {"entries": {}, "recorded_first_review": {}}
    unavailable: dict = {}
    raised: dict = {}
    for run in runs:
        if run.round1 is None:
            failures.append(f"{run.entry}: round 1 did not run ({run.refusal})")
            continue
        per_lens = telemetry["entries"].setdefault(run.entry, {})
        for lens, entry in run.round1.round["lenses"].items():
            counts = _counts(entry)
            per_lens[lens] = {"status": entry["status"], **counts}
            if entry["status"] != "ok":
                unavailable.setdefault(lens, []).append(run.entry)
                why = run.round1.reasons.get(lens) or "no reason given"
                failures.append(f"{run.entry}: {lens} gave no usable report ({why})")
                continue
            if entry.get("prose_unfiled"):
                failures.append(f"{run.entry}: {lens} filed {len(entry['prose_unfiled'])} "
                                "finding(s) as prose only")
            if counts["CRITICAL"] or counts["IMPORTANT"]:
                raised[lens] = True
    names = [e.name for e in entries]
    recorded: dict = {}
    for entry in entries:
        for lens, found in first_review_blocking(entry).items():
            recorded[lens] = recorded.get(lens, 0) + len(found)
    telemetry["recorded_first_review"] = recorded
    ran = [run.entry for run in runs if run.round1 is not None]
    for lens in findings.BLOCKING_LENSES:
        if not recorded.get(lens) or raised.get(lens):
            continue
        if ran and sorted(unavailable.get(lens, [])) == sorted(ran):
            continue  # reported above, entry by entry
        failures.append(f"{lens} is silent: no CRITICAL or IMPORTANT across "
                        f"{', '.join(names)}, where the recorded first reviews had "
                        f"{recorded[lens]}")
    return Tripwire(passed=not failures, failures=tuple(failures), telemetry=telemetry)


def _brief(found: dict) -> dict:
    """What the judge is shown of a finding: never its evidence or fix."""
    return {k: found.get(k) for k in ("lens", "severity", "path", "start_line", "end_line",
                                      "claim")}


def judge_prompt(recorded: list, raised: list) -> str:
    """The judge's prompt: the two lists of claims, located, and the reply
    contract. No reviewer prose reaches it (module docstring)."""
    def listing(items):
        return "\n".join(f"{i}: {json.dumps(_brief(f), ensure_ascii=False)}"
                         for i, f in enumerate(items)) or "(none)"
    return "\n\n".join([
        "You compare two lists of code-review findings about the same change. Pair a "
        "RECORDED finding with a RAISED one only when both make the same claim about the "
        "code: the same defect, whatever the wording. Location and severity do not decide "
        "equivalence. Each finding is in at most one pair. Do not use any tool.",
        "RECORDED:\n" + listing(recorded),
        "RAISED:\n" + listing(raised),
        f"End your reply with one line, and nothing after it:\n{JUDGE_PREFIX} "
        '{"pairs": [[recorded_index, raised_index], ...]}',
    ])


def _pairs(text, n_recorded: int, n_raised: int):
    """The reply's pairs, or a reason they cannot be used."""
    if not isinstance(text, str):
        return None, "the judge gave no reply text"
    # Blank around the line is forgiven, as findings._last_line forgives it
    # for a reviewer's line, and so is a closing code fence after it.
    lines = [line.strip(findings._BLANK) for line in findings.output_lines(text)]
    lines = [line for line in lines if line]
    while lines and set(lines[-1]) == {"`"}:
        lines.pop()
    if not lines or not lines[-1].startswith(JUDGE_PREFIX):
        return None, f"the judge's reply does not end in a {JUDGE_PREFIX} line"
    try:
        data = json.loads(lines[-1][len(JUDGE_PREFIX):])
    except ValueError as err:
        return None, f"the judge's {JUDGE_PREFIX} line is not JSON: {err}"
    pairs = data.get("pairs") if isinstance(data, dict) else None
    if not isinstance(pairs, list):
        return None, f"the judge's {JUDGE_PREFIX} line has no pairs list"
    seen_r, seen_x = set(), set()
    for pair in pairs:
        ok = (isinstance(pair, list) and len(pair) == 2
              and all(isinstance(i, int) and not isinstance(i, bool) for i in pair)
              and 0 <= pair[0] < n_recorded and 0 <= pair[1] < n_raised
              and pair[0] not in seen_r and pair[1] not in seen_x)
        if not ok:
            return None, f"the judge's pair {pair!r} is out of range, malformed or repeated"
        seen_r.add(pair[0])
        seen_x.add(pair[1])
    return [list(p) for p in pairs], None


def judge(recorded: list, raised: list, sandbox, model: str, *, runner,
          run_review: Callable = fix_step.run_review_step, timeout=None) -> Judged:
    """One capped cheap-tier claim-equivalence call (module docstring,
    "Recall is telemetry")."""
    options = {"max_budget_usd": JUDGE_CAP_USD, "max_turns": JUDGE_MAX_TURNS,
               "runner": runner}
    if timeout is not None:
        options["timeout"] = timeout
    try:
        call = run_review(sandbox, judge_prompt(recorded, raised), model, **options)
    except Exception as err:  # telemetry: a failed judge leaves recall unknown
        return Judged(pairs=None, reason=f"the judge call failed: {type(err).__name__}: {err}",
                      call=None)
    pairs, reason = _pairs(call.report_text(), len(recorded), len(raised))
    return Judged(pairs=pairs, reason=reason, call=call)


def _location(found: dict) -> tuple:
    return tuple(found.get(k) for k in LOCATION_KEYS)


def recall(recorded: list, raised: list, pairs: list) -> dict:
    """Recall of the recorded first-review blocking findings, given the
    judge's pairs (module docstring, "Recall is telemetry")."""
    mismatch, shift = [], []
    for r, x in pairs:
        where = _location(recorded[r])
        if None in where or where != _location(raised[x]):
            mismatch.append({"recorded": r, "raised": x})
        if raised[x].get("severity") == "MINOR":
            shift.append({"recorded": r, "raised": x})
    paired = {x for _, x in pairs}
    new_blocking = sum(1 for i, f in enumerate(raised)
                       if i not in paired and f.get("severity") in findings.BLOCKING)
    return {"recorded": len(recorded), "recalled": len(pairs),
            "location_mismatch": mismatch, "severity_shift": shift,
            "new_blocking": new_blocking}
