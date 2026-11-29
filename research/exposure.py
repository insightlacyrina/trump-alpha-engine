"""Versioned exposure paths with clustered, matured policy-event evidence."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from statistics import fmean, median, stdev
from typing import Protocol

from research.event_study import ClusteredEstimate, ClusterObservation, clustered_mean
from research.pit import Availability, PointInTimeStore, Version

RELATION = "POLICY_EXPOSURE_PATH"
_MEMBERSHIPS = "research.exposure_memberships"
_OUTCOME_SCHEMA = "measured-market-car-v1"
_PRIOR = "graph"
_METHOD = "clustered_car_zero_shrink_v1"


def _time(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Exposure research timestamps must include a timezone")
    return value.astimezone(UTC)


def _digest(data) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ExposurePath:
    theme: str
    target_type: str
    target: str
    sector: str
    ticker: str
    asset_type: str
    direction: str
    seed_weight: float
    revenue_pct: float | None = None
    supply_chain_role: str = ""
    severity: float | None = None
    conditions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not all(
            str(value).strip()
            for value in (
                self.theme,
                self.target_type,
                self.target,
                self.sector,
                self.ticker,
                self.asset_type,
            )
        ):
            raise ValueError("Exposure path needs all graph endpoints")
        if self.direction not in {"positive", "negative", "mixed", "neutral"}:
            raise ValueError("Unknown policy impact direction")
        if not math.isfinite(self.seed_weight) or not 0 <= self.seed_weight <= 1:
            raise ValueError("Seed weight must be a finite ordinal score between zero and one")
        if self.revenue_pct is not None and not 0 <= self.revenue_pct <= 100:
            raise ValueError("Revenue exposure percentage must be between zero and one hundred")
        if self.severity is not None and not 0 <= self.severity <= 1:
            raise ValueError("Exposure severity must be between zero and one")
        object.__setattr__(self, "ticker", self.ticker.upper())
        object.__setattr__(self, "conditions", tuple(self.conditions))

    @property
    def key(self) -> str:
        return _digest((self.theme, self.target_type, self.target, self.sector, self.asset_type, self.ticker))

    @classmethod
    def from_graph(cls, row: Mapping) -> ExposurePath:
        return cls(
            theme=row["theme"],
            target_type=row["target_type"],
            target=row["target"],
            sector=row["sector"],
            ticker=row["ticker"],
            asset_type=row["asset_type"],
            direction=row["direction"],
            seed_weight=float(row["weight"]),
            revenue_pct=row.get("revenue_pct"),
            supply_chain_role=row.get("supply_chain_role") or "",
            severity=row.get("severity"),
            conditions=tuple(row.get("conditions") or ()),
        )


@dataclass(frozen=True, slots=True)
class CARObservation:
    path_key: str
    event_id: str
    cluster: str
    event_at: datetime
    outcome_at: datetime
    available_at: datetime
    car: float
    horizon: str
    regime: str
    data_source: str
    data_version: str
    observed: bool = False

    def __post_init__(self) -> None:
        event, outcome, available = _time(self.event_at), _time(self.outcome_at), _time(self.available_at)
        if not event < outcome <= available or not math.isfinite(self.car):
            raise ValueError(
                "Exposure evidence requires an actual finite return and a matured observation window"
            )
        if not all(
            (
                self.path_key,
                self.event_id,
                self.cluster,
                self.horizon,
                self.regime,
                self.data_source,
                self.data_version,
            )
        ):
            raise ValueError("Exposure evidence lacks path, event, cluster or source provenance")
        object.__setattr__(self, "event_at", event)
        object.__setattr__(self, "outcome_at", outcome)
        object.__setattr__(self, "available_at", available)


@dataclass(frozen=True, slots=True)
class ReturnDistribution:
    minimum: float
    maximum: float
    mean: float
    median: float
    standard_deviation: float | None


@dataclass(frozen=True, slots=True)
class ExposureEstimate:
    path: ExposurePath
    cutoff: datetime
    regime: str
    horizon: str
    method: str
    sample: ClusteredEstimate
    distribution: ReturnDistribution | None
    shrunk_car: float | None
    interval: tuple[float, float] | None
    shrinkage_data_weight: float
    aligned_cluster_fraction: float | None
    rank_weight: float
    status: str
    sample_digest: str | None
    sample_sources: tuple[tuple[str, str], ...]


def _matured(
    path: ExposurePath,
    observations: Iterable[CARObservation],
    cutoff: datetime,
    horizon: str,
    regime: str,
    exclude_event_id: str | None,
) -> list[CARObservation]:
    by_event: dict[str, CARObservation] = {}
    for sample in observations:
        if (
            not sample.observed
            or sample.path_key != path.key
            or sample.horizon != horizon
            or (regime != "all" and sample.regime != regime)
            or sample.available_at > cutoff
            or sample.event_id == exclude_event_id
        ):
            continue
        previous = by_event.get(sample.event_id)
        if previous and previous.available_at == sample.available_at and previous != sample:
            raise ValueError("Conflicting CAR vintages for one event at identical availability")
        if previous is None or previous.available_at < sample.available_at:
            by_event[sample.event_id] = sample
    return sorted(by_event.values(), key=lambda row: (row.event_at, row.outcome_at, row.event_id))


def _cluster_labels(samples: list[CARObservation]) -> list[int]:
    """Merge shared policy clusters and transitively overlapping return windows."""
    parents = list(range(len(samples)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        parents[max(left_root, right_root)] = min(left_root, right_root)

    groups: dict[str, int] = {}
    representative = 0
    until = None
    for index, sample in enumerate(samples):
        if sample.cluster in groups:
            union(index, groups[sample.cluster])
        groups[sample.cluster] = index
        if until is not None and sample.event_at < until:
            union(index, representative)
        else:
            representative = index
            until = None
        until = sample.outcome_at if until is None else max(until, sample.outcome_at)
    return [find(index) for index in range(len(samples))]


def estimate_exposure(
    path: ExposurePath,
    observations: Iterable[CARObservation],
    *,
    as_of: datetime | str,
    horizon: str,
    regime: str,
    exclude_event_id: str | None = None,
    min_clusters: int = 5,
    min_effective_clusters: float = 4,
    prior_strength: float = 8,
    resamples: int = 1999,
    seed: int = 0,
) -> ExposureEstimate:
    """Combine a declared graph ranking with exposure-specific observed returns.

    The data's clustered mean is regularized toward zero with a declared prior
    strength, independent of the ranking units. The ranking remains ordinal.
    """
    cutoff = _time(as_of)
    if (
        not horizon
        or not regime
        or type(min_clusters) is not int
        or min_clusters < 2
        or not math.isfinite(min_effective_clusters)
        or min_effective_clusters < 2
        or not math.isfinite(prior_strength)
        or prior_strength < 0
    ):
        raise ValueError(
            "Invalid exposure calibration horizon, regime, sample requirements or regularization"
        )
    samples = _matured(path, observations, cutoff, horizon, regime, exclude_event_id)
    labels = _cluster_labels(samples)
    stats = clustered_mean(
        (ClusterObservation(str(label), row.car) for label, row in zip(labels, samples, strict=True)),
        resamples=resamples,
        seed=seed,
    )
    values = [row.car for row in samples]
    distribution = (
        ReturnDistribution(
            min(values),
            max(values),
            fmean(values),
            median(values),
            stdev(values) if len(values) > 1 else None,
        )
        if values
        else None
    )
    ready = stats.clusters >= min_clusters and stats.effective_clusters >= min_effective_clusters
    weight = stats.effective_clusters / (prior_strength + stats.effective_clusters) if ready else 0.0
    shrunk = stats.mean * weight if ready and stats.mean is not None else None
    interval = (
        (
            stats.confidence_low * weight,
            stats.confidence_high * weight,
        )
        if ready and stats.confidence_low is not None and stats.confidence_high is not None
        else None
    )
    grouped: dict[int, list[float]] = {}
    for label, row in zip(labels, samples, strict=True):
        grouped.setdefault(label, []).append(row.car)
    sign = {"positive": 1, "negative": -1}.get(path.direction)
    aligned = (
        sum(sign * fmean(group) > 0 for group in grouped.values()) / len(grouped)
        if grouped and sign is not None
        else None
    )
    rank_weight = (
        path.seed_weight * (1 - weight) + aligned * weight if aligned is not None else path.seed_weight
    )
    sample_digest = (
        _digest(
            [
                (
                    row.event_id,
                    labels[index],
                    row.event_at.isoformat(),
                    row.outcome_at.isoformat(),
                    row.available_at.isoformat(),
                    row.car,
                    row.data_source,
                    row.data_version,
                )
                for index, row in enumerate(samples)
            ]
        )
        if samples
        else None
    )
    status = "observed_cluster_sample" if ready else "insufficient_independent_sample"
    return ExposureEstimate(
        path,
        cutoff,
        regime,
        horizon,
        _METHOD,
        stats,
        distribution,
        shrunk,
        interval,
        weight,
        aligned,
        rank_weight,
        status,
        sample_digest,
        tuple(sorted({(row.data_source, row.data_version) for row in samples})),
    )


class GraphSource(Protocol):
    def two_hop(self, themes: list[str]) -> list[dict]: ...


class ExposureResearch:
    def __init__(self, store: PointInTimeStore):
        self.store = store

    @staticmethod
    def _source(theme: str) -> str:
        return f"PolicyTheme:{theme}"

    @staticmethod
    def _target(path_key: str, horizon: str, regime: str) -> str:
        return _digest((path_key, horizon, regime))

    def capture_graph(
        self,
        graph: GraphSource,
        themes: Sequence[str],
        availability: Availability,
        *,
        effective_at: datetime | str | None = None,
    ) -> list[Version]:
        return self.capture_paths(
            (ExposurePath.from_graph(row) for row in graph.two_hop(list(themes))),
            availability,
            effective_at=effective_at,
        )

    def capture_paths(
        self,
        paths: Iterable[ExposurePath],
        availability: Availability,
        *,
        effective_at: datetime | str | None = None,
    ) -> list[Version]:
        versions = []
        for path in paths:
            source, target = self._source(path.theme), self._target(path.key, _PRIOR, "all")
            effective = _time(effective_at) if effective_at is not None else availability.available_at
            previous = self.store.relations_as_of(
                availability.available_at,
                source=source,
                relation=RELATION,
                target=target,
                effective_at=effective,
            )
            payload = {
                "path_key": path.key,
                "path": asdict(path),
                "horizon": _PRIOR,
                "regime": "all",
                "status": "graph_prior",
                "method": "ordinal_graph_prior",
            }
            if previous and self._equal_prior(previous[0], path):
                versions.append(previous[0])
            else:
                versions.append(
                    self.store.put_relation(
                        source,
                        RELATION,
                        target,
                        payload,
                        availability,
                        effective_at=effective,
                        supersedes=previous[0].version_id if previous else None,
                    )
                )
        return versions

    @staticmethod
    def _equal_prior(previous: Version, path: ExposurePath) -> bool:
        return ExposurePath(**previous.payload["properties"]["path"]) == path

    def update(
        self,
        path: ExposurePath,
        observations: Iterable[CARObservation],
        availability: Availability,
        *,
        horizon: str,
        regime: str,
        as_of: datetime | str | None = None,
        effective_at: datetime | str | None = None,
        **options,
    ) -> Version:
        cutoff = _time(as_of) if as_of is not None else availability.available_at
        if cutoff > availability.available_at or horizon == _PRIOR:
            raise ValueError("An exposure version cannot use future samples or replace its graph prior")
        prior = self.as_of(cutoff, theme=path.theme, path_key=path.key, horizon=_PRIOR, regime="all")
        if not prior or not self._equal_prior(prior[0], path):
            raise ValueError("Exposure update requires its matching point-in-time graph prior")
        estimate = estimate_exposure(
            path, observations, as_of=cutoff, horizon=horizon, regime=regime, **options
        )
        source, target = self._source(path.theme), self._target(path.key, horizon, regime)
        effective = _time(effective_at) if effective_at is not None else availability.available_at
        previous = self.store.relations_as_of(
            availability.available_at,
            source=source,
            relation=RELATION,
            target=target,
            effective_at=effective,
        )
        payload = json.loads(
            json.dumps(
                {
                    "path_key": path.key,
                    "prior_version_id": prior[0].version_id,
                    **asdict(estimate),
                },
                default=datetime.isoformat,
            )
        )
        if previous and previous[0].payload["properties"] == payload:
            return previous[0]
        return self.store.put_relation(
            source,
            RELATION,
            target,
            payload,
            availability,
            effective_at=effective,
            supersedes=previous[0].version_id if previous else None,
        )

    def link_event(
        self,
        event_id: str,
        cluster: str,
        regime: str,
        paths: Iterable[Version],
        tickers: set[str],
        availability: Availability,
    ) -> Version:
        """Freeze path assignments when the verified policy event is ingested."""
        saved = self.store.as_of(_MEMBERSHIPS, event_id, availability.available_at)
        if saved is not None:
            return saved
        if availability.event_at is None or not cluster or not regime:
            raise ValueError("Exposure membership requires an event time, cluster and market regime")
        registered = []
        for version in paths:
            properties = version.payload["properties"]
            if properties["horizon"] != _PRIOR or version.available_at > availability.available_at:
                raise ValueError("Membership requires an available graph-prior version")
            if properties["path"]["ticker"] in tickers:
                registered.append({"prior_version_id": version.version_id, "path": properties["path"]})
        return self.store.put_version(
            _MEMBERSHIPS,
            event_id,
            {"cluster": cluster, "regime": regime, "paths": registered},
            availability,
            effective_at=availability.available_at,
        )

    def observe_outcomes(
        self,
        event_id: str,
        ticker: str,
        observations: Mapping[str, tuple[datetime, float]],
        *,
        observed_at: datetime,
        data_source: str,
    ) -> list[Version]:
        """Archive only measured exit times; update the active graph-prior vintage."""
        observed = _time(observed_at)
        versions = []
        for horizon, (exit_at, car) in observations.items():
            exit_at = _time(exit_at)
            member = self.store.as_of(_MEMBERSHIPS, event_id, exit_at)
            if member is None or member.availability.event_at is None or member.available_at >= exit_at:
                continue
            regime, cluster = member.payload["regime"], member.payload["cluster"]
            for item in member.payload["paths"]:
                path = ExposurePath(**item["path"])
                if path.ticker != ticker:
                    continue
                sample = CARObservation(
                    path.key,
                    event_id,
                    cluster,
                    member.availability.event_at,
                    exit_at,
                    observed,
                    car,
                    horizon,
                    regime,
                    data_source,
                    _OUTCOME_SCHEMA,
                    observed=True,
                )
                namespace = f"research.exposure_outcomes.{path.key}.{horizon}"
                sample_version = self.store.as_of(namespace, event_id, observed)
                if sample_version is None:
                    observation = Availability(
                        exit_at,
                        observed,
                        observed,
                        data_source,
                        _OUTCOME_SCHEMA,
                        event_at=sample.event_at,
                    )
                    sample_version = self.store.put_version(
                        namespace,
                        event_id,
                        {**asdict(sample), "prior_version_id": item["prior_version_id"]},
                        observation,
                        effective_at=observed,
                    )
                current = self.as_of(observed, theme=path.theme, path_key=path.key, horizon=_PRIOR)
                if not current or current[0].version_id != item["prior_version_id"]:
                    continue
                calibrated = self.as_of(
                    observed, theme=path.theme, path_key=path.key, horizon=horizon, regime=regime
                )
                if (
                    calibrated
                    and _time(calibrated[0].payload["properties"]["cutoff"]) >= sample_version.available_at
                ):
                    versions.append(calibrated[0])
                    continue
                eligible = (
                    CARObservation(
                        **{key: value for key, value in outcome.payload.items() if key != "prior_version_id"}
                    )
                    for outcome in self.store.scan_as_of(namespace, observed)
                    if outcome.payload["prior_version_id"] == item["prior_version_id"]
                )
                availability = Availability(observed, observed, observed, data_source, _OUTCOME_SCHEMA)
                versions.append(
                    self.update(
                        path,
                        eligible,
                        availability,
                        horizon=horizon,
                        regime=regime,
                    )
                )
        return versions

    def as_of(
        self,
        at: datetime | str,
        *,
        theme: str | None = None,
        path_key: str | None = None,
        horizon: str | None = None,
        regime: str | None = None,
        effective_at: datetime | str | None = None,
    ) -> list[Version]:
        rows = self.store.relations_as_of(
            at,
            source=self._source(theme) if theme else None,
            relation=RELATION,
            target=self._target(path_key, horizon, regime) if path_key and horizon and regime else None,
            effective_at=effective_at,
        )
        filters = {"path_key": path_key, "horizon": horizon, "regime": regime}
        matched = [
            row
            for row in rows
            if all(
                value is None or row.payload["properties"].get(key) == value for key, value in filters.items()
            )
        ]
        if not matched or horizon == _PRIOR:
            return matched
        priors = self.store.relations_as_of(
            at,
            source=self._source(theme) if theme else None,
            relation=RELATION,
            effective_at=effective_at,
        )
        active = {row.version_id for row in priors if row.payload["properties"].get("horizon") == _PRIOR}
        return [
            row
            for row in matched
            if row.payload["properties"].get("horizon") == _PRIOR
            or row.payload["properties"].get("prior_version_id") in active
        ]
