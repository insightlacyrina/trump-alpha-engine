"""Policy exposure graph backed by a memory-capped embedded Kuzu database."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from threading import RLock

import kuzu

from .seed import THEMES

_NODE_LABELS = ("PolicyTheme", "TariffCode", "Regulator", "Region", "Sector", "Ticker", "ETF")
_DDL = (
    *(
        f"CREATE NODE TABLE IF NOT EXISTS {label}(id STRING PRIMARY KEY, name STRING)"
        for label in _NODE_LABELS
    ),
    """
    CREATE NODE TABLE IF NOT EXISTS Disclosure(
        id STRING PRIMARY KEY, source_url STRING, published_at STRING, markdown STRING,
        legal_lag_min INT64, legal_lag_max INT64
    )
    """,
    """
    CREATE REL TABLE IF NOT EXISTS TARGETS(
        FROM PolicyTheme TO TariffCode, FROM PolicyTheme TO Regulator, FROM PolicyTheme TO Region
    )
    """,
    """
    CREATE REL TABLE IF NOT EXISTS IMPACTS(
        FROM TariffCode TO Sector, FROM Regulator TO Sector, FROM Region TO Sector,
        direction STRING, weight DOUBLE
    )
    """,
    """
    CREATE REL TABLE IF NOT EXISTS EXPOSES(
        FROM Sector TO Ticker, FROM Sector TO ETF, revenue_pct DOUBLE, supply_chain_role STRING
    )
    """,
    """
    CREATE REL TABLE IF NOT EXISTS REPORTS(
        FROM Disclosure TO Ticker, FROM Disclosure TO ETF, description STRING
    )
    """,
)
_EXPOSURES = """
MATCH (theme:PolicyTheme)-[:TARGETS]->(target)-[impact:IMPACTS]->(sector:Sector)
      -[exposure:EXPOSES]->(asset)
WHERE theme.id IN $themes
RETURN theme.id AS theme, target.id AS target, label(target) AS target_type,
       sector.id AS sector, asset.id AS ticker, label(asset) AS asset_type,
       asset.name AS asset_name, impact.direction AS direction, impact.weight AS weight,
       exposure.revenue_pct AS revenue_pct, exposure.supply_chain_role AS supply_chain_role
ORDER BY impact.weight DESC, theme.id, sector.id, asset.id
"""
_THEME_PATTERNS = {
    theme.name: re.compile(
        r"(?<![\w])(?:" + "|".join(re.escape(term) for term in theme.terms if term.isascii()) + r")(?![\w])",
        re.IGNORECASE,
    )
    for theme in THEMES
}
_INTERNATIONAL_TERMS = {
    theme.name: tuple(term for term in theme.terms if not term.isascii()) for theme in THEMES
}
_KNOWN_ASSETS = {
    exposure.ticker: exposure for theme in THEMES for route in theme.routes for exposure in route.exposures
}


class PolicyGraph:
    def __init__(self, path: str | Path = ":memory:", *, buffer_mib: int = 128) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = kuzu.Database(str(path), buffer_pool_size=buffer_mib * 1024**2, max_num_threads=2)
        self._conn = kuzu.Connection(self._db, num_threads=2)
        for statement in _DDL:
            self.query(statement)
        self._seed()

    def query(self, cypher: str, params: dict | None = None) -> list[dict]:
        with self._lock:
            result = self._conn.execute(cypher, params)
            try:
                return list(result.rows_as_dict())
            finally:
                result.close()

    def _node(self, kind: str, node_id: str, name: str) -> None:
        self.query(
            f"MERGE (n:{kind} {{id: $id}}) ON CREATE SET n.name = $name",
            {"id": node_id, "name": name},
        )

    def _seed(self) -> None:
        with self._lock:
            self.query("BEGIN TRANSACTION")
            try:
                for theme in THEMES:
                    self._node("PolicyTheme", theme.name, theme.description)
                    for route in theme.routes:
                        self._node(route.target_type, route.target, route.target)
                        self._node("Sector", route.sector, route.sector)
                        self.query(
                            f"MATCH (a:PolicyTheme {{id: $a}}), (b:{route.target_type} {{id: $b}}) "
                            "MERGE (a)-[:TARGETS]->(b)",
                            {"a": theme.name, "b": route.target},
                        )
                        self.query(
                            f"MATCH (a:{route.target_type} {{id: $a}}), (b:Sector {{id: $b}}) "
                            "MERGE (a)-[r:IMPACTS]->(b) "
                            "ON CREATE SET r.direction = $direction, r.weight = $weight",
                            {
                                "a": route.target,
                                "b": route.sector,
                                "direction": route.direction,
                                "weight": route.weight,
                            },
                        )
                        for exposure in route.exposures:
                            self._node(exposure.kind, exposure.ticker, exposure.label)
                            self.query(
                                f"MATCH (a:Sector {{id: $a}}), (b:{exposure.kind} {{id: $b}}) "
                                "MERGE (a)-[r:EXPOSES]->(b) ON CREATE SET r.supply_chain_role = $role",
                                {"a": route.sector, "b": exposure.ticker, "role": exposure.role},
                            )
                self.query("COMMIT")
            except Exception:
                self.query("ROLLBACK")
                raise

    @staticmethod
    def themes_for(text: str) -> list[str]:
        return [
            name
            for name, pattern in _THEME_PATTERNS.items()
            if pattern.search(text) or any(term in text for term in _INTERNATIONAL_TERMS[name])
        ]

    def exposures(self, themes: list[str]) -> list[dict]:
        return self.query(_EXPOSURES, {"themes": list(set(themes))}) if themes else []

    def two_hop(self, themes: list[str]) -> list[dict]:
        """Traverse two impact and exposure hops outward from each policy target."""
        return self.exposures(themes)

    def record_oge(
        self,
        event_id: str,
        source_url: str,
        published_at: datetime | str,
        markdown: str,
        lag_min: int = 30,
        lag_max: int = 45,
        holdings: list[dict] | None = None,
    ) -> None:
        published = published_at.isoformat() if isinstance(published_at, datetime) else published_at
        if not 0 <= lag_min <= lag_max:
            raise ValueError("Disclosure lag bounds must be nonnegative and ordered")
        with self._lock:
            self.query("BEGIN TRANSACTION")
            try:
                self.query(
                    "MERGE (d:Disclosure {id: $id}) "
                    "SET d.source_url = $url, d.published_at = $published, d.markdown = $markdown, "
                    "d.legal_lag_min = $lag_min, d.legal_lag_max = $lag_max",
                    {
                        "id": event_id,
                        "url": source_url,
                        "published": published,
                        "markdown": markdown,
                        "lag_min": lag_min,
                        "lag_max": lag_max,
                    },
                )
                for holding in holdings or ():
                    ticker = str(holding["ticker"]).upper()
                    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", ticker):
                        raise ValueError(f"Unrecognized disclosure ticker format: {ticker}")
                    asset = _KNOWN_ASSETS.get(ticker)
                    kind = asset.kind if asset else "Ticker"
                    self._node(kind, ticker, asset.label if asset else ticker)
                    self.query(
                        f"MATCH (a:Disclosure {{id: $a}}), (b:{kind} {{id: $b}}) "
                        "MERGE (a)-[r:REPORTS]->(b) SET r.description = $description",
                        {"a": event_id, "b": ticker, "description": holding.get("description", "")},
                    )
                self.query("COMMIT")
            except Exception:
                self.query("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            self._db.close()
