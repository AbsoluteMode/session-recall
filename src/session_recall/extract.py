import hashlib
import json
from datetime import datetime
from .models import Chunk

def _ts(obj) -> int:
    s = obj.get("timestamp")
    if not s:
        return 0
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0

def _mk(obj, project, role, text, offset, length, turn_index) -> Chunk:
    return Chunk(
        session_id=obj.get("sessionId", ""),
        uuid=obj.get("uuid", ""),
        role=role,
        text=text,
        project=project,
        cwd=obj.get("cwd", ""),
        git_branch=obj.get("gitBranch", ""),
        ts=_ts(obj),
        file_path="",  # filled by caller-aware path below
        byte_offset=offset,
        byte_len=length,
        turn_index=turn_index,
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )

def extract_file(path: str, project: str) -> list[Chunk]:
    chunks: list[Chunk] = []
    offset = 0
    with open(path, "rb") as f:
        for turn_index, raw in enumerate(f):
            length = len(raw)
            line_offset = offset
            offset += length
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            t = obj.get("type")
            msg = obj.get("message") or {}
            if t == "user" and isinstance(msg.get("content"), str):
                c = _mk(obj, project, "user", msg["content"], line_offset, length, turn_index)
                c.file_path = path
                chunks.append(c)
            elif t == "assistant" and isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "")
                        if not text.strip():
                            continue
                        c = _mk(obj, project, "assistant", text, line_offset, length, turn_index)
                        c.file_path = path
                        chunks.append(c)
    return chunks
