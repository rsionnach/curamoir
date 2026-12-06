"""Synthetic replay-corpus entries for the corpus, bundle and replay tests.

Built from scratch, never trimmed from a real record (the publication rule:
a corpus entry holds public repository content and reviewer findings only).
"""

from __future__ import annotations

import json
from pathlib import Path

BLANK_SHA = "0" * 40


def finding(lens: str, severity: str = "IMPORTANT", claim: str = "a claim",
            path: str | None = "src/a.py", start: int | None = 1, end: int | None = 2) -> dict:
    return {"lens": lens, "severity": severity, "path": path, "start_line": start,
            "end_line": end, "claim": claim, "evidence": "seen", "fix": None,
            "fingerprint": None, "status": None}


def write_entry(root: Path, name: str, *, rounds: list | None = None,
                fidelity: str = "recorded", diff: bytes = b"diff --git a/x b/x\n",
                brief: bytes | None = b"the brief\n", escape: bool = False,
                meta_extra: dict | None = None) -> Path:
    """One entry directory with the four files; ``rounds`` is recorded.json's."""
    entry = root / name
    entry.mkdir(parents=True)
    meta = {
        "schema_version": 1, "entry": name, "bead": name, "record": name,
        "repo": "demo", "part": None, "base": BLANK_SHA, "head": BLANK_SHA,
        "synthetic_base": BLANK_SHA, "synthetic_head": BLANK_SHA,
        "base_tree": BLANK_SHA, "tree_sha": BLANK_SHA, "unavailable": None,
        "bundle": {"repo": "demo", "sha256": "0" * 64},
        "fidelity": fidelity, "blocking_findings": 0, "escape": escape,
    }
    meta.update(meta_extra or {})
    recorded = {"schema_version": 1, "entry": name, "fidelity": fidelity,
                "rounds": rounds if rounds is not None else [],
                "cross_repo_findings": [], "escaped": None}
    (entry / "meta.json").write_text(json.dumps(meta))
    (entry / "recorded.json").write_text(json.dumps(recorded))
    (entry / "diff.patch").write_bytes(diff)
    if brief is not None:
        (entry / "brief.md").write_bytes(brief)
    return entry


def first_round(lens: str, *severities: str, iteration: int = 1) -> dict:
    return {"lens": lens, "iteration": iteration, "recorded_iteration": None,
            "findings": [finding(lens, s, claim=f"claim {i}") for i, s in enumerate(severities)]}
