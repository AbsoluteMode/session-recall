import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "session-recall"
DB_PATH = DATA_DIR / "index.db"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

EMBED_MODEL = "voyage-4-large"
EMBED_DIM = 1024
RERANK_MODEL = "rerank-2.5"
