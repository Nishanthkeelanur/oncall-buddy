"""The on-call buddy's morning summary.

1. find_failures  asks Airflow which jobs failed in the last 24 hours, and
                  grabs the end of each failed task's log
2. find_affected  follows the arrow table forward from each broken job
3. add_columns    looks up the current columns of every table the log mentions
4. explain        gives the local LLM each error and those columns, and asks for
                  the likely cause and what to check first
5. write_summary  ranks the failures and writes one short report

Python decides the facts: what failed and what it affects.
The LLM only writes the "likely cause" and "check first" lines.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import Connection, dag, task

OLLAMA_URL = "http://host.docker.internal:11434"
MODEL = "qwen2.5:7b"
JOB_TAG = "fuelco"
LOOK_BACK_HOURS = 24
LOG_CHARS = 4000  # the error is at the end, so only the end is sent
SUMMARY_PATH = Path("/opt/airflow/logs/reports/morning_summary.md")

PROMPT = """You are helping an on-call data engineer. A pipeline job failed overnight.
Read the end of its log and the current table columns, then answer in plain English.

- "likely_cause": one sentence on the most likely cause. Name the exact table, column, host or file from the error.
- "check_first": one sentence on the first thing to check. Do not claim anything has been fixed.
- The current columns show what each table looks like right now. Compare them with the names in the error, and mention any close match.
- Use only the log and the columns. If they do not show the cause, say so.

Job: {job_id}
Task: {task_id}

Current table columns:
{columns}

