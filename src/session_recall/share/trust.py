"""Trust store: who may ask, what each of them may see, and where they reach us.

Written only by the CLI in a human's hands. The MCP server and the answer
worker get read access at most — an LLM must be physically unable to enroll a
peer or widen scope (gate §2: tokens are made by people).

Three things live per peer, and each answers a different question:

- **petname** — what *we* call them. The name a peer picks for itself is their
  text and can say anything, including "alice"; the petname is ours, unique, and
  it is what every prompt and preview refers to. Impersonation by naming stops
  being possible.
- **local_address** — the inbox *we* minted for this one peer during pairing.
  Nobody else knows it, so the relay cannot tell that two senders are talking to
  the same person, and revoking a peer stops us listening on that address at all
  rather than merely flagging their envelopes.
- **projects** — what this peer may see. Scope is per contact because what one
  colleague should know is not what another should: `share allow X --to alice`.
  The `--to all` bucket exists for projects that are genuinely open to every
  contact, and it is spelled out loud rather than being the silent default.

Nothing here defends against the peer's own machine being stolen: their signing
key goes with it and the thief simply is them. What per-peer addressing buys is
that the blast radius stops at that one channel, and `share revoke` closes it.

mode is stored per peer but v1 enforces `accept` everywhere: the bypass ramp
(scanner hard-block, per-peer scope, volume caps) is deliberately not built yet
— see the decision doc's "Отвергли".
"""

import contextlib
import json
import os
import secrets
import stat
import sys
import time
from dataclasses import dataclass, field, fields, asdict
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

TRUST_FILE = "trust.json"
_WIN_LOCK_TIMEOUT_S = 15.0


class TrustStoreError(ValueError):
    """Raised when trust.json exists on disk but cannot be parsed safely."""


@dataclass
class Peer:
    name: str                 # the peer's own claim — untrusted text, never a key
    address: str              # where we send to them (they minted it for us)
    sign_pk: str
    box_pk: str
    mode: str = "accept"
    added_at: float = 0.0
    revoked: bool = False
    petname: str = ""         # our name for them; unique, used everywhere
    local_address: str = ""   # the inbox we minted for this peer alone
    projects: list = field(default_factory=list)   # what they specifically may see

    @property
    def label(self) -> str:
        return self.petname or self.name


@dataclass
class _State:
    peers: list = field(default_factory=list)
    allowed_projects: list = field(default_factory=list)
    paused: bool = False


_PEER_FIELDS = frozenset(f.name for f in fields(Peer))


def _parse_state(data: bytes) -> _State:
    raw = json.loads(data.decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("trust store root must be an object")
    peers_raw = raw.get("peers", [])
    allowed_raw = raw.get("allowed_projects", [])
    paused_raw = raw.get("paused", False)
    if (not isinstance(peers_raw, list)
            or not isinstance(allowed_raw, list)
            or not isinstance(paused_raw, bool)
            or not all(isinstance(p, str) for p in allowed_raw)):
        raise ValueError("invalid trust store schema")
    peers = []
    for item in peers_raw:
        if not isinstance(item, dict):
            raise ValueError("peer entry must be an object")
        # Ignore unknown fields from newer versions so upgrades/rollbacks do
        # not wedge the daemon; required fields and types are still checked.
        peer = Peer(**{k: v for k, v in item.items() if k in _PEER_FIELDS})
        if (not isinstance(peer.name, str)
                or not isinstance(peer.address, str)
                or not isinstance(peer.sign_pk, str)
                or not isinstance(peer.box_pk, str)
                or not isinstance(peer.revoked, bool)
                or not isinstance(peer.projects, list)
                or not all(isinstance(p, str) for p in peer.projects)):
            raise ValueError("invalid peer entry")
        peers.append(peer)
    return _State(peers=peers, allowed_projects=list(allowed_raw),
                  paused=paused_raw)


def _acquire_lock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    if msvcrt is not None:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        mode = getattr(msvcrt, "LK_NBLCK", getattr(msvcrt, "LK_LOCK", 1))
        deadline = time.monotonic() + _WIN_LOCK_TIMEOUT_S
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, mode, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)


