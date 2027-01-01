"""Scores the buddy against problems where we already know the answer.

evals/cases/B01.yaml    what the buddy gets to see
evals/answers/B01.yaml  the right answer, which is never sent to a model
evals/results.csv       one row for every run, so scores can be compared over time
"""
import csv
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import yaml

from buddy.diagnose import NEXT_STEPS, PROMPT_VERSION, TYPES, build_prompt, diagnose
from buddy.switchboard import BadReply

EVALS = Path(__file__).parent.parent / "evals"
CHECKS = ["right_type", "right_cause", "right_next_step", "no_made_up_names"]
COLUMNS = [
    "when", "commit", "prompt_version", "model", "case", "repeat", *CHECKS,
    "type", "next_step", "cause", "attempts", "tokens_in", "tokens_out", "seconds",
]


def load(folder: str) -> dict[str, dict]:
    """Every YAML file in evals/cases or evals/answers, by ID."""
    files = sorted((EVALS / folder).glob("*.yaml"))
    return {f.stem: yaml.safe_load(f.read_text(encoding="utf-8")) for f in files}


def mentions(text: str, word: str) -> bool:
    """Whole words only, so "avg_price_pence" doesn't count as "avg_price"."""
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE) is not None


def made_up_names(cause: str, evidence: str) -> list[str]:
    """Names like this_one in the answer that appear nowhere in the evidence."""
    names = set(re.findall(r"\b[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+\b", cause)) - set(TYPES) - set(NEXT_STEPS)
    return sorted(name for name in names if not mentions(evidence, name))


def score(diagnosis: dict, answer: dict, evidence: str) -> dict[str, bool]:
    """Each item in must_mention is a word, or a list of words where any one will do."""
    cause = diagnosis["cause"]
    groups = [[item] if isinstance(item, str) else item for item in answer["must_mention"]]
    return {
        "right_type": diagnosis["type"] == answer["type"],
        "right_cause": all(any(mentions(cause, word) for word in group) for group in groups),
        "right_next_step": diagnosis["next_step"] == answer["next_step"],
        "no_made_up_names": not made_up_names(cause, evidence),
    }


def run(repeats: int, only: str | None = None) -> list[dict]:
    """Run the cases, print each result, and add a row for each to results.csv."""
    cases, answers = load("cases"), load("answers")
    if only:
        if only not in cases:
            raise SystemExit(f"No case called '{only}'. There are: {', '.join(cases)}.")
        cases = {only: cases[only]}

    results_path = EVALS / "results.csv"
    try:
        # Opened before the first question, so a locked file doesn't waste a whole run.
        file = results_path.open("a", newline="", encoding="utf-8")
    except PermissionError:
        raise SystemExit(f"Can't write to {results_path}. Close it if it's open in Excel.")

    rows, commit = [], current_commit()
    with file:
        writer = csv.DictWriter(file, COLUMNS)
        if file.tell() == 0:
            writer.writeheader()
        for case_id, case in cases.items():
            for repeat in range(1, repeats + 1):
                row = {
                    "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "commit": commit,
                    "prompt_version": PROMPT_VERSION,
                    "case": case_id,
                    "repeat": repeat,
                    **run_one(case, answers[case_id]),
                }
                writer.writerow(row)
                file.flush()
                rows.append(row)
                print_row(row, answers[case_id])
    print_totals(rows)
    return rows


def run_one(case: dict, answer: dict) -> dict:
    try:
        reply = diagnose(case)
    except BadReply as error:
        # The model's fault, so it counts as wrong. If Ollama is down the run stops instead.
        return {**dict.fromkeys(CHECKS, False), "cause": f"NO USABLE ANSWER: {error}"}
    return {
        **score(reply.answer, answer, build_prompt(case)),
        **reply.answer,
        "model": reply.model,
        "attempts": reply.attempts,
        "tokens_in": reply.tokens_in,
        "tokens_out": reply.tokens_out,
        "seconds": round(reply.seconds, 1),
    }


def passed(row: dict) -> bool:
    return all(row[check] for check in CHECKS)


def print_row(row: dict, answer: dict) -> None:
    print(f"\n{row['case']} run {row['repeat']}: {'PASS' if passed(row) else 'FAIL'}")
    print(f"  Said: {row['cause']}")
    if not row["right_type"]:
        print(f"  Wrong type: {row.get('type')}, should be {answer['type']}")
    if not row["right_cause"]:
        print(f"  Cause should mention: {answer['must_mention']}")
    if not row["right_next_step"]:
        print(f"  Wrong next step: {row.get('next_step')}, should be {answer['next_step']}")
    if not row["no_made_up_names"]:
        print("  Used a name that isn't in the evidence, or gave no usable answer")


def print_totals(rows: list[dict]) -> None:
    print("\n--- Score ---")
    for check in CHECKS:
        right = sum(row[check] for row in rows)
        print(f"{check.replace('_', ' ').capitalize():<18} {right} of {len(rows)}")
    print(f"{'All four right':<18} {sum(passed(row) for row in rows)} of {len(rows)}")


def current_commit() -> str:
    """The git commit, with "-changed" if the code or cases have changed since."""

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=EVALS, capture_output=True, text=True, check=True).stdout.strip()

    try:
        commit = git("rev-parse", "--short", "HEAD")
        changed = git("status", "--porcelain", "--", "../buddy", "cases", "answers")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{commit}-changed" if changed else commit
