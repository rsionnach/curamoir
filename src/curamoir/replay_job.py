"""cm-8ap.12: `curamoir run replay`, the corpus replay and the R5-R58
tripwire as a job (spec v1.21 E5-R26, R5-R58; Rob's rulings D1-D7 and
2026-12-06).

    curamoir run replay --repo <root> [--corpus <entry name or path>]

Without ``--corpus`` it runs round 1 on the tripwire's five entries
(gate/corpus.tripwire_entries) and gives the tripwire's verdict
(gate/replay.check_tripwire), with recall as telemetry. With ``--corpus`` it
runs round 1 on that one entry and writes it, with no verdict. Each round is
the gate's own round 1 (gate/replay.py), so a run SPENDS: every reviewer call
is a real ``claude -p`` under its cap. It is registered as
``runner.JOBS["replay"]``.

**Output.** Exactly one JSON object on stdout for every outcome, as the gate
job prints (``state_line``; ``fallback_line`` for an outcome decided before
the body ran): ``state`` is PASSED (exit 0, the tripwire held), REVIEWED
(exit 0, one entry reviewed), FAILED (exit 1, the tripwire failed, or the run
could not go on), BUDGET or REFUSED (exit 3). What the run wrote is under
``.curamoir/state/replay/<UTC time>/`` (git-ignored, as the gate's records
are): per entry ``round.json`` (the round as run_round1 built it),
``raw.json`` (every attempt's report and payload) and ``spend.json``
(rounds.round1_spend), and at the top ``tripwire.json``. Nothing is written
to a bead's record directory.

**Before any model call** the corpus is loaded and policed (gate/corpus.py:
an entry that breaks the publication rule refuses the run), the bundles the
entries need are fetched and verified (gate/bundles.py), imported into the
run directory (gate/worktrees.RunWorktrees, which holds the owner lock and
removes everything on leaving), and every entry's synthetic base and head
are verified against the recorded trees. Any failure there refuses the run
with nothing spent.

**Money** (Rob's D3, D6 and 2026-12-06). There is no money key of the
replay's own. The job guard estimates a replay run as TRIPWIRE_COUNT times
``gate.per_run_ceiling_usd`` (job_guard.per_run_estimate_usd), so a month
that cannot hold the whole tripwire is refused before anything starts: a
partial tripwire proves nothing. Each entry's round 1 then has the gate's
own pre-check and caps (gate_job.plan_round1): an entry refused there stops
the run BUDGET, keeping what the entries before it wrote. The judge's calls
are capped at replay.JUDGE_CAP_USD. The run's one ledger line sums every
call, reviewers and judge, and names ``models.deep``; before each entry's
round a provisional note (counts UNRECORDED) is made, as the gate makes it,
so a run stopped part-way reads as unmeasured spend, never as $0, and a run
that stops before any call notes no spend at all.
"""

from __future__ import annotations

import contextlib
import json
import urllib.request
from pathlib import Path
from types import SimpleNamespace

# Before budget (gate_job's note): the guards package imports budget back.
import curamoir.guards  # noqa: F401
from curamoir import budget, fix_step, gate_job
from curamoir.config import ConfigError
from curamoir.gate import bundles, corpus, lenses, replay, rounds, worktrees
from curamoir.git_guard import GitGuardError
from curamoir.guards.reasons import Reason
from curamoir.guards.result import Refusal
from curamoir.repo_config import strict_config

#: The tests' seams: the reviewers' and judge's call (None: the real
#: fix_step.run_review_step) and the bundle download (None: urllib's).
RUN_REVIEW = None
OPENER = None

OUTPUT_PARTS = (".curamoir", "state", "replay")


class _Stop(Exception):
    """The run has reported its outcome; nothing more is done."""


def run_replay_job(repo, run, *, corpus=None, emit, notice):
    """The job's body: `run` reports the outcome (a JobRun); `emit(text)`
    writes the state line on stdout, `notice(text)` one line on stderr."""
    state = {"job": "replay", "mode": "tripwire" if corpus is None else "entry",
             "entries": [], "state": None, "failures": [], "telemetry": {}, "output": None,
             "reason": None}
    try:
        with contextlib.suppress(_Stop):
            _replay(Path(repo), run, state, corpus, notice)
    except BaseException as crash:
        if state["state"] in (None, "PASSED", "REVIEWED"):
            state.update(state="FAILED", reason=f"{type(crash).__name__}: {crash}")
        emit(state_line(state))
        raise
    emit(state_line(state))


