"""The replay corpus's intake, publication check, escapes and the R5-R58
tripwire's selection (cm-8ap.12; spec v1.21 R5-R58, §11 "Replay corpus" and
"Publication rule")."""

from __future__ import annotations

import json
import shutil

import pytest

from curamoir.gate.corpus import (
    TRIPWIRE_MAX_BYTES,
    CorpusError,
    corpus_root,
    escapes,
    first_review_blocking,
    load_corpus,
    load_entry,
    tripwire_entries,
)
from tests.corpus_fixtures import first_round, write_entry
from tests.repo_root import REPO_ROOT

REAL = corpus_root(REPO_ROOT)
#: An entry whose recorded rounds carry findings (so every planting site exists).
SAMPLE = "opensrm-z1kq"


def test_every_delivered_entry_loads():
    entries = load_corpus(REAL)
    assert len(entries) == 134
    assert all(e.name == e.meta["entry"] == e.path.name for e in entries)
    assert [e.name for e in entries] == sorted(e.name for e in entries)


def test_the_two_escapes_are_tagged():
    assert [e.name for e in escapes(load_corpus(REAL))] == [
        "opensrm-ih0v-nthlayer-common", "opensrm-oh27"]


def _plant_meta(m, r):
    m["notes"] = "a ruling"


def _plant_session(m, r):
    m["session_id"] = "abc"


def _plant_rulings(m, r):
    r["rulings"] = ["x"]


def _plant_round(m, r):
    r["rounds"][0]["preflight_output"] = "log"


def _plant_finding(m, r):
    next(rd for rd in r["rounds"] if rd["findings"])["findings"][0]["session"] = "s"


def _plant_bundle(m, r):
    m["bundle"]["url"] = "https://example.invalid/x"


def _plant_round_counts(m, r):
    r["rounds"][0]["counts"]["note"] = 1


@pytest.mark.parametrize("plant, file, key", [
    (_plant_meta, "meta.json", "notes"),
    (_plant_session, "meta.json", "session_id"),
    (_plant_rulings, "recorded.json", "rulings"),
    (_plant_round, "recorded.json", "preflight_output"),
    (_plant_finding, "recorded.json", "session"),
    (_plant_bundle, "meta.json", "url"),
    (_plant_round_counts, "recorded.json", "note"),
])
def test_a_planted_key_is_refused(tmp_path, plant, file, key):
    entry = tmp_path / SAMPLE
    shutil.copytree(REAL / SAMPLE, entry)
    meta = json.loads((entry / "meta.json").read_text())
    recorded = json.loads((entry / "recorded.json").read_text())
    plant(meta, recorded)
    (entry / "meta.json").write_text(json.dumps(meta))
    (entry / "recorded.json").write_text(json.dumps(recorded))
    with pytest.raises(CorpusError, match=f"{SAMPLE}.*{file}.*{key}"):
        load_entry(entry)


#: opensrm-oh27 is a real escape: its recorded.json carries an escaped list.
ESCAPED = "opensrm-oh27"


def _a_real_finding(r):
    """A copy of the entry's first recorded finding, as a round holds it."""
    return dict(next(rd for rd in r["rounds"] if rd["findings"])["findings"][0])


@pytest.mark.parametrize("sample, plant, file, key", [
    (SAMPLE, lambda m, r: m["counts"]["correctness"][0].update(session_id="abc"),
     "meta.json", "session_id"),
    (SAMPLE, lambda m, r: m["baseline"]["correctness"].update(session_id="abc"),
     "meta.json", "session_id"),
    (SAMPLE, lambda m, r: r.update(cross_repo_findings=[{**_a_real_finding(r),
                                                         "session_id": "abc"}]),
     "recorded.json", "session_id"),
    (ESCAPED, lambda m, r: r["escaped"][0].update(session_id="abc"),
     "recorded.json", "session_id"),
])
def test_a_planted_key_under_counts_baseline_or_a_finding_list_is_refused(
        tmp_path, sample, plant, file, key):
    entry = tmp_path / sample
    shutil.copytree(REAL / sample, entry)
    meta = json.loads((entry / "meta.json").read_text())
    recorded = json.loads((entry / "recorded.json").read_text())
    plant(meta, recorded)
    (entry / "meta.json").write_text(json.dumps(meta))
    (entry / "recorded.json").write_text(json.dumps(recorded))
    with pytest.raises(CorpusError, match=rf"{sample}.*{file.replace('.', '[.]')}.*{key}"):
        load_entry(entry)


