"""The contacts layer: petnames the owner chose, scope per contact, one inbox
per pairing, and the pause switch.

Why each exists — petname: the name in a bundle is the peer's own claim, so a
second contact could introduce themselves as the first; the owner's petname is
what every preview and prompt refers to. Per-contact scope: what one colleague
should know is not what another should. Per-pair inboxes: the relay sees
unrelated islands instead of a social graph, and revoking closes the channel
itself. Pause: a brake the owner can pull without unpairing anyone."""

from dataclasses import dataclass
import json
import os
import subprocess
import sys
import threading

import pytest

from session_recall.share import approval
from session_recall.share import identity as identity_mod
from session_recall.share import pairing
from session_recall.share.envelope import ShareState, make_request, open_incoming
from session_recall.share.transport import InMemoryTransport
from session_recall.share.trust import Peer, TrustStore
from session_recall.share.worker import load_candidate, poll_once


@dataclass
class FakeAnchor:
    session_id: str = "sess-1234567890"
    uuid: str = "u1"
    role: str = "assistant"
    snippet: str = "how we fixed it"
    score: float = 0.9
    project: str = "alpha"
    when: int = 1785000000
    source: str = "claude"


def _enroll(trust: TrustStore, ident, petname: str, local_address: str = "") -> Peer:
    b = ident.public_bundle()
    peer = Peer(name=b["name"], address=b["address"], sign_pk=b["sign_pk"],
                box_pk=b["box_pk"], petname=petname, local_address=local_address)
    trust.add(peer)
    return peer


@pytest.fixture
def world(tmp_path):
    maxim = identity_mod.create(tmp_path / "maxim", "maxim")
    egor = identity_mod.create(tmp_path / "egor", "egor")
    lena = identity_mod.create(tmp_path / "lena", "lena")
    trust = TrustStore(tmp_path / "maxim" / "trust.json")
    return {"maxim": maxim, "egor": egor, "lena": lena, "trust": trust,
            "state": ShareState(tmp_path / "maxim" / "state.json"),
            "transport": InMemoryTransport(), "mdir": tmp_path / "maxim"}


# -- petnames -----------------------------------------------------------------
def test_petname_is_what_everything_refers_to(world):
    """The peer introduces themselves as 'maxim' — the OWNER's name for them is
    what the candidate (and so every preview) carries."""
    impostor = identity_mod.create(world["mdir"].parent / "i", "maxim")
    _enroll(world["trust"], impostor, "egor-work")
    world["trust"].allow_project("alpha")
    world["transport"].post_mail(world["maxim"].address, make_request(
        impostor, world["maxim"].public_bundle(), "q?"))
    cand = poll_once(world["maxim"], world["trust"], world["state"],
                     world["transport"], lambda q, k: [FakeAnchor()],
                     world["mdir"])[0]
    assert cand.peer_name == "egor-work"    # not the claimed "maxim"
    assert world["trust"].get("egor-work").name == "maxim"


def test_duplicate_petname_rejected(world):
    _enroll(world["trust"], world["egor"], "egor")
    with pytest.raises(ValueError, match="unique"):
        _enroll(world["trust"], world["lena"], "egor")


def test_get_prefers_petname_over_claimed_name(world):
    """lena's petname is egor's claimed name — lookups must never cross."""
    egor = _enroll(world["trust"], world["egor"], "lena")
    lena = _enroll(world["trust"], world["lena"], "kate")
    assert world["trust"].get("lena").address == egor.address
    assert world["trust"].get("kate").address == lena.address


# -- per-contact scope --------------------------------------------------------
def test_scope_is_per_contact(world):
    """egor may see alpha, lena may see beta; neither sees the other's."""
    egor = _enroll(world["trust"], world["egor"], "egor")
    lena = _enroll(world["trust"], world["lena"], "lena")
    world["trust"].allow_project("alpha", egor)
    world["trust"].allow_project("beta", lena)
    anchors = [FakeAnchor(project="alpha"), FakeAnchor(project="beta")]

    for ident, expect in ((world["egor"], "alpha"), (world["lena"], "beta")):
        world["transport"].post_mail(world["maxim"].address, make_request(
            ident, world["maxim"].public_bundle(), "q?"))
        cand = poll_once(world["maxim"], world["trust"], world["state"],
                         world["transport"], lambda q, k: anchors,
                         world["mdir"])[0]
        assert [c["project"] for c in cand.chunks] == [expect]


