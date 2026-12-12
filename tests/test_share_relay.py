"""The relay is exercised over real HTTP: ThreadingHTTPServer on an ephemeral
port, the actual HttpRelayTransport as the client."""

import threading
import time
import urllib.error
from http.server import ThreadingHTTPServer

import pytest

from session_recall.share import identity as identity_mod
from session_recall.share import pairing, relay
from session_recall.share.envelope import ShareState, make_request, open_incoming
from session_recall.share.transport import HttpRelayTransport
from session_recall.share.trust import Peer, TrustStore


@pytest.fixture
def server(tmp_path):
    clockbox = {"t": time.time()}
    store = relay.RelayStore(tmp_path / "relay-data", clock=lambda: clockbox["t"])
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), relay.make_handler(store))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", clockbox
    httpd.shutdown()


@pytest.fixture
def users(tmp_path):
    maxim = identity_mod.create(tmp_path / "maxim", "maxim")
    egor = identity_mod.create(tmp_path / "egor", "egor")
    return maxim, egor


def test_slot_roundtrip_and_miss(server, users):
    url, _ = server
    t = HttpRelayTransport(url)
    t.put_slot("pair-a-abc", b"sealed-bundle")
    assert t.get_slot("pair-a-abc") == b"sealed-bundle"
    assert t.get_slot("pair-a-nope") is None


def test_invalid_slot_name_rejected(server):
    url, _ = server
    t = HttpRelayTransport(url)
    assert t.get_slot("..%2f..%2fetc") is None


def test_mail_requires_signature(server, users):
    url, _ = server
    maxim, egor = users
    anon = HttpRelayTransport(url)                       # no identity
    anon.post_mail(maxim.address, b"envelope-1")
    assert anon.fetch_mail(maxim.address) == []          # unsigned fetch: silence
    owner = HttpRelayTransport(url, identity=maxim)
    assert owner.fetch_mail(maxim.address) == [b"envelope-1"]
    assert owner.fetch_mail(maxim.address) == []         # consumed


def test_wrong_key_cannot_steal_mail(server, users, tmp_path):
    url, _ = server
    maxim, egor = users
    owner = HttpRelayTransport(url, identity=maxim)
    assert owner.fetch_mail(maxim.address) == []         # first fetch binds the key
    HttpRelayTransport(url).post_mail(maxim.address, b"secret-envelope")
    mallory = identity_mod.create(tmp_path / "m", "mallory")
    thief = HttpRelayTransport(url, identity=mallory)
    assert thief.fetch_mail(maxim.address) == []         # wrong key: silence
    assert owner.fetch_mail(maxim.address) == [b"secret-envelope"]  # still there


def test_stale_fetch_signature_rejected(server, users, monkeypatch):
    url, _ = server
    maxim, _ = users
    HttpRelayTransport(url).post_mail(maxim.address, b"envelope")
    real = time.time
    monkeypatch.setattr(relay.time, "time",
                        lambda: real() - relay.FETCH_SIG_WINDOW_S - 5)
    stale = HttpRelayTransport(url, identity=maxim)      # signs with skewed clock
    assert stale.fetch_mail(maxim.address) == []
    monkeypatch.undo()
    assert HttpRelayTransport(url, identity=maxim).fetch_mail(
        maxim.address) == [b"envelope"]


def test_oversized_blob_rejected(server):
    url, _ = server
    t = HttpRelayTransport(url)
    with pytest.raises(urllib.error.HTTPError):
        t.put_slot("pair-a-big", b"x" * (relay.MAX_BLOB + 1))


def test_mailbox_cap(server, users, monkeypatch):
    url, _ = server
    maxim, _ = users
    monkeypatch.setattr(relay, "MAX_MAILBOX", 3)
    anon = HttpRelayTransport(url)
    for i in range(5):
        anon.post_mail(maxim.address, f"e{i}".encode())
    got = HttpRelayTransport(url, identity=maxim).fetch_mail(maxim.address)
    # frozen test clock ⇒ identical name prefixes ⇒ order is not guaranteed;
    # the cap keeps the first three accepted, overflow dropped silently
    assert sorted(got) == [b"e0", b"e1", b"e2"]


def test_slot_ttl(server):
    url, clockbox = server
    t = HttpRelayTransport(url)
    t.put_slot("pair-a-old", b"sealed")
    clockbox["t"] += relay.SLOT_TTL_S + 5
    assert t.get_slot("pair-a-old") is None