def state_line(state) -> str:
    return json.dumps(state, sort_keys=True)


def fallback_line(state, sentence) -> str:
    """The state line for an outcome decided before the body ran
    (runner.Job.fallback_line)."""
    return state_line({"job": "replay", "mode": None, "entries": [], "state": state,
                       "failures": [], "telemetry": {}, "output": None, "reason": sentence})


def _refuse(run, state, reason, sentence, kind="REFUSED", **fields):
    state.update(state=kind, reason=sentence)
    run.refused(Refusal(reason, sentence), **fields)
    raise _Stop


def _fail(run, state, sentence, **fields):
    state.update(state="FAILED", reason=sentence)
    run.failed(sentence, **fields)
    raise _Stop


def _select(run, state, root: Path, wanted):
    try:
        entries = corpus.load_corpus(root)
    except (corpus.CorpusError, OSError) as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"the replay corpus at {root} cannot be "
                                                f"used: {error}")
    if wanted is None:
        picked = corpus.tripwire_entries(entries)
        if len(picked) < corpus.TRIPWIRE_COUNT:
            _refuse(run, state, Reason.GUARD_ERROR,
                    f"the corpus has {len(picked)} entries the tripwire can take, not "
                    f"{corpus.TRIPWIRE_COUNT}")
        return picked
    by_name = {e.name: e for e in entries}
    if wanted in by_name:
        return [by_name[wanted]]
    path = Path(wanted)
    if ("/" in wanted or path.is_absolute()) and path.is_dir():
        try:
            return [corpus.load_entry(path)]
        except (corpus.CorpusError, OSError) as error:
            _refuse(run, state, Reason.GUARD_ERROR, f"the entry at {wanted} cannot be used: "
                                                    f"{error}")
    _refuse(run, state, Reason.GUARD_ERROR, f"no corpus entry named {wanted!r} in {root}; "
                                            "nothing was fetched or run")


def _replay(repo, run, state, wanted, notice):
    root = corpus.corpus_root(repo)
    entries = _select(run, state, root, wanted)
    state["entries"] = [e.name for e in entries]
    for entry in entries:
        if not entry.meta.get("bundle"):
            _refuse(run, state, Reason.GUARD_ERROR,
                    f"{entry.name} has no bundle (unavailable: "
                    f"{entry.meta.get('unavailable')!r}), so it cannot be replayed")
    try:
        config = strict_config(repo)
    except ConfigError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"curamoir.yaml cannot be loaded: {error}")
    try:
        loaded = lenses.load_all()
    except lenses.LensError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"the lens files cannot be used: {error}")
    prices = budget.PriceTable(config["budget"]["prices"])
    unpriced = gate_job.unpriced_model(config, prices)
    cheap = config["models"]["cheap"]
    if unpriced is None and wanted is None:
        try:
            prices.cost(cheap, 0, 0)
        except budget.UnknownModel:
            unpriced = cheap
    if unpriced is not None:
        _refuse(run, state, Reason.BUDGET, f"model {unpriced!r} is not in budget.prices, so "
                                           "round 1 cannot be priced before it runs")
    try:
        known = bundles.load_bundles(root)
    except bundles.BundleError as error:
        _refuse(run, state, Reason.GUARD_ERROR, str(error))
    needed = sorted({e.meta["bundle"]["repo"] for e in entries})
    files = {}
    for name in needed:
        bundle = known.get(name)
        if bundle is None:
            _refuse(run, state, Reason.GUARD_ERROR, f"{', '.join(state['entries'])}: "
                                                    f"{bundles.BUNDLES_FILE} lists no bundle "
                                                    f"for {name}")
        wants = {e.meta["bundle"]["sha256"] for e in entries if e.meta["bundle"]["repo"] == name}
        if wants != {bundle.sha256}:
            _refuse(run, state, Reason.GUARD_ERROR,
                    f"an entry's bundle sha256 for {name} is not the one "
                    f"{bundles.BUNDLES_FILE} lists")
        try:
            files[name] = bundles.fetch(bundle, bundles.cache_dir(),
                                        opener=OPENER or urllib.request.urlopen)
        except (bundles.BundleError, OSError) as error:
            _refuse(run, state, Reason.GUARD_ERROR, f"the {name} bundle cannot be used: "
                                                    f"{error}; nothing was run")
    try:
        with worktrees.RunWorktrees(repo, None, base="corpus", head="replay") as trees:
            _in_run_directory(repo, run, state, trees, entries, files, config, prices,
                              loaded, notice)
    except worktrees.CleanupError as error:
        _fail(run, state, f"{run.message or 'the replay ran'}; then {error}")
    except worktrees.WorktreeError as error:
        _refuse(run, state, Reason.SANDBOX, f"the replay's run directory could not be made: "
                                            f"{error}")