def test_all_bucket_reaches_every_contact(world):
    egor = _enroll(world["trust"], world["egor"], "egor")
    world["trust"].allow_project("common")          # peer=None → the all bucket
    assert world["trust"].projects_for(egor) == ["common"]


def test_no_grants_means_nothing(world):
    egor = _enroll(world["trust"], world["egor"], "egor")
    assert world["trust"].projects_for(egor) == []
    assert world["trust"].projects_for(None) == []


# -- pause --------------------------------------------------------------------
def test_pause_leaves_mail_at_the_relay(world):
    """Paused must mean not-even-fetched: consuming mail is destructive, so the
    question has to survive the pause and be answered after resume."""
    _enroll(world["trust"], world["egor"], "egor")
    world["trust"].allow_project("alpha")
    world["transport"].post_mail(world["maxim"].address, make_request(
        world["egor"], world["maxim"].public_bundle(), "q?"))

    world["trust"].set_paused(True)
    assert poll_once(world["maxim"], world["trust"], world["state"],
                     world["transport"], lambda q, k: [FakeAnchor()],
                     world["mdir"]) == []
    assert world["transport"].mail                  # still parked, not consumed

    world["trust"].set_paused(False)
    cands = poll_once(world["maxim"], world["trust"], world["state"],
                      world["transport"], lambda q, k: [FakeAnchor()],
                      world["mdir"])
    assert len(cands) == 1


def test_pause_survives_reload(world):
    world["trust"].set_paused(True)
    assert TrustStore(world["trust"].path).paused is True


# -- per-pair inboxes ---------------------------------------------------------
def _pair(tmp_path):
    """Full ceremony; both sides enroll with petnames. Returns everything the
    round-trip tests need."""
    a = identity_mod.create(tmp_path / "a", "maxim")
    b = identity_mod.create(tmp_path / "b", "egor")
    t = InMemoryTransport()
    code = pairing.start_invite(a, t, tmp_path / "a")
    pairing.join(b, t, tmp_path / "b", code)
    pairing.complete_invite(a, t, tmp_path / "a")

    def enroll(trust_path, own_dir, petname):
        cand = pairing.pending_peer(own_dir)
        trust = TrustStore(trust_path)
        bb = cand["bundle"]
        trust.add(Peer(name=bb["name"], address=bb["address"],
                       sign_pk=bb["sign_pk"], box_pk=bb["box_pk"],
                       petname=petname,
                       local_address=cand.get("local_address", "")))
        return trust

    at = enroll(tmp_path / "a" / "trust.json", tmp_path / "a", "egor")
    bt = enroll(tmp_path / "b" / "trust.json", tmp_path / "b", "maxim")
    return a, b, at, bt, t


def test_pairing_mints_fresh_addresses_per_pair(tmp_path):
    a, b, at, bt, _ = _pair(tmp_path)
    a_for_b = at.peers()[0].local_address    # where a listens for b
    b_for_a = bt.peers()[0].local_address    # where b listens for a
    minted = {a_for_b, b_for_a}
    assert all(minted)
    # neither side's identity address is on the wire for this pair
    assert not minted & {a.address, b.address}
    # and the addresses cross-reference: what a listens on is where b sends
    assert bt.peers()[0].address == a_for_b
    assert at.peers()[0].address == b_for_a


def test_roundtrip_over_pair_addresses(tmp_path):
    a, b, at, bt, t = _pair(tmp_path)
    peer_a = bt.peers()[0]                   # b's record of a
    t.post_mail(peer_a.address, make_request(b, peer_a, "q?"))
    # mail sits in the pair inbox, not the identity inbox
    assert peer_a.address in t.mail and a.address not in t.mail
    state = ShareState(tmp_path / "a" / "state.json")
    cands = poll_once(a, at, state, t, lambda q, k: [], tmp_path / "a")
    assert len(cands) == 1 and cands[0].peer_name == "egor"


def test_envelope_to_identity_inbox_rejected_when_pair_inbox_exists(tmp_path):
    """A valid-crypto envelope aimed at the identity address must die once the
    pair has its own inbox — cross-inbox delivery is a misroute by definition."""
    a, b, at, bt, t = _pair(tmp_path)
    peer_a = bt.peers()[0]
    forged = Peer(**{**peer_a.__dict__, "address": a.address})
    raw = make_request(b, forged, "q?")
    state = ShareState(tmp_path / "a" / "state.json")
    assert open_incoming(a, at, state, raw) is None


