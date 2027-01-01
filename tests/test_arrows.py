"""Tests for turning the model's answers into arrows, and for checking them.

Two halves. First, what Python works out on its own from a job's code, which is the part
that decides most arrows now. Second, the quote check, which only decides what Python
cannot, plus the one retry.
"""
import json

import pytest
import yaml

from buddy import arrows, switchboard
from buddy.arrows import (
    LAST_RESORT_ROLE,
    RETRYABLE,
    ask_again,
    check_answers,
    clean_name,
    find_problem,
    hide_docstrings,
    names_standing_for,
    squash,
    unescape,
    what_the_code_says,
)
from buddy.providers import Provider, RawAnswer

TABLES = ["raw_prices", "daily_averages", "stations", "cheapest_by_region"]

# Shaped like a real job: a wrapped call, a trailing comma and an inline comment.
JOB = '''
import something

REPORT_PATH = Path("/opt/airflow/logs/reports/cheapest_by_region.csv")


def load():
    """A docstring that names daily_averages, which the model must not see."""
    hook.run(
        """
        CREATE TABLE IF NOT EXISTS daily_averages (price_date DATE)
        """
    )
    hook.run("INSERT INTO daily_averages SELECT * FROM raw_prices")
    hook.insert_rows(
        table="stations",
        rows=[],
        replace=True,  # update the ones already there
        replace_index="station_id",
    )
    with REPORT_PATH.open("w", newline="") as f:
        f.write("x")
'''


# --- what Python settles on its own -------------------------------------------------

def test_python_reads_writes_out_of_the_sql():
    plain = what_the_code_says(JOB)
    assert plain[("writes", "daily_averages")] == "CREATE TABLE in the job's SQL"
    assert plain[("reads", "raw_prices")] == "FROM in the job's SQL"


def test_python_reads_the_table_argument():
    assert what_the_code_says(JOB)[("writes", "stations")] == "insert_rows(table=...)"


def test_python_says_nothing_about_a_file_behind_a_constant():
    # The write goes through REPORT_PATH, so no SQL and no table= argument names it.
    assert ("writes", "cheapest_by_region.csv") not in what_the_code_says(JOB)


def test_delete_from_is_not_also_a_read():
    plain = what_the_code_says('hook.run("DELETE FROM raw_prices")')
    assert ("writes", "raw_prices") in plain
    assert ("reads", "raw_prices") not in plain


@pytest.mark.parametrize("sql, action, name", [
    ("CREATE OR REPLACE VIEW cheapest_by_region AS SELECT 1", "writes", "cheapest_by_region"),
    ("UPDATE daily_averages SET avg_price_pence = 1", "writes", "daily_averages"),
    ("TRUNCATE TABLE raw_prices", "writes", "raw_prices"),
    ("SELECT * FROM public.raw_prices", "reads", "raw_prices"),
    ("SELECT * FROM daily_averages d JOIN stations s ON s.id = d.id", "reads", "stations"),
])
def test_each_sql_shape_is_understood(sql, action, name):
    assert (action, name) in what_the_code_says(f'hook.run("{sql}")')


def test_code_that_does_not_parse_is_not_guessed_at():
    assert what_the_code_says("def broken(:") == {}


def test_nothing_is_invented_from_a_name_that_is_only_mentioned():
    assert what_the_code_says('x = "daily_averages"') == {}


# --- the quote check, for what Python cannot settle -----------------------------------

def test_a_quote_re_wrapped_onto_one_line_still_passes():
    # The code wraps this over three lines; the model sends it back as one.
    quote = 'hook.insert_rows(table="stations", rows=[],'
    assert find_problem("stations", quote, JOB, TABLES) is None


def test_known_gap_a_quote_that_drops_an_inline_comment_is_refused():
    """The model leaves out `# update the ones already there` when it copies the call, and
    the check does not forgive that. Left as it is: Python settles this arrow anyway, and
    ignoring comments earned nothing when it was measured. See "Known problems"."""
    quote = 'hook.insert_rows(table="stations", rows=[], replace=True, replace_index="station_id")'
    assert find_problem("stations", quote, JOB, TABLES) == "evidence is not in the code"


def test_escaped_quotes_are_understood():
    assert find_problem("stations", 'hook.insert_rows(table=\\"stations\\",', JOB, TABLES) is None


def test_a_quote_may_name_the_constant_instead_of_the_file():
    quote = 'with REPORT_PATH.open("w", newline="") as f:'
    assert find_problem("cheapest_by_region.csv", quote, JOB, TABLES) is None


