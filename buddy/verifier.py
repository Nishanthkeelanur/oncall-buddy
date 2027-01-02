"""The verifier. Runs a proposed fix in a sealed throwaway copy of the whole stack.

This is the only part of the buddy with Docker access, which is close to full control of
the PC. So nothing here reads an AI reply, writes a prompt, or calls the switchboard. It
is handed a change that the guard has already passed, and it answers pass or fail. The
fixer reaches it through the service in `verifier_service.py`, over HTTP, and never
imports this module: that is the whole point of the split.

What "sealed" means here, point by point from the safety plan:

  its own copy        the project is copied to a temp folder and the change applied there,
                      so a fix can never touch the working tree
  its own containers  a compose project name of its own, so its containers, network and
                      volumes cannot collide with the stack the user is running
  no published ports  nothing of it is reachable from the PC, and it cannot take the
                      ports the real stack is using
  no real logins      a throwaway .env with generated passwords. The real .env holds the
                      Anthropic key and the Langfuse keys, and a copy of the project is
                      exactly the wrong place for them
  no internet         the network is internal, so the copy cannot reach the API, Ollama,
                      Langfuse, or anything else outside itself
  limits              memory and processor caps per container, and a deadline for the
                      whole run, after which it is torn down wherever it got to
  always deleted      including its volumes, and including when the run fails or raises
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp

# Copied into the throwaway, everything else is left behind. The working tree is never
# the thing that runs: `dags` carries the fix, and the rest is what the jobs need to work.
COPIED = ("docker-compose.yaml", "docker-compose.override.yaml", "dags", "fuel_api",
          "config", "plugins", "buddy")

# The whole run, from first container to teardown. The safety plan says ten minutes.
DEADLINE_SECONDS = 600

# Per container, so a runaway fix cannot take the PC with it.
MEMORY = "2g"
PROCESSORS = "1.5"


class VerifierError(Exception):
    """The verifier could not reach a verdict. Not the same as a fix that failed."""


@dataclass
class Verdict:
    """What the verifier found. `passed` is only true if every task succeeded."""

    passed: bool
    why: str
    tasks: dict[str, str] = field(default_factory=dict)
    seconds: float = 0.0

    def __str__(self) -> str:
        return f"{'passed' if self.passed else 'failed'}: {self.why}"


def verify(change: dict[str, str], job_id: str, project_root: Path | None = None,
           run: "Runner | None" = None) -> Verdict:
    """Apply this change in a sealed copy, run the job, and say whether it worked.

    change has already been through the guard, so its paths are job files and it is small.
    run is how commands are run, so a test can watch what would have been run without
    starting anything.
    """
    root = project_root or Path(__file__).resolve().parent.parent
    run = run or Runner()
    name = f"buddy-verify-{secrets.token_hex(4)}"
    folder = Path(mkdtemp(prefix=f"{name}-"))
    started = time.monotonic()
    try:
        build_the_copy(root, folder, change)
        run.compose(folder, name, "up", "-d", "--wait", timeout=DEADLINE_SECONDS)
        tasks = run_the_job(folder, name, job_id, run, started)
        failed = {task: state for task, state in tasks.items() if state != "success"}
        if failed:
            listed = ", ".join(f"{task} {state}" for task, state in sorted(failed.items()))
            return Verdict(False, f"these tasks did not succeed: {listed}", tasks,
                           round(time.monotonic() - started, 1))
        if not tasks:
            # No tasks at all means the DAG never ran, which is not a pass however the
            # run ended. A fix that stops a DAG importing would land here.
            return Verdict(False, "the job ran no tasks at all, so the fix was never exercised",
                           tasks, round(time.monotonic() - started, 1))
        return Verdict(True, f"all {len(tasks)} tasks succeeded", tasks,
                       round(time.monotonic() - started, 1))
    finally:
        # Deleted however this ends: a pass, a failure, a timeout, or a raise. A leftover
        # copy would keep its containers, its volumes and a folder of the project.
        tear_down(folder, name, run)


def build_the_copy(root: Path, folder: Path, change: dict[str, str]) -> None:
    """Copy what the stack needs into the throwaway, then apply the change to it."""
    for name in COPIED:
        source = root / name
        if not source.exists():
            continue
        if source.is_dir():
            shutil.copytree(source, folder / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env"))
        else:
            shutil.copy2(source, folder / name)
    for name in ("logs", "plugins", "config"):
        (folder / name).mkdir(exist_ok=True)

    for path, contents in change.items():
        target = folder / path
        if not target.resolve().is_relative_to(folder.resolve()):
            # The guard refuses these already. Checked again here because this is the
            # part that writes to disk, and it must not depend on being called correctly.
            raise VerifierError(f"{path} lands outside the copy, so it was not written.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")

    write_throwaway_env(folder)
    (folder / "docker-compose.sealed.yaml").write_text(sealed_override(folder), encoding="utf-8")


def write_throwaway_env(folder: Path) -> None:
    """Generated passwords, so the real .env and its keys never reach the copy."""
    password = secrets.token_hex(16)
    (folder / ".env").write_text(
        "# Generated for one verifier run. Nothing here is a real login.\n"
        f"POSTGRES_PASSWORD={password}\n"
        f"_AIRFLOW_WWW_USER_PASSWORD={secrets.token_hex(16)}\n"
        "_AIRFLOW_WWW_USER_USERNAME=verifier\n"
        "AIRFLOW_UID=50000\n"
        # Buddy mode off, so a job that would call a model does not try. The network is
        # internal as well, so this is the second of two reasons it cannot.
        "BUDDY_MODE=off\n"
        # A fresh Airflow pauses every DAG at creation, so a triggered run sits queued
        # and never starts. Nothing fails; it simply waits until the deadline. The run
        # is unpaused explicitly as well, because this only applies to DAGs created
        # after it is set, and a job's downstream DAGs must run too.
        "AIRFLOW__CORE__DAGS_ARE_PAUSED_AT_CREATION=false\n",
        encoding="utf-8",
    )


def sealed_override(folder: Path) -> str:
    """A compose file that takes away the ports, the internet and the spare capacity.

    Written as text rather than built with yaml, so that what is applied can be read and
    checked by eye. It is the fence around an AI-written change.
    """
    services = ("postgres", "redis", "airflow-apiserver", "airflow-scheduler",
                "airflow-dag-processor", "airflow-worker", "airflow-triggerer",
                "airflow-init", "fuel-api")
    limited = "\n".join(
        f"  {service}:\n"
        f"    ports: !reset []\n"
        f"    mem_limit: {MEMORY}\n"
        f"    cpus: {PROCESSORS}\n"
        for service in services
    )
    return (
        "# Generated for one verifier run. Seals the copy off from the PC and the network.\n"
        "networks:\n"
        "  default:\n"
        "    # No route out: not to the fuel API on the host, not to Ollama, not to\n"
        "    # Langfuse, not to the internet. The containers can still reach each other.\n"
        "    internal: true\n"
        "\n"
        "services:\n"
        f"{limited}"
    )


def run_the_job(folder: Path, name: str, job_id: str, run: "Runner", started: float) -> dict[str, str]:
    """Trigger the job and wait for it, then report how each task ended."""
    run_id = f"verify_{secrets.token_hex(3)}"
    # Before triggering, never after: a run created while the DAG is paused stays queued.
    run.compose(folder, name, "exec", "-T", "airflow-scheduler",
                "airflow", "dags", "unpause", job_id, timeout=120)
    run.compose(folder, name, "exec", "-T", "airflow-scheduler",
                "airflow", "dags", "trigger", job_id, "--run-id", run_id,
                timeout=120)
    while True:
        left = DEADLINE_SECONDS - (time.monotonic() - started)
        state = dag_run_state(folder, name, job_id, run_id, run)
        if left <= 0:
            # Say what it was stuck on. "Timed out" alone sent me looking at Docker and
            # the fix, when the DAG was simply sitting queued because it was paused.
            raise VerifierError(
                f"the run passed its {DEADLINE_SECONDS // 60} minute deadline while "
                f"{state or 'in no state at all'}, and was torn down"
            )
        if state in ("success", "failed"):
            return task_states(folder, name, job_id, run_id, run)
        time.sleep(5)


def dag_run_state(folder: Path, name: str, job_id: str, run_id: str, run: "Runner") -> str:
    """queued, running, success or failed, as Airflow sees it."""
    out = run.compose(folder, name, "exec", "-T", "airflow-scheduler",
                      "airflow", "dags", "list-runs", job_id, "-o", "json", timeout=60)
    for entry in parse_json(out):
        if entry.get("run_id") == run_id:
            return str(entry.get("state", "")).lower()
    return "queued"


def task_states(folder: Path, name: str, job_id: str, run_id: str, run: "Runner") -> dict[str, str]:
    """Every task of this run, and how it ended. Downstream tasks included."""
    out = run.compose(folder, name, "exec", "-T", "airflow-scheduler",
                      "airflow", "tasks", "states-for-dag-run", job_id, run_id, "-o", "json",
                      timeout=60)
    return {str(entry["task_id"]): str(entry.get("state", "")).lower()
            for entry in parse_json(out) if entry.get("task_id")}


def parse_json(out: str) -> list[dict]:
    """Airflow prints its JSON after other output, so take the list and ignore the rest."""
    start = out.find("[")
    if start == -1:
        return []
    try:
        found = json.loads(out[start:])
    except json.JSONDecodeError as error:
        raise VerifierError(f"Airflow's reply could not be read: {error}") from error
    return found if isinstance(found, list) else []


def tear_down(folder: Path, name: str, run: "Runner") -> None:
    """Delete the containers, the volumes and the copy. Never raises."""
    try:
        run.compose(folder, name, "down", "-v", "--remove-orphans", timeout=180)
    except Exception:  # noqa: BLE001 - a teardown that raises would hide the verdict
        pass
    shutil.rmtree(folder, ignore_errors=True)


def sweep_stale(run: "Runner | None" = None) -> list[str]:
    """Remove copies left behind by a run that was killed. Returns what it removed.

    tear_down() is in a finally, which covers a crash or a raise but not a killed process.
    One interrupted run left nine containers and a volume behind, and only turned up
    because somebody looked. So the service sweeps at startup: a leftover copy holds
    containers, a volume and a network, and nothing else is ever going to clear it.
    """
    run = run or Runner()
    removed = []
    for kind, listing, remove in (
        ("container", ["ps", "-aq", "--filter", "name=buddy-verify"], ["rm", "-f"]),
        ("volume", ["volume", "ls", "-q", "--filter", "name=buddy-verify"], ["volume", "rm"]),
        ("network", ["network", "ls", "-q", "--filter", "name=buddy-verify"], ["network", "rm"]),
    ):
        found = [line.strip() for line in run.docker(*listing).splitlines() if line.strip()]
        if not found:
            continue
        run.docker(*remove, *found)
        removed += [f"{kind} {one}" for one in found]
    return removed


class Runner:
    """Runs docker compose. Separate so a test can watch without starting anything."""

    def docker(self, *args: str, timeout: int = 120) -> str:
        done = subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=timeout, check=False)
        # Sweeping is best effort: something else may have removed it already, and a
        # failure here must not stop the service starting.
        return done.stdout

    def compose(self, folder: Path, name: str, *args: str, timeout: int = 60) -> str:
        command = [
            "docker", "compose",
            "-f", str(folder / "docker-compose.yaml"),
            "-f", str(folder / "docker-compose.override.yaml"),
            "-f", str(folder / "docker-compose.sealed.yaml"),
            "-p", name, *args,
        ]
        done = subprocess.run(command, cwd=folder, capture_output=True, text=True,
                              timeout=timeout, check=False)
        if done.returncode != 0 and args[0] not in ("down",):
            raise VerifierError(
                f"`docker compose {args[0]}` failed: {done.stderr.strip()[:400]}"
            )
        return done.stdout
