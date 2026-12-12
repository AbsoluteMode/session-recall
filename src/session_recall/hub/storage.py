"""Where a hub keeps what clients send, and the boundary that keeps it safe.

One tree per member, mirroring the roots each client has locally:

    <root>/transcripts/<owner>/claude/<project-dir>/<session>.jsonl
    <root>/transcripts/<owner>/codex/<yyyy>/<mm>/<dd>/<rollout>.jsonl
    <root>/transcripts/<owner>/antigravity/<surface>/brain/<id>/logs/<transcript>.jsonl
    <root>/transcripts/<owner>/antigravity/<surface>/conversation_summaries.jsonl

That mirroring is load-bearing, not cosmetic: `index.index_corpus` walks
exactly these shapes, so a hub indexes a colleague's history through the same
code that indexes a laptop's own. Antigravity is the one near-mirror: on disk
its logs sit under `.system_generated/logs`, which no segment rule here
accepts, so the client drops that segment and the indexer knows both shapes.
Its app store (SQLite) does not travel; the client exports what the indexer
reads from it as `conversation_summaries.jsonl`.

Every segment of a stored path arrives over the network, which makes `resolve`
the security boundary of the ingest side. Three things it must survive, all of
them cheap to get wrong:

- `..` and absolute paths escaping into another member's tree (or out of the
  data directory entirely);
- names that are not path traversal but still hostile to the filesystem —
  empty, dot-only, control characters, a leading dash;
- a symlink planted by an earlier write redirecting a later one. Pattern
  matching alone cannot see that, so the resolved path is re-checked against
  the resolved owner root.

Transcripts are append-only in normal operation, so the wire protocol is
offset-based: a client says "at byte N I have these bytes". A mismatch is
reported rather than papered over — silently appending at the wrong offset
would interleave two writers into a file that no longer parses.

**Received bytes are counted separately from file size.** Secret masking
rewrites the incoming text, so what lands on disk is a different length from
what the client sent. The ledger therefore records how much of the CLIENT's
file we have consumed; sizing the manifest off the stored file instead would
make every masked transcript look truncated and re-upload forever.
"""

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from ..config import ANTIGRAVITY_SURFACE_NAMES
from . import masking

# One segment of a relative path. Deliberately narrow: transcript names are
# session ids, project directories and date parts. Up to 255 characters, the
# file-name limit of every filesystem a hub runs on: Claude Code names a
# project directory after its whole cwd, and macOS scratch directories made
# names of 169 characters that a 128 limit refused on every push.
# The first character cannot be a dot, which rules out `..` and hidden files.
# A LEADING DASH IS ALLOWED and must stay allowed: Claude Code names its
# project directories after the encoded cwd (`-Users-alice-proj`), so rejecting
# them would reject every Claude transcript there is. Nothing here reaches a
# shell or an argv, so a flag-shaped name is inert.
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,254}$")
_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

# The only roots a client may write into. `source` names match the indexer's.
SOURCES = ("claude", "codex", "antigravity")

# WHY: docs/decisions/2026-12-05-antigravity-on-hub.md
# Sources whose files are not append-only. Antigravity rewrites its logs, so a
# client resends such a file whole whenever its size changes instead of
# sending a tail that would graft new bytes onto a different old prefix.
WHOLE_FILE_SOURCES = ("antigravity",)

MAX_DEPTH = 8


class UnsafePath(ValueError):
    """A relative path from a client that will not be written anywhere."""


class OffsetMismatch(ValueError):
    """The client's idea of the file length disagrees with ours."""

    def __init__(self, actual: int):
        super().__init__(f"file is {actual} bytes")
        self.actual = actual


def valid_owner(owner: str) -> bool:
    return bool(_OWNER_RE.match(owner or ""))


def owner_root(root: Path, owner: str) -> Path:
    if not valid_owner(owner):
        raise UnsafePath(f"bad owner name: {owner!r}")
    return Path(root) / owner


