"""gate/rounds.py round 1 (cm-8ap.29, R5-R2, R5-R3, R5-R9, E5-R24): the lens
prompts, the budget pre-check, four reviewers at once, the retry, the
deterministic merge and the round for the record.

No test calls a model. Most use a `run_review` stand-in that returns a
ReviewStepRun built from tests/claude_payloads.py's documented shape (values
invented); one goes through the real run_review_step with a stand-in `claude`
script in a git_guard sandbox, as tests/test_review_step.py does.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from curamoir.budget import PriceTable, UnknownModel
from curamoir.fix_step import FixStepRun, ReviewStepRun
from curamoir.gate import findings, lenses, record, rounds
from curamoir.gate.rounds import (
    CHARS_PER_TOKEN,
    MAX_PROMPT_BYTES,
    OUTPUT_ALLOWANCE,
    REVIEW_BRIEF_PATH,
    REVIEW_DIFF_PATH,
    Dispatch,
    estimate_round1,
    review_prompt,
    run_round1,
    write_review_brief,
    write_review_diff,
)
from tests import claude_payloads

HEAD = "a" * 40
BASE = "b" * 40
LENSES = lenses.load_all()
#: Each lens's cap: a share large enough that no retry here runs out of it.
CAPS = dict.fromkeys(lenses.LENS_NAMES, 1.0)
OPTIONS = {"head": HEAD, "n": 1, "runner": None, "timeout": 5, "max_turns": 3, "caps": CAPS}


def finding(lens, severity="IMPORTANT", claim="the loop skips the last item", path="src/a.py",
            start=3, end=5):
    return {"lens": lens, "severity": severity, "path": path, "start_line": start,
            "end_line": end, "claim": claim, "evidence": "walked the loop",
            "verification_level": "walked"}


def report(lens, *items):
    return f"Nothing else to say.\n\nR5-FINDINGS: {json.dumps(list(items))}\n"


def good(lens, *items, seconds=2.31, cost=0.02, usage=None, state=None):
    payload = claude_payloads.success(report(lens, *items), cost=cost, usage=usage)
    payload["duration_ms"] = int(seconds * 1000)
    return ReviewStepRun(FixStepRun(("claude",), 0, json.dumps(payload), "", git_state=state),
                         seconds)


def broken(reason="exit"):
    """A call that crashed and printed no payload: it started, so its cost
    counts as its whole share and it is not retried (rounds.spent_by)."""
    return ReviewStepRun(FixStepRun(("claude",), 1, "", f"boom {reason}"), 0.1)


def crashed(reason="exit", cost=0.02):
    """A call that exited 1 with an error payload that reports its cost
    (claude_payloads.is_error: subtype "success", is_error true, a result).
    An invented shape: no captured CLI output has this combination (the
    2026-12-01 probe's exit 1 was a budget stop, whose payload is
    claude_payloads.real_max_budget). It drives the retry-cap arithmetic;
    malformed() is the real-shaped trigger of a cost-reporting retry.
    Retried with what is left of its share."""
    payload = claude_payloads.is_error(f"boom {reason}", cost=cost)
    return ReviewStepRun(FixStepRun(("claude",), 1, json.dumps(payload), f"boom {reason}"), 0.1)


def malformed(lens, cost=0.02):
    """A real-shaped, finished call (claude_payloads.success, exit 0) whose
    report has no usable R5-FINDINGS line: it reported its cost, so a retry
    gets what is left of the lens's share."""
    payload = claude_payloads.success("I looked and it is fine.", cost=cost)
    return ReviewStepRun(FixStepRun(("claude",), 0, json.dumps(payload), ""), 0.1)


def dispatches(prompts=None):
    return [Dispatch(LENSES[name], f"model-{LENSES[name].tier}", LENSES[name].tier,
                     (prompts or {}).get(name, f"prompt for {name}"))
            for name in lenses.LENS_NAMES]


def lens_of(prompt):
    return prompt.split("for ")[-1]


class Seam:
    """A run_review stand-in: per lens, a list of ReviewStepRuns handed out in
    order (the last repeats). Records each call."""

    def __init__(self, plan, delay=0):
        self.plan, self.delay, self.calls = plan, delay, []
        self.lock = threading.Lock()

    def __call__(self, sandbox, prompt, model, **options):
        name = lens_of(prompt)
        with self.lock:
            self.calls.append((name, model, options))
            nth = sum(1 for c in self.calls if c[0] == name) - 1
        time.sleep(self.delay)
        runs = self.plan[name]
        return runs[min(nth, len(runs) - 1)]

    def count(self, name):
        return sum(1 for c in self.calls if c[0] == name)


def clean_plan():
    return {name: [good(name)] for name in lenses.LENS_NAMES}


def run(seam, **extra):
    return run_round1(None, dispatches(), run_review=seam, **{**OPTIONS, **extra})


# ---- the prompt

def test_the_prompt_names_the_round_the_checkout_the_scope_and_the_diff_file():
    lens = LENSES["correctness"]
    prompt = review_prompt(lens, bead="cm-x.1", base=BASE, head=HEAD,
                           diff_path=REVIEW_DIFF_PATH, brief_path=REVIEW_BRIEF_PATH)

    lines = prompt.split("\n\n")
    assert lines[0] == "Round 1 review of bead cm-x.1, lens correctness."
    assert f"clone of HEAD {HEAD}" in lines[1]
    assert "Read, Grep and Glob only" in lines[1] and "no shell" in lines[1]
    assert "`walked`" in lines[1] and "not on disk" in lines[1]
    assert f"{BASE}..{HEAD}" in lines[2] and "outside the diff" in lines[2]
    assert f"`{REVIEW_DIFF_PATH}`" in lines[3] and "diff in your brief" in lines[3]
    # The brief is named by its file, never embedded (MAX_PROMPT_BYTES).
    assert f"`{REVIEW_BRIEF_PATH}`" in lines[4] and "brief" in lines[4]
    focus = "Focus: correctness only \u2014 do not comment on other dimensions."
    assert prompt.endswith(f"\n\n{focus}\n\n{lens.body}")


def test_the_lens_body_is_last_so_the_contract_ends_the_prompt():
    for lens in LENSES.values():
        prompt = review_prompt(lens, bead="b", base=BASE, head=HEAD, diff_path="d")
        assert prompt.endswith(lens.body)
        assert prompt.rindex("## Output contract") > prompt.index("Focus:")
        assert "The bead's brief" not in prompt


