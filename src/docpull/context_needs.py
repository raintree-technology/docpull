"""Context contracts: the facts an agent must know, checked against locked claims.

Declared in ``docpull.yaml``::

    needs:
      - id: pro-price
        entity: Pro
        attribute: price
        scope: {per: month}
      - id: api-timeout
        attribute: timeout

A need is ``covered`` when at least one locked claim matches it, ``disputed``
when the matching claims disagree on the value, and ``uncovered`` when no
source states it. ``docpull ci`` fails on uncovered or disputed needs.
"""

from __future__ import annotations

from typing import Any

from .claims import normalize_name

NEED_STATUSES = ("covered", "disputed", "uncovered")


def _matches(need: dict[str, Any], claim: dict[str, Any]) -> bool:
    if claim["attribute"] != need["attribute"]:
        return False
    entity = need.get("entity")
    if entity:
        key = f" {claim['entity']['key']} "
        if f" {normalize_name(entity)} " not in key:
            return False
    scope = need.get("scope") or {}
    return all(str(claim["scope"].get(k)) == str(v) for k, v in scope.items())


def check_needs(needs: list[dict[str, Any]], claims: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    counts = dict.fromkeys(NEED_STATUSES, 0)
    for need in needs:
        matched = [claim for claim in claims if _matches(need, claim)]
        values: dict[str, dict[str, Any]] = {}
        for claim in matched:
            entry = values.setdefault(
                claim["value_key"], {"value": claim["value"], "unit": claim["unit"], "urls": []}
            )
            if claim["source"]["url"] not in entry["urls"]:
                entry["urls"].append(claim["source"]["url"])
        if not matched:
            status = "uncovered"
        elif len(values) > 1:
            status = "disputed"
        else:
            status = "covered"
        counts[status] += 1
        rows.append(
            {
                "id": need["id"],
                "status": status,
                "attribute": need["attribute"],
                "entity": need.get("entity"),
                "scope": need.get("scope") or {},
                "values": list(values.values()),
                "claim_ids": sorted({claim["claim_id"] for claim in matched}),
            }
        )
    return {"summary": {**counts, "total": len(needs)}, "needs": rows}


__all__ = ["NEED_STATUSES", "check_needs"]
