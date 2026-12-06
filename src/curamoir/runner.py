"""E10-R1a (cm-x5a.8): `curamoir run <job>`, the one entry point schedulers call.

A local cron entry and a CI workflow both run `curamoir run <job>`, and both
get the same thing: the job's body run through `job_guard.run_guarded`,
which performs E10-R1's steps in its order (kill switch, lock slot, budget,
the open-PR cap for a job that opens PRs, sync seam, the job, the job's one
ledger line, lock-release slot; job_guard's docstring). One path is what
makes E10-R4 (identical records from both modes) a property rather than a
promise.

**One registry.** `JOBS` maps a job's name to its body and to whether it
opens PRs. A new job is a new entry, never a new code path: that is the
whole of what cm-x5a.1 has left to do for review, smoke, sync and grade,
which `NOT_YET_BUILT` names with the bead that builds each. Running one of
those exits EXIT_NOT_A_JOB, says which bead, and writes nothing: a ledger
line, even a failure, would let a scheduler's log read as if the job ran.

**The sweep** is curamoir.sweep_job.run_sweep (cm-fkd.14), whose open-PR
listing is `gh pr list` through curamoir.github.open_sweep_prs, bound to
the run's root and to origin's repository (_gh_open_prs). It reads the
run's clock (JobRun.now, `run_job`'s `now`), so its branch and title are
dated by the clock that dates its line (read again as the body starts);
its `claude` and its fix step's timeout are sweep_job.CLAUDE and
sweep_job.FIX_TIMEOUT, the seams tests point at stand-ins
(tests/test_sweep_acceptance.py).

**gh, by default** (cm-fkd.10, cm-fkd.14). With no arguments, `run_job`
gives every job the `curamoir:paused` label check (github.repo_labels,
_gh_labels): the kill switch is per run, not per job, so the brief is
paused by the label as the sweep is. A job that opens PRs gets its
registered listing, a factory the runner binds to the root
(`Job.open_pr_listing_for`). Both are plain callables called when the
guard runs, never cached, and both raise when gh cannot answer, which
degrades the check with a guard line saying so (guards.kill_switch,
guards.pr_cap). `run_job`'s `repo_labels` and `open_pr_listing` replace
them (tests; a caller with its own source).

**Which repository gh is asked about** (cm-fkd.14). gh picks a
repository from its own default or the remotes (upstream first), but the
sweep pushes to origin and opens its PR there (curamoir.publish, "Which
repository"). So both defaults name origin's repository with `--repo`,
publish.origin_gh_repo(root), resolved when the guard calls them (not
when the run starts: a raise there would end the run before any line).
The gateway's checks run before the body exists, so they cannot share the
body's one resolution (sweep_job.resolve_sweep_base, used for the
decision's listing and for publish). The cap's listing, the label check
and that resolution all read origin's URL from the same git config, and
publish refuses to push unless the value it is given is still origin's,
so they cannot come to name different repositories without the sweep
refusing.
- The open-PR cap's listing always names origin's repository: the PRs
  counted are those of the repository the PR opens on, as the sweep's
  own decision lists them. An origin that names no GitHub repository
  raises, and the cap is degraded; the sweep then refuses for want of a
  base (Reason.SWEEP_BASE) before anything is cloned or spent.
- The label check reads origin's labels too, so in a fork the fork's
  owner pauses cúramóir with a label on the fork, the repository the PR
  opens on, never upstream's. When origin names no GitHub repository at
  all (publish.PublishRefused: a local path, no origin), it falls back to
  gh's own resolution, the cm-fkd.10 behaviour, so the brief on such a
  repository is checked as before. Known cost: an origin URL through an
  SSH host alias (`git@work:owner/repo`) names a host gh does not know,
  so the label check degrades there (a guard line says so) where gh's
  own resolution may have found the repository.

**The runner kind** (E14.1, cm-2qp.1). `run_job` passes its `environ`
through to run_guarded, which uses os.environ when it is None and resolves
the runner kind once with config.resolve_runner, the one reader of
CURAMOIR_RUNNER and the hosted markers (job_guard's "The runner kind"). A
declaration that cannot be honoured is a refusal, reason `runner`, so
EXIT_REFUSED with the reason in the sentence.

**Which gh calls** (cm-2qp.9). `run_job` decides once, from the same
`environ`, with config.resolve_github_api: GithubApi.REST in a Claude Code
cloud session (CLAUDE_CODE_REMOTE=true, whatever the runner kind: the
session's GitHub proxy refuses the GraphQL that `gh pr`, `gh label` and
`gh repo view` use), else GithubApi.CLI, the calls above. The decision is
bound into the label check and the listing (_gh_labels, _gh_open_prs) and
handed to the body as `run.github_api` (run_guarded's `github_api`), which
passes it to every gh call it makes (sweep_job, brief). Nothing below
reads the environment for it.

**Exit codes**, one per GuardedRun outcome a scheduler must tell apart:
EXIT_SUCCESS, EXIT_FAILURE (the body failed, crashed, or reported nothing,
which job_run calls UNKNOWN: a bug, not a success), EXIT_REFUSED (a guard or
the body declined, with a reason), EXIT_UNUSABLE_ROOT (nothing ran and no
line was written), plus EXIT_NOT_A_JOB. Each run reports one sentence naming
the outcome and why, which cli prints on stdout because slash commands relay
stdout (and cli.py is where cúramóir prints).

**An uninitialised repository is an unusable root.** The job line would
`mkdir` `.curamoir/`, after which `/curamoir:init` refuses for good
(cli._uninitialised has the history); like an unusable root, nothing runs
and nothing is written.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from curamoir import github, publish
from curamoir.brief import gh_pr_states, write_brief
from curamoir.config import RunnerDeclarationError, resolve_github_api, resolve_runner
from curamoir.gate_job import fallback_line as gate_fallback_line
from curamoir.gate_job import run_gate_job
from curamoir.git_guard import GitGuardError, git
from curamoir.guards.reasons import Reason
from curamoir.job_guard import UNUSABLE_ROOT, run_guarded
from curamoir.job_run import FAILURE, REFUSED, SUCCESS, UNKNOWN
from curamoir.mutations_job import OPTIONS as MUTATION_OPTIONS
from curamoir.mutations_job import run_mutations_job
from curamoir.replay_job import fallback_line as replay_fallback_line
from curamoir.replay_job import run_replay_job
from curamoir.sweep_job import run_sweep
from curamoir.termination import Terminated

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
#: Not a runnable job: unknown, or not built yet. 2, as argparse uses for a
#: command line it cannot act on.
EXIT_NOT_A_JOB = 2
EXIT_REFUSED = 3
EXIT_UNUSABLE_ROOT = 4
#: 5 is taken too, outside `run`: `curamoir state push` exits
#: state_branch.EXIT_NOTHING_TO_PUSH (and 0, 1, 3 as here), so the
#: numbering stays one scheme. A new code here starts at 6.

_EXIT_CODES = {
    SUCCESS: EXIT_SUCCESS,
    REFUSED: EXIT_REFUSED,
    FAILURE: EXIT_FAILURE,
    UNKNOWN: EXIT_FAILURE,
    UNUSABLE_ROOT: EXIT_UNUSABLE_ROOT,
}


@dataclass(frozen=True)
class Job:
    """One registered job.

    `body(repo, run)` does the work and reports its outcome on `run` (the
    JobRun writing the job's line). `opens_prs` subjects the job to the
    open-PR cap; `open_pr_listing_for(root, github_api=)` then returns the
    listing callable the cap counts with (guards.pr_cap's contract: no
    arguments), for the repository at `root`, asking gh the run's way
    (config.GithubApi; module docstring, "Which gh calls"). A factory,
    because the registry is built before any run knows its repository.
    """

    body: Callable[[Path, Any], Any]
    #: Required, with no default: a PR-opening job registered without saying
    #: so would skip the cap by omission.
    opens_prs: bool
    #: Required, with no default (Rob, 2026-11-24): whether the job may run
    #: on a checkout with no .curamoir/, unguarded and with no ledger line
    #: (run_job, "An uninitialised repository"). A job registered without
    #: saying so would run unledgered by omission.
    runs_uninitialised: bool
    open_pr_listing_for: Optional[Callable[[Path], Callable[[], Any]]] = None
    #: The command-line options the job takes (`run --base`, say), passed to
    #: `body` as keywords, every one required; any other option given to it
    #: is a usage error, unless it is one of `optional_options`, which the
    #: job may be given (`run gate --branch`) and is passed only when given.
    options: tuple = ()
    optional_options: tuple = ()
    #: Whether the job's stdout is machine-readable lines (`mutations`): the
    #: run's sentence then goes to stderr.
    lines_on_stdout: bool = False
    #: For a job that promises one stdout line for every outcome (`gate`):
    #: `fallback_line(state, sentence)` gives that line when the body never
    #: ran, `state` REFUSED, or FAILED for an exit-1 outcome (run_job).
    fallback_line: Optional[Callable[[str, str], str]] = None


@dataclass(frozen=True)
class RunReport:
    """What `run_job` did: the process's exit code and the sentence to print."""

    exit_code: int
    sentence: str
    #: Whether the sentence goes to stderr: the job's stdout is its lines
    #: (Job.lines_on_stdout).
    sentence_to_stderr: bool = False


def _brief(repo, run):
    """What `curamoir brief` does: write `.curamoir/briefs/latest.md`."""
    path = write_brief(repo, pr_states=gh_pr_states(repo, github_api=run.github_api))
    # Relative to the root, so the line is the same from a cron checkout
    # and a CI one (E10-R4).
    run.succeeded(f"wrote {Path(path).relative_to(repo).as_posix()}")
    return path


def _gh_open_prs(root, *, github_api):
    """The open-PR listing for the repository at `root`: gh's, of origin's
    repository, both asked afresh on every call (module docstring, "Which
    repository gh is asked about"), through `github_api`'s calls."""

    def listing():
        return github.open_sweep_prs(root, gh_repo=publish.origin_gh_repo(root),
                                     github_api=github_api)

    return listing


def _gh_labels(root, *, github_api):
    """The label check's callable for the repository at `root`: gh's labels
    of origin's repository, or of the repository gh resolves itself when
    origin names none (module docstring, "Which repository gh is asked
    about"), through `github_api`'s calls."""

    def labels():
        try:
            gh_repo = publish.origin_gh_repo(root)
        except publish.PublishRefused:
            gh_repo = None
        return github.repo_labels(root, gh_repo=gh_repo, github_api=github_api)

    return labels


JOBS = {
    "brief": Job(body=_brief, opens_prs=False, runs_uninitialised=False),
    "sweep": Job(body=run_sweep, opens_prs=True, runs_uninitialised=False,
                 open_pr_listing_for=_gh_open_prs),
    "mutations": Job(body=run_mutations_job, opens_prs=False, runs_uninitialised=True,
                     options=MUTATION_OPTIONS, lines_on_stdout=True),
    # cm-8ap.29: the R5 gate's thin slice, in shadow (gate_job's docstring).
    "gate": Job(body=run_gate_job, opens_prs=False, runs_uninitialised=False,
                options=("bead", "base", "head"), optional_options=("branch", "brief"),
                lines_on_stdout=True, fallback_line=gate_fallback_line),
    # cm-8ap.12: the corpus replay and the R5-R58 tripwire (replay_job's docstring).
    "replay": Job(body=run_replay_job, opens_prs=False, runs_uninitialised=False,
                  optional_options=("corpus",), lines_on_stdout=True,
                  fallback_line=replay_fallback_line),
}

#: E10-R1's other jobs, with the bead that builds each; cm-x5a.1 registers
#: them in JOBS once they exist.
NOT_YET_BUILT = {
    "review": "Epic 5 (cm-8ap)",
    "smoke": "cm-5f3.1",
    "sync": "cm-eqp.3",
    "grade": "cm-16x.1",
}


def run_job(repo, name, *, open_pr_listing=None, repo_labels=None, now=None,
            environ=None, options=None, emit=None, notice=None):
    """Run the job registered as `name` against `repo` and return a RunReport.

    `open_pr_listing`, when given, replaces the job's registered listing
    (`Job.open_pr_listing_for`, bound to `repo`). It is ignored for a job
    that opens no PRs, which the cap does not apply to. `repo_labels`, when
    given, replaces the default label check (_gh_labels, bound to `repo`),
    which every job gets (module docstring, "gh, by default").
    `now` is run_guarded's: the run's one clock, which the sweep's body
    reads too (module docstring, "The sweep").
    `environ` is the environment the runner kind is declared in
    (CURAMOIR_RUNNER and the hosted markers; job_guard's "The runner
    kind"): os.environ when None. This is the entry point, so it is the
    one place a test or an embedding caller hands a different one in. The
    same mapping decides the run's gh calls (module docstring, "Which gh
    calls").
    `options` are the job's command-line options (`Job.options`), every
    one required, and of the rest only `Job.optional_options`; `emit`
    and `notice` write one line to stdout and to stderr, for a job whose
    stdout is lines (`Job.lines_on_stdout`).
    When the job's body never ran (an option error, an unusable root, a
    guard's refusal, a crash before it), a job with a `Job.fallback_line`
    still gets its one stdout line, written here from the run's sentence.
    """
    job = JOBS.get(name)
    if job is None:
        return RunReport(EXIT_NOT_A_JOB, _not_a_job(name))
    ran = []
    report = _run_job(repo, name, job, ran, open_pr_listing=open_pr_listing,
                      repo_labels=repo_labels, now=now, environ=environ, options=options,
                      emit=emit, notice=notice)
    if job.fallback_line is not None and not ran:
        state = "FAILED" if report.exit_code == EXIT_FAILURE else "REFUSED"
        (emit or (lambda text: None))(job.fallback_line(state, report.sentence))
    return report


def _run_job(repo, name, job, ran, *, open_pr_listing, repo_labels, now, environ, options,
             emit, notice):
    """run_job's work once the job is known; `ran` gets an entry when the
    job's body is called."""
    options = {key: value for key, value in (options or {}).items() if value is not None}
    unknown = sorted(set(options) - set(job.options) - set(job.optional_options))
    missing = [key for key in job.options if key not in options]
    if unknown or missing:
        wrong = (f"takes no --{', --'.join(unknown)}" if unknown
                 else f"needs --{', --'.join(missing)}")
        return RunReport(EXIT_NOT_A_JOB, f"cúramóir did not run {name!r}: it {wrong}. "
                                         "Nothing ran.", job.lines_on_stdout)
    keywords = dict(options)
    if job.lines_on_stdout:
        keywords.update(emit=emit or (lambda text: None), notice=notice or (lambda text: None))

    root = Path(repo)
    if root.is_dir() and not os.path.lexists(root / ".curamoir") and job.runs_uninitialised:
        return _run_unledgered(root, name, job, keywords, environ)
    if root.is_dir() and not (root / ".curamoir").is_dir():
        # Not only "uninitialised": --repo may be a subdirectory of a
        # repository that is, or `.curamoir` may be a regular file.
        return RunReport(EXIT_UNUSABLE_ROOT,
                         f"cúramóir did not run {name!r}: there is no .curamoir/ "
                         f"directory at {root}, so there is no ledger to record the run "
                         "in. Point --repo at the repository root, or run /curamoir:init.",
                         job.lines_on_stdout)

    # cm-2qp.9: decided once, here, from the mapping the runner kind is
    # declared in, and handed to everything below that runs gh.
    github_api = resolve_github_api(os.environ if environ is None else environ)
    if open_pr_listing is None and job.open_pr_listing_for is not None:
        open_pr_listing = job.open_pr_listing_for(root, github_api=github_api)
    if repo_labels is None:
        repo_labels = _gh_labels(root, github_api=github_api)

    try:
        result = run_guarded(
            root, name, open_pr_listing,
            lambda run: (ran.append(True), job.body(root, run, **keywords))[1],
            now=now, repo_labels=repo_labels, opens_prs=job.opens_prs,
            environ=environ, github_api=github_api,
        )
    except (Exception, SystemExit, Terminated) as crash:
        # SystemExit too: a body calling sys.exit(0) has a `failure` line
        # from JobRun, and exiting 0 would contradict it.
        #
        # Terminated reaches here only when the handler that was there before
        # the run (an embedding program's) returned instead of ending the
        # process (curamoir.termination): that program decides what a signal
        # means, so this is EXIT_FAILURE with a sentence, as for any run
        # stopped part-way, not a traceback.
        #
        # KeyboardInterrupt is left to propagate (JobRun has recorded it, and
        # run_guarded has released the slot): an operator's ^C stops the
        # runner.
        #
        # This can fire before JobRun has entered (the clock raised, say),
        # so whether a ledger line was written is not ours to claim: a body
        # that raised has one from JobRun, an earlier raise has none. Either
        # way a sentence, not a traceback a slash command would relay as is.
        return RunReport(EXIT_FAILURE, f"cúramóir did not complete {name!r}: "
                                       f"{_sentence(f'{type(crash).__name__}: {crash}')}",
                         job.lines_on_stdout)

    if result.outcome == UNUSABLE_ROOT:
        sentence = (f"cúramóir did not run {name!r}: unusable root (the reason is "
                    "on stderr), so no ledger line was written.")
    else:
        reason = f" ({result.reason})" if result.reason is not None else ""
        sentence = f"cúramóir ran {name!r}: {result.outcome}{reason}."
        if result.message.strip():
            sentence += f" {_sentence(result.message)}"
    return RunReport(_EXIT_CODES[result.outcome], sentence, job.lines_on_stdout)


class _Unledgered:
    """What a body reports to on a checkout with no .curamoir/: JobRun's
    reporting methods and `runner`, and no ledger (Job.runs_uninitialised)."""

    def __init__(self, runner):
        self.runner = runner
        self.outcome, self.reason, self.message = UNKNOWN, None, ""

    def succeeded(self, summary="", **fields):
        self.outcome, self.reason, self.message = SUCCESS, None, summary

    def failed(self, message, **fields):
        self.outcome, self.reason, self.message = FAILURE, None, message

    def refused(self, refusal, **fields):
        self.outcome, self.reason, self.message = REFUSED, refusal.reason, refusal.message


def _run_unledgered(root, name, job, keywords, environ):
    """A job that may run without .curamoir/ (Rob, 2026-11-24): only at the
    git top level, with the runner kind resolved and refused as job_guard
    does, and no ledger line or lock slot. The body's own termination
    handling applies as on the guarded path."""
    try:
        top = git(root, "rev-parse", "--show-toplevel").decode("utf-8", "surrogateescape")
    except GitGuardError:
        top = None
    if top is None or os.path.realpath(top.strip()) != os.path.realpath(root):
        return RunReport(EXIT_UNUSABLE_ROOT,
                         f"cúramóir did not run {name!r}: {root} is not the top of a git "
                         "work tree, and with no .curamoir/ there it can run only there. "
                         "Point --repo at the repository root.", job.lines_on_stdout)
    try:
        runner = resolve_runner(os.environ if environ is None else environ)
    except RunnerDeclarationError as error:
        return RunReport(EXIT_REFUSED, f"cúramóir ran {name!r}: refused ({Reason.RUNNER}). "
                                       f"{_sentence(str(error))}", job.lines_on_stdout)
    run = _Unledgered(runner)
    try:
        job.body(root, run, **keywords)
    except (Exception, SystemExit, Terminated) as crash:
        return RunReport(EXIT_FAILURE, f"cúramóir did not complete {name!r}: "
                                       f"{_sentence(f'{type(crash).__name__}: {crash}')}",
                         job.lines_on_stdout)
    reason = f" ({run.reason})" if run.reason is not None else ""
    sentence = (f"cúramóir ran {name!r} with no ledger line (no .curamoir/ here): "
                f"{run.outcome}{reason}.")
    if run.message.strip():
        sentence += f" {_sentence(run.message)}"
    return RunReport(_EXIT_CODES[run.outcome], sentence, job.lines_on_stdout)


def _not_a_job(name):
    if name in NOT_YET_BUILT:
        return (f"cúramóir cannot run {name!r} yet: it is built by "
                f"{NOT_YET_BUILT[name]} and registered by cm-x5a.1. Nothing ran.")
    return (f"cúramóir has no job {name!r}. Jobs that run today: "
            f"{', '.join(sorted(JOBS))}. Nothing ran.")


def _sentence(text):
    """`text` ending in exactly one full stop."""
    text = (text or "").strip()
    return text if text.endswith(".") else text + "."
