#!/usr/bin/env python3
"""Score DocPull's cheap heuristics against labeled fixtures.

Runs three heuristics over ``tests/fixtures/heuristics``:

* versions: ``url_versions.infer_version_detail`` on ``versions.jsonl``.
* conflicts: ``query_conflicts.find_conflicts`` on ``conflicts.jsonl``.
* impact: the passage classifier behind ``docpull impact`` on ``impact.jsonl``.

Prints precision and recall per heuristic and per rule, then every miss and
false positive with its note. ``--json`` prints the report as JSON instead.
Exits 1 when a precision floor fails; recall is reported, never gated.

Semantic impact cases use a deterministic fake embedder defined here (cosine
over word counts after a small synonym map), never a real model, so they test
the classifier's wiring and thresholds, not embedding quality.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "heuristics"
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from docpull.impact import _classify_change, _passage_in  # noqa: E402
from docpull.query_conflicts import find_conflicts  # noqa: E402
from docpull.url_versions import infer_version_detail  # noqa: E402

FLOORS = {"versions": 0.95, "conflicts": 0.95, "impact_contradicted": 0.90}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _ratio(hits: int, total: int) -> float | None:
    return round(hits / total, 4) if total else None


def eval_versions(path: Path) -> dict[str, Any]:
    rows = _read_jsonl(path)
    predicted = correct = positives = found = 0
    per_rule: dict[str, Counter[str]] = defaultdict(Counter)
    misses: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    for row in rows:
        detail = infer_version_detail(row["url"], row.get("html_meta"))
        expected = row.get("expected")
        got = detail["version"] if detail else None
        if expected is not None:
            positives += 1
        if detail is not None:
            predicted += 1
            ok = got == expected
            per_rule[detail["rule"]]["predicted"] += 1
            if ok:
                correct += 1
                per_rule[detail["rule"]]["correct"] += 1
            else:
                false_positives.append(
                    {
                        "url": row["url"],
                        "expected": expected,
                        "got": got,
                        "rule": detail["rule"],
                        "note": row["note"],
                    }
                )
        if expected is not None:
            if got == expected:
                found += 1
            elif detail is None:
                misses.append({"url": row["url"], "expected": expected, "note": row["note"]})
    return {
        "cases": len(rows),
        "predicted": predicted,
        "precision": _ratio(correct, predicted),
        "recall": _ratio(found, positives),
        "rules": {
            rule: {"predicted": c["predicted"], "precision": _ratio(c["correct"], c["predicted"])}
            for rule, c in sorted(per_rule.items())
        },
        "misses": misses,
        "false_positives": false_positives,
    }


def eval_conflicts(path: Path) -> dict[str, Any]:
    cases = _read_jsonl(path)
    predicted = correct = expected_total = found = 0
    per_rule: dict[str, Counter[str]] = defaultdict(Counter)
    misses: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        conflicts = find_conflicts(case["results"])
        expected = set(case["expected_terms"])
        terms = {conflict["term"] for conflict in conflicts}
        expected_total += len(expected)
        found += len(expected & terms)
        for conflict in conflicts:
            predicted += 1
            ok = conflict["term"] in expected
            per_rule[conflict["rule"]]["predicted"] += 1
            if ok:
                correct += 1
                per_rule[conflict["rule"]]["correct"] += 1
            else:
                false_positives.append(
                    {"case": index, "term": conflict["term"], "rule": conflict["rule"], "note": case["note"]}
                )
        for term in sorted(expected - terms):
            misses.append({"case": index, "term": term, "got": sorted(terms), "note": case["note"]})
    return {
        "cases": len(cases),
        "predicted": predicted,
        "precision": _ratio(correct, predicted),
        "recall": _ratio(found, expected_total),
        "rules": {
            rule: {"predicted": c["predicted"], "precision": _ratio(c["correct"], c["predicted"])}
            for rule, c in sorted(per_rule.items())
        },
        "misses": misses,
        "false_positives": false_positives,
    }


# Deterministic stand-in for an embedding model: canonical word counts, cosine.
_FAKE_SYNONYMS = {
    "lapse": "expire",
    "lapses": "expire",
    "expires": "expire",
    "expired": "expire",
    "credential": "token",
    "credentials": "token",
    "tokens": "token",
    "unrefreshed": "refresh",
    "refreshed": "refresh",
    "unless": "refresh",
    "calls": "request",
    "call": "request",
    "requests": "request",
    "throttled": "limit",
    "throttle": "limit",
    "capped": "limit",
    "cap": "limit",
    "limits": "limit",
    "maximum": "limit",
    "max": "limit",
    "uploads": "upload",
    "files": "file",
    "kept": "retain",
    "retained": "retain",
    "stored": "retain",
    "deleted": "delete",
    "removed": "delete",
    "purged": "delete",
    "waits": "wait",
    "waiting": "wait",
    "times": "timeout",
    "out": "timeout",
}
_FAKE_STOP = frozenset(
    {"a", "an", "the", "is", "are", "be", "of", "to", "in", "for", "after", "at", "on", "by", "and"}
)
_FAKE_WORD_RE = re.compile(r"[a-z]+")


def _fake_word(word: str) -> str:
    if word in _FAKE_SYNONYMS:
        return _FAKE_SYNONYMS[word]
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _fake_vector(text: str) -> Counter[str]:
    words = (_fake_word(w) for w in _FAKE_WORD_RE.findall(text.lower()))
    return Counter(w for w in words if w not in _FAKE_STOP)


def fake_similarity(passage: str, texts: list[str]) -> list[float]:
    """Cosine of canonical word counts; numbers are ignored, as embedders mostly do."""
    left = _fake_vector(passage)
    scores = []
    for text in texts:
        right = _fake_vector(text)
        dot = sum(left[w] * right[w] for w in left)
        norm = math.sqrt(sum(v * v for v in left.values())) * math.sqrt(sum(v * v for v in right.values()))
        scores.append(dot / norm if norm else 0.0)
    return scores


def classify_impact(old_text: str, new_text: str, *, semantic: bool) -> dict[str, Any]:
    """Status for a cited passage ``old_text`` against the new document ``new_text``."""
    if _passage_in(old_text, new_text) is not None:
        return {"status": "valid"}
    return _classify_change(old_text, new_text, None, fake_similarity if semantic else None)


def eval_impact(path: Path) -> dict[str, Any]:
    cases = _read_jsonl(path)
    statuses = ("valid", "stale", "contradicted", "reworded")
    predicted: Counter[str] = Counter()
    correct: Counter[str] = Counter()
    labeled: Counter[str] = Counter()
    per_rule: dict[str, Counter[str]] = defaultdict(Counter)
    misses: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    agree = 0
    for index, case in enumerate(cases):
        item = classify_impact(case["old_text"], case["new_text"], semantic=bool(case.get("semantic")))
        got, expected = item["status"], case["expected"]
        predicted[got] += 1
        labeled[expected] += 1
        rule = item.get("rule")
        if rule:
            per_rule[rule]["predicted"] += 1
        if got == expected:
            agree += 1
            correct[got] += 1
            if rule:
                per_rule[rule]["correct"] += 1
            continue
        entry = {"case": index, "expected": expected, "got": got, "rule": rule, "note": case["note"]}
        if got in {"contradicted", "reworded"}:
            false_positives.append(entry)
        else:
            misses.append(entry)
    return {
        "cases": len(cases),
        "accuracy": _ratio(agree, len(cases)),
        "statuses": {
            status: {
                "predicted": predicted[status],
                "labeled": labeled[status],
                "precision": _ratio(correct[status], predicted[status]),
                "recall": _ratio(correct[status], labeled[status]),
            }
            for status in statuses
        },
        "contradicted_precision": _ratio(correct["contradicted"], predicted["contradicted"]),
        "contradicted_recall": _ratio(correct["contradicted"], labeled["contradicted"]),
        "rules": {
            rule: {"predicted": c["predicted"], "precision": _ratio(c["correct"], c["predicted"])}
            for rule, c in sorted(per_rule.items())
        },
        "misses": misses,
        "false_positives": false_positives,
    }


def run(fixtures: Path = FIXTURES) -> dict[str, Any]:
    """Evaluate every heuristic and check the precision floors."""
    versions = eval_versions(fixtures / "versions.jsonl")
    conflicts = eval_conflicts(fixtures / "conflicts.jsonl")
    impact = eval_impact(fixtures / "impact.jsonl")
    measured = {
        "versions": versions["precision"],
        "conflicts": conflicts["precision"],
        "impact_contradicted": impact["contradicted_precision"],
    }
    floors = {
        name: {"floor": floor, "precision": measured[name], "ok": (measured[name] or 0.0) >= floor}
        for name, floor in FLOORS.items()
    }
    return {
        "versions": versions,
        "conflicts": conflicts,
        "impact": impact,
        "floors": floors,
        "ok": all(entry["ok"] for entry in floors.values()),
    }


def _print_report(report: dict[str, Any]) -> None:
    for name in ("versions", "conflicts"):
        section = report[name]
        print(
            f"{name}: cases={section['cases']} predicted={section['predicted']} "
            f"precision={section['precision']} recall={section['recall']}"
        )
        for rule, stats in section["rules"].items():
            print(f"  {rule}: predicted={stats['predicted']} precision={stats['precision']}")
    impact = report["impact"]
    print(f"impact: cases={impact['cases']} accuracy={impact['accuracy']}")
    for status, stats in impact["statuses"].items():
        print(
            f"  {status}: predicted={stats['predicted']} labeled={stats['labeled']} "
            f"precision={stats['precision']} recall={stats['recall']}"
        )
    for rule, stats in impact["rules"].items():
        print(f"  {rule}: predicted={stats['predicted']} precision={stats['precision']}")
    for name in ("versions", "conflicts", "impact"):
        for label in ("false_positives", "misses"):
            entries = report[name][label]
            if entries:
                print(f"{name} {label.replace('_', ' ')} ({len(entries)}):")
                for entry in entries:
                    print("  " + json.dumps(entry, ensure_ascii=False))
    for name, entry in report["floors"].items():
        status = "ok" if entry["ok"] else "FAIL"
        print(f"floor {name}: precision={entry['precision']} floor={entry['floor']} {status}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    parser.add_argument("--fixtures", type=Path, default=FIXTURES, help="Fixture directory")
    args = parser.parse_args(argv)
    report = run(args.fixtures)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