End of log:
{log}
"""

REPLY_SHAPE = {
    "type": "object",
    "properties": {
        "likely_cause": {"type": "string"},
        "check_first": {"type": "string"},
    },
    "required": ["likely_cause", "check_first"],
}


def log_to_text(content: list | str) -> str:
    """Airflow returns a log as a list of events. Turn it into plain lines."""
    if isinstance(content, str):
        return content
    lines = []
    for item in content:
        if isinstance(item, str):
            lines.append(item)
            continue
        if not str(item.get("event", "")).startswith("::"):  # skip Airflow's fold markers
            lines.append(str(item.get("event", "")))
        for error in item.get("error_detail") or []:
            lines.append(f"{error.get('exc_type')}: {error.get('exc_value')}")
    return "\n".join(lines)


def follow_arrows(start: str, arrows: list[dict]) -> list[dict]:
    """Everything downstream of start, nearest first.

    Something is "confirmed" if at least one path to it uses only trusted arrows.
    """
    def reachable(usable: list[dict]) -> list[str]:
        found, queue = [], [start]
        while queue:
            node = queue.pop(0)
            for a in usable:
                if a["from_node"] == node and a["to_node"] != start and a["to_node"] not in found:
                    found.append(a["to_node"])
                    queue.append(a["to_node"])
        return found

    confirmed = reachable([a for a in arrows if a["trusted"]])
    return [{"name": n, "confirmed": n in confirmed} for n in reachable(arrows)]


def tables_in_log(log: str, tables: list[str]) -> list[str]:
    """Which real tables does the log mention? Whole names only."""
    return [t for t in tables if re.search(rf"\b{re.escape(t)}\b", log)]


@dag(
    dag_id="morning_summary",
    schedule="30 6 * * *",
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["buddy"],
)
def morning_summary():
    @task
    def find_failures() -> list[dict]:
        conn = Connection.get("airflow_api")
        base = f"http://{conn.host}:{conn.port}"
        login = requests.post(
            f"{base}/auth/token",
            json={"username": conn.login, "password": conn.password},
            timeout=30,
        )
        login.raise_for_status()
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "Accept": "application/json",
        }

        def get(path: str, **params) -> dict:
            reply = requests.get(f"{base}/api/v2/{path}", headers=headers, params=params, timeout=60)
            reply.raise_for_status()
            return reply.json()

        since = (datetime.now(timezone.utc) - timedelta(hours=LOOK_BACK_HOURS)).isoformat()
        failures = []
        for d in get("dags", tags=JOB_TAG, limit=100)["dags"]:
            job_id = d["dag_id"]
            runs = get(f"dags/{job_id}/dagRuns", start_date_gte=since, order_by="-start_date", limit=100)["dag_runs"]
            finished = [r for r in runs if r["state"] in ("success", "failed")]
            failed = [r for r in finished if r["state"] == "failed"]
            if not failed:
                continue
            run_path = f"dags/{job_id}/dagRuns/{failed[0]['dag_run_id']}/taskInstances"
            tasks = get(run_path, state="failed")["task_instances"]
            task_id, log = "unknown", "No failed task log was found."
            if tasks:
                task_id = tasks[0]["task_id"]
                content = get(f"{run_path}/{task_id}/logs/{tasks[0]['try_number']}", full_content="true")["content"]
                log = log_to_text(content)[-LOG_CHARS:]
            failures.append(
                {
                    "job_id": job_id,
                    "task_id": task_id,
                    "failed_at": failed[0]["end_date"],
                    "times_failed": len(failed),
                    "recovered": finished[0]["state"] == "success",
                    "log": log,
                }
            )
        print(f"Found {len(failures)} failed jobs: {[f['job_id'] for f in failures]}")
        return failures

    @task
    def find_affected(failures: list[dict]) -> list[dict]:
        # Skip names that are not real tables. Keep other flagged arrows, but
        # the summary marks anything that depends on them as unconfirmed.
        rows = PostgresHook(postgres_conn_id="fuelco").get_records(
            """
            SELECT from_node, to_node, trusted
            FROM buddy.arrows
            WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM buddy.arrows)
              AND problem IS DISTINCT FROM 'no such table or view'
            ORDER BY from_node, to_node
            """
        )
        arrows = [{"from_node": f, "to_node": t, "trusted": ok} for f, t, ok in rows]
        for f in failures:
            f["affected"] = follow_arrows(f["job_id"], arrows)
            print(f"{f['job_id']} affects {[a['name'] for a in f['affected']]}")
        return failures

    @task
    def add_columns(failures: list[dict]) -> list[dict]:
        columns = {}
        for table, column in PostgresHook(postgres_conn_id="fuelco").get_records(
            """
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
            ORDER BY table_name, ordinal_position
            """
        ):
            columns.setdefault(table, []).append(column)
        for f in failures:
            lines = [f"{t}: {', '.join(columns[t])}" for t in tables_in_log(f["log"], list(columns))]
            f["columns"] = "\n".join(lines) or "The log does not mention any known table."
            print(f"Columns sent for {f['job_id']}:\n{f['columns']}")
        return failures

    @task
    def explain(failures: list[dict]) -> list[dict]:
        for f in failures:
            prompt = PROMPT.format(job_id=f["job_id"], task_id=f["task_id"], columns=f["columns"], log=f["log"])
            try:
                reply = requests.post(
                    f"{OLLAMA_URL}/api/chat",
                    json={
                        "model": MODEL,
                        "messages": [{"role": "user", "content": prompt}],
                        "format": REPLY_SHAPE,
                        "stream": False,
                        "options": {"temperature": 0, "num_ctx": 8192},
                    },
                    timeout=300,
                )
                reply.raise_for_status()
                f.update(json.loads(reply.json()["message"]["content"]))
            except (requests.RequestException, ValueError, KeyError) as error:
                # The facts are still useful, so carry on without the LLM.
                print(f"WARNING: no explanation for {f['job_id']}: {error}")
                f["likely_cause"] = "Not available, the local AI did not answer."
                f["check_first"] = "Read the log below."
            print(f"{f['job_id']}: {f['likely_cause']}")
        return failures

    @task
    def write_summary(failures: list[dict]) -> None:
        now = datetime.now(timezone.utc)
        lines = [f"# On-call summary, {now:%d %b %Y %H:%M} UTC", ""]
        if not failures:
            lines.append(f"No jobs failed in the last {LOOK_BACK_HOURS} hours.")

        # Still broken first, then whichever affects the most.
        ranked = sorted(failures, key=lambda f: (f["recovered"], -len(f["affected"])))
        for i, f in enumerate(ranked, 1):
            when = datetime.fromisoformat(f["failed_at"])
            status = "has since recovered" if f["recovered"] else "still broken"
            affected = [a["name"] + ("" if a["confirmed"] else " (unconfirmed)") for a in f["affected"]]
            lines += [
                f"## {i}. {f['job_id']}: {status}",
                "",
                f"- **Failed:** {when:%d %b %H:%M} UTC, in task `{f['task_id']}`, {f['times_failed']} time(s) in {LOOK_BACK_HOURS} hours",
                f"- **Likely cause (AI):** {f['likely_cause']}",
                f"- **Check first (AI):** {f['check_first']}",
                f"- **Affects {len(affected)}:** {', '.join(affected) or 'nothing found in the arrow table'}",
                "",
                "End of the log:",
                "",
                "```",
                f["log"][-800:].strip(),
                "```",
                "",
            ]
        text = "\n".join(lines)
        SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
        SUMMARY_PATH.write_text(text, encoding="utf-8")
        print(text)

    write_summary(explain(add_columns(find_affected(find_failures()))))


morning_summary()
