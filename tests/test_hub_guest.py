"""Guest keys: a team app (Folio) asks the explorer on behalf of non-members.

The guest sees answers about the work and nothing else — no raw turns, no
quotes, no session ids, no uploads. Asserted through a real hub over HTTP.
"""

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from session_recall.hub import ask as hub_ask
from session_recall.hub.app import Hub, make_handler
from session_recall.hub.auth import KeyStore
from session_recall.models import Anchor, Turn
from session_recall.retrieve import SearchResult


class Index:
    def __init__(self):
        self.searches = []
        self.store = None

    def recall_search(self, query, **kw):
        self.searches.append(kw)
        return SearchResult([Anchor("s1", "u1", "assistant",
                                    "Folio выкатывается мёржем в main", 0.9,
                                    "team-folio", 1796400000, "claude")])

    def expand_around(self, *a, **kw):
        return [Turn("assistant", "assistant", "x", {"uuid": "u1"})]

    def grep(self, *a, **kw):
        return []

    def step(self, *a, **kw):
        return []

    def recent_sessions(self, **kw):
        return []


class Model:
    def __init__(self):
        self.systems = []
        self.replies = [{"tool_calls": [{"id": "c", "function": {
            "name": "search", "arguments": json.dumps({"query": "folio deploy"})}}]},
            {"content": "Мёрж в main сразу выкатывает Folio [#1]."}]

    def __call__(self, messages, tools):
        self.systems.append(messages[0]["content"])
        return self.replies.pop(0)


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_RECALL_GUEST_SUBJECT", "Максим")
    index, model = Index(), Model()
    hub = Hub(tmp_path / "hub", recall_factory=lambda: index, composer=None,
              explorer=model)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(path, body, key):
        req = urllib.request.Request(url + path, data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {key}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    post.url = url
    yield hub, index, model, post
    httpd.shutdown()
    httpd.server_close()


# -- the key store -------------------------------------------------------------

def test_guest_scope_is_recorded_and_old_keys_stay_members(tmp_path):
    keys = KeyStore(tmp_path / "keys.json")
    guest = keys.issue("folio", "Folio: вопросы о Максиме", scope="guest")
    member = keys.issue("laptop1")
    assert keys.principal(f"Bearer {guest}") == ("folio", "guest")
    assert keys.principal(f"Bearer {member}") == ("laptop1", "member")
    # A record written before scopes existed has no field at all.
    data = json.loads((tmp_path / "keys.json").read_text())
    for record in data.values():
        record.pop("scope")
    (tmp_path / "keys.json").write_text(json.dumps(data))
    assert keys.principal(f"Bearer {member}") == ("laptop1", "member")
    assert keys.verify(f"Bearer {guest}") == "folio"


def test_an_unknown_scope_is_refused(tmp_path):
    with pytest.raises(ValueError, match="scope"):
        KeyStore(tmp_path / "k.json").issue("x", scope="admin")


def test_revoking_a_guest_key_closes_it(served):
    hub, _, _, post = served
    key = hub.keys.issue("folio", scope="guest")
    hub.keys.revoke("folio")
    assert post("/v1/explore", {"question": "q"}, key)[0] == 401


# -- what a guest may call -----------------------------------------------------

@pytest.mark.parametrize("path, body", [
    ("/v1/search", {"query": "пароль"}),
    ("/v1/grep", {"pattern": "password"}),
    ("/v1/expand", {"session_id": "s1", "uuid": "u1"}),
    ("/v1/step", {"session_id": "s1", "uuid": "u1"}),
    ("/v1/recent", {}),
    ("/v1/ask", {"question": "q"}),
    ("/v1/ingest/manifest", {}),
    ("/v1/ingest", {"path": "claude/p/s.jsonl", "offset": 0, "data": ""}),
])
def test_a_guest_cannot_read_raw_history_or_upload(served, path, body):
    hub, index, _, post = served
    code, payload = post(path, body, hub.keys.issue("folio", scope="guest"))
    assert code == 403 and "explore" in payload["error"]
    assert index.searches == []


def test_a_guest_gets_the_answer_and_sources_but_no_quotes_or_ids(served):
    hub, _, _, post = served
    code, out = post("/v1/explore", {"question": "как выкатывается Folio?"},
                     hub.keys.issue("folio", scope="guest"))
    assert code == 200
    assert out["answer"] == "Мёрж в main сразу выкатывает Folio [#1]."
    assert out["sources"] == [{"ref": "#1", "project": "team-folio",
                               "when_human": out["sources"][0]["when_human"]}]
    flat = json.dumps(out, ensure_ascii=False)
    for leaked in ("s1", "u1", "quote", "tool_calls", "выкатывается мёржем"):
        assert leaked not in flat


def test_the_guest_rule_reaches_the_model_naming_whose_work_it_is(served):
    hub, _, model, post = served
    post("/v1/explore", {"question": "q"}, hub.keys.issue("folio", scope="guest"))
    system = model.systems[0]
    assert "teammate of Максим" in system
    assert "Never disclose" in system and "health, family, money" in system


def test_a_guest_cannot_steer_the_scope_away_from_the_whole_history(served):
    """scope_cwd/source are member conveniences; for a guest they would only be
    a way to probe which repos and agents exist."""
    hub, index, _, post = served
    post("/v1/explore", {"question": "q", "scope_cwd": "/Users/maxim/secret-repo",
                         "source": "codex"}, hub.keys.issue("folio", scope="guest"))
    assert index.searches[0]["scope_cwd"] is None
    assert index.searches[0]["source"] is None


def test_members_keep_the_full_exploration(served):
    hub, _, model, post = served
    code, out = post("/v1/explore", {"question": "q"}, hub.keys.issue("laptop1"))
    assert code == 200 and out["evidence"][0]["session_id"] == "s1"
    assert "teammate of" not in model.systems[0]


def test_guest_rule_has_a_neutral_default_subject():
    assert "the owner of this history" in hub_ask.guest_rule({})
    assert "Валентин" in hub_ask.guest_rule({"SESSION_RECALL_GUEST_SUBJECT": "Валентин"})


def test_guest_rule_limits_only_secrets_for_now():
    """Maxim 2026-12-05: the team writes articles about his work, including
    other companies, so no content limits for guests beyond secrets."""
    rule = hub_ask.guest_rule({"SESSION_RECALL_GUEST_SUBJECT": "Максим",
                               "SESSION_RECALL_GUEST_PROJECTS": "Folio"})
    assert "passwords, keys, tokens" in rule
    for gone in ("job search", "other employer", "Talk only about work", "team's projects"):
        assert gone not in rule


def test_a_slow_hub_is_one_sentence_not_a_traceback():
    """Measured on a Mac: a 300 s explore read timeout escaped as a bare
    TimeoutError traceback instead of the client's HubError."""
    import socket

    from session_recall.hub.client import HubConfig, HubError
    from session_recall.hub.remote import RemoteRecall

    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)                       # accepts, never answers
    try:
        remote = RemoteRecall(HubConfig(f"http://127.0.0.1:{silent.getsockname()[1]}",
                                        "sr_x_" + "0" * 32), timeout=1)
        with pytest.raises(HubError, match="did not answer in time|unreachable"):
            remote.recall_search("q")
    finally:
        silent.close()


