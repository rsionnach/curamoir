"""cm-8ap.29: `curamoir run gate`, the R5 gate's thin slice as a job (E5-R23).

    curamoir run gate --repo <root> --bead <id> --base <sha> --head <sha>
                      [--branch <name>] [--brief <path>]

runs round 0 (gate/rounds.run_round0) in a clone of HEAD, then the budget
pre-check and one round of the four round-1 reviewers at once
(gate/rounds.run_round1) in a second clone, and records both in the bead's
record (gate/record.py), as ``runner.JOBS["gate"]``. It is a slice run in
shadow beside the bridge: there is no fixer, no verify round and no verdict
that gates anything (Rob's D4, 2026-11-30).

**Output** (Rob's D4). Exactly one JSON object on stdout for every outcome,
refusals and failures included (``state_line``); the run's sentence on
stderr. An outcome decided before the body runs (an option error, no
``.curamoir/``, a guard's refusal) gets ``fallback_line`` from the runner. ``verdict`` is always null. ``state`` is REVIEWED (exit 0, round 0
passed and round 1 ran, UNAVAILABLE lenses included), PREFLIGHT_FAILED or
FAILED (exit 1), BUDGET or REFUSED (exit 3). The record's own BUDGET and
PREFLIGHT_FAILED verdicts are the record's ending states, not a CLEAN.

**Round 0 runs only in the OS sandbox locally** (R5-R44). Every step is
launched through ``green_gate.isolated_argv``, the sweep's own wrapping, after
the sandbox's self-test has passed on the clone; a missing sandbox refuses
the run before any step, and there is no unsandboxed path. On a hosted runner
the VM is the boundary, as for the sweep. The clone is in the run directory,
not under ``/tmp``, since on Linux the sandbox grants nothing there and a
suite that tests the sandbox itself fails from a clone there (cm-afyh). Each
step gets green_gate's allowlisted environment and a fresh HOME and TMPDIR in
a scratch directory in the system temporary directory, as the sweep's test
run and the mutation runner's selections do: one made in the run directory
gives a TMPDIR too long for a Unix socket's path and puts a test's files
under ``.git``, and this repository's own suite fails four tests there
(measured on cm-8ap.29).

**When the record starts.** After round 0 has a result to write, not before:
a refusal found while preparing (no sandbox, no suite command, a test path
round 0 refuses, a prompt over rounds.MAX_PROMPT_BYTES) then leaves no
record, which would otherwise block the next run, since this slice has no
flag to replace one.

**A record is never replaced.** Once started, a record stays, so an earlier
run's record is never lost by accident. A run that ends after round 0 leaves
one behind: a round 1 that is stopped (^C, Terminated), fails or crashes
leaves round 0 and no verdict, and a BUDGET refusal leaves a BUDGET verdict.
The next run for the bead is then refused before anything runs, and the
refusal names the record and the recovery: remove the bead's record
directory, ``.curamoir/state/r5/<bead>/``, to run the gate again from the
start. The record and its raw output (``round-2/``) live together in that
directory, so a run is also refused, with the same recovery, when there is
no record but the directory holds anything other than the record's lock
(a ``round-2/`` left from an earlier run): the new run's raw output would
otherwise be mixed with the old.

**The brief and the diff are files** in the review clone
(rounds.REVIEW_BRIEF_PATH, rounds.REVIEW_DIFF_PATH), written before any
reviewer starts and named in the prompt, not embedded in it: the prompt is
one argv word, which Linux caps at 128 KiB. The clone is HEAD's checkout, so
a HEAD whose tree has anything at or under rounds.REVIEW_DIR (a symlink
there would send the writes outside the clone) is refused in ``_prepare``,
read from git's objects, before anything runs and with no record. As a
second layer the writers make the directory fresh and each file with
O_EXCL and O_NOFOLLOW (rounds.ReviewFileError); a failure there ends the
run FAILED before any reviewer starts.

**The budget pre-check follows ``budget.on_ceiling``** as the job's budget
guard does (``_remaining``). With ``pause`` round 1 may spend the per-run
ceiling or what is left of the month, whichever is smaller, never below $0;
a month already at or over its ceiling is refused saying so. With ``warn``
the month's remainder is not applied, only the per-run ceiling, and a
notice says the monthly ceiling is passed. The per-run ceiling is the
gate's own, ``gate.per_run_ceiling_usd`` (Rob, 2026-12-01), which is also
the job guard's estimate for a gate run (job_guard.PER_RUN_ESTIMATE_KEYS);
``budget.per_run_ceiling_usd`` is the sweep's.

**The caps** (Rob, 2026-12-01, cm-8ap.29). Every reviewer call has a hard
cap, ``claude --max-budget-usd``, which the CLI checks after each turn, so a
call can overshoot it by one turn. From what round 1 may spend, one turn's
headroom per lens (budget.turn_headroom of its model) is reserved, and the
rest is split equally, rounded down to the cent: each lens's cap. The round is refused BUDGET, with a
BUDGET verdict and nothing dispatched, when a share is under that lens's
floor (rounds.round1_floors: for a deep lens, $0.02 per KB of the diff and
brief as the one real run measured, or its one-pass estimate if larger; for
clarity, its one-pass estimate), and the sentence says what the change
needs per deep lens (rounds.plan_caps). The spend bound wins over the
retry: a retry, for a crash or a report that cannot be used, gets only what
is left of its lens's share, so a call that reported no cost (a crash with
no JSON, a timeout) is not retried; a call stopped at its turn limit or its
cap is never retried (rounds.run_round1). Each UNAVAILABLE lens's reason is
on the state line's lens entry and in spend.json. Each call's cap, cost,
stop and overshoot are written beside the record as ``round-2/spend.json``
(rounds.round1_spend), for a stopped round too with what is known, as its
raw output is; and the state line's
``round1.spend`` carries the caps, the headroom and ``degraded``: true when
a call overshot its cap by more than its lens's headroom, which the run's
sentence then names.

**The ledger line** (Rob, 2026-11-30). It names ``models.deep``, its token
counts are summed over every reviewer call and ``cost_usd`` is the sum of the
payloads' ``total_cost_usd``. A count round 1 could not total is written as
``budget.UNRECORDED``, as the sweep writes one (sweep_job.line_cost_fields),
and an unknown cost is left out. Once the budget pre-check has passed and
before the first reviewer starts, the line is noted provisionally with both
counts UNRECORDED and the deep model, as the sweep notes a call before it
starts: a run stopped or failed during round 1 reads as unmeasured spend,
never as $0. Round 1's own fields replace that note when it returns. A run
refused for BUDGET, or ending at round 0, made no call and notes nothing.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

# Before budget, which cannot be imported first: it imports guards.context,
# and the guards package imports budget.Budget back.
import curamoir.guards  # noqa: F401
from curamoir import budget, fix_step, green_gate
from curamoir.config import ConfigError
from curamoir.gate import lenses, record, rounds, worktrees
from curamoir.git_guard import (
    GitGuardError,
    OutputCapExceeded,
    git,
    remove_tree,
    resolve_base,
    run_in_group,
)
from curamoir.guards.reasons import Reason
from curamoir.guards.result import Refusal
from curamoir.lint import _which_ast_grep
from curamoir.repo_config import strict_config

#: The tests' seam for the reviewers' binary: None leaves run_fix_step's own
#: default, so this module never names it (cm-c60).
CLAUDE = None

#: The suite step's name in the record (config refuses it as a step name).
SUITE = "suite"
#: Round 1's number in the record: round 0 is the first.
REVIEW_ROUND = 2
#: Round 1's spend file, beside its raw output in round-2/.
SPEND_NAME = "spend.json"
#: How much of each stream a round-0 step keeps (the record keeps the last
#: record.PREFLIGHT_TAIL_CHARS characters), and the output past which a step
#: is killed, as green_gate bounds a test run.
STEP_TAIL_BYTES = 1 << 20
STEP_OUTPUT_CAP = 256 << 20
SEVERITIES = ("CRITICAL", "IMPORTANT", "MINOR")
#: Every top-level field ledger_fields may write: what the provisional note
#: before round 1 is corrected over.
LEDGER_COST_FIELDS = frozenset({"input_tokens", "output_tokens", budget.CACHE_WRITE_FIELD,
                                budget.CACHE_READ_FIELD, "model", "cost_usd"})

TOKEN_FIELDS = ("input_tokens", "output_tokens", budget.CACHE_WRITE_FIELD,
                budget.CACHE_READ_FIELD)


class _Stop(Exception):
    """The run has reported its outcome; nothing more is done."""


def run_gate_job(repo, run, *, bead, base, head, branch=None, brief=None, emit, notice):
    """The job's body: `run` reports the outcome (a JobRun); `emit(text)`
    writes the state line on stdout, `notice(text)` one line on stderr."""
    state = {"job": "gate", "bead": bead, "base": base, "head": head, "state": None,
             "verdict": None, "record": None, "round0": None, "round1": None, "reason": None}
    try:
        with contextlib.suppress(_Stop):
            _gate(Path(repo), run, state, bead=bead, base=base, head=head, branch=branch,
                  brief=brief, notice=notice)
    except BaseException as crash:
        if state["state"] in (None, "REVIEWED"):
            state.update(state="FAILED", reason=f"{type(crash).__name__}: {crash}")
        emit(state_line(state))
        raise
    emit(state_line(state))


def state_line(state) -> str:
    return json.dumps(state, sort_keys=True)


def fallback_line(state, sentence) -> str:
    """The state line for an outcome decided before the body ran (an option
    error, no .curamoir/, a guard's refusal: runner.Job.fallback_line), so
    every run of the job prints exactly one: `state` and the runner's
    sentence as the reason, everything else null."""
    return state_line({"job": "gate", "bead": None, "base": None, "head": None,
                       "state": state, "verdict": None, "record": None, "round0": None,
                       "round1": None, "reason": sentence})


def _refuse(run, state, reason, sentence, kind="REFUSED"):
    state.update(state=kind, reason=sentence)
    run.refused(Refusal(reason, sentence))
    raise _Stop


def _fail(run, state, sentence, kind="FAILED", **fields):
    state.update(state=kind, reason=sentence)
    run.failed(sentence, **fields)
    raise _Stop


def _gate(repo, run, state, *, bead, base, head, branch, brief, notice):
    settings = _prepare(repo, run, state, bead=bead, base=base, head=head, brief=brief)
    base, head = state["base"], state["head"]
    try:
        with worktrees.RunWorktrees(repo, bead, base=base, head=head) as trees:
            _in_run_directory(repo, run, state, trees, settings, bead=bead, base=base,
                              head=head, branch=branch, notice=notice)
    except worktrees.CleanupError as error:
        # Raised on leaving only when nothing else was on its way out: the
        # round stands, the clean-up after it failed.
        _fail(run, state, f"{run.message or 'the gate ran'}; then {error}",
              **settings.get("ledger", {}))
    except worktrees.WorktreeError as error:
        if state["record"] is None:
            _refuse(run, state, Reason.SANDBOX, f"the gate's run directory could not be "
                                                f"made: {error}")
        _fail(run, state, f"the gate could not go on: {error}")


def _prepare(repo, run, state, *, bead, base, head, brief):
    """Everything checked before anything is made: any failure is a refusal
    with no record and nothing run."""
    try:
        path = record.record_path(repo, bead)
    except record.RecordError as error:
        _refuse(run, state, Reason.GUARD_ERROR, str(error))
    for name, value in (("base", base), ("head", head)):
        try:
            # Pinned to the commit now: the clones are made later, and a ref
            # could have moved by then.
            state[name] = resolve_base(repo, value)
        except GitGuardError as error:
            _refuse(run, state, Reason.SANDBOX, f"--{name} {value!r} does not name a commit "
                                                f"here ({error})")
    try:
        tracked = _tracked_review_paths(repo, state["head"])
    except GitGuardError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"HEAD's tree cannot be read to check "
                                                f"{rounds.REVIEW_DIR}/: {error}")
    if tracked:
        _refuse(run, state, Reason.GUARD_ERROR,
                f"HEAD tracks {', '.join(tracked)}, and the gate writes its review files at "
                f"{rounds.REVIEW_DIR}/ in its clone of HEAD; it will not overwrite a tracked "
                "path, so nothing was run")
    brief_text = None
    if brief is not None:
        try:
            brief_text = Path(brief).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            _refuse(run, state, Reason.GUARD_ERROR, f"the brief {brief} cannot be read: {error}")
    try:
        config = strict_config(repo)
    except ConfigError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"curamoir.yaml cannot be loaded: {error}")
    try:
        loaded = lenses.load_all()
    except lenses.LensError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"the lens files cannot be used: {error}")
    prices = budget.PriceTable(config["budget"]["prices"])
    unpriced = unpriced_model(config, prices)
    if unpriced is not None:
        _refuse(run, state, Reason.BUDGET, f"model {unpriced!r} is not in budget.prices, so "
                                           "round 1 cannot be priced before it runs")
    dispatches = review_dispatches(loaded, config, bead=bead, base=state["base"],
                                   head=state["head"], brief=bool(brief_text))
    oversized = rounds.oversized_prompt(dispatches)
    if oversized is not None:
        _refuse(run, state, Reason.GUARD_ERROR, oversized)
    recovery = (f"to run the gate for {bead} again from the start, remove its record "
                f"directory {_relative(repo, path.parent)}/")
    try:
        # Both reads inside one handler. Existence by stat, with only "no such
        # file" meaning absent: Path.exists() swallows a PermissionError on
        # Python 3.14 (and raises it on 3.12), so it cannot tell "absent" from
        # "cannot be searched" on every version this package supports.
        exists = _exists(path)
        leftovers = [] if exists else _leftovers(path.parent)
    except OSError as error:
        # A path that is a file, or a directory that cannot be searched or
        # listed: refused with a sentence like every other unusable input
        # here, never a crash.
        _refuse(run, state, Reason.GUARD_ERROR,
                f"the record directory {_relative(repo, path.parent)}/ cannot be read "
                f"({error}): {recovery}")
    if exists:
        _refuse(run, state, Reason.GUARD_ERROR, f"a gate record for {bead} already exists at "
                                                f"{_relative(repo, path)}; this slice does not "
                                                f"replace one: {recovery}")
    if leftovers:
        _refuse(run, state, Reason.GUARD_ERROR,
                f"{_relative(repo, path.parent)}/ holds {', '.join(leftovers)} from an earlier "
                f"run but no record, and a new run's raw output would be mixed with it: "
                f"{recovery}")
    return {"config": config, "prices": prices, "brief": brief_text, "path": path,
            "dispatches": dispatches}


def _review_models(config) -> tuple[dict, dict]:
    """Each lens's review tier and the model it maps to (gate.tiers, models)."""
    tiers = {name: config["gate"]["tiers"][name]["review"] for name in lenses.LENS_NAMES}
    return tiers, {name: config["models"][tier] for name, tier in tiers.items()}


def unpriced_model(config, prices):
    """The first model round 1 would use (or the ledger line names) that
    budget.prices does not price, or None."""
    _, models = _review_models(config)
    for model in sorted(set(models.values()) | {config["models"]["deep"]}):
        try:
            prices.cost(model, 0, 0)
        except budget.UnknownModel:
            return model
    return None


def review_dispatches(loaded, config, *, bead, base, head, brief: bool) -> list:
    """Round 1's dispatches: one per loaded lens, at its tier's model, with
    the prompt naming the review files (rounds.REVIEW_DIFF_PATH, and
    rounds.REVIEW_BRIEF_PATH when there is a brief). Shared with the corpus
    replay (gate/replay.py), so a change here reaches both."""
    tiers, models = _review_models(config)
    return [
        rounds.Dispatch(lens, models[name], tiers[name],
                        rounds.review_prompt(
                            lens, bead=bead, base=base, head=head,
                            diff_path=rounds.REVIEW_DIFF_PATH,
                            brief_path=rounds.REVIEW_BRIEF_PATH if brief else None))
        for name, lens in loaded.items()]


def plan_round1(run, config, prices, dispatches, given_bytes, notice):
    """Round 1's budget pre-check (module docstring, "The budget pre-check"
    and "The caps"): the estimate, then the caps plan_caps gives for what
    the run may spend. ``plan.refusal`` is the BUDGET sentence, or None.
    Shared with the corpus replay. Every model must be priced first
    (unpriced_model), so turn_headroom cannot raise here."""
    estimate = rounds.estimate_round1(dispatches, given_bytes, prices)
    remaining, exhausted = _remaining(run, config, prices, notice)
    headroom = {d.lens.name: budget.turn_headroom(prices, d.model) for d in dispatches}
    floors = rounds.round1_floors(dispatches, estimate, given_bytes)
    plan = rounds.plan_caps(floors, remaining, headroom, exhausted=exhausted,
                            needs=rounds.needs_per_deep_lens(floors, dispatches))
    return plan, estimate


def _tracked_review_paths(repo, head: str) -> list:
    """What HEAD's tree holds at or under rounds.REVIEW_DIR, read from git's
    objects and never the work tree: a symlink, a file or a directory there
    would be checked out into the review clone where the review files go
    (module docstring, "The brief and the diff are files"). GitGuardError
    when the tree cannot be read."""
    out = git(repo, "ls-tree", "-r", "-t", "--name-only", "-z", "--full-tree", head,
              "--", rounds.REVIEW_DIR)
    return [name.decode("utf-8", "backslashreplace") for name in out.split(b"\0") if name]


def _exists(path: Path) -> bool:
    """Whether ``path`` exists: False only for FileNotFoundError, so any
    other OSError (no search permission, a file where a directory should
    be) reaches the caller on every Python version."""
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _leftovers(directory: Path) -> list:
    """What the bead's record directory holds besides the record's lock
    (module docstring, "A record is never replaced"), sorted by name; [] when
    it does not exist. Any other OSError (a file in its place, no permission
    to list it) propagates for the caller to refuse."""
    try:
        return sorted(entry.name for entry in directory.iterdir()
                      if entry.name != record.LOCK_NAME)
    except FileNotFoundError:
        return []


def _in_run_directory(repo, run, state, trees, settings, *, bead, base, head, branch, notice):
    config = settings["config"]
    gate = config["gate"]
    hosted = run.runner.hosted
    try:
        checkout = trees.clone(head)
    except worktrees.WorktreeError as error:
        _refuse(run, state, Reason.SANDBOX, f"round 0's clone could not be made: {error}")
    if not hosted:
        try:
            green_gate.check_sandbox(str(checkout.path), green_gate.sandbox_environment(
                repo, root=str(checkout.path)))
        except green_gate.GateError as error:
            _refuse(run, state, Reason.SANDBOX, f"round 0 did not run: {error}")
    steps = _steps(run, state, gate, checkout)
    try:
        result = rounds.run_round0(
            checkout.path, base=base, head=head, steps=steps,
            run=step_runner(repo, hosted=hosted),
            test_paths=gate["test_paths"], test_excludes=gate["test_excludes"],
            ast_grep=_which_ast_grep(), n=1,
            accepted_skips=gate["round0"]["accepted_skips"])
    except rounds.Round0Error as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"round 0 did not run: {error}")
    state["round0"] = {"passed": result.passed, "failed_steps": list(result.failed_steps),
                       "findings": len(result.findings)}
    blocking = sum(1 for f in result.findings if f["severity"] in ("CRITICAL", "IMPORTANT"))
    try:
        record.start(repo, bead, repo_name=repo.resolve().name,
                     branch=branch or _current_branch(repo), base=base, head=head)
    except record.RecordError as error:
        _refuse(run, state, Reason.GUARD_ERROR, str(error))
    state["record"] = _relative(repo, settings["path"])
    try:
        rounds.write_round0(repo, bead, result)
    except record.RecordError as error:
        _fail(run, state, f"round 0 ran but could not be recorded: {error}")
    if not result.passed:
        why = (f"failed step(s) {', '.join(result.failed_steps)}" if result.failed_steps
               else f"{blocking} blocking finding(s)")
        _fail(run, state, f"round 0 failed ({why}); the gate ends PREFLIGHT_FAILED and no "
                          "reviewer was dispatched", kind="PREFLIGHT_FAILED")
    _round1(repo, run, state, trees, settings, bead=bead, base=base, head=head, notice=notice)