def resolve(root: Path, owner: str, rel: str) -> Path:
    """Absolute path for a client-supplied relative path, or raise UnsafePath.

    `rel` must start with a known source directory and consist of plain
    segments; the result is verified to sit under the owner's root even after
    symlinks are followed.
    """
    if not rel or rel.startswith("/") or "\\" in rel or "\0" in rel:
        raise UnsafePath(f"bad path: {rel!r}")
    parts = rel.split("/")
    if len(parts) < 2 or len(parts) > MAX_DEPTH:
        raise UnsafePath(f"bad path depth: {rel!r}")
    if parts[0] not in SOURCES:
        raise UnsafePath(f"unknown source directory: {parts[0]!r}")
    for part in parts:
        if not _SEGMENT_RE.match(part):
            raise UnsafePath(f"bad path segment: {part!r}")
    if not parts[-1].endswith(".jsonl"):
        raise UnsafePath(f"not a transcript: {parts[-1]!r}")

    base = owner_root(root, owner)
    target = base.joinpath(*parts)
    # Second, independent check: the pattern above cannot see a symlink that an
    # earlier write left behind, so compare the resolved paths. strict=False —
    # the file legitimately does not exist yet on a first upload.
    resolved_base = base.resolve(strict=False)
    if not target.resolve(strict=False).is_relative_to(resolved_base):
        raise UnsafePath(f"path escapes its owner root: {rel!r}")
    return target


def is_safe_rel(rel: str) -> bool:
    """Would `resolve` accept this path? Used by the CLIENT before uploading.

    Shared with the server on purpose: a client that applies the same rule
    skips the handful of local directories the hub would reject (odd
    characters in a project name) with a warning, instead of discovering it as
    a 400 in the middle of a long push.
    """
    try:
        resolve(Path("/nonexistent-probe"), "probe", rel)
    except UnsafePath:
        return False
    return True


# Windows refuses to replace a file another process has open — the indexer or
# a concurrent manifest read holds the ledger for a moment. Waiting that out is
# cheaper than failing the upload and making the client resend.
_REPLACE_ATTEMPTS = 8
_REPLACE_BACKOFF_S = 0.05


def _replace(tmp: Path, path: Path) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_S * (attempt + 1))


class Ledger:
    """How many bytes of each client-side file we have consumed.

    Kept outside the transcript trees (the indexer walks those) and written
    atomically, so an interrupted upload resumes from a truthful number rather
    than a half-written one.

    One member can push from two processes at once (a long first upload plus
    the one a session hook starts), and the hub serves each request on its own
    thread. `lock(owner)` serialises everything that reads and then rewrites
    that member's state, so neither the ledger nor a transcript sees two
    writers. It guards threads of one hub process, which is the only writer.
    """

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    @contextmanager
    def lock(self, owner: str):
        with self._locks_guard:
            owner_lock = self._locks.setdefault(owner, threading.RLock())
        with owner_lock:
            yield

    def _path(self, owner: str) -> Path:
        if not valid_owner(owner):
            raise UnsafePath(f"bad owner name: {owner!r}")
        return self.dir / f"{owner}.json"

    def read(self, owner: str) -> dict[str, int]:
        try:
            data = json.loads(self._path(owner).read_text())
        except (OSError, ValueError):
            return {}
        return {k: int(v) for k, v in data.items() if isinstance(v, int)}

    def write(self, owner: str, rel: str, received: int) -> None:
        path = self._path(owner)
        with self.lock(owner):
            data = self.read(owner)
            data[rel] = received
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, sort_keys=True))
            _replace(tmp, path)


def manifest(root: Path, owner: str, ledger: Ledger) -> dict[str, int]:
    """Relative path -> bytes of the client's file already consumed.

    The client diffs this against its own files and uploads only the tails,
    which is what keeps a re-push of a months-long history nearly free. Entries
    whose stored transcript has since disappeared are dropped, so a deleted
    file on the hub is re-sent whole instead of being silently skipped.
    """
    base = owner_root(root, owner)
    # Under the lock: on Windows a read that lands mid-replace fails, and a
    # failed read means "nothing received" — the client would resend everything.
    with ledger.lock(owner):
        received = ledger.read(owner)
    return {rel: n for rel, n in received.items() if (base / rel).is_file()}