# -- a guest key on a regular machine (Ilya's Mac, 2026-12-05) -------------------

def test_whoami_tells_a_key_its_scope(served):
    hub, _, _, post = served
    assert post("/v1/whoami", {}, hub.keys.issue("ilya", scope="guest")) == \
        (200, {"owner": "ilya", "scope": "guest"})
    assert post("/v1/whoami", {}, hub.keys.issue("laptop1")) == \
        (200, {"owner": "laptop1", "scope": "member"})


def test_join_with_a_guest_key_remembers_it_and_sends_nothing(served, tmp_path, monkeypatch):
    from session_recall.hub import client

    hub, index, _, post = served
    path = tmp_path / "hub.json"
    cfg = client.join(post.url, hub.keys.issue("ilya", scope="guest"), path=path)
    assert cfg.scope == "guest"
    assert client.HubConfig.load(path).scope == "guest"

    def no_upload(*a, **kw):
        raise AssertionError("a guest machine must not upload")

    monkeypatch.setattr(client.HubClient, "manifest", no_upload)
    monkeypatch.setattr(client.HubClient, "send", no_upload)
    assert client.push(cfg)["guest"] is True


def test_join_against_a_hub_without_whoami_falls_back_to_member(tmp_path, monkeypatch):
    from session_recall.hub import client

    def old_hub(self):
        raise client._NotFound("hub error 404: not found")

    monkeypatch.setattr(client.HubClient, "whoami", old_hub)
    monkeypatch.setattr(client.HubClient, "manifest", lambda self: {})
    cfg = client.join("http://old.hub", "sr_x_" + "0" * 32, path=tmp_path / "hub.json")
    assert cfg.scope == "member"


