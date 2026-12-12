import re
from dataclasses import dataclass

import pytest

from session_recall.share import approval
from session_recall.share import identity as identity_mod
from session_recall.share.envelope import ShareState, make_request, open_incoming
from session_recall.share.notify import NotifyLoop
from session_recall.share.telegram import MARKDOWN, TgConfig
from session_recall.share.transport import InMemoryTransport
from session_recall.share.trust import Peer, TrustStore
from session_recall.share.worker import _write_candidate, load_candidate, poll_once

OWNER_CHAT = 111


@dataclass
class FakeAnchor:
    session_id: str = "sess-1234567890"
    uuid: str = "u1"
    role: str = "assistant"
    snippet: str = "we pinned mcp below 2 and CI went green"
    score: float = 0.9
    project: str = "session-recall"
    when: int = 1785000000
    source: str = "claude"


class FakeApi:
    def __init__(self):
        self.outbox: list[tuple[int, str]] = []
        self.updates: list[dict] = []
        self._mid = 0

    def send_message(self, chat_id, text, reply_to=None):
        self._mid += 1
        self.outbox.append((chat_id, text))
        return self._mid

    def get_updates(self, offset, timeout=25):
        pending = [u for u in self.updates if u["update_id"] >= offset]
        return pending

    # test helpers
    def owner_says(self, text, quoted_text, update_id, chat=OWNER_CHAT):
        self.updates.append({
            "update_id": update_id,
            "message": {"message_id": 1000 + update_id, "chat": {"id": chat},
                        "text": text,
                        "reply_to_message": {"text": quoted_text}}})


@pytest.fixture
def world(tmp_path):
    maxim = identity_mod.create(tmp_path / "maxim", "maxim")
    egor = identity_mod.create(tmp_path / "egor", "egor")
    trust = TrustStore(tmp_path / "maxim" / "trust.json")
    b = egor.public_bundle()
    trust.add(Peer(name=b["name"], address=b["address"],
                   sign_pk=b["sign_pk"], box_pk=b["box_pk"]))
    trust.allow_project("session-recall")
    egor_trust = TrustStore(tmp_path / "egor" / "trust.json")
    mb = maxim.public_bundle()
    egor_trust.add(Peer(name=mb["name"], address=mb["address"],
                        sign_pk=mb["sign_pk"], box_pk=mb["box_pk"]))
    return {
        "maxim": maxim, "egor": egor, "trust": trust, "egor_trust": egor_trust,
        "state": ShareState(tmp_path / "maxim" / "state.json"),
        "transport": InMemoryTransport(), "sdir": tmp_path / "maxim",
        "edir": tmp_path / "egor",
    }


def _incoming_candidate(w, question="how did you fix CI?"):
    w["transport"].post_mail(
        w["maxim"].address,
        make_request(w["egor"], w["maxim"].public_bundle(), question))
    return poll_once(w["maxim"], w["trust"], w["state"], w["transport"],
                     lambda q, k: [FakeAnchor()], w["sdir"])[0]


# -- approval core -----------------------------------------------------------
def test_approve_needs_exact_version(world):
    c = _incoming_candidate(world)
    assert approval.approve(world["sdir"], c.id, "00000000") is None
    assert load_candidate(world["sdir"], c.id).status == "pending"
    assert approval.approve(world["sdir"], c.id, c.version).status == "approved"


def test_approve_only_from_pending(world):
    c = _incoming_candidate(world)
    approval.approve(world["sdir"], c.id, c.version)
    assert approval.approve(world["sdir"], c.id, c.version) is None  # already approved


def test_preview_redacts_flagged_answers(world):
    c = _incoming_candidate(world)
    c.findings = [{"kind": "aws-access-key", "excerpt": "AKIAIOSF…"}]
    text = approval.preview(c)
    assert "withheld" in text and c.text not in text
    assert "SECRET FLAGS" in text
    clean = approval.preview(_incoming_candidate(world, question="q2"))
    assert "withheld" not in clean