def test_a_real_finding_in_cross_repo_findings_is_accepted(tmp_path):
    # The planted case above is refused for its key, not for the list itself.
    entry = tmp_path / SAMPLE
    shutil.copytree(REAL / SAMPLE, entry)
    recorded = json.loads((entry / "recorded.json").read_text())
    recorded["cross_repo_findings"] = [_a_real_finding(recorded)]
    (entry / "recorded.json").write_text(json.dumps(recorded))
    assert load_entry(entry).recorded["cross_repo_findings"] == [_a_real_finding(recorded)]


def test_corpus_v2_keys_are_accepted(tmp_path):
    entry = tmp_path / SAMPLE
    shutil.copytree(REAL / SAMPLE, entry)
    recorded = json.loads((entry / "recorded.json").read_text())
    recorded["rounds"][0]["reviewed_at"] = "2026-12-01T00:00:00Z"
    next(rd for rd in recorded["rounds"] if rd["findings"])["findings"][0][
        "path_changed_since_head"] = False
    (entry / "recorded.json").write_text(json.dumps(recorded))
    assert load_entry(entry).name == SAMPLE


def test_an_unexpected_file_is_refused(tmp_path):
    entry = write_entry(tmp_path, "e1")
    (entry / "notes.txt").write_text("session log")
    with pytest.raises(CorpusError, match=r"e1.*notes\.txt"):
        load_entry(entry)


def test_a_missing_required_file_is_refused(tmp_path):
    entry = write_entry(tmp_path, "e1")
    (entry / "diff.patch").unlink()
    with pytest.raises(CorpusError, match=r"e1.*diff\.patch"):
        load_entry(entry)


def test_an_entry_file_that_is_a_symlink_is_refused(tmp_path):
    entry = write_entry(tmp_path / "c", "e1")
    elsewhere = tmp_path / "elsewhere.patch"
    elsewhere.write_bytes((entry / "diff.patch").read_bytes())
    (entry / "diff.patch").unlink()
    (entry / "diff.patch").symlink_to(elsewhere)
    with pytest.raises(CorpusError, match=r"e1: diff\.patch must be a regular file"):
        load_entry(entry)


def test_a_brief_that_is_not_utf8_is_refused(tmp_path):
    entry = write_entry(tmp_path, "e1", brief=b"the brief \xff\xfe\n")
    with pytest.raises(CorpusError, match=r"e1: brief\.md is not UTF-8"):
        load_entry(entry)


def test_an_entry_named_unlike_its_directory_is_refused(tmp_path):
    entry = write_entry(tmp_path, "e1", meta_extra={"entry": "e2"})
    with pytest.raises(CorpusError, match=r"e1.*meta\.json.*e2"):
        load_entry(entry)


def test_a_malformed_finding_is_refused_naming_the_entry(tmp_path):
    rounds = [first_round("correctness", "SEVERE")]
    entry = write_entry(tmp_path, "e1", rounds=rounds)
    with pytest.raises(CorpusError, match=r"e1.*recorded\.json"):
        load_entry(entry)


def test_a_stray_file_in_the_corpus_root_is_refused(tmp_path):
    write_entry(tmp_path, "e1")
    (tmp_path / "bundles.json").write_text("{}")
    assert [e.name for e in load_corpus(tmp_path)] == ["e1"]
    (tmp_path / "README").write_text("x")
    with pytest.raises(CorpusError, match="README"):
        load_corpus(tmp_path)


def test_the_tripwire_takes_the_five_v1_21_names():
    assert [e.name for e in tripwire_entries(load_corpus(REAL))] == [
        "opensrm-wo62-4-19", "opensrm-7zpz-core", "opensrm-iiay", "opensrm-z1kq",
        "opensrm-dww5-checkpointA"]


def test_tripwire_size_limit_is_inclusive_and_counts_the_brief(tmp_path):
    rounds = [first_round("correctness", "CRITICAL")]
    write_entry(tmp_path, "fits", rounds=rounds, diff=b"x" * TRIPWIRE_MAX_BYTES, brief=None)
    write_entry(tmp_path, "over", rounds=rounds, diff=b"x" * 65000, brief=b"y" * 600)
    picked = tripwire_entries(load_corpus(tmp_path))
    assert [e.name for e in picked] == ["fits"]
    assert picked[0].size_bytes == TRIPWIRE_MAX_BYTES


