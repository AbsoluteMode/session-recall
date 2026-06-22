# Session Recall v1 — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Локальный инструмент, индексирующий историю сессий Claude Code и дающий агенту on-demand семантический recall (`recall_search`) + курсор в детали (`expand_around` / `step` / `grep`) через MCP-сервер.

**Architecture:** Конвейер `extract → embed → store → retrieve`. Поверхность сессий (промпты юзера + текстовые ответы ассистента) эмбеддится Voyage `voyage-4-large` в `sqlite-vec`; FTS5 над тем же текстом; offset-карта указывает в сырые `.jsonl` (не копируем). `recall_search` = вектор-KNN + FTS → union → Voyage `rerank-2.5` → top-k. Эмбеддер и реранкер — за интерфейсами (в тестах фейки, Voyage не дёргаем).

**Tech Stack:** Python 3.11+, `sqlite-vec`, `voyageai`, `mcp` (FastMCP), `pytest`.

## Global Constraints

- **Leak-proof (жёстко):** данные/индекс/сырьё/ключи — НИКОГДА в репо. Индекс живёт в `~/.local/share/session-recall/index.db` (XDG), вне дерева. Тесты — только синтетические фикстуры в `tests/fixtures/`. `VOYAGE_API_KEY` — только из env.
- **Voyage никогда не вызывается в тестах.** Эмбеддер/реранкер инжектятся; в тестах — детерминированные фейки. Живые вызовы — отдельные тесты под маркером `live`, не в дефолтном прогоне.
- **Модели (проверены 2026-06-22, HTTP 200):** эмбеддинг `voyage-4-large` (dim **1024**); rerank `rerank-2.5`.
- **`sqlite-vec` pre-v1** → версия пиннится в `pyproject.toml`.
- **Инкрементальность:** переиндексируется только новое/изменённое (по `path → mtime+hash`).
- **Охват:** все проекты в `~/.claude/projects/` (поле `project` = сигнал, не фильтр по умолчанию).
- **Сырьё не копируем** — `byte_offset` указывает в исходные `.jsonl`.

---

### Task 1: Scaffold, config, data models

**Files:**
- Create: `pyproject.toml`
- Create: `src/session_recall/__init__.py`
- Create: `src/session_recall/config.py`
- Create: `src/session_recall/models.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `config.DATA_DIR: Path`, `config.DB_PATH: Path`, `config.CLAUDE_PROJECTS: Path`, `config.EMBED_MODEL="voyage-4-large"`, `config.EMBED_DIM=1024`, `config.RERANK_MODEL="rerank-2.5"`.
- Produces dataclasses: `Chunk(session_id:str, uuid:str, role:str, text:str, project:str, cwd:str, git_branch:str, ts:int, file_path:str, byte_offset:int, byte_len:int, turn_index:int, content_hash:str)`; `Anchor(session_id:str, uuid:str, role:str, snippet:str, score:float, project:str, when:int)`; `Turn(role:str, type:str, content:str, raw:dict)`.

- [ ] **Step 1: Write `pyproject.toml`**

```toml
[project]
name = "session-recall"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "sqlite-vec==0.1.9",
    "voyageai>=0.3.0",
    "mcp>=1.2.0",
]

[project.optional-dependencies]
dev = ["pytest>=8.0", "pytest-mock>=3.12"]

[project.scripts]
session-recall = "session_recall.cli:main"

[tool.pytest.ini_options]
markers = ["live: hits real Voyage API (needs VOYAGE_API_KEY); excluded by default"]
addopts = "-m 'not live'"

