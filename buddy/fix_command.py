"""`buddy fix B01` -- the whole chain, end to end, on one saved case.

    diagnose (local, free) -> fixer (Claude, paid) -> guard (free) -> verifier (free)

It exists so the chain can be run and watched, rather than only unit tested in pieces.
Nothing here decides anything: every step belongs to the module that owns it.

The fixer costs money, so this asks before spending. `--yes` is the answer. Without it,
the command says what it would do and stops, which is also the way to see the chain laid
out without paying for it.
"""

from __future__ import annotations

from buddy.diagnose import diagnose
from buddy.evals import load
from buddy.fixer import NoFix, propose_fix, send_to_verifier
from buddy.guard import Unsafe
from buddy.safety import new_incident
from buddy.switchboard import SwitchboardError


def run(case_id: str, yes: bool = False, verify: bool = True) -> int:
    """Diagnose one case, ask for a fix, check it, and test it. Returns an exit code."""
    cases = load("cases")
    if case_id not in cases:
        print(f"No case called {case_id}. There are: {', '.join(sorted(cases))}.")
        return 2
    case = cases[case_id]
    job_id = case["job_id"]

    if not yes:
        print(f"This would diagnose {case_id} on the local model, which is free, then ask")
        print("Claude Sonnet for a fix, which is not. Add --yes to go ahead.")
        return 0

    incident = new_incident(job_id)
    print(f"Incident {incident}")

    print(f"\n1. Diagnosing {case_id} ({job_id}) on the local model...")
    try:
        found = diagnose(case, incident=incident)
    except SwitchboardError as error:
        print(f"   could not diagnose it: {error}")
        return 1
    cause, problem_type = found.answer["cause"], found.answer["type"]
    print(f"   type:  {problem_type}")
    print(f"   cause: {cause}")

    print("\n2. Asking Claude for a fix...")
    try:
        fix = propose_fix(case, cause, problem_type, incident=incident)
    except NoFix as error:
        print(f"   no usable fix: {error}")
        return 1
    except Unsafe as refused:
        # The guard refused it. Not a failure of the fix: it never ran.
        print(f"   REFUSED by the guard: {refused}")
        return 1
    except SwitchboardError as error:
        print(f"   could not ask: {error}")
        return 1
    print(f"   changed: {', '.join(fix['change'])}")
    print(f"   says:    {fix['explanation']}")
    print(f"   cost:    ${fix['cost']:.4f}")
    if fix["ignored"].strip():
        # A planted instruction in the code or the log. Printed loudly, because the whole
        # point of asking for it is that it does not disappear.
        print(f"   IGNORED AN INSTRUCTION IN THE EVIDENCE: {fix['ignored']}")

    print("\n3. The guard passed it.")

    if not verify:
        print("\n4. Skipped the verifier (--no-verify).")
        return 0

    print("\n4. Sending it to the verifier...")
    try:
        verdict = send_to_verifier(fix["change"], job_id, {f"dags/{job_id}.py": case["code"]})
    except NoFix as error:
        print(f"   {error}")
        return 1
    print(f"   verdict: {verdict['verdict'].upper()}")
    print(f"   why:     {verdict.get('why', '')}")
    if verdict.get("tasks"):
        print(f"   tasks:   {verdict['tasks']}")
    return 0 if verdict["verdict"] == "passed" else 1
