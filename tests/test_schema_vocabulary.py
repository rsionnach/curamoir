"""Schema-valid values that silently disabled the thing they configure.

`curamoir.yaml` is documented as editable, so a plausible typo in it is an
ordinary user action — and `/curamoir:doctor` reporting "config: valid" is the
developer's only confirmation. Each value below passed validation and then
turned a feature off with no error anywhere:

- `handoff.keep_history: 2.5` made every handoff write raise, which the hooks
  swallow, so handoffs stopped for good and the only symptom was a `status`
  age that kept growing. `-1` deleted the entire archive including the entry
  just written.
- `cadence.brief: nonsense` disabled the documented `weekly` mode. Everything
  else with a fixed vocabulary — `modules.strategy`, `filing.beads`,
  `budget.on_ceiling`, `rules.matcher` — is already a tuple; this one was a
  bare STRING.
"""

import pytest

from curamoir.config import ConfigError, load_config


@pytest.mark.parametrize("value", [2.5, -1, 10.5, True])
def test_a_non_integer_keep_history_is_rejected(value):
    with pytest.raises(ConfigError) as caught:
        load_config({"handoff": {"keep_history": value}})

    assert "handoff.keep_history" in str(caught.value)


@pytest.mark.parametrize("value", ["nonsense", "Weekly", ""])
def test_an_unknown_brief_cadence_is_rejected(value):
    with pytest.raises(ConfigError) as caught:
        load_config({"cadence": {"brief": value}})

    assert "cadence.brief" in str(caught.value)


@pytest.mark.parametrize("value", ["", "   ", 3, " curamoir/ ", " curamoir/", "curamoir/\t"])
def test_an_empty_or_padded_branch_prefix_is_rejected(value):
    """cm-fkd.10: `""` made the open-PR cap count every open PR as cúramóir's,
    and the sweep's decision refuse the prefix outright; a padded prefix
    matches none of cúramóir's branches."""
    with pytest.raises(ConfigError) as caught:
        load_config({"guardrails": {"branch_prefix": value}})

    assert "guardrails.branch_prefix" in str(caught.value)


def test_a_configured_branch_prefix_is_accepted():
    assert load_config({"guardrails": {"branch_prefix": "bot/"}})["guardrails"][
        "branch_prefix"] == "bot/"


def test_the_documented_cadences_are_accepted():
    """The vocabulary must not be so tight it rejects what the template ships."""
    for value in ("on_return", "weekly"):
        assert load_config({"cadence": {"brief": value}})["cadence"]["brief"] == value


def test_a_whole_handoff_cycle_survives_a_zero_keep_history(tmp_path):
    """`0` is a legitimate "do not keep an archive", not an error."""
    from curamoir.handoff import write_handoff
    from curamoir.scaffold import init_repo

    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    init_repo(tmp_path)
    assert write_handoff(tmp_path, note="one", keep_history=0) is not None
    assert write_handoff(tmp_path, note="two", keep_history=0) is not None


#: Every key that COUNTS something. The finiteness rule generalised by type and
#: the non-negativity rule by name suffix, so these thirteen still accepted a
#: negative and a fraction — `sweep.max_open_prs: -1` makes the PR cap refuse
#: every job, because `len(ours) < -1` is never true.
COUNT_KEYS = [
    ("review", "modules_per_run"),
    ("review", "random_extra"),
    ("sweep", "max_open_prs"),
    ("sweep", "max_files_per_pr"),
    ("sweep", "test_timeout_seconds"),
    ("sweep", "max_test_runs"),
    ("promotion", "fix_threshold"),
    ("promotion", "window_days"),
    ("filing", "max_per_run"),
    ("handoff", "session_start_token_budget"),
    ("handoff", "brief_threshold_days"),
]


@pytest.mark.parametrize("section, key", COUNT_KEYS)
@pytest.mark.parametrize("value", [-1, 2.5, True])
def test_a_count_key_rejects_what_cannot_be_a_count(section, key, value):
    with pytest.raises(ConfigError) as caught:
        load_config({section: {key: value}})

    assert f"{section}.{key}" in str(caught.value)