def _output_directory(repo, run) -> Path:
    parent = repo.joinpath(*OUTPUT_PARTS)
    parent.mkdir(parents=True, exist_ok=True)
    stamp = run.now().strftime("%Y%m%dT%H%M%SZ")
    for n in range(1, 1000):
        target = parent / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            target.mkdir()
            return target
        except FileExistsError:
            continue
    raise OSError(f"no free output directory under {parent} for {stamp}")


def _write(path: Path, value, notice) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False,
                                   default=str) + "\n", encoding="utf-8",
                        errors="backslashreplace")
    except (OSError, TypeError, ValueError, RecursionError) as error:
        notice(f"the replay could not write {path}: {error}")


def _in_run_directory(repo, run, state, trees, entries, files, config, prices, loaded,
                      notice):
    imported = {}
    try:
        for name, path in files.items():
            imported[name] = trees.directory / "corpus" / name
            bundles.import_bundle(path, imported[name])
        for entry in entries:
            bundles.verify_entry(imported[entry.meta["bundle"]["repo"]], entry)
    except (bundles.BundleError, GitGuardError, OSError) as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"the corpus could not be checked out: "
                                                f"{error}; nothing was run")
    try:
        out = _output_directory(repo, run)
    except OSError as error:
        _refuse(run, state, Reason.GUARD_ERROR, f"the replay's output directory could not be "
                                                f"made: {error}")
    state["output"] = _relative(repo, out)
    review = config["gate"]["review"]
    run_review = RUN_REVIEW or fix_step.run_review_step
    tally = _Tally()
    runs, recalls = [], {}
    for entry in entries:
        base, head = entry.meta["synthetic_base"], entry.meta["synthetic_head"]
        try:
            sandbox = trees.clone(head, source=imported[entry.meta["bundle"]["repo"]])
            given = replay.prepare_entry(entry, sandbox.path, base=base, head=head)
        except (worktrees.WorktreeError, rounds.ReviewFileError, GitGuardError,
                OSError) as error:
            _fail(run, state, f"{entry.name}: round 1's checkout could not be made: {error}",
                  **_ledger(run, tally, config))
        dispatches = replay.entry_dispatches(entry, loaded, config)
        oversized = rounds.oversized_prompt(dispatches)
        if oversized is not None:
            _fail(run, state, f"{entry.name}: {oversized}", **_ledger(run, tally, config))
        plan, estimate = gate_job.plan_round1(run, config, prices, dispatches, given, notice)
        if plan.refusal is not None:
            _refuse(run, state, Reason.BUDGET, f"{entry.name}: {plan.refusal}; the entries "
                                               "before it are written", kind="BUDGET",
                    **_ledger(run, tally, config))
        # Provisional, as the gate notes it, only now that a reviewer may
        # spend: a run stopped or crashed in this entry's round reads as
        # spend nobody measured, never as $0, and a stop before any call
        # notes nothing. Replaced by the tally when the round returns.
        run.note(input_tokens=budget.UNRECORDED, output_tokens=budget.UNRECORDED,
                 model=config["models"]["deep"])
        kept, kept_calls = {}, {}
        try:
            result = replay.run_entry(sandbox, dispatches, head=head, caps=plan.caps,
                                      runner=run.runner, timeout=review["timeout_seconds"],
                                      max_turns=review["max_turns"], run_review=run_review,
                                      kept=kept, kept_calls=kept_calls)
        except BaseException:
            made = [call for d in dispatches for call in kept_calls.get(d.lens.name, ())]
            _write(out / entry.name / "raw.json", kept, notice)
            _write(out / entry.name / "spend.json",
                   rounds.round1_spend(made, plan, estimate, cost_usd=rounds.stopped_cost(made),
                                       reasons={}, stopped=True), notice)
            raise
        tally.add_round(entry.name, result)
        spend = rounds.round1_spend(result.calls, plan, estimate, cost_usd=result.cost_usd,
                                    reasons=result.reasons)
        _write(out / entry.name / "round.json", result.round, notice)
        _write(out / entry.name / "raw.json", result.raw, notice)
        _write(out / entry.name / "spend.json", spend, notice)
        runs.append(replay.EntryRun(entry=entry.name, round1=result, refusal=None, spend=spend))
        if state["mode"] == "tripwire":
            recalls[entry.name] = _recall(entry, result, sandbox, config, run, review,
                                          run_review, tally)
    fields = _ledger(run, tally, config)
    if state["mode"] == "entry":
        result = runs[0].round1
        state.update(state="REVIEWED", reason=None, telemetry={
            "unavailable": list(result.unavailable), "cost_usd": result.cost_usd})
        run.succeeded(f"replayed round 1 on {entries[0].name}: {len(result.unavailable)} "
                      f"lens(es) unavailable; written to {state['output']}", **fields)
        return
    verdict = replay.check_tripwire(runs, entries)
    telemetry = {**verdict.telemetry, "recall": recalls}
    _write(out / "tripwire.json", {"entries": state["entries"], "passed": verdict.passed,
                                   "failures": list(verdict.failures), "recall": recalls,
                                   "telemetry": verdict.telemetry}, notice)
    state.update(failures=list(verdict.failures), telemetry=telemetry)
    if verdict.passed:
        state.update(state="PASSED", reason=None)
        run.succeeded(f"the R5-R58 tripwire held over {', '.join(state['entries'])}; "
                      f"written to {state['output']}", **fields)
        return
    _fail(run, state, f"the R5-R58 tripwire failed ({len(verdict.failures)}): "
                      f"{verdict.failures[0]}; written to {state['output']}", **fields)


