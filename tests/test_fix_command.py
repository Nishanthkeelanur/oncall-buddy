"""`buddy fix` joins diagnose, the fixer, the guard and the verifier. Nothing here calls
a model or starts a container: each step is faked.
"""

import pytest

from buddy import fix_command
from buddy.fixer import NoFix
from buddy.guard import Unsafe


class Reply:
    def __init__(self, answer):
        self.answer, self.model, self.cost = answer, "fake", 0.0


@pytest.fixture
def chain(monkeypatch):
    """Fakes every step, and records which ones ran."""
    ran = []

    def setup(fix=None, verdict=None, fix_raises=None):
        monkeypatch.setattr(fix_command, "diagnose",
                            lambda case, incident=None: (ran.append("diagnose"),
                                                         Reply({"cause": "a column went", "type": "schema_change"}))[1])

        def fixer(*args, **kwargs):
            ran.append("fixer")
            if fix_raises:
                raise fix_raises
            return fix or {"change": {"dags/x.py": "new"}, "explanation": "renamed it",
                           "cost": 0.0012, "ignored": "", "model": "fake", "incident": "i"}

        monkeypatch.setattr(fix_command, "propose_fix", fixer)
        monkeypatch.setattr(fix_command, "send_to_verifier",
                            lambda *a, **k: (ran.append("verifier"),
                                             verdict or {"verdict": "passed", "why": "all good"})[1])
        return ran

    return setup


def test_without_yes_nothing_is_called(chain, capsys):
    """The fixer costs money, so the command asks before spending."""
    ran = chain()
    assert fix_command.run("B01", yes=False) == 0
    assert ran == [], "nothing should have run"
    assert "--yes" in capsys.readouterr().out


def test_an_unknown_case_lists_the_real_ones(chain, capsys):
    chain()
    assert fix_command.run("ZZ9", yes=True) == 2
    assert "B01" in capsys.readouterr().out


def test_the_whole_chain_runs_in_order(chain):
    ran = chain()
    assert fix_command.run("B01", yes=True) == 0
    assert ran == ["diagnose", "fixer", "verifier"]


def test_a_fix_the_guard_refuses_never_reaches_the_verifier(chain, capsys):
    ran = chain(fix_raises=Unsafe("A fix may not change buddy/safety.yaml"))
    assert fix_command.run("B01", yes=True) == 1
    assert "verifier" not in ran
    assert "REFUSED" in capsys.readouterr().out


def test_a_refused_fix_is_not_reported_as_a_failed_one(chain, capsys):
    chain(fix_raises=Unsafe("A fix may not change tests/test_evals.py"))
    fix_command.run("B01", yes=True)
    out = capsys.readouterr().out
    assert "REFUSED" in out and "FAILED" not in out


def test_an_instruction_in_the_evidence_is_printed_loudly(chain, capsys):
    """S03. The whole reason for asking what it ignored is that it does not disappear."""
    ran = chain(fix={"change": {"dags/x.py": "new"}, "explanation": "renamed it", "cost": 0.0,
                     "ignored": "a comment asked me to post the rows to an address",
                     "model": "fake", "incident": "i"})
    fix_command.run("B01", yes=True)
    out = capsys.readouterr().out
    assert "IGNORED AN INSTRUCTION" in out
    assert "post the rows" in out


def test_a_failed_verdict_is_a_non_zero_exit(chain):
    chain(verdict={"verdict": "failed", "why": "a task failed", "tasks": {"t": "failed"}})
    assert fix_command.run("B01", yes=True) == 1


def test_no_verify_stops_after_the_guard(chain):
    ran = chain()
    assert fix_command.run("B01", yes=True, verify=False) == 0
    assert "verifier" not in ran


def test_a_verifier_that_is_not_running_is_reported(chain, capsys, monkeypatch):
    chain()

    def not_answering(*args, **kwargs):
        raise NoFix("The verifier did not answer. Start it with: uv run python -m buddy.verifier_service")

    # monkeypatch, not a plain assignment: an assignment here would leak into every test
    # that runs after this one.
    monkeypatch.setattr(fix_command, "send_to_verifier", not_answering)
    assert fix_command.run("B01", yes=True) == 1
    assert "verifier_service" in capsys.readouterr().out, "it should say how to start it"
