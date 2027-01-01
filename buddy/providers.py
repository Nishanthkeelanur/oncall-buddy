"""The services that run the models. One class for each.

Every provider has the same chat() method, so the switchboard doesn't need to
know which one it is talking to. To add another, write a class here and add it
to PROVIDERS at the bottom.
"""
import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass

import requests


class SwitchboardError(Exception):
    """Any problem getting an answer. Catch this one to handle them all."""


class ModelUnavailable(SwitchboardError):
    """The model could not be reached, or it returned an error."""


@dataclass
class RawAnswer:
    """What a provider sends back, before anyone checks it."""

    text: str
    tokens_in: int
    tokens_out: int
    cut_off: bool  # True if the model ran out of room before it finished


class Provider(ABC):
    free = False  # True if it runs on our own machine

    def __init__(self, settings: dict):
        self.settings = settings

    @abstractmethod
    def chat(self, model: str, messages: list[dict], reply_shape: dict | None, seed: int | None = None) -> RawAnswer:
        """Send messages to a model and return its answer.

        Without a seed, the same question should get the same answer. Different seeds
        let the answer vary a little, which is how to get a second opinion.
        """


class OllamaProvider(Provider):
    free = True

    def chat(self, model: str, messages: list[dict], reply_shape: dict | None, seed: int | None = None) -> RawAnswer:
        url = os.environ.get("BUDDY_OLLAMA_URL") or self.settings["url"]
        body = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": self.settings.get("think", False),
            "options": {
                "temperature": 0,
                "num_ctx": self.settings["context_tokens"],
                "num_predict": self.settings["max_reply_tokens"],
            },
        }
        if seed is not None:
            body["options"] |= {"temperature": 0.2, "seed": seed}
        if reply_shape:
            body["format"] = reply_shape

        try:
            reply = requests.post(f"{url}/api/chat", json=body, timeout=self.settings["timeout_seconds"])
        except requests.Timeout as error:
            raise ModelUnavailable(f"Ollama took too long to answer at {url}.") from error
        except requests.RequestException as error:
            raise ModelUnavailable(f"Can't reach Ollama at {url}. Is 'ollama serve' running?\nDetails: {error}") from error

        if reply.status_code == 404:
            raise ModelUnavailable(f"Ollama doesn't have {model}. Try 'ollama pull {model}'.")
        if not reply.ok:
            raise ModelUnavailable(f"Ollama returned error {reply.status_code}: {reply.text[:200]}")

        try:
            answer = reply.json()
            return RawAnswer(
                text=answer["message"]["content"],
                tokens_in=answer.get("prompt_eval_count", 0),
                tokens_out=answer.get("eval_count", 0),
                cut_off=answer.get("done_reason") == "length",
            )
        except (ValueError, KeyError, TypeError) as error:
            raise ModelUnavailable("Ollama sent back something that isn't a chat answer.") from error


class MissingKey(SwitchboardError):
    """There is no API key for a paid provider."""


class NoSecondOpinion(SwitchboardError):
    """This model cannot be asked to vary its answer, so asking twice proves nothing."""


class ClaudeProvider(Provider):
    """Anthropic's Messages API. Paid, so every call is costed before it is made.

    The key comes from ANTHROPIC_API_KEY, which lives in .env. That file is not in git,
    and docker-compose hands it to the containers, so the same code works in both places.
    The key is never put in a message, so it cannot reach a prompt or a Langfuse trace.

    These models take no seed, and temperature is deprecated for them, so Claude cannot be
    asked for a second opinion at all. A seed is refused rather than quietly dropped.
    """

    free = False
    URL = "https://api.anthropic.com/v1/messages"
    VERSION = "2023-06-01"  # the Messages API version, not the model's

    def chat(self, model: str, messages: list[dict], reply_shape: dict | None, seed: int | None = None) -> RawAnswer:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise MissingKey(
                "No ANTHROPIC_API_KEY. Put it in .env as ANTHROPIC_API_KEY=sk-ant-... and, for the"
                " containers, run 'docker compose up -d' so they pick it up."
            )

        if seed is not None:
            # Claude has no seed, and temperature is deprecated for these models, so there
            # is no way to make it answer differently. Asking twice would give the same
            # answer twice, and two answers that agree would prove nothing. Better to say
            # so than to let a caller believe it got a second opinion.
            raise NoSecondOpinion(
                f"{model} can't be given a seed, so it can't offer a second opinion."
                " Ask a local model twice instead, or ask Claude once and trust it."
            )

        body = {
            "model": model,
            "max_tokens": self.settings["max_reply_tokens"],
            "messages": messages,
        }
        if reply_shape:
            # Claude has no "answer in this shape" setting. A tool it is made to call does
            # the same job: what it sends the tool is the answer, already in the shape.
            body["tools"] = [{
                "name": "answer",
                "description": "Give your answer in this shape.",
                "input_schema": reply_shape,
            }]
            body["tool_choice"] = {"type": "tool", "name": "answer"}

        headers = {"x-api-key": key, "anthropic-version": self.VERSION, "content-type": "application/json"}
        try:
            reply = requests.post(self.URL, json=body, headers=headers, timeout=self.settings["timeout_seconds"])
        except requests.Timeout as error:
            raise ModelUnavailable(f"Claude took longer than {self.settings['timeout_seconds']}s to answer.") from error
        except requests.RequestException as error:
            raise ModelUnavailable(f"Can't reach Claude. Is this PC online?\nDetails: {error}") from error

        if reply.status_code in (401, 403):
            raise MissingKey("Claude refused the key in ANTHROPIC_API_KEY. Check it hasn't been revoked.")
        if reply.status_code == 404:
            raise ModelUnavailable(f"Anthropic has no model called {model}. Check the name in models.yaml.")
        if reply.status_code == 429:
            raise ModelUnavailable("Claude is rate limiting us. Wait and try again.")
        if reply.status_code in (500, 502, 503, 529):
            raise ModelUnavailable(f"Claude is having trouble its end ({reply.status_code}). Try again shortly.")
        if not reply.ok:
            # The message can quote the prompt, so only the kind of problem is passed on.
            raise ModelUnavailable(f"Claude returned error {reply.status_code}.")

        try:
            answer = reply.json()
            usage = answer["usage"]
            return RawAnswer(
                text=text_of(answer["content"]),
                tokens_in=usage["input_tokens"],
                tokens_out=usage["output_tokens"],
                cut_off=answer.get("stop_reason") == "max_tokens",
            )
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise ModelUnavailable("Claude sent back something that isn't an answer.") from error


def text_of(content: list[dict]) -> str:
    """The answer out of Claude's reply, as text the switchboard can check.

    A shaped answer comes back as the input to the 'answer' tool, which is already the
    object that was asked for, so it is turned back into JSON for the same check every
    other provider's answer gets. Claude can also add a line of its own before calling
    the tool; that part is dropped.
    """
    for part in content:
        if part.get("type") == "tool_use":
            return json.dumps(part["input"])
    return "".join(part.get("text", "") for part in content if part.get("type") == "text")


PROVIDERS = {"ollama": OllamaProvider, "claude": ClaudeProvider}
