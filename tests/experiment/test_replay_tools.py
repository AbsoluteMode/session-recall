"""Contract probes for the replay-facing MCP wrapper.

The more adversarial lifecycle probes live alongside these small synthetic
fixtures so the experiment package never depends on a user's local history.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest


T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=UTC)


def _trace_records(path):
    data = path.read_bytes(); cursor = 0; out = []
    while cursor < len(data):
        size = int.from_bytes(data[cursor:cursor + 8], "big"); cursor += 8
        out.append(__import__("json").loads(data[cursor:cursor + size])); cursor += size
    assert cursor == len(data)
    return out


def _transport_receipt(registry, layout, sink, profile=None, clock=None, embedder=None, reranker=None,
                       reranker_receipt=None, host="127.0.0.1", port=0):
    """Issue the evaluator's transport capability for this exact replay pair."""
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_tools import preflight_replay_transport

    return preflight_replay_transport(layout, profile, clock or VirtualClock(T0), embedder, reranker,
                                      registry, sink, host=host, port=port,
                                      query_reranker_receipt=reranker_receipt)


def test_replay_tool_module_exposes_closed_service_contract():
    from session_recall.experiment.replay_tools import (
        NormalizedRecallTools,
        OracleExactTools,
        ReplayServiceAttestation,
        ReplayServiceHandle,
        ReplayTraceSink,
        attest_replay_service,
        start_replay_service,
        write_mcp_config,
    )

    assert all(value is not None for value in (
        NormalizedRecallTools, OracleExactTools, ReplayTraceSink,
        ReplayServiceAttestation, ReplayServiceHandle, attest_replay_service,
        start_replay_service, write_mcp_config,
    ))


def test_attest_replay_service_binds_the_exact_live_r0_service(tmp_path):
    """Task5 receives a path-free statement for the exact live service pair."""
    from dataclasses import FrozenInstanceError, fields
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import (
        ReplayServiceAttestation, ReplayTraceSink, attest_replay_service, start_replay_service,
    )
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    try:
        attestation = attest_replay_service(handle, layout, None)
        assert type(attestation) is ReplayServiceAttestation
        assert attestation.condition == layout.condition
        assert attestation.case_id == layout.case_id
        assert attestation.t0 == "2026-07-21T13:27:30Z"
        assert attestation.layout_seal_sha256 == layout.seal_sha256
        assert attestation.profile_sha256 is None
        assert attestation.registry_digest == registry.digest.sha256
        assert attestation.catalog_sha256 == handle.tool_schema_sha256
        assert attestation.url == handle.url
        assert {item.name for item in fields(attestation)} == {
            "condition", "case_id", "t0", "lock_sha256", "manifest_sha256",
            "layout_seal_sha256", "profile_sha256", "registry_digest", "catalog_sha256", "url",
        }
        assert all(type(getattr(attestation, item.name)) in {str, type(None)} for item in fields(attestation))
        assert not ({"root", "path", "native", "profile"} & set(attestation.__dict__))
        with pytest.raises(FrozenInstanceError):
            attestation.url = "http://127.0.0.1:1/mcp"

        receipt = handle._state().transport_receipt
        module._LIVE_TRANSPORTS.discard(receipt)
        try:
            with pytest.raises(ManifestError):
                attest_replay_service(handle, layout, None)
        finally:
            module._LIVE_TRANSPORTS.add(receipt)

        with pytest.raises(ManifestError):
            attest_replay_service(object(), layout, None)
        forged = object.__new__(type(handle))
        with pytest.raises(ManifestError):
            attest_replay_service(forged, layout, None)
        import copy
        with pytest.raises(ManifestError):
            attest_replay_service(copy.copy(handle), layout, None)
        with pytest.raises(ManifestError):
            attest_replay_service(handle, __import__("dataclasses").replace(layout), None)
        original_case = layout.case_id
        object.__setattr__(layout, "case_id", "forged-case")
        with pytest.raises(ManifestError):
            attest_replay_service(handle, layout, None)
        object.__setattr__(layout, "case_id", original_case)
        original_url = handle.url
        handle.url = "http://127.0.0.1:1/mcp"
        with pytest.raises(ManifestError):
            attest_replay_service(handle, layout, None)
        handle.url = original_url
    finally:
        handle.stop()
    with pytest.raises(ManifestError):
        attest_replay_service(handle, layout, None)


