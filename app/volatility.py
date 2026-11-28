from __future__ import annotations

import csv
import io
import math
from datetime import datetime, time, timedelta

import httpx

from llm_router.quota import EASTERN

VIX_HISTORY = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"


async def sync_vix(client: httpx.AsyncClient, store, now: datetime) -> int:
    response = await client.get(VIX_HISTORY, timeout=20)
    response.raise_for_status()
    count = 0
    for row in csv.DictReader(io.StringIO(response.text.lstrip("\ufeff"))):
        try:
            session = datetime.strptime(row["DATE"], "%m/%d/%Y").date()
            volatility = float(row["CLOSE"]) / 100
        except (KeyError, TypeError, ValueError):
            continue
        # Cboe provides dates here. End-of-day availability avoids using the index in same-session replays.
        timestamp = datetime.combine(session, time(23, 59, 59), EASTERN)
        if now - timedelta(days=180) <= timestamp <= now and math.isfinite(volatility) and volatility > 0:
            store.write_iv("VIX", timestamp, (session + timedelta(days=30)).isoformat(),
                           volatility, "Cboe VIX daily")
            count += 1
    if not count:
        raise ValueError("The Cboe series contained no usable recent closing values")
    return count
