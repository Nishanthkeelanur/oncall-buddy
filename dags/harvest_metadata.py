"""Nightly harvester: builds the on-call buddy's arrow table.

1. get_jobs      asks Airflow which jobs exist and how they last ran
2. get_catalog   asks Postgres which tables exist and what feeds each view
3. read_code     asks the LLM which tables each job reads and writes,
                 then checks every answer with plain code
4. save_snapshot saves it all under today's date and keeps 3 days

Every arrow points the way the data flows:
    raw_prices -> build_daily_averages -> daily_averages
So following arrows forward from a broken job shows everything it affects.

Every question to the LLM goes through buddy.switchboard, which picks the model, takes
out passwords, checks the limits and the kill switch, and records the call.
"""
import ast
import re
from datetime import datetime, timezone
from pathlib import Path

import requests
from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import Connection, dag, task
from airflow.sdk.exceptions import AirflowSkipException

from buddy.safety import NotAllowed, new_incident
from buddy.switchboard import BadReply, ask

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

# Sent back when the model's quote fails the check. Only the quote is asked for again:
# the link itself already passed the "is it a real table?" check.
RETRY_PROMPT = """You read this job's code before and said it {action} `{name}`.
To show it, you copied this line:

{evidence}

That is wrong: {problem}.

Copy the one line from the code below that shows the job {action} `{name}`, exactly as it
appears, changing nothing. If no line shows it, leave "evidence" empty.

Code:
"""

RETRY_SHAPE = {
    "type": "object",
    "properties": {"evidence": {"type": "string"}},
    "required": ["evidence"],
    "additionalProperties": False,
}

# Only a bad quote is worth asking about again. A name that is not a real table, or a link
# only one of the two reads found, is not something a better quote can fix.
RETRYABLE = ("evidence is not in the code", "evidence does not mention it")

# The switchboard only accepts a reply that fits this shape.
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


def ask_model(code: str, seed: int, incident: str) -> dict:
    """One read of one job. Returns {(action, name): evidence}."""
    links = ask("lineage", PROMPT + code, REPLY_SHAPE, incident=incident, seed=seed).answer["links"]
    return {(x["action"], clean_name(x["name"])): x["evidence"] for x in links}


def squash(text: str) -> str:
    """All whitespace removed, and a comma dropped where it sits right before a closing
    bracket. A model re-wraps a quote it copied from wrapped code, so "insert_rows(\n
    table=" comes back as "insert_rows(table=", and it leaves out the trailing comma that
    wrapped code puts before the bracket. Forgiving just those two things lets such a quote
    match. Nothing else is ignored, so a quote that is not in the code still fails."""
    squashed = "".join(text.split())
    for bracket in ")]}":
        squashed = squashed.replace("," + bracket, bracket)
    return squashed


def unescape(evidence: str) -> str:
    """Some replies escape the quotes inside the line they copied, giving \\" for "."""
    return evidence.replace('\\"', '"').replace("\\'", "'")


# What plain SQL says a job does. Checkable facts go to Python, not to the model.
WRITE_PATTERNS = [
    (r"\bINSERT\s+INTO\s+([A-Za-z_][\w.]*)", "INSERT INTO"),
    (r"\bCREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+([A-Za-z_][\w.]*)", "CREATE TABLE"),
    (r"\bCREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+([A-Za-z_][\w.]*)", "CREATE VIEW"),
    (r"\bUPDATE\s+([A-Za-z_][\w.]*)\s+SET\b", "UPDATE"),
    (r"\bDELETE\s+FROM\s+([A-Za-z_][\w.]*)", "DELETE FROM"),
    (r"\bTRUNCATE\s+(?:TABLE\s+)?([A-Za-z_][\w.]*)", "TRUNCATE"),
]
READ_PATTERNS = [
    (r"\bFROM\s+([A-Za-z_][\w.]*)", "FROM"),
    (r"\bJOIN\s+([A-Za-z_][\w.]*)", "JOIN"),
]


def text_in_code(tree: ast.AST) -> list[str]:
    """Every string in the code, including the fixed parts of an f-string."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            found.append("".join(part.value for part in node.values
                                 if isinstance(part, ast.Constant) and isinstance(part.value, str)))
    return found


def table_arguments(tree: ast.AST) -> list[tuple[str, str]]:
    """hook.insert_rows(table="stations", ...) names the table it writes in plain sight."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "table" and isinstance(keyword.value, ast.Constant):
                    called = node.func.attr if isinstance(node.func, ast.Attribute) else "call"
                    found.append((str(keyword.value.value), f"{called}(table=...)"))
    return found


