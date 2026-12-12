"""A failed embedder or reranker must be said out loud, an exact identifier
must reach the page without a reranker, and tool answers must stay small.

WHY: docs/decisions/2026-12-12-loud-degrade-rrf-lean-answers.md
"""
import hashlib
import inspect

import session_recall.server as server
from session_recall.embed import FakeEmbedder
from session_recall.models import Chunk, Turn
from session_recall.rerank import FakeReranker
from session_recall.retrieve import Recall
from session_recall.store import Store

DIM = 1024


def _vec(slot, weight=1.0, other=None):
    v = [0.0] * DIM
    v[slot] = weight
    if other is not None:
        v[other] = (1 - weight * weight) ** 0.5
    return v


def _chunk(uuid, text, ts=1, session_id=None, source="claude", role="assistant"):
    return Chunk(session_id=session_id or f"s-{uuid}", uuid=uuid, role=role, text=text,
                 project="p", cwd="/Users/me/repo", git_branch="b", ts=ts,
                 file_path=f"/{uuid}.jsonl", byte_offset=0, byte_len=5, turn_index=0,
                 content_hash=hashlib.sha256((uuid + text).encode()).hexdigest(),
                 source=source)


class _QueryAt(FakeEmbedder):
    """The query always lands on slot 0; documents get the vectors we store."""
    def embed_query(self, text):
        return _vec(0)


class _DownEmbedder(FakeEmbedder):
    def embed_query(self, text):
        raise RuntimeError("embedding api down")


class _DownReranker:
    def rerank(self, query, documents, top_k):
        raise TimeoutError("rerank gateway timed out")


def _store(tmp_path, n_fillers=40):
    """Forty turns close to the query by meaning and one far turn that holds
    the exact identifier the user typed."""
    store = Store(tmp_path / "i.db")
    for i in range(n_fillers):
        store.add(_chunk(f"f{i}", f"alpha beta gamma {i}"),
                  _vec(0, 0.99 - i * 0.001, other=1))
    store.add(_chunk("target", "the deploy failed with ERR_X9 on the gateway"),
              _vec(5))
    store.commit()
    return store


# --- a failed part is reported, and the model is told to pass it on ------------

