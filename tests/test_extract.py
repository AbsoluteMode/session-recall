import json
import pathlib

from session_recall.extract import extract_file

FIX = str(pathlib.Path(__file__).parent / "fixtures" / "session_a.jsonl")

def test_extracts_only_surface():
    chunks = extract_file(FIX, project="proj")
    texts = [(c.role, c.text) for c in chunks]
    assert ("user", "how do we cache embeddings") in texts
    assert ("assistant", "We cache via an on-disk store.") in texts
    # excluded: tool_result-as-user, thinking, queue-operation, tool_use-only
    assert len(chunks) == 2
    assert all("secret reasoning" not in c.text for c in chunks)
    assert all("tool output not human" not in c.text for c in chunks)
    assert all("bash" not in c.text for c in chunks)

def test_offsets_roundtrip_to_source_line():
    chunks = extract_file(FIX, project="proj")
    with open(FIX, "rb") as f:
        data = f.read()
    for c in chunks:
        raw = data[c.byte_offset:c.byte_offset + c.byte_len]
        obj = json.loads(raw)
        assert obj["uuid"] == c.uuid  # offset points at the exact source line

def test_metadata_populated():
    c = next(c for c in extract_file(FIX, project="proj") if c.role == "user")
    assert c.session_id == "sa" and c.project == "proj"
    assert c.git_branch == "main" and c.content_hash
