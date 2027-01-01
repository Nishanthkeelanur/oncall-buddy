"""A small fuel price API that we can break on purpose.

GET  /v1/prices      what the job calls. Needs the X-API-Key header
GET  /mode           how it is behaving now
POST /mode/{mode}    change how it behaves
"""
import asyncio
import os
import random
from typing import Annotated, Literal, get_args

from fastapi import FastAPI, Header, HTTPException

Mode = Literal[
    "working",
    "wrong_key",  # rejects every key, as if yours had expired
    "down",  # 503 Service Unavailable
    "slow",  # doesn't answer before the job gives up
    "empty",  # answers normally, with no prices
    "bad_data",  # one station has no price
]

API_KEY = os.environ.get("FUEL_API_KEY", "local-test-key")
SLOW_SECONDS = float(os.environ.get("SLOW_SECONDS", "120"))
BASE_PRICES = {"E10": 135.0, "B7": 142.0}  # pence per litre
STATION_COUNT = 20

app = FastAPI()
state: dict[str, Mode] = {"mode": "working"}


@app.get("/mode")
def get_mode() -> dict:
    return {**state, "choices": get_args(Mode)}


@app.post("/mode/{mode}")
def set_mode(mode: Mode) -> dict:
    state["mode"] = mode
    return state


@app.get("/v1/prices")
async def get_prices(x_api_key: Annotated[str, Header()] = "") -> list[dict]:
    mode = state["mode"]
    if mode == "down":
        raise HTTPException(503, "Service unavailable")
    if mode == "wrong_key" or x_api_key != API_KEY:
        raise HTTPException(401, "Invalid API key")
    if mode == "slow":
        await asyncio.sleep(SLOW_SECONDS)
    if mode == "empty":
        return []

    prices = [
        {"station_id": station, "fuel_type": fuel, "price_pence": round(base + random.uniform(-5, 5), 1)}
        for station in range(1, STATION_COUNT + 1)
        for fuel, base in BASE_PRICES.items()
    ]
    if mode == "bad_data":
        random.choice(prices)["price_pence"] = None
    return prices
