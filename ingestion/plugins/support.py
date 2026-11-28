from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

EASTERN = ZoneInfo("America/New_York")


def eastern_date(value: str) -> datetime:
    """Represent a source date with known precision as an ET calendar boundary."""
    date = datetime.strptime(value, "%Y-%m-%d").date()
    return datetime.combine(date, time.min, EASTERN)


def iso_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=EASTERN)


def plain_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("script, style, noscript, header, footer, nav, iframe"):
        node.decompose()
    root = soup.find("article") or soup.find("main") or soup
    for container in root.select("p, li, tr, h1, h2, h3, h4, div, br, hr"):
        container.append("\n")
    return "\n".join(" ".join(line.split()) for line in root.get_text().splitlines() if line.strip())


def recent_floor(lookback_days: int) -> str:
    return (datetime.now(EASTERN) - timedelta(days=lookback_days)).date().isoformat()


def date_cursor(cursor: str | None) -> tuple[str, set[str]]:
    if not cursor:
        return "", set()
    state = json.loads(cursor)
    return state["date"], set(state["ids"])


def save_date_cursor(current: tuple[str, set[str]], elapsed: list[tuple[str, str]]) -> str | None:
    highest, ids = current
    for date, identifier in elapsed:
        if date > highest:
            highest, ids = date, set()
        if date == highest:
            ids.add(identifier)
    return json.dumps({"date": highest, "ids": sorted(ids)}) if highest else None
