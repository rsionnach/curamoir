"""R5-R48 and R5-R49: the gate's round record and the tree-keyed verdict.

The record is the §11 round record, written to
``.curamoir/state/r5/<bead>/record.json``: the bead, the repository, the
branch and its ``base``/``head``, one entry in ``rounds`` per round, and at
the end a ``verdict`` keyed to the tree it reviewed.

**Crash safety.** The file is rewritten whole after each round: into a
temporary file beside it, fsynced, renamed over it, and the directory
fsynced so the rename itself is durable. A reader therefore sees the record
as it stood after some completed round, never a partial one, and a crash
mid-round costs that round alone (R5-R48). Each change (start, a round, the
verdict) holds an exclusive lock on ``record.lock`` beside the record for its
whole read, change and write, so two writers to one bead cannot lose each
other's rounds. A failed write is a :class:`RecordError` and leaves the
record as it was.

**Not committed.** ``.curamoir/.gitignore`` (and the one ``curamoir init``
writes) ignores ``state/r5/``: a record committed into the tree its verdict is
keyed to would change that tree and make its own verdict stale.

**What reaches the record.** A round's lens entries keep the keys §11 gives
them and no others, and each finding in them keeps the Finding contract's
keys; a verdict's ``inputs`` and ``input_digest`` come only from a
:class:`curamoir.gate.digest.VerdictInputs`, which only the digest module
builds. So nothing a reviewer writes (a stray ``input_digest`` key, a digest
quoted in its output) becomes the record's digest (R5-R75).

**Round 0's tool output** (R5-R1, cm-8ap.15). A ``preflight`` round carries
``preflight: {"steps": [...]}``, one entry per deterministic step it ran
(PREFLIGHT_STEP_KEYS): its name and argv, its exit status (None when it was
killed or never started), how long it took, the last
PREFLIGHT_TAIL_CHARS characters of its combined output and the full output's
length in bytes. Only a ``preflight`` round may carry it. Its R5-R33 hits are
findings under ``lenses.provenance`` with ``model`` None, as any lens's are.

**The verdict check** (§11, R5-R49). A close, push or merge passes when the
verdict's state is ``CLEAN`` and ``HEAD^{tree}`` equals ``verdict.tree_sha``;
anything else refuses, naming the state or the mismatch. A missing or
unreadable record, or one with no verdict, refuses too. The gate guard's
three surfaces call :func:`check_verdict`; wiring them is a separate bead.

The ledger's one job line per gate is written by ``job_guard``, as for every
job, once the runner registers the gate job; this module does not write it.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from curamoir.gate.digest import DIGEST_FORM, VerdictInputs, input_digest_of
from curamoir.git_guard import GitGuardError, git

#: Where a bead's record lives, under the repository's root.
RECORD_DIR = (".curamoir", "state", "r5")
RECORD_NAME = "record.json"
LOCK_NAME = "record.lock"
#: Names under RECORD_DIR that are not a bead's: ``runs`` is where
#: mutations_job keeps its run records (mutations_job.RECORD_DIR), so a bead
#: of that name would share, and be told to remove, that directory. Written
#: here, not imported, so this data module depends on no job; a test holds
#: it equal to mutations_job.RECORD_DIR.
RESERVED = {"runs": "mutations_job's run records"}

KINDS = ("preflight", "review", "fix", "verify")
STATES = ("CLEAN", "ESCALATED", "PREFLIGHT_FAILED", "BUDGET")

#: The keys of one lens entry in a round (§11).
LENS_KEYS = ("model", "tier", "mode", "tokens_in", "tokens_out", "duration_s", "status",
             "skip_rule", "findings", "closures", "closure_rejected", "unaccounted",
             "downgrades_refused", "prose_unfiled")
#: The list in a lens entry that holds finding objects (``closures`` and
#: ``unaccounted`` hold fingerprints, as gate/findings.py returns them).
_FINDING_LISTS = ("findings",)
#: The keys of one finding (§11, the Finding contract).
FINDING_KEYS = ("lens", "severity", "path", "start_line", "end_line", "claim", "evidence",
                "fix", "fingerprint", "verification_level", "resolves", "regression", "status")
#: The keys of a round other than its lenses (§11).
ROUND_KEYS = ("n", "kind", "head", "started", "ended", "lenses", "merge", "fix", "mutations",
              "preflight")
#: The keys of one step in a ``preflight`` round's ``preflight.steps``, every
#: one required (§11, cm-8ap.15).
PREFLIGHT_STEP_KEYS = ("name", "argv", "exit", "duration_s", "output_tail", "output_bytes")
#: How much of a step's combined output the record keeps: the last this many
#: characters. ``output_bytes`` says how much there was.
PREFLIGHT_TAIL_CHARS = 4000
_ROUND_REQUIRED = ("n", "kind", "head", "started", "ended", "lenses")

_BEAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class RecordError(ValueError):
    """A record that cannot be read, or a write the contract does not allow."""


def record_path(repo, bead: str) -> Path:
    """``<repo>/.curamoir/state/r5/<bead>/record.json``. ``bead`` is one path
    component: letters, digits, ``.``, ``_`` and ``-``, and not ``.``,
    ``..`` or a RESERVED name (``runs``, which another job's records use)."""
    if not (isinstance(bead, str) and _BEAD.fullmatch(bead) and bead not in (".", "..")):
        raise RecordError(f"bead id {bead!r} cannot name a record directory")
    if bead in RESERVED:
        directory = "/".join((*RECORD_DIR, bead))
        raise RecordError(f"bead id {bead!r} cannot name a record directory: {directory}/ "
                          f"holds {RESERVED[bead]}")
    return Path(repo).joinpath(*RECORD_DIR, bead, RECORD_NAME)


def load(repo, bead: str) -> dict:
    """The bead's record as it stood after its last completed write."""
    path = record_path(repo, bead)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise RecordError(f"no gate record for {bead} at {path}") from error
    except (OSError, UnicodeDecodeError) as error:
        raise RecordError(f"the gate record for {bead} cannot be read: {error}") from error
    try:
        record = json.loads(text, parse_constant=_refuse_constant)
    except ValueError as error:
        raise RecordError(f"the gate record for {bead} is not JSON: {error}") from error
    if not isinstance(record, dict) or not isinstance(record.get("rounds"), list):
        raise RecordError(f"the gate record for {bead} is not a round record")
    return record


def start(repo, bead: str, *, repo_name: str, branch: str, base: str, head: str,
          replace: bool = False) -> dict:
    """Write a new record with no rounds. An existing record is kept, and
    this refuses, unless ``replace`` is true: an earlier gate's record is
    never lost by accident."""
    path = record_path(repo, bead)
    for name, value in (("repo_name", repo_name), ("branch", branch)):
        if not (isinstance(value, str) and value.strip()):
            raise RecordError(f"{name} must be non-empty text")
    for name, value in (("base", base), ("head", head)):
        _object_id(name, value)
    record = {"bead": bead, "repo": repo_name, "branch": branch, "base": base, "head": head,
              "rounds": []}
    with _locked(path):
        if path.exists() and not replace:
            raise RecordError(f"a gate record for {bead} already exists at {path}")
        _write(path, record)
    return record


def append_round(repo, bead: str, round_: dict) -> dict:
    """Add one completed round and write the record. The round's ``n`` is
    the next number; its lens entries and their findings keep only the keys
    §11 gives them. No round is added after the verdict."""
    path = record_path(repo, bead)
    with _locked(path):
        record = load(repo, bead)
        if "verdict" in record:
            raise RecordError(f"the gate record for {bead} already has its verdict")
        record["rounds"].append(_round(round_, expected_n=len(record["rounds"]) + 1))
        _write(path, record)
    return record


def set_verdict(repo, bead: str, state: str, *, tree_sha: str, head_sha: str, at: str,
                inputs: VerdictInputs | None = None) -> dict:
    """Write the verdict. ``inputs``, when given, is the digest module's
    :class:`VerdictInputs` for this same ``tree_sha``; nothing else may
    supply a verdict's inputs or ``input_digest``."""
    with _locked(record_path(repo, bead)):
        return _set_verdict(repo, bead, state, tree_sha=tree_sha, head_sha=head_sha, at=at,
                            inputs=inputs)


def _set_verdict(repo, bead, state, *, tree_sha, head_sha, at, inputs):
    record = load(repo, bead)
    if "verdict" in record:
        raise RecordError(f"the gate record for {bead} already has its verdict")
    if state not in STATES:
        raise RecordError(f"verdict state {state!r} is not one of {', '.join(STATES)}")
    _object_id("tree_sha", tree_sha)
    _object_id("head_sha", head_sha)
    _text("at", at)
    verdict = {"state": state, "tree_sha": tree_sha, "head_sha": head_sha, "at": at}
    if inputs is not None:
        if not isinstance(inputs, VerdictInputs):
            raise RecordError("a verdict's inputs come from gate.digest.verdict_inputs only")
        if inputs.tree_sha != tree_sha:
            raise RecordError("the verdict inputs were digested for a different tree_sha")
        recorded = dict(inputs.inputs)
        if not all(isinstance(k, str) and isinstance(v, str) and DIGEST_FORM.fullmatch(v)
                   for k, v in recorded.items()):
            raise RecordError("a verdict input is not a git: or sha256: digest")
        # Recomputed, not trusted: the digest written is the one these inputs
        # and this tree give.
        if inputs.input_digest != input_digest_of(tree_sha, recorded):
            raise RecordError("the verdict's input_digest does not match its inputs and tree_sha")
        verdict["inputs"] = recorded
        verdict["input_digest"] = inputs.input_digest
    record["verdict"] = verdict
    _write(record_path(repo, bead), record)
    return record


@dataclass(frozen=True)
class Refusal:
    """Why the verdict check refused: the message names the state or the
    mismatch."""

    reason: str

    def __str__(self) -> str:
        return self.reason


def check_verdict(repo, bead: str) -> Refusal | None:
    """None when the bead's verdict is ``CLEAN`` and ``HEAD^{tree}`` equals
    its ``tree_sha``; otherwise a :class:`Refusal` saying why."""
    try:
        record = load(repo, bead)
    except RecordError as error:
        return Refusal(str(error))
    verdict = record.get("verdict")
    if not isinstance(verdict, dict):
        return Refusal(f"the gate record for {bead} has no verdict yet")
    state = verdict.get("state")
    if state != "CLEAN":
        return Refusal(f"the gate's verdict for {bead} is {state!r}, not CLEAN")
    try:
        tree = git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{tree}",
                   ok=(0, 1, 128)).decode("ascii", "replace").strip()
    except GitGuardError as error:
        return Refusal(f"the current tree cannot be read: {error}")
    if not _OBJECT_ID.fullmatch(tree):
        return Refusal("the current tree cannot be read: HEAD names no commit")
    recorded = verdict.get("tree_sha")
    if tree != recorded:
        return Refusal(f"the tree has changed since the gate ran for {bead}: "
                       f"HEAD^{{tree}} is {tree}, the verdict is for {recorded}")
    return None