def test_revoke_stops_listening_on_their_inbox(tmp_path):
    a, _, at, _, _ = _pair(tmp_path)
    inbox = at.peers()[0].local_address
    assert inbox in at.inbox_addresses(a)
    at.revoke("egor")
    assert inbox not in at.inbox_addresses(a)


def test_legacy_peer_without_pair_inbox_still_works(world):
    """Pre-contacts stores have no local_address — the identity inbox stays a
    working fallback so an upgrade breaks no existing pairing."""
    _enroll(world["trust"], world["egor"], "egor")   # local_address=""
    assert world["trust"].inbox_addresses(world["maxim"]) == [world["maxim"].address]
    world["transport"].post_mail(world["maxim"].address, make_request(
        world["egor"], world["maxim"].public_bundle(), "q?"))
    cands = poll_once(world["maxim"], world["trust"], world["state"],
                      world["transport"], lambda q, k: [], world["mdir"])
    assert len(cands) == 1


# -- live reload, fail-closed, concurrent writes ------------------------------
def test_live_revoke_from_another_process_blocks_running_loop(tmp_path):
    """A running serve/notify loop holding one TrustStore must reject the very
    next request (and drop already-approved dispatches) after another process
    revokes the peer."""
    a, b, at, bt, t = _pair(tmp_path)
    at.allow_project("alpha", at.peers()[0])
    state = ShareState(tmp_path / "a" / "state.json")
    peer_a = bt.peers()[0]

    # First request goes through on the running TrustStore `at`
    t.post_mail(peer_a.address, make_request(b, peer_a, "first?"))
    cands = poll_once(a, at, state, t, lambda q, k: [FakeAnchor()], tmp_path / "a")
    assert len(cands) == 1
    approval.approve(tmp_path / "a", cands[0].id, cands[0].version)

    # Separate "process" (separate TrustStore writing trust.json) revokes egor
    TrustStore(at.path).revoke("egor")

    # Already-approved candidate must NOT be dispatched to the revoked peer
    sent = approval.dispatch(a, at, tmp_path / "a", t)
    assert sent == []
    assert load_candidate(tmp_path / "a", cands[0].id).status == "dropped-revoked"

    # Next request from egor is ignored: pair inbox is no longer polled, and
    # even a direct envelope check fails closed
    raw2 = make_request(b, peer_a, "second?")
    t.post_mail(peer_a.address, raw2)
    assert poll_once(a, at, state, t, lambda q, k: [FakeAnchor()], tmp_path / "a") == []
    assert open_incoming(a, at, state, raw2) is None


def test_live_pause_and_resume_from_another_process(world):
    """Pause/resume written by another TrustStore takes effect on the very next
    poll_once without restarting the daemon, and leaves mail parked while paused."""
    _enroll(world["trust"], world["egor"], "egor")
    world["trust"].allow_project("alpha")

    # Request 1 handled normally
    world["transport"].post_mail(world["maxim"].address, make_request(
        world["egor"], world["maxim"].public_bundle(), "q1?"))
    c1 = poll_once(world["maxim"], world["trust"], world["state"],
                   world["transport"], lambda q, k: [FakeAnchor()], world["mdir"])
    assert len(c1) == 1

    # Another process pauses sharing
    TrustStore(world["trust"].path).set_paused(True)
    world["transport"].post_mail(world["maxim"].address, make_request(
        world["egor"], world["maxim"].public_bundle(), "q2?"))
    assert poll_once(world["maxim"], world["trust"], world["state"],
                     world["transport"], lambda q, k: [FakeAnchor()],
                     world["mdir"]) == []
    assert world["transport"].mail  # parked, not consumed

    # Another process resumes sharing → parked mail is now processed
    TrustStore(world["trust"].path).set_paused(False)
    c2 = poll_once(world["maxim"], world["trust"], world["state"],
                   world["transport"], lambda q, k: [FakeAnchor()], world["mdir"])
    assert len(c2) == 1 and c2[0].question == "q2?"


