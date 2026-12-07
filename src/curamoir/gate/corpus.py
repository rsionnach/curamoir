"""The replay corpus: intake, the publication check, escapes and the R5-R58
tripwire's selection (cm-8ap.12; spec v1.21 R5-R58, §11 "Replay corpus" and
"Publication rule").

The corpus is NthLayer's ``fixtures/r5-replay/``: one directory per entry,
holding ``meta.json``, ``recorded.json``, ``diff.patch`` and ``brief.md``,
plus ``bundles.json`` at the top (read by ``gate.bundles``).

**The publication rule** (settled 2026-11-07): an entry carries public
repository content and reviewer findings only, never free-text notes, rulings
or session fields from the source gate record. It is enforced as allow-lists
(Rob's ruling D5): every key at every level is one the corpus contract names,
and any other key refuses the entry, naming the entry, the file and the key.
A deny-list would pass the next field nobody thought of. Keys alone are not
enough: a key could sit one level down, inside a value. So every value the
check does not walk as one of the objects above must be a scalar or a list of
scalars (``_plain``), and the three maps keyed by lens (``counts`` and
``baseline`` in meta, ``iterations`` in recorded) take only names from that
file's ``lens_order``. The lists are the
corpus-v1 inventory plus the corpus-v2 additions the spec names
(``reviewed_at`` on a round, ``path_changed_since_head`` on a finding) and a
derived entry's ``bullet``.

**The tripwire's five** (R5-R58 v1.21): the ``recorded`` entries with the most
first-review blocking findings (CRITICAL or IMPORTANT, iteration 1, lens one
of correctness, edge cases, provenance, clarity) whose ``diff.patch`` and
``brief.md`` together are at most 64 KiB, ties by entry name ascending. A
size limit rather than a dollar figure, so the set does not move with a
repository's budget.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from curamoir.gate import findings

CORPUS_PARTS = ("fixtures", "r5-replay")
BUNDLES_FILE = "bundles.json"

REQUIRED_FILES = ("meta.json", "recorded.json", "diff.patch")
ENTRY_FILES = (*REQUIRED_FILES, "brief.md")

META_KEYS = frozenset({
    "schema_version", "entry", "bead", "record", "archive", "record_repos", "repo", "part",
    "base", "head", "record_head", "synthetic_base", "synthetic_head", "base_tree", "tree_sha",
    "unavailable", "bundle", "sequential_steps", "record_sequential_steps",
    "bead_sequential_steps", "fidelity", "blocking_findings", "escape", "brief_source",
    "roster", "lens_order", "counts", "baseline",
})
BUNDLE_KEYS = frozenset({"repo", "sha256"})
ROSTER_KEYS = frozenset({"record_version", "passes"})
COUNT_KEYS = frozenset({"critical", "important", "minor"})
BASELINE_KEYS = frozenset({"reviews", "fix_rounds", "findings_first_review", "unattributed",
                           "steps"})
RECORDED_KEYS = frozenset({"schema_version", "entry", "fidelity", "lens_order", "iterations",
                           "rounds", "cross_repo_findings", "escaped"})
ROUND_KEYS = frozenset({"lens", "iteration", "recorded_iteration", "counts", "findings",
                        "reviewed_at"})
FINDING_KEYS = frozenset({
    "lens", "severity", "path", "start_line", "end_line", "claim", "evidence", "fix",
    "fingerprint", "verification_level", "resolves", "regression", "status", "derived_from",
    "extracted_by", "handback_sha256", "fix_commit", "reported_path", "path_in_tree",
    "path_changed_since_head", "bullet",
})
#: An escaped finding also names the commit it escaped at.
ESCAPED_KEYS = FINDING_KEYS | {"at_commit"}

TRIPWIRE_LENSES = ("correctness", "edge_cases", "provenance", "clarity")
TRIPWIRE_MAX_BYTES = 65536
TRIPWIRE_COUNT = 5


class CorpusError(ValueError):
    """An entry, or the corpus, that intake refuses."""


@dataclass(frozen=True)
class Entry:
    name: str
    path: Path
    meta: dict
    recorded: dict
    brief: str | None
    diff_bytes: int
    brief_bytes: int

    @property
    def escape(self) -> bool:
        return self.meta.get("escape") is True

    @property
    def fidelity(self) -> str:
        return self.meta.get("fidelity")

    @property
    def size_bytes(self) -> int:
        return self.diff_bytes + self.brief_bytes


def corpus_root(repo: Path) -> Path:
    return Path(repo).joinpath(*CORPUS_PARTS)


def _keys(value: Any, allowed: frozenset, name: str, file: str, where: str) -> None:
    if not isinstance(value, dict):
        raise CorpusError(f"{name}: {file}: {where} must be an object")
    extra = sorted(set(value) - allowed)
    if extra:
        raise CorpusError(f"{name}: {file}: key {extra[0]!r} at {where} is not allowed "
                          "(publication rule: repository content and reviewer findings only)")


_SCALARS = (str, int, float, bool, type(None))


def _plain(value: Any, name: str, file: str, where: str) -> None:
    """A value the allow-lists do not walk: a scalar, or a list of scalars."""
    items = value if isinstance(value, list) else [value]
    if not all(isinstance(item, _SCALARS) for item in items):
        raise CorpusError(f"{name}: {file}: {where} must be a value or a list of values, "
                          "not an object (publication rule)")


def _plain_fields(value: dict, skip: tuple, name: str, file: str, where: str) -> None:
    for key, item in value.items():
        if key not in skip:
            _plain(item, name, file, f"{where}{key}")


def _lens_map(value: Any, lens_order: Any, name: str, file: str, key: str) -> dict:
    """A map keyed by lens: an object whose keys are all in ``lens_order``."""
    if not isinstance(value, dict):
        raise CorpusError(f"{name}: {file}: {key} must be an object")
    known = set(lens_order) if isinstance(lens_order, list) else set()
    for lens in value:
        if lens not in known:
            raise CorpusError(f"{name}: {file}: {key} key {lens!r} is not in lens_order "
                              "(publication rule)")
    return value


def _check_meta(meta: Any, name: str) -> None:
    file = "meta.json"
    _keys(meta, META_KEYS, name, file, "the top level")
    _plain_fields(meta, ("bundle", "roster", "counts", "baseline"), name, file, "")
    bundle = meta.get("bundle")
    if bundle is not None:
        _keys(bundle, BUNDLE_KEYS, name, file, "bundle")
        for key in sorted(BUNDLE_KEYS):
            if not (isinstance(bundle.get(key), str) and bundle[key]):
                raise CorpusError(f"{name}: {file}: bundle.{key} must be a non-empty string")
    if meta.get("roster") is not None:
        _keys(meta["roster"], ROSTER_KEYS, name, file, "roster")
        _plain_fields(meta["roster"], (), name, file, "roster.")
    lens_order = meta.get("lens_order")
    counts = meta.get("counts")
    for lens, reviews in (_lens_map(counts, lens_order, name, file, "counts")
                          if counts is not None else {}).items():
        if not isinstance(reviews, list):
            raise CorpusError(f"{name}: {file}: counts.{lens} must be a list")
        for i, count in enumerate(reviews):
            _keys(count, COUNT_KEYS, name, file, f"counts.{lens}[{i}]")
            _plain_fields(count, (), name, file, f"counts.{lens}[{i}].")
    baseline = meta.get("baseline")
    for lens, base in (_lens_map(baseline, lens_order, name, file, "baseline")
                       if baseline is not None else {}).items():
        _keys(base, BASELINE_KEYS, name, file, f"baseline.{lens}")
        _plain_fields(base, (), name, file, f"baseline.{lens}.")


def _check_recorded(recorded: Any, name: str) -> None:
    file = "recorded.json"
    _keys(recorded, RECORDED_KEYS, name, file, "the top level")
    _plain_fields(recorded, ("rounds", "cross_repo_findings", "escaped", "iterations"), name,
                  file, "")
    if recorded.get("iterations") is not None:
        iterations = _lens_map(recorded["iterations"], recorded.get("lens_order"), name, file,
                               "iterations")
        _plain_fields(iterations, (), name, file, "iterations.")
    for i, review in enumerate(_list(recorded.get("rounds"), name, file, "rounds")):
        where = f"rounds[{i}]"
        _keys(review, ROUND_KEYS, name, file, where)
        _plain_fields(review, ("counts", "findings"), name, file, f"{where}.")
        if review.get("counts") is not None:
            _keys(review["counts"], COUNT_KEYS, name, file, f"{where}.counts")
            _plain_fields(review["counts"], (), name, file, f"{where}.counts.")
        for j, found in enumerate(_list(review.get("findings"), name, file,
                                        f"{where}.findings")):
            _finding_keys(found, FINDING_KEYS, name, file, f"{where}.findings[{j}]")
    for j, found in enumerate(_list(recorded.get("cross_repo_findings"), name, file,
                                    "cross_repo_findings")):
        _finding_keys(found, FINDING_KEYS, name, file, f"cross_repo_findings[{j}]")
    for j, found in enumerate(_list(recorded.get("escaped"), name, file, "escaped")):
        _finding_keys(found, ESCAPED_KEYS, name, file, f"escaped[{j}]")


def _list(value: Any, name: str, file: str, where: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CorpusError(f"{name}: {file}: {where} must be a list or null")
    return value


def _finding_keys(found: Any, allowed: frozenset, name: str, file: str, where: str) -> None:
    _keys(found, allowed, name, file, where)
    _plain_fields(found, (), name, file, f"{where}.")


def _json(path: Path, name: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as err:
        raise CorpusError(f"{name}: {path.name}: cannot be read as JSON: {err}") from err


def load_entry(path: Path) -> Entry:
    """One entry directory, checked; CorpusError names what is refused."""
    path = Path(path)
    name = path.name
    present = {child.name for child in path.iterdir()}
    for extra in sorted(present - set(ENTRY_FILES)):
        raise CorpusError(f"{name}: {extra} is not an entry file (allowed: "
                          f"{', '.join(ENTRY_FILES)})")
    for required in REQUIRED_FILES:
        if required not in present:
            raise CorpusError(f"{name}: {required} is missing")
    for file in present:
        if not (path / file).is_file() or (path / file).is_symlink():
            raise CorpusError(f"{name}: {file} must be a regular file")
    meta = _json(path / "meta.json", name)
    _check_meta(meta, name)
    if meta.get("entry") != name:
        raise CorpusError(f"{name}: meta.json: entry {meta.get('entry')!r} does not match "
                          "its directory")
    recorded = _json(path / "recorded.json", name)
    _check_recorded(recorded, name)
    try:
        findings.load_recorded(recorded)
    except findings.ReportError as err:
        raise CorpusError(f"{name}: recorded.json: {err}") from err
    diff_bytes = (path / "diff.patch").stat().st_size
    brief = brief_bytes = None
    if "brief.md" in present:
        raw = (path / "brief.md").read_bytes()
        try:
            brief = raw.decode("utf-8")
        except UnicodeDecodeError as err:
            raise CorpusError(f"{name}: brief.md is not UTF-8: {err}") from err
        brief_bytes = len(raw)
    return Entry(name=name, path=path, meta=meta, recorded=recorded, brief=brief,
                 diff_bytes=diff_bytes, brief_bytes=brief_bytes or 0)


def load_corpus(root: Path) -> list[Entry]:
    """Every entry under ``root``, sorted by name; ``bundles.json`` is the
    only file allowed beside the entry directories."""
    root = Path(root)
    entries = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.name == BUNDLES_FILE and child.is_file() and not child.is_symlink():
            continue
        if not child.is_dir() or child.is_symlink():
            raise CorpusError(f"{child.name}: not an entry directory (the corpus holds entry "
                              f"directories and {BUNDLES_FILE} only)")
        entries.append(load_entry(child))
    return entries


def escapes(entries: list[Entry]) -> list[Entry]:
    return [e for e in entries if e.escape]


def first_review_blocking(entry: Entry) -> dict[str, list[dict]]:
    """Lens -> the CRITICAL and IMPORTANT findings of its first review, for
    each of the tripwire's lenses (lens names as recorded: ``edge_cases``)."""
    out: dict[str, list[dict]] = {lens: [] for lens in TRIPWIRE_LENSES}
    for review in entry.recorded.get("rounds") or []:
        if review.get("iteration") != 1 or review.get("lens") not in out:
            continue
        out[review["lens"]].extend(f for f in review.get("findings") or []
                                   if f.get("severity") in findings.BLOCKING)
    return out


def _score(entry: Entry) -> int:
    return sum(len(found) for found in first_review_blocking(entry).values())


def tripwire_entries(entries: list[Entry]) -> list[Entry]:
    """R5-R58's five: recorded entries within the size limit, most
    first-review blocking findings first, ties by name ascending."""
    eligible = [e for e in entries
                if e.fidelity == "recorded" and e.size_bytes <= TRIPWIRE_MAX_BYTES]
    eligible.sort(key=lambda e: (-_score(e), e.name))
    return eligible[:TRIPWIRE_COUNT]
