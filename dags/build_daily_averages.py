"""Daily averages table, plus the cheapest-by-region view on top.

Reads:  raw_prices, stations
Writes: daily_averages, cheapest_by_region (view)
"""
from datetime import datetime, timezone

from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.sdk import dag, task


@dag(
    dag_id="build_daily_averages",
    schedule="0 2 * * *",
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    catchup=False,
    tags=["fuelco"],
)
def build_daily_averages():
    @task
    def build_averages() -> None:
        """Recalculate yesterday and today, so late prices are included."""
        PostgresHook(postgres_conn_id="fuelco").run(
            [
                """
                CREATE TABLE IF NOT EXISTS daily_averages (
                    price_date      DATE          NOT NULL,
                    station_id      INTEGER       NOT NULL,
                    fuel_type       TEXT          NOT NULL,
                    avg_price_pence NUMERIC(6, 1) NOT NULL,
                    PRIMARY KEY (price_date, station_id, fuel_type)
                )
                """,
                """
                INSERT INTO daily_averages
                    (price_date, station_id, fuel_type, avg_price_pence)
                SELECT loaded_at::date, station_id, fuel_type, AVG(price_pence)
                FROM raw_prices
                WHERE loaded_at::date >= CURRENT_DATE - 1
                GROUP BY loaded_at::date, station_id, fuel_type
                ON CONFLICT (price_date, station_id, fuel_type)
                DO UPDATE SET avg_price_pence = EXCLUDED.avg_price_pence
                """,
            ]
        )

    @task
    def build_view() -> None:
        """Cheapest station per region and fuel type, on the latest date."""
        PostgresHook(postgres_conn_id="fuelco").run(
            """
            CREATE OR REPLACE VIEW cheapest_by_region AS
            SELECT DISTINCT ON (s.region, d.fuel_type)
                s.region,
                d.fuel_type,
                s.station_name,
                d.avg_price_pence,
                d.price_date
            FROM daily_averages d
            JOIN stations s ON s.station_id = d.station_id
            WHERE d.price_date = (SELECT MAX(price_date) FROM daily_averages)
            ORDER BY s.region, d.fuel_type, d.avg_price_pence
            """
        )

    build_averages() >> build_view()


build_daily_averages()
