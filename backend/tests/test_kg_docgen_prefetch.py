from __future__ import annotations

import asyncio
import gc
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.shared.infra.observability import trace as trace_module
from app.workflows.digest.kg_doc_sync.lib import prefetch
from app.workflows.digest.kg_doc_sync.lib.models import SectionExtractionRecord

@pytest.mark.parametrize(
    ("configured", "global_limit", "expected"),
    [
        (12, 12, 12),
        (6, 10, 6),
        (1, 10, 1),
        (6, 2, 2),
        (6, 1, 1),
        (6, 300, 6),
    ],
)
def test_prefetch_concurrency_limit_uses_configured_and_global_limits(
    configured: int,
    global_limit: int,
    expected: int,
) -> None:
    assert (
        prefetch._prefetch_concurrency_limit(configured, global_limit=global_limit)
        == expected
    )


def test_prefetch_default_consume_window_covers_all_section_attempts() -> None:
    minimum_retry_window = (
        prefetch.kg_doc_sync_section_llm_timeout_s() * prefetch._PREFETCH_EXTRACTION_ATTEMPTS
    )

    assert prefetch._PREFETCH_CONSUME_GRACE_S > minimum_retry_window


@pytest.mark.parametrize("failure_stage", ["snapshot", "task"])
def test_prefetch_start_failure_does_not_leave_a_running_cache(monkeypatch, failure_stage: str) -> None:
    key = ("course_start_failure", "build_start_failure")
    previous = prefetch._PrefetchCache(course_id=key[0], build_session_id=key[1], status="completed")
    with prefetch._LOCK:
        prefetch._CACHES[key] = previous

    def fail(*args, **kwargs):
        raise RuntimeError("prefetch setup failed")

    monkeypatch.setattr(prefetch, "get_settings", lambda: SimpleNamespace(knowledge_graph=SimpleNamespace(
        sync_after_docgen=True, prefetch_during_docgen=True, prefetch_concurrency=1,
    )))
    monkeypatch.setattr(prefetch, "_prefetch_markdown", lambda chapters: "# 课程\n\n正文")
    monkeypatch.setattr(prefetch, "capture_llm_runtime_snapshot", fail if failure_stage == "snapshot" else lambda: object())
    monkeypatch.setattr(prefetch, "capture_langsmith_parent_headers", lambda: {})
    monkeypatch.setattr(prefetch, "_structured_context", lambda **kwargs: {})
    monkeypatch.setattr(prefetch, "_graph_llm_concurrency_cap", lambda: 1)
    if failure_stage == "task":
        monkeypatch.setattr(prefetch.asyncio, "create_task", fail)
    try:
        with pytest.raises(RuntimeError, match="prefetch setup failed"):
            prefetch.start_docgen_kg_prefetch(
                course_id=key[0], build_session_id=key[1], chapters=[{"markdown": "正文"}],
            )
        with prefetch._LOCK:
            assert prefetch._CACHES.get(key) is (previous if failure_stage == "snapshot" else None)
    finally:
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_consume_docgen_kg_prefetch_cancels_unfinished_sidecar() -> None:
    key = ("course_prefetch_test", "build_prefetch_test")
    started = asyncio.Event()
    release = asyncio.Event()
    was_cancelled = False
    loop = asyncio.get_running_loop()
    previous_exception_handler = loop.get_exception_handler()
    unhandled_contexts: list[dict[str, object]] = []
    loop.set_exception_handler(
        lambda _loop, context: unhandled_contexts.append(dict(context))
    )

    async def _runner() -> None:
        nonlocal was_cancelled
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            was_cancelled = True
            raise

    task = asyncio.create_task(_runner())
    await started.wait()
    cache = prefetch._PrefetchCache(course_id=key[0], build_session_id=key[1], task=task)
    with prefetch._LOCK:
        prefetch._CACHES[key] = cache

    try:
        records, metrics = await prefetch.consume_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=0.01,
        )

        assert records == []
        assert metrics["prefetch_status"] == "consumed_cancelled"
        assert task.done()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)

        with prefetch._LOCK:
            assert prefetch._CACHES.get(key) is None
        assert was_cancelled
        assert unhandled_contexts == []
    finally:
        loop.set_exception_handler(previous_exception_handler)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_cancelled_prefetch_consumer_drains_sidecar_cleanup() -> None:
    key = ("course_cancelled_consumer", "build_cancelled_consumer")
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = False

    async def runner():
        nonlocal cleanup_finished
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleanup_started.set()
            await release_cleanup.wait()
            cleanup_finished = True

    sidecar = asyncio.create_task(runner())
    await started.wait()
    cache = prefetch._PrefetchCache(course_id=key[0], build_session_id=key[1], task=sidecar)
    with prefetch._LOCK:
        prefetch._CACHES[key] = cache
    consumer = asyncio.create_task(prefetch.consume_docgen_kg_prefetch(
        course_id=key[0], build_session_id=key[1], wait_timeout_s=10,
    ))
    try:
        await asyncio.sleep(0)
        consumer.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        consumer.cancel()
        await asyncio.sleep(0)
        assert not consumer.done()
        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, timeout=1)
        assert sidecar.done()
        assert cleanup_finished
        with prefetch._LOCK:
            assert key not in prefetch._CACHES
    finally:
        release_cleanup.set()
        for task in (consumer, sidecar):
            if not task.done():
                task.cancel()
        await asyncio.gather(consumer, sidecar, return_exceptions=True)
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_await_docgen_kg_prefetch_keeps_completed_cache_for_final_sync() -> None:
    key = ("course_prefetch_ready", "build_prefetch_ready")
    record = SectionExtractionRecord(
        section_key="chapter:1",
        content_hash="hash-1",
        task_index=1,
        source_chapter_index=1,
        source_kind="chapter",
        title="矩阵乘法",
    )
    cache = prefetch._PrefetchCache(
        course_id=key[0],
        build_session_id=key[1],
        records=[record],
        status="completed",
    )
    with prefetch._LOCK:
        prefetch._CACHES[key] = cache

    try:
        metrics = await prefetch.await_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=0.01,
        )

        assert metrics["prefetch_status"] == "completed"
        assert metrics["prefetch_section_count"] == 1
        assert metrics["prefetch_ready"] == 1
        snapshot_records, snapshot_metrics = prefetch.snapshot_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
        )
        assert snapshot_records == [record]
        assert snapshot_metrics["prefetch_status"] == "completed"
        with prefetch._LOCK:
            assert prefetch._CACHES.get(key) is cache

        records, consumed_metrics = await prefetch.consume_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=0,
        )
        assert records == [record]
        assert consumed_metrics["prefetch_status"] == "completed"
        with prefetch._LOCK:
            assert prefetch._CACHES.get(key) is None
    finally:
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_start_docgen_kg_prefetch_preserves_existing_records_during_refresh(monkeypatch) -> None:
    key = ("course_prefetch_refresh", "build_prefetch_refresh")
    prior_record = SectionExtractionRecord(
        section_key="chapter:brief:1",
        content_hash="brief-hash-1",
        task_index=1,
        source_chapter_index=1,
        source_kind="chapter_brief",
        title="矩阵乘法 brief",
    )
    cache = prefetch._PrefetchCache(
        course_id=key[0],
        build_session_id=key[1],
        records=[prior_record],
        status="completed",
    )
    with prefetch._LOCK:
        prefetch._CACHES[key] = cache

    monkeypatch.setattr(
        prefetch,
        "get_settings",
        lambda: SimpleNamespace(
            knowledge_graph=SimpleNamespace(
                sync_after_docgen=True,
                prefetch_during_docgen=True,
                prefetch_concurrency=1,
            )
        ),
    )

    refreshed_task: asyncio.Task[None] | None = None
    started = prefetch.start_docgen_kg_prefetch(
        course_id=key[0],
        build_session_id=key[1],
        chapters=[{"chapter_index": 1, "title": "矩阵乘法", "markdown": "# 矩阵乘法\n\n## 行列配对\n\n正文"}],
        document_backbone={},
        docgen_manifest={"kg_prefetch_phase": "enhanced_chapters"},
    )

    try:
        assert started is True
        with prefetch._LOCK:
            refreshed = prefetch._CACHES[key]
            assert refreshed is not cache
            assert refreshed.records == [prior_record]
            assert refreshed.metrics["prefetch_prior_section_count"] == 1
            assert refreshed.metrics["prefetch_prior_status"] == "completed"
            refreshed_task = refreshed.task
    finally:
        prefetch.cancel_docgen_kg_prefetch(course_id=key[0], build_session_id=key[1])
        if refreshed_task is not None:
            await asyncio.gather(refreshed_task, return_exceptions=True)
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_incremental_prefetch_does_not_cancel_running_refresh(monkeypatch) -> None:
    key = ("course_prefetch_incremental", "build_prefetch_incremental")
    release = asyncio.Event()
    was_cancelled = False

    async def _running_refresh() -> None:
        nonlocal was_cancelled
        try:
            await release.wait()
        except asyncio.CancelledError:
            was_cancelled = True
            raise

    running_task = asyncio.create_task(_running_refresh())
    cache = prefetch._PrefetchCache(course_id=key[0], build_session_id=key[1], task=running_task)
    with prefetch._LOCK:
        prefetch._CACHES[key] = cache

    monkeypatch.setattr(
        prefetch,
        "get_settings",
        lambda: SimpleNamespace(
            knowledge_graph=SimpleNamespace(
                sync_after_docgen=True,
                prefetch_during_docgen=True,
                prefetch_concurrency=1,
            )
        ),
    )

    incremental_started = prefetch.start_docgen_kg_prefetch_incremental(
        course_id=key[0],
        build_session_id=key[1],
        chapters=[{"chapter_index": 2, "title": "应用题训练", "markdown": "# 应用题训练\n\n正文"}],
        document_backbone={},
        docgen_manifest={"kg_prefetch_phase": "reviewed_chapter_incremental"},
    )

    try:
        assert incremental_started is True
        assert running_task.cancelled() is False
        assert was_cancelled is False
        with prefetch._LOCK:
            active = prefetch._CACHES[key]
            assert active is cache
            assert active.task is running_task
            assert len(active.tasks) == 1
            assert active.metrics["prefetch_incremental_task_count"] == 1
    finally:
        prefetch.cancel_docgen_kg_prefetch(course_id=key[0], build_session_id=key[1])
        release.set()
        await asyncio.gather(running_task, *cache.tasks, return_exceptions=True)
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_await_docgen_kg_prefetch_tracks_incremental_tasks() -> None:
    key = ("course_prefetch_incremental_wait", "build_prefetch_incremental_wait")
    release = asyncio.Event()

    async def _incremental_task() -> None:
        await release.wait()

    task = asyncio.create_task(_incremental_task())
    cache = prefetch._PrefetchCache(
        course_id=key[0],
        build_session_id=key[1],
        tasks=[task],
        status="running",
    )
    with prefetch._LOCK:
        prefetch._CACHES[key] = cache

    try:
        pending_metrics = await prefetch.await_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=0.01,
        )
        assert pending_metrics["prefetch_ready"] == 0
        assert pending_metrics["prefetch_active_task_count"] == 1

        release.set()
        await task
        ready_metrics = await prefetch.await_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=0,
        )
        assert ready_metrics["prefetch_status"] == "completed"
        assert ready_metrics["prefetch_ready"] == 1
        assert ready_metrics["prefetch_active_task_count"] == 0
    finally:
        prefetch.cancel_docgen_kg_prefetch(course_id=key[0], build_session_id=key[1])
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_completed_prefetch_refresh_prioritizes_fresh_records(monkeypatch) -> None:
    key = ("course_prefetch_fresh", "build_prefetch_fresh")
    prior_record = SectionExtractionRecord(
        section_key="chapter:1",
        content_hash="brief-hash",
        task_index=1,
        source_chapter_index=1,
        source_kind="chapter_brief",
        title="brief",
    )
    fresh_record = SectionExtractionRecord(
        section_key="chapter:1",
        content_hash="final-hash",
        task_index=1,
        source_chapter_index=1,
        source_kind="chapter_final",
        title="final",
    )
    with prefetch._LOCK:
        prefetch._CACHES[key] = prefetch._PrefetchCache(
            course_id=key[0],
            build_session_id=key[1],
            records=[prior_record],
            status="completed",
        )

    @contextmanager
    def fake_managed_session() -> Iterator[None]:
        yield None

    async def fake_extract_knowledge_graph_section_records_async(**kwargs):
        on_record = kwargs.get("on_record")
        if callable(on_record):
            on_record(fresh_record)
        return [fresh_record], {"prefetch_section_count": 1, "prefetch_failed_section_count": 0}

    monkeypatch.setattr(prefetch, "managed_session", fake_managed_session)
    monkeypatch.setattr(prefetch, "load_course_llm_context", lambda *args, **kwargs: "")
    monkeypatch.setattr(
        prefetch,
        "extract_knowledge_graph_section_records_async",
        fake_extract_knowledge_graph_section_records_async,
    )
    monkeypatch.setattr(
        prefetch,
        "get_settings",
        lambda: SimpleNamespace(
            knowledge_graph=SimpleNamespace(
                sync_after_docgen=True,
                prefetch_during_docgen=True,
                prefetch_concurrency=1,
            )
        ),
    )

    started = prefetch.start_docgen_kg_prefetch(
        course_id=key[0],
        build_session_id=key[1],
        chapters=[{"chapter_index": 1, "title": "final", "markdown": "# final\n\n## fresh\n\n正文"}],
        document_backbone={},
        docgen_manifest={"kg_prefetch_phase": "final_locked_markdown"},
    )

    try:
        assert started is True
        metrics = await prefetch.await_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=1,
        )
        records, _snapshot_metrics = prefetch.snapshot_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
        )

        assert metrics["prefetch_status"] == "completed"
        assert [record.content_hash for record in records] == ["final-hash", "brief-hash"]
        assert metrics["prefetch_prior_section_count"] == 1
    finally:
        prefetch.cancel_docgen_kg_prefetch(course_id=key[0], build_session_id=key[1])
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("prefetch_phase", "expected_fanout_mode"),
    [
        ("enhanced_chapters", "bounded_enhanced_chapters_sections"),
        ("final_locked_markdown", "bounded_final_locked_markdown_sections"),
    ],
)
async def test_whole_document_prefetch_respects_configured_concurrency(
    monkeypatch,
    prefetch_phase: str,
    expected_fanout_mode: str,
) -> None:
    key = ("course_prefetch_concurrency", "build_prefetch_concurrency")
    captured_concurrency: list[int] = []
    captured_traces: list[dict[str, object]] = []

    class FakeTraceRun:
        def __init__(self) -> None:
            self.outputs: dict[str, object] | None = None

        def end(self, outputs=None) -> None:
            self.outputs = dict(outputs or {})

    @contextmanager
    def fake_managed_session() -> Iterator[None]:
        yield None

    @contextmanager
    def fake_langsmith_trace(**kwargs):
        run = FakeTraceRun()
        captured_traces.append({"kwargs": kwargs, "run": run})
        yield run

    @contextmanager
    def fake_tracing_context(**_kwargs):
        yield None

    async def fake_extract_knowledge_graph_section_records_async(**kwargs):
        captured_concurrency.append(int(kwargs["concurrency_limit"]))
        return [], {"prefetch_section_count": 0, "prefetch_failed_section_count": 0}

    monkeypatch.setattr(prefetch, "_graph_llm_concurrency_cap", lambda: 10)
    monkeypatch.setattr(prefetch, "managed_session", fake_managed_session)
    monkeypatch.setattr(prefetch, "load_course_llm_context", lambda *args, **kwargs: "")
    monkeypatch.setattr(
        prefetch,
        "extract_knowledge_graph_section_records_async",
        fake_extract_knowledge_graph_section_records_async,
    )
    monkeypatch.setattr(prefetch, "langsmith_trace", fake_langsmith_trace)
    monkeypatch.setattr(prefetch, "tracing_context", fake_tracing_context)
    monkeypatch.setattr(
        prefetch,
        "get_settings",
        lambda: SimpleNamespace(
            knowledge_graph=SimpleNamespace(
                sync_after_docgen=True,
                prefetch_during_docgen=True,
                prefetch_concurrency=6,
            )
        ),
    )

    started = prefetch.start_docgen_kg_prefetch(
        course_id=key[0],
        build_session_id=key[1],
        chapters=[{"chapter_index": 1, "title": "final", "markdown": "# final\n\n正文"}],
        document_backbone={},
        docgen_manifest={"kg_prefetch_phase": prefetch_phase},
    )

    try:
        assert started is True
        metrics = await prefetch.await_docgen_kg_prefetch(
            course_id=key[0],
            build_session_id=key[1],
            wait_timeout_s=1,
        )

        assert captured_concurrency == [6]
        assert len(captured_traces) == 1
        trace_kwargs = captured_traces[0]["kwargs"]
        assert trace_kwargs["name"] == "KG：DocGen 预取"
        assert trace_kwargs["inputs"]["concurrency_limit"] == 6
        assert trace_kwargs["extra_metadata"]["background_sidecar"] == "kg_docgen_prefetch"
        assert metrics["prefetch_configured_concurrency"] == 6
        assert metrics["prefetch_llm_concurrency_cap"] == 10
        assert metrics["prefetch_effective_concurrency"] == 6
        assert metrics["prefetch_fanout_mode"] == expected_fanout_mode
        run = captured_traces[0]["run"]
        assert isinstance(run, FakeTraceRun)
        assert run.outputs is not None
        assert run.outputs["concurrency_limit"] == 6
    finally:
        prefetch.cancel_docgen_kg_prefetch(course_id=key[0], build_session_id=key[1])
        with prefetch._LOCK:
            prefetch._CACHES.pop(key, None)