def test_expire_stale(world):
    c = _incoming_candidate(world)
    later = c.created_at + approval.PENDING_TTL_S + 1
    expired = approval.expire_stale(world["sdir"], now=later)
    assert [e.id for e in expired] == [c.id]
    assert approval.approve(world["sdir"], c.id, c.version) is None


def test_dispatch_sends_only_decided(world):
    c1 = _incoming_candidate(world, "q1")
    _c2 = _incoming_candidate(world, "q2")            # stays pending
    approval.approve(world["sdir"], c1.id, c1.version)
    sent = approval.dispatch(world["maxim"], world["trust"], world["sdir"],
                             world["transport"])
    assert [s.id for s in sent] == [c1.id]
    assert load_candidate(world["sdir"], c1.id).status == "sent"

    # egor receives a verifiable response bound to his original request
    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 1
    got = open_incoming(world["egor"], world["egor_trust"],
                        ShareState(world["edir"] / "state.json"), inbox[0])
    assert got.kind == "resp"
    assert got.in_reply_to == c1.reply_nonce
    assert "mcp below 2" in got.body["text"]


def test_dispatch_drops_revoked_peer(world):
    c = _incoming_candidate(world)
    approval.approve(world["sdir"], c.id, c.version)
    world["trust"].revoke("egor")
    sent = approval.dispatch(world["maxim"], world["trust"], world["sdir"],
                             world["transport"])
    assert sent == []
    assert load_candidate(world["sdir"], c.id).status == "dropped-revoked"
    assert world["transport"].fetch_mail(world["egor"].address) == []


def test_declined_send_is_labelled(world):
    c = _incoming_candidate(world)
    approval.reject(world["sdir"], c.id, "not sharing that")
    approval.dispatch(world["maxim"], world["trust"], world["sdir"],
                      world["transport"])
    assert load_candidate(world["sdir"], c.id).status == "declined-sent"
    inbox = world["transport"].fetch_mail(world["egor"].address)
    got = open_incoming(world["egor"], world["egor_trust"],
                        ShareState(world["edir"] / "state.json"), inbox[0])
    assert got.body["text"].startswith("(declined)")


# -- notify loop -------------------------------------------------------------
def _loop(w, api):
    return NotifyLoop(api, w["maxim"], w["trust"], w["state"], w["transport"],
                      lambda q, k: [FakeAnchor()], w["sdir"],
                      TgConfig(token="t", chat_id=OWNER_CHAT))


def test_loop_preview_ok_send(world):
    api = FakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    assert len(api.outbox) == 1
    preview_text = api.outbox[0][1]
    cand_id, version = preview_text[1:9], preview_text[11:19]

    api.owner_says(f"/ok {version}", preview_text, update_id=1)
    loop.tick()
    texts = [t for _, t in api.outbox]
    assert any("approved" in t for t in texts)
    assert any(t.startswith("sent to egor") for t in texts)
    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 1


def test_loop_rejects_wrong_version_and_bare_ok(world):
    api = FakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_text = api.outbox[0][1]

    api.owner_says("/ok 00000000", preview_text, update_id=1)
    api.owner_says("/ok", preview_text, update_id=2)
    loop.tick()
    texts = [t for _, t in api.outbox]
    assert any("not approved" in t for t in texts)
    assert any("usage:" in t for t in texts)
    assert world["transport"].fetch_mail(world["egor"].address) == []


def test_loop_ignores_strangers(world):
    api = FakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_text = api.outbox[0][1]
    _, version = preview_text[1:9], preview_text[11:19]

    api.owner_says(f"/ok {version}", preview_text, update_id=1, chat=999)
    loop.tick()
    assert world["transport"].fetch_mail(world["egor"].address) == []
    assert not any("approved" in t for _, t in api.outbox)


def test_loop_no_declines_with_reason(world):
    api = FakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_text = api.outbox[0][1]

    api.owner_says("/no ask me tomorrow", preview_text, update_id=1)
    loop.tick()
    inbox = world["transport"].fetch_mail(world["egor"].address)
    got = open_incoming(world["egor"], world["egor_trust"],
                        ShareState(world["edir"] / "state.json"), inbox[0])
    assert got.body["text"] == "(declined) ask me tomorrow"