def test_the_wrong_line_is_still_caught():
    quote = "CREATE TABLE IF NOT EXISTS daily_averages (price_date DATE)"
    assert find_problem("stations", quote, JOB, TABLES) == "evidence does not mention it"


def test_a_quote_that_is_not_in_the_code_is_still_caught():
    quote = 'hook.insert_rows(table="stations_backup")'
    assert find_problem("stations", quote, JOB, TABLES) == "evidence is not in the code"


def test_a_table_that_does_not_exist_is_refused():
    problem = find_problem("Not specified (the code reads nothing)", "", JOB, TABLES)
    assert problem == "no such table or view"


def test_an_empty_quote_is_refused():
    assert find_problem("stations", "   ", JOB, TABLES) == "evidence is not in the code"


@pytest.mark.parametrize("text, squashed", [
    ("a(\n  b,\n)", "a(b)"),          # wrapping and the trailing comma both forgiven
    ("a( b , c )", "a(b,c)"),         # a comma that is not before a bracket is kept
])
def test_squash(text, squashed):
    assert squash(text) == squashed


def test_unescape():
    assert unescape('table=\\"x\\"') == 'table="x"'


@pytest.mark.parametrize("given, wanted", [
    ("public.raw_prices", "raw_prices"),
    ("/opt/airflow/logs/x.csv", "x.csv"),
    ('"stations"', "stations"),
])
def test_clean_name(given, wanted):
    assert clean_name(given) == wanted


def test_names_standing_for_a_file():
    assert "REPORT_PATH" in names_standing_for(JOB, "cheapest_by_region.csv")


def test_docstrings_are_hidden_from_the_model():
    assert "must not see" not in hide_docstrings(JOB)


# --- putting one job's two reads together ---------------------------------------------

def test_python_overrules_a_bad_quote_and_a_single_read():
    # Only one read found it, and its quote is the wrong line: Python saw it anyway.
    first = {("writes", "daily_averages"): "nonsense that is not in the code"}
    arrow, = check_answers("a_job", JOB, TABLES, first, {})
    assert arrow["trusted"] is True
    assert arrow["evidence"] == "CREATE TABLE in the job's SQL"


def test_the_better_of_the_two_quotes_is_used():
    good = 'with REPORT_PATH.open("w", newline="") as f:'
    first = {("writes", "cheapest_by_region.csv"): "not in the code at all"}
    second = {("writes", "cheapest_by_region.csv"): good}
    arrow, = check_answers("a_job", JOB, TABLES, first, second)
    assert arrow["trusted"] is True and arrow["evidence"] == good


def test_a_link_only_one_read_found_is_flagged_when_python_cannot_confirm_it():
    good = 'with REPORT_PATH.open("w", newline="") as f:'
    arrow, = check_answers("a_job", JOB, TABLES, {("writes", "cheapest_by_region.csv"): good}, {})
    assert arrow["trusted"] is False
    assert arrow["problem"] == "only found in one of two reads"


def test_the_arrow_points_the_way_the_data_flows():
    reads, = check_answers("a_job", JOB, TABLES, {("reads", "raw_prices"): ""}, {("reads", "raw_prices"): ""})
    assert (reads["from_node"], reads["arrow_type"], reads["to_node"]) == ("raw_prices", "read by", "a_job")
    writes, = check_answers("a_job", JOB, TABLES, {("writes", "stations"): ""}, {("writes", "stations"): ""})
    assert (writes["from_node"], writes["arrow_type"], writes["to_node"]) == ("a_job", "writes", "stations")


# --- the retry ------------------------------------------------------------------------

@pytest.fixture
def qwen(monkeypatch, tmp_path):
    """A stand-in local model whose next reply each test sets."""
    class Fake(Provider):
        free = True  # local, like Ollama, so no price is needed
        reply = ""
        prompts = []

        def chat(self, model, messages, reply_shape, seed=None):
            type(self).prompts.append(messages[0]["content"])
            return RawAnswer(type(self).reply, 10, 10, False)

    fake = type("Fake", (Fake,), {"prompts": []})
    settings = tmp_path / "models.yaml"
    settings.write_text(yaml.safe_dump({
        "providers": {"ollama": {"max_reply_tokens": 100}},
        "prices": {},
        "roles": {
            "lineage": {"provider": "ollama", "model": "qwen2.5:14b"},
            # Stood in for by the same free fake, so no real money is involved here.
            LAST_RESORT_ROLE: {"provider": "ollama", "model": "stand-in-for-claude"},
        },
    }))
    monkeypatch.setattr(switchboard, "SETTINGS_PATH", settings)
    monkeypatch.setitem(switchboard.PROVIDERS, "ollama", fake)
    return fake


