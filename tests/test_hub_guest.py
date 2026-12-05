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


def test_guest_rule_keeps_career_and_other_employers_out():
    """Measured on prod 2026-12-05: "what did Maxim work on this week?" told a
    teammate about his job search and his tasks for another employer."""
    rule = hub_ask.guest_rule({"SESSION_RECALL_GUEST_SUBJECT": "Максим"})
    for banned in ("job search", "CVs", "LinkedIn", "salary", "billed hours",
                   "any other employer or client", "ticket numbers"):
        assert banned in rule
    assert "answer the team part and leave" in rule
    assert "The team's projects" not in rule


def test_guest_rule_names_the_team_projects_when_the_hub_sets_them():
    rule = hub_ask.guest_rule({"SESSION_RECALL_GUEST_PROJECTS": "Folio (team-folio), Whytap (exodia)"})
    assert "The team's projects are: Folio (team-folio), Whytap (exodia)." in rule
    assert "{" not in rule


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
