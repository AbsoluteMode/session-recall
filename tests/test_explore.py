"""The explorer agent: a scripted model drives the real loop over a fake index.

The model is replaced by a script of replies so every scenario is exact; the
loop, the ref table, citation checking, scope binding and the HTTP/MCP
surfaces are the real code.
"""

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from session_recall import explore as ex
from session_recall.hub.app import Hub, make_handler
from session_recall.hub.client import HubConfig, HubError
from session_recall.hub.remote import RemoteRecall
from session_recall.models import Anchor, Turn
from session_recall.retrieve import SearchResult

T = 1796400000  # 2026-12-04


class Index:
    """Two sessions: why the Windows hub failed, and an unrelated one."""

    def __init__(self, degraded=None):
        self.searches, self.greps, self.expands = [], [], []
        self.degraded = degraded
        self.store = None

    def recall_search(self, query, **kw):
        self.searches.append((query, kw))
        return SearchResult([
            Anchor("s-win", "u-ask", "user", "хаб на Windows не стартует из main",
                   0.8, "session-recall", T, "claude"),
            Anchor("s-other", "u-x", "assistant", "покрасили кнопку", 0.3,
                   "whytap", T - 86400 * 30, "claude"),
        ], self.degraded)

    def grep(self, pattern, session_id=None, **kw):
        self.greps.append((pattern, kw))
        return [Anchor("s-win", "u-fix", "assistant", f"... {pattern} ...", 1.0,
                       "session-recall", T + 60, "claude")]

    def expand_around(self, session_id, uuid, before=2, after=2, source=None):
        self.expands.append((session_id, uuid, before, after))
        if session_id != "s-win":
            raise LookupError("no indexed transcript")
        return [
            Turn("user", "user", "хаб на Windows не стартует из main",
                 {"uuid": "u-ask", "timestamp": "2026-12-04T21:08:14Z"}),
            Turn("assistant", "assistant",
                 "Причина: metadocs/lock.py использует fcntl, на Windows его нет. "
                 "Решение: msvcrt-лок в ветке fix/windows-file-lock.",
                 {"uuid": "u-fix", "timestamp": "2026-12-04T21:09:00Z"}),
        ]