def test_deleted_trust_file_fails_closed(world):
    egor = _enroll(world["trust"], world["egor"], "egor")
    world["trust"].allow_project("alpha", egor)
    world["transport"].post_mail(world["maxim"].address, make_request(
        world["egor"], world["maxim"].public_bundle(), "q1?"))
    c1 = poll_once(world["maxim"], world["trust"], world["state"],
                   world["transport"], lambda q, k: [FakeAnchor()], world["mdir"])
    assert len(c1) == 1
    approval.approve(world["mdir"], c1[0].id, c1[0].version)

    # Trust file disappears while process is running
    world["trust"].path.unlink()

    assert world["trust"].peers() == []
    assert world["trust"].get_by_address(egor.address) is None
    assert world["trust"].projects_for(egor) == []
    assert approval.dispatch(world["maxim"], world["trust"], world["mdir"],
                             world["transport"]) == []
    raw = make_request(world["egor"], world["maxim"].public_bundle(), "q2?")
    assert open_incoming(world["maxim"], world["trust"], world["state"], raw) is None


@pytest.mark.parametrize("payload", [
    b"",
    b'{"peers": [{"name": "egor"',
    b"\xff\xfe\xfd",
    b"[]",
    b'{"peers": "oops"}',
    b'{"peers": [{"name": "egor"}]}',
    b'{"peers": [], "allowed_projects": "all"}',
    b'{"peers": [], "paused": "false"}',
])
def test_corrupt_or_half_written_trust_file_fails_closed_without_crash(world, payload):
    egor = _enroll(world["trust"], world["egor"], "egor")
    world["trust"].allow_project("alpha", egor)
    good_bytes = world["trust"].path.read_bytes()

    world["trust"].path.write_bytes(payload)

    # Must not crash, must not fall back to stale peers, must pause polling
    assert world["trust"].paused is True
    assert world["trust"].peers() == []
    assert world["trust"].get_by_address(egor.address) is None
    assert world["trust"].projects_for(egor) == []
    raw = make_request(world["egor"], world["maxim"].public_bundle(), "q?")
    world["transport"].post_mail(world["maxim"].address, raw)
    assert poll_once(world["maxim"], world["trust"], world["state"],
                     world["transport"], lambda q, k: [FakeAnchor()],
                     world["mdir"]) == []
    assert world["transport"].mail  # paused on corruption → mail not lost
    assert open_incoming(world["maxim"], world["trust"], world["state"], raw) is None

    # Recovers cleanly once a valid trust file is back
    world["trust"].path.write_bytes(good_bytes)
    assert world["trust"].paused is False
    assert world["trust"].get_by_address(egor.address) is not None