def _steps(run, state, gate, checkout) -> list:
    round0 = gate["round0"]
    timeout = round0["timeout_seconds"]
    steps = [rounds.Step(name, tuple(shlex.split(command)), timeout)
             for name, command in round0["steps"].items()]
    suite = round0["suite"].strip()
    if not suite:
        chosen = green_gate.resolve_test_command(checkout)
        if chosen.command is None:
            _refuse(run, state, Reason.TEST_GATE, f"round 0 has no suite to run: {chosen.why}")
        suite = chosen.command
    try:
        argv = tuple(shlex.split(suite))
    except ValueError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"the suite command {suite!r} does not split "
                                                f"into a command: {error}")
    steps.append(rounds.Step(SUITE, argv, timeout, suite=True))
    return steps


def step_runner(source, *, hosted):
    """Round 0's run function (gate/rounds.RunFunction): each step in the
    checkout, launched as green_gate launches a test run (module docstring,
    "Round 0 runs only in the OS sandbox locally"), in its own process group
    with the step's timeout. The suite step also writes JUnit XML, through
    PYTEST_ADDOPTS so the command is left as written, with ``--rootdir`` the
    checkout so its cases are named for the checkout's modules.

    ``output`` is the step's stdout then its stderr, each its last
    STEP_TAIL_BYTES: the record keeps far less (its tail) and counts what was
    kept in ``output_bytes``."""

    def run(step, checkout):
        checkout = Path(checkout)
        scratch = tempfile.mkdtemp(prefix="curamoir-gate-step-")
        try:
            return _run_step(step, checkout, Path(scratch), source, hosted)
        finally:
            remove_tree(scratch, what="a round-0 step's scratch directory")

    return run


