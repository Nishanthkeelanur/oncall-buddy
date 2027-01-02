"""The switchboard. Every AI call the buddy makes goes through ask().

An agent says who it is and what it wants to know. The switchboard looks up its
model in models.yaml, takes any secrets out of the question, sends it, checks the
reply, and hands it back.

    reply = ask("triage", "What broke? ...", reply_shape=SHAPE, incident=incident)
    reply.answer   # a dict that matches SHAPE, or plain text if no shape was given

The mode and the limits in safety.yaml are checked before every call, including
retries. Each one is recorded in Langfuse, including the ones that go wrong.
"""
import json
import time
from dataclasses import dataclass
from pathlib import Path

import jsonschema
import yaml

from buddy.providers import PROVIDERS, Provider, RawAnswer, SwitchboardError
from buddy.redact import redact
from buddy.safety import reserve, settle
from buddy.trace import record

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
    cost: float = 0.0  # US dollars


def ask(
    role: str, prompt: str, reply_shape: dict | None = None, model: str | None = None,
    *, incident: str, seed: int | None = None, provider: str | None = None,
) -> Reply:
    """Ask the model that plays this role. Raises SwitchboardError if it can't.

    incident says which problem the call is for, so that problem's limits apply. Get
    one from new_incident(), and use it for every call about the same problem.

    To get a second opinion, ask twice with different seeds. Without them, asking again
    gives the same answer, so two answers that agree would prove nothing.

    Agents should leave model out. It is there so the evals can compare models
    without editing models.yaml.
    """
    settings = yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8"))
    chosen, usual_model = find_model(role, settings, provider)
    model = model or usual_model
    check_the_model_fits(chosen, model, settings)
    price = find_price(chosen, model, settings)
    messages = [{"role": "user", "content": without_secrets(prompt)}]
    started = time.monotonic()
    tokens_in = tokens_out = 0
    total_cost = 0.0

    for attempt in range(1, ATTEMPTS + 1):
        call_id = reserve(incident, role, model, highest_cost(messages, chosen, price))
        call = {
            "incident": incident, "role": role, "model": model, "attempt": attempt,
            "messages": messages, "started_ns": time.time_ns(),
        }
        try:
            raw = chosen.chat(model, messages, reply_shape, seed)
        except SwitchboardError as error:
            record(**call, problem=str(error))
            raise
        cost = cost_of(raw.tokens_in, raw.tokens_out, price)
        settle(call_id, raw.tokens_in, raw.tokens_out, cost)
        total_cost += cost
        tokens_in += raw.tokens_in
        tokens_out += raw.tokens_out
        call |= {"answer": raw.text, "tokens_in": raw.tokens_in, "tokens_out": raw.tokens_out, "cost": cost}
        try:
            answer = check_reply(raw, reply_shape)
        except BadReply as error:
            record(**call, problem=str(error))
            problem = error
            # Asking the same thing again tends to get the same reply, so say what was wrong.
            messages = messages + [
                {"role": "assistant", "content": raw.text},
                {"role": "user", "content": f"That reply can't be used. {error} Please answer again."},
            ]
            continue
        record(**call)
        seconds = time.monotonic() - started
        return Reply(answer, role, model, seconds, tokens_in, tokens_out, attempt, total_cost)

    raise BadReply(f"{model} gave no usable answer in {ATTEMPTS} attempts. {problem}")


def without_secrets(prompt: str) -> str:
    """Redact the prompt, or stop. A prompt we couldn't check is never sent."""
    try:
        return redact(prompt)
    except Exception as error:
        # Only the kind of error is shown, because its message could contain the secret.
        raise RedactionFailed(f"Couldn't check the prompt for secrets ({type(error).__name__}), so it wasn't sent.") from None


def find_price(provider: Provider, model: str, settings: dict) -> dict:
    if provider.free:
        return {"in": 0, "out": 0}
    if model not in settings.get("prices", {}):
        raise SettingsError(f"No price for {model} in models.yaml, so its cost can't be limited.")
    return settings["prices"][model]


def cost_of(tokens_in: int, tokens_out: int, price: dict) -> float:
    return (tokens_in * price["in"] + tokens_out * price["out"]) / 1_000_000


def highest_cost(messages: list[dict], provider: Provider, price: dict) -> float:
    """The most a call could cost. It counts every character as a token, and a token is usually about 4."""
    if provider.free:
        return 0.0
    characters = sum(len(message["content"]) for message in messages)
    return cost_of(characters, provider.settings["max_reply_tokens"], price)


def find_model(role: str, settings: dict, provider: str | None = None) -> tuple[Provider, str]:
    """Look up a role in models.yaml. Returns its provider and model name.

    provider overrides the one the role names, for when the evals compare a model that
    the role's usual provider does not serve.
    """
    roles = settings["roles"]
    if role not in roles:
        raise SettingsError(f"No role called '{role}' in models.yaml. It has: {', '.join(roles)}.")
    name = provider or roles[role]["provider"]
    if name not in PROVIDERS:
        known = ", ".join(PROVIDERS)
        raise SettingsError(
            f"'{name}' isn't connected yet. Connected: {known}."
            if provider else f"'{role}' uses '{name}', which isn't connected yet."
        )
    return PROVIDERS[name](settings["providers"][name]), roles[role]["model"]


def check_the_model_fits(provider: Provider, model: str, settings: dict) -> None:
    """Stop a paid model being sent to a free provider.

    Only paid models have a price, so a model with one is never a local model. Sending
    its name to Ollama used to reach Ollama and fail there with "no such model", which
    reads like the model is missing rather than like the wrong provider was asked. This
    is the whole of the --model bug: the provider came from the role and the model name
    from the caller, and nothing checked that they belonged together.
    """
    if provider.free and model in settings.get("prices", {}):
        raise SettingsError(
            f"{model} is a paid model, but it was about to be sent to a free one. "
            f"Name the provider that serves it, such as --provider claude."
        )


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
