"""Nightly harvester: builds the on-call buddy's arrow table.

1. get_jobs      asks Airflow which jobs exist and how they last ran
2. get_catalog   asks Postgres which tables exist and what feeds each view
3. read_code     asks the local LLM which tables each job reads and writes,
                 then checks every answer with plain code
4. save_snapshot saves it all under today's date and keeps 3 days

Every arrow points the way the data flows:
    raw_prices -> build_daily_averages -> daily_averages
So following arrows forward from a broken job shows everything it affects.
"""
import ast
import json
from datetime import datetime, timezone
from pathlib import Path

import requests
from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import Connection, dag, task

OLLAMA_URL = "http://host.docker.internal:11434"
MODEL = "qwen2.5:7b"
JOB_TAG = "fuelco"  # only harvest the fuel company's jobs
KEEP_DAYS = 3

PROMPT = """You are reading the Python code of one data pipeline job.
List every database table, view or file the job reads from or writes to.

Rules:
- "reads": data comes FROM it (SQL FROM or JOIN, get_records, opening a file to read).
- "writes": the job creates, fills or replaces it (CREATE, INSERT INTO, insert_rows, writing a file).
- Something can be both read and written. List it once for each.
- For a table or view, give the bare name. For a file, give the file name with its extension.
- "evidence" is one line copied exactly from the code that contains that name.
- Only list names that appear in the code. Do not list Python functions, columns or connections.
- If the job reads from nothing, or writes to nothing, leave that out. Never write a placeholder like "Not applicable" or "None".

Code:
"""

# Ollama forces the reply into this shape, so it is always valid JSON.
REPLY_SHAPE = {
    "type": "object",
    "properties": {
        "links": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["reads", "writes"]},
                    "name": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["action", "name", "evidence"],
            },
        }
    },
    "required": ["links"],
}


def hide_docstrings(code: str) -> str:
    """Blank out docstrings, so the model reads the code and not our notes."""
    lines = code.splitlines()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)):
            if ast.get_docstring(node) is not None:
                doc = node.body[0]
                for i in range(doc.lineno - 1, doc.end_lineno):
                    lines[i] = ""
    return "\n".join(lines)


def clean_name(name: str) -> str:
    """'public.raw_prices' -> 'raw_prices', '/some/path/x.csv' -> 'x.csv'."""
    name = name.strip().strip("\"'`")
    if "/" in name:
        return name.rsplit("/", 1)[1]
    return name.removeprefix("public.")


def ask_model(code: str, seed: int) -> dict:
    """One read of one job. Returns {(action, name): evidence}."""
    reply = requests.post(
        f"{OLLAMA_URL}/api/chat",
        json={
            "model": MODEL,
            "messages": [{"role": "user", "content": PROMPT + code}],
            "format": REPLY_SHAPE,
            "stream": False,
            "options": {"temperature": 0.2, "seed": seed, "num_ctx": 8192},
        },
        timeout=300,
    )
    reply.raise_for_status()
    links = json.loads(reply.json()["message"]["content"])["links"]
    return {(x["action"], clean_name(x["name"])): x["evidence"] for x in links}


def find_problem(name: str, evidence: str, code: str, tables: list[str]) -> str | None:
    """Check one answer with plain code. Returns what is wrong, or None."""
    is_file = "." in name
    if not is_file and name not in tables:
        return "no such table or view"
    if name not in code:
        return "name is not in the code"
    if not evidence.strip() or " ".join(evidence.split()) not in " ".join(code.split()):
        return "evidence is not in the code"
    if name not in evidence:
        return "evidence does not mention it"
    return None


def check_answers(job_id: str, code: str, tables: list[str], first: dict, second: dict) -> list[dict]:
    """Turn two reads of the same job into arrows, trusted only if they pass."""
    arrows = []
    for action, name in sorted(first.keys() | second.keys()):
        key = (action, name)
        evidence = first.get(key) or second.get(key) or ""
        problem = find_problem(name, evidence, code, tables)
        if problem is None and not (key in first and key in second):
            problem = "only found in one of two reads"
        from_node, to_node = (name, job_id) if action == "reads" else (job_id, name)
        arrows.append(
            {
                "from_node": from_node,
                "arrow_type": "read by" if action == "reads" else "writes",
                "to_node": to_node,
                "source": "llm",
                "evidence": evidence,
                "trusted": problem is None,
                "problem": problem,
            }
        )
    return arrows


