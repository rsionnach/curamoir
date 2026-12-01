"""The R5 gate's lens files and their loader (cm-8ap.29, spec R5-R2, R5-R55).

The four shipped files are loaded and checked against the values the plan
documents; each refusal is shown with a planted copy of a shipped file, so a
refusal is the one edit made and not some other fault of a hand-written file.
The installed layout carries the lenses too: tests/plugin/test_installed_package.py
builds a wheel and compares them byte for byte.
"""

import dataclasses
import re

import pytest

from curamoir import plugin_files
from curamoir.gate import lenses
from tests.repo_root import REPO_ROOT

# The four round-1 lenses (R5-R2): the minimum the parametrised tests below
# run over, so an emptied LENS_NAMES fails here rather than skipping them.
assert len(lenses.LENS_NAMES) == 4

DOCUMENTED = {
    "correctness": (True, "deep", True),
    "edge_cases": (True, "deep", True),
    "provenance": (False, "deep", True),
    "clarity": (False, "cheap", False),
}


def plant(tmp_path, name, edit=lambda text: text, filename=None):
    """A copy of the shipped lens file `name`, edited, in tmp_path."""
    text = (REPO_ROOT / "lenses" / f"{name}.md").read_text(encoding="utf-8")
    (tmp_path / (filename or f"{name}.md")).write_text(edit(text), encoding="utf-8")
    return tmp_path


def contract(text):
    return text[text.index(lenses.CONTRACT_HEADING):]


def test_the_lenses_are_the_round_one_set_in_the_contract_spelling():
    assert lenses.LENS_NAMES == ("correctness", "edge_cases", "provenance", "clarity")
    assert plugin_files.LENSES == REPO_ROOT / "lenses"
    assert sorted(p.name for p in plugin_files.LENSES.iterdir()) == sorted(
        f"{name}.md" for name in lenses.LENS_NAMES)


def test_the_shipped_files_load_with_the_documented_header():
    loaded = lenses.load_all()

    assert tuple(loaded) == lenses.LENS_NAMES
    for name, (default, tier, blocking) in DOCUMENTED.items():
        lens = loaded[name]
        assert (lens.name, lens.default, lens.targets, lens.tier, lens.blocking) == (
            name, default, ("code",), tier, blocking)


def test_the_body_is_the_file_without_its_header():
    lens = lenses.load("correctness")
    text = (REPO_ROOT / "lenses" / "correctness.md").read_text(encoding="utf-8")

    assert text.endswith(lens.body)
    assert not lens.body.startswith("---")
    assert "tier:" not in lens.body.split(lenses.CONTRACT_HEADING)[0]
    assert lens.body.startswith("# Correctness Reviewer")


def test_a_lens_is_immutable():
    lens = lenses.load("clarity")

    with pytest.raises(dataclasses.FrozenInstanceError):
        lens.tier = "deep"


@pytest.mark.parametrize("name", lenses.LENS_NAMES)
def test_every_body_has_the_contract_and_the_sections_it_was_promised(name):
    body = lenses.load(name).body

    assert body.count(lenses.CONTRACT_HEADING) == 1
    assert "## Evidence" in body
    assert "## What to Read" in body
    # Provenance has no checklist: its criteria are Part B's questions.
    assert ("## Part B: Provenance judgment" if name == "provenance"
            else "## Your Checklist") in body
    # Rob D1: no verify-mode and no per-target-type sections (cm-8ap.26's).
    assert "verify mode" not in body.lower() and "Re-review" not in body
    assert "supervisor" not in body.lower()
    # The prompt the runner builds states the toolset, not the lens file.
    for tool in ("Bash", "Grep", "Glob"):
        assert tool not in body