def append(root: Path, owner: str, rel: str, offset: int, data: bytes,
           ledger: Ledger, received_len: int | None = None) -> int:
    """Store `data` for the client's byte range starting at `offset`.

    `received_len` is how many bytes of the CLIENT's file this covers, which
    differs from len(data) once masking has rewritten the text. Returns the new
    received total.

    offset == current received total appends (the normal case for a growing
    transcript). offset == 0 replaces the file: a client sends that when its
    local copy no longer matches what we hold — a rewritten or rotated
    transcript — and replacing is the only way to converge. Anything else is a
    real disagreement and raises.
    """
    total, _ = append_masked(root, owner, rel, offset, data, ledger,
                             secret_map=None, received_len=received_len)
    return total


def append_masked(root: Path, owner: str, rel: str, offset: int, data: bytes,
                  ledger: Ledger, secret_map,
                  received_len: int | None = None) -> tuple[int, int]:
    """Mask `data` with `secret_map` (including any token split across the
    previous chunk's tail) and store it atomically under the owner's lock.

    Returns `(new_received_total, mask_hits)`.
    """
    # WHY: docs/decisions/2026-12-12-hub-consent-and-chunk-masking.md
    if offset < 0:
        raise UnsafePath(f"negative offset: {offset}")
    target = resolve(root, owner, rel)
    # Check-then-write under the member's lock: two pushes that both read the
    # same offset would otherwise both pass the check and store the tail twice.
    with ledger.lock(owner):
        current = ledger.read(owner).get(rel, 0) if target.exists() else 0
        if offset not in (0, current):
            raise OffsetMismatch(current)
        target.parent.mkdir(parents=True, exist_ok=True)
        hits = 0
        if not secret_map:
            with open(target, "wb" if offset == 0 else "ab") as fh:
                if data:
                    fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        elif offset == 0 or not data:
            stored = data
            if data:
                text = data.decode("utf-8", errors="surrogateescape")
                masked, hits = secret_map.mask(text)
                stored = masked.encode("utf-8", errors="surrogateescape")
            if offset == 0:
                with open(target, "wb") as fh:
                    if stored:
                        fh.write(stored)
                    fh.flush()
                    os.fsync(fh.fileno())
        else:
            # Appending to an existing file with an active secret map: pull back
            # any unfinished trailing token (e.g. a secret cut mid-value by a
            # chunk boundary or interrupted upload) and mask it together with
            # `data` in memory before `data` touches the disk.
            with open(target, "r+b") as fh:
                file_size = fh.seek(0, os.SEEK_END)
                read_start = max(0, file_size - masking.MAX_TAIL_LOOKBACK)
                fh.seek(read_start)
                tail = fh.read(file_size - read_start)
                rel_start = masking.trailing_token_offset(tail)
                prefix = tail[rel_start:]
                tail_start = read_start + rel_start

                combined = (prefix + data).decode("utf-8", errors="surrogateescape")
                masked, hits = secret_map.mask(combined)
                stored = masked.encode("utf-8", errors="surrogateescape")

                if prefix and not stored.startswith(prefix):
                    fh.seek(tail_start)
                    fh.write(stored)
                    fh.truncate()
                else:
                    fh.seek(0, os.SEEK_END)
                    fh.write(stored[len(prefix):])
                fh.flush()
                os.fsync(fh.fileno())
        total = offset + (len(data) if received_len is None else received_len)
        ledger.write(owner, rel, total)
    return total, hits


def owners(root: Path) -> list[str]:
    """Members that have sent anything, for the indexer to walk."""
    base = Path(root)
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir()
                  if p.is_dir() and not p.is_symlink() and valid_owner(p.name))


def source_roots(root: Path, owner: str) -> dict[str, Path]:
    """The per-source directories to hand to the indexer for one member."""
    base = owner_root(root, owner)
    return {source: base / source for source in SOURCES}


def antigravity_roots(root: Path, owner: str) -> tuple[Path, ...]:
    """One member's Antigravity app surfaces, shaped like `~/.gemini/<surface>`."""
    base = owner_root(root, owner) / "antigravity"
    return tuple(base / name for name in ANTIGRAVITY_SURFACE_NAMES)