# --- validation and writing -----------------------------------------------------

def _object_id(name: str, value) -> None:
    if not (isinstance(value, str) and _OBJECT_ID.fullmatch(value)):
        raise RecordError(f"{name} must be a full hex object id")


def _text(name: str, value) -> None:
    if not (isinstance(value, str) and value.strip()):
        raise RecordError(f"{name} must be non-empty text")


def _round(raw, *, expected_n: int) -> dict:
    if not isinstance(raw, dict):
        raise RecordError("a round must be an object")
    missing = [k for k in _ROUND_REQUIRED if k not in raw]
    if missing:
        raise RecordError(f"round is missing {', '.join(missing)}")
    if type(raw["n"]) is not int or raw["n"] != expected_n:
        raise RecordError(f"round n must be {expected_n}, the next round")
    if raw["kind"] not in KINDS:
        raise RecordError(f"round kind {raw['kind']!r} is not one of {', '.join(KINDS)}")
    _object_id("round head", raw["head"])
    _text("round started", raw["started"])
    _text("round ended", raw["ended"])
    if not isinstance(raw["lenses"], dict):
        raise RecordError("round lenses must map a lens to its entry")
    kept = {k: copy.deepcopy(raw[k]) for k in ROUND_KEYS if k in raw}
    kept["lenses"] = {name: _lens_entry(name, entry) for name, entry in raw["lenses"].items()}
    if "preflight" in raw:
        if raw["kind"] != "preflight":
            raise RecordError(f"only a preflight round carries preflight, not a {raw['kind']} round")
        kept["preflight"] = _preflight(raw["preflight"])
    return kept