@dag(
    dag_id="harvest_metadata",
    schedule="0 3 * * *",
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    tags=["buddy"],
)
def harvest_metadata():
    @task
    def get_jobs() -> list[dict]:
        conn = Connection.get("airflow_api")
        base = f"http://{conn.host}:{conn.port}"
        login = requests.post(
            f"{base}/auth/token",
            json={"username": conn.login, "password": conn.password},
            timeout=30,
        )
        login.raise_for_status()
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        def get(path: str, **params) -> dict:
            reply = requests.get(f"{base}/api/v2/{path}", headers=headers, params=params, timeout=30)
            reply.raise_for_status()
            return reply.json()

        jobs = []
        for d in get("dags", tags=JOB_TAG, limit=100)["dags"]:
            runs = get(f"dags/{d['dag_id']}/dagRuns", order_by="-run_after", limit=1)["dag_runs"]
            last = runs[0] if runs else {}
            jobs.append(
                {
                    "job_id": d["dag_id"],
                    "schedule": d["timetable_summary"],
                    "is_paused": d["is_paused"],
                    "last_state": last.get("state"),
                    "last_run_at": last.get("run_after"),
                    "code": Path(d["fileloc"]).read_text(),
                }
            )
        if not jobs:
            raise ValueError(f"Airflow returned no jobs tagged {JOB_TAG}")
        print(f"Found {len(jobs)} jobs: {[j['job_id'] for j in jobs]}")
        return jobs

    @task
    def get_catalog() -> dict:
        hook = PostgresHook(postgres_conn_id="fuelco")
        tables = [
            row[0]
            for row in hook.get_records(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
        ]
        # Postgres already knows what each view is built from. No AI needed.
        view_arrows = [
            {
                "from_node": table,
                "arrow_type": "feeds",
                "to_node": view,
                "source": "postgres",
                "evidence": "view definition",
                "trusted": True,
                "problem": None,
            }
            for table, view in hook.get_records(
                """
                SELECT DISTINCT table_name, view_name
                FROM information_schema.view_table_usage
                WHERE view_schema = 'public' AND table_schema = 'public'
                """
            )
        ]
        print(f"Found {len(tables)} tables and views, {len(view_arrows)} view arrows")
        return {"tables": tables, "arrows": view_arrows}

    @task
    def read_code(jobs: list[dict], catalog: dict) -> list[dict]:
        arrows = []
        for job in jobs:
            code = hide_docstrings(job["code"])
            first, second = ask_model(code, seed=1), ask_model(code, seed=2)
            found = check_answers(job["job_id"], code, catalog["tables"], first, second)
            for a in found:
                verdict = "OK     " if a["trusted"] else "FLAGGED"
                note = f"  ({a['problem']})" if a["problem"] else ""
                print(f"{verdict} {a['from_node']} -> {a['to_node']}{note}")
            if not found:
                print(f"WARNING: the model found nothing in {job['job_id']}")
            arrows += found
        return arrows

    @task
    def save_snapshot(jobs: list[dict], catalog: dict, llm_arrows: list[dict]) -> None:
        today = datetime.now(timezone.utc).date()
        job_cols = ["job_id", "schedule", "is_paused", "last_state", "last_run_at", "code"]
        arrow_cols = ["from_node", "arrow_type", "to_node", "source", "evidence", "trusted", "problem"]
        arrows = catalog["arrows"] + llm_arrows

        # One transaction: if anything fails, the old snapshot stays as it was.
        with PostgresHook(postgres_conn_id="fuelco").get_conn() as conn, conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS buddy")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS buddy.jobs (
                    snapshot_date DATE NOT NULL,
                    job_id        TEXT NOT NULL,
                    schedule      TEXT,
                    is_paused     BOOLEAN,
                    last_state    TEXT,
                    last_run_at   TIMESTAMPTZ,
                    code          TEXT,
                    PRIMARY KEY (snapshot_date, job_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS buddy.arrows (
                    snapshot_date DATE    NOT NULL,
                    from_node     TEXT    NOT NULL,
                    arrow_type    TEXT    NOT NULL,
                    to_node       TEXT    NOT NULL,
                    source        TEXT    NOT NULL,
                    evidence      TEXT,
                    trusted       BOOLEAN NOT NULL,
                    problem       TEXT,
                    PRIMARY KEY (snapshot_date, from_node, arrow_type, to_node)
                )
                """
            )
            for table, cols, rows in [("jobs", job_cols, jobs), ("arrows", arrow_cols, arrows)]:
                # Clear today's rows (so reruns are safe) and anything too old.
                cur.execute(
                    f"DELETE FROM buddy.{table} WHERE snapshot_date = %s OR snapshot_date <= %s - {KEEP_DAYS}",
                    (today, today),
                )
                marks = ", ".join(["%s"] * (len(cols) + 1))
                cur.executemany(
                    f"INSERT INTO buddy.{table} (snapshot_date, {', '.join(cols)}) VALUES ({marks})",
                    [(today, *(row[c] for c in cols)) for row in rows],
                )
        trusted = sum(a["trusted"] for a in arrows)
        print(f"Saved {len(jobs)} jobs and {len(arrows)} arrows, {trusted} trusted")

    jobs = get_jobs()
    catalog = get_catalog()
    save_snapshot(jobs, catalog, read_code(jobs, catalog))


harvest_metadata()