[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[tool.setuptools.packages.find]
where = ["src"]
```

- [ ] **Step 2: Write the failing test**

```python
# tests/test_config.py
from pathlib import Path
from session_recall import config
from session_recall.models import Chunk

def test_data_dir_outside_repo_under_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    import importlib; importlib.reload(config)
    assert config.DATA_DIR == tmp_path / "session-recall"
    assert config.DB_PATH == tmp_path / "session-recall" / "index.db"

def test_model_constants():
    assert config.EMBED_MODEL == "voyage-4-large"
    assert config.EMBED_DIM == 1024
    assert config.RERANK_MODEL == "rerank-2.5"

def test_chunk_dataclass():
    c = Chunk(session_id="s", uuid="u", role="user", text="hi", project="p",
              cwd="/c", git_branch="b", ts=1, file_path="/f.jsonl",
              byte_offset=0, byte_len=10, turn_index=0, content_hash="h")
    assert c.role == "user" and c.byte_len == 10
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pip install -e ".[dev]" && pytest tests/test_config.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.config`)

- [ ] **Step 4: Write `config.py` and `models.py`**

```python
# src/session_recall/__init__.py
```

```python
# src/session_recall/config.py
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "session-recall"
DB_PATH = DATA_DIR / "index.db"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

EMBED_MODEL = "voyage-4-large"
EMBED_DIM = 1024
RERANK_MODEL = "rerank-2.5"
```

```python
# src/session_recall/models.py
from dataclasses import dataclass

@dataclass
class Chunk:
    session_id: str
    uuid: str
    role: str
    text: str
    project: str
    cwd: str
    git_branch: str
    ts: int
    file_path: str
    byte_offset: int
    byte_len: int
    turn_index: int
    content_hash: str

@dataclass
class Anchor:
    session_id: str
    uuid: str
    role: str
    snippet: str
    score: float
    project: str
    when: int

@dataclass
class Turn:
    role: str
    type: str
    content: str
    raw: dict
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_config.py -v`
Expected: PASS (3 passed)

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml src/session_recall/__init__.py src/session_recall/config.py src/session_recall/models.py tests/test_config.py
git commit -m "feat: scaffold, config (XDG paths, model constants), data models"
```

---

### Task 2: Extract — surface classifier + byte offsets

**Files:**
- Create: `src/session_recall/extract.py`
- Create: `tests/fixtures/session_a.jsonl`
- Test: `tests/test_extract.py`

**Interfaces:**
- Consumes: `models.Chunk`.
- Produces: `extract.extract_file(path: str, project: str) -> list[Chunk]`. Classification rule: `type=="user"` & `message.content` is `str` → surface chunk (role `user`); `type=="assistant"` → one surface chunk per `text` block in `message.content`; everything else (user-with-list/`tool_result`, `thinking`, `tool_use`, service types) → skipped. `byte_offset`/`byte_len` mark the source line in the file; `turn_index` = line ordinal; `content_hash = sha256(text)`.

- [ ] **Step 1: Write synthetic fixture**

```
# tests/fixtures/session_a.jsonl  (each line is one JSON object)
{"type":"user","uuid":"u1","sessionId":"sa","timestamp":"2026-06-01T10:00:00Z","cwd":"/proj","gitBranch":"main","message":{"role":"user","content":"how do we cache embeddings"}}
{"type":"assistant","uuid":"a1","sessionId":"sa","timestamp":"2026-06-01T10:00:05Z","cwd":"/proj","gitBranch":"main","message":{"role":"assistant","content":[{"type":"thinking","thinking":"secret reasoning"},{"type":"text","text":"We cache via an on-disk store."}]}}
{"type":"user","uuid":"u2","sessionId":"sa","timestamp":"2026-06-01T10:00:06Z","cwd":"/proj","gitBranch":"main","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","content":"tool output not human"}]}}
{"type":"queue-operation","uuid":"q1","sessionId":"sa"}
```

- [ ] **Step 2: Write the failing test**

```python
# tests/test_extract.py
from session_recall.extract import extract_file

FIX = "tests/fixtures/session_a.jsonl"

def test_extracts_only_surface():
    chunks = extract_file(FIX, project="proj")
    texts = [(c.role, c.text) for c in chunks]
    assert ("user", "how do we cache embeddings") in texts
    assert ("assistant", "We cache via an on-disk store.") in texts
    # excluded: tool_result-as-user, thinking, queue-operation
    assert len(chunks) == 2
    assert all("secret reasoning" not in c.text for c in chunks)
    assert all("tool output not human" not in c.text for c in chunks)

def test_offsets_roundtrip_to_source_line():
    chunks = extract_file(FIX, project="proj")
    import json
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
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/test_extract.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.extract`)

- [ ] **Step 4: Write `extract.py`**

```python
# src/session_recall/extract.py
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
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_extract.py -v`
Expected: PASS (3 passed)

- [ ] **Step 6: Commit**

```bash
git add src/session_recall/extract.py tests/test_extract.py tests/fixtures/session_a.jsonl
git commit -m "feat: extract surface chunks (user prompts + assistant text) with byte offsets"
```

---

### Task 3: Store — SQLite + sqlite-vec + FTS5 (insert, KNN, FTS, raw read)

