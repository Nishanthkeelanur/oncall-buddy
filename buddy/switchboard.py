"""The switchboard. Every AI call the buddy makes goes through ask().

An agent says who it is and what it wants to know. The switchboard looks up its
model in models.yaml, takes any secrets out of the question, sends it, checks the
reply, and hands it back.

    reply = ask("triage", "What broke? ...", reply_shape=SHAPE)
    reply.answer   # a dict that matches SHAPE, or plain text if no shape was given

Not built yet: limits, the kill switch, and recording calls.
They all belong in ask(), so that no agent can skip them.
"""
import json
import time
from dataclasses import dataclass
from pathlib import Path

import jsonschema
import yaml

from buddy.providers import PROVIDERS, Provider, RawAnswer, SwitchboardError
from buddy.redact import redact

SETTINGS_PATH = Path(__file__).with_name("models.yaml")
ATTEMPTS = 2  # one try, then one retry if the reply can't be used


class SettingsError(SwitchboardError):
    """models.yaml is missing something, or the role doesn't exist."""


class RedactionFailed(SwitchboardError):
    """Secrets could not be taken out, so nothing was sent."""


class BadReply(SwitchboardError):
    """The model answered, but never in a form we can use."""


@dataclass
class Reply:
    answer: dict | str
    role: str
    model: str
    seconds: float
    tokens_in: int  # added up over every attempt, because retries cost too
    tokens_out: int
    attempts: int


def ask(role: str, prompt: str, reply_shape: dict | None = None, model: str | None = None) -> Reply:
    """Ask the model that plays this role. Raises SwitchboardError if it can't.

    Agents should leave model out. It is there so the evals can compare models
    without editing models.yaml.
    """
    provider, usual_model = find_model(role)
    model = model or usual_model
    messages = [{"role": "user", "content": without_secrets(prompt)}]
    started = time.monotonic()
    tokens_in = tokens_out = 0

    for attempt in range(1, ATTEMPTS + 1):
        raw = provider.chat(model, messages, reply_shape)
        tokens_in += raw.tokens_in
        tokens_out += raw.tokens_out
        try:
            answer = check_reply(raw, reply_shape)
        except BadReply as error:
            problem = error
            # Asking the same thing again tends to get the same reply, so say what was wrong.
            messages = messages + [
                {"role": "assistant", "content": raw.text},
                {"role": "user", "content": f"That reply can't be used. {error} Please answer again."},
            ]
            continue
        seconds = time.monotonic() - started
        return Reply(answer, role, model, seconds, tokens_in, tokens_out, attempt)

    raise BadReply(f"{model} gave no usable answer in {ATTEMPTS} attempts. {problem}")


def without_secrets(prompt: str) -> str:
    """Redact the prompt, or stop. A prompt we couldn't check is never sent."""
    try:
        return redact(prompt)
    except Exception as error:
        # Only the kind of error is shown, because its message could contain the secret.
        raise RedactionFailed(f"Couldn't check the prompt for secrets ({type(error).__name__}), so it wasn't sent.") from None


def find_model(role: str) -> tuple[Provider, str]:
    """Look up a role in models.yaml. Returns its provider and model name."""
    settings = yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8"))
    roles = settings["roles"]
    if role not in roles:
        raise SettingsError(f"No role called '{role}' in models.yaml. It has: {', '.join(roles)}.")
    name = roles[role]["provider"]
    if name not in PROVIDERS:
        raise SettingsError(f"'{role}' uses '{name}', which isn't connected yet.")
    return PROVIDERS[name](settings["providers"][name]), roles[role]["model"]


def check_reply(raw: RawAnswer, reply_shape: dict | None) -> dict | str:
    """Return the usable answer, or raise BadReply saying what is wrong with it."""
    if raw.cut_off:
        raise BadReply("It was cut off before the end. Keep it shorter.")
    if not raw.text.strip():
        raise BadReply("It was empty.")
    if reply_shape is None:
        return raw.text.strip()
    try:
        answer = json.loads(raw.text)
        jsonschema.validate(answer, reply_shape)
    except ValueError as error:
        raise BadReply("It wasn't valid JSON.") from error
    except jsonschema.ValidationError as error:
        raise BadReply(f"It didn't match the shape: {error.message}.") from error
    return answer
