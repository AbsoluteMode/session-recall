# Replay Capture Attestation v1

This is the private, fail-closed input contract for causal replay bundles.
Manifest dates, source-native timestamps, Git dates, filenames, filesystem
metadata, and unsigned checksum files are never trusted time proofs.

## API boundary

`verify_provenance(manifest, artifact, attestation, capture_root, registry,
runner)` verifies content and independent time. `audit_bundle` and
`lock_bundle` require the same non-optional `registry`; no registry entry means
rejection.

## Artifact placement boundary

The manifest carries a required closed `ArtifactSpec.placement` value:
`task`, `history`, `oracle_history`, or `evaluator`. The descriptive `kind`
string is never used to decide whether bytes are agent-visible.

- `task`: agent-condition inputs only; never `evaluator`.
- `history`: pre-T0 corpus available in exactly `R1` and `R2`.
- `oracle_history`: pre-T0 corpus available only in `oracle`.
- `evaluator`: post-T0 evaluator input available only in `evaluator`.

The prompt is a `task` artifact. Unknown placements or incompatible
placement, availability, and temporal-class combinations are rejected while
loading the manifest and rechecked before any condition is materialized.
Evaluator placement can never enter an agent or service root.

```python
@dataclass(frozen=True)
class TrustedVerifier:
    plugin_id: str
    executable: Path
    executable_sha256: str
    policy_id: str
    allowed_signer_ids: frozenset[str]
    trust_material_path: Path
    trust_material_sha256: str
    permitted_time_semantics: frozenset[str]
```

The registry is operator configuration outside the capture root and manifest.
The plugin executable and trust material must be regular, non-symlink files
whose hashes match the registry.

## Strict JSON and paths

Every capture record is one UTF-8 JSON object of at most 1 MiB. Reject BOM,
duplicate object keys, floats, `NaN`, infinities, trailing content, and unknown
or missing fields at every layer. Timestamps are UTC RFC 3339 ending in `Z`,
with at most six fractional digits. Hashes are lowercase 64-character hex.

All referenced paths are NFC-stable POSIX relative paths. Reject empty
components, `.`, `..`, a leading slash, backslashes, NULs, and drive prefixes.
Open component-by-component below an already opened `capture_root` with
`dir_fd` and `O_NOFOLLOW`; reject a symlink in any component and require a
regular final file. Hash and verify using the same descriptor to avoid a
check/use race. An envelope cannot name a verifier executable, trust store, or
configuration.

`capture_record_sha256` hashes the exact envelope bytes. Common envelope fields
must match the manifest, artifact, and attestation exactly:

```json
{
  "schema_version": 1,
  "kind": "jsonl_prefix",
  "attestation_id": "AT-C01-H01",
  "provenance_id": "PV-C01-H01",
  "case_id": "C01",
  "artifact_id": "C01-H01",
  "source_version_sha256": "64-lowercase-hex",
  "system_time": "2026-07-21T13:27:29Z",
  "subject": {},
  "time_proof": {}
}
```

The trusted plugin's verified time must equal `system_time`. It must be before
`T0`; only the declared prompt artifact may equal `T0`.

## Trusted time plugin

Every content verifier requires:

```json
{
  "kind": "trusted_plugin",
  "plugin_id": "archive-receipt-v1",
  "policy_id": "archive-prod-v1",
  "receipt_relpath": "receipts/C01-H01.receipt",
  "receipt_sha256": "64-lowercase-hex"
}
```

Invoke the pinned executable with `shell=False`, fixed argv, empty/safe
environment, no network, a five-second timeout, and stdout capped at 64 KiB.
The envelope cannot add arguments. Canonical JSON stdin is:

```json
{
  "schema_version": 1,
  "plugin_id": "archive-receipt-v1",
  "policy_id": "archive-prod-v1",
  "case_id": "C01",
  "artifact_id": "C01-H01",
  "subject_sha256": "64-lowercase-hex",
  "receipt_path": "/resolved/private/path",
  "receipt_sha256": "64-lowercase-hex",
  "claimed_system_time": "2026-07-21T13:27:29Z",
  "trust_material_path": "/operator/configured/path"
}
```

Strict stdout is:

```json
{
  "schema_version": 1,
  "ok": true,
  "plugin_id": "archive-receipt-v1",
  "policy_id": "archive-prod-v1",
  "subject_sha256": "64-lowercase-hex",
  "receipt_sha256": "64-lowercase-hex",
  "verified_system_time": "2026-07-21T13:27:29Z",
  "time_semantics": "append_only_recorded_at",
  "signer_id": "archive-service-prod"
}
```

Independently check every returned field, executable/trust hashes, signer
allowlist, policy, receipt hash, time semantics, and time equality. Reject
nonzero exit, timeout, signal, oversized/invalid stdout, extra output, or a
plugin registry miss. Tests use a local deterministic fake executable through
the real subprocess boundary; production code never contains a fake-success
path.

## JSONL prefix

