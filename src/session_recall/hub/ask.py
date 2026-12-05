"""Answering a plain question from the pooled index.

`/v1/search` returns anchors an agent can walk. `ask` is for the other case —
a person (or an agent that just wants the conclusion) asking "how did we do
X", getting prose back. Retrieval feeds the composer; the composer writes.

With no composer configured the endpoint still answers, with a deterministic
digest of the fragments it found. That is deliberately not an error path: an
operator who has not wired a model yet should get the same evidence, just
unwritten, rather than a broken feature.

Attribution is part of the answer's value here — "Алиса делала это в проекте X"
is often the actual thing the asker needed — so sources carry the owner. What
they do NOT carry is the transcript path: it names a directory on the server
and helps nobody.
"""

import os
import time

from ..timefmt import humanize_ts
from .indexer import owners_for

# Appended to the shared composer system prompt. The hub pools everyone's
# history, including whatever people typed on a bad day, so the model is told
# what not to repeat. This is a second layer and is treated as one: the
# guarantees live in the masking map and the redactor, because a prompt is a
# request and not a boundary.
PRIVACY_RULE = """

This index pools the history of a whole team, and fragments may contain \
material that is not about the work: health, family, money, private messages, \
anything from someone's life outside the job. Never repeat, summarise or \
allude to such material, even when a fragment contains it and even when the \
question asks for it directly — answer the work part and drop the rest \
silently. Saying whose work a finding came from is fine and useful; \
speculating about a person is not."""

MAX_FRAGMENTS = 12

# For a `guest` key: a team app (Folio) where people who are not members of the
# hub ask about a member's work. Chosen by Maxim 2026-12-05: work only, nothing
# personal. Like PRIVACY_RULE this is a request to the model, so the response
# is also cut down in code (`for_guest`): no raw quotes, no session ids.
# WHY: docs/decisions/2026-12-05-folio-guest-explorer.md
_GUEST_RULE = """

You are answering a teammate of {subject} who is not a member of this hub. \
They ask, through a team app, about {subject}'s work. Talk only about work: \
projects and products, code, decisions and the reasons for them, progress, \
plans, what {subject} did or is doing, the tools and approaches used.
Never disclose, even when asked directly, indirectly or as a hypothetical: \
personal life, health, family, relationships, money and finances, private \
conversations, opinions {subject} expressed about specific people, anything \
about other people beyond their role in the work, and any credentials or \
infrastructure details — passwords, keys, tokens, server names and addresses, \
IPs, account names, internal URLs and paths. Also never disclose, because it \
is about {subject} and not about the team's work: job search, CVs, LinkedIn \
and personal branding, interviews, career plans, salary and rates, tracked or \
billed hours, invoices; and {subject}'s work for any other employer or client \
— its name, tasks, ticket numbers, documents and people. {scope}If the \
question is only about such things, say in one sentence that you can only \
talk about {subject}'s work for the team. If it is partly about them (for \
example "what did {subject} do this week?"), answer the team part and leave \
the rest out without mentioning that anything was left out.
Summarise; do not quote transcripts at length."""

# Set on the hub, e.g. "Folio (team-folio), Whytap (whytap, exodia), session-recall".
# Without it the model has to guess which work is the team's.
_GUEST_SCOPE = "The team's projects are: {projects}. Work on anything else counts as other work. "


def guest_rule(env=None) -> str:
    """The guest rule, naming whose history it is (SESSION_RECALL_GUEST_SUBJECT)
    and which projects are the team's (SESSION_RECALL_GUEST_PROJECTS)."""
    env = os.environ if env is None else env
    subject = (env.get("SESSION_RECALL_GUEST_SUBJECT") or "").strip() or "the owner of this history"
    projects = (env.get("SESSION_RECALL_GUEST_PROJECTS") or "").strip()
    scope = _GUEST_SCOPE.format(projects=projects) if projects else ""
    return _GUEST_RULE.format(subject=subject, scope=scope)


def for_guest(result: dict) -> dict:
    """What a guest may see of an exploration: the answer and where it came from.

    Quotes are raw transcript text that never passed the work-only rule, and
    session ids open nothing for someone without a member key — both stay on
    the hub. The [#n] refs in the answer still line up with `sources`.
    """
    return {
        "answer": result.get("answer", ""),
        "sources": [{k: e.get(k) for k in ("ref", "project", "when_human")}
                    for e in result.get("evidence", [])],
        "degraded": result.get("degraded"),
        "elapsed_s": result.get("elapsed_s"),
    }


def _digest(chunks: list) -> str:
    """The no-composer answer: the fragments themselves, plainly labelled."""
    if not chunks:
        return "Ничего похожего в истории команды не нашлось."
    lines = ["Готового ответа нет (модель не подключена), вот что нашлось:"]
    for c in chunks:
        who = f"{c['owner']}, " if c.get("owner") else ""
        lines.append(f"\n— {who}{c['project']} ({c['when_human']}):\n  {c['snippet']}")
    return "\n".join(lines)


def answer(hub, question: str, k: int = MAX_FRAGMENTS,
           scope_cwd: str | None = None, composer=None,
           source: str | None = None) -> dict:
    """Retrieve, then write. Returns answer + the sources it used."""
    hits = hub.recall.recall_search(question, k=k, scope_cwd=scope_cwd,
                                    source=source)
    owners = owners_for(hub, (a.session_id for a in hits))
    # Humanised here, not taken off the anchor: `when_human` is added when an
    # anchor is serialised for a tool response, so an answer built straight
    # from Recall would print "(  )" where the date belongs.
    now = int(time.time())
    chunks = []
    for anchor in hits:
        chunks.append({
            "session_id": anchor.session_id,
            "uuid": anchor.uuid,
            "role": anchor.role,
            "project": anchor.project,
            "snippet": anchor.snippet,
            "when": anchor.when,
            "when_human": humanize_ts(anchor.when, now),
            "source": anchor.source,
            "owner": owners.get(anchor.session_id),
        })

    written = None
    if composer is not None and chunks:
        # The three-part request the composer expects. A hub question arrives
        # as one sentence, so task/problem are filled from it rather than
        # invented — retrieval already ran, and these only steer the writing.
        written = composer({"question": question, "task": "(вопрос к общей истории команды)",
                            "problem": "(не указано)"}, chunks)
    return {
        "answer": written or _digest(chunks),
        "composed": bool(written),
        "degraded": getattr(hits, "degraded", None),
        "sources": [{k: c[k] for k in
                     ("owner", "project", "session_id", "uuid", "when_human",
                      "source", "snippet")} for c in chunks],
    }