def _run_step(step, checkout, scratch, source, hosted) -> rounds.StepRun:
    junit = scratch / "junit.xml"
    started = time.monotonic()
    try:
        env = green_gate.sandbox_environment(source, root=str(checkout),
                                             src=(checkout / "src").is_dir())
        env = green_gate.scratch_environment(checkout, env, str(scratch))
        if step.suite:
            # pytest shlex-splits PYTEST_ADDOPTS, so a path with a space in
            # it must be quoted to stay one argument.
            env["PYTEST_ADDOPTS"] = (f"--junitxml={shlex.quote(str(junit))} "
                                     f"--rootdir={shlex.quote(str(checkout))}")
        argv = green_gate.isolated_argv(list(step.argv), str(checkout), str(scratch), env,
                                        hosted=hosted)
    except (green_gate.GateError, OSError) as error:
        return rounds.StepRun(None, f"could not be launched: {error}".encode(), 0.0)
    try:
        done = run_in_group(argv, cwd=str(checkout), env=env, timeout=step.timeout,
                            tail_bytes=STEP_TAIL_BYTES, max_output_bytes=STEP_OUTPUT_CAP)
        code, output = done.returncode, (done.stdout or b"") + (done.stderr or b"")
    except OutputCapExceeded as capped:
        code = None
        output = ((capped.output or b"") + (capped.stderr or b"")
                  + f"\n[killed: its output passed {STEP_OUTPUT_CAP >> 20} MiB]".encode())
    except subprocess.TimeoutExpired as expired:
        code = None
        output = ((expired.output or b"") + (expired.stderr or b"")
                  + f"\n[killed after {step.timeout:g}s with its process group]".encode())
    except OSError as error:
        code, output = None, f"could not start: {error}".encode()
    duration = time.monotonic() - started
    xml = None
    if step.suite:
        try:
            xml = junit.read_bytes()
        except OSError:
            xml = None
    return rounds.StepRun(code, output, duration, xml)


