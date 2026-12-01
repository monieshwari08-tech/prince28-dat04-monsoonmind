"""Load retrieval evaluation questions and calculate ranking metrics."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def load_evalset(
    path: str | Path = "eval/retrieval_set.jsonl",
) -> list[dict[str, Any]]:
    """Load and validate the JSONL retrieval evaluation set."""
    items = []
    with Path(path).open(encoding="utf-8") as file:
        for line_no, line in enumerate(file, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {line_no}") from exc

            if not isinstance(item.get("q"), str) or not isinstance(item.get("expect"), list):
                raise ValueError(f"Line {line_no} must contain q and expect")

            items.append(item)

    return items


def _value(item: Any, *names: str) -> Any:
    for name in names:
        if isinstance(item, Mapping) and name in item:
            return item[name]
        if hasattr(item, name):
            return getattr(item, name)
    return None


def _matches(result: Any, expected: Mapping[str, Any]) -> bool:
    expected_doc = str(expected.get("doc", "")).casefold()
    actual_doc = _value(result, "doc", "title", "document_title", "filename", "source_url")

    if not expected_doc or actual_doc is None:
        return False
    if expected_doc not in str(actual_doc).casefold():
        return False

    expected_page = expected.get("page")
    if expected_page is not None:
        actual_page = _value(result, "page", "page_no")
        if actual_page is None or int(actual_page) != int(expected_page):
            return False

    return True


def hit_at_k(
    ranked_results: Sequence[Any],
    expected: Sequence[Mapping[str, Any]],
    k: int = 5,
) -> bool:
    """Return whether any relevant result appears in the first k results."""
    return any(_matches(result, target) for result in ranked_results[:k] for target in expected)


def reciprocal_rank(
    ranked_results: Sequence[Any],
    expected: Sequence[Mapping[str, Any]],
) -> float:
    """Return the reciprocal rank of the first relevant result."""
    for rank, result in enumerate(ranked_results, start=1):
        if any(_matches(result, target) for target in expected):
            return 1.0 / rank
    return 0.0


def evaluate(
    evalset: Sequence[Mapping[str, Any]],
    ranked_results: Sequence[Sequence[Any]],
    k: int = 5,
) -> dict[str, float]:
    """Calculate mean hit@k and MRR across evaluation questions."""
    if len(evalset) != len(ranked_results):
        raise ValueError("Each evaluation question needs one ranked result list")
    if not evalset:
        return {f"hit@{k}": 0.0, "mrr": 0.0}

    hits = [
        hit_at_k(results, item["expect"], k)
        for item, results in zip(evalset, ranked_results, strict=True)
    ]
    ranks = [
        reciprocal_rank(results, item["expect"])
        for item, results in zip(evalset, ranked_results, strict=True)
    ]

    return {
        f"hit@{k}": sum(hits) / len(hits),
        "mrr": sum(ranks) / len(ranks),
    }