def test_loop_offset_advances_no_replay_of_commands(world):
    api = FakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_text = api.outbox[0][1]
    _, version = preview_text[1:9], preview_text[11:19]
    api.owner_says(f"/ok {version}", preview_text, update_id=7)
    loop.tick()
    handled_twice = loop.tick()   # same update must not be seen again
    assert handled_twice["handled"] == 0


# -- real Telegram MarkdownV2 + fallback approval flows ----------------------
def _render_markdown_v2(text: str) -> str:
    """Simulate Telegram Bot API's MarkdownV2 parser: reject unescaped specials
    outside code entities and return the rendered plain text that Telegram puts
    into `reply_to_message.text` when the owner replies."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("```", i):
            end = text.find("```", i + 3)
            if end == -1:
                raise ValueError("unclosed code fence")
            nl = text.find("\n", i + 3, end)
            body = text[nl + 1:end] if nl != -1 else text[i + 3:end]
            body = body.replace("\\`", "`").replace("\\\\", "\\")
            out.append(body)
            i = end + 3
        elif text[i] == "`":
            j = i + 1
            buf = []
            while j < n and text[j] != "`":
                if text[j] == "\\" and j + 1 < n and text[j + 1] in ("\\", "`"):
                    buf.append(text[j + 1])
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            if j >= n:
                raise ValueError("unclosed code span")
            out.append("".join(buf))
            i = j + 1
        elif text[i] == "\\":
            if i + 1 >= n:
                raise ValueError("dangling backslash")
            out.append(text[i + 1])
            i += 2
        elif text[i] in ("*", "_"):
            i += 1
        elif text[i] in "()[]{}#+=|.!~>":
            raise ValueError(f"unescaped MarkdownV2 special: {text[i]!r}")
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


class TelegramFakeApi:
    """Simulates Telegram sendMessage/getUpdates including MarkdownV2 parsing
    and returning rendered plain text in `reply_to_message`."""

    def __init__(self, reject_markdown: bool = False):
        self.reject_markdown = reject_markdown
        self.sent: list[dict] = []
        self.updates: list[dict] = []
        self._mid = 0

    def send_message(self, chat_id, text, reply_to=None, parse_mode=None):
        if parse_mode == MARKDOWN:
            if self.reject_markdown:
                raise RuntimeError("400 Bad Request: can't parse entities")
            rendered = _render_markdown_v2(text)
        else:
            rendered = text
        self._mid += 1
        msg = {
            "message_id": self._mid,
            "chat": {"id": chat_id},
            "from": {"id": 999999, "is_bot": True},
            "text": rendered,
            "raw_text": text,
            "parse_mode": parse_mode,
        }
        self.sent.append(msg)
        return self._mid

    def get_updates(self, offset, timeout=25):
        return [u for u in self.updates if u["update_id"] >= offset]

    def owner_replies(self, text: str, reply_to_msg: dict, update_id: int,
                      chat: int = OWNER_CHAT):
        self.updates.append({
            "update_id": update_id,
            "message": {
                "message_id": 1000 + update_id,
                "chat": {"id": chat},
                "from": {"id": chat, "is_bot": False},
                "text": text,
                "reply_to_message": {
                    "message_id": reply_to_msg["message_id"],
                    "from": reply_to_msg["from"],
                    "text": reply_to_msg["text"],
                },
            },
        })


def _extract_ok_version(rendered_preview: str) -> str:
    m = re.search(r"/ok ([0-9a-f]{8})", rendered_preview)
    assert m, f"no /ok <version> line in preview:\n{rendered_preview}"
    return m.group(1)


def test_markdown_preview_approve_sends_answer(world):
    """Real Telegram path: MarkdownV2 preview is accepted and rendered; owner
    replies `/ok <version>` to that preview and the answer is sent."""
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how did you fix CI?"))
    loop.tick()
    assert len(api.sent) == 1
    preview_msg = api.sent[0]
    assert preview_msg["parse_mode"] == MARKDOWN

    version = _extract_ok_version(preview_msg["text"])
    api.owner_replies(f"/ok {version}", preview_msg, update_id=1)
    loop.tick()

    assert any("approved" in m["text"] for m in api.sent)
    assert any(m["text"].startswith("sent to egor") for m in api.sent)
    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 1
    got = open_incoming(world["egor"], world["egor_trust"],
                        ShareState(world["edir"] / "state.json"), inbox[0])
    assert got.kind == "resp" and "mcp below 2" in got.body["text"]


def test_markdown_preview_decline_and_owner_reply(world):
    """Both `/no <reason>` and plain owner-authored text work when replying to
    an accepted MarkdownV2 preview."""
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "q1?"))
    loop.tick()
    preview_msg = api.sent[0]
    assert preview_msg["parse_mode"] == MARKDOWN

    # plain owner-authored reply goes straight to peer in the same thread
    api.owner_replies("check node version first", preview_msg, update_id=1)
    # and /no still declines the pending candidate
    api.owner_replies("/no ask tomorrow", preview_msg, update_id=2)
    loop.tick()

    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 2
    es = ShareState(world["edir"] / "state.json")
    bodies = [open_incoming(world["egor"], world["egor_trust"], es, m).body["text"]
              for m in inbox]
    assert "check node version first" in bodies
    assert "(declined) ask tomorrow" in bodies


def test_plain_fallback_approve_and_decline(world):
    """When Telegram rejects MarkdownV2, _say_preview falls back to plain text
    and both /ok and /no still work."""
    api = TelegramFakeApi(reject_markdown=True)
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "q1?"))
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "q2?"))
    loop.tick()
    assert len(api.sent) == 2
    assert all(m["parse_mode"] is None for m in api.sent)

    v1 = _extract_ok_version(api.sent[0]["text"])
    api.owner_replies(f"/ok {v1}", api.sent[0], update_id=1)
    api.owner_replies("/no busy", api.sent[1], update_id=2)
    loop.tick()

    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 2
    es = ShareState(world["edir"] / "state.json")
    bodies = [open_incoming(world["egor"], world["egor_trust"], es, m).body["text"]
              for m in inbox]
    assert any("mcp below 2" in b for b in bodies)
    assert "(declined) busy" in bodies


def test_reply_to_unrelated_or_non_bot_or_stranger_message_does_not_approve(world):
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_msg = api.sent[0]
    version = _extract_ok_version(preview_msg["text"])

    # 1. reply to an unrelated message (not a preview)
    other_msg = {"message_id": 500, "from": {"id": 999999, "is_bot": True},
                 "text": "bound — approvals will arrive here"}
    api.owner_replies(f"/ok {version}", other_msg, update_id=1)
    # 2. reply to a human's own message mimicking the header
    spoof_msg = {"message_id": 501, "from": {"id": OWNER_CHAT, "is_bot": False},
                 "text": preview_msg["text"]}
    api.owner_replies(f"/ok {version}", spoof_msg, update_id=2)
    # 3. reply from a stranger chat
    api.owner_replies(f"/ok {version}", preview_msg, update_id=3, chat=999)
    loop.tick()

    assert world["transport"].fetch_mail(world["egor"].address) == []
    assert not any("approved" in m["text"] for m in api.sent)


def test_two_versions_reply_to_old_preview_never_approves_new(world):
    """Anti-TOCTOU across two versions of the same candidate: replying to v1's
    preview (with either v1 or v2 hash) must not approve v2; only replying to
    v2's preview with v2 approves it."""
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_v1 = api.sent[0]
    v1 = _extract_ok_version(preview_v1["text"])

    # Candidate is edited/regenerated to v2 and a new preview is sent
    cand = approval.list_pending(world["sdir"])[0]
    cand.text = "updated safer answer"
    cand.version = cand.compute_version()
    assert cand.version != v1
    _write_candidate(world["sdir"], cand)
    loop._say_preview(cand)
    preview_v2 = api.sent[-1]
    v2 = _extract_ok_version(preview_v2["text"])
    assert v2 == cand.version

    # Reply to old preview with old hash → refused
    api.owner_replies(f"/ok {v1}", preview_v1, update_id=1)
    # Reply to old preview even with NEW hash → refused
    api.owner_replies(f"/ok {v2}", preview_v1, update_id=2)
    loop.tick()
    assert load_candidate(world["sdir"], cand.id).status == "pending"
    assert world["transport"].fetch_mail(world["egor"].address) == []

    # Reply to new preview with new hash → approved and sent
    api.owner_replies(f"/ok {v2}", preview_v2, update_id=3)
    loop.tick()
    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 1
    got = open_incoming(world["egor"], world["egor_trust"],
                        ShareState(world["edir"] / "state.json"), inbox[0])
    assert got.body["text"] == "updated safer answer"