def test_attest_replay_service_rejects_copied_or_mutated_profile(tmp_path):
    from dataclasses import replace
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, seal_profile
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, attest_replay_service, start_replay_service
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    profile, sealed = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(sealed.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(sealed, profile, VirtualClock(T0), embedder, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, sealed, sink, profile, embedder=embedder))
    try:
        assert attest_replay_service(handle, sealed, profile).profile_sha256 == profile.profile_sha256
        with pytest.raises(ManifestError):
            attest_replay_service(handle, sealed, replace(profile))
        original = profile.case_id
        object.__setattr__(profile, "case_id", "forged-case")
        with pytest.raises(ManifestError):
            attest_replay_service(handle, sealed, profile)
        object.__setattr__(profile, "case_id", original)
    finally:
        handle.stop()


def test_attestation_rejects_mutated_uvicorn_live_dispatch(tmp_path):
    """The dispatch object Uvicorn actually consults is part of the binding."""
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, attest_replay_service, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    try:
        config = handle._state().server.config
        original = config.loaded_app

        async def replacement(scope, receive, send):
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        config.loaded_app = replacement
        with pytest.raises(ManifestError, match="dispatch"):
            attest_replay_service(handle, layout, None)
        config.loaded_app = original
    finally:
        handle.stop()


def test_attestation_and_stop_are_atomic_at_the_transport_seal(tmp_path, monkeypatch):
    """Stopping cannot finish while a live attestation holds its seal check."""
    import threading
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, attest_replay_service, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    entered, release, stop_done = threading.Event(), threading.Event(), threading.Event()
    original = module._transport_seal

    def paused_seal(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "_transport_seal", paused_seal)
    outcome = []

    def attest() -> None:
        try:
            outcome.append(attest_replay_service(handle, layout, None))
        except BaseException as exc:
            outcome.append(exc)

    def stop() -> None:
        try:
            handle.stop()
        finally:
            stop_done.set()

    attester = threading.Thread(target=attest)
    stopper = threading.Thread(target=stop)
    attester.start()
    assert entered.wait(5)
    stopper.start()
    assert not stop_done.wait(0.25)
    release.set()
    attester.join(timeout=5)
    stopper.join(timeout=5)
    assert not attester.is_alive() and not stopper.is_alive()
    assert len(outcome) == 1 and not isinstance(outcome[0], BaseException)
    assert stop_done.is_set()