**Files:**
- Create: `src/session_recall/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: `models.Chunk`, `config.DB_PATH`, `config.EMBED_DIM`.
- Produces: class `Store`:
  - `Store(db_path: Path)` — opens conn, loads sqlite-vec, creates schema if absent.
  - `add(chunk: Chunk, embedding: list[float]) -> int` — inserts into `chunks` + `vec_chunks` + `fts_chunks`; returns chunk row id.
  - `knn(query_vec: list[float], n: int) -> list[tuple[int, float]]` — `[(chunk_id, distance)]`.
  - `fts(query: str, n: int) -> list[int]` — `[chunk_id]`.
  - `get_chunk(chunk_id: int) -> Chunk`.
  - `mark_indexed(path: str, sig: str)` / `is_indexed(path: str, sig: str) -> bool`.
  - `close()`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_store.py
from session_recall.store import Store
from session_recall.models import Chunk

def _chunk(uuid, text):
    return Chunk(session_id="s", uuid=uuid, role="user", text=text, project="p",
                 cwd="/c", git_branch="b", ts=1, file_path="/f.jsonl",
                 byte_offset=0, byte_len=5, turn_index=0, content_hash=uuid)

def test_add_and_knn(tmp_path):
    s = Store(tmp_path / "t.db")
    a = s.add(_chunk("u1", "alpha"), [1.0] + [0.0] * 1023)
    b = s.add(_chunk("u2", "beta"), [0.0, 1.0] + [0.0] * 1022)
    hits = s.knn([1.0] + [0.0] * 1023, n=2)
    assert hits[0][0] == a  # nearest is u1
    s.close()

def test_fts_and_get_chunk(tmp_path):
    s = Store(tmp_path / "t.db")
    cid = s.add(_chunk("u1", "embedding cache strategy"), [0.0] * 1024)
    assert s.fts("embedding", n=5) == [cid]
    assert s.get_chunk(cid).uuid == "u1"
    s.close()

def test_indexed_marker(tmp_path):
    s = Store(tmp_path / "t.db")
    assert not s.is_indexed("/f.jsonl", "sig1")
    s.mark_indexed("/f.jsonl", "sig1")
    assert s.is_indexed("/f.jsonl", "sig1")
    assert not s.is_indexed("/f.jsonl", "sig2")  # changed signature
    s.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_store.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.store`)

- [ ] **Step 3: Write `store.py`**

```python
# src/session_recall/store.py
import sqlite3
from pathlib import Path
import sqlite_vec
from .config import EMBED_DIM
from .models import Chunk

_COLS = ["session_id", "uuid", "role", "text", "project", "cwd",
         "git_branch", "ts", "file_path", "byte_offset", "byte_len",
         "turn_index", "content_hash"]

class Store:
    def __init__(self, db_path: Path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db_path))
        self.db.enable_load_extension(True)
        sqlite_vec.load(self.db)
        self.db.enable_load_extension(False)
        self._schema()

    def _schema(self):
        self.db.execute(f"""CREATE TABLE IF NOT EXISTS chunks(
            id INTEGER PRIMARY KEY, {', '.join(c + ' TEXT' for c in _COLS)})""")
        self.db.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0("
            f"chunk_id INTEGER PRIMARY KEY, embedding FLOAT[{EMBED_DIM}])")
        self.db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fts_chunks USING fts5(text, chunk_id UNINDEXED)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS indexed_files(path TEXT PRIMARY KEY, sig TEXT)")
        self.db.commit()

    def add(self, chunk: Chunk, embedding: list[float]) -> int:
        vals = [getattr(chunk, c) for c in _COLS]
        cur = self.db.execute(
            f"INSERT INTO chunks({', '.join(_COLS)}) VALUES ({', '.join('?' * len(_COLS))})", vals)
        cid = cur.lastrowid
        self.db.execute("INSERT INTO vec_chunks(chunk_id, embedding) VALUES (?, ?)",
                        (cid, sqlite_vec.serialize_float32(embedding)))
        self.db.execute("INSERT INTO fts_chunks(text, chunk_id) VALUES (?, ?)", (chunk.text, cid))
        self.db.commit()
        return cid

    def knn(self, query_vec: list[float], n: int) -> list[tuple[int, float]]:
        rows = self.db.execute(
            "SELECT chunk_id, distance FROM vec_chunks "
            "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
            (sqlite_vec.serialize_float32(query_vec), n)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def fts(self, query: str, n: int) -> list[int]:
        safe = '"' + query.replace('"', '""') + '"'
        rows = self.db.execute(
            "SELECT chunk_id FROM fts_chunks WHERE fts_chunks MATCH ? LIMIT ?",
            (safe, n)).fetchall()
        return [r[0] for r in rows]

    def get_chunk(self, chunk_id: int) -> Chunk:
        row = self.db.execute(
            f"SELECT {', '.join(_COLS)} FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        data = dict(zip(_COLS, row))
        for k in ("ts", "byte_offset", "byte_len", "turn_index"):
            data[k] = int(data[k])
        return Chunk(**data)

    def mark_indexed(self, path: str, sig: str):
        self.db.execute(
            "INSERT INTO indexed_files(path, sig) VALUES (?, ?) "
            "ON CONFLICT(path) DO UPDATE SET sig = excluded.sig", (path, sig))
        self.db.commit()

    def is_indexed(self, path: str, sig: str) -> bool:
        row = self.db.execute("SELECT sig FROM indexed_files WHERE path = ?", (path,)).fetchone()
        return row is not None and row[0] == sig

    def close(self):
        self.db.close()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_store.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git add src/session_recall/store.py tests/test_store.py
git commit -m "feat: SQLite store with sqlite-vec KNN, FTS5, raw chunk + indexed-file tracking"
```

