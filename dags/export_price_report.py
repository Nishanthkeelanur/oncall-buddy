"""Morning CSV report, the thing a real analyst would open.

Reads:  cheapest_by_region (view)
Writes: logs/reports/cheapest_by_region.csv
"""
import csv
from datetime import datetime, timezone
from pathlib import Path

from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import dag, task

# The logs folder is shared with the PC, so the report shows up there too.
REPORT_PATH = Path("/opt/airflow/logs/reports/cheapest_by_region.csv")
COLUMNS = ["region", "fuel_type", "station_name", "avg_price_pence", "price_date"]


@dag(
    dag_id="export_price_report",
    schedule="0 6 * * *",
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,
    tags=["fuelco"],
)
def export_price_report():
    @task
    def write_report() -> None:
        rows = PostgresHook(postgres_conn_id="fuelco").get_records(
            f"SELECT {', '.join(COLUMNS)} FROM cheapest_by_region"
        )
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with REPORT_PATH.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(COLUMNS)
            writer.writerows(rows)
        print(f"Wrote {len(rows)} rows to {REPORT_PATH}")

    write_report()


export_price_report()