def _preflight(raw) -> dict:
    """``{"steps": [...]}``, each step exactly PREFLIGHT_STEP_KEYS, checked."""
    if not isinstance(raw, dict) or set(raw) != {"steps"} or not isinstance(raw["steps"], list):
        raise RecordError("preflight must be {\"steps\": [...]}")
    steps = []
    for step in raw["steps"]:
        if not isinstance(step, dict) or set(step) != set(PREFLIGHT_STEP_KEYS):
            raise RecordError(f"a preflight step has exactly {', '.join(PREFLIGHT_STEP_KEYS)}")
        _text("preflight step name", step["name"])
        if not (isinstance(step["argv"], list) and step["argv"]
                and all(isinstance(a, str) for a in step["argv"])):
            raise RecordError("a preflight step's argv is a non-empty list of strings")
        if step["exit"] is not None and type(step["exit"]) is not int:
            raise RecordError("a preflight step's exit is an integer, or None when it has none")
        if type(step["duration_s"]) not in (int, float) or not step["duration_s"] >= 0 \
                or step["duration_s"] == float("inf"):
            raise RecordError("a preflight step's duration_s is a number of seconds, not negative")
        if not isinstance(step["output_tail"], str) \
                or len(step["output_tail"]) > PREFLIGHT_TAIL_CHARS:
            raise RecordError(f"a preflight step's output_tail is text of at most "
                              f"{PREFLIGHT_TAIL_CHARS} characters")
        if type(step["output_bytes"]) is not int or step["output_bytes"] < 0:
            raise RecordError("a preflight step's output_bytes is a count of bytes")
        steps.append(copy.deepcopy(step))
    return {"steps": steps}