def test_concurrent_writers_in_two_processes_never_corrupt_or_lose_updates(tmp_path):
    """Two OS processes mutating trust.json at once must neither collide on a
    shared .tmp file nor clobber each other's updates, while a concurrent reader
    never crashes."""
    trust_path = tmp_path / "trust.json"
    t = TrustStore(trust_path)
    t.add(Peer(name="egor", address="addr-egor", sign_pk="sp1", box_pk="bp1", petname="egor"))
    t.add(Peer(name="lena", address="addr-lena", sign_pk="sp2", box_pk="bp2", petname="lena"))

    worker_code = (
        "import sys; from pathlib import Path; "
        "from session_recall.share.trust import TrustStore; "
        "p = Path(sys.argv[1]); pet = sys.argv[2]; prefix = sys.argv[3]; "
        "ts = TrustStore(p); peer = ts.get(pet); "
        "\nfor i in range(25):\n"
        "    ts.allow_project(f'{prefix}-{i}', peer)\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(trust_path), "egor", "eproj"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(trust_path), "lena", "lproj"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    # Concurrent reader hammering trust.json while both processes write
    read_errors: list[Exception] = []
    stop = threading.Event()
    reader = TrustStore(trust_path)

    def _read_loop():
        while not stop.is_set():
            try:
                peers = reader.peers()
                assert len(peers) == 2
            except Exception as exc:
                read_errors.append(exc)
                break

    rt = threading.Thread(target=_read_loop)
    rt.start()
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    stop.set()
    rt.join(timeout=5)

    assert p1.returncode == 0, err1 or out1
    assert p2.returncode == 0, err2 or out2
    assert read_errors == []

    final = TrustStore(trust_path)
    assert set(final.projects_for(final.get("egor"))) == {f"eproj-{i}" for i in range(25)}
    assert set(final.projects_for(final.get("lena"))) == {f"lproj-{i}" for i in range(25)}


def test_corrupt_trust_file_is_not_clobbered_by_write(world):
    _enroll(world["trust"], world["egor"], "egor")
    broken = b'{"peers": [{"name": "egor"'
    world["trust"].path.write_bytes(broken)
    with pytest.raises((ValueError, TypeError)):
        world["trust"].set_paused(True)
    assert world["trust"].path.read_bytes() == broken


def test_unknown_peer_fields_from_newer_version_are_ignored(world):
    """A trust.json written by a newer version with extra peer fields must not
    wedge the daemon into permanent pause."""
    egor = _enroll(world["trust"], world["egor"], "egor")
    raw = json.loads(world["trust"].path.read_text())
    raw["peers"][0]["future_field"] = {"added_in": "v2"}
    world["trust"].path.write_text(json.dumps(raw))

    assert world["trust"].paused is False
    loaded = world["trust"].get_by_address(egor.address)
    assert loaded is not None and loaded.petname == "egor"


def test_corrupt_trust_file_warns_once_on_stderr_until_recovered(world, capsys):
    egor = _enroll(world["trust"], world["egor"], "egor")
    good = world["trust"].path.read_bytes()
    world["trust"].path.write_bytes(b'{"peers": [broken')

    # Multiple reads while corrupt emit exactly one stderr warning (no spam)
    assert world["trust"].paused is True
    assert world["trust"].peers() == []
    assert world["trust"].get_by_address(egor.address) is None
    err1 = capsys.readouterr().err
    lines1 = [line for line in err1.splitlines() if line.strip()]
    assert len(lines1) == 1
    assert "trust.json" in lines1[0]

    # Still corrupt: quiet on subsequent ticks
    assert world["trust"].paused is True
    assert world["trust"].peers() == []
    assert capsys.readouterr().err == ""

    # Recovering resets the latch so a future corruption warns once again
    world["trust"].path.write_bytes(good)
    assert world["trust"].paused is False
    world["trust"].path.write_bytes(b"[]")
    assert world["trust"].paused is True
    err2 = capsys.readouterr().err
    assert len([line for line in err2.splitlines() if line.strip()]) == 1


def test_trust_module_works_without_fcntl_using_msvcrt(tmp_path):
    """On Windows there is no `fcntl`: importing share.trust and running
    mutations must work via `msvcrt.locking`, waiting on contention instead of
    failing immediately, and locking byte 0 of a non-empty lock file."""
    trust_path = tmp_path / "trust.json"
    script = """
import os, sys, types
from pathlib import Path

events = []
busy = {"remaining": 1}
fake_msvcrt = types.ModuleType("msvcrt")
fake_msvcrt.LK_LOCK = 1
fake_msvcrt.LK_NBLCK = 2
fake_msvcrt.LK_UNLCK = 0

def fake_locking(fd, mode, nbytes):
    pos = os.lseek(fd, 0, os.SEEK_CUR)
    size = os.fstat(fd).st_size
    assert pos == 0, f"expected seek(0) before locking, got {pos}"
    assert nbytes >= 1 and size >= nbytes, f"lock file must be non-empty (size={size}, nbytes={nbytes})"
    if mode in (fake_msvcrt.LK_NBLCK, fake_msvcrt.LK_LOCK):
        if busy["remaining"] > 0:
            busy["remaining"] -= 1
            raise OSError("simulated Windows lock contention")
        events.append(("lock", mode, nbytes))
    elif mode == fake_msvcrt.LK_UNLCK:
        events.append(("unlock", mode, nbytes))
    else:
        raise AssertionError(f"unexpected lock mode: {mode}")

fake_msvcrt.locking = fake_locking
sys.modules["fcntl"] = None
sys.modules["msvcrt"] = fake_msvcrt

from session_recall.share.trust import Peer, TrustStore

ts = TrustStore(Path(sys.argv[1]))
peer = Peer(name="egor", address="addr-1", sign_pk="sp", box_pk="bp", petname="egor")
ts.add(peer)
ts.allow_project("alpha", peer)
ts.set_paused(True)
assert ts.paused is True
ts.revoke("egor")
assert ts.peers() == []
assert ts.peers(include_revoked=True)[0].revoked is True
assert busy["remaining"] == 0, "contention retry was not exercised"
assert len([e for e in events if e[0] == "lock"]) == 4
assert len([e for e in events if e[0] == "unlock"]) == 4
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    proc = subprocess.run(
        [sys.executable, "-c", script, str(trust_path)],
        env=env, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr or proc.stdout

    final = TrustStore(trust_path)
    assert final.paused is True
    assert final.peers() == []
    revoked = final.peers(include_revoked=True)
    assert len(revoked) == 1 and revoked[0].revoked is True
    assert revoked[0].projects == ["alpha"]