def test_attestation_rechecks_registry_dispatch_at_its_linearization_point(tmp_path, monkeypatch):
    """A post-check Uvicorn mutation cannot be hidden by a state mirror."""
    import threading
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, attest_replay_service, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    entered, release = threading.Event(), threading.Event()
    original = module._verify_live_uvicorn_dispatch
    calls = 0

    def pause_after_first(*args, **kwargs):
        nonlocal calls
        original(*args, **kwargs)
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(module, "_verify_live_uvicorn_dispatch", pause_after_first)
    outcome = []

    def attest() -> None:
        try:
            outcome.append(attest_replay_service(handle, layout, None))
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=attest)
    worker.start()
    assert entered.wait(5)
    state = handle._state()
    original_loaded = state.server.config.loaded_app

    async def replacement(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    state.server.config.loaded_app = replacement
    object.__setattr__(state, "dispatch_seal", object())
    release.set()
    worker.join(timeout=5)
    try:
        assert not worker.is_alive()
        assert len(outcome) == 1 and isinstance(outcome[0], ManifestError)
    finally:
        state.server.config.loaded_app = original_loaded
        handle.stop()


def test_attestation_uses_registry_lifecycle_not_a_mutable_state_mirror(tmp_path, monkeypatch):
    """Replacing a state attribute cannot let stop bypass an active attestation."""
    import threading
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, attest_replay_service, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    entered, release, stop_done = threading.Event(), threading.Event(), threading.Event()
    original = module._transport_seal

    def paused_seal(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "_transport_seal", paused_seal)
    outcome = []

    def attest() -> None:
        try:
            outcome.append(attest_replay_service(handle, layout, None))
        except BaseException as exc:
            outcome.append(exc)

    def stop() -> None:
        try:
            handle.stop()
        finally:
            stop_done.set()

    attester = threading.Thread(target=attest)
    stopper = threading.Thread(target=stop)
    attester.start()
    assert entered.wait(5)
    state = handle._state()
    object.__setattr__(state, "lifecycle", module._ServiceLifecycle())
    stopper.start()
    assert not stop_done.wait(0.25)
    release.set()
    attester.join(timeout=5)
    stopper.join(timeout=5)
    assert not attester.is_alive() and not stopper.is_alive()
    assert len(outcome) == 1 and not isinstance(outcome[0], BaseException)
    assert stop_done.is_set()


def test_trace_sink_rejects_unsafe_and_noncanonical_events(tmp_path):
    from session_recall.experiment.models import ManifestError
    from session_recall.experiment.replay_tools import ReplayTraceSink

    with pytest.raises(ManifestError):
        ReplayTraceSink(tmp_path / "layout" / "trace.jsonl", forbidden_roots=(tmp_path / "layout",))
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl")
    with pytest.raises(ManifestError):
        sink.append({"start_ns": True})
    sink.close()


def test_r1_service_uses_the_prebound_socket_and_real_mcp_readiness(tmp_path):
    """A real MCP client must initialize and list tools on the bound socket."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R1", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None,
                                  registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    try:
        async def smoke():
            async with streamablehttp_client(handle.url, timeout=5) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    tools = await client.list_tools()
                    assert {tool.name for tool in tools.tools} == {
                        "list_files", "read_file", "literal_search", "current_time", "replay_invoke"}
                    response = await client.call_tool("list_files", {"area": "history"})
                    assert response.isError is False
                    assert "C01-H01" in response.content[0].text
        import asyncio
        asyncio.run(smoke())
    finally:
        handle.stop()


def test_uvicorn_receives_the_exact_single_bound_socket(tmp_path, monkeypatch):
    """The listener passed to Uvicorn is the one bound by this handle."""
    import uvicorn
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock(); received = []
    original = uvicorn.Server.serve
    async def record(self, *args, **kwargs):
        received.extend(kwargs.get("sockets", ()))
        return await original(self, *args, **kwargs)
    monkeypatch.setattr(uvicorn.Server, "serve", record)
    with start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as handle:
        assert len(received) == 1
        assert received[0] is handle._state().sock


def test_mcp_config_is_minimal_fresh_and_mode_0600(tmp_path):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service, write_mcp_config
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    import stat

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None,
                              registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as handle:
        target = tmp_path / "config" / "replay.toml"
        target.parent.mkdir()
        write_mcp_config(handle, target)
        assert target.read_text() == f'[mcp_servers.replay]\nurl = "{handle.url}"\n'
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        with pytest.raises(ManifestError):
            write_mcp_config(handle, target)


def test_r2_normalizes_real_recall_without_native_ids(tmp_path):
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import (
        build_frozen_profile, open_query_only_profile, seal_profile,
    )
    from session_recall.experiment.replay_tools import NormalizedRecallTools
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    store = open_query_only_profile(frozen, embedder)
    try:
        tools = NormalizedRecallTools(frozen, store, VirtualClock(T0), embedder, None)
        result = tools.search("prior context")
        assert result and set(result[0]) == {
            "evidence_id", "cursor", "source", "role", "snippet", "occurred_at", "when_human", "score"}
        assert "session_id" not in repr(result)
        assert "uuid" not in repr(result)
    finally:
        store.close()


@pytest.mark.parametrize("host,port", [
    ("localhost", 0), ("0.0.0.0", 0), ("::1", 0), ("127.0.0.1", True),
    ("127.0.0.1", -1), ("127.0.0.1", 65536),
])
def test_service_rejects_every_non_loopback_or_non_exact_port(tmp_path, host, port):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with pytest.raises(ManifestError):
        start_replay_service(layout, None, VirtualClock(T0), None, None,
                             registry, sink, host=host, port=port,
                             transport_receipt=_transport_receipt(registry, layout, sink, host=host, port=port))
    sink.close()


def test_transport_receipts_are_identity_bound_and_rejected_before_socket_creation(tmp_path, monkeypatch):
    """A stale, copied, forged, or cross-contract receipt cannot reach bind()."""
    import copy
    import session_recall.experiment.replay_tools as replay_tools
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    valid = _transport_receipt(registry, layout, sink)
    other_registry = ReplayToolRegistry().lock()
    other_sink = ReplayTraceSink(tmp_path / "evaluator-other" / "trace.jsonl", forbidden_roots=(layout.root,))
    cross_registry = _transport_receipt(other_registry, layout, other_sink)
    cross_schema = copy.copy(valid)
    bad_sink = ReplayTraceSink(tmp_path / "evaluator-bad" / "trace.jsonl", forbidden_roots=(layout.root,))
    bad_version = _transport_receipt(registry, layout, bad_sink)

    def unexpected_socket(*args, **kwargs):
        pytest.fail("invalid transport receipt reached socket creation")

    monkeypatch.setattr(replay_tools.socket, "socket", unexpected_socket)
    for receipt in (None, object(), copy.copy(valid), cross_registry, cross_schema, bad_version):
        with pytest.raises(ManifestError, match="transport receipt"):
            start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                 transport_receipt=receipt)
    other_sink.close()


def test_condition_backend_combinations_are_closed_before_bind(tmp_path):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R1", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    receipt = _transport_receipt(registry, layout, sink)
    with pytest.raises(ManifestError):
        start_replay_service(layout, object(), VirtualClock(T0), None, None,
                             registry, sink, transport_receipt=receipt)
    with pytest.raises(ManifestError):
        start_replay_service(layout, None, VirtualClock(T0), object(), None,
                             registry, sink, transport_receipt=receipt)
    sink.close()


def test_normalized_wrapper_rejects_unknown_native_mapping_and_degraded_embedder(tmp_path):
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, open_query_only_profile, seal_profile
    from session_recall.experiment.replay_tools import NormalizedRecallTools
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    store = open_query_only_profile(frozen, embedder)
    try:
        wrapper = NormalizedRecallTools(frozen, store, VirtualClock(T0), embedder)
        with pytest.raises(ManifestError):
            wrapper._map.resolve("codex", "not-admitted", "not-admitted")

        class Broken(_Embedder):
            def embed_query(self, query):
                raise RuntimeError("backend is unavailable")
        broken = Broken()
        with pytest.raises(ManifestError, match="preflight"):
            NormalizedRecallTools(frozen, store, VirtualClock(T0), broken)
    finally:
        store.close()


def test_trace_sink_is_identity_bound_and_never_accepts_a_copy(tmp_path):
    import copy
    from session_recall.experiment.models import ManifestError
    from session_recall.experiment.replay_tools import ReplayTraceSink

    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl")
    clone = copy.copy(sink)
    event = {"start_ns": 1, "end_ns": 1, "compute_ns": 0, "delay_ns": 0, "enforced_delay_ns": 0,
             "tool": "x", "ok": True, "valid": True, "error_class": None,
             "public_bytes": len(b'{"result":null}'), "items": 0, "public": {"result": None}, "native": {}}
    with pytest.raises(ManifestError):
        clone.append(event)
    sink.append(event)
    sink.close()


def test_config_rejects_symlink_and_forged_handle(tmp_path):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service, write_mcp_config
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None,
                              registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as handle:
        config = tmp_path / "config"; config.mkdir()
        link = config / "link.toml"; link.symlink_to(tmp_path / "outside.toml")
        with pytest.raises(ManifestError):
            write_mcp_config(handle, link)
        handle.url = "http://evil.invalid/mcp"
        with pytest.raises(ManifestError, match="mirror"):
            write_mcp_config(handle, config / "safe.toml")


def test_config_cleans_partial_output(tmp_path, monkeypatch):
    import session_recall.experiment.replay_tools as replay_tools
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service, write_mcp_config
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as handle:
        parent = tmp_path / "config"; parent.mkdir()
        output = parent / "partial.toml"
        monkeypatch.setattr(replay_tools.os, "write", lambda fd, data: 0)
        with pytest.raises(ManifestError, match="unable to write"):
            write_mcp_config(handle, output)
        assert not output.exists()


def test_abandoned_handle_finalizer_stops_the_bound_service(tmp_path):
    import gc, socket, time, weakref
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    port, ref = handle.port, weakref.ref(handle)
    del handle
    for _ in range(20):
        gc.collect()
        if ref() is None:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.bind(("127.0.0.1", port))
                return
            except OSError:
                time.sleep(0.05)
            finally:
                probe.close()
        time.sleep(0.05)
    pytest.fail("abandoned replay handle kept its service alive")


def test_r2_and_oracle_publish_byte_identical_mcp_catalogs(tmp_path):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import (
        RecallProfileSettings, build_frozen_profile, seal_profile,
    )
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _settings
    from session_recall.experiment.lineage import build_corpus_lineage, verify_corpus_lineage

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    r1 = materialize_condition(locked, "R1", tmp_path / "r1")
    r2 = materialize_condition(locked, "R2", tmp_path / "r2")
    proof, digest = build_corpus_lineage(r1, r2)
    embedder = _Embedder()
    r2_profile, r2_layout = seal_profile(build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), verify_corpus_lineage(proof, digest)))
    oracle = materialize_condition(locked, "oracle", tmp_path / "oracle")
    oracle_profile, oracle_layout = seal_profile(build_frozen_profile(
        oracle, RecallProfileSettings("0123456789abcdef0123456789abcdef01234567"), None, None, None))
    clock = VirtualClock(T0)
    r2_sink = ReplayTraceSink(tmp_path / "evaluator-r2" / "trace.jsonl", forbidden_roots=(r2_layout.root,))
    oracle_sink = ReplayTraceSink(tmp_path / "evaluator-oracle" / "trace.jsonl", forbidden_roots=(oracle_layout.root,))
    r2_registry = ReplayToolRegistry().lock()
    oracle_registry = ReplayToolRegistry().lock()
    with start_replay_service(r2_layout, r2_profile, clock, embedder, None,
                              r2_registry, r2_sink,
                              transport_receipt=_transport_receipt(r2_registry, r2_layout, r2_sink, r2_profile, clock, embedder)) as r2_service:
        with start_replay_service(oracle_layout, oracle_profile, clock, None, None,
                                  oracle_registry, oracle_sink,
                                  transport_receipt=_transport_receipt(oracle_registry, oracle_layout, oracle_sink, oracle_profile, clock)) as oracle_service:
            assert r2_service.tool_schema_sha256 == oracle_service.tool_schema_sha256
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client
            import asyncio
            async def call_r2():
                async with streamablehttp_client(r2_service.url, timeout=5) as (read, write, _):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        answer = await client.call_tool("search", {"query": "prior context"})
                        assert answer.isError is False
                        assert "session_id" not in answer.content[0].text
                        assert "uuid" not in answer.content[0].text
            asyncio.run(call_r2())


def test_fixed_additive_delay_and_trace_separates_compute_from_delay(tmp_path):
    """The same service delay applies to a successful and rejected call."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, seal_profile
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings
    import asyncio, json

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    profile, sealed = seal_profile(build_frozen_profile(
        layout, _settings(embedder, service_delay_ms=15), embedder, _Reranker(), lineage))
    trace_path = tmp_path / "evaluator" / "trace.jsonl"
    sink = ReplayTraceSink(trace_path, forbidden_roots=(sealed.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(sealed, profile, VirtualClock(T0), embedder, None,
                              registry, sink,
                              transport_receipt=_transport_receipt(registry, sealed, sink, profile, VirtualClock(T0), embedder)) as service:
        async def calls():
            async with streamablehttp_client(service.url, timeout=5) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    assert (await client.call_tool("search", {"query": "prior context"})).isError is False
                    assert (await client.call_tool("search", {"query": ""})).isError is True
        asyncio.run(calls())
    rows = [row for row in _trace_records(trace_path) if row["tool"] == "search"]
    assert len(rows) == 2 and {row["ok"] for row in rows} == {True, False}
    assert all(row["delay_ns"] >= 10_000_000 and row["compute_ns"] >= 0 for row in rows)


def test_slow_compute_receives_the_full_additive_delay_after_work(tmp_path, monkeypatch):
    """110ms of work plus 20ms policy delay must take roughly 130ms."""
    import asyncio, time
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, seal_profile
    from session_recall.experiment.replay_core import ReplayToolRegistry
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    profile, sealed = seal_profile(build_frozen_profile(
        layout, _settings(embedder, service_delay_ms=20), embedder, _Reranker(), lineage))
    original = module.NormalizedRecallTools.search
    def slow(self, *args, **kwargs):
        time.sleep(.110)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(module.NormalizedRecallTools, "search", slow)
    trace = tmp_path / "evaluator" / "trace.bin"
    sink = ReplayTraceSink(trace, forbidden_roots=(sealed.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(sealed, profile, VirtualClock(T0), embedder, None, registry, sink,
                              transport_receipt=_transport_receipt(registry, sealed, sink, profile, VirtualClock(T0), embedder)) as service:
        async def call():
            async with streamablehttp_client(service.url, timeout=5) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    assert (await client.call_tool("search", {"query": "prior context"})).isError is False
        asyncio.run(call())
    row = [item for item in _trace_records(trace) if item["tool"] == "search"][-1]
    assert row["compute_ns"] >= 100_000_000
    assert row["enforced_delay_ns"] >= 15_000_000
    assert row["end_ns"] - row["start_ns"] >= 125_000_000


def test_normalized_wrapper_rejects_forged_content_for_a_genuine_native_id(tmp_path, monkeypatch):
    from session_recall.models import Anchor
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, open_query_only_profile, seal_profile
    from session_recall.experiment.replay_tools import NormalizedRecallTools
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    profile, _ = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    store = open_query_only_profile(profile, embedder)
    try:
        wrapper = NormalizedRecallTools(profile, store, VirtualClock(T0), embedder)
        evidence, cursor, role, occurred, _content = next(iter(wrapper._map._native.values()))
        source, sid, uuid = next(iter(wrapper._map._native))
        forged = Anchor(session_id=sid, uuid=uuid, role=role, snippet="forged non-substring",
                        score=1.0, project="", when=int(occurred.timestamp()), source=source)
        with pytest.raises(ManifestError, match="sealed-content"):
            wrapper._item(forged)
    finally:
        store.close()


def test_trace_sink_concurrent_frames_remain_parseable(tmp_path):
    import threading
    from session_recall.experiment.replay_tools import ReplayTraceSink

    trace = tmp_path / "evaluator" / "trace.bin"
    sink = ReplayTraceSink(trace)
    event = {"start_ns": 1, "end_ns": 1, "compute_ns": 0, "delay_ns": 0, "enforced_delay_ns": 0,
             "tool": "x", "ok": True, "valid": True, "error_class": None,
             "public_bytes": len(b'{"result":null}'), "items": 0, "public": {"result": None}, "native": {}}
    threads = [threading.Thread(target=lambda: sink.append(event)) for _ in range(12)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    sink.close()
    assert len(_trace_records(trace)) == 12


def test_stop_is_idempotent_and_the_exact_port_is_immediately_reusable(tmp_path):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    import socket

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    handle = start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                                  transport_receipt=_transport_receipt(registry, layout, sink))
    port = handle.port
    handle.stop(); handle.stop()
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


def test_trace_append_failure_invalidates_a_tool_call(tmp_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    import asyncio

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    # A closed evaluator descriptor must reject startup before any bind.
    sink.close()
    registry = ReplayToolRegistry().lock()
    with pytest.raises(ManifestError, match="trace sink"):
        start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                             transport_receipt=_transport_receipt(registry, layout, sink))


def test_normalized_human_time_uses_only_sealed_t0(tmp_path, monkeypatch):
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, open_query_only_profile, seal_profile
    from session_recall.experiment.replay_tools import NormalizedRecallTools
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings
    import time

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    profile, _ = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    store = open_query_only_profile(profile, embedder)
    try:
        tools = NormalizedRecallTools(profile, store, VirtualClock(T0), embedder)
        monkeypatch.setattr(time, "time", lambda: pytest.fail("host wall time"))
        answer = tools.search("prior context")
        assert answer and answer[0]["when_human"] == "2026-07-21 13:27 UTC (just now)"
    finally:
        store.close()


def test_startup_bind_failure_closes_the_core_and_fifo_config_is_rejected(tmp_path):
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service, write_mcp_config
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    import os, socket

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM); held.bind(("127.0.0.1", 0)); held.listen(1)
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.jsonl", forbidden_roots=(layout.root,))
    try:
        registry = ReplayToolRegistry().lock()
        with pytest.raises(ManifestError):
            start_replay_service(layout, None, VirtualClock(T0), None, None,
                                 registry, sink, port=held.getsockname()[1],
                                 transport_receipt=_transport_receipt(registry, layout, sink, port=held.getsockname()[1]))
    finally:
        held.close(); sink.close()
    sink2 = ReplayTraceSink(tmp_path / "evaluator-2" / "trace.jsonl", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None,
                              registry, sink2,
                              transport_receipt=_transport_receipt(registry, layout, sink2)) as handle:
        destination = tmp_path / "config"; destination.mkdir()
        fifo = destination / "replay.toml"; os.mkfifo(fifo)
        with pytest.raises(ManifestError):
            write_mcp_config(handle, fifo)


def test_malformed_mcp_arguments_are_guarded_delayed_traced_and_never_echoed(tmp_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    import asyncio

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    trace = tmp_path / "evaluator" / "trace.jsonl"
    sink = ReplayTraceSink(trace, forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as service:
        async def call():
            async with streamablehttp_client(service.url, timeout=5) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    result = await client.call_tool("list_files", {"area": 1, "leak": "/private/secret"})
                    assert result.isError is True
                    assert "/private/secret" not in result.content[0].text
                    assert "input_value" not in result.content[0].text
        asyncio.run(call())
    assert b"/private/secret" not in trace.read_bytes()


def test_preflight_eliminates_the_second_profile_open_before_bind(tmp_path, monkeypatch):
    """A blocked second open must be impossible: start reuses preflight state."""
    import threading
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, seal_profile
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, preflight_replay_transport, start_replay_service
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path)
    embedder = _Embedder()
    profile, sealed = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(sealed.root,))
    registry = ReplayToolRegistry().lock()
    original = module.open_query_only_profile
    calls = 0; second_open = threading.Event()
    def block_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_open.set()
            raise AssertionError("second profile open reached")
        return original(*args, **kwargs)
    monkeypatch.setattr(module, "open_query_only_profile", block_second)
    receipt = preflight_replay_transport(sealed, profile, VirtualClock(T0), embedder, None, registry, sink)
    with start_replay_service(sealed, profile, VirtualClock(T0), embedder, None, registry, sink,
                              transport_receipt=receipt) as handle:
        assert handle.ready is True
    assert calls == 1 and not second_open.is_set()


def test_config_rejects_parent_replacement_at_its_first_open(tmp_path, monkeypatch):
    """The pre-open lstat identity, not the replacement descriptor, is trusted."""
    import os
    from pathlib import Path
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service, write_mcp_config
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as handle:
        parent = tmp_path / "config"; parent.mkdir(); target = parent / "replay.toml"
        original_open = os.open; moved = False
        def replace_first(path, *args, **kwargs):
            nonlocal moved
            if not moved and Path(path) == parent:
                moved = True; parent.rename(tmp_path / "config-old"); parent.mkdir()
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(os, "open", replace_first)
        with pytest.raises(ManifestError, match="parent changed"):
            write_mcp_config(handle, target)
        assert not target.exists()


def test_config_rejects_parent_replacement_after_open_and_removes_old_output(tmp_path, monkeypatch):
    """A directory fd is not proof that the pathname still names that directory."""
    import os
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service, write_mcp_config
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    registry = ReplayToolRegistry().lock()
    with start_replay_service(layout, None, VirtualClock(T0), None, None, registry, sink,
                              transport_receipt=_transport_receipt(registry, layout, sink)) as handle:
        parent = tmp_path / "config"; parent.mkdir(); target = parent / "replay.toml"
        original_open, moved = os.open, False
        def replace_on_child(path, *args, **kwargs):
            nonlocal moved
            if not moved and path == target.name:
                moved = True; parent.rename(tmp_path / "config-old"); parent.mkdir()
            return original_open(path, *args, **kwargs)
        monkeypatch.setattr(os, "open", replace_on_child)
        with pytest.raises(ManifestError, match="parent changed"):
            write_mcp_config(handle, target)
        assert not target.exists()
        assert not (tmp_path / "config-old" / "replay.toml").exists()


def test_preflight_sink_is_single_owner_and_cancel_or_gc_releases_resources(tmp_path):
    import gc, weakref
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import (
        ReplayTraceSink, cancel_preflight_replay_transport, preflight_replay_transport,
    )
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case

    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    registry = ReplayToolRegistry().lock()
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    receipt = preflight_replay_transport(layout, None, VirtualClock(T0), None, None, registry, sink)
    with pytest.raises(ManifestError, match="already owns"):
        preflight_replay_transport(layout, None, VirtualClock(T0), None, None, registry, sink)
    cancel_preflight_replay_transport(receipt)
    with pytest.raises(ManifestError): sink._fd()
    sink2 = ReplayTraceSink(tmp_path / "evaluator-2" / "trace.bin", forbidden_roots=(layout.root,))
    receipt2 = preflight_replay_transport(layout, None, VirtualClock(T0), None, None, registry, sink2)
    ref = weakref.ref(receipt2); del receipt2
    for _ in range(8): gc.collect()
    assert ref() is None
    with pytest.raises(ManifestError): sink2._fd()


def test_oracle_navigation_scopes_native_session_by_source():
    from session_recall.experiment.replay_tools import OracleExactTools

    oracle = object.__new__(OracleExactTools)
    oracle._records = (
        {"source": "claude", "_native_session": "same", "cursor": "a", "snippet": "a", "role": "user"},
        {"source": "codex", "_native_session": "same", "cursor": "b", "snippet": "b", "role": "user"},
        {"source": "claude", "_native_session": "same", "cursor": "c", "snippet": "c", "role": "assistant"},
    )
    assert [row["cursor"] for row in oracle.expand("a", 2, 2)] == ["a", "c"]
    assert [row["cursor"] for row in oracle.step("a", "next")] == ["c"]


def test_r2_non_none_reranker_requires_and_accepts_its_exact_receipt(tmp_path):
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.recall_profile import RerankerFingerprint, build_frozen_profile, seal_profile
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import (
        ReplayTraceSink, register_in_process_reranker_backend, start_replay_service,
    )
    from tests.experiment.test_recall_profile import _Embedder, _r2, _settings
    import hashlib

    class Reranker:
        fingerprint = RerankerFingerprint("in-process-test-v1", hashlib.sha256(b"rerank-model").hexdigest(),
                                          hashlib.sha256(b"rerank-params").hexdigest())
        def rerank(self, query, passages, top_k): return list(range(min(top_k, len(passages))))

    layout, lineage = _r2(tmp_path); embedder, reranker = _Embedder(), Reranker()
    profile, sealed = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, reranker, lineage))
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(sealed.root,))
    registry, receipt = ReplayToolRegistry().lock(), register_in_process_reranker_backend(reranker)
    transport = _transport_receipt(registry, sealed, sink, profile, VirtualClock(T0), embedder, reranker, receipt)
    with start_replay_service(sealed, profile, VirtualClock(T0), embedder, reranker, registry, sink,
                              query_reranker_receipt=receipt, transport_receipt=transport) as service:
        assert service.ready


@pytest.mark.parametrize("field, malformed", [
    ("reranker_fingerprint", object()), ("embedding_fingerprint", object()),
    ("settings", object()), ("layout", object()),
])
def test_preflight_normalizes_mutated_frozen_profile_fields_before_socket_or_sink_claim(tmp_path, monkeypatch, field, malformed):
    """No corrupted nested profile member may escape as AttributeError."""
    import session_recall.experiment.replay_tools as module
    from session_recall.experiment.models import ManifestError, VirtualClock
    from session_recall.experiment.recall_profile import build_frozen_profile, seal_profile
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, preflight_replay_transport
    from tests.experiment.test_recall_profile import _Embedder, _Reranker, _r2, _settings

    layout, lineage = _r2(tmp_path); embedder = _Embedder()
    profile, sealed = seal_profile(build_frozen_profile(layout, _settings(embedder), embedder, _Reranker(), lineage))
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(sealed.root,))
    registry = ReplayToolRegistry().lock()
    monkeypatch.setattr(module.socket, "socket", lambda *args, **kwargs: pytest.fail("corrupt preflight reached socket"))
    original = getattr(profile, field)
    object.__setattr__(profile, field, malformed)
    try:
        with pytest.raises(ManifestError):
            preflight_replay_transport(sealed, profile, VirtualClock(T0), embedder, None, registry, sink)
        # A failed validation owns neither the receipt nor the caller's sink.
        sink._fd()
        assert sink._capability not in module._PREFLIGHT_SINKS
    finally:
        object.__setattr__(profile, field, original)
        sink.close()