---

### Task 4: Embed — interface + Voyage + Fake

**Files:**
- Create: `src/session_recall/embed.py`
- Test: `tests/test_embed.py`

**Interfaces:**
- Consumes: `config.EMBED_MODEL`, `config.EMBED_DIM`.
- Produces: `Embedder` protocol with `embed_documents(texts: list[str]) -> list[list[float]]` and `embed_query(text: str) -> list[float]`; `VoyageEmbedder()` (real, reads `VOYAGE_API_KEY`); `FakeEmbedder(dim=1024)` (deterministic from text hash).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_embed.py
from session_recall.embed import FakeEmbedder
from session_recall.config import EMBED_DIM

def test_fake_is_deterministic_and_right_dim():
    e = FakeEmbedder()
    v1 = e.embed_query("hello")
    v2 = e.embed_query("hello")
    assert v1 == v2 and len(v1) == EMBED_DIM
    assert e.embed_query("world") != v1

def test_fake_documents_batch():
    e = FakeEmbedder()
    vecs = e.embed_documents(["a", "b"])
    assert len(vecs) == 2 and len(vecs[0]) == EMBED_DIM
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_embed.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.embed`)

- [ ] **Step 3: Write `embed.py`**

```python
# src/session_recall/embed.py
import hashlib
import math
from typing import Protocol
from .config import EMBED_MODEL, EMBED_DIM

class Embedder(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...

class FakeEmbedder:
    """Deterministic pseudo-embeddings from text hash. No network."""
    def __init__(self, dim: int = EMBED_DIM):
        self.dim = dim

    def _vec(self, text: str) -> list[float]:
        h = hashlib.sha256(text.encode("utf-8")).digest()
        seed = int.from_bytes(h[:8], "big")
        vals = []
        for i in range(self.dim):
            seed = (seed * 6364136223846793005 + 1442695040888963407) & ((1 << 64) - 1)
            vals.append((seed >> 11) / float(1 << 53) * 2 - 1)
        norm = math.sqrt(sum(v * v for v in vals)) or 1.0
        return [v / norm for v in vals]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)

class VoyageEmbedder:
    """Real Voyage embedder. Reads VOYAGE_API_KEY from env."""
    def __init__(self, model: str = EMBED_MODEL):
        import voyageai
        self.client = voyageai.Client()
        self.model = model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 128):
            batch = texts[i:i + 128]
            out.extend(self.client.embed(batch, model=self.model, input_type="document").embeddings)
        return out

    def embed_query(self, text: str) -> list[float]:
        return self.client.embed([text], model=self.model, input_type="query").embeddings[0]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_embed.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
git add src/session_recall/embed.py tests/test_embed.py
git commit -m "feat: embedder interface with Voyage (voyage-4-large) and deterministic fake"
```

---

### Task 5: Rerank — interface + Voyage + Fake

**Files:**
- Create: `src/session_recall/rerank.py`
- Test: `tests/test_rerank.py`

**Interfaces:**
- Consumes: `config.RERANK_MODEL`.
- Produces: `Reranker` protocol with `rerank(query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]` returning `[(original_index, score)]` sorted desc; `VoyageReranker()`; `FakeReranker()` (scores by lexical overlap — deterministic, no network).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_rerank.py
from session_recall.rerank import FakeReranker

def test_fake_ranks_by_overlap():
    r = FakeReranker()
    docs = ["totally unrelated text", "resilient drop delivery design", "drop delivery"]
    ranked = r.rerank("how does drop delivery work", docs, top_k=2)
    assert len(ranked) == 2
    # docs containing query terms rank above the unrelated one
    assert ranked[0][0] in (1, 2)
    assert all(idx != 0 for idx, _ in ranked) or ranked[-1][0] == 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_rerank.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.rerank`)

- [ ] **Step 3: Write `rerank.py`**

```python
# src/session_recall/rerank.py
from typing import Protocol
from .config import RERANK_MODEL

class Reranker(Protocol):
    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]: ...

class FakeReranker:
    """Deterministic lexical-overlap scorer. No network."""
    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        q = set(query.lower().split())
        scored = []
        for i, d in enumerate(documents):
            words = d.lower().split()
            overlap = sum(1 for w in words if w in q)
            score = overlap / (len(words) or 1)
            scored.append((i, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

class VoyageReranker:
    def __init__(self, model: str = RERANK_MODEL):
        import voyageai
        self.client = voyageai.Client()
        self.model = model

    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        if not documents:
            return []
        res = self.client.rerank(query, documents, model=self.model, top_k=top_k)
        return [(r.index, r.relevance_score) for r in res.results]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_rerank.py -v`
