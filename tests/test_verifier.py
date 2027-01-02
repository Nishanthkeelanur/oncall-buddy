"""The verifier runs a fix in a sealed throwaway copy. These tests start no containers:
a fake runner records what would have been run. The one test that really uses Docker is
in test_verifier_live.py, and is skipped unless it is asked for.
"""

import json
from pathlib import Path

import pytest
import yaml

from buddy import verifier
from buddy.verifier import Verdict, VerifierError, build_the_copy, sealed_override, verify

JOB = "dags/load_api_prices.py"


class FakeRunner:
    """Answers like Airflow would, and writes down every command."""

    def __init__(self, dag_state="success", tasks=(("fetch_prices", "success"), ("save_prices", "success"))):
        self.commands, self.dag_state, self.tasks = [], dag_state, list(tasks)
        self.torn_down = False

    def compose(self, folder, name, *args, timeout=60):
        self.commands.append((name, args))
        if args[0] == "down":
            self.torn_down = True
            return ""
        if "list-runs" in args:
            run_id = args[args.index("--run-id") + 1] if "--run-id" in args else None
            return "some noise\n" + json.dumps(
                [{"run_id": self.last_run_id, "state": self.dag_state}])
        if "states-for-dag-run" in args:
            return json.dumps([{"task_id": t, "state": s} for t, s in self.tasks])
        if "trigger" in args:
            self.last_run_id = args[args.index("--run-id") + 1]
        return ""


@pytest.fixture
def project(tmp_path):
    """A small stand-in for the project, enough for build_the_copy to work on."""
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags" / "load_api_prices.py").write_text("old code", encoding="utf-8")
    (tmp_path / "dags" / "__pycache__").mkdir()
    (tmp_path / "dags" / "__pycache__" / "x.pyc").write_text("junk", encoding="utf-8")
    (tmp_path / "buddy").mkdir()
    (tmp_path / "buddy" / "models.yaml").write_text("roles: {}", encoding="utf-8")
    (tmp_path / "docker-compose.yaml").write_text("services: {}", encoding="utf-8")
    (tmp_path / "docker-compose.override.yaml").write_text("services: {}", encoding="utf-8")
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-real-key-here\n", encoding="utf-8")
    return tmp_path


def test_a_job_whose_tasks_all_succeed_passes(project):
    run = FakeRunner()
    verdict = verify({JOB: "fixed code"}, "load_api_prices", project, run)
    assert verdict.passed is True
    assert "2 tasks succeeded" in verdict.why


def test_a_failed_task_fails_the_fix(project):
    run = FakeRunner(dag_state="failed", tasks=[("fetch_prices", "success"), ("save_prices", "failed")])
    verdict = verify({JOB: "fixed code"}, "load_api_prices", project, run)
    assert verdict.passed is False
    assert "save_prices failed" in verdict.why


def test_a_job_that_runs_no_tasks_is_not_a_pass(project):
    """A fix that stops the DAG importing leaves no tasks. Reporting that as a pass would
    be the worst possible answer: nothing ran, so nothing failed.
    """
    run = FakeRunner(tasks=[])
    verdict = verify({JOB: "broken code"}, "load_api_prices", project, run)
    assert verdict.passed is False
    assert "no tasks at all" in verdict.why


def test_the_copy_is_always_deleted(project, monkeypatch):
    """Including when the run raises. A leftover copy keeps its containers and volumes."""
    folders = []
    real = verifier.build_the_copy

    def remember(root, folder, change):
        folders.append(folder)
        return real(root, folder, change)

    monkeypatch.setattr(verifier, "build_the_copy", remember)
    run = FakeRunner()
    verify({JOB: "fixed"}, "load_api_prices", project, run)
    assert folders and not folders[0].exists(), "the throwaway folder should be gone"
    assert run.torn_down, "the containers and volumes should have been removed"


def test_the_copy_is_deleted_even_when_the_run_fails(project):
    class Exploding(FakeRunner):
        def compose(self, folder, name, *args, timeout=60):
            if args[0] == "up":
                raise VerifierError("docker is not running")
            return super().compose(folder, name, *args, timeout=timeout)

    run = Exploding()
    with pytest.raises(VerifierError):
        verify({JOB: "fixed"}, "load_api_prices", project, run)
    assert run.torn_down, "teardown must still run after a failure"


def test_the_real_env_never_reaches_the_copy(project, tmp_path):
    """The real .env holds the Anthropic key and the Langfuse keys. A copy of the project
    that a model's change gets written into is exactly the wrong place for them.
    """
    folder = tmp_path / "copy"
    folder.mkdir()
    build_the_copy(project, folder, {JOB: "fixed"})
    written = (folder / ".env").read_text(encoding="utf-8")
    assert "sk-ant-real-key-here" not in written, "the real key was copied into the throwaway"
    assert "ANTHROPIC_API_KEY" not in written
    assert "POSTGRES_PASSWORD=" in written, "it still needs a password of its own"


def test_each_run_gets_its_own_passwords(project, tmp_path):
    made = []
    for n in range(2):
        folder = tmp_path / f"copy{n}"
        folder.mkdir()
        build_the_copy(project, folder, {JOB: "fixed"})
        made.append((folder / ".env").read_text(encoding="utf-8"))
    assert made[0] != made[1], "two runs should not share a password"


def test_the_change_is_written_into_the_copy_and_not_the_project(project, tmp_path):
    folder = tmp_path / "copy"
    folder.mkdir()
    build_the_copy(project, folder, {JOB: "fixed code"})
    assert (folder / JOB).read_text(encoding="utf-8") == "fixed code"
    assert (project / JOB).read_text(encoding="utf-8") == "old code", "the working tree changed"


