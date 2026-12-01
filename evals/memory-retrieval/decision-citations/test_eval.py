"""Regression checks for the fixture boundary and citation grading."""

import json
from pathlib import Path
from urllib.error import URLError

import pytest

import run as bench
from score import grade

FIXTURES = Path(__file__).resolve().parent


def load(name):
    return json.loads((FIXTURES / name).read_text())


def cases():
    return load("corpus.json"), load("queries.json")


def hits(raw, question, mode="lexical"):
    return raw["questions"][question][mode]["hits"]


def test_offline_scope_and_graph_repairs(monkeypatch):
    def network_forbidden(*args):
        pytest.fail("offline retrieval attempted an Ollama call")

    monkeypatch.setattr(bench.Ollama, "request", network_forbidden)
    corpus, queries = cases()
    raw = bench.retrieve(corpus, queries)
    assert "sealed-orchestra" not in raw["eligible_card_ids"]
    assert "sealed-page" not in raw["eligible_card_ids"]
    assert raw["ollama"]["requests"] == 0
    assert not any("dot/adapter.py" in path for path in raw["graph_paths"])
    for question in raw["questions"].values():
        assert question["hybrid"]["status"] == "lexical-fallback"
        assert question["hybrid"]["hits"] == question["lexical"]["hits"]
        assert not question["dense"]["hits"]
    by_card = {row["id"]: row for row in hits(raw, "handoff-hardlink")}
    handoff = by_card["indexed-alias"]
    assert handoff["stored"]["line"] == 1849
    assert handoff["augmented"]["line"] == 1855


def test_moved_symbol_and_wrong_symbol_grading():
    corpus, queries = cases()
    queries = [q for q in queries if q["id"] in ("connector-retry", "receipt-timeout")]
    raw = bench.retrieve(corpus, queries)
    scored = grade(raw, load("gold.json"))
    for question, status in [("connector-retry", "unresolvable"), ("receipt-timeout", "wrong-symbol")]:
        entry = scored["questions"][question]["lexical"]
        assert entry["decision_rank"] is not None
        assert entry["stored"]["status"] == status
        assert entry["augmented"]["status"] == "correct"
    moved = next(hit for hit in hits(raw, "connector-retry") if hit["id"] == "ambiguous-submit")
    assert moved["augmented"]["path"] == "src/brigade/dot/fleet_runner.py"


def test_embedding_scope_and_failure_fallback():
    requested = []

    def fake_request(route, payload):
        if route == "/api/tags":
            return {"models": [{"name": bench.MODEL, "digest": "b" * 64}]}
        requested.append(payload["input"])
        if len(requested) > 1:
            raise URLError("fixture outage")
        return {"embeddings": [[1.0, 2.0] for _ in payload["input"]]}

    corpus, queries = cases()
    raw = bench.retrieve(corpus, queries[:1], ollama=bench.Ollama(request=fake_request))
    assert len(requested[0]) == len(raw["eligible_card_ids"])
    assert all("violet lantern" not in text and "sealed panel" not in text for text in requested[0])
    by_mode = raw["questions"]["inbox-cutover"]
    assert by_mode["dense"]["status"] == "unavailable"
    assert by_mode["hybrid"]["status"] == "lexical-fallback"
    assert by_mode["hybrid"]["hits"] == by_mode["lexical"]["hits"]


def test_removing_denied_inputs_does_not_change_rank_or_embedding(monkeypatch):
    corpus, queries = cases()
    seen_sources = []
    git_symbols = bench.git_symbols

    def check_source(revision, path):
        assert path != "src/brigade/dot/adapter.py", "denied source reached the graph reader"
        seen_sources.append(path)
        return git_symbols(revision, path)

    monkeypatch.setattr(bench, "git_symbols", check_source)

    def run(candidate_corpus):
        embedded = []

        def fake_request(route, payload):
            if route == "/api/tags":
                return {"models": [{"name": bench.MODEL, "digest": "b" * 64}]}
            texts = payload["input"]
            embedded.extend(texts)
            return {"embeddings": [[len(text), sum(ord(ch) for ch in text) % 57 + 1] for text in texts]}

        result = bench.retrieve(candidate_corpus, queries, ollama=bench.Ollama(request=fake_request))
        ranks = {query["id"]: {mode: hits(result, query["id"], mode) for mode in bench.MODES} for query in queries}
        return ranks, embedded

    allowed = {
        **corpus,
        "cards": [card for card in corpus["cards"] if card["scope"] == "public"],
        "files": [file for file in corpus["files"] if file["scope"] == "public"],
    }
    mixed = run(corpus)
    public_only = run(allowed)
    assert mixed == public_only
    assert seen_sources
    assert all(hits_for_mode for rank_by_mode in mixed[0].values() for hits_for_mode in rank_by_mode.values())
    query = mixed[0]["connector-retry"]
    hits_by_card = {row["id"]: row for mode in query.values() for row in mode}
    assert hits_by_card["connector-wait"]["stored"] is None
    assert hits_by_card["connector-wait"]["augmented"]["path"] == "src/brigade/dot/fleet_runner.py"


def test_candidate_entry_point_reads_no_gold(monkeypatch, capsys):
    def only_candidate_files(path):
        assert path.name in ("queries.json", "corpus.json")
        return load(path.name)

    monkeypatch.setattr(bench, "read_json", only_candidate_files)
    monkeypatch.setattr("sys.argv", ["run.py"])
    bench.main()
    assert len(json.loads(capsys.readouterr().out)["questions"]) == len(load("queries.json"))


def test_pointer_must_resolve_at_frozen_revision():
    from score import check_pointer

    gold = load("gold.json")
    revision = gold["revision"]
    target = gold["questions"]["page-token"]
    actual = {"revision": revision, "path": target["path"], "symbol": target["symbol"], "line": 54}
    assert check_pointer(actual, target, revision, bench.git_symbols) == "correct"
    assert check_pointer({**actual, "revision": "0" * 40}, target, revision, bench.git_symbols) == "wrong-revision"
    assert check_pointer({**actual, "line": 53}, target, revision, bench.git_symbols) == "unresolvable"