Expected: PASS (1 passed)

- [ ] **Step 5: Commit**

```bash
git add src/session_recall/rerank.py tests/test_rerank.py
git commit -m "feat: reranker interface with Voyage (rerank-2.5) and deterministic fake"
```

---

### Task 6: Index orchestration (incremental)

**Files:**
- Create: `src/session_recall/index.py`
- Test: `tests/test_index.py`

**Interfaces:**
- Consumes: `extract.extract_file`, `store.Store`, `embed.Embedder`, `config.CLAUDE_PROJECTS`.
- Produces: `index_corpus(store: Store, embedder: Embedder, projects_dir: Path) -> int` (returns # new chunks indexed); `_file_sig(path) -> str` (mtime+size signature for incremental skip); `_project_name(project_dir: Path) -> str`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_index.py
import shutil
from pathlib import Path
from session_recall.store import Store
from session_recall.embed import FakeEmbedder
from session_recall.index import index_corpus

def _corpus(tmp_path) -> Path:
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    return tmp_path / "projects"

def test_index_then_incremental_noop(tmp_path):
    projects = _corpus(tmp_path)
    store = Store(tmp_path / "i.db")
    emb = FakeEmbedder()
    first = index_corpus(store, emb, projects)
    assert first == 2  # 2 surface chunks in fixture
    second = index_corpus(store, emb, projects)
    assert second == 0  # nothing changed -> no re-embed
    store.close()

def test_changed_file_reindexes(tmp_path):
    projects = _corpus(tmp_path)
    store = Store(tmp_path / "i.db")
    emb = FakeEmbedder()
    index_corpus(store, emb, projects)
    f = projects / "-Users-me-proj" / "session_a.jsonl"
    with open(f, "a") as fh:
        fh.write('{"type":"user","uuid":"u9","sessionId":"sa","message":{"role":"user","content":"new line"}}\n')
    added = index_corpus(store, emb, projects)
    assert added == 3  # whole file re-extracted after change (3 surface chunks now)
    store.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_index.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.index`)

- [ ] **Step 3: Write `index.py`**

```python
# src/session_recall/index.py
from pathlib import Path
from .extract import extract_file
from .store import Store
from .embed import Embedder

def _file_sig(path: Path) -> str:
    st = path.stat()
    return f"{int(st.st_mtime)}:{st.st_size}"

def _project_name(project_dir: Path) -> str:
    # "-Users-me-proj" -> "proj" (last path segment of the decoded dir)
    return project_dir.name.lstrip("-").split("-")[-1]

def index_corpus(store: Store, embedder: Embedder, projects_dir: Path) -> int:
    new_count = 0
    for project_dir in sorted(Path(projects_dir).iterdir()):
        if not project_dir.is_dir():
            continue
        project = _project_name(project_dir)
        for jsonl in sorted(project_dir.glob("*.jsonl")):
            sig = _file_sig(jsonl)
            if store.is_indexed(str(jsonl), sig):
                continue
            chunks = extract_file(str(jsonl), project=project)
            if chunks:
                vectors = embedder.embed_documents([c.text for c in chunks])
                for chunk, vec in zip(chunks, vectors):
                    store.add(chunk, vec)
                new_count += len(chunks)
            store.mark_indexed(str(jsonl), sig)
    return new_count
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_index.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
git add src/session_recall/index.py tests/test_index.py
git commit -m "feat: incremental corpus indexing (skip unchanged files by mtime+size sig)"
```

---

### Task 7: Retrieve — recall_search, expand_around, step, grep

**Files:**
- Create: `src/session_recall/retrieve.py`
- Test: `tests/test_retrieve.py`

**Interfaces:**
- Consumes: `store.Store`, `embed.Embedder`, `rerank.Reranker`, `models.Anchor`, `models.Turn`.
- Produces: class `Recall(store, embedder, reranker)`:
  - `recall_search(query: str, k: int = 10, candidates: int = 100) -> list[Anchor]` — KNN + FTS → union chunk_ids → rerank their texts → top-k Anchors.
  - `expand_around(session_id: str, uuid: str, before: int = 2, after: int = 2) -> list[Turn]` — read raw `.jsonl` lines around the anchor turn by `turn_index`.
  - `step(session_id: str, uuid: str, direction: str, count: int = 1) -> list[Turn]`.
  - `grep(pattern: str, session_id: str | None = None) -> list[Anchor]` — on-demand substring scan of raw `.jsonl` (no index).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_retrieve.py
import shutil
from pathlib import Path
from session_recall.store import Store
from session_recall.embed import FakeEmbedder
from session_recall.rerank import FakeReranker
from session_recall.index import index_corpus
from session_recall.retrieve import Recall

def _built(tmp_path):
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    store = Store(tmp_path / "r.db")
    emb = FakeEmbedder()
    index_corpus(store, emb, tmp_path / "projects")
    return Recall(store, emb, FakeReranker())

def test_recall_search_finds_relevant(tmp_path):
    r = _built(tmp_path)
    hits = r.recall_search("cache embeddings", k=2)
    assert hits and hits[0].text_or_snippet_contains("cache") if hasattr(hits[0], "text_or_snippet_contains") else "cache" in hits[0].snippet

def test_expand_around_returns_raw_turn(tmp_path):
    r = _built(tmp_path)
    hits = r.recall_search("cache embeddings", k=1)
    turns = r.expand_around(hits[0].session_id, hits[0].uuid, before=1, after=1)
    # the assistant turn under the hood includes the thinking block excluded from the index
    assert any("secret reasoning" in t.content or t.type == "thinking" for t in turns)

def test_grep_scans_raw(tmp_path):
    r = _built(tmp_path)
    hits = r.grep("tool output not human")  # only existed under the hood
    assert hits and hits[0].session_id == "sa"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_retrieve.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.retrieve`)

