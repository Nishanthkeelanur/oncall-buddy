"""Score the arrow checks against real answers, without Ollama.

`tests/fixtures/lineage_answers.json` holds what qwen2.5:14b actually replied on 1 January,
for three harvester runs of four jobs, each job read twice. Replaying those answers takes
under a second, where a live harvester run takes about two minutes, and the answers never
change, so a change to the checks can be scored exactly instead of guessed at.

To refresh it, pull the `lineage` calls out of Langfuse again (they are in ClickHouse, in
`events_full`, not in the old `traces` table) and rebuild the same shape.
"""
import json
from pathlib import Path

import pytest

from buddy import arrows
from buddy.arrows import check_answers, clean_name

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "lineage_answers.json").read_text(encoding="utf-8"))
RUNS = FIXTURE["runs"]
TABLES = ["api_prices", "cheapest_by_region", "daily_averages", "raw_prices", "stations"]

# Every arrow the jobs really have, per "The jobs" in CLAUDE.md. These must all be trusted.
REAL = {
    "build_daily_averages": {("writes", "daily_averages"), ("reads", "raw_prices")},
    "export_price_report": {("reads", "cheapest_by_region"), ("writes", "cheapest_by_region.csv")},
    "load_fuel_prices": {("writes", "raw_prices")},
    "load_stations": {("writes", "stations")},
}


def score(job: dict) -> dict:
    """Run one job's two recorded reads through the checks."""
    reads = [{(x["action"], clean_name(x["name"])): x["evidence"] for x in links} for links in job["reads"]]
    arrows = check_answers(job["job_id"], job["code"], TABLES, reads[0], reads[1])
    out = {}
    for arrow in arrows:
        action = "reads" if arrow["arrow_type"] == "read by" else "writes"
        name = arrow["from_node"] if action == "reads" else arrow["to_node"]
        out[(action, name)] = arrow
    return out


def every_job():
    for run in RUNS:
        for job in run["jobs"]:
            yield pytest.param(run["run"], job, id=f"{run['run'][-5:]}-{job['job_id']}")


@pytest.mark.parametrize("run, job", list(every_job()))
def test_every_real_arrow_is_trusted(run, job):
    """The point of the checks: a link the job really has must end up trusted."""
    scored = score(job)
    for wanted in REAL[job["job_id"]]:
        assert wanted in scored, f"{job['job_id']} lost the {wanted} arrow altogether"
        arrow = scored[wanted]
        assert arrow["trusted"], f"{job['job_id']} {wanted} was flagged: {arrow['problem']}"


@pytest.mark.parametrize("run, job", list(every_job()))
def test_a_name_that_is_not_a_real_table_is_never_trusted(run, job):
    """Qwen invents a "Not specified ..." table for load_fuel_prices. It must stay flagged,
    however loose the quote rules become."""
    for (action, name), arrow in score(job).items():
        if name not in TABLES and "." not in name:
            assert not arrow["trusted"], f"{name!r} is not a real table but was trusted"
            assert arrow["problem"] == "no such table or view"


@pytest.fixture
def without_python(monkeypatch):
    """Make Python see nothing, so the model's quote has to carry the arrow on its own.

    Python settles almost every arrow in this fixture, which leaves the quote rules as dead
    code here: breaking them changes none of the figures above. Taking Python out scores
    that second layer too, so a change to the quote rules cannot pass unnoticed."""
    monkeypatch.setattr(arrows, "what_the_code_says", lambda code: {})


def test_the_quote_rules_alone_still_carry_most_arrows(without_python):
    """15 of 24 was the measured figure for the quote rules without Python's help. The 9
    left are the 6 invented tables and 3 quotes of the wrong line."""
    trusted = total = 0
    for run in RUNS:
        for job in run["jobs"]:
            for arrow in score(job).values():
                total += 1
                trusted += bool(arrow["trusted"])
    assert (trusted, total) == (15, 24)


@pytest.mark.parametrize("run, job", list(every_job()))
def test_the_quote_rules_alone_keep_refusing_made_up_tables(run, job, without_python):
    for (action, name), arrow in score(job).items():
        if name not in TABLES and "." not in name:
            assert not arrow["trusted"]


def test_the_recorded_runs_score_what_they_scored_on_the_night():
    """A whole-fixture figure, so a change that quietly trusts less is caught. 18 of 24 was
    the measured result on 1 January; the 6 left are Qwen's invented tables, two per run."""
    trusted = total = 0
    for run in RUNS:
        for job in run["jobs"]:
            for arrow in score(job).values():
                total += 1
                trusted += bool(arrow["trusted"])
    assert (trusted, total) == (18, 24)


def test_the_fixture_is_what_it_claims_to_be():
    assert len(RUNS) == 3
    assert all(len(run["jobs"]) == 4 for run in RUNS)
    assert all(len(job["reads"]) == 2 for run in RUNS for job in run["jobs"])
