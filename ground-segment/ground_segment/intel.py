"""Market reports. Public API has no simulator, internal API or database credentials."""

import hashlib
import hmac
import os
import re
import time

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

PRICE = 25
TOPICS = {
    "sectors": "All sectors: clearing prices, supply, demand and saturation by tick",
    "company": "One company: rank, economic value, orbit milestone and completed contracts by tick",
    "asks": "One service kind: ask count, lowest price and seller by tick. Asks are not sales.",
}
MAX_AGE = 120
SOURCES = {"macro": "sectors", "leaderboard": "company", "listings": "asks"}
app = FastAPI(title="ButtonsMissing Market Intelligence", docs_url="/docs")


def project(source, row):
    """Only public fields. Never export descriptions, private scores, messages or commands."""
    data = row["payload"]
    if source == "macro":
        values = {
            key: {
                k: v[k]
                for k in (
                    "clearing_price_usd",
                    "tick_world_supply",
                    "demand_capacity",
                    "saturation_ratio",
                )
            }
            for key, v in data["sectors"].items()
        }
    elif source == "leaderboard":
        values = {
            x["score"]["company_id"]: {
                "rank": x["rank"],
                **{
                    k: x["score"][k]
                    for k in (
                        "net_economic_value",
                        "contracts_completed",
                        "earth_orbit_achieved",
                    )
                },
            }
            for x in data["leaderboard"]
        }
    else:
        values = {}
        for x in data["listings"]:
            if x["capacity"] <= 0:
                continue
            key = x["service_kind"]
            entry = values.setdefault(
                key,
                {"count": 0, "lowest_ask": x["unit_price"], "seller": x["company_id"]},
            )
            entry["count"] += 1
            if x["unit_price"] < entry["lowest_ask"]:
                entry.update(lowest_ask=x["unit_price"], seller=x["company_id"])
    return {"tick": data["tick"], "values": values}


def snapshot(gate):
    out = {}
    epochs = set()
    newest = []
    for source, topic in SOURCES.items():
        res = gate.get("/query/market", params={"source": source, "limit": 100})
        res.raise_for_status()
        data = res.json()
        rows = data["snapshots"]
        if not rows or not 0 <= data["stream_tick"] - rows[0]["payload"]["tick"] <= 40:
            raise ValueError("no recent market observations")
        newest.append(rows[0]["payload"]["tick"])
        epochs.update(x["epoch"] for x in rows)
        out[topic] = [project(source, x) for x in reversed(rows)]
    if max(newest) - min(newest) > 40 or len(epochs) != 1:
        raise ValueError("epoch changed")
    return {"epoch": epochs.pop(), "generated": int(time.time()), "history": out}


def blob(scope, name, value=None):
    url = (
        os.environ["BLOB_URL"]
        + "/"
        + scope
        + "/"
        + name
        + "?"
        + os.environ[scope.upper() + "_SAS"]
    )
    if value is None:
        return httpx.get(url, timeout=10)
    headers = {"x-ms-blob-type": "BlockBlob"}
    if scope in ("reports", "credits"):
        headers["If-None-Match"] = "*"
    return httpx.put(url, json=value, headers=headers, timeout=10)


def current():
    res = blob("market", "latest.json")
    if (
        res.status_code != 200
        or not -30 <= time.time() - res.json()["generated"] <= MAX_AGE
    ):
        raise HTTPException(503, "Market history is refreshing. Retry later.")
    return res.json()


@app.get("/")
def catalog():
    data = current()
    rows = data["history"]
    return {
        "seller": os.environ["SELLER"],
        "price_usd_per_query": PRICE,
        "currency": "simulated USD",
        "order": "DM the seller in-game with topic market_intel and the report you want. Wait for human review and payment instructions. No automatic settlement.",
        "usage": "POST /query with Authorization: Bearer <ticket>. Each paid ticket unlocks one report. Identical retries return the same snapshot.",
        "examples": [
            {"topic": "sectors"},
            {"topic": "company", "key": os.environ["SELLER"]},
            {"topic": "asks", "key": "software_license"},
        ],
        "epoch": data["epoch"],
        "topics": {
            k: {
                "description": TOPICS[k],
                "samples": len(v),
                "first_tick": v[0]["tick"],
                "last_tick": v[-1]["tick"],
                "keys": sorted(v[-1]["values"]) if k == "asks" else [],
            }
            for k, v in rows.items()
        },
    }


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(pattern="^(company|sectors|asks)$")
    key: str = Field(default="", max_length=64, pattern="^[a-z0-9_-]*$")


def report(q):
    data = current()
    series = data["history"][q.topic]
    if q.topic == "sectors":
        if q.key:
            raise HTTPException(422, "Omit key for sectors")
        rows = series
    else:
        rows = [
            {"tick": r["tick"], **r["values"][q.key]}
            for r in series
            if q.key in r["values"]
        ]
    if not rows:
        raise HTTPException(404, "No observations. Ticket unused.")
    return {"request": q.model_dump(), "epoch": data["epoch"], "observations": rows}


def cached(res, q):
    if res.status_code != 200:
        raise HTTPException(503, "Retry with the same ticket")
    data = res.json()
    if data["request"] != q.model_dump():
        raise HTTPException(409, "Ticket already used for a different report")
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.post("/query")
def query(q: Query, authorization: str = Header(default="")):
    match = re.fullmatch(r"Bearer ([a-f0-9]{64})\.([a-f0-9]{64})", authorization)
    if not match:
        raise HTTPException(401, "Paid ticket required")
    ref, secret = match.groups()
    credit = blob("credits", ref)
    if credit.status_code != 200 or not hmac.compare_digest(
        credit.json()["hash"], hashlib.sha256(secret.encode()).hexdigest()
    ):
        raise HTTPException(403, "Invalid ticket")
    prior = blob("reports", ref)
    if prior.status_code != 404:
        return cached(prior, q)
    result = report(q)
    saved = blob("reports", ref, result)
    if saved.status_code not in (201, 409, 412):
        raise HTTPException(503, "Retry with the same ticket")
    return cached(blob("reports", ref), q)


@app.exception_handler(httpx.HTTPError)
async def unavailable(request, exc):
    return JSONResponse({"detail": "Data unavailable. Retry later."}, status_code=503)


if __name__ == "__main__":
    # Private collector only. The public container runs uvicorn instead.
    with httpx.Client(
        base_url=os.environ["GROUND_SEGMENT_URL"],
        headers={"X-Internal-Key": os.environ["INTERNAL_API_KEY"]},
        timeout=15,
    ) as client:
        while True:
            try:
                data = snapshot(client)
                result = blob("market", "latest.json", data)
                result.raise_for_status()
                print(
                    "saved",
                    data["epoch"],
                    data["history"]["company"][-1]["tick"],
                    flush=True,
                )
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                print("feed paused", type(exc).__name__, flush=True)
            time.sleep(30)
