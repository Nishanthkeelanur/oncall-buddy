"""Breaks the fuel API in every way it knows, and runs the real job each time.

    uv run python fuel_api/drill.py          every mode
    uv run python fuel_api/drill.py down     one mode

The logs end up in logs/dag_id=load_api_prices, ready to be turned into eval cases.
"""
import os
import sys
import time
from datetime import datetime, timezone

import requests

AIRFLOW = os.environ.get("AIRFLOW_URL", "http://127.0.0.1:8081")
FUEL_API = os.environ.get("FUEL_API_URL", "http://127.0.0.1:8001")
# The address the job uses. It runs in Docker, where the service is called fuel-api.
FUEL_API_FOR_JOB = os.environ.get("FUEL_API_URL_FOR_JOB", "http://fuel-api:8000")
USER = os.environ.get("AIRFLOW_USER", "airflow")
PASSWORD = os.environ.get("AIRFLOW_PASSWORD", "airflow")
API_KEY = os.environ.get("FUEL_API_KEY", "local-test-key")
JOB = "load_api_prices"
WAIT_SECONDS = 180

# What Airflow should say. "empty" is a success, and that is the problem with it.
EXPECTED = {
    "working": "success",
    "wrong_key": "failed",
    "down": "failed",
    "slow": "failed",
    "empty": "success",
    "bad_data": "failed",
}


class Airflow:
    """The few things we need from Airflow's REST API."""

    def __init__(self):
        login = requests.post(f"{AIRFLOW}/auth/token", json={"username": USER, "password": PASSWORD}, timeout=30)
        login.raise_for_status()
        self.headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    def call(self, method: str, path: str, **kwargs) -> requests.Response:
        return requests.request(method, f"{AIRFLOW}/api/v2/{path}", headers=self.headers, timeout=60, **kwargs)

    def prepare(self) -> None:
        """Add the fuel_api connection if it's missing, and switch the job on."""
        if self.call("GET", "connections/fuel_api").status_code == 404:
            connection = {
                "connection_id": "fuel_api", "conn_type": "http",
                "host": FUEL_API_FOR_JOB, "password": API_KEY,
            }
            self.call("POST", "connections", json=connection).raise_for_status()
        switched_on = self.call("PATCH", f"dags/{JOB}", json={"is_paused": False})
        if switched_on.status_code == 404:
            raise SystemExit(f"Airflow hasn't found {JOB} yet. Wait a minute and try again.")
        switched_on.raise_for_status()

    def run_job(self, run_id: str) -> str:
        """Start the job, wait for it to finish, and return how it ended."""
        self.call("POST", f"dags/{JOB}/dagRuns", json={"dag_run_id": run_id, "logical_date": None}).raise_for_status()
        give_up_at = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < give_up_at:
            reply = self.call("GET", f"dags/{JOB}/dagRuns/{run_id}")
            reply.raise_for_status()
            if reply.json()["state"] in ("success", "failed"):
                return reply.json()["state"]
            time.sleep(2)
        return "still running"


def set_mode(mode: str) -> None:
    requests.post(f"{FUEL_API}/mode/{mode}", timeout=10).raise_for_status()


def main() -> int:
    modes = sys.argv[1:] or list(EXPECTED)
    unknown = [mode for mode in modes if mode not in EXPECTED]
    if unknown:
        print(f"No mode called {unknown[0]}. There are: {', '.join(EXPECTED)}.")
        return 1

    all_as_expected = True
    try:
        set_mode("working")
        airflow = Airflow()
        airflow.prepare()
        for mode in modes:
            set_mode(mode)
            print(f"{mode}: running...", flush=True)
            state = airflow.run_job(f"drill_{mode}_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}")
            as_expected = state == EXPECTED[mode]
            all_as_expected &= as_expected
            print(f"  {state}, {'as expected' if as_expected else f'but expected {EXPECTED[mode]}'}")
    except requests.RequestException as error:
        print(f"Stopped: {error}\nAre Docker, Airflow and the fuel API all running?")
        return 1
    finally:
        try:
            set_mode("working")  # never leave it broken
        except requests.RequestException:
            pass
    return 0 if all_as_expected else 1


if __name__ == "__main__":
    sys.exit(main())
