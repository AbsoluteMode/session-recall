"""Ingest-side storage: paths arrive over the network, so `resolve` is a
security boundary and gets adversarial tests, not happy-path ones."""

import pytest

from session_recall.hub import storage
from session_recall.hub.storage import Ledger, OffsetMismatch, UnsafePath

GOOD = "claude/-Users-egor-proj/1234-abcd.jsonl"


@pytest.fixture
def root(tmp_path):
    return tmp_path / "transcripts"


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "state")


def test_resolve_accepts_a_normal_transcript(root):
    path = storage.resolve(root, "egor", GOOD)
    assert path == root / "egor" / "claude" / "-Users-egor-proj" / "1234-abcd.jsonl"


@pytest.mark.parametrize("rel", [
    "claude/../../etc/passwd.jsonl",         # classic traversal
    "../maxim/claude/x.jsonl",               # into another member's tree
    "/etc/shadow.jsonl",                     # absolute
    "claude\\..\\x.jsonl",                   # windows-style separator
    "claude/x.jsonl\0.txt",                  # NUL truncation
    "claude/.ssh/id_rsa.jsonl",              # dot-leading segment
    "secrets/x.jsonl",                       # unknown source root
    "claude/proj/notes.txt",                 # not a transcript
    "claude",                                # too shallow
    "claude/" + "a/" * 10 + "x.jsonl",       # too deep
])
def test_resolve_rejects_hostile_paths(root, rel):
    with pytest.raises(UnsafePath):
        storage.resolve(root, "egor", rel)


def test_resolve_rejects_bad_owner(root):
    with pytest.raises(UnsafePath):
        storage.resolve(root, "../maxim", GOOD)


def test_resolve_refuses_to_follow_a_planted_symlink(root, tmp_path):
    """Pattern matching cannot see a symlink, so the resolved path is checked
    against the resolved owner root as an independent second gate."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(parents=True)
    (root / "egor").mkdir(parents=True)
    (root / "egor" / "claude").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(UnsafePath):
        storage.resolve(root, "egor", GOOD)


def test_append_then_extend(root, ledger):
    assert storage.append(root, "egor", GOOD, 0, b"line1\n", ledger) == 6
    assert storage.append(root, "egor", GOOD, 6, b"line2\n", ledger) == 12
    assert storage.resolve(root, "egor", GOOD).read_bytes() == b"line1\nline2\n"


def test_append_at_wrong_offset_reports_what_we_have(root, ledger):
    storage.append(root, "egor", GOOD, 0, b"line1\n", ledger)
    with pytest.raises(OffsetMismatch) as raised:
        storage.append(root, "egor", GOOD, 99, b"late\n", ledger)
    assert raised.value.actual == 6


def test_offset_zero_replaces_a_rewritten_transcript(root, ledger):
    storage.append(root, "egor", GOOD, 0, b"old content\n", ledger)
    assert storage.append(root, "egor", GOOD, 0, b"new\n", ledger) == 4
    assert storage.resolve(root, "egor", GOOD).read_bytes() == b"new\n"


def test_ledger_counts_client_bytes_not_stored_bytes(root, ledger):
    """Masking rewrites the text, so the manifest must track how much of the
    CLIENT's file we consumed — otherwise every masked transcript looks
    truncated and uploads forever."""
    storage.append(root, "egor", GOOD, 0, b"short\n", ledger, received_len=500)
    assert storage.manifest(root, "egor", ledger) == {GOOD: 500}


def test_manifest_drops_entries_whose_file_is_gone(root, ledger):
    storage.append(root, "egor", GOOD, 0, b"x\n", ledger)
    storage.resolve(root, "egor", GOOD).unlink()
    assert storage.manifest(root, "egor", ledger) == {}


def test_manifest_is_per_owner(root, ledger):
    storage.append(root, "egor", GOOD, 0, b"x\n", ledger)
    assert storage.manifest(root, "maxim", ledger) == {}


# --- two pushes from one member at once ------------------------------------
# A member's machine can run two `hub push` processes together: a long first
# upload plus the one the SessionStart hook starts. The hub serves them on
# separate threads, so these tests hit storage from several threads at once.

def _together(n, fn):
    """Run fn(i) on n threads released at the same instant; collect errors."""
    import threading
    gate = threading.Barrier(n)
    errors: list[BaseException] = []

    def run(i):
        gate.wait()
        try:
            fn(i)
        except BaseException as failure:  # noqa: BLE001 — the test inspects it
            errors.append(failure)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def test_concurrent_ledger_writes_neither_fail_nor_lose_entries(ledger):
    """Each write reads the ledger, adds one entry and replaces the file. Two
    threads sharing one temp name made Windows refuse the replace
    (PermissionError -> HTTP 500), and on any OS the later writer dropped the
    earlier one's entry."""
    rels = [f"claude/-Users-egor-proj/{i:04d}.jsonl" for i in range(16)]
    errors = _together(len(rels), lambda i: ledger.write("egor", rels[i], i + 1))
    assert errors == []
    assert ledger.read("egor") == {rel: i + 1 for i, rel in enumerate(rels)}


def test_the_same_tail_sent_twice_at_once_is_stored_once(root, ledger):
    """Both pushes see the same manifest and send the same bytes at the same
    offset. Exactly one may land; the other must get OffsetMismatch and resync,
    or the transcript ends up with the tail twice and no longer parses."""
    storage.append(root, "egor", GOOD, 0, b"line1\n", ledger)
    errors = _together(8, lambda i: storage.append(root, "egor", GOOD, 6, b"line2\n", ledger))
    assert len(errors) == 7
    assert all(isinstance(e, OffsetMismatch) and e.actual == 12 for e in errors)
    assert storage.resolve(root, "egor", GOOD).read_bytes() == b"line1\nline2\n"
    assert storage.manifest(root, "egor", ledger) == {GOOD: 12}


def test_ledger_write_waits_out_a_reader_holding_the_file(ledger, monkeypatch):
    """On Windows a replace fails while another process (the indexer, a
    manifest read) has the target open. That is momentary, so the write
    retries instead of turning it into a failed upload."""
    from pathlib import Path
    real_replace = Path.replace
    refusals = iter([PermissionError(13, "in use"), PermissionError(13, "in use")])

    def flaky_replace(self, target):
        failure = next(refusals, None)
        if failure is not None:
            raise failure
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    monkeypatch.setattr(storage, "_REPLACE_BACKOFF_S", 0)
    ledger.write("egor", GOOD, 7)
    assert ledger.read("egor") == {GOOD: 7}


def test_ledger_write_gives_up_on_a_file_that_stays_locked(ledger, monkeypatch):
    from pathlib import Path

    def always_locked(self, target):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(Path, "replace", always_locked)
    monkeypatch.setattr(storage, "_REPLACE_BACKOFF_S", 0)
    with pytest.raises(PermissionError):
        ledger.write("egor", GOOD, 7)


def test_owners_lists_only_valid_member_directories(root):
    for name in ("egor", "maxim"):
        (root / name).mkdir(parents=True)
    (root / "NOT A NAME").mkdir()
    (root / "loose.jsonl").parent.mkdir(exist_ok=True)
    (root / "loose.jsonl").write_text("")
    assert storage.owners(root) == ["egor", "maxim"]