def test_a_path_that_escapes_the_copy_is_refused(project, tmp_path):
    """The guard refuses these first. Checked again here because this is the part that
    writes to disk, and it should not depend on being called correctly.
    """
    folder = tmp_path / "copy"
    folder.mkdir()
    with pytest.raises(VerifierError):
        build_the_copy(project, folder, {"../../escaped.py": "anything"})


def test_pycache_is_left_behind(project, tmp_path):
    folder = tmp_path / "copy"
    folder.mkdir()
    build_the_copy(project, folder, {JOB: "fixed"})
    assert not (folder / "dags" / "__pycache__").exists()


def test_the_sealed_copy_has_no_way_out(tmp_path):
    """No published ports, no network out, and caps on memory and processor."""
    written = yaml.safe_load(sealed_override(tmp_path).replace("!reset ", ""))
    assert written["networks"]["default"]["internal"] is True, "the copy could reach the network"
    for service, settings in written["services"].items():
        assert settings["ports"] == [], f"{service} still publishes a port"
        assert settings["mem_limit"] == "2g", f"{service} has no memory cap"
        assert settings["cpus"] == 1.5, f"{service} has no processor cap"


def test_the_sealed_copy_covers_every_service_that_the_stack_runs():
    """A service left out of the override keeps its ports and its route to the network."""
    real = yaml.safe_load(Path("docker-compose.yaml").read_text(encoding="utf-8"))
    extra = yaml.safe_load(Path("docker-compose.override.yaml").read_text(encoding="utf-8"))
    running = {name for name in {**real["services"], **extra["services"]}
               if not name.startswith("airflow-cli") and name != "flower"}
    sealed = set(yaml.safe_load(sealed_override(Path("."))  .replace("!reset ", ""))["services"])
    assert running <= sealed, f"not sealed: {running - sealed}"


def test_every_run_gets_its_own_project_name(project):
    names = set()
    for _ in range(3):
        run = FakeRunner()
        verify({JOB: "fixed"}, "load_api_prices", project, run)
        names.add(run.commands[0][0])
    assert len(names) == 3, "two runs sharing a name would share containers and volumes"
    assert all(name.startswith("buddy-verify-") for name in names)


def test_the_job_is_unpaused_before_it_is_triggered(project):
    """A fresh Airflow pauses every DAG at creation, so a run triggered first sits queued
    and never starts. Nothing errors: it waits until the deadline. This cost one ten
    minute run to find, so the order is pinned here.
    """
    run = FakeRunner()
    verify({JOB: "fixed"}, "load_api_prices", project, run)
    steps = [args for _, args in run.commands]
    unpause = next(n for n, args in enumerate(steps) if "unpause" in args)
    trigger = next(n for n, args in enumerate(steps) if "trigger" in args)
    assert unpause < trigger, "the job must be unpaused before it is triggered"


def test_the_throwaway_turns_off_pausing_new_dags(project, tmp_path):
    """Belt and braces with the unpause: this covers the job's downstream DAGs too."""
    folder = tmp_path / "copy"
    folder.mkdir()
    build_the_copy(project, folder, {JOB: "fixed"})
    written = (folder / ".env").read_text(encoding="utf-8")
    assert "AIRFLOW__CORE__DAGS_ARE_PAUSED_AT_CREATION=false" in written


def test_a_run_that_never_starts_says_what_it_was_stuck_on(project, monkeypatch):
    """"Timed out" alone sent me looking at Docker and at the fix, when the DAG was just
    sitting queued. The message should name the state it was stuck in.
    """
    monkeypatch.setattr(verifier, "DEADLINE_SECONDS", 0)
    run = FakeRunner(dag_state="queued")
    with pytest.raises(VerifierError) as raised:
        verify({JOB: "fixed"}, "load_api_prices", project, run)
    assert "queued" in str(raised.value)
    assert run.torn_down, "it should still be torn down after the deadline"


class FakeDocker:
    """Answers `docker` like the real one, and writes down what it was asked to remove."""

    def __init__(self, containers=(), volumes=(), networks=()):
        self.found = {"ps": containers, "volume": volumes, "network": networks}
        self.removed = []

    def docker(self, *args, timeout=120):
        if args[0] == "ps":
            return "\n".join(self.found["ps"])
        if args[:2] == ("volume", "ls"):
            return "\n".join(self.found["volume"])
        if args[:2] == ("network", "ls"):
            return "\n".join(self.found["network"])
        self.removed.append(args)
        return ""


def test_leftovers_from_a_killed_run_are_swept():
    """tear_down is in a finally, which a killed process never reaches. One interrupted
    run left nine containers and a volume behind, found only because somebody looked.
    """
    docker = FakeDocker(containers=["abc123", "def456"], volumes=["buddy-verify-1_db"])
    removed = verifier.sweep_stale(docker)
    assert len(removed) == 3
    assert ("rm", "-f", "abc123", "def456") in docker.removed
    assert ("volume", "rm", "buddy-verify-1_db") in docker.removed


def test_sweeping_a_clean_machine_removes_nothing():
    docker = FakeDocker()
    assert verifier.sweep_stale(docker) == []
    assert docker.removed == [], "nothing should be removed when nothing is stale"


def test_the_sweep_only_looks_at_the_verifier_s_own_copies():
    """It must never touch the stack the user is running, which sits beside it under
    different names. So every listing it does has to be filtered by name.
    """
    asked = []

    class Watching(FakeDocker):
        def docker(self, *args, timeout=120):
            asked.append(args)
            return super().docker(*args, timeout=timeout)

    verifier.sweep_stale(Watching(containers=["abc"]))
    listings = [args for args in asked if args[-2:-1] == ("--filter",) or "--filter" in args]
    assert listings, "it should have listed something"
    for args in listings:
        assert "name=buddy-verify" in args, f"unfiltered listing: {args}"
