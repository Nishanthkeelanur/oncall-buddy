# Schema change

A table, view or column was renamed, removed or had its type changed, and a job that
used the old name now fails.

## How to recognise it
- The log says a column or relation "does not exist".
- The name in the error was in yesterday's columns and is not in today's.
- A similarly named column appeared at the same time. That looks like a rename, but it
  is a guess until the code or the change is checked.

## What to check
1. `get_columns` on the table in the error, to see what it has now.
2. `compare_snapshots` on the same table, to see what it had before.
3. `recent_runs` on the job that writes it, to see when it last succeeded.

## What usually fixes it
The job's SQL is updated to the new name. If the rename itself was the mistake, the
column is put back instead. Either way it is a change to code or to the table, so the
next step is a fix. Say which of the two the evidence points to, and name the change.

## What not to do
- Do not rename a column back without knowing why it changed.
- Do not assume a rename just because one column vanished and another appeared.

Came from: the `avg_price_pence` to `avg_price` rename on 31 December 2026.
