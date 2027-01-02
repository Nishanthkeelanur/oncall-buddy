"""The verifier's front door. Nothing here starts a container: verify() is faked."""

import pytest

from buddy import verifier_service
from buddy.verifier import Verdict, VerifierError
from buddy.verifier_service import answer

JOB = "dags/load_api_prices.py"
GOOD = {"change": {JOB: "fixed"}, "job_id": "load_api_prices"}


@pytest.fixture
def passing(monkeypatch):
    monkeypatch.setattr(verifier_service, "verify",
                        lambda change, job_id: Verdict(True, "all 2 tasks succeeded",
                                                       {"a": "success"}, 42.0))


def test_a_fix_that_passes_is_reported_as_passed(passing):
    code, body = answer(GOOD)
    assert code == 200
    assert body["verdict"] == "passed"
    assert body["seconds"] == 42.0


def test_a_fix_the_guard_refuses_never_reaches_the_verifier(monkeypatch):
    """The service runs the guard itself. A service that trusts its caller to have
    checked is not a fence.
    """
    def must_not_run(change, job_id):
        raise AssertionError("the verifier was called on a change the guard refuses")

    monkeypatch.setattr(verifier_service, "verify", must_not_run)
    code, body = answer({"change": {"buddy/safety.yaml": "calls_per_incident: 9999"},
                         "job_id": "load_api_prices"})
    assert code == 200
    assert body["verdict"] == "refused"
    assert "safety.yaml" in body["why"]


def test_a_refused_change_is_not_called_a_failure(monkeypatch):
    """'failed' would suggest it ran and did not work. It never ran at all."""
    monkeypatch.setattr(verifier_service, "verify", lambda change, job_id: Verdict(True, "x"))
    _, body = answer({"change": {"tests/test_evals.py": "x"}, "job_id": "j"})
    assert body["verdict"] == "refused" and body["verdict"] != "failed"


def test_trouble_in_the_verifier_is_not_blamed_on_the_fix(monkeypatch):
    """Docker being down is not the fix's fault, and must not read as one."""
    def broken(change, job_id):
        raise VerifierError("docker is not running")

    monkeypatch.setattr(verifier_service, "verify", broken)
    code, body = answer(GOOD)
    assert code == 200
    assert body["verdict"] == "unknown", "a verifier that cannot run says so"
    assert "docker" in body["why"]


@pytest.mark.parametrize("request_body", [
    {},
    {"change": "not a map", "job_id": "j"},
    {"change": {JOB: "fixed"}},
    {"change": {JOB: "fixed"}, "job_id": ""},
    {"change": {JOB: 12}, "job_id": "j"},
    {"change": {12: "fixed"}, "job_id": "j"},
])
def test_a_request_that_makes_no_sense_is_rejected(request_body, monkeypatch):
    monkeypatch.setattr(verifier_service, "verify",
                        lambda *a, **k: pytest.fail("should not have run"))
    code, body = answer(request_body)
    assert code == 400
    assert "error" in body


def test_it_listens_on_this_pc_only():
    """Nothing outside this PC should be able to ask it to start containers."""
    assert verifier_service.HOST == "127.0.0.1"
