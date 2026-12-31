"""Daily load of station details for the pretend fuel company."""
from datetime import datetime, timezone

from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import dag, task

REGIONS = ["South West", "London", "Midlands", "North West", "Scotland"]
STATION_COUNT = 20  # matches load_fuel_prices


@dag(
    dag_id="load_stations",
    schedule="0 1 * * *",
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,
    tags=["fuelco"],
)
def load_stations():
    @task
    def save_stations() -> None:
        hook = PostgresHook(postgres_conn_id="fuelco")
        hook.run(
            """
            CREATE TABLE IF NOT EXISTS stations (
                station_id   INTEGER PRIMARY KEY,
                station_name TEXT NOT NULL,
                region       TEXT NOT NULL
            )
            """
        )
        hook.insert_rows(
            table="stations",
            rows=[
                (i, f"Station {i}", REGIONS[i % len(REGIONS)])
                for i in range(1, STATION_COUNT + 1)
            ],
            target_fields=["station_id", "station_name", "region"],
            replace=True,  # update existing stations instead of failing
            replace_index="station_id",
        )
        print(f"Saved {STATION_COUNT} stations")

    save_stations()


load_stations()