def test_repeated_reply_does_not_resend(world):
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_msg = api.sent[0]
    version = _extract_ok_version(preview_msg["text"])

    api.owner_replies(f"/ok {version}", preview_msg, update_id=1)
    loop.tick()
    assert len(world["transport"].fetch_mail(world["egor"].address)) == 1

    # Second /ok and /no on the same preview must both be ignored/rejected
    api.owner_replies(f"/ok {version}", preview_msg, update_id=2)
    api.owner_replies("/no too late", preview_msg, update_id=3)
    loop.tick()
    assert world["transport"].fetch_mail(world["egor"].address) == []
    assert any("not approved" in m["text"] for m in api.sent)
    assert any("nothing pending" in m["text"] for m in api.sent)


def test_expired_candidate_cannot_be_approved_via_preview(world):
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_msg = api.sent[0]
    version = _extract_ok_version(preview_msg["text"])
    cand = approval.list_pending(world["sdir"])[0]

    api.owner_replies(f"/ok {version}", preview_msg, update_id=1)
    stats = loop.tick(now=cand.created_at + approval.PENDING_TTL_S + 10)
    assert stats["expired"] == 1
    assert load_candidate(world["sdir"], cand.id).status == "expired"
    assert world["transport"].fetch_mail(world["egor"].address) == []
    assert any("not approved" in m["text"] for m in api.sent)


