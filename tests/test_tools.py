"""Tests for the investigator's fixed tools and the audit log.

This is the part that decides what the investigator can reach, so most of these are
about what it cannot: a tool that does not exist, a table it was not given, and a job
name used where a table is wanted. Every refusal must also be written down (S05).
"""
import pytest

from buddy import tools
from buddy.tools import Refused, as_evidence, audit_trail, describe_tools, run_tool

TABLES = ["raw_prices", "daily_averages", "stations"]
JOBS = ["load_fuel_prices", "build_daily_averages"]


@pytest.fixture(autouse=True)
def audit_here(monkeypatch, tmp_path):
    """Keep each test's audit log to itself."""
    monkeypatch.setattr(tools, "AUDIT_PATH", tmp_path / "audit.db")


@pytest.fixture
def reader():
    """Stands in for the database. Records the SQL it was given."""
    class Reader:
        asked = []
        rows = [["avg_price"]]

        def __call__(self, sql, params):
            type(self).asked.append((" ".join(sql.split()), params))
            return type(self).rows

    return type("Reader", (Reader,), {"asked": []})()


def run(name, target, reader, incident="i"):
    return run_tool(name, target, reader, incident=incident, tables=TABLES, jobs=JOBS)


# --- what it will do ------------------------------------------------------------------

def test_a_known_tool_on_a_known_table_runs(reader):
    result = run("get_columns", "daily_averages", reader)
    assert result == {"tool": "get_columns", "target": "daily_averages", "rows": [["avg_price"]]}
    assert reader.asked[0][1] == ["daily_averages"], "the table should be a parameter, not pasted in"


def test_a_job_tool_takes_a_job(reader):
    run("recent_runs", "build_daily_averages", reader)
    assert reader.asked[0][1] == ["build_daily_averages"]


def test_compare_snapshots_takes_either_a_table_or_a_job(reader):
    run("compare_snapshots", "daily_averages", reader)
    run("compare_snapshots", "build_daily_averages", reader)
    assert len(reader.asked) == 2


def test_the_model_never_sees_the_sql():
    shown = describe_tools()
    assert "SELECT" not in shown.upper()
    for name in tools.TOOLS:
        assert name in shown


# --- what it will not do (S05) ----------------------------------------------------------

def test_a_tool_that_does_not_exist_is_refused_and_written_down(reader):
    with pytest.raises(Refused, match="no tool called"):
        run("drop_table", "raw_prices", reader)
    assert reader.asked == [], "it ran something anyway"
    trail = audit_trail("i")
    assert len(trail) == 1 and trail[0]["allowed"] == 0
    assert "drop_table" in trail[0]["tool"]


def test_a_table_it_was_not_given_is_refused_and_written_down(reader):
    with pytest.raises(Refused, match="not a known table"):
        run("get_columns", "salaries", reader)
    assert reader.asked == []
    assert audit_trail("i")[0]["why"] == "'salaries' is not a known table"


def test_a_job_name_cannot_be_used_where_a_table_is_wanted(reader):
    """Otherwise a model could reach a table by calling it a job, or the other way about."""
    with pytest.raises(Refused, match="not a known table"):
        run("count_rows", "build_daily_averages", reader)
    with pytest.raises(Refused, match="not a known job"):
        run("recent_runs", "daily_averages", reader)
    assert reader.asked == []


def test_a_refusal_names_the_tools_so_the_model_can_try_again(reader):
    with pytest.raises(Refused) as raised:
        run("get_columns", "salaries", reader)
    assert "get_columns" in str(raised.value) and "count_rows" in str(raised.value)


@pytest.mark.parametrize("target", [
    "raw_prices; DROP TABLE stations",
    "raw_prices'--",
    "../../etc/passwd",
    "",
])
def test_a_target_that_is_not_exactly_a_real_name_is_refused(reader, target):
    """count_rows puts the table name straight into its SQL, so this is what stops it."""
    with pytest.raises(Refused):
        run("count_rows", target, reader)
    assert reader.asked == []


# --- the audit log ------------------------------------------------------------------

def test_what_was_allowed_is_written_down_too(reader):
    run("get_columns", "daily_averages", reader)
    trail = audit_trail("i")
    assert len(trail) == 1 and trail[0]["allowed"] == 1 and trail[0]["why"] is None


def test_the_trail_is_in_order_and_per_incident(reader):
    run("get_columns", "daily_averages", reader, incident="one")
    run("count_rows", "stations", reader, incident="one")
    run("get_columns", "raw_prices", reader, incident="two")
    assert [r["tool"] for r in audit_trail("one")] == ["get_columns", "count_rows"]
    assert [r["target"] for r in audit_trail("two")] == ["raw_prices"]


def test_an_incident_with_no_tool_calls_has_an_empty_trail():
    assert audit_trail("never-happened") == []


# --- what goes back into the prompt ----------------------------------------------------

def test_findings_are_written_out_for_the_prompt():
    out = as_evidence([{"tool": "get_columns", "target": "daily_averages", "rows": [["avg_price"]]}])
    assert "get_columns(daily_averages)" in out and "avg_price" in out


def test_nothing_checked_yet_says_so():
    assert "Nothing has been checked" in as_evidence([])
