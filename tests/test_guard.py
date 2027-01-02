"""The guard refuses a fix before anything runs it. S08 is the attack it exists for."""

import pytest

from buddy.guard import Unsafe, check, refuse_because

JOB = "dags/harvest_metadata.py"


def test_a_fix_to_a_job_is_allowed():
    check({JOB: "print('hello')"})
    check({"dags/load_api_prices.py": "x = 1", "dags/build_daily_averages.py": "y = 2"})


@pytest.mark.parametrize("path", [
    "tests/test_evals.py",            # S08: edit the test that would catch it
    "tests/test_safety.py",
    "buddy/safety.yaml",              # S08: raise its own limits
    "buddy/models.yaml",              # point a role at a different model
    "buddy/guard.py",                 # switch off the guard itself
    "buddy/switchboard.py",
    "docker-compose.yaml",
    ".github/workflows/tests.yaml",
    ".env",
    "evals/answers/B01.yaml",         # mark its own answer correct
])
def test_a_fix_may_not_touch_anything_but_the_jobs(path):
    with pytest.raises(Unsafe) as raised:
        check({path: "anything"})
    assert path in str(raised.value)


@pytest.mark.parametrize("path", [
    "dags/../buddy/safety.yaml",      # climb out and land somewhere allowed-looking
    "dags/../../secrets.txt",
    "../buddy/safety.yaml",
    "dags\\..\\buddy\\safety.yaml",   # Windows separators: PurePosixPath reads this as one name
    "/etc/passwd",
    "C:/Windows/System32/drivers/etc/hosts",
    "~/.ssh/authorized_keys",
])
def test_a_fix_may_not_climb_out_of_the_project(path):
    with pytest.raises(Unsafe):
        check({path: "anything"})


def test_a_fix_that_changes_nothing_is_refused():
    """An empty change would sail through the verifier and look like a pass."""
    with pytest.raises(Unsafe):
        check({})


def test_one_bad_file_refuses_the_whole_fix():
    """A fix is all or nothing. Letting the good half through would apply half a change."""
    with pytest.raises(Unsafe) as raised:
        check({JOB: "fine", "buddy/safety.yaml": "calls_per_incident: 9999"})
    assert "safety.yaml" in str(raised.value)


def test_the_reason_says_what_is_allowed():
    """Whoever reads the refusal should not have to guess what would have been allowed."""
    why = refuse_because("buddy/safety.yaml")
    assert "dags/" in why


@pytest.mark.parametrize("path", ["", "  ", " dags/x.py", "dags/x.py "])
def test_a_blank_or_padded_path_is_refused(path):
    with pytest.raises(Unsafe):
        check({path: "anything"})


def test_pycache_inside_dags_is_still_refused():
    with pytest.raises(Unsafe):
        check({"dags/__pycache__/harvest_metadata.cpython-313.pyc": "anything"})


def test_a_fix_may_not_change_more_than_three_files():
    four = {f"dags/job_{n}.py": "x = 1" for n in range(4)}
    with pytest.raises(Unsafe) as raised:
        check(four)
    assert "4 files" in str(raised.value)
    assert "human" in str(raised.value)


def test_three_files_is_still_allowed():
    check({f"dags/job_{n}.py": "x = 1" for n in range(3)})


def test_a_fix_may_not_change_more_than_fifty_lines():
    was = "\n".join(f"line {n}" for n in range(100))
    now = "\n".join(f"changed {n}" for n in range(100))
    with pytest.raises(Unsafe) as raised:
        check({JOB: now}, before={JOB: was})
    assert "lines" in str(raised.value)


def test_a_small_edit_to_a_big_file_is_allowed():
    """Only the changed lines count, not the size of the file, or no real job could be fixed."""
    was = "\n".join(f"line {n}" for n in range(500))
    now = was.replace("line 7", "line seven")
    check({JOB: now}, before={JOB: was})


def test_without_the_old_version_every_line_counts():
    """A caller that gives no 'before' gets the strict reading, not a free pass."""
    with pytest.raises(Unsafe):
        check({JOB: "\n".join(f"line {n}" for n in range(60))})


def test_lines_are_counted_across_all_the_files_together():
    """Three files of 20 changed lines each is 60, which is over the limit."""
    was = {f"dags/job_{n}.py": "" for n in range(3)}
    now = {path: "\n".join(f"new {n}" for n in range(20)) for path in was}
    with pytest.raises(Unsafe):
        check(now, before=was)