- [ ] **Step 3: Write `retrieve.py`**

```python
# src/session_recall/retrieve.py
import json
from pathlib import Path
from .store import Store
from .embed import Embedder
from .rerank import Reranker
from .models import Anchor, Turn

def _snippet(text: str, n: int = 200) -> str:
    return text[:n] + ("…" if len(text) > n else "")

class Recall:
    def __init__(self, store: Store, embedder: Embedder, reranker: Reranker):
        self.store = store
        self.embedder = embedder
        self.reranker = reranker

    def recall_search(self, query: str, k: int = 10, candidates: int = 100) -> list[Anchor]:
        ids: list[int] = []
        try:
            qv = self.embedder.embed_query(query)
            ids = [cid for cid, _ in self.store.knn(qv, candidates)]
        except Exception:
            pass  # degrade to FTS-only if embedding fails
        for cid in self.store.fts(query, candidates):
            if cid not in ids:
                ids.append(cid)
        if not ids:
            return []
        chunks = [self.store.get_chunk(cid) for cid in ids]
        ranked = self.reranker.rerank(query, [c.text for c in chunks], top_k=k)
        out = []
        for orig_idx, score in ranked:
            c = chunks[orig_idx]
            out.append(Anchor(session_id=c.session_id, uuid=c.uuid, role=c.role,
                              snippet=_snippet(c.text), score=score, project=c.project, when=c.ts))
        return out

    def _read_turns(self, file_path: str) -> list[dict]:
        turns = []
        with open(file_path, "rb") as f:
            for raw in f:
                try:
                    turns.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
        return turns

    def _file_for(self, session_id: str) -> str:
        row = self.store.db.execute(
            "SELECT file_path FROM chunks WHERE session_id = ? LIMIT 1", (session_id,)).fetchone()
        if not row:
            raise KeyError(session_id)
        return row[0]

    def _as_turn(self, obj: dict) -> Turn:
        msg = obj.get("message") or {}
        content = msg.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        return Turn(role=msg.get("role", ""), type=obj.get("type", ""), content=text or "", raw=obj)

    def expand_around(self, session_id: str, uuid: str, before: int = 2, after: int = 2) -> list[Turn]:
        objs = self._read_turns(self._file_for(session_id))
        idx = next((i for i, o in enumerate(objs) if o.get("uuid") == uuid), None)
        if idx is None:
            return []
        lo, hi = max(0, idx - before), min(len(objs), idx + after + 1)
        return [self._as_turn(o) for o in objs[lo:hi]]

    def step(self, session_id: str, uuid: str, direction: str, count: int = 1) -> list[Turn]:
        objs = self._read_turns(self._file_for(session_id))
        idx = next((i for i, o in enumerate(objs) if o.get("uuid") == uuid), None)
        if idx is None:
            return []
        target = idx + count if direction == "next" else idx - count
        if 0 <= target < len(objs):
            return [self._as_turn(objs[target])]
        return []

    def grep(self, pattern: str, session_id: str | None = None) -> list[Anchor]:
        rows = self.store.db.execute(
            "SELECT DISTINCT session_id, file_path, project FROM chunks"
            + (" WHERE session_id = ?" if session_id else ""),
            (session_id,) if session_id else ()).fetchall()
        hits: list[Anchor] = []
        for sid, path, project in rows:
            for o in self._read_turns(path):
                blob = json.dumps(o, ensure_ascii=False)
                if pattern in blob:
                    hits.append(Anchor(session_id=sid, uuid=o.get("uuid", ""), role=o.get("type", ""),
                                       snippet=_snippet(blob), score=1.0, project=project,
                                       when=0))
        return hits
```

