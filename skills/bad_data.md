# Bad data

The job ran and the code is right, but the data it was given was missing, empty,
duplicated or the wrong shape.

## How to recognise it
- The log shows a constraint being broken: a null in a NOT NULL column, a duplicate key,
  or a value that will not convert.
- The error names a column and a value rather than a missing name.
- The row count is far from usual: zero, or many times yesterday's.

## What to check
1. `count_rows` on the table being loaded, against what it usually holds.
2. `get_columns`, to confirm the column in the error is the one you think it is.
3. `last_loaded`, to see whether an earlier load already put part of the data in.

## What usually fixes it
Usually the source, not the job: the API returned a null or an empty page. The job may
need to reject or default that value rather than pass it on. Name the column and the
value that broke it.

## What not to do
- Do not delete rows to make the load pass.
- Do not relax a constraint to get past it. That hides the problem in the data.

Came from: the null `price_pence` from the fuel API, case B10.
