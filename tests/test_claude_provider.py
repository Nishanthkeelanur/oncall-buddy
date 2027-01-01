"""Tests for the Claude provider.

Nothing here reaches Anthropic: `requests.post` is replaced, so these run offline and cost
nothing. What they mostly guard is the key — that it goes in a header and never into a
message, a body or an error — and that a paid provider cannot slip past the cost limit.
"""
import json

import pytest
import requests

from buddy import providers
from buddy.providers import ClaudeProvider, MissingKey, ModelUnavailable, NoSecondOpinion

SETTINGS = {"timeout_seconds": 120, "max_reply_tokens": 2000}
KEY = "sk-ant-api03-" + "A1b2C3d4" * 10
SHAPE = {"type": "object", "properties": {"cause": {"type": "string"}}, "required": ["cause"]}


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)


@pytest.fixture
def anthropic(monkeypatch):
    """Stands in for Anthropic. `sent` keeps what would have gone over the wire."""
    class Fake:
        status_code = 200
        body = {
            "content": [{"type": "text", "text": "the disk filled up"}],
            "usage": {"input_tokens": 12, "output_tokens": 34},
            "stop_reason": "end_turn",
        }
        sent = {}
        blow_up = None

        @property
        def ok(self):
            return self.status_code < 400

        def json(self):
            return self.body

        @property
        def text(self):
            return json.dumps(self.body)

    fake = Fake()

    def post(url, json=None, headers=None, timeout=None):
        if fake.blow_up:
            raise fake.blow_up
        fake.sent = {"url": url, "body": json, "headers": headers, "timeout": timeout}
        return fake

    monkeypatch.setattr(providers.requests, "post", post)
    return fake


# --- the key -------------------------------------------------------------------------

def test_the_key_goes_in_a_header_and_nowhere_else(key, anthropic):
    ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert anthropic.sent["headers"]["x-api-key"] == KEY
    assert KEY not in json.dumps(anthropic.sent["body"]), "the key reached the request body"


def test_a_missing_key_says_what_to_do_and_asks_nobody(key, anthropic, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(MissingKey) as raised:
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert ".env" in str(raised.value) and "docker compose up -d" in str(raised.value)
    assert anthropic.sent == {}, "it called Anthropic without a key"


def test_a_refused_key_does_not_repeat_the_key_back(key, anthropic):
    anthropic.status_code = 401
    with pytest.raises(MissingKey) as raised:
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert KEY not in str(raised.value)


def test_a_refused_body_is_not_quoted_back(key, anthropic):
    """Anthropic echoes part of the request in a 400, and the request holds the prompt."""
    anthropic.status_code = 400
    anthropic.body = {"error": {"message": "bad request near: the password is hunter2"}}
    with pytest.raises(ModelUnavailable) as raised:
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert "hunter2" not in str(raised.value)
    assert "400" in str(raised.value)


# --- the answer ----------------------------------------------------------------------

def test_a_plain_answer_comes_back_with_its_token_counts(key, anthropic):
    answer = ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert answer.text == "the disk filled up"
    assert (answer.tokens_in, answer.tokens_out, answer.cut_off) == (12, 34, False)


def test_a_shaped_answer_is_asked_for_as_a_tool_and_returned_as_json(key, anthropic):
    anthropic.body = {
        "content": [{"type": "tool_use", "name": "answer", "input": {"cause": "the disk filled up"}}],
        "usage": {"input_tokens": 1, "output_tokens": 2},
        "stop_reason": "tool_use",
    }
    answer = ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], SHAPE)
    assert json.loads(answer.text) == {"cause": "the disk filled up"}
    assert anthropic.sent["body"]["tools"][0]["input_schema"] == SHAPE
    assert anthropic.sent["body"]["tool_choice"] == {"type": "tool", "name": "answer"}


def test_a_line_before_the_tool_call_is_dropped(key, anthropic):
    anthropic.body = {
        "content": [
            {"type": "text", "text": "Let me think about that."},
            {"type": "tool_use", "name": "answer", "input": {"cause": "disk"}},
        ],
        "usage": {"input_tokens": 1, "output_tokens": 2},
        "stop_reason": "tool_use",
    }
    answer = ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], SHAPE)
    assert json.loads(answer.text) == {"cause": "disk"}


def test_running_out_of_room_is_reported_as_cut_off(key, anthropic):
    anthropic.body = dict(anthropic.body, stop_reason="max_tokens")
    answer = ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert answer.cut_off is True


def test_a_reply_that_is_not_an_answer_is_refused(key, anthropic):
    anthropic.body = {"nothing": "useful"}
    with pytest.raises(ModelUnavailable):
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)


# --- what is asked for ----------------------------------------------------------------

def test_the_reply_is_capped_so_a_call_cannot_cost_more_than_it_was_costed_for(key, anthropic):
    ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert anthropic.sent["body"]["max_tokens"] == SETTINGS["max_reply_tokens"]
    assert anthropic.sent["timeout"] == SETTINGS["timeout_seconds"]


def test_claude_is_not_free_so_its_calls_are_costed(key):
    assert ClaudeProvider(SETTINGS).free is False


def test_no_temperature_is_sent_because_these_models_reject_it(key, anthropic):
    """Anthropic answered 400 "`temperature` is deprecated for this model" on 1 January."""
    ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert "temperature" not in anthropic.sent["body"]
    assert "seed" not in anthropic.sent["body"]


def test_a_seed_is_refused_rather_than_quietly_dropped(key, anthropic):
    """Claude cannot vary its answer, so a caller asking twice must not think it got two
    opinions. Better a clear error than two identical answers that look like agreement."""
    with pytest.raises(NoSecondOpinion, match="second opinion"):
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None, seed=7)
    assert anthropic.sent == {}, "it spent money on a call it could not honour"


def test_it_asks_anthropic_and_names_the_api_version(key, anthropic):
    ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert anthropic.sent["url"] == "https://api.anthropic.com/v1/messages"
    assert anthropic.sent["headers"]["anthropic-version"] == "2023-06-01"


# --- when Anthropic is having trouble ---------------------------------------------------

@pytest.mark.parametrize("status, expected", [
    (404, "no model called"),
    (429, "rate limiting"),
    (529, "trouble its end"),
    (500, "trouble its end"),
])
def test_each_kind_of_trouble_says_what_it_is(key, anthropic, status, expected):
    anthropic.status_code = status
    with pytest.raises(ModelUnavailable) as raised:
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert expected in str(raised.value)


@pytest.mark.parametrize("error, expected", [
    (requests.Timeout(), "took longer than 120s"),
    (requests.ConnectionError("no route"), "Is this PC online?"),
])
def test_not_reaching_anthropic_at_all_is_explained(key, anthropic, error, expected):
    anthropic.blow_up = error
    with pytest.raises(ModelUnavailable) as raised:
        ClaudeProvider(SETTINGS).chat("claude-haiku-5-5", [{"role": "user", "content": "why?"}], None)
    assert expected in str(raised.value)


# --- and the wiring ---------------------------------------------------------------------

def test_claude_is_connected_to_the_switchboard():
    assert providers.PROVIDERS["claude"] is ClaudeProvider


def test_every_claude_role_uses_a_model_that_has_a_price():
    import yaml
    settings = yaml.safe_load((__import__("pathlib").Path("buddy/models.yaml")).read_text(encoding="utf-8"))
    for role, how in settings["roles"].items():
        if how["provider"] == "claude":
            assert how["model"] in settings["prices"], f"{role} uses an uncosted paid model"