def test_full_ceremony_and_request_over_http(server, users, tmp_path):
    """The whole v1 loop over a live relay: pair, trust, ask, gate. Both sides
    enroll from their pending-peer files exactly as the CLI does, and the mail
    travels over the pair's minted inbox — the identity address never appears
    on the wire."""
    url, _ = server
    maxim, egor = users
    tm = HttpRelayTransport(url, identity=maxim)
    te = HttpRelayTransport(url, identity=egor)
    mdir, edir = tmp_path / "maxim", tmp_path / "egor"

    code = pairing.start_invite(maxim, tm, mdir)
    joined = pairing.join(egor, te, edir, code)
    completed = pairing.complete_invite(maxim, tm, mdir)
    assert joined.sas == completed.sas

    def enroll(own_dir, petname):
        pend = pairing.pending_peer(own_dir)
        trust = TrustStore(own_dir / "trust.json")
        bb = pend["bundle"]
        trust.add(Peer(name=bb["name"], address=bb["address"],
                       sign_pk=bb["sign_pk"], box_pk=bb["box_pk"],
                       petname=petname,
                       local_address=pend.get("local_address", "")))
        return trust

    maxim_trust, egor_trust = enroll(mdir, "egor"), enroll(edir, "maxim")

    peer_maxim = egor_trust.peers()[0]     # egor's record of maxim
    te.post_mail(peer_maxim.address,
                 make_request(egor, peer_maxim, "how did you fix CI?"))
    pair_inbox = maxim_trust.peers()[0].local_address
    assert pair_inbox == peer_maxim.address != maxim.address  # the pair's island
    inbox = tm.fetch_mail(pair_inbox)
    assert len(inbox) == 1
    got = open_incoming(maxim, maxim_trust, ShareState(mdir / "state.json"), inbox[0])
    assert got is not None and got.body["question"] == "how did you fix CI?"


def test_concurrent_consume_mail_never_loses_or_duplicates_messages(tmp_path):
    """Two consumers draining the same RelayStore mailbox concurrently must not
    crash with FileNotFoundError, duplicate blobs, or lose messages unlinked
    before a crash."""
    store = relay.RelayStore(tmp_path / "relay-data")
    addr = "pair-inbox-01"

    for round_idx in range(10):
        expected = [f"r{round_idx}-msg-{i}".encode() for i in range(25)]
        for blob in expected:
            store.post_mail(addr, blob)

        barrier = threading.Barrier(2)
        results: list[list[bytes]] = [[], []]
        errors: list[Exception] = []

        def _worker(slot: int):
            try:
                barrier.wait(timeout=5)
                results[slot] = store.consume_mail(addr)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(0,))
        t2 = threading.Thread(target=_worker, args=(1,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert errors == [], f"concurrent consume failed: {errors!r}"
        delivered = results[0] + results[1] + store.consume_mail(addr)
        assert len(delivered) == len(expected), (
            f"round {round_idx}: expected {len(expected)}, got {len(delivered)}")
        assert sorted(delivered) == sorted(expected)


def test_two_http_consumers_on_same_mailbox_lose_zero_messages(server, users):
    """End-to-end over ThreadingHTTPServer: two clients of the same identity
    (e.g. two `share serve` instances) polling one inbox simultaneously."""
    url, _ = server
    maxim, _ = users
    sender = HttpRelayTransport(url)
    c1 = HttpRelayTransport(url, identity=maxim)
    c2 = HttpRelayTransport(url, identity=maxim)
    # Bind address -> key first
    assert c1.fetch_mail(maxim.address) == []

    expected = [f"envelope-{i}".encode() for i in range(30)]
    for blob in expected:
        sender.post_mail(maxim.address, blob)

    barrier = threading.Barrier(2)
    got: list[list[bytes]] = [[], []]
    errors: list[Exception] = []

    def _fetch(idx: int, client: HttpRelayTransport):
        try:
            barrier.wait(timeout=5)
            got[idx] = client.fetch_mail(maxim.address)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_fetch, args=(0, c1))
    t2 = threading.Thread(target=_fetch, args=(1, c2))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert errors == [], f"HTTP consumer failed: {errors!r}"
    delivered = got[0] + got[1] + c1.fetch_mail(maxim.address)
    assert len(delivered) == len(expected)
    assert sorted(delivered) == sorted(expected)