def _round1(repo, run, state, trees, settings, *, bead, base, head, notice):
    config = settings["config"]
    try:
        review = trees.clone(head)
        # Before any reviewer starts, so the diff and brief files are in
        # the git-state baseline each review snapshots.
        _, given_bytes = rounds.write_review_diff(review.path, base, head)
        if settings["brief"]:
            given_bytes += rounds.write_review_brief(review.path, settings["brief"])[1]
    except rounds.ReviewFileError as error:
        # _prepare refused a HEAD that tracks the review directory, so this
        # is the second layer: nothing was written, and no reviewer starts.
        _fail(run, state, f"round 1's review files were not written: {error}; no reviewer "
                          "was dispatched")
    except (worktrees.WorktreeError, GitGuardError, OSError) as error:
        _fail(run, state, f"round 1's clone could not be made: {error}")
    # Built (and size-checked) in _prepare, naming the files written above.
    dispatches = settings["dispatches"]
    prices = settings["prices"]
    # Every model was priced in _prepare.
    plan, estimate = plan_round1(run, config, prices, dispatches, given_bytes, notice)
    over = plan.refusal
    if over is not None:
        try:
            record.set_verdict(repo, bead, "BUDGET", tree_sha=_tree(repo, head), head_sha=head,
                               at=_utc(run))
        except (record.RecordError, GitGuardError) as error:
            _fail(run, state, f"{over}; and the BUDGET verdict could not be recorded: {error}")
        _refuse(run, state, Reason.BUDGET, over, kind="BUDGET")
    review_options = config["gate"]["review"]
    # Provisional, as the sweep notes a call's cost before it starts
    # (sweep_job.note_cost, `pending`): from here a reviewer may spend, so
    # a run that ends now (stopped, crashed, failed) reads as spend nobody
    # measured, never as $0 (budget.month_to_date counts it unrecorded).
    # Replaced below by what the calls reported.
    run.note(input_tokens=budget.UNRECORDED, output_tokens=budget.UNRECORDED,
             model=config["models"]["deep"])
    kept, kept_calls = {}, {}
    try:
        result = rounds.run_round1(review, dispatches, head=head, n=REVIEW_ROUND,
                                   runner=run.runner, timeout=review_options["timeout_seconds"],
                                   max_turns=review_options["max_turns"],
                                   caps=plan.caps, claude=CLAUDE, kept=kept,
                                   kept_calls=kept_calls)
    except BaseException:
        # Stopped (Terminated, ^C): the round killed its running calls; the
        # attempts that finished were paid for, so their output is kept, and
        # so is what is known of their spend.
        _write_raw(settings["path"].parent, kept, notice)
        made = [call for d in dispatches for call in kept_calls.get(d.lens.name, ())]
        _write_spend(settings["path"].parent,
                     rounds.round1_spend(made, plan, estimate,
                                         cost_usd=rounds.stopped_cost(made), reasons={},
                                         stopped=True), notice)
        raise
    fields = ledger_fields(result, config["models"]["deep"])
    run.unnote(*(LEDGER_COST_FIELDS - fields.keys()))
    run.note(**fields)
    settings["ledger"] = fields
    spend = rounds.round1_spend(result.calls, plan, estimate, cost_usd=result.cost_usd,
                                reasons=result.reasons)
    state["round1"] = _round1_state(result, estimate, spend)
    # Before the round is appended, so a failed append keeps the reviewers'
    # paid-for output (the merge can be made again from it) and its spend.
    _write_raw(settings["path"].parent, result.raw, notice)
    _write_spend(settings["path"].parent, spend, notice)
    try:
        record.append_round(repo, bead, result.round)
    except record.RecordError as error:
        _fail(run, state, f"round 1 ran but could not be recorded: {error}", **fields)
    merge = result.round["merge"]
    sentence = (f"round 0 passed; round 1 reviewed {len(dispatches)} lens(es), "
                f"{len(result.unavailable)} unavailable: {len(merge['fix_list'])} to fix, "
                f"{len(merge['deferred'])} deferred; recorded in {state['record']}")
    if result.checkout_changed:
        sentence += f"; a reviewer changed its checkout ({result.checkout_changed})"
    if spend["degraded"]:
        sentence += f"; round 1's spend is degraded ({spend['why']})"
    state.update(state="REVIEWED", reason=None)
    run.succeeded(sentence, **fields)


