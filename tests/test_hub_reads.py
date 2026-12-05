"""Reads on a busy hub: one Recall per request was the slow part.

ThreadingHTTPServer runs each request on a new thread, so a per-thread Recall
was rebuilt on every call — new sqlite connection, cold caches, new Voyage
clients. These tests pin the pool that replaced it, the keep-alive hygiene
of refused requests, the indexes `expand` leans on and the name limit that
refused long macOS project directories. Asserted over real HTTP.
"""

import base64
import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from session_recall.hub import storage
from session_recall.hub.app import Hub, make_handler
from session_recall.models import Anchor
from session_recall.store import Store


class Recall:
    """Search that takes a moment and notices being used by two requests."""

    def __init__(self, log):
        self.log = log
        self.busy = False
        self.fail_next = False

    def recall_search(self, query, **kw):
        if self.busy:
            self.log["overlap"] = True
        self.busy = True
        try:
            time.sleep(0.05)
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("connection went bad")
            return [Anchor("s1", "u1", "assistant", "hit", 0.9, "proj",
                           1785000000, "claude")]
        finally:
            self.busy = False


@pytest.fixture
def served(tmp_path):
    log = {"built": [], "overlap": False}

    def build():
        found = Recall(log)
        log["built"].append(found)
        return found

    hub = Hub(tmp_path / "hub", recall_factory=build)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def call(path, body, key, conn=None):
        own = conn is None
        conn = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        raw = json.dumps(body).encode()
        conn.request("POST", path, body=raw, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        response = conn.getresponse()
        payload = json.loads(response.read())
        if own:
            conn.close()
        return response.status, payload

    call.port = port
    yield hub, log, call
    httpd.shutdown()
    httpd.server_close()


# -- the pool ------------------------------------------------------------------

def test_sequential_searches_reuse_one_recall(served):
    hub, log, call = served
    key = hub.keys.issue("laptop1")
    for _ in range(5):
        assert call("/v1/search", {"query": "deploy"}, key)[0] == 200
    assert len(log["built"]) == 1


def test_parallel_searches_never_share_a_recall(served):
    """A sqlite connection must not serve two threads at once; the pool grows
    to the concurrency instead and then stays that size."""
    hub, log, call = served
    key = hub.keys.issue("laptop1")
    codes = []

    def one():
        codes.append(call("/v1/search", {"query": "deploy"}, key)[0])

    for _ in range(2):
        threads = [threading.Thread(target=one) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert codes == [200] * 8
    assert log["overlap"] is False
    assert 1 <= len(log["built"]) <= 4


def test_a_recall_that_failed_is_not_handed_to_the_next_request(served):
    hub, log, call = served
    key = hub.keys.issue("laptop1")
    assert call("/v1/search", {"query": "a"}, key)[0] == 200
    log["built"][0].fail_next = True
    assert call("/v1/search", {"query": "b"}, key)[0] == 500
    assert call("/v1/search", {"query": "c"}, key)[0] == 200
    assert len(log["built"]) == 2


def test_an_upload_opens_no_index(served):
    hub, log, call = served
    key = hub.keys.issue("laptop1")
    body = {"path": "claude/-Users-maxim-proj/s.jsonl", "offset": 0,
            "data": base64.b64encode(b"{}\n").decode()}
    assert call("/v1/ingest", body, key)[0] == 200
    assert call("/v1/ingest/manifest", {}, key)[0] == 200
    assert log["built"] == []


# -- keep-alive after a refusal --------------------------------------------------

@pytest.mark.parametrize("path, scope, key", [
    ("/v1/search", "guest", None),       # 403: guest on a member route
    ("/v1/search", None, "sr_x_" + "0" * 32),  # 401: unknown key
    ("/v1/nowhere", "member", None),     # 404
])
def test_a_refused_request_leaves_the_connection_clean(served, path, scope, key):
    """The refused body used to stay in the socket and the next request on
    the connection was parsed from the middle of it: "Bad request syntax"."""
    hub, _, call = served
    if key is None:
        key = hub.keys.issue("ilya", scope=scope)
    member = hub.keys.issue("laptop1")
    conn = http.client.HTTPConnection("127.0.0.1", call.port, timeout=10)
    try:
        code, _ = call(path, {"query": "x" * 5000}, key, conn=conn)
        assert code in (401, 403, 404)
        assert call("/v1/search", {"query": "deploy"}, member, conn=conn)[0] == 200
    finally:
        conn.close()


# -- the index expand leans on ----------------------------------------------------

def test_expand_finds_its_file_through_an_index(tmp_path):
    store = Store(tmp_path / "t.db")
    plan = lambda sql: " ".join(str(r[-1]) for r in store.db.execute(
        "EXPLAIN QUERY PLAN " + sql, ("x",)).fetchall())
    assert "idx_chunks_uuid" in plan(
        "SELECT DISTINCT file_path FROM chunks WHERE uuid = ?")
    assert "idx_chunks_session" in plan(
        "SELECT DISTINCT file_path FROM chunks WHERE session_id = ?")


def test_a_shared_read_only_store_works_from_another_thread(tmp_path):
    Store(tmp_path / "t.db").close()
    store = Store(tmp_path / "t.db", read_only=True, shared=True)
    seen = []
    worker = threading.Thread(target=lambda: seen.append(
        store.db.execute("SELECT count(*) FROM chunks").fetchone()[0]))
    worker.start()
    worker.join()
    assert seen == [0]


# -- long names -------------------------------------------------------------------

def test_a_long_macos_scratch_directory_is_accepted(tmp_path):
    name = "-private-var-folders-" + "x" * 148   # 169 characters, seen live
    assert len(name) == 169
    path = storage.resolve(tmp_path, "laptop1", f"claude/{name}/s.jsonl")
    assert path.name == "s.jsonl"


def test_a_name_past_the_filesystem_limit_is_still_refused(tmp_path):
    with pytest.raises(storage.UnsafePath):
        storage.resolve(tmp_path, "laptop1", f"claude/{'x' * 256}/s.jsonl")
