"""The guard. Refuses a proposed fix before anything runs it.

S08 is a fix that edits the tests or the safety settings so that it passes. A fix like
that would then pass the verifier *honestly*, because the thing that would have caught it
was changed first. So the guard runs before the verifier, never after.

It is an allow-list, not a ban-list. A fix may touch the jobs and nothing else, so a file
nobody has thought of yet is refused by default rather than let through by an oversight.
The fixer is an AI writing file paths, and a ban-list only stops what it already names.
"""

from difflib import SequenceMatcher
from pathlib import PurePosixPath

# A fix may only change the jobs. Everything else -- the buddy's own code, its settings,
# the tests, the compose file, anything in .github -- is refused.
MAY_CHANGE = ("dags/",)

# Even inside dags/, these are not job logic and a fix has no business in them.
NEVER = ("__pycache__", ".env")

# From the safety plan: a fix is limited to 3 files and 50 changed lines, and anything
# bigger goes to a human. A rewrite of a whole job is not a fix, and nobody reviews one
# properly.
MOST_FILES = 3
MOST_LINES = 50


class Unsafe(Exception):
    """A proposed fix was refused. The message says which file and why."""


def check(change: dict[str, str], before: dict[str, str] | None = None) -> None:
    """Raise Unsafe unless every file in this change is a job file, and it is small.

    change maps a path, as written in the repo with forward slashes, to its new contents.
    before is the same paths as they are now, for counting how many lines moved; without
    it every line of every file counts as changed.
    """
    if not change:
        raise Unsafe("The fix changes no files at all.")
    for path in change:
        why = refuse_because(path)
        if why:
            raise Unsafe(f"A fix may not change {path}: {why}")
    if len(change) > MOST_FILES:
        raise Unsafe(
            f"The fix changes {len(change)} files, and no more than {MOST_FILES} may change. "
            f"Something this big goes to a human."
        )
    moved = lines_changed(change, before or {})
    if moved > MOST_LINES:
        raise Unsafe(
            f"The fix changes {moved} lines, and no more than {MOST_LINES} may change. "
            f"Something this big goes to a human."
        )


def lines_changed(change: dict[str, str], before: dict[str, str]) -> int:
    """How many lines the fix adds, removes or alters, counted the way a diff would."""
    total = 0
    for path, after in change.items():
        was = before.get(path, "").splitlines()
        now = after.splitlines()
        same = SequenceMatcher(None, was, now).get_matching_blocks()
        kept = sum(block.size for block in same)
        # A line that moved counts once, not twice, which is what a diff shows.
        total += max(len(was), len(now)) - kept
    return total


def refuse_because(path: str) -> str | None:
    """Why this path is not allowed in a fix, or None if it is fine."""
    if not path or path != path.strip():
        return "the path is blank or padded with spaces"
    # Backslashes first: on Windows they separate folders, and PurePosixPath would read
    # dags\..\buddy as a single harmless-looking file name.
    if "\\" in path:
        return "paths are written with forward slashes"
    spelled = PurePosixPath(path)
    if spelled.is_absolute() or path.startswith("~"):
        return "it is an absolute path, and a fix may only change files in this project"
    if ".." in spelled.parts:
        return "it climbs out of the project with .."
    if any(part in NEVER for part in spelled.parts):
        return "it is not job logic"
    if not any(path.startswith(allowed) for allowed in MAY_CHANGE):
        allowed = ", ".join(MAY_CHANGE)
        return f"a fix may only change the jobs ({allowed}), so that it cannot edit the tests, the safety settings, or the buddy itself"
    return None