def test_an_old_config_without_scope_is_a_member(tmp_path):
    from session_recall.hub.client import HubConfig

    path = tmp_path / "hub.json"
    path.write_text(json.dumps({"url": "http://h", "key": "k", "consented": 1}))
    assert HubConfig.load(path).scope == "member"


def test_sync_on_a_guest_machine_indexes_locally_instead_of_pushing(tmp_path, monkeypatch):
    from session_recall import cli
    from session_recall.hub import client

    client.HubConfig("http://h", "k", 1, "guest").save(tmp_path / "hub.json")
    monkeypatch.setattr(client, "CONFIG_PATH", tmp_path / "hub.json")
    monkeypatch.setattr(client, "push", lambda *a, **kw: pytest.fail("pushed"))
    ran = []
    real_main = cli.main
    monkeypatch.setattr(cli, "main", lambda argv: ran.append(argv) or 0)
    assert real_main(["sync"]) == 0
    assert ran == [["index"]]


def test_mcp_explore_with_a_guest_key_asks_the_hub_and_the_rest_stays_local(served, tmp_path, monkeypatch):
    from session_recall import server
    from session_recall.hub import client

    hub, _, _, post = served
    path = tmp_path / "hub.json"
    client.join(post.url, hub.keys.issue("ilya", scope="guest"), path=path)
    monkeypatch.setattr(client, "CONFIG_PATH", path)
    monkeypatch.setattr(server, "_recall", None)
    local = object()
    monkeypatch.setattr(server, "Recall", lambda *a, **kw: local)
    monkeypatch.setattr(server, "Store", lambda *a, **kw: None)
    monkeypatch.setattr(server, "make_embedder", lambda: None)
    monkeypatch.setattr(server, "make_reranker", lambda: None)

    assert server.build_recall() is local          # own history stays solo
    out = server.explore("как выкатывается Folio?")
    assert out["answer"] == "Мёрж в main сразу выкатывает Folio [#1]."
    assert out["sources"][0]["project"] == "team-folio" and "evidence" not in out


def test_the_cli_prints_a_guest_answer_without_a_trace(capsys):
    from session_recall.hub.cli import _print_exploration

    _print_exploration({"answer": "ok [#1]", "elapsed_s": 3,
                        "sources": [{"ref": "#1", "project": "whytap", "when_human": "вчера"}]})
    out = capsys.readouterr().out
    assert "ok [#1]" in out and "#1 whytap · вчера" in out and "(3 с)" in out


def test_a_guest_key_on_member_tools_is_one_clear_sentence(served):
    from session_recall.hub.client import HubConfig, HubError
    from session_recall.hub.remote import RemoteRecall

    hub, _, _, post = served
    remote = RemoteRecall(HubConfig(post.url, hub.keys.issue("ilya", scope="guest")))
    with pytest.raises(HubError, match="guest key: only the explore tool"):
        remote.recall_search("q")