def test_the_evidence_guidance_does_not_tell_the_reviewer_unconditionally_to_run_code():
    """Reviewers may have no way to run anything (Rob D2), and the files outlive
    this slice's toolset: an instruction to run, execute, feed or paste is only
    allowed in a sentence that is conditional on being able to."""
    verbs = re.compile(r"\b(run|execute|feed|paste)\b", re.IGNORECASE)
    conditional = re.compile(r"\bwhere you can\b|\bwhere you cannot\b", re.IGNORECASE)
    for name in lenses.LENS_NAMES:
        outside_contract = lenses.load(name).body.split(lenses.CONTRACT_HEADING)[0]
        for sentence in re.split(r"(?<=[.:;])\s+", " ".join(outside_contract.split())):
            if verbs.search(sentence):
                assert conditional.search(sentence), f"{name}: {sentence}"
    for name in ("correctness", "edge_cases"):
        evidence = " ".join(
            lenses.load(name).body.split("## Evidence")[1].split("## Output Format")[0].split())
        assert "Where you can run code, `script` is the strongest level" in evidence
        assert "Where you cannot, `walked`" in evidence
    assert "It still blocks" in lenses.load("correctness").body


def test_the_contract_is_the_same_in_all_four_files_but_for_the_lens_literal():
    seen = {}
    for name in lenses.LENS_NAMES:
        text = contract(lenses.load(name).body)
        assert text.count(f'"{name}"') == 2
        seen[name] = text.replace(f'"{name}"', '"@LENS@"')

    assert len(set(seen.values())) == 1
    assert "Do not set `fingerprint` or `status`" in seen["clarity"]
    assert "#### Not filed" in seen["clarity"]


def test_the_ladder_sentence_of_each_lens_is_in_its_evidence_section_not_the_contract():
    evidence = {name: lenses.load(name).body.split("## Evidence")[1].split("## Output Format")[0]
                for name in lenses.LENS_NAMES}

    assert "UNPROVEN" in evidence["correctness"]
    assert "Where you can run code" in evidence["edge_cases"]
    assert "mutation" in evidence["provenance"]
    assert "advisory" in evidence["clarity"]
    for name in lenses.LENS_NAMES:
        assert "UNPROVEN" not in contract(lenses.load(name).body)


def test_provenance_leaves_the_mechanical_checks_to_the_gate():
    body = lenses.load("provenance").body

    assert "opensrm-oh27" in body and "test_manifest_v2_archetypes.py" in body
    assert "Part B" in body
    assert "A1" not in body and "uv run" not in body and "git checkout" not in body


# --- refusals ----------------------------------------------------------------

def refused(tmp_path, name, match, **plant_arguments):
    with pytest.raises(lenses.LensError, match=match):
        lenses.load(name, plant(tmp_path, name, **plant_arguments))


def test_an_unknown_lens_name_is_refused_before_any_file_is_read(tmp_path):
    for name in ("excellence", "../correctness", ""):
        with pytest.raises(lenses.LensError, match="unknown lens"):
            lenses.load(name, tmp_path)


def test_load_all_refuses_an_unknown_name():
    with pytest.raises(lenses.LensError, match="unknown lens"):
        lenses.load_all(("correctness", "excellence"))


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(lenses.LensError, match="cannot read"):
        lenses.load("correctness", tmp_path)


def test_an_unreadable_file_is_refused(tmp_path):
    (tmp_path / "correctness.md").mkdir()

    with pytest.raises(lenses.LensError, match="cannot read"):
        lenses.load("correctness", tmp_path)


def test_a_file_that_is_not_utf8_is_refused(tmp_path):
    (tmp_path / "correctness.md").write_bytes(b"---\n\xff\xfe\n---\n")

    with pytest.raises(lenses.LensError, match="cannot read"):
        lenses.load("correctness", tmp_path)


def test_no_frontmatter_is_refused(tmp_path):
    refused(tmp_path, "correctness", "does not start",
            edit=lambda text: text.split("---\n", 2)[2])


def test_an_unclosed_frontmatter_is_refused(tmp_path):
    refused(tmp_path, "correctness", "no closing",
            edit=lambda text: text.replace("blocking: true\n---\n", "blocking: true\n"))


@pytest.mark.parametrize("header, match", [("name: [unclosed", "not YAML"),
                                           ("just a string", "not a mapping"),
                                           ("- a\n- list", "not a mapping")])
def test_an_ill_formed_frontmatter_is_refused(tmp_path, header, match):
    refused(tmp_path, "correctness", match,
            edit=lambda text: "---\n" + header + "\n---\n" + contract(text))


def test_a_repeated_key_is_refused(tmp_path):
    refused(tmp_path, "correctness", "header refused",
            edit=lambda text: text.replace("tier: deep\n", "tier: deep\ntier: cheap\n"))