```json
{
  "source_format": "codex-jsonl-v1",
  "source_relpath": "sources/session.jsonl",
  "source_blob_sha256": "64-lowercase-hex",
  "prefix_end_offset": 12345,
  "prefix_record_count": 42,
  "cutoff": {
    "kind": "strict_before_t0",
    "t0": "2026-07-21T13:27:30Z"
  },
  "derived_artifact_sha256": "64-lowercase-hex"
}
```

Supported formats are `fixture-jsonl-v1`, `codex-jsonl-v1`, and
`claude-jsonl-v1`; adapters and role/tool/timestamp pointers are hard-coded,
never envelope-supplied.

Verification:

1. Hash the full source and match `source_blob_sha256`.
2. Require `0 < prefix_end_offset <= size`; stream exactly that prefix.
3. The prefix ends at LF. Reject CRLF, blank records, partial final records,
   invalid UTF-8/strict JSON, and non-object records.
4. Require each included valid and recorded time strictly before T0.
5. The next record, when present, is the first record failing the cutoff.
6. Match `prefix_record_count`.
7. `source_version_sha256 = SHA256(exact prefix bytes)`.
8. Deterministically derive artifact bytes and match both
   `derived_artifact_sha256` and `ArtifactSpec.sha256`.
9. The trusted plugin policy states whether it binds the full source hash or
   prefix hash; any other subject is rejected.

Source-native times prove only the mechanical cut. Without a trusted plugin,
the result may be reported as observational but `lock_bundle` rejects it for a
causal fixture.

### Prompt packet

The prompt variant uses:

```json
{
  "source_format": "codex-jsonl-v1",
  "source_relpath": "sources/target-session.jsonl",
  "source_blob_sha256": "64-lowercase-hex",
  "prefix_end_offset": 2345,
  "prefix_record_count": 8,
  "cutoff": {
    "kind": "first_tool_or_history_action",
    "boundary_record_sha256": "64-lowercase-hex"
  },
  "derived": {
    "kind": "prompt_packet_v1",
    "selection_policy": "all_user_events_before_boundary",
    "artifact_sha256": "64-lowercase-hex",
    "redaction": {"kind": "identity"}
  }
}
```

The adapter finds the first source-native tool/function call; any tool call is
the operational boundary. The boundary digest is SHA-256 of its exact JSONL
record excluding LF. The prefix ends immediately before it. Select every user
event before the boundary in exact order. The artifact is canonical JSON:

```json
{
  "schema_version": 1,
  "turns": [
    {
      "role": "user",
      "source_record_sha256": "64-lowercase-hex",
      "content": "user text"
    }
  ]
}
```

It must equal that exact selection: no omission, duplicate, reorder,
assistant message, tool call, or tool result. A source-record hash excludes
the trailing LF. Reject an unrecognized/missing boundary. The fail-closed rule
selects all user events; it does not infer which are requirements.

Phase A additionally supports `literal-redaction-v1` with a private,
hash-pinned map:

```json
{
  "schema_version": 1,
  "replacements": [
    {
      "source": "private literal",
      "replacement": "stable-pseudonym-01",
      "expected_count": 2
    }
  ]
}
```

Apply replacements simultaneously. Reject overlaps, duplicate sources,
replacement chaining, count mismatch, or a replacement that introduces any
source literal. Any other transform requires a separately trusted plugin and
is rejected in Phase A.

## Git object

The subject is:

```json
{
  "bundle_relpath": "git/repo.bundle",
  "bundle_sha256": "64-lowercase-hex",
  "object_format": "sha1",
  "object_id": "40-full-lowercase-hex",
  "object_type": "commit",
  "object_content_sha256": "64-lowercase-hex",
  "require_zero_prerequisites": true
}
```

Only full, prerequisite-free bundles are valid. Hash exact bundle bytes, parse
the header, and reject every prerequisite line. Create a fresh empty bare
temporary repository with no alternates. Run Git with `shell=False`, no
network, hooks, global/system config, replace objects, credential helpers, or
external protocols. Run `git bundle verify`, unbundle, and use `git cat-file`
only; never checkout.

Require full OID length and declared type. Hash canonical Git object bytes:

```text
object_type + SP + decimal_content_length + NUL + exact_object_content
```

Both `object_content_sha256` and `source_version_sha256` equal this SHA-256.
The trusted time plugin must bind the bundle hash or a stronger enclosing
archive hash. Git dates and signatures do not prove bundle existence.

## Signed export

The subject is:

```json
{
  "export_relpath": "exports/source.bin",
  "export_sha256": "64-lowercase-hex",
  "media_type": "application/octet-stream"
}
```

`source_version_sha256 = SHA256(exact export bytes)`. The trusted plugin must
bind that hash and return an authorized signer, policy, time, and accepted
time semantics. Python does not guess GPG/SSH/CMS/Sigstore/vendor formats.

## Mandatory rejection

Reject any capture with no registered/pinned trusted plugin; unknown source
format or boundary; arbitrary sanitization; thin/external Git objects;
network-fetched keys/receipts/verifiers; wildcard signers; a key supplied by
the envelope; or a receipt whose semantics prove only a later export time.
Real cases lacking a pre-T0 trusted capture basis are observational and cannot
enter the causal result table.
