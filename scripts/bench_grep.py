#!/usr/bin/env python3
"""Reproducible benchmark for Recall.grep on a >=1 GB synthetic multi-source corpus.

Generates a synthetic archive of thousands of Claude Code, Codex, and Antigravity
JSONL transcripts (>=1 GB total) with a realistic SQLite index, then runs six
representative grep queries and prints a markdown timing table.

Usage:
    PYTHONPATH=src /path/to/python scripts/bench_grep.py [--dir /tmp/sr-bench] [--target-mb 1050]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import time
import uuid as uuid_mod
from pathlib import Path

from session_recall import config
from session_recall.embed import FakeEmbedder
from session_recall.models import Chunk
from session_recall.retrieve import Recall
from session_recall.store import Store

# Benchmark queries covering all required regimes:
QUERIES: list[tuple[str, str, int]] = [
    ("редкая в одном старом файле", "RARE_OLD_NEEDLE_7f3a9c", 20),
    ("частая во многих файлах (limit=20)", "COMMON_DEPLOY_TOKEN_v2", 20),
    ("кириллица (UTF-8 + \\uXXXX)", "конфигурация_хаба_42", 20),
    ("только в результате инструмента", "TOOL_ONLY_EXIT_CODE_137", 20),
    ("нигде нет (худший случай)", "NONEXISTENT_SENTINEL_99999", 20),
    ("свежая строка в новых файлах", "CONSENT_VERSION_2026_12", 20),
]

_FILLER_ASCII = (
    "Investigating request pipeline throughput, sqlite page cache hit ratio, "
    "worker thread pool contention, and incremental transcript ingestion logs. "
    "No anomalies observed in batch processing step; continuing normal trace. "
) * 8

_FILLER_ANSI = (
    "\x1b[32mPASS\x1b[0m src/worker/pipeline.py::test_batch_commit "
    "\x1b[33mWARN\x1b[0m latency=14ms queue_depth=3 "
) * 10

_FILLER_RU = (
    "Проверка состояния индекса, синхронизация журналов сессий и разбор ответов "
    "инструментов на тестовом стенде без обращения к внешним сервисам. "
) * 6

_FAKE_SIG = "ErwTCmMIDhgCKkBn13Tkjy" * 40


def _iso(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _write_claude_file(
    path: Path, sid: str, cwd: str, base_ts: int, turns: int,
    *, ensure_ascii: bool, injections: list[tuple[str, str]],
) -> tuple[str, str]:
    """Write a realistic Claude Code JSONL file; return (first_uuid, first_text)."""
    lines: list[str] = []
    first_uuid = f"{sid}-u0"
    first_text = f"Session {sid}: review pipeline config and check metrics."
    inj_map = dict(injections)

    for i in range(turns):
        ts_str = _iso(base_ts + i * 15)
        u_text = first_text if i == 0 else f"Follow-up turn {i}: {_FILLER_ASCII}"
        if f"user:{i}" in inj_map:
            u_text = f"{u_text} {inj_map[f'user:{i}']}"
        lines.append(json.dumps({
            "type": "user",
            "uuid": f"{sid}-u{i}",
            "sessionId": sid,
            "cwd": cwd,
            "gitBranch": "main",
            "timestamp": ts_str,
            "message": {"role": "user", "content": u_text},
        }, ensure_ascii=ensure_ascii))

        # Assistant turn with thinking signature + tool_use
        a_text = f"Step {i} analysis: {_FILLER_RU if i % 3 == 0 else _FILLER_ASCII}"
        if f"assistant:{i}" in inj_map:
            a_text = f"{a_text} {inj_map[f'assistant:{i}']}"
        lines.append(json.dumps({
            "type": "assistant",
            "uuid": f"{sid}-a{i}",
            "sessionId": sid,
            "cwd": cwd,
            "gitBranch": "main",
            "timestamp": _iso(base_ts + i * 15 + 5),
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Checking details.", "signature": _FAKE_SIG},
                    {"type": "text", "text": a_text},
                    {"type": "tool_use", "id": f"tu-{i}", "name": "Bash",
                     "input": {"command": f"pytest -q tests/test_mod_{i}.py"}},
                ],
            },
        }, ensure_ascii=ensure_ascii))

        # Tool-result-only user turn (filtered out from chunks, greppable only in raw)
        tool_out = _FILLER_ANSI if i % 2 == 0 else _FILLER_ASCII
        if f"tool:{i}" in inj_map:
            tool_out = f"{tool_out} {inj_map[f'tool:{i}']}"
        lines.append(json.dumps({
            "type": "user",
            "uuid": f"{sid}-t{i}",
            "sessionId": sid,
            "cwd": cwd,
            "gitBranch": "main",
            "timestamp": _iso(base_ts + i * 15 + 10),
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": f"tu-{i}", "content": tool_out},
                ],
            },
        }, ensure_ascii=ensure_ascii))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(path, (base_ts, base_ts))
    return first_uuid, first_text


def _write_codex_file(
    path: Path, sid: str, cwd: str, base_ts: int, turns: int,
    *, ensure_ascii: bool, injections: list[tuple[str, str]],
) -> tuple[str, str]:
    lines: list[str] = []
    inj_map = dict(injections)
    lines.append(json.dumps({
        "type": "session_meta",
        "timestamp": _iso(base_ts),
        "payload": {"id": sid, "cwd": cwd, "git": {"branch": "main"}},
    }, ensure_ascii=ensure_ascii))

    first_text = f"Codex task {sid}: inspect deployment manifest."
    first_offset = len(lines[0].encode("utf-8")) + 1

    for i in range(turns):
        ts_str = _iso(base_ts + i * 20)
        u_text = first_text if i == 0 else f"Iteration {i}: {_FILLER_ASCII}"
        if f"user:{i}" in inj_map:
            u_text = f"{u_text} {inj_map[f'user:{i}']}"
        lines.append(json.dumps({
            "type": "event_msg",
            "timestamp": ts_str,
            "payload": {"type": "user_message", "message": u_text},
        }, ensure_ascii=ensure_ascii))

        a_text = f"Checked {i}: {_FILLER_RU if i % 3 == 0 else _FILLER_ASCII}"
        if f"assistant:{i}" in inj_map:
            a_text = f"{a_text} {inj_map[f'assistant:{i}']}"
        lines.append(json.dumps({
            "type": "event_msg",
            "timestamp": _iso(base_ts + i * 20 + 5),
            "payload": {"type": "agent_message", "message": a_text},
        }, ensure_ascii=ensure_ascii))

        tool_out = _FILLER_ANSI if i % 2 == 0 else _FILLER_ASCII
        if f"tool:{i}" in inj_map:
            tool_out = f"{tool_out} {inj_map[f'tool:{i}']}"
        lines.append(json.dumps({
            "type": "response_item",
            "timestamp": _iso(base_ts + i * 20 + 10),
            "payload": {
                "type": "function_call_output",
                "call_id": f"call-{i}",
                "output": tool_out,
                "encrypted_content": _FAKE_SIG,
            },
        }, ensure_ascii=ensure_ascii))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(path, (base_ts, base_ts))
    return f"codex:{sid}:{first_offset}", first_text


def _write_antigravity_file(
    path: Path, sid: str, base_ts: int, turns: int,
    *, ensure_ascii: bool, injections: list[tuple[str, str]],
) -> tuple[str, str]:
    lines: list[str] = []
    inj_map = dict(injections)
    first_text = f"Antigravity task {sid}: verify migration checklist."

    for i in range(turns):
        ts_str = _iso(base_ts + i * 20)
        u_text = first_text if i == 0 else f"Prompt {i}: {_FILLER_ASCII}"
        if f"user:{i}" in inj_map:
            u_text = f"{u_text} {inj_map[f'user:{i}']}"
        lines.append(json.dumps({
            "step_index": i * 3,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": ts_str,
            "content": f"<USER_REQUEST>\n{u_text}\n</USER_REQUEST>",
        }, ensure_ascii=ensure_ascii))

        a_text = f"Response {i}: {_FILLER_RU if i % 3 == 0 else _FILLER_ASCII}"
        if f"assistant:{i}" in inj_map:
            a_text = f"{a_text} {inj_map[f'assistant:{i}']}"
        lines.append(json.dumps({
            "step_index": i * 3 + 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": _iso(base_ts + i * 20 + 5),
            "content": a_text,
            "tool_calls": [{"name": "run_command", "args": {"cmd": f"echo step-{i}"}}],
        }, ensure_ascii=ensure_ascii))

        tool_out = _FILLER_ANSI if i % 2 == 0 else _FILLER_ASCII
        if f"tool:{i}" in inj_map:
            tool_out = f"{tool_out} {inj_map[f'tool:{i}']}"
        lines.append(json.dumps({
            "step_index": i * 3 + 2,
            "source": "MODEL",
            "type": "GENERIC",
            "created_at": _iso(base_ts + i * 20 + 10),
            "content": tool_out,
        }, ensure_ascii=ensure_ascii))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(path, (base_ts, base_ts))
    return f"antigravity:{sid}:0", first_text


def build_corpus(root: Path, target_mb: int = 1050, num_files: int = 2400) -> dict:
    """Create a synthetic multi-source corpus of >= target_mb and an indexed SQLite DB."""
    marker = root / ".corpus_ready.json"
    if marker.exists():
        info = json.loads(marker.read_text(encoding="utf-8"))
        if info.get("target_mb") == target_mb and info.get("num_files") == num_files:
            return info

    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    db_path = root / "index.db"
    store = Store(db_path)
    # Use a fixed dummy vector matching config.EMBED_DIM; grep doesn't touch vec_chunks.
    zero_vec = [0.0] * config.EMBED_DIM
    zero_vec[0] = 1.0

    fp = config.embed_fingerprint()
    # Target bytes per file to reach target_mb across num_files
    target_bytes = target_mb * 1024 * 1024
    avg_bytes_per_file = target_bytes // num_files
    # Each turn is ~4.5 KB across 3 JSONL lines
    base_turns = max(4, avg_bytes_per_file // 4500)

    start_epoch = 1767225600  # 2026-01-01T00:00:00Z
    step_epoch = 180 * 86400 // max(1, num_files)
    projects = ["/work/alpha", "/work/beta", "/work/gamma"]
    agy_summaries: list[str] = []

    total_bytes = 0
    counts_by_source = {"claude": 0, "codex": 0, "antigravity": 0}
    sources = ("claude", "codex", "antigravity")

    # Decide which file indices get which synthetic needles:
    # - file 0 (oldest): RARE_OLD_NEEDLE_7f3a9c
    # - every 12th file (~200 files): COMMON_DEPLOY_TOKEN_v2
    # - 9 files across all 3 sources (mix of ensure_ascii=True & False): конфигурация_хаба_42
    # - 6 files across all 3 sources (tool output ONLY): TOOL_ONLY_EXIT_CODE_137
    # - 25 newest files: CONSENT_VERSION_2026_12
    cyrillic_indices = {30, 31, 32, num_files // 2, num_files // 2 + 1, num_files // 2 + 2,
                        num_files - 15, num_files - 14, num_files - 13}
    tool_only_indices = {10, 11, 12, num_files - 10, num_files - 9, num_files - 8}

    for idx in range(num_files):
        src = sources[idx % 3]
        cwd = projects[idx % len(projects)]
        proj_label = Path(cwd).name
        file_ts = start_epoch + idx * step_epoch
        # Mix sizes: every 50th file is 5x larger (~2 MB), others ~base_turns
        turns = base_turns * 5 if idx % 50 == 49 else base_turns
        # Mix JSON encoding: every 5th file uses ensure_ascii=True (\uXXXX escapes)
        ensure_ascii = (idx % 5 == 0)

        injections: list[tuple[str, str]] = []
        if idx == 0:
            injections.append(("assistant:1", "RARE_OLD_NEEDLE_7f3a9c"))
        if idx % 12 == 0:
            injections.append(("user:1", f"COMMON_DEPLOY_TOKEN_v2 batch={idx}"))
        if idx in cyrillic_indices:
            # Force half of cyrillic files to ensure_ascii=True so \uXXXX is exercised
            if idx % 2 == 0:
                ensure_ascii = True
            injections.append(("assistant:2", "обновлена конфигурация_хаба_42 для теста"))
        if idx in tool_only_indices:
            injections.append(("tool:1", "Process failed with TOOL_ONLY_EXIT_CODE_137"))
        if idx >= num_files - 25:
            injections.append(("user:0", f"Check CONSENT_VERSION_2026_12 rollout #{idx}"))

        sid = str(uuid_mod.uuid5(uuid_mod.NAMESPACE_DNS, f"bench-{src}-{idx}"))
        if src == "claude":
            path = root / "claude" / f"-work-{proj_label}" / f"{sid}.jsonl"
            first_uuid, first_text = _write_claude_file(
                path, sid, cwd, file_ts, turns,
                ensure_ascii=ensure_ascii, injections=injections,
            )
            st = path.stat()
            sig = f"v3:{fp}:{int(st.st_mtime)}:{st.st_size}"
        elif src == "codex":
            day = time.strftime("%Y/%m/%d", time.gmtime(file_ts))
            path = root / "codex" / day / f"rollout-{idx:05d}-{sid}.jsonl"
            first_uuid, first_text = _write_codex_file(
                path, sid, cwd, file_ts, turns,
                ensure_ascii=ensure_ascii, injections=injections,
            )
            st = path.stat()
            sig = f"codex-v3:{fp}:{st.st_ino}:{int(st.st_mtime)}:{st.st_size}"
        else:
            path = root / "antigravity" / "brain" / sid / "logs" / "transcript_full.jsonl"
            first_uuid, first_text = _write_antigravity_file(
                path, sid, file_ts, turns,
                ensure_ascii=ensure_ascii, injections=injections,
            )
            agy_summaries.append(json.dumps({
                "conversation_id": sid, "cwd": cwd, "sidechain": False,
            }))
            st = path.stat()
            sig = f"antigravity-v1:{fp}:{st.st_ino}:{int(st.st_mtime)}:{st.st_size}"

        total_bytes += st.st_size
        counts_by_source[src] += 1

        # Add one representative surface chunk + indexed_files marker (just like index_corpus)
        # Note: tool_only injections are NEVER put in chunks!
        chunk = Chunk(
            session_id=sid,
            uuid=first_uuid,
            role="user",
            text=first_text,
            project=proj_label,
            cwd=cwd,
            git_branch="main",
            ts=file_ts,
            file_path=str(path),
            byte_offset=0,
            byte_len=len(first_text),
            turn_index=0,
            content_hash=hashlib.sha256(f"{sid}:{first_text}".encode()).hexdigest(),
            source=src,
        )
        store.add(chunk, zero_vec)
        store.mark_indexed(str(path), sig, source=src)
        if idx % 200 == 199:
            store.commit()

    store.set_meta("embed_fp", fp)
    store.commit()
    store.close()

    # Write Antigravity sidecar so antigravity_file_header doesn't rescan files
    sidecar = root / "antigravity" / "conversation_summaries.jsonl"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("\n".join(agy_summaries) + "\n", encoding="utf-8")

    elapsed = time.perf_counter() - t0
    info = {
        "target_mb": target_mb,
        "num_files": num_files,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 1),
        "counts_by_source": counts_by_source,
        "db_path": str(db_path),
        "build_s": round(elapsed, 2),
    }
    marker.write_text(json.dumps(info, indent=2), encoding="utf-8")
    return info


def run_benchmark(root: Path, queries: list[tuple[str, str, int]],
                  save_json: Path | None = None) -> list[dict]:
    store = Store(root / "index.db", read_only=True)
    recall = Recall(store, FakeEmbedder(), None)
    results: list[dict] = []
    try:
        for label, pattern, limit in queries:
            t0 = time.perf_counter()
            hits = recall.grep(pattern, limit=limit)
            dt = time.perf_counter() - t0
            degraded = getattr(hits, "degraded", None)
            anchors = [(h.source, h.session_id, h.uuid) for h in hits]
            rec = {
                "label": label,
                "pattern": pattern,
                "limit": limit,
                "seconds": round(dt, 4),
                "count": len(hits),
                "degraded": degraded,
                "anchors": anchors,
            }
            results.append(rec)
            print(f"| {label} | `{pattern}` | {dt:.3f}s | {len(hits)} | {degraded or '-'} |",
                  flush=True)
    finally:
        store.close()
    if save_json is not None:
        save_json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark Recall.grep on a >=1 GB synthetic corpus.")
    parser.add_argument("--dir", type=Path, default=None,
                        help="Corpus directory (reused if already built; default: temp dir cleaned up)")
    parser.add_argument("--target-mb", type=int, default=1050,
                        help="Target total raw JSONL size in MiB (default: 1050)")
    parser.add_argument("--files", type=int, default=2400,
                        help="Number of session files (default: 2400)")
    parser.add_argument("--save", type=Path, default=None,
                        help="Optional JSON path to save detailed results (for before/after diff)")
    parser.add_argument("--compare", type=Path, default=None,
                        help="Optional JSON path of baseline ('before') results to print a comparison table")
    args = parser.parse_args(argv)

    tmp_ctx = None
    if args.dir is None:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="sr-grep-bench-")
        root = Path(tmp_ctx.name)
    else:
        root = args.dir

    try:
        info = build_corpus(root, target_mb=args.target_mb, num_files=args.files)
        print(
            f"Corpus: {info['num_files']} files, {info['total_mb']} MiB "
            f"({info['counts_by_source']}), build={info['build_s']}s",
            flush=True,
        )
        print("\n| Запрос | Шаблон | Время | Совпадений | Degraded |", flush=True)
        print("|---|---|---:|---:|---|", flush=True)
        after = run_benchmark(root, QUERIES, save_json=args.save)

        if args.compare is not None and args.compare.exists():
            before = json.loads(args.compare.read_text(encoding="utf-8"))
            before_by_pat = {r["pattern"]: r for r in before}
            print("\n### Сравнение ДО / ПОСЛЕ\n")
            print("| Запрос | Время до | Время после | Ускорение | Совпадений до/после | Совпадения эквивалентны |")
            print("|---|---:|---:|---:|---:|---|")
            for a in after:
                b = before_by_pat.get(a["pattern"])
                if not b:
                    continue
                speedup = b["seconds"] / max(a["seconds"], 1e-6)
                # For queries with < limit hits (full corpus scan), anchor sets must match identically!
                if b["count"] < a["limit"] and a["count"] < a["limit"]:
                    same = set(map(tuple, b["anchors"])) == set(map(tuple, a["anchors"]))
                    same_str = "exact set match" if same else "MISMATCH!"
                else:
                    same_str = f"both hit limit={a['limit']}" if (b["count"] == a["count"] == a["limit"]) else "DIFF COUNT!"
                print(
                    f"| {a['label']} | {b['seconds']:.3f}s | {a['seconds']:.3f}s | "
                    f"{speedup:.1f}x | {b['count']} / {a['count']} | {same_str} |"
                )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