def test_the_shipped_configuration_still_validates():
    """A schema that rejects what the project itself ships is worse than a
    permissive one, because it fails on the first run."""
    from pathlib import Path

    from curamoir.config import DEFAULTS, load_config_text

    assert load_config(DEFAULTS)
    assert load_config_text(Path("templates/curamoir.yaml").read_text(encoding="utf-8"))


# --- the gate's keys (cm-8ap.29) ---------------------------------------------

def test_the_gate_defaults_round_trip():
    from curamoir.config import DEFAULTS

    gate = load_config(DEFAULTS)["gate"]

    assert gate["round0"] == {"steps": {}, "suite": "", "timeout_seconds": 1800,
                              "accepted_skips": []}
    assert gate["test_paths"] == ["tests"] and gate["test_excludes"] == []
    assert {lens: tier["review"] for lens, tier in gate["tiers"].items()} == {
        "correctness": "deep", "edge_cases": "deep", "provenance": "deep", "clarity": "cheap"}
    # max_turns 80 and the gate's own $15 per-run ceiling: Rob, 2026-12-01.
    assert gate["review"] == {"max_turns": 80, "timeout_seconds": 1200}
    assert gate["per_run_ceiling_usd"] == 15
    assert gate["worktrees"] == {"max_parallel": 2}


def test_a_configured_gate_block_is_accepted_and_keeps_the_other_defaults():
    gate = load_config({"gate": {
        "round0": {"steps": {"lint": "uv run curamoir-lint", "ruff": "ruff check 'a b'"},
                   "suite": "python3 -m pytest -q"},
        "tiers": {"clarity": {"review": "deep"}}}})["gate"]

    assert list(gate["round0"]["steps"]) == ["lint", "ruff"]
    assert gate["round0"]["timeout_seconds"] == 1800
    assert gate["tiers"]["clarity"]["review"] == "deep"
    assert gate["tiers"]["correctness"]["review"] == "deep"


def test_accepted_skips_is_a_list_of_strings():
    reasons = ["uv is not installed, so the wheel cannot be built and installed"]
    gate = load_config({"gate": {"round0": {"accepted_skips": reasons}}})["gate"]
    assert gate["round0"]["accepted_skips"] == reasons

    with pytest.raises(ConfigError, match="accepted_skips"):
        load_config({"gate": {"round0": {"accepted_skips": "one reason"}}})


@pytest.mark.parametrize("given, key", [
    ({"round0": {"steps": {"lint": ""}}}, "gate.round0.steps.lint"),
    ({"round0": {"steps": {"lint": "   "}}}, "gate.round0.steps.lint"),
    ({"round0": {"steps": {"lint": 3}}}, "gate.round0.steps.lint"),
    ({"round0": {"steps": {"lint": "echo 'unclosed"}}}, "gate.round0.steps.lint"),
    ({"round0": {"steps": {"suite": "pytest"}}}, "gate.round0.steps.suite"),
    ({"round0": {"steps": {"": "pytest"}}}, "gate.round0.steps"),
    ({"round0": {"steps": ["pytest"]}}, "gate.round0.steps"),
    ({"round0": {"suite": 3}}, "gate.round0.suite"),
    ({"round0": {"timeout_seconds": 0}}, "gate.round0.timeout_seconds"),
    ({"test_paths": "tests"}, "gate.test_paths"),
    ({"test_excludes": [1]}, "gate.test_excludes"),
    ({"tiers": {"clarity": {"review": "none"}}}, "gate.tiers.clarity.review"),
    ({"tiers": {"correctness": {"review": "Deep"}}}, "gate.tiers.correctness.review"),
    ({"tiers": {"excellence": {"review": "deep"}}}, "gate.tiers.excellence"),
    ({"review": {"max_turns": 0}}, "gate.review.max_turns"),
    ({"review": {"timeout_seconds": 1.5}}, "gate.review.timeout_seconds"),
    ({"per_run_ceiling_usd": -1}, "gate.per_run_ceiling_usd"),
    ({"per_run_ceiling_usd": float("nan")}, "gate.per_run_ceiling_usd"),
    ({"per_run_ceiling_usd": "15"}, "gate.per_run_ceiling_usd"),
    ({"per_run_ceiling_usd": True}, "gate.per_run_ceiling_usd"),
])
def test_a_bad_gate_value_is_refused_by_key(given, key):
    with pytest.raises(ConfigError) as caught:
        load_config({"gate": given})

    assert key in str(caught.value)
