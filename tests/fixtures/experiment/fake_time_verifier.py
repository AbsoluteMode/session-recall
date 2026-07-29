#!/usr/bin/env python3
"""Deterministic test-only trusted-time plugin exercised through subprocess."""

import json
import sys


request = json.load(sys.stdin)
receipt = json.load(open(request["receipt_path"], encoding="utf-8"))
if receipt.get("oversized"):
    print("x" * 65537)
    raise SystemExit(0)
print(json.dumps({
    "schema_version": 1,
    "ok": True,
    "plugin_id": request["plugin_id"],
    "policy_id": request["policy_id"],
    "subject_sha256": request["subject_sha256"],
    "receipt_sha256": request["receipt_sha256"],
    "verified_system_time": receipt["verified_system_time"],
    "time_semantics": receipt["time_semantics"],
    "signer_id": receipt["signer_id"],
}, separators=(",", ":")))
