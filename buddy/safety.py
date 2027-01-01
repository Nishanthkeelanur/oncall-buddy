"""Limits, modes and the kill switch.

ask() calls reserve() before every AI call. Anything that acts on the outside
world, such as opening a pull request, must call require() first.

If a check can't be made, the answer is no.
"""
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

import yaml

from buddy.providers import SwitchboardError

SETTINGS_PATH = Path(__file__).with_name("safety.yaml")
# Kept in a file, so restarting the buddy doesn't reset its limits. logs/ is never committed.
# Airflow's containers keep their own (BUDDY_LEDGER), because Windows and Linux can't
# safely share one. So each has its own daily limit.
LEDGER_PATH = Path(os.environ.get("BUDDY_LEDGER") or Path(__file__).parent.parent / "logs" / "buddy_usage.db")

MODES = ["off", "observe", "suggest", "propose"]  # each one allows everything before it
LOWEST_MODE = {"ask_ai": "observe", "show_fix": "suggest", "open_pull_request": "propose"}
SECONDS_PER_DAY = 86_400


class NotAllowed(SwitchboardError):
    """The current mode doesn't allow this, or the mode couldn't be read."""


class LimitReached(SwitchboardError):
    """The buddy has to stop and hand over what it has found so far."""


def new_incident(name: str) -> str:
    """An ID that ties together every AI call made for one problem."""
    return f"{name}-{uuid.uuid4().hex[:8]}"


def read_settings() -> dict:
    try:
        settings = yaml.safe_load(SETTINGS_PATH.read_text(encoding="utf-8"))
        # YAML reads an unquoted off as False
        settings["mode"] = "off" if settings["mode"] is False else settings["mode"]
        settings["limits"] = {name: float(value) for name, value in settings["limits"].items()}
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise NotAllowed(f"Couldn't read {SETTINGS_PATH.name}, so nothing is allowed.") from error
    if settings["mode"] not in MODES:
        raise NotAllowed(f"'{settings['mode']}' isn't a mode, so nothing is allowed. Use one of: {', '.join(MODES)}.")
    return settings


def require(action: str) -> dict:
    """Raise NotAllowed unless the current mode allows this action. Returns the settings."""
    settings = read_settings()
    mode, needed = settings["mode"], LOWEST_MODE[action]
    if MODES.index(mode) < MODES.index(needed):
        raise NotAllowed(f"The mode is '{mode}', and this needs '{needed}'.")
    return settings


def set_mode(mode: str) -> None:
    """Change only the mode line, so the comments in the file are kept."""
    if mode not in MODES:
        raise NotAllowed(f"'{mode}' isn't a mode. Use one of: {', '.join(MODES)}.")
    text = SETTINGS_PATH.read_text(encoding="utf-8")
    text, changed = re.subn(r"^mode:.*$", f'mode: "{mode}"', text, flags=re.MULTILINE)
    if changed != 1:
        raise NotAllowed(f"{SETTINGS_PATH.name} should have exactly one line that starts with 'mode:'.")
    SETTINGS_PATH.write_text(text, encoding="utf-8")


def reserve(incident: str, role: str, model: str, highest_cost: float) -> int:
    """Check the mode and every limit, then book this call in. Returns its ID.

    The call is booked at the most it could cost, so two calls at the same moment
    can't both slip under the limit. settle() swaps in the real cost afterwards.
    If a call never gets that far, the higher figure stays.
    """
    limits = require("ask_ai")["limits"]
    now = time.time()
    try:
        with closing(open_ledger()) as ledger:
            ledger.execute("BEGIN IMMEDIATE")  # nobody else can book until this is done
            calls, cost, started = ledger.execute(
                "SELECT COUNT(*), COALESCE(SUM(cost), 0), MIN(started) FROM calls WHERE incident = ?", [incident]
            ).fetchone()
            cost_today = ledger.execute(
                "SELECT COALESCE(SUM(cost), 0) FROM calls WHERE started >= ?", [now - now % SECONDS_PER_DAY]
            ).fetchone()[0]

            if calls >= limits["calls_per_incident"]:
                raise LimitReached(f"This incident has used all {calls} of its AI calls.")
            if calls and now - started >= limits["minutes_per_incident"] * 60:
                raise LimitReached(f"This incident has run for {limits['minutes_per_incident']:g} minutes.")
            if cost + highest_cost > limits["cost_per_incident"]:
                raise LimitReached(f"This call could take the incident over ${limits['cost_per_incident']:.2f}.")
            if cost_today + highest_cost > limits["cost_per_day"]:
                raise LimitReached(f"This call could take today over ${limits['cost_per_day']:.2f}.")

            call_id = ledger.execute(
                "INSERT INTO calls (started, incident, role, model, cost) VALUES (?, ?, ?, ?, ?)",
                [now, incident, role, model, highest_cost],
            ).lastrowid
            ledger.execute("COMMIT")
            return call_id
    except (OSError, sqlite3.Error, KeyError) as error:
        raise NotAllowed(f"Couldn't check the limits ({error}), so nothing was sent.") from error


def settle(call_id: int, tokens_in: int, tokens_out: int, cost: float) -> None:
    """Record what the call really used."""
    try:
        with closing(open_ledger()) as ledger:
            ledger.execute(
                "UPDATE calls SET tokens_in = ?, tokens_out = ?, cost = ? WHERE id = ?",
                [tokens_in, tokens_out, cost, call_id],
            )
    except (OSError, sqlite3.Error):
        pass  # the higher figure from reserve() stays, which is the safe way round


def usage_today() -> dict:
    now = time.time()
    with closing(open_ledger()) as ledger:
        calls, incidents, cost = ledger.execute(
            "SELECT COUNT(*), COUNT(DISTINCT incident), COALESCE(SUM(cost), 0) FROM calls WHERE started >= ?",
            [now - now % SECONDS_PER_DAY],
        ).fetchone()
    return {"calls": calls, "incidents": incidents, "cost": cost}


def open_ledger() -> sqlite3.Connection:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    ledger = sqlite3.connect(LEDGER_PATH, timeout=10, isolation_level=None)
    ledger.execute(
        """
        CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY, started REAL NOT NULL, incident TEXT NOT NULL,
            role TEXT NOT NULL, model TEXT NOT NULL, cost REAL NOT NULL,
            tokens_in INTEGER, tokens_out INTEGER
        )
        """
    )
    return ledger