def test_tripwire_ties_go_by_name_and_counts_only_is_never_taken(tmp_path):
    one = [first_round("provenance", "IMPORTANT")]
    for name in ("e-c", "e-a", "e-b"):
        write_entry(tmp_path, name, rounds=one)
    write_entry(tmp_path, "e-0", rounds=[first_round("edge_cases", "CRITICAL", "CRITICAL")],
                fidelity="counts_only")
    write_entry(tmp_path, "e-z", rounds=[first_round("clarity", "IMPORTANT", "IMPORTANT")])
    for name in ("e-d", "e-e"):
        write_entry(tmp_path, name, rounds=[])
    assert [e.name for e in tripwire_entries(load_corpus(tmp_path))] == [
        "e-z", "e-a", "e-b", "e-c", "e-d"]


def test_later_iterations_and_minor_findings_do_not_score(tmp_path):
    write_entry(tmp_path, "a-late", rounds=[
        first_round("correctness", "MINOR", "MINOR"),
        first_round("correctness", "CRITICAL", "CRITICAL", iteration=2),
        first_round("excellence", "IMPORTANT", "IMPORTANT")])
    write_entry(tmp_path, "b-one", rounds=[first_round("edge_cases", "IMPORTANT")])
    entries = load_corpus(tmp_path)
    assert [e.name for e in tripwire_entries(entries)] == ["b-one", "a-late"]
    assert first_review_blocking(entries[0]) == {
        "correctness": [], "edge_cases": [], "provenance": [], "clarity": []}
    assert [f["severity"] for f in first_review_blocking(entries[1])["edge_cases"]] == [
        "IMPORTANT"]


@pytest.mark.parametrize("extra, what", [
    ({"counts": ["x"]}, "counts"), ({"baseline": ["x"]}, "baseline"),
    ({"counts": {"correctness": "x"}}, "counts"), ({"roster": ["x"]}, "roster"),
    ({"bundle": {"sha256": "0" * 64}}, "bundle"), ({"bundle": {"repo": "demo"}}, "bundle"),
    ({"bundle": {"repo": 3, "sha256": "0" * 64}}, "bundle"),
])
def test_a_malformed_meta_shape_is_refused_by_name(tmp_path, extra, what):
    entry = write_entry(tmp_path, "e1", meta_extra=extra)
    with pytest.raises(CorpusError, match=rf"e1.*meta\.json.*{what}"):
        load_entry(entry)


@pytest.mark.parametrize("file, plant, where", [
    ("meta.json", lambda m, r: m.update(unavailable={"session_id": "s"}), "unavailable"),
    ("meta.json", lambda m, r: m.update(record_repos=[{"notes": "n"}]), "record_repos"),
    ("meta.json", lambda m, r: m["roster"].update(passes=[{"rulings": "r"}]), "passes"),
    ("meta.json", lambda m, r: m.update(lens_order=[*m["lens_order"], {"notes": "n"}]),
     "lens_order"),
    ("meta.json", lambda m, r: next(iter(m["baseline"].values())).update(steps={"notes": 1}),
     "steps"),
    ("meta.json", lambda m, r: m["counts"].update({"session notes": []}), "session notes"),
    ("meta.json", lambda m, r: m["baseline"].update({"notes": {}}), "notes"),
    ("recorded.json", lambda m, r: r.update(iterations={"session_id": 1}), "session_id"),
    ("recorded.json", lambda m, r: next(iter(r["iterations"].values())) is not None
     and r["iterations"].update({next(iter(r["iterations"])): {"notes": 1}}), "iterations"),
    ("recorded.json", lambda m, r: next(rd for rd in r["rounds"] if rd["findings"])[
        "findings"][0].update(derived_from={"session": "s"}), "derived_from"),
    ("recorded.json", lambda m, r: r["rounds"][0].update(recorded_iteration={"notes": 1}),
     "recorded_iteration"),
])
def test_a_key_nested_under_a_value_is_refused(tmp_path, file, plant, where):
    entry = tmp_path / SAMPLE
    shutil.copytree(REAL / SAMPLE, entry)
    meta = json.loads((entry / "meta.json").read_text())
    recorded = json.loads((entry / "recorded.json").read_text())
    plant(meta, recorded)
    (entry / "meta.json").write_text(json.dumps(meta))
    (entry / "recorded.json").write_text(json.dumps(recorded))
    with pytest.raises(CorpusError, match=rf"{SAMPLE}.*{file.replace('.', '[.]')}.*{where}"):
        load_entry(entry)
