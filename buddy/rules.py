"""Cases where Python can work out the type of problem by looking it up, not guessing.

Returns None when it isn't certain, and the model's own answer is used.
"""
import re

MISSING_COLUMN = re.compile(r'column "?(?:\w+\.)?(\w+)"? (?:of relation "\w+" )?does not exist')
MISSING_TABLE = re.compile(r'relation "(?:\w+\.)?(\w+)" does not exist')


def known_type(case: dict) -> str | None:
    """"schema_change", "bad_code" or None."""
    if case["state"] != "failed":
        return None
    before, now = case["columns_before"], case["columns_now"]

    table = MISSING_TABLE.search(case["log"])
    if table and table[1] in before and table[1] not in now:
        return "schema_change"

    column = MISSING_COLUMN.search(case["log"])
    if not column:
        return None
    name = column[1]
    if any(name in columns and name not in now.get(table, []) for table, columns in before.items()):
        return "schema_change"  # it was there yesterday and it's gone today

    never_existed = not any(name in columns for tables in (before, now) for columns in tables.values())
    if never_existed and uses(case["code"], name) and not uses(case["code_before"], name):
        return "bad_code"  # no table ever had it, and today's code is the first to use it
    return None


def uses(code: str, name: str) -> bool:
    return re.search(rf"\b{re.escape(name)}\b", code) is not None
