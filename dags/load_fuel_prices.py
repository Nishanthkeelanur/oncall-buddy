"""Hourly fuel price load for the pretend fuel company.

Makes up prices for now. Later, fetch_prices() is the only part that
changes when we plug in the real Fuel Finder feed.
"""
import random
from datetime import datetime, timezone

from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import dag, task

FUEL_BASE_PRICES = {"E10": 135.0, "B7": 142.0}  # pence per litre
STATION_COUNT = 20


@dag(
    dag_id="load_fuel_prices",
    schedule="@hourly",
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,  # don't run every missed hour since the start date
    tags=["fuelco"],
)
def load_fuel_prices():
    @task
    def fetch_prices() -> list[dict]:
        """Return one price per station per fuel type."""
        return [
            {
                "station_id": station_id,
                "fuel_type": fuel_type,
                "price_pence": round(base + random.uniform(-5, 5), 1),
            }
            for station_id in range(1, STATION_COUNT + 1)
            for fuel_type, base in FUEL_BASE_PRICES.items()
        ]

    @task
    def save_prices(prices: list[dict]) -> None:
        """Create the table if needed, then add this hour's prices."""
        hook = PostgresHook(postgres_conn_id="fuelco")
        hook.run(
            """
            CREATE TABLE IF NOT EXISTS raw_prices (
                station_id  INTEGER       NOT NULL,
                fuel_type   TEXT          NOT NULL,
                price_pence NUMERIC(6, 1) NOT NULL,
                loaded_at   TIMESTAMPTZ   NOT NULL
            )
            """
        )
        loaded_at = datetime.now(timezone.utc)
        hook.insert_rows(
            table="raw_prices",
            rows=[
                (p["station_id"], p["fuel_type"], p["price_pence"], loaded_at)
                for p in prices
            ],
            target_fields=["station_id", "fuel_type", "price_pence", "loaded_at"],
        )
        print(f"Saved {len(prices)} prices to raw_prices")

    save_prices(fetch_prices())


load_fuel_prices()