Note for the test: `Anchor` has no `text_or_snippet_contains`; the test's `hasattr` guard falls through to the `"cache" in hits[0].snippet` branch, which is the real assertion.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_retrieve.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git add src/session_recall/retrieve.py tests/test_retrieve.py
git commit -m "feat: retrieval — recall_search (KNN+FTS+rerank), expand_around, step, grep"
```

---

### Task 8: MCP server

**Files:**
- Create: `src/session_recall/server.py`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `Recall`, `Store`, `VoyageEmbedder`, `VoyageReranker`, `config.DB_PATH`.
- Produces: `build_recall() -> Recall` (wires real Voyage + store at `config.DB_PATH`); FastMCP app `mcp` exposing tools `recall_search`, `expand_around`, `step`, `grep` that delegate to a module-level `Recall`; `main()` entry that runs the server.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_server.py
import shutil
from pathlib import Path
from session_recall.store import Store
from session_recall.embed import FakeEmbedder
from session_recall.rerank import FakeReranker
from session_recall.index import index_corpus
from session_recall.retrieve import Recall
import session_recall.server as server

def test_tool_functions_delegate(tmp_path, monkeypatch):
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    store = Store(tmp_path / "s.db")
    index_corpus(store, FakeEmbedder(), tmp_path / "projects")
    monkeypatch.setattr(server, "_recall", Recall(store, FakeEmbedder(), FakeReranker()))
    out = server.recall_search("cache embeddings", k=1)
    assert out and "cache" in out[0]["snippet"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_server.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.server`)

- [ ] **Step 3: Write `server.py`**

```python
# src/session_recall/server.py
from dataclasses import asdict
from mcp.server.fastmcp import FastMCP
from .config import DB_PATH
from .store import Store
from .embed import VoyageEmbedder
from .rerank import VoyageReranker
from .retrieve import Recall

mcp = FastMCP("session-recall")
_recall: Recall | None = None

def build_recall() -> Recall:
    return Recall(Store(DB_PATH), VoyageEmbedder(), VoyageReranker())

def _r() -> Recall:
    global _recall
    if _recall is None:
        _recall = build_recall()
    return _recall

@mcp.tool()
def recall_search(query: str, k: int = 10) -> list[dict]:
    """Semantically search past Claude Code sessions. Returns ranked anchors."""
    return [asdict(a) for a in _r().recall_search(query, k=k)]

@mcp.tool()
def expand_around(session_id: str, uuid: str, before: int = 2, after: int = 2) -> list[dict]:
    """Return the raw turns around an anchor (tool calls, outputs, thinking)."""
    return [asdict(t) for t in _r().expand_around(session_id, uuid, before, after)]

@mcp.tool()
def step(session_id: str, uuid: str, direction: str, count: int = 1) -> list[dict]:
    """Walk to an adjacent turn ('next' or 'prev')."""
    return [asdict(t) for t in _r().step(session_id, uuid, direction, count)]

@mcp.tool()
def grep(pattern: str, session_id: str | None = None) -> list[dict]:
    """On-demand substring scan over raw session transcripts."""
    return [asdict(a) for a in _r().grep(pattern, session_id)]

def main():
    mcp.run()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_server.py -v`
Expected: PASS (1 passed)

- [ ] **Step 5: Commit**

```bash
git add src/session_recall/server.py tests/test_server.py
git commit -m "feat: MCP server exposing recall_search, expand_around, step, grep"
```

---

### Task 9: CLI (build index) + live smoke test

**Files:**
- Create: `src/session_recall/cli.py`
- Test: `tests/test_cli.py`
- Test: `tests/test_live_voyage.py`

**Interfaces:**
- Consumes: `build_recall`, `index_corpus`, `Store`, `VoyageEmbedder`, `config`.
- Produces: `main()` — argparse CLI: `session-recall index` (build/update index over `config.CLAUDE_PROJECTS`), `session-recall search "<q>"` (print anchors).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_cli.py
import shutil
from session_recall import cli, config
from session_recall.embed import FakeEmbedder

