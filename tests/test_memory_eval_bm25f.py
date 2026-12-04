"""Field-weighted BM25 scoring on tiny in-memory fixtures."""

from __future__ import annotations

import pytest

from brigade.memory_retrieval_eval.adapters import bm25_adapter
from brigade.memory_retrieval_eval.bm25f import bm25f_adapter
from brigade.memory_retrieval_eval.corpus import CardDoc


def _card(card_id: str, title: str, body: str) -> CardDoc:
    return CardDoc(card_id=card_id, path=f"cards/{card_id}.md", title=title, tags=(), summary="", body=body)


def test_title_term_beats_repeated_term_in_long_body():
    cards = [
        _card("title", "quill", "filler " * 10),
        _card("body", "notes", "quill " * 4 + "filler " * 56),
    ]

    assert [card_id for card_id, _ in bm25_adapter(cards)("quill", 2)] == ["body", "title"]
    assert [card_id for card_id, _ in bm25f_adapter(cards)("quill", 2)] == ["title", "body"]


def test_unit_weights_match_bm25_ranking_order_on_body_matches():
    cards = [
        _card("single", "notes", "quill paper"),
        _card("double", "notes", "quill quill"),
        _card("other", "unrelated notebook notes", "ink paper"),
    ]

    expected_order = [card_id for card_id, _ in bm25_adapter(cards)("quill paper", 3)]
    weighted_order = [card_id for card_id, _ in bm25f_adapter(cards, weights=(1.0, 1.0, 1.0, 1.0))("quill paper", 3)]
    assert weighted_order == expected_order == ["single", "double", "other"]


@pytest.mark.parametrize("query", ["", "  ", ":"])
def test_empty_token_query_fallback_matches_bm25(query: str):
    cards = [
        _card("z", "notes:", ""),
        _card("a", "notes", "quill: paper"),
        _card("b", "notes", "quill paper"),
    ]

    assert bm25f_adapter(cards)(query, 1) == bm25_adapter(cards)(query, 1)
