"""Qdrant history with dense cosine and IDF-weighted BM25 retrieval."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from uuid import NAMESPACE_URL, uuid5
from zlib import crc32

from qdrant_client import QdrantClient, models

_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "was",
        "were",
        "with",
    ]
)
_COLLECTION = "policy_history_v1"


def _timestamp(value: datetime | str) -> float:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("History dates require an explicit timezone")
    return value.timestamp()


def _sparse(text: str, *, query: bool, average_length: float) -> models.SparseVector:
    frequencies = Counter(
        crc32(word.encode("utf-8")) for word in _WORDS.findall(text.casefold()) if word not in _STOPWORDS
    )
    ordered = sorted(frequencies)
    # Qdrant applies live corpus IDF at query time. Document weights use BM25 TF saturation.
    k1, b = 1.2, 0.75
    length_norm = k1 * (1 - b + b * frequencies.total() / average_length)
    return models.SparseVector(
        indices=ordered,
        values=[
            1.0 if query else frequencies[index] * (k1 + 1) / (frequencies[index] + length_norm)
            for index in ordered
        ],
    )


class VectorHistory:
    def __init__(
        self,
        location: str | Path = ":memory:",
        dimensions: int = 384,
        *,
        collection: str = _COLLECTION,
        average_length: float = 256,
    ) -> None:
        if dimensions < 1 or average_length <= 0:
            raise ValueError("Positive vector dimensions and BM25 average length are required")
        self.dimensions = dimensions
        self.collection = collection
        self.average_length = average_length
        self._lock = RLock()
        location = str(location)
        if location == ":memory:":
            self._client = QdrantClient(":memory:", force_disable_check_same_thread=True)
        elif location.startswith(("http://", "https://")):
            self._client = QdrantClient(url=location, timeout=5)
        else:
            Path(location).parent.mkdir(parents=True, exist_ok=True)
            self._client = QdrantClient(path=location, force_disable_check_same_thread=True)
        if not self._client.collection_exists(collection):
            self._client.create_collection(
                collection_name=collection,
                vectors_config={
                    "dense": models.VectorParams(size=dimensions, distance=models.Distance.COSINE)
                },
                sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
            )
        config = self._client.get_collection(collection).config.params
        dense = config.vectors.get("dense") if isinstance(config.vectors, dict) else None
        sparse = (config.sparse_vectors or {}).get("bm25")
        if (
            dense is None
            or dense.size != dimensions
            or sparse is None
            or sparse.modifier != models.Modifier.IDF
        ):
            self._client.close()
            raise ValueError(f"Collection {collection} does not match the dense/BM25 history schema")

    def _dense(self, vector: Iterable[float]) -> list[float]:
        vector = [float(value) for value in vector]
        if len(vector) != self.dimensions or any(not math.isfinite(value) for value in vector):
            raise ValueError(f"Expected a finite {self.dimensions}-component dense vector")
        return vector

    def upsert(self, event_id: str, text: str, dense: Iterable[float], metadata: dict | None = None) -> None:
        payload = dict(metadata or {})
        timestamp = payload.get("occurred_at") or payload.get("published_at") or datetime.now(UTC)
        payload.update(event_id=event_id, text=text, _event_time=_timestamp(timestamp))
        if payload.get("available_at"):
            payload["_known_time"] = _timestamp(payload["available_at"])
        for field, value in payload.items():
            if isinstance(value, datetime):
                payload[field] = value.isoformat()
        sparse = _sparse(text, query=False, average_length=self.average_length)
        vectors = {"dense": self._dense(dense)}
        if sparse.indices:
            vectors["bm25"] = sparse
        point = models.PointStruct(id=str(uuid5(NAMESPACE_URL, event_id)), vector=vectors, payload=payload)
        with self._lock:
            self._client.upsert(self.collection, [point], wait=True)

    def search(
        self,
        text: str,
        dense: Iterable[float],
        limit: int = 3,
        *,
        as_of: datetime | str | None = None,
        known_at: datetime | str | None = None,
        exclude_event_id: str | None = None,
        public_only: bool = False,
    ) -> list[dict]:
        if limit <= 0:
            return []
        sparse = _sparse(text, query=True, average_length=self.average_length)
        dense = self._dense(dense)
        mandatory = []
        if as_of is not None:
            mandatory.append(
                models.FieldCondition(key="_event_time", range=models.Range(lt=_timestamp(as_of)))
            )
        if known_at is not None:
            mandatory.append(models.FieldCondition(key="_known_time", range=models.Range(lte=_timestamp(known_at))))
        if public_only:
            mandatory.append(
                models.FieldCondition(key="public_verified", match=models.MatchValue(value=True))
            )
        excluded = (
            [
                models.FieldCondition(key="event_id", match=models.MatchValue(value=exclude_event_id)),
            ]
            if exclude_event_id
            else []
        )
        conditions = models.Filter(must=mandatory, must_not=excluded) if mandatory or excluded else None
        candidates = max(limit * 4, 16)
        with self._lock:
            if sparse.indices:
                result = self._client.query_points(
                    self.collection,
                    query=models.FusionQuery(fusion=models.Fusion.RRF),
                    prefetch=[
                        models.Prefetch(query=dense, using="dense", filter=conditions, limit=candidates),
                        models.Prefetch(query=sparse, using="bm25", filter=conditions, limit=candidates),
                    ],
                    limit=limit,
                    with_payload=True,
                )
            else:
                result = self._client.query_points(
                    self.collection,
                    query=dense,
                    using="dense",
                    query_filter=conditions,
                    limit=limit,
                    with_payload=True,
                )
        return [
            {
                **{key: value for key, value in (point.payload or {}).items() if key not in {"_event_time", "_known_time"}},
                "score": point.score,
            }
            for point in result.points
        ]

    def close(self) -> None:
        with self._lock:
            self._client.close()