def _lens_entry(name, entry) -> dict:
    if not isinstance(name, str) or not isinstance(entry, dict):
        raise RecordError("a lens entry must be an object under its lens name")
    kept = {k: copy.deepcopy(entry[k]) for k in LENS_KEYS if k in entry}
    for key in _FINDING_LISTS:
        if key in kept:
            if not isinstance(kept[key], list) or not all(isinstance(f, dict) for f in kept[key]):
                raise RecordError(f"lens {name}: {key} must be a list of findings")
            kept[key] = [{k: f[k] for k in FINDING_KEYS if k in f} for f in kept[key]]
    return kept


def _refuse_constant(name: str):
    raise ValueError(f"{name} is not a JSON number")


@contextlib.contextmanager
def _locked(path: Path):
    """An exclusive flock on ``record.lock`` beside ``path``, held for one
    read, change and write; released when the block ends or the process
    dies."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Closed in the finally below, after the lock it carries is released.
        handle = path.with_name(LOCK_NAME).open("a")
    except OSError as error:
        raise RecordError(f"the gate record's lock cannot be taken: {error}") from error
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        handle.close()


def _write(path: Path, record: dict) -> None:
    """The whole record, atomically: a temporary file beside ``path`` with a
    name no other writer, thread or process, can share, fsynced, renamed over
    it, then the directory fsynced (best effort). A failure before the
    rename is a RecordError and leaves the record on disk as it was."""
    try:
        text = json.dumps(record, sort_keys=True, indent=2, ensure_ascii=False,
                          allow_nan=False) + "\n"
    except (TypeError, ValueError) as error:
        raise RecordError(f"the record cannot be written as JSON: {error}") from error
    scratch = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
        scratch = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(scratch, path)
        scratch = None
    except OSError as error:
        raise RecordError(f"the gate record cannot be written at {path}: {error}") from error
    finally:
        if scratch is not None:
            scratch.unlink(missing_ok=True)
    _fsync_directory(path.parent)


def _fsync_directory(directory: Path) -> None:
    """Make the rename durable where the file system allows it. Best effort:
    the record has already been replaced, so a file system that refuses to
    fsync a directory (EINVAL) or fails it must not report the write as
    failed. The previous complete record or this one survives either way."""
    try:
        handle = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)