def ledger_fields(result, model) -> dict:
    """The job line's cost fields for a round 1 (module docstring, "The
    ledger line"): the counts summed, or both UNRECORDED when any is
    unknown, the cache counts only when above 0, and cost_usd only when
    every call reported one. A count is unknown by sweep_job._counts's
    rule (rounds._total): a call's missing or unusable input_tokens or
    output_tokens, or a cache count it gives that is not usable; a cache
    count it leaves out (or nulls) is 0. When no reviewer call started
    (each one raised: no payload anywhere and nothing spent), no field at
    all, as the sweep writes none for a run with no call."""
    attempts = [attempt for tried in result.raw.values() for attempt in tried]
    if result.cost_usd == 0 and all(attempt.get("payload") is None for attempt in attempts):
        return {}
    usage = result.usage
    if any(usage.get(name) is None for name in TOKEN_FIELDS):
        fields = {"input_tokens": budget.UNRECORDED, "output_tokens": budget.UNRECORDED}
    else:
        fields = {"input_tokens": usage["input_tokens"],
                  "output_tokens": usage["output_tokens"]}
        for name in (budget.CACHE_WRITE_FIELD, budget.CACHE_READ_FIELD):
            if usage[name] > 0:
                fields[name] = usage[name]
    fields["model"] = model
    if fix_step.usable_number(result.cost_usd):
        fields["cost_usd"] = result.cost_usd
    return fields