def _release_lock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class TrustStore:
    def __init__(self, path: Path):
        self.path = path
        self._state = _State()
        self._corrupt_reported = False

    def _load_strict(self) -> _State:
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return _State()
        except OSError as exc:
            raise TrustStoreError(
                f"cannot read trust store {self.path}: {exc}") from exc
        try:
            return _parse_state(data)
        except (ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
            raise TrustStoreError(
                f"cannot read trust store {self.path}: {exc}") from exc

    def _reload(self) -> _State:
        """Re-read trust.json on every access so revoke/pause from another
        process takes effect immediately without restarting serve/notify.
        On any corruption or unreadable state, fail closed (no peers, paused)
        and warn once on stderr without spamming every poll.
        # WHY: docs/decisions/2026-12-12-share-approval-and-live-revoke.md
        """
        try:
            self._state = self._load_strict()
            self._corrupt_reported = False
        except TrustStoreError as exc:
            if not self._corrupt_reported:
                print(
                    f"session-recall: {exc} — pausing share and denying access "
                    "until fixed",
                    file=sys.stderr,
                )
                self._corrupt_reported = True
            self._state = _State(paused=True)
        return self._state

    @contextlib.contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.parent / f".{self.path.name}.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT,
                     stat.S_IRUSR | stat.S_IWUSR)
        try:
            _acquire_lock(fd)
            try:
                yield
            finally:
                _release_lock(fd)
        finally:
            os.close(fd)

    def _save(self) -> None:
        """Atomic + 0600 + unique temp file: a half-written trust store must
        never exist, concurrent writers cannot collide on a shared .tmp path,
        and the peer list is nobody's business but the owner's.
        # WHY: docs/decisions/2026-12-12-share-approval-and-live-revoke.md
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = (self.path.parent /
               f".{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     stat.S_IRUSR | stat.S_IWUSR)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"peers": [asdict(p) for p in self._state.peers],
                           "allowed_projects": self._state.allowed_projects,
                           "paused": self._state.paused}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    @staticmethod
    def _find(state: _State, ref: str, include_revoked: bool = False) -> Peer | None:
        active = [p for p in state.peers if include_revoked or not p.revoked]
        for p in active:
            if p.petname and p.petname == ref:
                return p
        for p in active:
            if ref in (p.address, p.name):
                return p
        return None

    # -- peers ---------------------------------------------------------------
    def add(self, peer: Peer) -> None:
        with self._locked():
            state = self._load_strict()
            if any(p.address == peer.address for p in state.peers):
                raise ValueError(f"peer with address {peer.address} already present")
            if peer.petname and self._find(state, peer.petname, include_revoked=True):
                raise ValueError(
                    f"{peer.petname!r} is already taken — petnames are how you tell "
                    "contacts apart, so each one must be unique")
            peer.added_at = peer.added_at or time.time()
            state.peers.append(peer)
            self._state = state
            self._save()

    def peers(self, include_revoked: bool = False) -> list[Peer]:
        state = self._reload()
        return [p for p in state.peers if include_revoked or not p.revoked]

    def get_by_address(self, address: str, include_revoked: bool = False) -> Peer | None:
        if not address:
            return None
        state = self._reload()
        for p in state.peers:
            if p.address == address and (include_revoked or not p.revoked):
                return p
        return None

    def get(self, ref: str, include_revoked: bool = False) -> Peer | None:
        """By petname first — it is the name the owner chose and the only one
        that cannot collide. The peer's self-chosen name is a last resort so
        pre-petname stores keep working."""
        return self._find(self._reload(), ref, include_revoked)

    def revoke(self, ref: str) -> Peer | None:
        """Flag, don't delete: a revoked key must stay known so its envelopes
        keep failing closed instead of looking like a stranger's. The inbox we
        minted for them drops out of `inbox_addresses` in the same move, so we
        stop even collecting their mail."""
        with self._locked():
            state = self._load_strict()
            peer = self._find(state, ref, include_revoked=False)
            if peer is None:
                return None
            peer.revoked = True
            self._state = state
            self._save()
            return peer

    def inbox_addresses(self, identity) -> list[str]:
        """Every address we listen on: the per-peer inboxes plus the identity's
        own, which is what pre-pairing installs and legacy peers still use."""
        seen, out = set(), []
        for address in [identity.address] + [p.local_address for p in self.peers()]:
            if address and address not in seen:
                seen.add(address)
                out.append(address)
        return out

    # -- shareable scope -----------------------------------------------------
    def allowed_projects(self) -> list[str]:
        """The `--to all` bucket: open to every contact, present and future."""
        return list(self._reload().allowed_projects)

    def allow_project(self, project: str, peer: Peer | None = None) -> None:
        with self._locked():
            state = self._load_strict()
            self._state = state
            if peer is None:
                if project not in state.allowed_projects:
                    state.allowed_projects.append(project)
                    self._save()
                return
            target = next((p for p in state.peers if p.address == peer.address), None)
            if target is None:
                return
            if project not in target.projects:
                target.projects.append(project)
                self._save()
            if target is not peer:
                peer.projects = list(target.projects)

    def disallow_project(self, project: str, peer: Peer | None = None) -> None:
        with self._locked():
            state = self._load_strict()
            self._state = state
            if peer is None:
                if project in state.allowed_projects:
                    state.allowed_projects.remove(project)
                    self._save()
                return
            target = next((p for p in state.peers if p.address == peer.address), None)
            if target is None:
                return
            if project in target.projects:
                target.projects.remove(project)
                self._save()
            if target is not peer:
                peer.projects = list(target.projects)

    def projects_for(self, peer: Peer | None) -> list[str]:
        """What this peer may actually see: their own grants plus the everyone
        bucket. Default deny — a freshly trusted peer with no grants and an
        empty bucket sees nothing at all."""
        if peer is None:
            return []
        state = self._reload()
        live = next((p for p in state.peers
                     if p.address == peer.address and not p.revoked), None)
        if live is None:
            return []
        out = list(state.allowed_projects)
        for project in live.projects:
            if project not in out:
                out.append(project)
        return out

    # -- kill switch ---------------------------------------------------------
    @property
    def paused(self) -> bool:
        return self._reload().paused

    def set_paused(self, paused: bool) -> None:
        """Stop answering without unpairing anyone. Paused means we do not even
        collect mail, so questions wait in the relay's mailbox (7 days) instead
        of being consumed and dropped."""
        with self._locked():
            state = self._load_strict()
            state.paused = bool(paused)
            self._state = state
            self._save()
