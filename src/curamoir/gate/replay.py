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
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from curamoir import fix_step
from curamoir.gate import rounds
from curamoir.gate.corpus import Entry

#: The round number run_round1 gives an entry's round: the replay has no
#: round 0 and no record.
REPLAY_ROUND = 1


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