def _round1_state(result, estimate, spend) -> dict:
    lenses_ = {}
    for name, entry in result.round["lenses"].items():
        counts = dict.fromkeys(SEVERITIES, 0)
        for finding in entry["findings"]:
            if finding.get("severity") in counts:
                counts[finding["severity"]] += 1
        lenses_[name] = {"status": entry["status"], "model": entry["model"], "findings": counts,
                         "reason": result.reasons.get(name)}
    merge = result.round["merge"]
    return {"wall_clock_s": round(result.wall_clock_s, 3),
            "sum_duration_s": round(result.sum_duration_s, 3),
            "cost_usd": result.cost_usd, "estimate_usd": estimate.total_usd,
            "tokens": {name: result.usage.get(name) for name in TOKEN_FIELDS},
            "lenses": lenses_, "fix_list": len(merge["fix_list"]),
            "deferred": len(merge["deferred"]), "unavailable": list(result.unavailable),
            "checkout_changed": result.checkout_changed,
            "spend": {"caps": spend["caps"], "headroom": spend["headroom"],
                      "degraded": spend["degraded"]}}


def _write_raw(directory: Path, raw: dict, notice) -> None:
    """Every attempt's report and payload beside the record (the record's
    lens entries have no key for them): ``round-2/<lens>-<attempt>.report.md``
    and ``.payload.json``. Each file is written on its own, as UTF-8 with
    anything it cannot encode (a lone surrogate from a JSON ``\\ud800``)
    backslash-escaped, so one file that cannot be written never stops the
    others. What could not be written is one notice naming each file; the
    round stands."""
    target = directory / f"round-{REVIEW_ROUND}"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        notice(f"round 1's raw output could not be written to {target}: {error}")
        return
    skipped = []
    for name, attempts in raw.items():
        for number, attempt in enumerate(attempts, 1):
            for kind, key in (("report.md", "report_text"), ("payload.json", "payload")):
                if attempt.get(key) is None:
                    continue
                filename = f"{name}-{number}.{kind}"
                try:
                    text = (attempt[key] if key == "report_text" else
                            json.dumps(attempt[key], indent=2, sort_keys=True) + "\n")
                    (target / filename).write_text(text, encoding="utf-8",
                                                   errors="backslashreplace")
                except (OSError, TypeError, ValueError, RecursionError) as error:
                    skipped.append(f"{filename} ({type(error).__name__}: {error})")
    if skipped:
        notice(f"round 1's raw output could not all be written to {target}; skipped: "
               + "; ".join(skipped))