@pytest.mark.anyio
async def test_prefetch_trace_handles_expected_cancellation_without_swallowing(monkeypatch) -> None:
    captured_calls: list[dict[str, object]] = []
    captured_runs: list[object] = []
    handled_cancellations: list[bool] = []
    cancellation = asyncio.CancelledError("superseded speculative prefetch")

    class FakeTraceRun:
        def __init__(self) -> None:
            self.outputs: dict[str, object] = {}
            self.error: str | None = None
            self.end_calls: list[dict[str, object | None]] = []

        def end(self, *, outputs=None, error=None) -> None:
            self.end_calls.append({"outputs": outputs, "error": error})
            self.outputs.update(dict(outputs or {}))
            if error is not None:
                self.error = str(error)

    @contextmanager
    def fake_tracing_context(**_kwargs):
        yield None

    @contextmanager
    def fake_langsmith_trace_run(**kwargs):
        run = FakeTraceRun()
        captured_calls.append(dict(kwargs))
        captured_runs.append(run)
        try:
            yield run
        except BaseException as exc:
            handled = isinstance(exc, kwargs.get("exceptions_to_handle") or ())
            handled_cancellations.append(handled)
            run.end(error=None if handled else repr(exc))
            raise

    @contextmanager
    def fake_runtime_snapshot(snapshot):
        yield snapshot

    async def fake_extract_knowledge_graph_section_records_async(**_kwargs):
        with trace_module.langsmith_trace(name="nested prefetch llm", run_type="llm"):
            raise cancellation

    monkeypatch.setattr(trace_module, "langsmith_tracing_enabled", lambda: True)
    monkeypatch.setattr(trace_module, "tracing_context", fake_tracing_context)
    monkeypatch.setattr(trace_module, "langsmith_trace_run", fake_langsmith_trace_run)
    monkeypatch.setattr(prefetch, "tracing_context", fake_tracing_context)
    monkeypatch.setattr(prefetch, "use_llm_runtime_snapshot", fake_runtime_snapshot)
    monkeypatch.setattr(
        prefetch,
        "extract_knowledge_graph_section_records_async",
        fake_extract_knowledge_graph_section_records_async,
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await prefetch._extract_prefetch_records_with_trace(
            course_id="course_prefetch_cancel",
            build_session_id="build_prefetch_cancel",
            markdown="# chapter",
            chapters=[{"chapter_index": 1, "title": "chapter"}],
            course_context="",
            structured_context={},
            docgen_manifest={"kg_prefetch_phase": "enhanced_chapters"},
            snapshot=object(),
            concurrency=1,
            configured_concurrency=1,
            llm_concurrency_cap=4,
            incremental=False,
            on_record=lambda _record: None,
        )

    assert exc_info.value is cancellation
    assert [call["name"] for call in captured_calls] == [
        "KG：DocGen 预取",
        "nested prefetch llm",
    ]
    assert all(
        call.get("exceptions_to_handle") == (asyncio.CancelledError,)
        for call in captured_calls
    )
    assert handled_cancellations == [True, True]
    expected_outputs = {
        "trace_outcome": "cancelled_expected",
        "cancellation_scope": "kg_docgen_prefetch_sidecar",
    }
    assert all(
        isinstance(run, FakeTraceRun) and run.outputs == expected_outputs
        for run in captured_runs
    )
    assert all(
        isinstance(run, FakeTraceRun)
        and run.error is None
        and len(run.end_calls) == 2
        for run in captured_runs
    )
