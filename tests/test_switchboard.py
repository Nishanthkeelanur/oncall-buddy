"""Tests for the switchboard. A fake provider stands in for the model, so no AI is needed."""
import pytest
import requests

from buddy import providers, switchboard
from buddy.providers import ModelUnavailable, OllamaProvider, Provider, RawAnswer
from buddy.switchboard import BadReply, SettingsError
from buddy.switchboard import ask as real_ask

SHAPE = {
    "type": "object",
    "properties": {"label": {"type": "string", "enum": ["outage", "schema_change"]}},
    "required": ["label"],
}
GOOD = '{"label": "outage"}'


def ask(*args, **kwargs):
    return real_ask(*args, incident="test", **kwargs)


@pytest.fixture
def fake_model(monkeypatch):
    """Call fake_model("reply 1", "reply 2") to choose what the model says.

    Returns a list that fills up with the messages the model was sent.
    """

    def setup(*replies):
        waiting, sent = list(replies), []

        class FakeProvider(Provider):
            free = True

            def chat(self, model, messages, reply_shape, seed=None):
                sent.append(messages)
                reply = waiting.pop(0)
                return reply if isinstance(reply, RawAnswer) else RawAnswer(reply, 10, 5, False)

        monkeypatch.setitem(switchboard.PROVIDERS, "ollama", FakeProvider)
        return sent

    return setup


def test_returns_plain_text_when_no_shape_is_given(fake_model):
    fake_model("  Hello  ")
    assert ask("triage", "Hi").answer == "Hello"


def test_returns_a_dict_when_a_shape_is_given(fake_model):
    fake_model(GOOD)
    assert ask("triage", "What broke?", SHAPE).answer == {"label": "outage"}


@pytest.mark.parametrize("bad", ["not json", '{"label": "aliens"}', "{}", "", RawAnswer(GOOD, 10, 5, True)])
def test_retries_once_after_a_bad_reply(fake_model, bad):
    sent = fake_model(bad, GOOD)
    reply = ask("triage", "What broke?", SHAPE)
    assert reply.answer == {"label": "outage"}
    assert reply.attempts == 2
    assert (reply.tokens_in, reply.tokens_out) == (20, 10)  # both attempts are counted
    assert "can't be used" in sent[1][-1]["content"]


def test_gives_up_after_two_bad_replies(fake_model):
    sent = fake_model("nope", "still nope", GOOD)
    with pytest.raises(BadReply):
        ask("triage", "What broke?", SHAPE)
    assert len(sent) == 2


def test_model_can_be_swapped_for_one_call(fake_model):
    fake_model("Hello", "Hello")
    usual = ask("triage", "Hi").model
    assert usual != "other"
    assert ask("triage", "Hi", model="other").model == "other"


def test_a_seed_lets_the_answer_vary(monkeypatch):
    sent = []

    def post(url, json, timeout):
        sent.append(json["options"])
        raise requests.ConnectionError

    monkeypatch.setattr(providers.requests, "post", post)
    for seed in (None, 1, 2):
        with pytest.raises(ModelUnavailable):
            ask("triage", "Hi", seed=seed)
    assert [options["temperature"] for options in sent] == [0, 0.2, 0.2]
    assert [options.get("seed") for options in sent] == [None, 1, 2]


def test_unknown_role_is_a_clear_error():
    with pytest.raises(SettingsError, match="No role called 'chef'"):
        ask("chef", "Hi")


def test_provider_that_is_not_connected_is_a_clear_error(monkeypatch, tmp_path):
    settings = tmp_path / "models.yaml"
    # Not claude: that is connected now. Any name with no class in PROVIDERS will do.
    settings.write_text("roles: {fixer: {provider: gemini, model: some-model}}", encoding="utf-8")
    monkeypatch.setattr(switchboard, "SETTINGS_PATH", settings)
    assert "gemini" not in providers.PROVIDERS
    with pytest.raises(SettingsError, match="isn't connected yet"):
        ask("fixer", "Hi")


@pytest.mark.parametrize(
    "failure, message",
    [(requests.ConnectionError(), "Is 'ollama serve' running"), (requests.Timeout(), "too long")],
)
def test_ollama_being_down_is_a_clear_error(monkeypatch, failure, message):
    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(providers.requests, "post", fail)
    provider = OllamaProvider({"url": "http://fake", "timeout_seconds": 1, "context_tokens": 100, "max_reply_tokens": 100})
    with pytest.raises(ModelUnavailable, match=message):
        provider.chat("qwen", [], None)


def test_a_paid_model_is_not_sent_to_a_free_provider(fake_model):
    """The --model bug. The provider came from the role and the model name from the
    caller, and nothing checked they belonged together, so `eval --model claude-sonnet-5-6`
    sent a Claude name to Ollama. Ollama answered "no such model", which reads as if the
    model were missing rather than as if the wrong provider had been asked.
    """
    fake_model("never reached")
    with pytest.raises(SettingsError) as raised:
        ask("triage", "Hi", model="claude-sonnet-5-6")
    assert "paid model" in str(raised.value)
    assert "--provider" in str(raised.value), "the message should say how to fix it"


def test_naming_the_provider_sends_the_call_there_instead_of_the_role_s_own(monkeypatch):
    """--provider overrides the role's provider, which is the whole point: a role set to
    Ollama has to be able to run on Claude for the evals to compare the two.
    """
    asked = {}

    class FakeClaude(Provider):
        free = True  # free, so this test never needs a price or a key

        def chat(self, model, messages, reply_shape, seed=None):
            asked["model"] = model
            return RawAnswer("fine", 10, 5, False)

    monkeypatch.setitem(switchboard.PROVIDERS, "claude", FakeClaude)
    ask("triage", "Hi", model="some-model", provider="claude")
    assert asked["model"] == "some-model", "the named provider should have been asked"


def test_naming_a_provider_that_is_not_connected_says_which_ones_are():
    with pytest.raises(SettingsError) as raised:
        real_ask("triage", "Hi", incident="test", provider="gemini")
    assert "gemini" in str(raised.value)
    assert "ollama" in str(raised.value), "it should list what is connected"
