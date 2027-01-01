"""Turning the model's answers about a job's code into arrows, and checking them.

Checkable facts go to Python. `what_the_code_says` reads a job's own code and settles what
it reads and writes without asking anything. Only where Python cannot tell does the model's
quoted line decide, and `ask_again` gives the model one more go at a quote that failed.

This lives in buddy/ rather than in the DAG so that it can be tested: importing the DAG
needs Airflow, which is not installed on the PC the tests run on.
"""
import ast
import re

from buddy.switchboard import ask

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


# The harvester's ladder, in order. Python reads the code first and settles what it can;
# these two only ever see what it could not.
RETRY_ROLE = "lineage"              # Qwen again, told what was wrong the first time
LAST_RESORT_ROLE = "lineage_last_resort"   # Claude, once Qwen has failed twice

# What is added to the arrow's problem when a rung fails, so the snapshot says how far it got.
FAILED = {
    RETRY_ROLE: "the second quote was no better",
    LAST_RESORT_ROLE: "Claude did no better",
}


def ask_again(arrow: dict, code: str, tables: list[str], incident: str, role: str = RETRY_ROLE) -> bool:
    """One more go at a bad quote, telling the model what was wrong with the last one.
    Changes the arrow in place if the new quote passes, and returns whether it did.

    Python has already had its say: this only runs where Python could not settle the link
    itself. role picks the rung, so the same asking serves both Qwen's retry and Claude.
    A paid rung costs money per arrow, so only call it once Qwen's free retry has failed."""
    reads = arrow["arrow_type"] == "read by"
    action, name = ("reads", arrow["from_node"]) if reads else ("writes", arrow["to_node"])
    prompt = RETRY_PROMPT.format(
        action=action, name=name, evidence=arrow["evidence"], problem=arrow["problem"]
    )
    answer = ask(role, prompt + code, RETRY_SHAPE, incident=incident).answer
    evidence = answer["evidence"]
    problem = find_problem(name, evidence, code, tables)
    if problem is None:
        # source records which rung settled it, so a snapshot shows what the answer cost.
        arrow.update(evidence=evidence, trusted=True, problem=None,
                     source="claude" if role == LAST_RESORT_ROLE else "llm")
        return True
    arrow["problem"] = f"{arrow['problem']}, and {FAILED[role]}"
    return False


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
