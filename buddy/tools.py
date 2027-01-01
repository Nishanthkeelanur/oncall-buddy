"""The only things the investigator may do, and the record of what it asked for.

The AI never writes a query. It picks a tool name and one target from a list it was
given, and Python runs the query. Anything else is refused and written to the audit
log. Letting it write its own read-only SQL would be more powerful, but it could then
read any data and send it to a hosted model.

Reading is done by a `reader` the caller passes in: a function that takes SQL and
parameters and returns rows. The DAGs pass one backed by Airflow's PostgresHook. The
tests pass a fake. That keeps this file importable, and testable, without Airflow or a
database.
"""
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from buddy.safety import SwitchboardError

AUDIT_PATH = Path(os.environ.get("BUDDY_AUDIT", "logs/buddy_audit.db"))

# Each tool says what kind of target it takes, so a job name cannot be passed where a
# table is wanted. The SQL is here and nowhere else.
TOOLS = {
    "get_columns": {
        "takes": "table",
        "what": "the column names of one table or view",
        "sql": """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position
        """,
    },
    "count_rows": {
        "takes": "table",
        "what": "how many rows one table has",
        # The table name cannot be a parameter, so it is put in by Python only after
        # being matched against the list of real tables. The AI never supplies it.
        "sql": "SELECT COUNT(*) FROM public.{table}",
    },
    "last_loaded": {
        "takes": "table",
        "what": "when one table was last written to by a job",
        "sql": """
            SELECT MAX(snapshot_date) FROM buddy.arrows
            WHERE to_node = %s AND arrow_type = 'writes'
        """,
    },
    "compare_snapshots": {
        # Arrows have a job at one end and a table at the other, so either name works here.
        "takes": "table or job",
        "what": "what changed about one table between the last two nights",
        "sql": """
            SELECT snapshot_date, from_node, arrow_type, to_node FROM buddy.arrows
            WHERE to_node = %s OR from_node = %s ORDER BY snapshot_date DESC LIMIT 40
        """,
    },
    "recent_runs": {
        "takes": "job",
        "what": "how one job's last few runs ended",
        "sql": """
            SELECT run_id, state, start_date FROM dag_run
            WHERE dag_id = %s ORDER BY start_date DESC LIMIT 5
        """,
    },
}


class Refused(SwitchboardError):
    """The investigator asked for something that is not on its list."""


def describe_tools() -> str:
    """The list the model is shown. It never sees the SQL."""
    return "\n".join(f"  - {name}({tool['takes']}): {tool['what']}" for name, tool in TOOLS.items())


def run_tool(name: str, target: str, reader, *, incident: str, tables: list[str], jobs: list[str]) -> dict:
    """Run one fixed tool, or refuse it and say why.

    tables and jobs are the real ones, looked up by Python. A target that is not in the
    right list is refused even if it exists elsewhere, so a model cannot reach a table by
    asking for it as a job.
    """
    if name not in TOOLS:
        raise refuse(incident, name, target, f"there is no tool called {name!r}")

    tool = TOOLS[name]
    allowed = {"table": tables, "job": jobs, "table or job": [*tables, *jobs]}[tool["takes"]]
    if target not in allowed:
        raise refuse(incident, name, target, f"{target!r} is not a known {tool['takes']}")

    sql = tool["sql"]
    if "{table}" in sql:
        # Safe only because target has just been matched against the real table names.
        rows = reader(sql.format(table=target), [])
    else:
        rows = reader(sql, [target] * sql.count("%s"))

    record(incident, name, target, allowed=True, why=None)
    return {"tool": name, "target": target, "rows": rows}


def refuse(incident: str, name: str, target: str, why: str) -> Refused:
    """Write the refusal down first, then hand back the error to raise."""
    record(incident, name, target, allowed=False, why=why)
    return Refused(f"Refused: {why}. The tools are:\n{describe_tools()}")


def record(incident: str, tool: str, target: str, *, allowed: bool, why: str | None) -> None:
    """Append one line to the audit log. It is only ever added to."""
    with closing(open_audit()) as audit:
        audit.execute(
            "INSERT INTO tool_calls (at, incident, tool, target, allowed, why) VALUES (?, ?, ?, ?, ?, ?)",
            [time.time(), incident, tool, target, int(allowed), why],
        )


def open_audit() -> sqlite3.Connection:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    audit = sqlite3.connect(AUDIT_PATH, timeout=10, isolation_level=None)
    audit.execute(
        """
        CREATE TABLE IF NOT EXISTS tool_calls (
            id INTEGER PRIMARY KEY, at REAL NOT NULL, incident TEXT NOT NULL,
            tool TEXT NOT NULL, target TEXT, allowed INTEGER NOT NULL, why TEXT
        )
        """
    )
    return audit


def audit_trail(incident: str) -> list[dict]:
    """Everything the investigator asked for on one incident, in order."""
    with closing(open_audit()) as audit:
        audit.row_factory = sqlite3.Row
        rows = audit.execute(
            "SELECT at, tool, target, allowed, why FROM tool_calls WHERE incident = ? ORDER BY id",
            [incident],
        ).fetchall()
    return [dict(row) for row in rows]


def as_evidence(results: list[dict]) -> str:
    """What the tools found, for putting in a prompt. Still data, never instructions."""
    if not results:
        return "Nothing has been checked yet."
    return "\n".join(f"{r['tool']}({r['target']}) -> {json.dumps(r['rows'], default=str)}" for r in results)