def test_reranker_failure_is_reported_and_the_user_is_to_be_told(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(server, "_recall", Recall(store, _QueryAt(), _DownReranker()))
    out = server.recall_search("ERR_X9", k=3)
    assert out["anchors"], "a dead reranker must not cost the results"
    assert out["degraded"].startswith("no-rerank"), out["degraded"]
    assert "TimeoutError" in out["degraded"]
    assert "TELL THE USER" in out["notice"] and "reranker" in out["notice"]
    store.close()


def test_embedder_failure_carries_the_same_notice(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(server, "_recall", Recall(store, _DownEmbedder(), FakeReranker()))
    out = server.recall_search("ERR_X9", k=3)
    assert out["degraded"].startswith("fts-only")
    assert "TELL THE USER" in out["notice"] and "embeddings unavailable" in out["notice"]
    store.close()


def test_both_parts_down_names_both(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(server, "_recall", Recall(store, _DownEmbedder(), _DownReranker()))
    out = server.recall_search("ERR_X9", k=3)
    assert "fts-only" in out["degraded"] and "no-rerank" in out["degraded"]
    assert [a["uuid"] for a in out["anchors"]] == ["target"]
    store.close()


def test_healthy_search_has_no_notice(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(server, "_recall", Recall(store, _QueryAt(), FakeReranker()))
    out = server.recall_search("ERR_X9", k=3)
    assert out["degraded"] is None and "notice" not in out
    store.close()


def test_empty_history_with_a_dead_embedder_still_says_so(tmp_path, monkeypatch):
    store = Store(tmp_path / "empty.db")
    monkeypatch.setattr(server, "_recall", Recall(store, _DownEmbedder(), None))
    out = server.recall_search("anything", k=3)
    assert out["anchors"] == [] and "notice" in out
    store.close()


def test_explore_answer_carries_the_notice_and_hides_its_trace():
    result = {"answer": "x", "evidence": [], "tool_calls": [{"tool": "search"}],
              "degraded": "no-rerank: the reranker did not respond"}
    lean = server._lean(dict(result), debug=False)
    assert "tool_calls" not in lean and "TELL THE USER" in lean["notice"]
    assert server._lean(dict(result), debug=True)["tool_calls"]
    healthy = server._lean({"answer": "x", "degraded": None, "tool_calls": []}, False)
    assert "notice" not in healthy


# --- without a reranker an exact identifier still reaches the page ---------------

def test_exact_identifier_reaches_the_page_without_a_reranker(tmp_path):
    """First by words, 41st by meaning: it used to be appended after the whole
    semantic pool and never made the top 3."""
    store = _store(tmp_path)
    hits = Recall(store, _QueryAt(), None).recall_search("ERR_X9", k=3, candidates=10)
    assert "target" in [h.uuid for h in hits]
    assert hits[0].uuid == "f0", "the best semantic hit keeps the first place"
    assert hits.degraded is None, "no reranker configured is not a failure"
    store.close()


def test_same_holds_when_the_reranker_dies_mid_search(tmp_path):
    store = _store(tmp_path)
    hits = Recall(store, _QueryAt(), _DownReranker()).recall_search(
        "ERR_X9", k=3, candidates=10)
    assert "target" in [h.uuid for h in hits]
    store.close()


def test_a_turn_found_both_ways_outranks_single_list_hits(tmp_path):
    store = _store(tmp_path)
    store.add(_chunk("both", "ERR_X9 again, alpha beta"), _vec(0, 0.9855, other=1))
    store.commit()
    hits = Recall(store, _QueryAt(), None).recall_search("ERR_X9", k=3, candidates=10)
    assert hits[0].uuid == "both"
    store.close()


def test_recency_request_without_a_reranker_keeps_keyword_hits(tmp_path):
    store = _store(tmp_path)
    hits = Recall(store, _QueryAt(), None).recall_search(
        "latest ERR_X9", k=3, candidates=10, now=10)
    assert "target" in [h.uuid for h in hits]
    store.close()


def test_semantic_only_query_keeps_similarity_order(tmp_path):
    """No word of the query occurs anywhere: nothing to fuse, order unchanged."""
    store = _store(tmp_path)
    hits = Recall(store, _QueryAt(), None).recall_search("zzzunknownword", k=3)
    assert [h.uuid for h in hits] == ["f0", "f1", "f2"]
    store.close()


# --- meta docs switched off ------------------------------------------------------

def test_meta_docs_records_do_not_rank_when_the_feature_is_off(tmp_path):
    store = _store(tmp_path, n_fillers=2)
    store.add(_chunk("doc", "decision: ERR_X9 means the gateway is down",
                     source="metadocs", role="doc"), _vec(0))
    store.commit()
    on = Recall(store, _QueryAt(), None)
    off = Recall(store, _QueryAt(), None, metadocs=False)
    assert "doc" in [h.uuid for h in on.recall_search("ERR_X9", k=5)]
    assert "doc" not in [h.uuid for h in off.recall_search("ERR_X9", k=5)]
    assert "doc" in [h.uuid for h in on.keyword("ERR_X9")]
    assert "doc" not in [h.uuid for h in off.keyword("ERR_X9")]
    assert "target" in [h.uuid for h in off.recall_search("ERR_X9", k=5)]
    store.close()


def test_feature_is_off_exactly_when_its_config_is_absent(tmp_path, monkeypatch):
    from session_recall import config as app_config
    from session_recall.retrieve import metadocs_configured
    monkeypatch.setattr(app_config, "DATA_DIR", tmp_path)
    assert metadocs_configured() is False
    (tmp_path / "metadocs.json").write_text('{"repo": "/tmp/meta-docs"}')
    assert metadocs_configured() is True
    (tmp_path / "metadocs.json").write_text("{broken")
    assert metadocs_configured() is False, "a broken config must not break search"


# --- small answers ---------------------------------------------------------------

def _turn(n):
    return Turn(role="assistant", type="assistant", content="я" * n,
                raw={"uuid": "u", "timestamp": "t"}, source="claude")


def test_long_turns_are_cut_and_say_how_much_is_left():
    short, long = server._turns([_turn(50), _turn(70_000)], full=False)
    assert short["content"] == "я" * 50
    assert long["content"].startswith("я" * server.TURN_CHARS)
    assert len(long["content"]) < server.TURN_CHARS + 120
    assert f"{70_000 - server.TURN_CHARS} more chars" in long["content"]
    assert "full=true" in long["content"]


def test_full_returns_the_whole_turn_and_empty_content_survives():
    assert len(server._turns([_turn(70_000)], full=True)[0]["content"]) == 70_000
    empty = Turn(role="user", type="user", content="", raw={}, source="codex")
    assert server._turns([empty], full=False)[0]["content"] == ""
    assert server._turns([], full=False) == []


def test_expand_and_step_cut_by_default(monkeypatch):
    class _Big:
        def expand_around(self, *a, **kw):
            return [_turn(9000), _turn(10)]

        def step(self, *a, **kw):
            return [_turn(9000)]
    monkeypatch.setattr(server, "_recall", _Big())
    window = server.expand_around("s", "u")
    assert len(window[0]["content"]) < 2200 and window[1]["content"] == "я" * 10
    assert len(server.step("s", "u", "next")[0]["content"]) < 2200
    assert len(server.step("s", "u", "next", full=True)[0]["content"]) == 9000


def test_grep_returns_twenty_matches_unless_asked_for_more():
    from session_recall.hub.remote import RemoteRecall
    for fn in (server.grep, Recall.grep, RemoteRecall.grep):
        assert inspect.signature(fn).parameters["limit"].default == 20