def test_only_a_bad_quote_is_worth_asking_about_again():
    assert "evidence is not in the code" in RETRYABLE
    assert "evidence does not mention it" in RETRYABLE
    assert "no such table or view" not in RETRYABLE
    assert "only found in one of two reads" not in RETRYABLE


def test_a_better_quote_on_the_second_go_is_accepted(qwen):
    good = 'with REPORT_PATH.open("w", newline="") as f:'
    qwen.reply = json.dumps({"evidence": good})
    arrow = {"arrow_type": "writes", "from_node": "a_job", "to_node": "cheapest_by_region.csv",
             "evidence": "the wrong line", "trusted": False,
             "problem": "evidence is not in the code"}
    ask_again(arrow, JOB, TABLES, incident="i")
    assert arrow["trusted"] is True and arrow["problem"] is None


def test_the_retry_is_told_what_was_wrong(qwen):
    qwen.reply = '{"evidence": ""}'
    arrow = {"arrow_type": "writes", "from_node": "a_job", "to_node": "stations",
             "evidence": "the wrong line", "trusted": False,
             "problem": "evidence does not mention it"}
    ask_again(arrow, JOB, TABLES, incident="i")
    sent = qwen.prompts[-1]
    assert "evidence does not mention it" in sent and "the wrong line" in sent and "stations" in sent


def test_a_second_bad_quote_leaves_the_arrow_flagged(qwen):
    qwen.reply = '{"evidence": "still not in the code"}'
    arrow = {"arrow_type": "writes", "from_node": "a_job", "to_node": "stations",
             "evidence": "the wrong line", "trusted": False,
             "problem": "evidence is not in the code"}
    ask_again(arrow, JOB, TABLES, incident="i")
    assert arrow["trusted"] is False
    assert arrow["problem"].endswith("the second quote was no better")


# --- the last rung ---------------------------------------------------------------------

def a_failed_arrow() -> dict:
    return {"arrow_type": "writes", "from_node": "a_job", "to_node": "cheapest_by_region.csv",
            "evidence": "the wrong line", "trusted": False, "source": "llm",
            "problem": "evidence is not in the code"}


def test_a_rung_says_whether_it_settled_the_arrow(qwen):
    """The DAG needs this to know whether to pay for the next rung."""
    qwen.reply = '{"evidence": "not in the code either"}'
    assert ask_again(a_failed_arrow(), JOB, TABLES, incident="i") is False
    qwen.reply = json.dumps({"evidence": 'with REPORT_PATH.open("w", newline="") as f:'})
    assert ask_again(a_failed_arrow(), JOB, TABLES, incident="i") is True


def test_the_last_rung_is_asked_of_claude_and_recorded_as_claude(qwen):
    qwen.reply = json.dumps({"evidence": 'with REPORT_PATH.open("w", newline="") as f:'})
    arrow = a_failed_arrow()
    assert ask_again(arrow, JOB, TABLES, incident="i", role=LAST_RESORT_ROLE) is True
    assert arrow["trusted"] is True
    assert arrow["source"] == "claude", "the snapshot should show which rung settled it"


def test_qwens_retry_is_not_recorded_as_claude(qwen):
    qwen.reply = json.dumps({"evidence": 'with REPORT_PATH.open("w", newline="") as f:'})
    arrow = a_failed_arrow()
    ask_again(arrow, JOB, TABLES, incident="i")
    assert arrow["source"] == "llm"


def test_a_failed_last_rung_says_it_was_claude_that_failed(qwen):
    qwen.reply = '{"evidence": "still not in the code"}'
    arrow = a_failed_arrow()
    ask_again(arrow, JOB, TABLES, incident="i", role=LAST_RESORT_ROLE)
    assert arrow["problem"].endswith("Claude did no better")
    assert arrow["trusted"] is False


def test_the_invented_tables_never_reach_the_paid_rung():
    """Tonight's two flagged arrows are both "no such table or view", which is not retryable,
    so as things stand the ladder stops before it ever spends anything."""
    assert "no such table or view" not in RETRYABLE
