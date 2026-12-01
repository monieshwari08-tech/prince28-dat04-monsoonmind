import pytest

from monsoonmind.retrieval.evalset import (
    evaluate,
    hit_at_k,
    load_evalset,
    reciprocal_rank,
)


def test_load_evalset_reads_all_questions():
    items = load_evalset()
    assert len(items) == 10
    assert items[5]["expect"] == []


def test_load_evalset_rejects_invalid_json(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text("{invalid json}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="line 1"):
        load_evalset(path)


def test_hit_at_k_finds_expected_document():
    results = [
        {"title": "Other report"},
        {"title": "Northeast Monsoon 2023"},
    ]
    expected = [{"doc": "Northeast Monsoon 2023"}]

    assert hit_at_k(results, expected, k=5)
    assert not hit_at_k(results, expected, k=1)


def test_hit_at_k_checks_page_when_provided():
    results = [{"title": "Northeast Monsoon 2023", "page_no": 4}]

    assert hit_at_k(results, [{"doc": "monsoon 2023", "page": 4}])
    assert not hit_at_k(results, [{"doc": "monsoon 2023", "page": 5}])


def test_reciprocal_rank():
    results = [
        {"title": "Wrong report"},
        {"title": "Northeast Monsoon 2023"},
    ]

    assert reciprocal_rank(results, [{"doc": "monsoon 2023"}]) == pytest.approx(0.5)


def test_reciprocal_rank_returns_zero_when_not_found():
    results = [{"title": "Other report"}]

    assert reciprocal_rank(results, [{"doc": "monsoon 2023"}]) == 0.0


def test_unanswerable_question_has_no_relevant_result():
    results = [{"title": "Northeast Monsoon 2023"}]

    assert not hit_at_k(results, [], k=5)
    assert reciprocal_rank(results, []) == 0.0


def test_evaluate_calculates_hit_rate_and_mrr():
    questions = [
        {"expect": [{"doc": "monsoon 2023"}]},
        {"expect": [{"doc": "cyclone report"}]},
        {"expect": []},
    ]
    results = [
        [
            {"title": "Other report"},
            {"title": "Northeast Monsoon 2023"},
        ],
        [{"title": "Cyclone report"}],
        [{"title": "Northeast Monsoon 2023"}],
    ]

    metrics = evaluate(questions, results, k=5)

    assert metrics["hit@5"] == pytest.approx(2 / 3)
    assert metrics["mrr"] == pytest.approx(0.5)


def test_evaluate_rejects_mismatched_result_count():
    with pytest.raises(ValueError, match="Each evaluation question"):
        evaluate([{"expect": []}], [])
