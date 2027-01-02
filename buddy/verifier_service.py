"""The verifier's front door. One request: "test this change".

    uv run python -m buddy.verifier_service

The safety plan puts the verifier behind a service because Docker access is close to full
control of the PC. Airflow and the agents get no such access; they ask this service, and
it answers pass or fail. The fixer talks to it over HTTP and never imports the verifier.

Two things it does that look like belt and braces, and are deliberate:

  it runs the guard itself, even though the fixer is supposed to have run it already.
  A service that trusts its caller to have checked is not a fence.

  it listens on 127.0.0.1 only. Nothing outside this PC should be able to ask it to start
  containers.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer

from buddy.guard import Unsafe, check
from buddy.verifier import VerifierError, sweep_stale, verify

HOST, PORT = "127.0.0.1", 8787

# A change is text. This is the most it may be, so a caller cannot fill memory before the
# guard's own size limits are reached.
MOST_BYTES = 200_000


def answer(request: dict) -> tuple[int, dict]:
    """Work out the reply to one request. No HTTP here, so it can be tested on its own."""
    change, job_id = request.get("change"), request.get("job_id")
    if not isinstance(change, dict) or not all(
        isinstance(path, str) and isinstance(text, str) for path, text in change.items()
    ):
        return 400, {"error": "change must be a map of file path to new contents"}
    if not isinstance(job_id, str) or not job_id:
        return 400, {"error": "job_id must say which job to run"}

    try:
        check(change, request.get("before"))
    except Unsafe as refused:
        # Refused, not failed. The change never ran, so saying "failed" would suggest it did.
        return 200, {"verdict": "refused", "why": str(refused)}

    try:
        found = verify(change, job_id)
    except VerifierError as error:
        # The verifier could not reach a verdict, which is not the same as a fix that
        # failed. Calling it a failure would blame the fix for the verifier's own trouble.
        return 200, {"verdict": "unknown", "why": str(error)}
    return 200, {
        "verdict": "passed" if found.passed else "failed",
        "why": found.why,
        "tasks": found.tasks,
        "seconds": found.seconds,
    }


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - the name http.server looks for
        if self.path != "/verify":
            return self.reply(404, {"error": "the only path is /verify"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MOST_BYTES:
            return self.reply(413, {"error": f"a change may not be over {MOST_BYTES} bytes"})
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as error:
            return self.reply(400, {"error": f"the request was not JSON: {error}"})
        if not isinstance(request, dict):
            return self.reply(400, {"error": "the request must be a JSON object"})
        code, body = answer(request)
        self.reply(code, body)

    def reply(self, code: int, body: dict) -> None:
        written = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(written)))
        self.end_headers()
        self.wfile.write(written)

    def log_message(self, fmt: str, *args) -> None:
        print(f"verifier: {fmt % args}", flush=True)


def main() -> None:
    left = sweep_stale()
    if left:
        print(f"Cleared {len(left)} leftovers from a run that was killed: "
              f"{', '.join(left[:4])}{' ...' if len(left) > 4 else ''}", flush=True)
    print(f"The verifier is listening on http://{HOST}:{PORT}/verify . Ctrl-C to stop.", flush=True)
    HTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
