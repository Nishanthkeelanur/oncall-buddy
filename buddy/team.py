"""Triage and the investigator working together, so they can be scored against one prompt.

`diagnose()` is one prompt that does everything. This is the other way: triage picks the
type from the log alone, then the investigator digs into that type with its fixed tools.
The answer comes back in the same shape, so the same scoring works on both and the evals
can say plainly whether the pair is worth the extra calls.
"""
from buddy.investigator import investigate
from buddy.safety import new_incident
from buddy.tools import TOOLS
from buddy.triage import triage

PROMPT_VERSION = "1"

# Some tools ask the database things a saved case never recorded. They answer honestly
# rather than guessing, so the investigator can see it has nothing to go on.
NOT_RECORDED = [["not recorded for this case"]]


def diagnose_as_team(case: dict, incident: str | None = None) -> dict:
    """Triage, then investigate. Returns the same keys as diagnose()'s answer."""
    incident = incident or new_incident(case["job_id"])
    sorted_out = triage(case, incident=incident)
    problem_type = sorted_out.answer["type"]

    dug = investigate(
        case, problem_type, case_reader(case),
        tables=sorted(case["columns_now"]), jobs=[case["job_id"]], incident=incident,
    )
    return {
        "cause": dug["finding"],
        "type": problem_type,
        "type_from": sorted_out.answer["type_from"],
        "model_type": sorted_out.answer["model_type"],
        "next_step": dug["next_step"],
        "triage_reason": sorted_out.answer["reason"],
        "checks": dug["checks"],
        "steps": dug["steps"],
        "stopped": dug["stopped"],
        "tokens_in": sorted_out.tokens_in + sum(s.get("tokens_in", 0) for s in dug["steps"]),
        "attempts": sorted_out.attempts,
        "model": sorted_out.model,
    }


def case_reader(case: dict):
    """Answers the fixed tools from a saved case instead of the database.

    The tools keep their own SQL, so a reader is matched to a tool by that SQL rather
    than by guessing from the text. A case holds columns and one run, so `get_columns`
    and `compare_snapshots` can be answered properly, `recent_runs` only for this one
    run, and `count_rows` and `last_loaded` not at all.
    """
    def columns(table: str) -> list[list[str]]:
        return [[column] for column in case["columns_now"].get(table, [])]

    def changes(target: str) -> list[list[str]]:
        before = case["columns_before"].get(target, [])
        now = case["columns_now"].get(target, [])
        return (
            [["before", column] for column in before]
            + [["now", column] for column in now]
        ) or NOT_RECORDED

    def runs(job: str) -> list[list[str]]:
        return [[job, case["state"], "this run"]]

    answers = {
        "get_columns": columns,
        "compare_snapshots": changes,
        "recent_runs": runs,
        "count_rows": lambda target: NOT_RECORDED,
        "last_loaded": lambda target: NOT_RECORDED,
    }

    def reader(sql: str, params: list) -> list[list]:
        flat = " ".join(sql.split())
        for name, tool in TOOLS.items():
            template = tool["sql"]
            if "{table}" in template:
                # The target is already inside the SQL, so try each known table.
                for table in case["columns_now"]:
                    if flat == " ".join(template.format(table=table).split()):
                        return answers[name](table)
            elif flat == " ".join(template.split()):
                return answers[name](params[0] if params else "")
        # Every tool's SQL is in TOOLS, so this means a tool was added without a reader.
        raise KeyError(f"No case answer for this SQL, so a tool is missing one: {flat[:60]}")

    return reader