def test_cli_index_then_search(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    monkeypatch.setattr(config, "CLAUDE_PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "cli.db")
    monkeypatch.setattr(cli, "make_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(cli, "make_reranker", lambda: __import__("session_recall.rerank", fromlist=["FakeReranker"]).FakeReranker())
    cli.main(["index"])
    cli.main(["search", "cache embeddings"])
    out = capsys.readouterr().out
    assert "cache" in out
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_cli.py -v`
Expected: FAIL (`ModuleNotFoundError: session_recall.cli`)

- [ ] **Step 3: Write `cli.py`**

```python
# src/session_recall/cli.py
import argparse
from . import config
from .store import Store
from .embed import VoyageEmbedder
from .rerank import VoyageReranker
from .index import index_corpus
from .retrieve import Recall

def make_embedder():
    return VoyageEmbedder()

def make_reranker():
    return VoyageReranker()

def main(argv=None):
    parser = argparse.ArgumentParser(prog="session-recall")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("index")
    sp = sub.add_parser("search")
    sp.add_argument("query")
    sp.add_argument("-k", type=int, default=10)
    args = parser.parse_args(argv)

    store = Store(config.DB_PATH)
    if args.cmd == "index":
        n = index_corpus(store, make_embedder(), config.CLAUDE_PROJECTS)
        print(f"indexed {n} new chunks")
    elif args.cmd == "search":
        recall = Recall(store, make_embedder(), make_reranker())
        for a in recall.recall_search(args.query, k=args.k):
            print(f"[{a.score:.3f}] {a.project} {a.session_id} {a.role}: {a.snippet}")
    store.close()
```

- [ ] **Step 4: Write the live smoke test (opt-in, not in default run)**

```python
# tests/test_live_voyage.py
import os
import pytest
from session_recall.embed import VoyageEmbedder
from session_recall.rerank import VoyageReranker
from session_recall.config import EMBED_DIM

@pytest.mark.live
@pytest.mark.skipif(not os.environ.get("VOYAGE_API_KEY"), reason="no key")
def test_voyage_embed_and_rerank_live():
    v = VoyageEmbedder().embed_query("hello world")
    assert len(v) == EMBED_DIM
    ranked = VoyageReranker().rerank("drop delivery", ["drop delivery design", "pasta recipe"], top_k=1)
    assert ranked[0][0] == 0
```

- [ ] **Step 5: Run tests to verify CLI passes (live excluded by default)**

Run: `pytest tests/test_cli.py -v`
Expected: PASS (1 passed). Live test is skipped (`-m 'not live'` from pyproject).

- [ ] **Step 6: Commit**

```bash
git add src/session_recall/cli.py tests/test_cli.py tests/test_live_voyage.py
git commit -m "feat: CLI (index/search) + opt-in live Voyage smoke test"
```

- [ ] **Step 7: Manual live verification (operator, once)**

```bash
export VOYAGE_API_KEY=$(doppler secrets get VOYAGE_API_KEY --project sidekey --config dev --plain)
pytest -m live tests/test_live_voyage.py -v   # confirms real Voyage wiring
session-recall index                          # build real index over ~/.claude/projects
session-recall search "resilient drop delivery"
```
Expected: live test PASS; `index` prints a chunk count; `search` returns relevant anchors from real history.

---

## Self-Review

**1. Spec coverage:**
- 3-layer data model → Task 3 (vec_chunks + fts_chunks + chunks/offsets). ✓
- Surface filter (user-string / assistant-text only) → Task 2. ✓
- Incremental indexing → Task 6. ✓
- recall_search = KNN+FTS+rerank → Task 7. ✓
- expand_around / step / grep → Task 7. ✓
- Voyage embed voyage-4-large + rerank-2.5, behind interface, fake in tests → Tasks 4, 5; live opt-in → Task 9. ✓
- MCP server → Task 8. ✓
- Leak-proof (XDG data dir, key via env, synthetic fixtures, no Voyage in default tests) → config Task 1, fixtures Task 2, `-m 'not live'` Task 1. ✓
- Degradation (embedding fails → FTS-only) → Task 7 `recall_search` try/except. ✓
- v2 items (ambient hook, decay/prune) → intentionally out of v1 scope. ✓

**2. Placeholder scan:** No TBD/TODO; every code step has complete code. ✓

**3. Type consistency:** `Chunk`/`Anchor`/`Turn` fields used consistently across Tasks 1–9; `knn` returns `list[tuple[int,float]]`, `fts` returns `list[int]`, `rerank` returns `list[tuple[int,float]]` — consumed exactly as produced in Task 7. ✓

**Note on FTS5 `MATCH` (Task 3):** query is wrapped as a quoted FTS5 string to avoid syntax errors on punctuation; multi-word queries match as a phrase. If phrase matching proves too strict in real use, switch to OR-joined terms — out of v1 scope, flagged for tuning.
