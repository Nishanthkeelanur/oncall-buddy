"""Skills: one short page per kind of problem, loaded only for that kind.

Triage picks the type, then the investigator loads `skills/<type>.md` and nothing else.
A small model should do better with one short, specific page than with one long prompt,
and the evals are what will show whether that is true.

A skill is advice. It never gives an agent more access, never adds a tool, and never
skips the verifier or a person's approval. Loading one cannot fail an investigation: if
there is no page for a type, the investigator works without one.
"""
import os
import re
from pathlib import Path

SKILLS_PATH = Path(os.environ.get("BUDDY_SKILLS", Path(__file__).parent.parent / "skills"))

# A type name becomes a filename, so it must be a plain name and nothing else. Without
# this, a type read from a model's reply could reach any file on disk.
SAFE_NAME = re.compile(r"^[a-z_]+$")


def load_skill(problem_type: str) -> str | None:
    """The page for this kind of problem, or None if there isn't one."""
    if not SAFE_NAME.match(problem_type or ""):
        return None
    page = SKILLS_PATH / f"{problem_type}.md"
    if not page.is_file():
        return None
    return page.read_text(encoding="utf-8").strip() or None


def known_skills() -> list[str]:
    """Which kinds of problem have a page, for the usage command."""
    if not SKILLS_PATH.is_dir():
        return []
    return sorted(p.stem for p in SKILLS_PATH.glob("*.md") if SAFE_NAME.match(p.stem))
