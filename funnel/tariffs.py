"""Conservative rule weights for tariff proposals with explicit operative language."""

from __future__ import annotations

import re

from common.models import RawEvent

_DUTY = r"(?:tariffs?|(?:import |customs |ad valorem )?dut(?:y|ies))"
_ACTION = r"(?:shall|must|hereby|will)"
_INTERVENING = r"[^.;\n]{0,80}?"
_TIGHTEN = r"(?:impos(?:e[sd]?|ing)|increas(?:e[sd]?|ing)|rais(?:e[sd]?|ing)|lev(?:y|ied)|establish(?:es|ed)?)"
_EASE = (r"(?:reduc(?:e[sd]?|ing)|lower(?:s|ed|ing)?|suspend(?:s|ed|ing)?|paus(?:e[sd]?|ing)|"
         r"remov(?:e[sd]?|ing)|terminat(?:e[sd]?|ion)|waiv(?:e[sd]?|ing)|revok(?:e[sd]?|ing)|"
         r"delay(?:s|ed|ing)?|repeal(?:s|ed|ing)?|rescind(?:s|ed|ing)?)")
_DIRECTION = {
    name: re.compile(
        rf"\b{_ACTION}\s+(?:be\s+)?{verbs}\b{_INTERVENING}\b{_DUTY}\b"
        rf"|\b{_DUTY}\b{_INTERVENING}\b{_ACTION}\s+(?:be\s+)?{verbs}\b",
        re.IGNORECASE,
    )
    for name, verbs in (("tightening", _TIGHTEN), ("easing", _EASE))
}
_ADDITIONAL = re.compile(rf"\b(?:shall|will) be subject to\b{_INTERVENING}\badditional\b{_INTERVENING}\b{_DUTY}\b",
                         re.IGNORECASE)
_ABATEMENT = re.compile(rf"\b{_DUTY}\b{_INTERVENING}\bshall (?:no longer|not) apply\b", re.IGNORECASE)
_CONDITIONAL = re.compile(r"\b(?:could|might|consider\w*|recommend\w*|investigat\w*|unless|propos(?:e[sd]?|al)|"
                          r"no [^.;\n]{0,25}\b(?:tariffs?|duties)|(?:tariff|duty) reductions? shall not apply)\b",
                          re.IGNORECASE)
_EXEMPTION = re.compile(rf"\bshall be exempt from\b{_INTERVENING}\b{_DUTY}\b", re.IGNORECASE)
_BROAD = re.compile(r"\b(?:all|every)\s+(?:covered\s+)?(?:imports?|imported\s+articles?|goods|products)\b",
                    re.IGNORECASE)
_SECTORS = {
    "steel": re.compile(r"\b(?:steel|HTSUS\s+72)\b", re.IGNORECASE),
    "autos": re.compile(r"\b(?:automobiles?|automotive|motor vehicles?|auto parts|HTSUS\s+87)\b", re.IGNORECASE),
    "retail": re.compile(r"\b(?:retail(?:ers?| goods)?|consumer goods|consumer products)\b", re.IGNORECASE),
}
_REVERSE = {"positive": "negative", "negative": "positive"}


def tariff_direction(event: RawEvent) -> tuple[str, set[str]]:
    meta = event.metadata
    if meta.get("document_stage") not in {"published", "white_house_release"}:
        return "uncertain", set()
    text = event.text
    if meta.get("document_prior_stage") == "published" or (
        meta.get("correction_document_keys") and meta.get("document_prior_id")
    ):
        text = "\n".join(line[1:] for line in str(meta.get("clause_diff", "")).splitlines()
                         if line.startswith("+") and not line.startswith("+++"))
    directions: set[str] = set()
    sectors: set[str] = set()
    for clause in re.split(r"(?<=[.!?;])\s+|\n+", text):
        if _CONDITIONAL.search(clause):
            continue
        tightening = bool(_DIRECTION["tightening"].search(clause) or _ADDITIONAL.search(clause))
        easing = bool(_DIRECTION["easing"].search(clause) or _ABATEMENT.search(clause) or _EXEMPTION.search(clause))
        if tightening:
            directions.add("tightening")
        if easing:
            directions.add("easing")
        if tightening or easing:
            sectors.update(_SECTORS if _BROAD.search(clause)
                           else (sector for sector, pattern in _SECTORS.items() if pattern.search(clause)))
    if len(directions) > 1:
        return "mixed", set()
    if len(directions) == 1 and sectors:
        return directions.pop(), sectors
    return "uncertain", set()


def rule_exposures(event: RawEvent, rows: list[dict]) -> tuple[list[dict], str | None]:
    if not any(row.get("theme") == "tariffs" for row in rows):
        return rows, None
    movement, sectors = tariff_direction(event)
    result = []
    for row in rows:
        if row.get("theme") != "tariffs":
            result.append(row)
            continue
        direction = row["direction"]
        if row.get("sector") not in sectors:
            direction = "mixed" if movement == "mixed" else "neutral"
        elif movement == "easing":
            direction = _REVERSE.get(direction, direction)
        result.append({**row, "direction": direction})
    return result, movement