def what_the_code_says(code: str) -> dict[tuple[str, str], str]:
    """{(action, name): why}, for what the code itself plainly does. Nothing is guessed:
    only SQL that names a table outright, and a table= argument. A file written through a
    constant, such as REPORT_PATH, is not in here; see names_standing_for."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    plain = {}
    for text in text_in_code(tree):
        one_line = " ".join(text.split())
        for pattern, label in WRITE_PATTERNS:
            for found in re.finditer(pattern, one_line, re.I):
                plain.setdefault(("writes", clean_name(found.group(1))), f"{label} in the job's SQL")
        # "DELETE FROM x" must not read as "FROM x".
        without_delete = re.sub(r"\bDELETE\s+FROM\s+[A-Za-z_][\w.]*", " ", one_line, flags=re.I)
        for pattern, label in READ_PATTERNS:
            for found in re.finditer(pattern, without_delete, re.I):
                plain.setdefault(("reads", clean_name(found.group(1))), f"{label} in the job's SQL")
    for name, why in table_arguments(tree):
        plain.setdefault(("writes", clean_name(name)), why)
    return plain


def names_standing_for(code: str, name: str) -> set[str]:
    """Constants whose value mentions name, such as
    REPORT_PATH = Path("/opt/airflow/logs/reports/cheapest_by_region.csv"). A job that writes
    through such a constant has no line holding both the file name and the write, so the
    quote can only name the constant."""
    standing = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return standing
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and name in (ast.get_source_segment(code, node) or ""):
            standing |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return standing


def find_problem(name: str, evidence: str, code: str, tables: list[str]) -> str | None:
    """Check one answer with plain code. Returns what is wrong, or None."""
    is_file = "." in name
    if not is_file and name not in tables:
        return "no such table or view"
    if name not in code:
        return "name is not in the code"
    evidence = unescape(evidence)
    if not evidence.strip() or squash(evidence) not in squash(code):
        return "evidence is not in the code"
    if name not in evidence:
        if any(re.search(rf"\b{re.escape(var)}\b", evidence) for var in names_standing_for(code, name)):
            return None
        return "evidence does not mention it"
    return None


def ask_again(arrow: dict, code: str, tables: list[str], incident: str) -> None:
    """One more go at a bad quote, telling the model what was wrong with the last one.
    Changes the arrow in place if the new quote passes. Python has already had its say:
    this only runs where Python could not settle the link itself."""
    reads = arrow["arrow_type"] == "read by"
    action, name = ("reads", arrow["from_node"]) if reads else ("writes", arrow["to_node"])
    prompt = RETRY_PROMPT.format(
        action=action, name=name, evidence=arrow["evidence"], problem=arrow["problem"]
    )
    answer = ask("lineage", prompt + code, RETRY_SHAPE, incident=incident).answer
    evidence = answer["evidence"]
    problem = find_problem(name, evidence, code, tables)
    if problem is None:
        arrow.update(evidence=evidence, trusted=True, problem=None)
    else:
        arrow["problem"] = f"{arrow['problem']}, and the second quote was no better"


def check_answers(job_id: str, code: str, tables: list[str], first: dict, second: dict) -> list[dict]:
    """Turn two reads of the same job into arrows, trusted only if they pass."""
    arrows = []
    plain = what_the_code_says(code)
    for action, name in sorted(first.keys() | second.keys()):
        key = (action, name)
        if (action, name) in plain:
            # Python read the code and saw this itself, so the model's quote does not matter
            # and neither does whether both reads found it.
            arrows.append(
                {
                    "from_node": name if action == "reads" else job_id,
                    "arrow_type": "read by" if action == "reads" else "writes",
                    "to_node": job_id if action == "reads" else name,
                    "source": "llm",  # the model said it; Python confirmed it
                    "evidence": plain[(action, name)],
                    "trusted": True,
                    "problem": None,
                }
            )
            continue
        # Each job is read twice, so there can be two quotes. Try both: the model often
        # copies the right line on one read and the wrong line on the other.
        quotes = [q for q in (first.get(key), second.get(key)) if q] or [""]
        evidence, problem = quotes[0], find_problem(name, quotes[0], code, tables)
        for other in quotes[1:]:
            if problem is None:
                break
            if find_problem(name, other, code, tables) is None:
                evidence, problem = other, None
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
            incident = new_incident(f"harvest-{job['job_id']}")
            try:
                first, second = (ask_model(code, seed, incident) for seed in (1, 2))
            except NotAllowed as error:
                # Skipping keeps the last snapshot, which beats saving one with no arrows.
                raise AirflowSkipException(f"No snapshot tonight. {error}") from error
            found = check_answers(job["job_id"], code, catalog["tables"], first, second)
            for arrow in found:
                if arrow["problem"] in RETRYABLE:
                    try:
                        ask_again(arrow, code, catalog["tables"], incident)
                    except (NotAllowed, BadReply) as error:
                        # A failed retry only leaves the arrow flagged, which it already was.
                        arrow["problem"] = f"{arrow['problem']}, and the retry failed: {error}"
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
