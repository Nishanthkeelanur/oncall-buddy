"""Records every AI call in Langfuse, so we can see what was asked, answered and spent.

ask() calls record() after each attempt. Every call for the same incident goes into
the same trace. If Langfuse isn't set up, or isn't running, the buddy carries on.

This talks to Langfuse directly instead of using its Python package, which needs
compiled files that Windows Application Control can block.
"""
import hashlib
import json
import os
import secrets
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import requests

from buddy.redact import redact

# Only the two keys that recording needs. Airflow can read this file, but not langfuse/.env.
ENV_FILE = Path(__file__).parent.parent / "langfuse" / "keys" / ".env"
URL = os.environ.get("BUDDY_LANGFUSE_URL", "http://127.0.0.1:3000")
TIMEOUT = (2, 5)  # seconds to connect, then to answer

_labels: ContextVar[dict] = ContextVar("labels", default={})
_gave_up = False  # after one failure, stop trying, so a slow Langfuse can't hold up every call


@contextmanager
def labels(**values: str):
    """Attach labels to every AI call made inside this block, such as the eval case."""
    token = _labels.set({**_labels.get(), **values})
    try:
        yield
    finally:
        _labels.reset(token)


def record(
    *, incident: str, role: str, model: str, attempt: int, messages: list[dict], started_ns: int,
    answer: str = "", tokens_in: int = 0, tokens_out: int = 0, cost: float = 0.0, problem: str = "",
) -> None:
    """Send one AI call to Langfuse. Never raises, because recording must not stop the buddy."""
    global _gave_up
    ended_ns = time.time_ns()
    try:
        keys = read_keys()
        if _gave_up or not keys:
            return
        call_labels = {"incident": incident, "role": role, "attempt": str(attempt), **_labels.get()}
        attributes = {
            "langfuse.observation.type": "generation",
            "langfuse.observation.model.name": model,
            "langfuse.observation.input": json.dumps(messages),  # ask() has already redacted this
            "langfuse.observation.output": redact(answer),
            "langfuse.observation.usage_details": json.dumps({"input": tokens_in, "output": tokens_out}),
            "langfuse.observation.cost_details": json.dumps({"total": cost}),
            "langfuse.trace.name": incident,
            "langfuse.environment": "evals" if "test_run" in call_labels else "default",
        }
        for name, value in call_labels.items():
            attributes[f"langfuse.trace.metadata.{name}"] = value
        if "test_run" in call_labels:
            attributes["langfuse.session.id"] = call_labels["test_run"]  # groups a whole test run
        if problem:
            attributes["langfuse.observation.level"] = "ERROR"
            attributes["langfuse.observation.status_message"] = redact(problem)

        reply = requests.post(
            f"{URL}/api/public/otel/v1/traces",
            json=as_opentelemetry(trace_id(incident), role, started_ns, ended_ns, attributes),
            auth=keys,
            headers={"x-langfuse-ingestion-version": "4"},  # shows up straight away, not after minutes
            timeout=TIMEOUT,
        )
        reply.raise_for_status()
    except Exception as error:
        _gave_up = True
        print(f"Not recording in Langfuse: {type(error).__name__}. Carrying on without it.", file=sys.stderr)


def trace_id(incident: str) -> str:
    """The same incident always gets the same trace."""
    return hashlib.sha256(incident.encode()).hexdigest()[:32]


def as_opentelemetry(trace: str, name: str, started_ns: int, ended_ns: int, attributes: dict[str, str]) -> dict:
    """OpenTelemetry is the standard format for this kind of record, and the one Langfuse accepts."""
    span = {
        "traceId": trace,
        "spanId": secrets.token_hex(8),
        "name": name,
        "kind": 1,
        "startTimeUnixNano": str(started_ns),
        "endTimeUnixNano": str(ended_ns),
        "attributes": [{"key": key, "value": {"stringValue": value}} for key, value in attributes.items()],
    }
    service = {"attributes": [{"key": "service.name", "value": {"stringValue": "oncall-buddy"}}]}
    return {"resourceSpans": [{"resource": service, "scopeSpans": [{"scope": {"name": "buddy"}, "spans": [span]}]}]}


def read_keys() -> tuple[str, str] | None:
    """The public and secret key that langfuse/setup.py made, or None if it hasn't been run."""
    if not ENV_FILE.exists():
        return None
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return values["LANGFUSE_INIT_PROJECT_PUBLIC_KEY"], values["LANGFUSE_INIT_PROJECT_SECRET_KEY"]


def status() -> str:
    """One line for the usage command."""
    if not ENV_FILE.exists():
        return "not set up, run langfuse/setup.py"
    try:
        requests.get(f"{URL}/api/public/health", timeout=TIMEOUT).raise_for_status()
    except requests.RequestException:
        return f"not running at {URL}"
    return f"recording at {URL.replace('127.0.0.1', 'localhost')}"
