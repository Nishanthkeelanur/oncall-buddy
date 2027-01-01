"""Tests for the scorer. If the scorer is wrong, every score is wrong."""
import csv

import pytest

from buddy import evals
from buddy.diagnose import NEXT_STEPS, TYPES, build_prompt, code_changes, column_changes
from buddy.evals import load, made_up_names, mentions, score
from buddy.switchboard import BadReply, Reply

CASES, ANSWERS = load("cases"), load("answers")
ANSWER = {"type": "schema_change", "next_step": "fix", "must_mention": ["avg_price", ["renamed", "changed"]]}
GOOD = {"type": "schema_change", "next_step": "fix", "cause": "The column was renamed to avg_price."}


def test_a_right_answer_passes_every_check():
    assert all(score(GOOD, ANSWER, "avg_price").values())


@pytest.mark.parametrize(
    "change, failed_check",
    [
        ({"type": "outage"}, "right_type"),
        ({"next_step": "nothing"}, "right_next_step"),
        ({"cause": "The column avg_price is missing."}, "right_cause"),
        ({"cause": "avg_price was renamed in price_history."}, "no_made_up_names"),
    ],
)
def test_each_mistake_fails_only_its_own_check(change, failed_check):
    result = score({**GOOD, **change}, ANSWER, "avg_price")
    assert [check for check, ok in result.items() if not ok] == [failed_check]


def test_only_whole_words_count():
    assert mentions("the `avg_price` column", "avg_price")
    assert not mentions("the avg_price_pence column", "avg_price")
    assert not mentions("the fuel_type column", "fuel_typ")


def test_labels_are_not_made_up_names():
    assert made_up_names("This is a schema_change, so retry_later.", "") == []


def test_code_changes_shows_only_what_changed():
    assert code_changes("a\nb", "a\nb") == "None"
    assert "+c" in code_changes("a\nb", "a\nc")


@pytest.mark.parametrize(
    "before, now, expected",
    [
        ({"t": ["a"]}, {"t": ["a"]}, "None"),
        ({"t": ["a", "old"]}, {"t": ["a", "new"]}, "t: old was removed, new was added"),
        ({"t": ["a"], "v": ["b"]}, {"t": ["a"]}, "v: the whole table or view was removed"),
        ({"t": ["a"]}, {"t": ["a"], "v": ["b"]}, "v: new table or view"),
    ],
)
def test_column_changes(before, now, expected):
    assert column_changes(before, now) == expected


@pytest.mark.parametrize("case_id", CASES)
def test_case_is_fair(case_id):
    """Each case has a valid answer, can be solved from its evidence, and gives nothing away."""
    answer, prompt = ANSWERS[case_id], build_prompt(CASES[case_id])
    assert answer["type"] in TYPES and answer["next_step"] in NEXT_STEPS
    for item in answer["must_mention"]:
        words = [item] if isinstance(item, str) else item
        assert any(mentions(prompt, word) for word in words)
    assert case_id not in prompt
    for giveaway in ("handwritten", "recorded", "pretend", "must_mention"):
        assert giveaway not in prompt


@pytest.fixture
def results(monkeypatch, tmp_path):
    """Send results to a temporary folder instead of the real results.csv."""
    monkeypatch.setattr(evals, "EVALS", tmp_path)
    monkeypatch.setattr(evals, "load", {"cases": CASES, "answers": ANSWERS}.get)
    return tmp_path / "results.csv"


def test_run_saves_a_row_for_every_repeat(monkeypatch, results):
    diagnosis = {"type": "healthy", "next_step": "nothing", "cause": "Nothing is wrong."}
    monkeypatch.setattr(evals, "diagnose", lambda case: Reply(diagnosis, "diagnosis", "qwen", 1.0, 10, 5, 1))
    evals.run(repeats=2)
    evals.run(repeats=1, only="H01")
    rows = list(csv.DictReader(results.open(encoding="utf-8")))
    assert len(rows) == len(CASES) * 2 + 1
    assert rows[-1]["right_type"] == "True"


def test_an_unusable_answer_counts_as_wrong(monkeypatch, results):
    def fail(case):
        raise BadReply("nonsense")

    monkeypatch.setattr(evals, "diagnose", fail)
    rows = evals.run(repeats=1, only="H01")
    assert not any(rows[0][check] for check in evals.CHECKS)
