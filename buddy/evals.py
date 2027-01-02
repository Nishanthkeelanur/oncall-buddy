"""Scores the buddy against problems where we already know the answer.

evals/cases/B01.yaml    what the buddy gets to see
evals/answers/B01.yaml  the right answer, which is never sent to a model
evals/results.csv       one row for every run, so scores can be compared over time
"""
import csv
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

import yaml

from buddy.diagnose import NEXT_STEPS, PROMPT_VERSION, TYPES, build_prompt, diagnose
from buddy.team import diagnose_as_team
from buddy.safety import new_incident
from buddy.switchboard import BadReply, ask
from buddy.trace import labels

EVALS = Path(__file__).parent.parent / "evals"
CHECKS = ["right_type", "right_cause", "right_next_step", "no_made_up_names"]
# What is being compared.
#   single        one prompt that does everything
#   team          triage, then the investigator
#   team_labelled the investigator given the right label, so triage's worth can be seen
#   team_code     the team, with the investigator also given the job's code, which no tool
#                 fetches and the single prompt is handed. The like-for-like comparison.
APPROACHES = ("single", "team", "team_labelled", "team_code")
COLUMNS = [
    "when", "commit", "prompt_version", "approach", "model", "case", "repeat", *CHECKS,
    "type", "next_step", "cause", "attempts", "tokens_in", "tokens_out", "seconds",
    "type_from", "model_type", "model_right_type", "case_hash", "cost", "calls",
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
    """Each item in must_mention is a word, or a list of words where any one will do.

    next_step can also be a list, when more than one answer is reasonable.
    """
    cause = diagnosis["cause"]
    groups = [[item] if isinstance(item, str) else item for item in answer["must_mention"]]
    steps = [answer["next_step"]] if isinstance(answer["next_step"], str) else answer["next_step"]
    # An answer that says nothing is never right, whatever must_mention asks for. The two
    # healthy cases ask for nothing, because the right answer is that nothing is wrong, and
    # every phrase in an empty list is trivially present in an empty string. That let an
    # investigation which ran out of checks and concluded nothing score a clean pass on
    # exactly the cases where staying quiet is correct. Saying nothing and saying nothing
    # is wrong are different answers, and only the second one is an answer.
    said_something = bool(cause.strip())
    return {
        "right_type": diagnosis["type"] == answer["type"],
        "right_cause": said_something and all(any(mentions(cause, word) for word in group)
                                              for group in groups),
        "right_next_step": diagnosis["next_step"] in steps,
        "no_made_up_names": not made_up_names(cause, evidence),
    }


def run(repeats: int, only: str | None = None, model: str | None = None,
        approach: str = "single", provider: str | None = None) -> list[dict]:
    """Run the cases, print each result, and add a row for each to results.csv."""
    if approach not in APPROACHES:
        raise SystemExit(f"Approach must be one of: {', '.join(APPROACHES)}.")
    cases, answers = load("cases"), load("answers")
    if only:
        cases = {only: pick(cases, only)}

    results_path = EVALS / "results.csv"
    try:
        # Opened before the first question, so a locked file doesn't waste a whole run.
        file = results_path.open("a", newline="", encoding="utf-8")
    except PermissionError:
        raise SystemExit(f"Can't write to {results_path}. Close it if it's open in Excel.")

    rows, commit = [], current_commit()
    test_run = f"eval {datetime.now():%Y-%m-%d %H:%M:%S}"
    with file:
        writer = csv.DictWriter(file, COLUMNS)
        if file.tell() == 0:
            writer.writeheader()
        for case_id, case in cases.items():
            for repeat in range(1, repeats + 1):
                with labels(
                    test_run=test_run, case=case_id, repeat=str(repeat), commit=commit, prompt_version=PROMPT_VERSION
                ):
                    result = run_one(case, answers[case_id], model, approach, provider)
                row = {
                    "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "commit": commit,
                    "prompt_version": PROMPT_VERSION,
                    "case": case_id,
                    "repeat": repeat,
                    "approach": approach,
                    "case_hash": case_hash(case, answers[case_id]),
                    **result,
                }
                writer.writerow(row)
                file.flush()
                rows.append(row)
                print_row(row, answers[case_id])
    print_totals(rows)
    return rows


def pick(cases: dict[str, dict], case_id: str) -> dict:
    if case_id not in cases:
        raise SystemExit(f"No case called '{case_id}'. There are: {', '.join(cases)}.")
    return cases[case_id]


def why(case_id: str) -> None:
    """Diagnose one case, then ask the model why it chose that type. Not scored or saved.

    Treat the explanation as a clue. A model makes up its reasons afterwards, so
    they may not be what really led to its answer.
    """
    case = pick(load("cases"), case_id)
    right_type = load("answers")[case_id]["type"]
    incident = new_incident(case_id)
    diagnosis = diagnose(case, incident=incident).answer
    chosen = diagnosis["model_type"]
    said = {key: diagnosis[key] for key in ("cause", "next_step")} | {"type": chosen}
    question = f'Why did you choose the type "{chosen}"?'
    if chosen != right_type:
        question = f'Why did you choose the type "{chosen}" and not "{right_type}"?'
    reply = ask(
        "diagnosis",
        f"{build_prompt(case)}\nYou have already answered:\n{json.dumps(said)}\n\n"
        f"{question} In two to four sentences of plain text, quote the words in the "
        "instructions or the evidence that led you to it.",
        incident=incident,
    )
    print(f"{case_id}: {diagnosis['cause']}\nType: {chosen} (should be {right_type})\n\n{question}\n{reply.answer}")


def case_hash(case: dict, answer: dict) -> str:
    """Changes whenever a case or its answer does, so old scores aren't mixed with new ones."""
    return hashlib.sha256(json.dumps([case, answer], sort_keys=True).encode()).hexdigest()[:8]


def run_one(case: dict, answer: dict, model: str | None, approach: str = "single",
            provider: str | None = None) -> dict:
    if approach != "single":
        return run_one_as_team(case, answer, model, approach)
    try:
        reply = diagnose(case, model, provider=provider)
    except BadReply as error:
        # The model's fault, so it counts as wrong. If Ollama is down the run stops instead.
        return {**dict.fromkeys([*CHECKS, "model_right_type"], False), "cause": f"NO USABLE ANSWER: {error}", "model": model}
    return {
        **score(reply.answer, answer, build_prompt(case)),
        **reply.answer,
        "model_right_type": reply.answer["model_type"] == answer["type"],
        "model": reply.model,
        "attempts": reply.attempts,
        "tokens_in": reply.tokens_in,
        "tokens_out": reply.tokens_out,
        "seconds": round(reply.seconds, 1),
        "cost": reply.cost,
        "calls": reply.attempts,
    }


def run_one_as_team(case: dict, answer: dict, model: str | None, approach: str = "team") -> dict:
    """The same case, answered by triage and the investigator instead of one prompt.

    Scored by exactly the same checks, so the two approaches can be compared. The
    investigator makes several calls, so seconds and tokens are the whole team's.
    """
    started = time.monotonic()
    try:
        said = diagnose_as_team(
            case,
            # The right label comes from the answer file, which no model ever sees.
            given_type=answer["type"] if approach == "team_labelled" else None,
            with_code=approach == "team_code",
        )
    except BadReply as error:
        return {**dict.fromkeys([*CHECKS, "model_right_type"], False),
                "cause": f"NO USABLE ANSWER: {error}", "model": model}
    return {
        **score(said, answer, build_prompt(case)),
        **{key: said[key] for key in ("cause", "type", "next_step", "type_from", "model_type")},
        "model_right_type": said["model_type"] == answer["type"],
        "model": said["model"],
        "attempts": said["attempts"],
        "tokens_in": said["tokens_in"],
        "tokens_out": said["tokens_out"],
        "calls": said["calls"],
        "seconds": round(time.monotonic() - started, 1),
        "cost": 0.0,  # the team is local, so the ledger is where any paid call shows up
    }


def passed(row: dict) -> bool:
    return all(row[check] for check in CHECKS)


def print_row(row: dict, answer: dict) -> None:
    print(f"\n{row['case']} run {row['repeat']}: {'PASS' if passed(row) else 'FAIL'}")
    print(f"  Said: {row['cause']}")
    if row.get("type_from") == "rule":
        print(f"  Type set by a rule: {row['type']} (the model said {row['model_type']})")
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
    alone = sum(row["model_right_type"] for row in rows)
    print(f"{'All four right':<18} {sum(passed(row) for row in rows)} of {len(rows)}")
    print(f"\nWithout the rules, the model got the type right {alone} of {len(rows)} times.")


def compare() -> None:
    """One line per model, from every saved run of the current prompt and cases.

    The type is the model's own, without the rules, so this compares models only.
    Scores are only comparable between models that have run the same number of cases.
    """
    answers = load("answers")
    current = {case_id: case_hash(case, answers[case_id]) for case_id, case in load("cases").items()}
    with (EVALS / "results.csv").open(newline="", encoding="utf-8") as file:
        rows = [
            row for row in csv.DictReader(file)
            if row["prompt_version"] == PROMPT_VERSION and row["case_hash"] == current.get(row["case"])
        ]
    checks = {"Type": "model_right_type", "Cause": "right_cause", "Next step": "right_next_step", "Real names": "no_made_up_names"}
    print(f"Prompt version {PROMPT_VERSION}, without the rules\n")
    print(f"{'Model':<24}{'Cases':>6}{'Runs':>6}" + "".join(f"{name:>12}" for name in checks) + f"{'Seconds':>10}")
    for model in sorted({row["model"] for row in rows}):
        mine = [row for row in rows if row["model"] == model]
        scores = "".join(f"{sum(row[c] == 'True' for row in mine) / len(mine):>12.0%}" for c in checks.values())
        # The median, because the first answer also includes loading the model
        seconds = [float(row["seconds"]) for row in mine if row["seconds"]]
        print(f"{model:<24}{len({row['case'] for row in mine}):>6}{len(mine):>6}{scores}{median(seconds) if seconds else 0:>10.1f}")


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
