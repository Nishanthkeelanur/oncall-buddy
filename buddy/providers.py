"""The services that run the models. One class for each.

Every provider has the same chat() method, so the switchboard doesn't need to
know which one it is talking to. To add Claude, write a ClaudeProvider here and
add it to PROVIDERS.
"""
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


PROVIDERS = {"ollama": OllamaProvider}