def test_unknown_slash_commands_never_decline_and_leave_pending(world):
    """Typos or unknown slash commands (/ko, /help, /OK, /nope) reply with
    usage and keep the candidate pending so the owner can still approve it."""
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "how?"))
    loop.tick()
    preview_msg = api.sent[0]
    version = _extract_ok_version(preview_msg["text"])
    cand = approval.list_pending(world["sdir"])[0]

    for idx, bad_cmd in enumerate(
            (f"/ko {version}", "/help", f"/OK {version}", "/nope"), start=1):
        api.owner_replies(bad_cmd, preview_msg, update_id=idx)
    loop.tick()

    assert load_candidate(world["sdir"], cand.id).status == "pending"
    assert world["transport"].fetch_mail(world["egor"].address) == []
    usage_replies = [m for m in api.sent[1:] if m["text"].startswith("usage:")]
    assert len(usage_replies) == 4

    # Candidate is still pending and can be approved normally
    api.owner_replies(f"/ok {version}", preview_msg, update_id=10)
    loop.tick()
    assert load_candidate(world["sdir"], cand.id).status == "sent"
    assert len(world["transport"].fetch_mail(world["egor"].address)) == 1


def test_no_without_reason_and_with_reason(world):
    api = TelegramFakeApi()
    loop = _loop(world, api)
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "q1?"))
    world["transport"].post_mail(
        world["maxim"].address,
        make_request(world["egor"], world["maxim"].public_bundle(), "q2?"))
    loop.tick()
    p1, p2 = api.sent[0], api.sent[1]

    api.owner_replies("/no", p1, update_id=1)
    api.owner_replies("/no не сейчас", p2, update_id=2)
    loop.tick()

    inbox = world["transport"].fetch_mail(world["egor"].address)
    assert len(inbox) == 2
    es = ShareState(world["edir"] / "state.json")
    bodies = [open_incoming(world["egor"], world["egor_trust"], es, m).body["text"]
              for m in inbox]
    assert set(bodies) == {"(declined)", "(declined) не сейчас"}
