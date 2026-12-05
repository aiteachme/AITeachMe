"""Recovery must reuse only complete, matching work from the same course."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from langgraph.graph import END, StateGraph

from app.shared.infra.storage.content_store import ContentStore
from app.shared.infra.storage.local_store import LocalArtifactStore
from app.shared.infra.workflow.context import WorkflowContext
from app.workflows.digest.docgen.lib import checkpoints
from app.workflows.digest.docgen.graph import build_generation_sends as text_sends
from app.workflows.digest.docgen_multimodal.graph import build_generation_sends as multimodal_sends
from app.workflows.digest.docgen_multimodal.state import MultimodalDocGenState
from app.workflows.digest.common.models import DigestMaterialContext


CHECKPOINT = "a" * 32


def _state(index: int, *, group: str = "first") -> dict:
    return {
        "course_id": "course_resume000001", "requested_at": datetime(2026, 11, 16, tzinfo=timezone.utc),
        "build_group_id": group, "build_session_id": group,
        "chapter_task": {"chapter_index": index, "confirmed_title": f"第 {index} 章"},
        "docgen_context": {"plan": "学习原方案"}, "shared_inputs": {"source": "资料内容"},
    }


def _context(*, user="user-a", course="course_resume000001", resume=False):
    return WorkflowContext(workflow_name="digest.docgen", course_id=course, metadata={
        "user_id": user, "resume_checkpoint_id": CHECKPOINT, "resume_build": resume,
    })


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr("app.shared.infra.storage.local_store.get_runtime_data_dir", lambda: tmp_path)
    monkeypatch.setattr(checkpoints, "get_content_store", lambda: ContentStore(LocalArtifactStore()))
    monkeypatch.setattr(checkpoints, "upsert_knowledge_build_chapter_progress", Mock())
    monkeypatch.setattr(checkpoints, "upsert_knowledge_build_chapter_preview", Mock())
    monkeypatch.setattr(checkpoints, "append_knowledge_build_recent_event", Mock())
    return tmp_path


def test_parallel_failure_and_process_restart_reuse_only_completed_chapter(store):
    calls = []
    failed_once = True

    async def generate(state):
        nonlocal failed_once
        index = state["chapter_task"]["chapter_index"]
        calls.append(index)
        if index == 2 and failed_once:
            failed_once = False
            await asyncio.sleep(0.02)
            raise RuntimeError("temporary model failure")
        return {"chapter_drafts": [{"chapter_index": index, "markdown": f"正文 {index}"}], "llm_calls_total": 3}

    async def scenario():
        first = checkpoints.checkpointed_node(context=_context(), node="generate_chapters", handler=generate)
        results = await asyncio.gather(first(_state(1)), first(_state(2)), return_exceptions=True)
        assert isinstance(results[1], RuntimeError)
        # A fresh store/context models a server restart; the first complete chapter is on disk.
        continued = checkpoints.checkpointed_node(context=_context(resume=True), node="generate_chapters", handler=generate)
        chapter1, chapter2 = await asyncio.gather(continued(_state(1, group="second")), continued(_state(2, group="second")))
        assert chapter1["chapter_drafts"][0]["markdown"] == "正文 1"
        assert chapter1["llm_calls_total"] == 0
        assert chapter2["chapter_drafts"][0]["markdown"] == "正文 2"

    asyncio.run(scenario())
    assert calls.count(1) == 1
    assert calls.count(2) == 2
    preview = checkpoints.upsert_knowledge_build_chapter_preview.call_args.kwargs["chapter_preview"]
    assert (preview["chapter_index"], preview["excerpt"], preview["word_count"]) == (1, "正文 1", 3)
    assert checkpoints.upsert_knowledge_build_chapter_progress.call_args.kwargs["chapter_progress"]["word_count"] == 3


@pytest.mark.parametrize("send_chapters", [text_sends, multimodal_sends], ids=["text", "multimodal"])
def test_real_chapter_fanout_resumes_completed_branch(store, send_chapters):
    calls = []
    failure = True

    async def generate(state):
        nonlocal failure
        index = state["chapter_task"]["chapter_index"]
        calls.append(index)
        if index == 2 and failure:
            failure = False
            await asyncio.sleep(0.05)
            raise RuntimeError("model unavailable")
        return {"chapter_drafts": [{"chapter_index": index, "markdown": f"完整正文 {index}"}], "llm_calls_total": 1}

    def graph(resume):
        workflow = StateGraph(MultimodalDocGenState)
        workflow.add_node("start", lambda state: {})
        workflow.add_node("generate_chapters", checkpoints.checkpointed_node(
            context=_context(resume=resume), node="generate_chapters", handler=generate,
        ))
        workflow.add_conditional_edges("start", send_chapters, {"fail": END})
        workflow.add_edge("generate_chapters", END)
        workflow.set_entry_point("start")
        return workflow.compile()

    async def scenario():
        state = _state(1)
        state.pop("chapter_task")
        state["shared_inputs"] = DigestMaterialContext()
        state["chapter_tasks"] = [{"chapter_index": 1}, {"chapter_index": 2}]
        with pytest.raises(RuntimeError, match="model unavailable"):
            await graph(False).ainvoke(state)
        state["build_group_id"] = "second"
        state["build_session_id"] = "second"
        result = await graph(True).ainvoke(state)
        assert sorted(item["chapter_index"] for item in result["chapter_drafts"]) == [1, 2]

    asyncio.run(scenario())
    assert calls.count(1) == 1 and calls.count(2) == 2


@pytest.mark.parametrize("mode", ["changed_input", "corrupt"])
def test_resume_recomputes_only_mismatched_or_corrupt_saved_work(store, mode):
    calls = []

    async def generate(state):
        index = state["chapter_task"]["chapter_index"]
        calls.append(index)
        return {"chapter_drafts": [{"chapter_index": index, "markdown": f"第 {index} 章第 {len(calls)} 次生成"}]}

    async def scenario():
        first = checkpoints.checkpointed_node(context=_context(), node="generate_chapters", handler=generate)
        await first(_state(1))
        await first(_state(2))
        state = _state(1, group="second")
        if mode == "changed_input":
            state["docgen_context"]["plan"] = "改变后的方案"
        else:
            path = next(store.rglob("generate_chapters/1/*.json"))
            await checkpoints.get_content_store().write_text(path.relative_to(store).as_posix(), "{broken")
        continued = checkpoints.checkpointed_node(context=_context(resume=True), node="generate_chapters", handler=generate)
        rebuilt = await continued(state)
        reused = await continued(_state(2, group="second"))
        assert rebuilt["chapter_drafts"][0]["markdown"] == "第 1 章第 3 次生成"
        assert reused["chapter_drafts"][0]["markdown"] == "第 2 章第 2 次生成"

    asyncio.run(scenario())
    assert calls == [1, 2, 1]


def test_checkpoint_namespace_isolated_by_user_and_course(store):
    calls = []

    async def generate(state):
        calls.append(1)
        return {"chapter_drafts": [{"chapter_index": 1, "markdown": "正文"}]}

    async def scenario():
        for context in (_context(), _context(user="user-b", resume=True), _context(course="course_resume000002", resume=True)):
            node = checkpoints.checkpointed_node(context=context, node="generate_chapters", handler=generate)
            await node(_state(1))

    asyncio.run(scenario())
    assert len(calls) == 3


@pytest.mark.parametrize("node,task_field,result_field", [
    ("prepare_global_seed", None, "file_summaries"),
    ("build_document_backbone", None, "document_backbone"),
    ("build_chapter_execution_brief", "chapter_task_seed", "chapter_execution_brief_items"),
])
def test_completed_preparation_is_reused_after_restart(store, node, task_field, result_field):
    calls = []

    async def prepare(_state):
        calls.append(1)
        if node == "prepare_global_seed":
            return {
                "intent_core": {}, "file_summaries": [{"summary": "先前的资料摘要"}],
                "source_affinity_by_chapter": [], "high_confidence_evidence_units": [], "llm_calls_total": 1,
            }
        if task_field:
            return {result_field: [{"chapter_index": 1}], "llm_calls_total": 1}
        return {"document_backbone": {"glossary": ["词"]}, "guideline": {}, "llm_calls_total": 1}

    async def scenario():
        state = _state(1)
        if task_field:
            state[task_field] = state.pop("chapter_task")
        first = checkpoints.checkpointed_node(context=_context(), node=node, handler=prepare)
        await first(state)
        state["build_group_id"] = "second"
        state["build_session_id"] = "second"
        state["requested_at"] = datetime(2026, 11, 17, tzinfo=timezone.utc)
        second = checkpoints.checkpointed_node(context=_context(resume=True), node=node, handler=prepare)
        result = await second(state)
        assert result["llm_calls_total"] == 0
        assert result_field in result

    asyncio.run(scenario())
    assert calls == [1]