def test_a_header_name_that_is_not_the_files_is_refused(tmp_path):
    refused(tmp_path, "correctness", "not the file's",
            edit=lambda text: text.replace("name: correctness", "name: clarity", 1))


def test_an_unknown_key_is_refused(tmp_path):
    refused(tmp_path, "correctness", "unknown header key.*model",
            edit=lambda text: text.replace("tier: deep\n", "tier: deep\nmodel: x\n"))


@pytest.mark.parametrize("key", ["name", "default", "targets", "tier", "blocking"])
def test_a_missing_key_is_refused(tmp_path, key):
    def drop(text):
        return "\n".join(line for line in text.split("\n") if not line.startswith(f"{key}:"))

    refused(tmp_path, "correctness", f"missing header key.*{key}", edit=drop)


@pytest.mark.parametrize("tier", ["medium", "", "Deep", "[deep]"])
def test_a_tier_that_is_not_deep_or_cheap_is_refused(tmp_path, tier):
    refused(tmp_path, "correctness", "is not one of deep, cheap|must be a tier name",
            edit=lambda text: text.replace("tier: deep", f"tier: {tier}"))


@pytest.mark.parametrize("tier", ["claude-opus-5", "claude-sonnet-5", "gpt-5", "opus", "o3"])
def test_a_tier_that_looks_like_a_model_id_is_refused(tmp_path, tier):
    refused(tmp_path, "correctness", "looks like a model id",
            edit=lambda text: text.replace("tier: deep", f"tier: {tier}"))


@pytest.mark.parametrize("key, value", [("default", "yes please"), ("blocking", "1"),
                                        ("targets", "code"), ("targets", "[]"),
                                        ("targets", "[1]")])
def test_a_value_of_the_wrong_type_is_refused(tmp_path, key, value):
    def swap(text):
        return "\n".join(f"{key}: {value}" if line.startswith(f"{key}:") else line
                         for line in text.split("\n"))

    refused(tmp_path, "correctness", key, edit=swap)


def test_a_file_with_crlf_line_endings_loads(tmp_path):
    plant(tmp_path, "clarity", edit=lambda text: text.replace("\n", "\r\n"))
    assert b"\r\n" in (tmp_path / "clarity.md").read_bytes()

    loaded = lenses.load("clarity", tmp_path)
    assert loaded == lenses.load("clarity")  # the same header fields and the same body


def test_split_makes_crlf_line_endings_lf_itself():
    """_split's own promise (its docstring), not load()'s: Path.read_text
    already turns CRLF into LF, so through load() this normalisation is
    never what a CRLF file depends on; a caller that hands _split text read
    any other way does."""
    text = (REPO_ROOT / "lenses" / "clarity.md").read_text(encoding="utf-8")

    assert lenses._split("clarity", text.replace("\n", "\r\n")) == lenses._split("clarity", text)


def test_a_file_with_no_output_contract_is_refused(tmp_path):
    refused(tmp_path, "correctness", "no `## Output contract`",
            edit=lambda text: text.replace(lenses.CONTRACT_HEADING, "## Something else"))


def test_a_contract_for_another_lens_is_refused(tmp_path):
    refused(tmp_path, "correctness", "names lens 'edge_cases'",
            edit=lambda text: text.replace('"correctness"', '"edge_cases"'))


def test_a_contract_with_one_wrong_lens_literal_is_refused(tmp_path):
    refused(tmp_path, "correctness", "names lens 'clarity'",
            edit=lambda text: text.replace('`lens` is always `"correctness"`',
                                           '`lens` is always `"clarity"`'))


def test_a_contract_that_names_no_lens_is_refused(tmp_path):
    refused(tmp_path, "correctness", "does not name its lens",
            edit=lambda text: text.replace('"lens"', '"kind"').replace(
                "`lens` is always", "`kind` is always"))


def test_a_file_is_loaded_by_name_and_other_files_are_ignored(tmp_path):
    plant(tmp_path, "correctness")
    (tmp_path / "edge_cases.md").write_text("garbage", encoding="utf-8")

    assert lenses.load("correctness", tmp_path).name == "correctness"
    with pytest.raises(lenses.LensError):
        lenses.load_all(("correctness", "edge_cases"), tmp_path)
