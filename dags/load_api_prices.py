"""Loads fuel prices from the fuel API.

Separate from load_fuel_prices, which makes up its own prices. It has no schedule
and no "fuelco" tag, so the harvester and the morning summary don't pick up the
failures we cause on purpose. Run it with fuel_api/drill.py.

Reads:  the fuel API
Writes: api_prices
"""
from datetime import datetime, timezone

import requests
from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import Connection, dag, task


@dag(
    dag_id="load_api_prices",
    schedule=None,
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,
    tags=["fuel-api"],
)
def load_api_prices():
    @task
    def fetch_prices() -> list[dict]:
        """Return one price per station per fuel type."""
        conn = Connection.get("fuel_api")
        reply = requests.get(
            f"{conn.host}/v1/prices",
            headers={"X-API-Key": conn.password},
            timeout=30,
        )
        reply.raise_for_status()
        return reply.json()

    @task
    def save_prices(prices: list[dict]) -> None:
        """Create the table if needed, then add these prices."""
        hook = PostgresHook(postgres_conn_id="fuelco")
        hook.run(
            """
            CREATE TABLE IF NOT EXISTS api_prices (
                station_id  INTEGER       NOT NULL,
                fuel_type   TEXT          NOT NULL,
                price_pence NUMERIC(6, 1) NOT NULL,
                loaded_at   TIMESTAMPTZ   NOT NULL
            )
            """
        )
        loaded_at = datetime.now(timezone.utc)
        hook.insert_rows(
            table="api_prices",
            rows=[
                (p["station_id"], p["fuel_type"], p["price_pence"], loaded_at)
                for p in prices
            ],
            target_fields=["station_id", "fuel_type", "price_pence", "loaded_at"],
        )
        print(f"Saved {len(prices)} prices to api_prices")

    save_prices(fetch_prices())


load_api_prices()