def _write_spend(directory: Path, spend: dict, notice) -> None:
    """Round 1's spend (rounds.round1_spend) as ``round-2/spend.json``,
    beside the raw output (module docstring, "The caps"). One that cannot be
    written is a notice; the round stands."""
    target = directory / f"round-{REVIEW_ROUND}" / SPEND_NAME
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(spend, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")
    except OSError as error:
        notice(f"round 1's spend could not be written to {target}: {error}")


def _remaining(run, config, prices, notice):
    """What round 1 may spend, as (dollars, why nothing remains or None),
    following ``budget.on_ceiling`` as the job's budget guard does (module
    docstring, "The budget pre-check"). The gate's per-run ceiling,
    ``gate.per_run_ceiling_usd`` (Rob, 2026-12-01), always bounds it. With
    ``pause``, so does the month's remainder when it is smaller, clamped at
    $0, and a month at or over its ceiling comes with the sentence that says
    so. With ``warn`` the month is not applied, and when its remainder is
    below the per-run ceiling (the guard's own warning point) a notice says
    the monthly ceiling is passed. A month that cannot be totalled (a ledger
    naming a model the table does not price) leaves the per-run ceiling
    alone, as before."""
    ceilings = config["budget"]
    per_run, monthly = config["gate"]["per_run_ceiling_usd"], ceilings["monthly_ceiling_usd"]
    try:
        spent = budget.month_to_date(run.ledger, prices, run.now()).usd
    except budget.UnknownModel:
        return per_run, None
    left = monthly - spent
    if left >= per_run:
        return per_run, None
    if ceilings["on_ceiling"] == "warn":
        notice(f"the ${monthly:.2f} monthly ceiling is passed, or would be by this run "
               f"(month-to-date ${spent:.2f}); budget.on_ceiling is warn, so only the "
               f"${per_run:.2f} per-run ceiling (gate.per_run_ceiling_usd) bounds round 1")
        return per_run, None
    if left <= 0:
        return 0.0, (f"month-to-date spend ${spent:.2f} is already at or over the "
                     f"${monthly:.2f} monthly ceiling")
    return left, None


def _current_branch(repo) -> str:
    try:
        name = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", ok=(0, 1))
    except GitGuardError:
        return "HEAD"
    return name.decode("utf-8", "replace").strip() or "HEAD"


def _tree(repo, head) -> str:
    return git(repo, "rev-parse", f"{head}^{{tree}}").decode("ascii").strip()


def _utc(run) -> str:
    return run.now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _relative(repo, path) -> str:
    try:
        return Path(path).relative_to(repo).as_posix()
    except ValueError:
        return str(path)