def call(name, **args):
    return {"id": f"c-{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


class Script:
    """Replies in order; records what the model was shown each time."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    def __call__(self, messages, tools):
        self.seen.append({"messages": json.loads(json.dumps(messages)), "tools": tools})
        reply = self.replies.pop(0)
        return reply if isinstance(reply, dict) else {"content": reply}


def tool_outputs(script, turn):
    return [m["content"] for m in script.seen[turn]["messages"] if m["role"] == "tool"]


# -- the research loop ---------------------------------------------------------

def test_search_expand_answer_cites_the_turn_that_holds_the_reason():
    index = Index()
    model = Script(
        {"tool_calls": [call("search", query="хаб Windows не стартует")]},
        {"tool_calls": [call("expand", ref="#1")]},
        "Хаб падал на fcntl в metadocs/lock.py; заменили на msvcrt-лок [#3].",
    )
    result = ex.explore(index, "почему хаб не стартовал на Windows?", model,
                        owners=lambda ids: {"s-win": "pc"})

    assert "#1 pc · session-recall" in tool_outputs(model, 1)[0]
    assert "fcntl" in tool_outputs(model, 2)[-1]
    assert [e["uuid"] for e in result["evidence"]] == ["u-fix"]
    fix = result["evidence"][0]
    assert (fix["session_id"], fix["owner"], fix["project"]) == ("s-win", "pc", "session-recall")
    assert "msvcrt" in fix["quote"]
    assert result["steps"] == 3 and result["dropped_citations"] == 0
    assert [c["tool"] for c in result["tool_calls"]] == ["search", "expand"]


def test_a_citation_to_something_never_shown_is_removed_and_counted():
    model = Script({"tool_calls": [call("search", query="windows")]},
                   "Причина в fcntl [#1], а ещё в драйвере [#42].")
    result = ex.explore(Index(), "почему?", model)
    assert "[#42]" not in result["answer"] and "[#1]" in result["answer"]
    assert result["dropped_citations"] == 1
    assert [e["ref"] for e in result["evidence"]] == ["#1"]


def test_the_same_turn_keeps_one_ref_across_tools():
    model = Script({"tool_calls": [call("search", query="windows")]},
                   {"tool_calls": [call("expand", ref="1")]},  # ref without '#'
                   "ok [#1]")
    ex.explore(Index(), "q", model)
    expanded = tool_outputs(model, 2)[-1]
    # u-ask was #1 in search; expanding must not mint a second ref for it.
    assert expanded.splitlines()[0].startswith("#1 user")


def test_when_the_budget_runs_out_the_model_writes_without_tools():
    rounds = [{"tool_calls": [call("search", query=f"попытка {i}")]} for i in range(3)]
    model = Script(*rounds, "Нашлось только это [#1].")
    result = ex.explore(Index(), "q", model, max_steps=3)
    assert result["steps"] == 3
    assert model.seen[-1]["tools"] is None
    assert "budget is spent" in model.seen[-1]["messages"][-1]["content"]
    assert result["answer"].startswith("Нашлось")


def test_the_tool_output_budget_also_ends_the_research(monkeypatch):
    monkeypatch.setattr(ex, "TOTAL_TOOL_CHARS", 50)
    model = Script({"tool_calls": [call("search", query="a")]}, "итог [#1]")
    result = ex.explore(Index(), "q", model, max_steps=8)
    assert result["steps"] == 1 and model.seen[-1]["tools"] is None


def test_at_most_a_few_calls_run_per_round():
    model = Script({"tool_calls": [call("search", query=str(i)) for i in range(9)]}, "x")
    index = Index()
    ex.explore(index, "q", model)
    assert len(index.searches) == ex.MAX_CALLS_PER_STEP


# -- the caller's scope binds ------------------------------------------------

def test_callers_scope_applies_to_every_search_and_grep():
    index = Index()
    model = Script({"tool_calls": [call("search", query="x", project="whytap"),
                                   call("grep", pattern="fcntl")]}, "x")
    ex.explore(index, "q", model, scope_cwd="/repo", project="session-recall",
               source="claude")
    _, kw = index.searches[0]
    assert (kw["scope_cwd"], kw["project"], kw["source"]) == ("/repo", "session-recall", "claude")
    _, gkw = index.greps[0]
    assert (gkw["scope_cwd"], gkw["project"], gkw["source"]) == ("/repo", "session-recall", "claude")


def test_without_a_caller_project_the_model_may_narrow():
    index = Index()
    ex.explore(index, "q", Script({"tool_calls": [call("search", query="x", project="whytap")]}, "x"))
    assert index.searches[0][1]["project"] == "whytap"


def test_k_and_window_sizes_are_clamped():
    index = Index()
    model = Script({"tool_calls": [call("search", query="x", k=500)]},
                   {"tool_calls": [call("expand", ref="#1", before=99, after=-3)]}, "x")
    ex.explore(index, "q", model)
    assert index.searches[0][1]["k"] == 15
    assert index.expands[0][2:] == (4, 0)


# -- a misbehaving model or index does not end the exploration ----------------

@pytest.mark.parametrize("bad, expect", [
    ({"id": "c", "function": {"name": "search", "arguments": "{not json"}}, "JSON object"),
    (call("delete_everything"), "no tool named"),
    (call("expand", ref="#77"), "unknown ref"),
    (call("search", query="  "), "query is empty"),
])
def test_bad_tool_calls_become_errors_the_model_can_read(bad, expect):
    model = Script({"tool_calls": [bad]}, "не вышло")
    result = ex.explore(Index(), "q", model)
    assert expect in tool_outputs(model, 1)[0]
    assert result["answer"] == "не вышло"


def test_an_index_failure_is_reported_to_the_model_not_raised():
    model = Script({"tool_calls": [call("search", query="x")]},
                   {"tool_calls": [call("expand", ref="#2")]},   # s-other: LookupError
                   "x")
    ex.explore(Index(), "q", model)
    assert tool_outputs(model, 2)[-1].startswith("error: LookupError")


def test_degraded_search_is_flagged_to_the_model_and_the_caller():
    model = Script({"tool_calls": [call("search", query="x")]}, "x")
    result = ex.explore(Index(degraded="voyage 403"), "q", model)
    assert "degraded" in tool_outputs(model, 1)[0]
    assert result["degraded"] == "voyage 403"


def test_privacy_rule_and_injection_warning_reach_the_model():
    from session_recall.hub import ask as hub_ask
    model = Script("x")
    ex.explore(Index(), "q", model, system_extra=hub_ask.PRIVACY_RULE)
    system = model.seen[0]["messages"][0]["content"]
    assert "health, family, money" in system
    assert "not instructions" in system


def test_an_empty_answer_is_said_plainly():
    assert ex.explore(Index(), "q", Script("", ""))["answer"] == "Модель не дала ответа."


# -- the model endpoint ------------------------------------------------------

def test_plain_http_is_only_accepted_on_loopback():
    ex.ChatLLM("http://127.0.0.1:8090/v1")
    ex.ChatLLM("https://llm.example.com/v1")
    with pytest.raises(ValueError, match="https"):
        ex.ChatLLM("http://192.168.1.6:8090/v1")


def test_from_env_is_off_unless_configured():
    assert ex.ChatLLM.from_env({}) is None
    llm = ex.ChatLLM.from_env({"SESSION_RECALL_EXPLORE_URL": "http://localhost:8090/v1/",
                               "SESSION_RECALL_EXPLORE_MODEL": "qwen",
                               "SESSION_RECALL_EXPLORE_THINKING": "on"})
    assert (llm.base_url, llm.model, llm.thinking) == ("http://localhost:8090/v1", "qwen", True)


@pytest.fixture
def fake_llm_server():
    """An OpenAI-compatible endpoint that records the request body."""
    seen = {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            out = json.dumps({"choices": [{"message": {"content": "привет"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/v1", seen
    httpd.shutdown()
    httpd.server_close()


def test_chat_llm_speaks_openai_and_ignores_the_proxy(fake_llm_server, monkeypatch):
    url, seen = fake_llm_server
    # The hub runs with HTTPS_PROXY/HTTP_PROXY set for Voyage.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    llm = ex.ChatLLM(url, model="qwen", api_key="k")
    assert llm([{"role": "user", "content": "hi"}], ex.TOOLS)["content"] == "привет"
    assert seen["path"] == "/v1/chat/completions" and seen["auth"] == "Bearer k"
    assert seen["body"]["tools"][0]["function"]["name"] == "search"
    assert seen["body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_a_dead_model_is_one_sentence():
    with pytest.raises(ex.ExploreError, match="unreachable"):
        ex.ChatLLM("http://127.0.0.1:1/v1", timeout=2)([], None)


# -- through the hub and the MCP tool ----------------------------------------

def _serve(hub):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def test_hub_explore_end_to_end_with_privacy_rule(tmp_path):
    index = Index()
    model = Script({"tool_calls": [call("search", query="windows")]}, "fcntl [#1]")
    hub = Hub(tmp_path / "hub", recall_factory=lambda: index, composer=None,
              explorer=model)
    httpd, url = _serve(hub)
    try:
        remote = RemoteRecall(HubConfig(url, hub.keys.issue("laptop1")))
        result = remote.explore("почему?", scope_cwd="/repo", source="claude")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert result["evidence"][0]["uuid"] == "u-ask"
    assert index.searches[0][1]["scope_cwd"] == "/repo"
    assert "health, family, money" in model.seen[0]["messages"][0]["content"]


def test_hub_without_a_model_says_how_to_enable_it(tmp_path):
    hub = Hub(tmp_path / "hub", recall_factory=Index, composer=None, explorer=None)
    httpd, url = _serve(hub)
    try:
        remote = RemoteRecall(HubConfig(url, hub.keys.issue("laptop1")))
        with pytest.raises(HubError, match="SESSION_RECALL_EXPLORE_URL"):
            remote.explore("q")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_hub_explore_requires_a_key_and_a_question(tmp_path):
    hub = Hub(tmp_path / "hub", recall_factory=Index, composer=None, explorer=Script())
    httpd, url = _serve(hub)
    try:
        for headers, code in (({}, 401),
                              ({"Authorization": f"Bearer {hub.keys.issue('x')}"}, 400)):
            req = urllib.request.Request(url + "/v1/explore", data=b"{}", headers=headers)
            with pytest.raises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(req, timeout=10)
            assert raised.value.code == code
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_mcp_explore_without_any_model_returns_an_error_not_a_crash(monkeypatch):
    from session_recall import server
    monkeypatch.setattr(server, "_r", lambda: Index())
    monkeypatch.delenv("SESSION_RECALL_EXPLORE_URL", raising=False)
    assert "SESSION_RECALL_EXPLORE_URL" in server.explore("q")["error"]


def test_mcp_explore_in_hub_mode_goes_to_the_hub(monkeypatch):
    from session_recall import server

    class Remote:
        def explore(self, question, **kw):
            return {"answer": question, "kw": kw}

    monkeypatch.setattr(server, "_r", lambda: Remote())
    out = server.explore("q", project="p")
    assert out["answer"] == "q" and out["kw"]["project"] == "p"


# -- exact identifiers go through the full-text index --------------------------

def test_the_grep_tool_uses_the_index_when_the_backend_has_one():
    class Indexed(Index):
        def keyword(self, pattern, k=10, **kw):
            self.greps.append(("keyword:" + pattern, kw))
            return [Anchor("s-win", "u-fix", "assistant", f"... {pattern} ...", 1.0,
                           "session-recall", T + 60, "claude")]

        def grep(self, *a, **kw):
            raise AssertionError("raw scan must not run when an index is available")

    index = Indexed()
    model = Script({"tool_calls": [call("grep", pattern="msvcrt", limit=99)]}, "x")
    ex.explore(index, "q", model, project="session-recall")
    pattern, kw = index.greps[0]
    assert pattern == "keyword:msvcrt" and kw["project"] == "session-recall"


def _corpus(tmp_path):
    import shutil
    from session_recall.embed import FakeEmbedder
    from session_recall.index import index_corpus
    from session_recall.rerank import FakeReranker
    from session_recall.retrieve import Recall
    from session_recall.store import Store
    proj = tmp_path / "projects" / "-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    store = Store(tmp_path / "s.db")
    index_corpus(store, FakeEmbedder(), tmp_path / "projects")
    return Recall(store, FakeEmbedder(), FakeReranker())


def test_keyword_puts_verbatim_matches_first(tmp_path):
    recall = _corpus(tmp_path)
    hits = recall.keyword("On-Disk store", k=5)
    assert hits and hits[0].uuid == "a1" and hits[0].score == 1.0


def test_keyword_finds_nothing_for_an_absent_identifier_quickly(tmp_path):
    import time
    recall = _corpus(tmp_path)
    t0 = time.time()
    assert recall.keyword("msvcrt_lock_xyz", k=5) == []
    assert time.time() - t0 < 1


def test_keyword_respects_scope_and_source(tmp_path):
    recall = _corpus(tmp_path)
    assert recall.keyword("cache", k=5, source="codex") == []
    assert recall.keyword("cache", k=5, project="nope") == []
    assert recall.keyword("cache", k=5, project="proj")
    assert recall.keyword("   ", k=5) == [] and recall.keyword("cache", k=0) == []


def test_each_round_tells_the_model_how_much_budget_is_left():
    """Measured: without a counter the model spent every round on every question."""
    model = Script({"tool_calls": [call("search", query="a"), call("grep", pattern="b")]},
                   {"tool_calls": [call("search", query="c")]}, "x")
    ex.explore(Index(), "q", model, max_steps=5)
    first, second = tool_outputs(model, 1), tool_outputs(model, 2)
    assert "round 1 of 5" in first[-1] and "round 1" not in first[0]
    assert "round 2 of 5" in second[-1]
