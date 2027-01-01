# Outage

Something the job depends on was down, refusing connections or timing out. The job's own
code is fine.

## How to recognise it
- The log shows a connection refused, a timeout, or a 502, 503 or 504.
- The error names a host, port or URL rather than a table or column.
- Earlier runs of the same job succeeded with the same code.

## What to check
1. `recent_runs` on the job, to see whether this is the first failure or one of several.
2. `last_loaded` on the table it writes, to see how far behind the data is.

## What usually fixes it
Nothing in the pipeline. Airflow's own retries usually cover a short outage, so the next
step is normally to wait and run it again. Say which service was down and for how long.

## What not to do
- Do not change the job's code. Nothing is wrong with it.
- Do not call a paid model for this. The log already says what happened.
