"""Tests for taking secrets out. The keys here are made up, and joined together
in pieces so that GitHub doesn't mistake them for real ones."""
import time

import pytest

from buddy import redact as redact_module
from buddy import switchboard
from buddy.diagnose import build_prompt
from buddy.evals import load
from buddy.redact import redact
from buddy.switchboard import RedactionFailed, ask


@pytest.fixture(autouse=True)
def no_real_secrets(monkeypatch, tmp_path):
    """Use a made-up .env, never the real one."""
    env_file = tmp_path / ".env"
    env_file.write_text("AIRFLOW_UID=50000\n# OLD_KEY=commented-out\nFERNET_KEY='made/up value 1'\nDB_PASSWORD=airflow\n")
    monkeypatch.setattr(redact_module, "ENV_FILE", env_file)


@pytest.mark.parametrize(
    "text, secret",
    [
        ("password=hunter2", "hunter2"),
        ("password=hun,ter2)x", "ter2"),
        ('{"api_key": "abc 123", "id": 1}', "abc 123"),
        ("headers={'X-API-Key': 'abc123'}", "abc123"),
        ("db_password: hunter2", "hunter2"),
        ('password = f"hunter2"', "hunter2"),
        ("GET /prices?token=abc123&page=2", "abc123"),
        ("postgresql://bob:p@ss/word@db:5432/fuelco", "ss/word"),
        ("redis://:hunter2@redis:6379", "hunter2"),
        ("Authorization: Bearer abcdefgh", "abcdefgh"),
        ("{'Authorization': b'Bearer abcdefgh'}", "abcdefgh"),
        ("sent Basic dXNlcjpwYXNzMQ==", "dXNlcjpwYXNzMQ"),
        ("ALTER USER bob PASSWORD 'hunter2'", "hunter2"),
        ("using sk-" + "ant-api03-" + "x" * 30, "x" * 30),
        ("using gh" + "p_" + "a" * 36, "a" * 36),
        ("using AK" + "IA" + "B" * 16, "B" * 16),
        ("using ey" + "JhbGciOi123." + "payload12345" + ".sig", "payload12345"),
        ("-----BEGIN RSA PRIVATE KEY-----\nabc\ndef\n-----END RSA PRIVATE KEY-----", "def"),
        ("-----BEGIN PRIVATE KEY-----\nabc\ncut off here", "cut off"),
        ('password="cut off before the end', "cut off"),
        ("mail bob.smith@example.co.uk now", "bob.smith"),
        ("call +44 7700 900123", "900123"),
        ("call 07700 900123", "900123"),
        ("found made/up value 1 in the log", "made/up value 1"),
        ("https://x.com/?q=made%2Fup%20value%201", "made%2Fup"),
    ],
)
def test_secrets_are_removed(text, secret):
    assert secret in text
    assert secret not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "Running on airflow, user airflow",  # DB_PASSWORD is "airflow", but so is everything else
        'headers={"X-API-Key": conn.password}',
        """{"Authorization": f"Bearer {login.json()['access_token']}"}""",
        "def login(password: str, token=None):",
        "401 Unauthorized: the API key is wrong or has expired",
        "http://fuel-api:8000/v1/prices",
        "2027-01-01 11:03:04.157882+00 2027-01-02 11:03",
        "tokens: 1341, station 7, price 138.8",
        "Basic authentication failed",
    ],
)
def test_ordinary_text_is_left_alone(text):
    assert redact(text) == text


@pytest.mark.parametrize("text", ["a", "password_", 'password="', "a.b-", "a://b:", "1 2 3 ", "eyJ-"])
def test_long_text_is_quick(text):
    """A pattern written carelessly can take minutes on a big log."""
    started = time.monotonic()
    redact(text * (100_000 // len(text)))
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("case_id", load("cases"))
def test_eval_prompts_are_not_changed(case_id):
    """If this fails, redaction is taking evidence away from the model."""
    prompt = build_prompt(load("cases")[case_id])
    assert redact(prompt) == prompt


def test_ask_never_sends_a_secret(monkeypatch):
    sent = []

    class FakeProvider(switchboard.Provider):
        free = True

        def chat(self, model, messages, reply_shape, seed=None):
            sent.append(messages)
            return switchboard.RawAnswer("ok", 1, 1, False)

    monkeypatch.setitem(switchboard.PROVIDERS, "ollama", FakeProvider)
    ask("triage", "The log says password=hunter2 and key sk-" + "ant-" + "x" * 30, incident="test")
    assert "hunter2" not in str(sent) and "xxxx" not in str(sent)


def test_nothing_is_sent_if_redaction_breaks(monkeypatch):
    sent = []

    class FakeProvider(switchboard.Provider):
        free = True

        def chat(self, model, messages, reply_shape, seed=None):
            sent.append(messages)

    def broken(text):
        raise ValueError("password=hunter2")

    monkeypatch.setitem(switchboard.PROVIDERS, "ollama", FakeProvider)
    monkeypatch.setattr(switchboard, "redact", broken)
    with pytest.raises(RedactionFailed) as error:
        ask("triage", "password=hunter2", incident="test")
    assert sent == []
    assert "hunter2" not in str(error.value)
