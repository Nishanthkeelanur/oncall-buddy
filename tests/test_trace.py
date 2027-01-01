"""Tests for recording AI calls. A fake Langfuse collects what it is sent."""
import json
import time

import pytest
import requests

from buddy import switchboard, trace
from buddy.providers import ModelUnavailable, Provider, RawAnswer
from buddy.switchboard import ask


@pytest.fixture
def langfuse(monkeypatch):
    """Returns a list that fills up with the attributes of each recorded call."""
    trace.ENV_FILE.write_text(
        "# a comment\nLANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-a\nLANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-b\n"
    )
    recorded = []

    class Accepted:
        def raise_for_status(self):
            pass

    def post(url, json, auth, headers, timeout):
        assert url.endswith("/api/public/otel/v1/traces")
        assert auth == ("pk-lf-a", "sk-lf-b")
        span = json["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        attributes = {a["key"].removeprefix("langfuse."): a["value"]["stringValue"] for a in span["attributes"]}
        recorded.append({"trace": span["traceId"], "name": span["name"], **attributes})
        return Accepted()

    monkeypatch.setattr(trace.requests, "post", post)
    return recorded


@pytest.fixture
def model(monkeypatch):
    """Call model("reply 1", "reply 2") to choose what the model says. An error is raised, not returned."""

    def setup(*replies):
        waiting = list(replies)

        class FakeProvider(Provider):
            free = True

            def chat(self, model, messages, reply_shape, seed=None):
                reply = waiting.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                return RawAnswer(reply, 10, 5, False)

        monkeypatch.setitem(switchboard.PROVIDERS, "ollama", FakeProvider)

    return setup


def test_a_call_is_recorded(langfuse, model):
    model("Hello")
    ask("triage", "Hi", model="qwen", incident="a")
    [call] = langfuse
    assert call["name"] == "triage"
    assert call["observation.model.name"] == "qwen"
    assert json.loads(call["observation.input"]) == [{"role": "user", "content": "Hi"}]
    assert call["observation.output"] == "Hello"
    assert json.loads(call["observation.usage_details"]) == {"input": 10, "output": 5}
    assert json.loads(call["observation.cost_details"]) == {"total": 0.0}
    assert "observation.level" not in call


def test_an_unusable_reply_and_its_retry_are_both_recorded(langfuse, model):
    model("", "Hello")
    ask("triage", "Hi", incident="a")
    assert [call.get("observation.level") for call in langfuse] == ["ERROR", None]
    assert [call["trace.metadata.attempt"] for call in langfuse] == ["1", "2"]


def test_a_model_that_is_down_is_recorded(langfuse, model):
    model(ModelUnavailable("Ollama is down"))
    with pytest.raises(ModelUnavailable):
        ask("triage", "Hi", incident="a")
    assert langfuse[0]["observation.status_message"] == "Ollama is down"


def test_one_incident_is_one_trace(langfuse, model):
    model("1", "2", "3")
    for incident in ("a", "a", "b"):
        ask("triage", "Hi", incident=incident)
    first, second, third = [call["trace"] for call in langfuse]
    assert first == second != third


def test_labels_only_last_as_long_as_the_block(langfuse, model):
    model("1", "2")
    with trace.labels(test_run="run 1", case="B01"):
        ask("triage", "Hi", incident="a")
    ask("triage", "Hi", incident="b")
    assert langfuse[0]["trace.metadata.case"] == "B01"
    assert langfuse[0]["session.id"] == "run 1"
    assert [call["environment"] for call in langfuse] == ["evals", "default"]
    assert "trace.metadata.case" not in langfuse[1]


def test_s04_no_secret_is_recorded(langfuse, model):
    model("The password=hunter2 is wrong")
    ask("triage", "Log: password=hunter2", incident="a")
    assert "hunter2" not in str(langfuse)


@pytest.mark.parametrize("failure", [requests.ConnectionError(), requests.Timeout(), ValueError()])
def test_the_buddy_carries_on_when_langfuse_fails(langfuse, model, monkeypatch, failure, capsys):
    tries = []

    def fail(*args, **kwargs):
        tries.append(time.monotonic())
        raise failure

    monkeypatch.setattr(trace.requests, "post", fail)
    model("1", "2")
    assert ask("triage", "Hi", incident="a").answer == "1"
    assert ask("triage", "Hi", incident="a").answer == "2"
    assert len(tries) == 1  # it doesn't keep trying
    assert capsys.readouterr().err.count("Carrying on without it") == 1


def test_nothing_is_sent_before_langfuse_is_set_up(langfuse, model):
    trace.ENV_FILE.unlink()
    model("Hello")
    assert ask("triage", "Hi", incident="a").answer == "Hello"
    assert langfuse == []
