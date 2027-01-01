"""Tests for the rules. They must be right every time, or say nothing."""
import pytest

from buddy.rules import known_type

BEFORE = {"prices": ["id", "price_pence"], "cheapest": ["region"]}


def make_case(log, now=BEFORE, code="", code_before="", state="failed"):
    return {
        "state": state, "log": log, "code": code, "code_before": code_before,
        "columns_before": BEFORE, "columns_now": now,
    }


@pytest.mark.parametrize(
    "error",
    [
        'column "price_pence" of relation "prices" does not exist',
        'column "price_pence" does not exist',
        "column p.price_pence does not exist",
    ],
)
def test_a_column_that_was_there_yesterday_is_a_schema_change(error):
    assert known_type(make_case(error, now={**BEFORE, "prices": ["id", "price"]})) == "schema_change"


def test_a_table_that_was_there_yesterday_is_a_schema_change():
    now = {"prices": BEFORE["prices"]}
    assert known_type(make_case('relation "cheapest" does not exist', now=now)) == "schema_change"


def test_a_name_only_the_new_code_uses_is_bad_code():
    error = 'column "price_penc" does not exist'
    assert known_type(make_case(error, code="SELECT price_penc", code_before="SELECT price_pence")) == "bad_code"


@pytest.mark.parametrize(
    "case",
    [
        make_case("503 Server Error"),
        # Nobody knows this column, but the code has always used it
        make_case('column "x" does not exist', code="SELECT x", code_before="SELECT x"),
        # The column still exists, so something else is going on
        make_case('column "price_pence" does not exist', code="SELECT price_pence"),
        # The job didn't fail
        make_case('column "price_pence" does not exist', now={"prices": ["id"]}, state="success"),
    ],
)
def test_says_nothing_when_it_is_not_certain(case):
    assert known_type(case) is None