def test_write_review_diff_writes_the_function_context_diff_into_the_clone(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    body = "".join(f"line {i}\n" for i in range(30))
    (repo / "a.txt").write_text(body, encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (repo / "a.txt").write_text(body.replace("line 15\n", "changed\n"), encoding="utf-8")
    git("commit", "-qam", "change")

    path, size = write_review_diff(repo, base, git("rev-parse", "HEAD"))

    written = (repo / path).read_bytes()
    assert path == ".curamoir-review/change.diff" and size == len(written) > 0
    assert b"-line 15" in written and b"+changed" in written
    assert b"\x1b[" not in written


# ---- the budget pre-check

PRICES = PriceTable({"model-deep": {"input": 15.0, "output": 75.0},
                     "model-cheap": {"input": 1.0, "output": 5.0}})


def test_write_review_brief_writes_the_brief_beside_the_diff_in_the_clone(tmp_path):
    text = "Add the limit \u2014 and say why.\n" + "x" * (200 << 10)

    path, size = write_review_brief(tmp_path, text)

    assert path == REVIEW_BRIEF_PATH and path.startswith(".curamoir-review/")
    assert (tmp_path / path).read_text(encoding="utf-8") == text
    assert size == len(text.encode("utf-8"))


# ---- the review files never leave the clone (cm-8ap.29 edge-cases 5cfb3d0e06a82ff4)

@pytest.fixture
def outside(tmp_path):
    """A directory beside the clone holding the files a planted link would
    reach, each ORIGINAL."""
    directory = tmp_path / "outside"
    directory.mkdir()
    for name in (rounds.REVIEW_DIFF_NAME, rounds.REVIEW_BRIEF_NAME):
        (directory / name).write_text("ORIGINAL\n", encoding="utf-8")
    return directory


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """An empty clone directory; the diff writer's git call is stubbed."""
    monkeypatch.setattr(rounds, "git", lambda *args, **kwargs: b"DIFF\n")
    directory = tmp_path / "clone"
    directory.mkdir()
    return directory


def untouched(outside):
    return sorted((p.name, p.read_text(encoding="utf-8")) for p in outside.iterdir()) == [
        (rounds.REVIEW_BRIEF_NAME, "ORIGINAL\n"), (rounds.REVIEW_DIFF_NAME, "ORIGINAL\n")]


def plant(clone, outside, how):
    review = clone / rounds.REVIEW_DIR
    if how == "directory":
        review.mkdir()
    elif how == "file":
        review.write_text("tracked\n", encoding="utf-8")
    elif how == "symlinked directory":
        review.symlink_to(outside, target_is_directory=True)
    elif how == "symlinked files":
        review.mkdir()
        for name in (rounds.REVIEW_DIFF_NAME, rounds.REVIEW_BRIEF_NAME):
            (review / name).symlink_to(outside / name)
    elif how == "plain files":
        review.mkdir()
        for name in (rounds.REVIEW_DIFF_NAME, rounds.REVIEW_BRIEF_NAME):
            (review / name).write_text("tracked\n", encoding="utf-8")


@pytest.mark.parametrize("how", ["directory", "file", "symlinked directory", "symlinked files"])
def test_the_diff_writer_refuses_anything_already_at_the_review_directory(clone, outside, how):
    plant(clone, outside, how)

    with pytest.raises(rounds.ReviewFileError, match="already in the review clone"):
        write_review_diff(clone, BASE, HEAD)

    assert untouched(outside)


@pytest.mark.parametrize("how", ["file", "symlinked directory"])
def test_the_brief_writer_refuses_a_review_directory_that_is_not_a_directory(
        clone, outside, how):
    plant(clone, outside, how)

    with pytest.raises(rounds.ReviewFileError, match="not a directory of its own"):
        write_review_brief(clone, "PLANTED BRIEF\n")

    assert untouched(outside)


@pytest.mark.parametrize("how", ["symlinked files", "plain files"])
def test_the_brief_writer_refuses_a_brief_file_already_there(clone, outside, how):
    plant(clone, outside, how)

    with pytest.raises(rounds.ReviewFileError, match="not overwritten"):
        write_review_brief(clone, "PLANTED BRIEF\n")

    assert untouched(outside)
    planted = clone / REVIEW_BRIEF_PATH
    assert planted.is_symlink() if how == "symlinked files" else \
        planted.read_text(encoding="utf-8") == "tracked\n"


def test_a_clone_path_that_is_a_link_is_refused(clone, outside, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)

    for write in (lambda: write_review_diff(link, BASE, HEAD),
                  lambda: write_review_brief(link, "PLANTED BRIEF\n")):
        with pytest.raises(rounds.ReviewFileError, match="is not a directory"):
            write()

    assert untouched(outside) and not (outside / rounds.REVIEW_DIR).exists()


def test_the_diff_then_the_brief_share_the_fresh_review_directory(clone):
    write_review_diff(clone, BASE, HEAD)
    write_review_brief(clone, "Add the limit.\n")

    review = clone / rounds.REVIEW_DIR
    assert sorted(p.name for p in review.iterdir()) == [rounds.REVIEW_BRIEF_NAME,
                                                        rounds.REVIEW_DIFF_NAME]
    assert (review / rounds.REVIEW_DIFF_NAME).read_bytes() == b"DIFF\n"


def test_a_brief_of_any_size_leaves_the_prompt_under_the_argv_bound():
    """The brief is a file, so a brief over Linux's 128 KiB argument limit
    does not reach the prompt at all."""
    for lens in LENSES.values():
        prompt = review_prompt(lens, bead="b", base=BASE, head=HEAD, diff_path=REVIEW_DIFF_PATH,
                               brief_path=REVIEW_BRIEF_PATH)
        assert len(prompt.encode("utf-8")) <= MAX_PROMPT_BYTES
    assert rounds.oversized_prompt(dispatches()) is None


def test_the_prompt_bound_is_under_linuxs_single_argument_limit():
    assert MAX_PROMPT_BYTES < 128 * 1024


def test_a_prompt_over_the_bound_is_refused_naming_the_lens_and_its_size():
    big = "\u00e9" * (MAX_PROMPT_BYTES // 2 + 1)  # under the bound in characters, over in bytes
    ds = dispatches({"clarity": big})

    refusal = rounds.oversized_prompt(ds)

    size = len(big.encode("utf-8"))
    assert refusal == (f"the reviewer prompt is over the {MAX_PROMPT_BYTES}-byte bound "
                       f"(clarity {size} bytes), so it could not be passed as one argument; "
                       "nothing was dispatched")
    exact = dispatches({"clarity": "x" * MAX_PROMPT_BYTES})
    assert rounds.oversized_prompt(exact) is None


def test_the_estimate_is_priced_from_prompt_bytes_the_diff_and_the_output_allowance():
    assert (CHARS_PER_TOKEN, OUTPUT_ALLOWANCE) == (4, 16000)
    ds = [Dispatch(LENSES["correctness"], "model-deep", "deep", "x" * 1000),
          Dispatch(LENSES["clarity"], "model-cheap", "cheap", "y" * 401)]

    estimate = estimate_round1(ds, 3000, PRICES)

    # correctness: ceil(4000/4) = 1000 in, 16000 out at 15 / 75 per million
    deep = (1000 * 15.0 + 16000 * 75.0) / 1_000_000
    # clarity: ceil(3401/4) = 851 in at 1 / 5
    cheap = (851 * 1.0 + 16000 * 5.0) / 1_000_000
    assert deep == pytest.approx(1.215) and cheap == pytest.approx(0.080851)
    assert estimate.per_lens == {"correctness": pytest.approx(deep), "clarity": pytest.approx(cheap)}
    assert estimate.total_usd == pytest.approx(deep + cheap)


def test_the_estimate_counts_bytes_not_characters():
    one = estimate_round1([Dispatch(LENSES["clarity"], "model-cheap", "cheap", "é" * 400)],
                          0, PRICES, output_allowance_tokens=0)

    assert one.total_usd == pytest.approx(200 * 1.0 / 1_000_000)  # 800 bytes / 4


def test_an_unpriced_model_propagates():
    with pytest.raises(UnknownModel):
        estimate_round1([Dispatch(LENSES["clarity"], "mystery", "cheap", "p")], 0, PRICES)


#: One turn's headroom per lens, as budget.turn_headroom gives it at the
#: shipped prices: claude-opus-5 for the three deep lenses, claude-sonnet-5
#: for clarity.
HEADROOM = {"correctness": 2.30, "edge_cases": 2.30, "provenance": 2.30, "clarity": 0.92}
FOUR = ("correctness", "edge_cases", "provenance", "clarity")


def floors(correctness=0.5, edge_cases=0.4, provenance=0.3, clarity=0.05):
    per_lens = {"correctness": correctness, "edge_cases": edge_cases,
                "provenance": provenance, "clarity": clarity}
    return rounds.RoundEstimate(per_lens, sum(per_lens.values()))


def test_each_lens_gets_an_equal_share_of_what_remains_after_the_headroom():
    """Rob, 2026-12-01: $10.50 less 3 x $2.30 + $0.92 of headroom leaves
    $2.68, so each of the four lenses is capped at $0.67."""
    plan = rounds.plan_caps(floors().per_lens, 10.5, HEADROOM)

    assert plan.refusal is None
    assert plan.caps == dict.fromkeys(FOUR, 0.67)
    assert plan.headroom == HEADROOM and plan.headroom_usd == pytest.approx(7.82)
    assert plan.floors == floors().per_lens and plan.remaining_usd == 10.5


@pytest.mark.parametrize(("remaining", "share"), [
    (10.0, 0.54),      # $2.18 / 4 = $0.545: down, never up to $0.55
    (7.82 + 0.999, 0.24),
    (7.82 + 0.07 * 4, 0.07),  # a float a hair under 7 cents is still 7 cents
    (7.82 + 1.15 * 4, 1.15),
])
def test_shares_are_rounded_down_to_the_cent_so_the_caps_never_pass_the_pool(remaining, share):
    plan = rounds.plan_caps(dict.fromkeys(FOUR, 0.0), remaining, HEADROOM)

    assert plan.caps == dict.fromkeys(FOUR, share)
    assert sum(plan.caps.values()) + plan.headroom_usd <= remaining + 1e-9


def test_cents_down_never_rounds_up():
    assert [rounds.cents_down(x) for x in (0.545, 0.0099, 0.07, 1.15, 2.0, -0.001)] == [
        0.54, 0.0, 0.07, 1.15, 2.0, -0.01]


def test_a_share_equal_to_its_floor_passes_and_one_a_hundredth_of_a_cent_under_is_refused():
    exact = floors(correctness=0.54).per_lens
    assert rounds.plan_caps(exact, 10.0, HEADROOM).refusal is None

    under = floors(correctness=0.5401).per_lens
    assert rounds.plan_caps(under, 10.0, HEADROOM).refusal is not None


def test_a_share_under_its_lenss_floor_refuses_the_round_naming_every_figure():
    plan = rounds.plan_caps(floors(correctness=0.6).per_lens, 10.0, HEADROOM)

    assert plan.refusal == (
        "round 1 may spend $10.00, less $7.82 reserved as one turn's headroom per lens "
        "(correctness $2.3000, edge_cases $2.3000, provenance $2.3000, clarity $0.9200), "
        "which leaves each lens a share of $0.5400; share against floor: "
        "correctness $0.5400 < $0.6000, edge_cases $0.5400 >= $0.4000, "
        "provenance $0.5400 >= $0.3000, clarity $0.5400 >= $0.0500; a share under its "
        "floor cannot pay for the review, so nothing was dispatched")


def test_less_than_the_headroom_remaining_is_refused_and_no_figure_is_negative():
    plan = rounds.plan_caps(floors().per_lens, 5.0, HEADROOM)

    assert plan.refusal is not None and "-" not in plan.refusal
    assert "round 1 may spend $5.00, less $7.82 reserved" in plan.refusal
    assert "each lens a share of $0.0000" in plan.refusal
    assert "clarity $0.0000 < $0.0500" in plan.refusal


def test_a_share_of_zero_is_refused_even_under_a_zero_floor():
    """A call cannot be started with no cap (fix_step.budget_flag_value), so
    a share that is not above $0 refuses the round whatever its floor."""
    plan = rounds.plan_caps(floors(0, 0, 0, 0).per_lens, 7.82 + 0.0399, HEADROOM)

    assert plan.refusal is not None and "share of $0.0000" in plan.refusal


def test_a_month_already_spent_names_why_beside_the_zero():
    why = "month-to-date spend $40.00 is already at or over the $40.00 monthly ceiling"

    plan = rounds.plan_caps(floors().per_lens, 0.0, HEADROOM, exhausted=why)

    assert plan.refusal.startswith(f"round 1 may spend $0.00 ({why}), less $7.82 reserved")


def test_a_floor_under_a_hundredth_of_a_cent_never_reads_as_zero():
    plan = rounds.plan_caps(floors(clarity=0.00004, correctness=2.0).per_lens, 10.0, HEADROOM)

    assert "clarity $0.5400 >= <$0.0001" in plan.refusal
    assert "correctness $0.5400 < $2.0000" in plan.refusal


def test_a_deep_lenss_floor_is_the_measured_cost_of_a_change_this_size():
    """Rob, 2026-12-01: $0.02 per KB of the diff and brief for a deep lens,
    the one real run's ~$4.3 per deep lens on 213 KB; never under its
    one-pass estimate. The cheap lens keeps its one-pass estimate."""
    assert rounds.DEEP_LENS_USD_PER_DIFF_KB == 0.02
    estimate = floors(correctness=0.6, edge_cases=9.0, provenance=0.3, clarity=0.05)

    found = rounds.round1_floors(dispatches(), estimate, 213_000)

    assert found == {"correctness": pytest.approx(4.26), "edge_cases": 9.0,
                     "provenance": pytest.approx(4.26), "clarity": 0.05}
    assert [d.tier for d in dispatches()] == ["deep", "deep", "deep", "cheap"]


def test_a_large_change_is_refused_saying_what_it_needs_per_deep_lens():
    found = rounds.round1_floors(dispatches(), floors(), 213_000)
    needs = rounds.needs_per_deep_lens(found, dispatches())

    plan = rounds.plan_caps(found, 15.0, HEADROOM, needs=needs)

    assert plan.refusal == (
        "round 1 may spend $15.00, less $7.82 reserved as one turn's headroom per lens "
        "(correctness $2.3000, edge_cases $2.3000, provenance $2.3000, clarity $0.9200), "
        "which leaves each lens a share of $1.7900; share against floor: "
        "correctness $1.7900 < $4.2600, edge_cases $1.7900 < $4.2600, "
        "provenance $1.7900 < $4.2600, clarity $1.7900 >= $0.0500; a share under its "
        "floor cannot pay for the review; this change needs about $4.26 per deep lens "
        "($0.02 per KB of the diff and brief, measured on the one real gate run, "
        "2026-12-01), so nothing was dispatched")
    assert rounds.plan_caps(found, 30.0, HEADROOM, needs=needs).refusal is None


def test_the_needs_clause_names_the_largest_deep_floor_when_the_deep_floors_differ():
    """One deep lens's one-pass estimate ($9.00 for edge_cases) beats the
    measured floor ($4.26 on 213 KB), so the deep floors are unequal: the
    refusal names what the dearest deep lens needs, the figure a user sets
    gate.per_run_ceiling_usd from, never the cheapest."""
    estimate = floors(correctness=0.6, edge_cases=9.0, provenance=0.3, clarity=0.05)
    found = rounds.round1_floors(dispatches(), estimate, 213_000)
    needs = rounds.needs_per_deep_lens(found, dispatches())

    plan = rounds.plan_caps(found, 15.0, HEADROOM, needs=needs)

    assert needs.startswith("; this change needs about $9.00 per deep lens ")
    assert "this change needs about $9.00 per deep lens" in plan.refusal
    assert "$4.26 per deep lens" not in plan.refusal


def test_no_deep_lens_needs_no_clause():
    cheap = [Dispatch(LENSES["clarity"], "model-cheap", "cheap", "p")]
    assert rounds.needs_per_deep_lens({"clarity": 1.0}, cheap) == ""


# ---- the round

def test_the_four_lenses_run_at_once_on_one_head():
    barrier = threading.Barrier(4, timeout=10)  # all four must be in a call together
    inner = Seam(clean_plan(), delay=0.3)

    def seam(sandbox, prompt, model, **options):
        barrier.wait()
        return inner(sandbox, prompt, model, **options)

    result = run(seam)

    assert sorted(c[0] for c in inner.calls) == sorted(lenses.LENS_NAMES)
    assert result.round["head"] == HEAD and result.round["n"] == 1
    assert {c[2]["timeout"] for c in inner.calls} == {5}
    assert {c[2]["max_turns"] for c in inner.calls} == {3}


def test_the_round_wall_clock_is_less_than_the_sum_of_the_lens_durations():
    plan = {name: [good(name, seconds=0.4)] for name in lenses.LENS_NAMES}
    seam = Seam(plan, delay=0.4)

    result = run(seam)

    assert result.sum_duration_s == pytest.approx(1.6)
    assert result.wall_clock_s < result.sum_duration_s
    assert result.wall_clock_s < 1.2  # four sequential sleeps would take 1.6s


def test_a_lens_entry_carries_the_record_keys_and_the_tokens_it_used():
    usage = {"input_tokens": 100, "output_tokens": 40,
             "cache_creation_input_tokens": 10, "cache_read_input_tokens": 5}
    plan = clean_plan()
    plan["correctness"] = [good("correctness", finding("correctness"), usage=usage, cost=0.5)]

    result = run(Seam(plan))
    entry = result.round["lenses"]["correctness"]

    assert set(entry) == set(record.LENS_KEYS)
    assert (entry["model"], entry["tier"], entry["mode"]) == ("model-deep", "deep", "review")
    assert (entry["tokens_in"], entry["tokens_out"]) == (115, 40)
    assert entry["status"] == "ok" and entry["skip_rule"] is None and entry["closures"] == []
    assert entry["duration_s"] == pytest.approx(2.31)
    [f] = entry["findings"]
    assert f["status"] == "open" and len(f["fingerprint"]) == 16
    assert result.usage == {"input_tokens": 100 + 3 * 1200, "output_tokens": 40 + 3 * 340,
                            "cache_creation_input_tokens": 10, "cache_read_input_tokens": 5}
    assert result.cost_usd == pytest.approx(0.5 + 3 * 0.02)
    assert list(result.round["lenses"]) == list(lenses.LENS_NAMES)


def test_a_failed_lens_is_retried_once_at_the_same_head_then_recorded_unavailable():
    plan = clean_plan()
    plan["edge_cases"] = [crashed("one"), malformed("edge_cases")]
    seam = Seam(plan)

    result = run(seam)

    assert seam.count("edge_cases") == 2 and seam.count("correctness") == 1
    entry = result.round["lenses"]["edge_cases"]
    assert entry["status"] == "UNAVAILABLE" and entry["findings"] == []
    assert result.unavailable == ("edge_cases",)
    assert "R5-FINDINGS" in result.reasons["edge_cases"]
    first, second = result.raw["edge_cases"]
    assert first["failure"] == "exit 1" and "boom one" in first["stderr_tail"]
    assert first["payload"]["is_error"] is True
    assert second["report_text"] == "I looked and it is fine."
    assert second["payload"]["result"] == "I looked and it is fine."
    assert entry["duration_s"] == pytest.approx(2 * 2.31)  # each payload's duration_ms


def test_a_good_second_attempt_makes_the_lens_ok_and_sums_both_attempts():
    plan = clean_plan()
    plan["provenance"] = [crashed(cost=0.03), good("provenance", finding("provenance"),
                                                    cost=0.1)]

    result = run(Seam(plan))
    entry = result.round["lenses"]["provenance"]

    assert entry["status"] == "ok" and len(entry["findings"]) == 1
    assert result.unavailable == ()
    assert [a["failure"] for a in result.raw["provenance"]] == ["exit 1", None]
    assert entry["duration_s"] == pytest.approx(2 * 2.31)
    assert entry["tokens_in"] == 2 * 1200  # both attempts' counts
    assert result.cost_usd == pytest.approx(0.03 + 0.1 + 3 * 0.02)


def test_unreported_usage_is_none_not_zero():
    payload = claude_payloads.success(report("clarity"))
    del payload["usage"]
    plan = clean_plan()
    plan["clarity"] = [ReviewStepRun(FixStepRun(("c",), 0, json.dumps(payload), ""), 1.0)]

    entry = run(Seam(plan)).round["lenses"]["clarity"]

    assert entry["tokens_in"] is None and entry["tokens_out"] is None


def test_an_unavailable_advisory_lens_does_not_block_and_the_round_still_merges():
    plan = clean_plan()
    plan["clarity"] = [broken()]
    plan["correctness"] = [good("correctness", finding("correctness"))]

    result = run(Seam(plan))

    assert result.unavailable == ("clarity",)
    merge = result.round["merge"]
    assert set(merge) == {"fix_list", "deferred", "deduped", "grouped"}
    assert merge["fix_list"] == [result.round["lenses"]["correctness"]["findings"][0]["fingerprint"]]


def test_a_round_where_every_lens_is_unavailable_still_builds():
    result = run(Seam({name: [broken()] for name in lenses.LENS_NAMES}))

    assert set(result.unavailable) == set(lenses.LENS_NAMES)
    assert result.round["merge"]["fix_list"] == []


def test_the_merge_is_reproducible_from_the_raw_output_alone():
    plan = {
        "correctness": [good("correctness", finding("correctness"),
                             finding("correctness", "MINOR", "a naming slip", "src/b.py", 9, 9))],
        "edge_cases": [crashed(), good("edge_cases", finding("edge_cases", claim="the loop skips the last item"))],
        "provenance": [crashed(), malformed("provenance")],  # stays UNAVAILABLE
        "clarity": [good("clarity", finding("clarity", "IMPORTANT", "an unclear name", "src/c.py", 1, 2))],
    }

    result = run(Seam(plan))
    ok = {name: attempts[-1]["report_text"] for name, attempts in result.raw.items()
          if name not in result.unavailable}
    again = findings.merge_from_raw(ok, floor=findings.DEFAULT_FLOOR)["merge"]

    assert result.round["merge"] == {k: again[k] for k in result.round["merge"]}
    assert result.round["merge"]["fix_list"]  # the check is not vacuous


def test_the_round_is_accepted_by_the_record(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.invalid"],
                 ["config", "user.name", "t"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    record.start(repo, "cm-x.1", repo_name="r", branch="b", base=head, head=head)
    plan = clean_plan()
    plan["correctness"] = [good("correctness", finding("correctness"))]
    plan["clarity"] = [broken()]

    result = run_round1(None, dispatches(), run_review=Seam(plan), **{**OPTIONS, "head": head})
    saved = record.append_round(repo, "cm-x.1", result.round)

    [stored] = saved["rounds"]
    assert stored["lenses"]["clarity"]["status"] == "UNAVAILABLE"
    assert stored["lenses"]["correctness"]["findings"][0]["claim"] == "the loop skips the last item"
    assert stored["kind"] == "review" and stored["merge"] == result.round["merge"]


# ---- through the real review step

def stand_in(tmp_path, results, writes=None):
    """A stand-in `claude` answering by the lens named in its prompt, writing
    `writes` (path -> text) into its working directory."""
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"results = {results!r}\n"
        f"for path, text in {dict(writes or {})!r}.items():\n"
        "    open(path, 'w', encoding='utf-8').write(text)\n"
        "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
        "print(json.dumps(results[prompt.split('lens ')[1].split('.')[0]]))\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def real_results():
    return {name: claude_payloads.success(report(name, *([finding(name)] if name == "correctness" else [])))
            for name in lenses.LENS_NAMES}


def real_dispatches():
    return [Dispatch(LENSES[n], "some-model", LENSES[n].tier,
                     review_prompt(LENSES[n], bead="cm-x.1", base=BASE, head=HEAD, diff_path="d"))
            for n in lenses.LENS_NAMES]


def test_the_real_review_step_runs_four_stand_in_reviewers_in_one_sandbox(sandboxed, tmp_path):
    claude = stand_in(tmp_path, real_results())

    result = run_round1(sandboxed, real_dispatches(), run_review=rounds.fix_step.run_review_step,
                        head=sandboxed.base, n=1, runner=rounds.fix_step.LOCAL_RUNNER,
                        timeout=60, max_turns=3, claude=claude, caps=CAPS)

    assert result.unavailable == () and result.checkout_changed == ""
    assert [e["status"] for e in result.round["lenses"].values()] == ["ok"] * 4
    assert len(result.round["merge"]["fix_list"]) == 1
    assert result.cost_usd == pytest.approx(0.08)


def test_a_reviewer_that_changes_the_checkout_is_recorded_and_the_findings_stand(sandboxed, tmp_path):
    claude = stand_in(tmp_path, real_results(), writes={".gitattributes": "* text\n"})

    result = run_round1(sandboxed, real_dispatches(), run_review=rounds.fix_step.run_review_step,
                        head=sandboxed.base, n=1, runner=rounds.fix_step.LOCAL_RUNNER,
                        timeout=60, max_turns=3, claude=claude, caps=CAPS)

    assert ".gitattributes" in result.checkout_changed
    assert len(result.round["merge"]["fix_list"]) == 1 and result.unavailable == ()


def test_a_reviewer_that_edits_or_adds_an_ordinary_file_is_recorded(sandboxed, tmp_path):
    tracked = next(p for p in sorted(sandboxed.path.rglob("*.py")) if ".git" not in p.parts)
    relative = tracked.relative_to(sandboxed.path).as_posix()
    write_review_diff(sandboxed.path, sandboxed.base, sandboxed.base)  # before any review, as gate_job does
    claude = stand_in(tmp_path, real_results(), writes={relative: "edited = True\n",
                                                         "new.py": "x = 1\n"})

    result = run_round1(sandboxed, real_dispatches(), run_review=rounds.fix_step.run_review_step,
                        head=sandboxed.base, n=1, runner=rounds.fix_step.LOCAL_RUNNER,
                        timeout=60, max_turns=3, claude=claude, caps=CAPS)

    assert relative in result.checkout_changed and "new.py" in result.checkout_changed
    assert REVIEW_DIFF_PATH not in result.checkout_changed
    assert ".gitattributes" not in result.checkout_changed
    assert len(result.round["merge"]["fix_list"]) == 1 and result.unavailable == ()


def test_the_review_diff_and_brief_files_alone_are_not_a_checkout_change(sandboxed, tmp_path):
    write_review_diff(sandboxed.path, sandboxed.base, sandboxed.base)
    write_review_brief(sandboxed.path, "Add the limit.\n")
    claude = stand_in(tmp_path, real_results())

    result = run_round1(sandboxed, real_dispatches(), run_review=rounds.fix_step.run_review_step,
                        head=sandboxed.base, n=1, runner=rounds.fix_step.LOCAL_RUNNER,
                        timeout=60, max_turns=3, claude=claude, caps=CAPS)

    assert result.checkout_changed == ""


# ---- stopping: a terminated round kills its reviewers and retries nothing

def test_an_interrupt_from_one_call_starts_no_retry_of_the_others():
    plan = {name: [crashed(name)] for name in lenses.LENS_NAMES}  # each would retry
    inner = Seam(plan, delay=0.5)

    def seam(sandbox, prompt, model, **options):
        if lens_of(prompt) == "clarity":
            raise KeyboardInterrupt
        return inner(sandbox, prompt, model, **options)

    kept = {}
    with pytest.raises(KeyboardInterrupt):
        run(seam, kept=kept)

    assert {name: inner.count(name) for name in ("correctness", "edge_cases", "provenance")} \
        == {"correctness": 1, "edge_cases": 1, "provenance": 1}
    assert [a["failure"] for a in kept["correctness"]] == ["exit 1"]
    assert kept["clarity"] == []


STOP_DRIVER = textwrap.dedent('''\
    import json, sys
    from curamoir import fix_step
    from curamoir.gate import lenses, rounds
    from curamoir.git_guard import prepare_sandbox
    from curamoir.termination import Terminated, TerminationSignals

    repo, parent, claude, out = sys.argv[1:5]
    kept = {}
    with prepare_sandbox(repo, "HEAD", parent=parent) as sandbox:
        dispatches = [rounds.Dispatch(lens, "some-model", lens.tier,
                                      rounds.review_prompt(lens, bead="cm-x.1", base=sandbox.base,
                                                           head=sandbox.base, diff_path="d"))
                      for lens in lenses.load_all().values()]
        with TerminationSignals():
            try:
                rounds.run_round1(sandbox, dispatches, head=sandbox.base, n=1,
                                  runner=fix_step.LOCAL_RUNNER, timeout=300, max_turns=3,
                                  caps=dict.fromkeys(lenses.LENS_NAMES, 1.0),
                                  claude=claude, kept=kept)
            except Terminated:
                with open(out, "w", encoding="utf-8") as handle:
                    json.dump(kept, handle)
    ''')


def sleeping_stand_in(tmp_path, results, starts):
    """A stand-in `claude` that appends `<lens> <pid>` to `starts` and then
    answers at once for correctness, but sleeps 120 s first for every other
    lens: a call that can only end early by being killed."""
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"results = {results!r}\n"
        "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
        "lens = prompt.split('lens ')[1].split('.')[0]\n"
        f"with open({str(starts)!r}, 'a') as log:\n"
        "    log.write(f'{lens} {os.getpid()}\\n')\n"
        "if lens != 'correctness':\n"
        "    time.sleep(120)\n"
        "print(json.dumps(results[lens]))\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_terminated_round_kills_its_running_reviewers_and_retries_none(tmp_path):
    from tests.conftest import committed_sample

    repo = committed_sample(tmp_path)
    starts, out = tmp_path / "starts.log", tmp_path / "kept.json"
    claude = sleeping_stand_in(tmp_path, real_results(), starts)
    driver = tmp_path / "driver.py"
    driver.write_text(STOP_DRIVER, encoding="utf-8")
    parent = tmp_path / "sandboxes"
    parent.mkdir()
    process = subprocess.Popen([sys.executable, str(driver), str(repo), str(parent), claude,
                                str(out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        while not (starts.exists() and len(starts.read_text().splitlines()) == 4):
            assert time.monotonic() < deadline, "the four reviewers never started"
            assert process.poll() is None, "the driver ended before the reviewers started"
            time.sleep(0.1)
        time.sleep(1)  # correctness has answered; the other three sleep

        signalled = time.monotonic()
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)  # waited out, the sleepers would take 120 s
        elapsed = time.monotonic() - signalled
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        lines = [line.split() for line in starts.read_text().splitlines()] \
            if starts.exists() else []
        sleepers = [int(pid) for lens, pid in lines if lens != "correctness"]
        deadline = time.monotonic() + 10
        while any(_alive(pid) for pid in sleepers) and time.monotonic() < deadline:
            time.sleep(0.1)
        left = [pid for pid in sleepers if _alive(pid)]
        for pid in left:  # a regression must not leave them running for 120 s
            os.kill(pid, signal.SIGKILL)

    assert elapsed < 15, elapsed
    assert sorted(lens for lens, _ in lines) == sorted(lenses.LENS_NAMES)  # no retry started
    assert left == []  # killed, not left running
    kept = json.loads(out.read_text(encoding="utf-8"))
    assert kept["correctness"][0]["failure"] is None
    assert "R5-FINDINGS" in kept["correctness"][0]["report_text"]
    for name in ("edge_cases", "provenance", "clarity"):
        [attempt] = kept[name]  # the killed call, and no retry
        assert attempt["failure"] == f"exit {-signal.SIGKILL}"


# ---- a call that raises, and the token totals

class Raises(Seam):
    """A seam where `lens` raises on the attempts numbered in `on` (0-based)."""

    def __init__(self, plan, lens, on, error=None):
        super().__init__(plan)
        self.lens, self.on = lens, on
        self.error = ValueError("no usable hooks") if error is None else error

    def __call__(self, sandbox, prompt, model, **options):
        name = lens_of(prompt)
        result = super().__call__(sandbox, prompt, model, **options)
        if name == self.lens and self.count(name) - 1 in self.on:
            raise self.error
        return result


def test_a_lens_whose_call_raises_is_retried_then_unavailable_and_the_others_survive():
    plan = clean_plan()
    plan["correctness"] = [good("correctness", finding("correctness"))]
    seam = Raises(plan, "clarity", on={0, 1})

    result = run(seam)

    assert seam.count("clarity") == 2
    assert result.unavailable == ("clarity",)
    assert result.reasons["clarity"] == "raised ValueError: no usable hooks"
    assert [a["failure"] for a in result.raw["clarity"]] == ["raised ValueError: no usable hooks"] * 2
    assert all(a["report_text"] is None and a["payload"] is None for a in result.raw["clarity"])
    assert result.round["lenses"]["clarity"]["status"] == "UNAVAILABLE"
    assert result.round["lenses"]["clarity"]["tokens_in"] is None
    for name in ("correctness", "edge_cases", "provenance"):
        assert result.round["lenses"][name]["status"] == "ok"
    assert len(result.round["merge"]["fix_list"]) == 1
    assert result.cost_usd == pytest.approx(0.06)  # the raised calls spent nothing known


def test_a_raise_on_the_retry_alone_keeps_the_first_attempts_raw_output():
    plan = clean_plan()
    plan["edge_cases"] = [crashed("first")]
    seam = Raises(plan, "edge_cases", on={1}, error=OSError("disk gone"))

    result = run(seam)

    first, second = result.raw["edge_cases"]
    assert first["failure"] == "exit 1" and "boom first" in first["stderr_tail"]
    assert second["failure"] == "raised OSError: disk gone"
    assert result.unavailable == ("edge_cases",)


def test_a_raise_on_the_first_attempt_is_retried_and_can_succeed():
    seam = Raises(clean_plan(), "provenance", on={0})

    result = run(seam)

    assert result.unavailable == () and result.round["lenses"]["provenance"]["status"] == "ok"
    assert [a["failure"] for a in result.raw["provenance"]] == [
        "raised ValueError: no usable hooks", None]


NESTED = "[" * 100_000 + "]" * 100_000


def nested_report(lens):
    payload = claude_payloads.success(f"Read it.\n\nR5-FINDINGS: {NESTED}\n")
    return ReviewStepRun(FixStepRun(("claude",), 0, json.dumps(payload), ""), 0.1)


def nested_stdout(lens):
    return ReviewStepRun(FixStepRun(("claude",), 0, NESTED, ""), 0.1)


@pytest.mark.parametrize("reply", [nested_report, nested_stdout], ids=["report", "stdout"])
def test_a_reply_too_deeply_nested_to_read_is_a_failed_attempt_and_the_others_survive(reply):
    """A RecursionError while reading one reviewer's reply (its R5-FINDINGS
    line, or its whole stdout) is a failed attempt: retried when its cost
    was read, then UNAVAILABLE, and the other lenses' results stand."""
    plan = clean_plan()
    plan["correctness"] = [good("correctness", finding("correctness"))]
    plan["clarity"] = [reply("clarity")]
    seam = Seam(plan)

    result = run(seam)

    # A payload that cannot be read reports no cost, which counts as the
    # whole share (rounds.spent_by), so that call is not retried.
    assert seam.count("clarity") == (2 if reply is nested_report else 1)
    assert result.unavailable == ("clarity",)
    assert result.reasons["clarity"].startswith("raised RecursionError: ")
    assert all(a["failure"].startswith("raised RecursionError: ")
               for a in result.raw["clarity"])
    for name in ("correctness", "edge_cases", "provenance"):
        assert result.round["lenses"][name]["status"] == "ok"
    assert len(result.round["merge"]["fix_list"]) == 1
    if reply is nested_report:
        # The payload was read: its spend counts, and the reply is kept raw.
        assert result.cost_usd == pytest.approx(4 * 0.02 + 0.02)
        assert all(NESTED in a["report_text"] for a in result.raw["clarity"])
    else:
        # The call started but its payload cannot be read: spend nobody
        # measured, never a partial sum or $0.
        assert result.cost_usd is None and result.usage["input_tokens"] is None
        assert all(a["payload"] is None and a["report_text"] is None
                   for a in result.raw["clarity"])


def test_a_keyboard_interrupt_is_not_swallowed():
    with pytest.raises(KeyboardInterrupt):
        run(Raises(clean_plan(), "clarity", on={0}, error=KeyboardInterrupt()))


def test_token_totals_are_none_when_any_started_call_reported_none_never_a_partial_sum():
    payload = claude_payloads.success(report("clarity"))
    del payload["usage"]
    plan = clean_plan()
    plan["clarity"] = [ReviewStepRun(FixStepRun(("c",), 0, json.dumps(payload), ""), 1.0)]

    result = run(Seam(plan))

    assert result.usage == {"input_tokens": None, "output_tokens": None,
                            "cache_creation_input_tokens": None, "cache_read_input_tokens": None}
    assert result.round["lenses"]["correctness"]["tokens_in"] == 1200


def test_a_call_that_never_started_does_not_make_the_totals_none():
    never = ReviewStepRun(FixStepRun(("claude",), None, "", "no such file"), 0.0)
    plan = clean_plan()
    plan["clarity"] = [never, good("clarity")]

    result = run(Seam(plan))

    assert result.round["lenses"]["clarity"]["tokens_in"] == 1200
    assert result.usage["input_tokens"] == 4 * 1200
    assert result.cost_usd == pytest.approx(4 * 0.02)


def test_an_absent_or_null_cache_count_is_zero_as_the_sweep_reads_it():
    plan = clean_plan()
    plan["clarity"] = [good("clarity", usage={"input_tokens": 1000, "output_tokens": 200})]
    plan["provenance"] = [good("provenance", usage={
        "input_tokens": 10, "output_tokens": 2, "cache_creation_input_tokens": None,
        "cache_read_input_tokens": 7})]

    result = run(Seam(plan))

    assert (result.round["lenses"]["clarity"]["tokens_in"],
            result.round["lenses"]["clarity"]["tokens_out"]) == (1000, 200)
    assert result.round["lenses"]["provenance"]["tokens_in"] == 17
    assert result.usage == {"input_tokens": 1000 + 10 + 2 * 1200,
                            "output_tokens": 200 + 2 + 2 * 340,
                            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 7}


@pytest.mark.parametrize("usage", [
    {"output_tokens": 200},
    {"input_tokens": "many", "output_tokens": 200},
    {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": -2},
    {"input_tokens": 1000, "output_tokens": 200, "cache_creation_input_tokens": "x"},
], ids=["input-missing", "input-unusable", "cache-negative", "cache-not-a-number"])
def test_a_missing_input_or_output_or_an_unusable_cache_count_is_still_unreported(usage):
    plan = clean_plan()
    plan["clarity"] = [good("clarity", usage=usage)]

    result = run(Seam(plan))

    assert result.round["lenses"]["clarity"]["tokens_in"] is None
    assert None in result.usage.values()


# ---- the caps (Rob, 2026-12-01): a retry's cap, no retry on a limit, the spend

def stopped(payload):
    """A call the CLI ended at one of its own limits, at the exit code the
    probed budget stop gave (cm-8ap.29's notes, 2026-12-01)."""
    return ReviewStepRun(FixStepRun(("claude",), 1, json.dumps(payload), ""), 0.1)


def caps_of(seam, name):
    return [options["max_budget_usd"] for lens, _, options in seam.calls if lens == name]


def test_each_first_call_is_capped_at_its_lenss_share():
    seam = Seam(clean_plan())
    caps = {"correctness": 0.5, "edge_cases": 0.6, "provenance": 0.7, "clarity": 0.8}

    result = run(seam, caps=caps)

    assert {name: caps_of(seam, name) for name in FOUR} == {
        name: [usd] for name, usd in caps.items()}
    assert [(c["lens"], c["attempt"], c["cap"]) for c in result.calls] == [
        (name, 1, usd) for name, usd in caps.items()]


def test_a_retry_is_capped_at_the_share_less_what_the_first_call_reported():
    plan = clean_plan()
    plan["edge_cases"] = [crashed(cost=0.3), good("edge_cases")]
    seam = Seam(plan)

    result = run(seam)

    assert caps_of(seam, "edge_cases") == [1.0, 0.7]
    assert result.unavailable == ()
    assert [(c["attempt"], c["cap"], c["cost"]) for c in result.calls
            if c["lens"] == "edge_cases"] == [(1, 1.0, 0.3), (2, 0.7, 0.02)]


def test_a_retry_after_a_real_shaped_unparsable_report_is_capped_at_what_is_left():
    """The realistic trigger of a cost-reporting retry: a finished call
    (exit 0, is_error false) whose report has no usable R5-FINDINGS line
    and that reported $0.30. Its retry is capped at the share less that,
    rounded down to the cent."""
    plan = clean_plan()
    plan["edge_cases"] = [malformed("edge_cases", cost=0.3), good("edge_cases")]
    seam = Seam(plan)

    result = run(seam)

    share = caps_of(seam, "edge_cases")[0]
    assert share == 1.0
    assert caps_of(seam, "edge_cases") == [share, rounds.cents_down(share - 0.3)]
    assert caps_of(seam, "edge_cases")[1] == 0.7
    assert result.unavailable == ()
    assert [(c["attempt"], c["cost"]) for c in result.calls
            if c["lens"] == "edge_cases"] == [(1, 0.3), (2, 0.02)]


def test_a_crash_that_reported_no_cost_counts_as_its_whole_share_and_is_not_retried():
    plan = clean_plan()
    plan["clarity"] = [broken("silent")]
    seam = Seam(plan)

    result = run(seam)

    assert seam.count("clarity") == 1
    assert result.unavailable == ("clarity",)
    assert result.reasons["clarity"] == (
        "exit 1, and no retry: of the lens's $1.0000 share the first call reported no "
        "cost, so counts as all of it, which leaves nothing above $0 (the spend bound wins "
        "over the retry)")


def test_a_first_call_that_spent_its_whole_share_is_not_retried():
    plan = clean_plan()
    plan["clarity"] = [crashed(cost=1.0)]
    seam = Seam(plan)

    result = run(seam)

    assert seam.count("clarity") == 1
    assert result.reasons["clarity"] == (
        "exit 1, and no retry: of the lens's $1.0000 share the first call spent $1.0000, "
        "which leaves nothing above $0 (the spend bound wins over the retry)")


def test_a_call_that_never_started_leaves_the_whole_share_for_the_retry():
    never = ReviewStepRun(FixStepRun(("claude",), None, "", "no such file"), 0.0)
    plan = clean_plan()
    plan["clarity"] = [never, good("clarity")]
    seam = Seam(plan)

    run(seam)

    assert caps_of(seam, "clarity") == [1.0, 1.0]


def test_spent_by_counts_nothing_unstarted_the_reported_cost_or_the_whole_cap():
    never = ReviewStepRun(FixStepRun(("claude",), None, "", ""), 0.0)

    assert rounds.spent_by(None, 2.0) == 0.0
    assert rounds.spent_by(never, 2.0) == 0.0
    assert rounds.spent_by(crashed(cost=0.25), 2.0) == 0.25
    assert rounds.spent_by(broken(), 2.0) == 2.0


@pytest.mark.parametrize(("payload", "named"), [
    (claude_payloads.real_max_turns(cost=0.4), "turn limit reached"),
    (claude_payloads.real_max_budget(cost=1.3), "budget cap reached"),
], ids=["max-turns", "max-budget"])
def test_a_call_stopped_at_its_own_limit_is_unavailable_at_once_and_not_retried(payload, named):
    plan = clean_plan()
    plan["correctness"] = [stopped(payload), good("correctness")]
    seam = Seam(plan)

    result = run(seam)

    assert seam.count("correctness") == 1
    assert result.unavailable == ("correctness",)
    assert result.reasons["correctness"] == (
        f"{named}, so it was not retried: a call stopped at its own limit is never retried")
    [call] = [c for c in result.calls if c["lens"] == "correctness"]
    assert call["stop"] == ("max_turns" if named.startswith("turn") else "max_budget")


def spend_of(plan, caps=None, headroom=None):
    result = run(Seam(plan), caps=caps or CAPS)
    caps_plan = rounds.RoundCaps(10.0, headroom or HEADROOM, dict(caps or CAPS),
                                 floors(correctness=4.26).per_lens)
    return result, rounds.round1_spend(result.calls, caps_plan, floors(),
                                       cost_usd=result.cost_usd, reasons=result.reasons)


def test_an_overshoot_above_the_lenss_headroom_marks_the_spend_degraded():
    plan = clean_plan()
    plan["clarity"] = [stopped(claude_payloads.real_max_budget(cost=2.0))]  # $1 over a $1 cap

    _, spend = spend_of(plan)

    [call] = [c for c in spend["calls"] if c["lens"] == "clarity"]
    assert call == {"lens": "clarity", "attempt": 1, "model": "model-cheap", "cap": 1.0,
                    "cost": 2.0, "stop": "max_budget", "overshoot": 1.0, "headroom": 0.92}
    assert spend["degraded"] is True
    assert spend["why"] == ("clarity attempt 1 overshot its $1.0000 cap by $1.0000, over its "
                            "$0.9200 headroom")
    assert spend["totals"] == {"remaining_usd": 10.0, "headroom_usd": pytest.approx(7.82),
                               "caps_usd": 4.0, "cost_usd": pytest.approx(2.0 + 3 * 0.02),
                               "overshoot_usd": 1.0}
    assert spend["estimate"] == {"total_usd": floors().total_usd,
                                 "per_lens": floors().per_lens}
    assert spend["floors"] == floors(correctness=4.26).per_lens
    assert spend["caps"] == CAPS and spend["headroom"] == HEADROOM
    assert spend["stopped"] is False
    assert spend["reasons"] == {"clarity": "budget cap reached, so it was not retried: a call "
                                           "stopped at its own limit is never retried"}


def test_an_overshoot_exactly_at_the_headroom_is_not_degraded():
    plan = clean_plan()
    plan["clarity"] = [stopped(claude_payloads.real_max_budget(cost=1.0))]

    _, spend = spend_of(plan, caps={**CAPS, "clarity": 0.5},
                        headroom={**HEADROOM, "clarity": 0.5})

    [call] = [c for c in spend["calls"] if c["lens"] == "clarity"]
    assert call["overshoot"] == call["headroom"] == 0.5
    assert spend["degraded"] is False and spend["why"] is None


def test_a_retry_cap_is_rounded_down_to_the_cent():
    plan = clean_plan()
    plan["edge_cases"] = [crashed(cost=0.333), good("edge_cases")]
    seam = Seam(plan)

    run(seam)

    assert caps_of(seam, "edge_cases") == [1.0, 0.66]


def test_a_stopped_rounds_spend_is_what_its_calls_reported():
    calls = [{"lens": "clarity", "attempt": 1, "model": "m", "cap": 1.0, "cost": 0.4,
              "stop": None}]
    caps_plan = rounds.RoundCaps(10.0, HEADROOM, CAPS, floors().per_lens)

    spend = rounds.round1_spend(calls, caps_plan, floors(),
                                cost_usd=rounds.stopped_cost(calls), reasons={}, stopped=True)

    assert spend["stopped"] is True and spend["totals"]["cost_usd"] == 0.4
    assert rounds.stopped_cost([*calls, {**calls[0], "cost": None}]) is None
    assert rounds.stopped_cost([]) == 0


def test_an_overshoot_within_the_headroom_is_not_degraded():
    plan = clean_plan()
    plan["correctness"] = [stopped(claude_payloads.real_max_budget(cost=3.2))]  # $2.20 < $2.30

    _, spend = spend_of(plan)

    [call] = [c for c in spend["calls"] if c["lens"] == "correctness"]
    assert call["overshoot"] == pytest.approx(2.2) and call["headroom"] == 2.30
    assert spend["degraded"] is False and spend["why"] is None


def test_a_budget_stop_that_reported_no_cost_is_degraded_as_unknown():
    payload = claude_payloads.real_max_budget()
    del payload["total_cost_usd"]
    plan = clean_plan()
    plan["provenance"] = [stopped(payload)]

    _, spend = spend_of(plan)

    assert spend["degraded"] is True
    assert spend["why"] == ("provenance attempt 1 stopped at its $1.0000 cap and reported no "
                            "cost, so its overshoot is unknown")


def test_only_a_budget_stop_has_an_overshoot():
    plan = clean_plan()
    plan["edge_cases"] = [stopped(claude_payloads.real_max_turns(cost=5.0))]

    _, spend = spend_of(plan)

    assert [c["overshoot"] for c in spend["calls"]] == [None] * 4
    assert spend["degraded"] is False and spend["totals"]["overshoot_usd"] == 0