def _recall(entry, result, sandbox, config, run, review, run_review, tally) -> dict:
    recorded = [f for found in corpus.first_review_blocking(entry).values() for f in found]
    raised = [f for name in lenses.LENS_NAMES
              for f in result.round["lenses"].get(name, {}).get("findings", [])]
    if not recorded:
        return replay.recall(recorded, raised, [])
    judged = replay.judge(recorded, raised, sandbox, config["models"]["cheap"],
                          runner=run.runner, run_review=run_review,
                          timeout=review["timeout_seconds"])
    tally.add_call(judged.call)
    if judged.pairs is None:
        return {"recorded": len(recorded), "recalled": None, "unknown": judged.reason}
    return replay.recall(recorded, raised, judged.pairs)


class _Tally:
    """Every call's spend over the run, for the one ledger line."""

    def __init__(self):
        self.raw: dict = {}
        self.costs: list = []
        self.usages: list = []

    def add_round(self, name, result):
        attempts_ = [a for tried in result.raw.values() for a in tried]
        if result.cost_usd == 0 and all(a.get("payload") is None for a in attempts_):
            # No call started (ledger_fields' test): nothing spent, and its
            # all-None usage must not make the measured rounds' totals
            # unknown.
            return
        for lens, attempts in result.raw.items():
            self.raw[f"{name}/{lens}"] = attempts
        self.costs.append(result.cost_usd)
        self.usages.append(result.usage)

    def add_call(self, call):
        if call is None or not call.run.started:
            return
        self.raw[f"judge/{len(self.raw)}"] = [{"payload": call.payload()}]
        self.costs.append(call.cost_usd())
        usage = call.usage()
        self.usages.append({name: usage.get(name, None if name in ("input_tokens",
                                                                    "output_tokens") else 0)
                            for name in gate_job.TOKEN_FIELDS})

    def summary(self):
        usage = {}
        for name in gate_job.TOKEN_FIELDS:
            values = [u.get(name) for u in self.usages]
            usage[name] = None if any(v is None for v in values) else sum(values)
        cost = None if any(c is None for c in self.costs) else sum(self.costs)
        return SimpleNamespace(raw=self.raw, cost_usd=cost, usage=usage)


def _ledger(run, tally, config) -> dict:
    """The run's cost fields so far (gate_job.ledger_fields over every
    call), noted on the run in place of the provisional note."""
    fields = gate_job.ledger_fields(tally.summary(), config["models"]["deep"])
    # Unconditionally, as the gate does: when no call started, fields is
    # empty and the provisional note goes with nothing in its place.
    run.unnote(*(gate_job.LEDGER_COST_FIELDS - fields.keys()))
    if fields:
        run.note(**fields)
    return fields


def _relative(repo, path) -> str:
    try:
        return Path(path).relative_to(repo).as_posix()
    except ValueError:
        return str(path)
