"""Persist completed DocGen work separately from publication staging."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import structlog
from pydantic_core import to_jsonable_python

from app.shared.infra.knowledge.build_store import (
    append_knowledge_build_recent_event,
    upsert_knowledge_build_chapter_preview,
    upsert_knowledge_build_chapter_progress,
)
from app.shared.infra.storage import CourseStorageScope, build_course_storage_scope, get_content_store
from app.shared.infra.tools.builtin.markdown_processing import count_words
from app.utils.time import utcnow

logger = structlog.get_logger(__name__)
_CHECKPOINT_ID = re.compile(r"^[0-9a-f]{32}$")
_IGNORED_INPUTS = {"requested_at", "build_group_id", "build_session_id"}
_CACHEABLE_NODES = {
    "prepare_visual_evidence", "prepare_global_seed", "build_document_backbone",
    "build_chapter_execution_brief", "generate_chapters",
}


def _json(value: Any) -> str:
    return json.dumps(to_jsonable_python(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def checkpoint_prefix(scope: CourseStorageScope, checkpoint_id: str) -> str:
    if not _CHECKPOINT_ID.fullmatch(checkpoint_id):
        raise ValueError("invalid_docgen_checkpoint_id")
    return f"{scope.namespace}/knowledge_markdowns/_resume/{checkpoint_id}/"


def checkpoint_manifest_key(scope: CourseStorageScope, checkpoint_id: str) -> str:
    return checkpoint_prefix(scope, checkpoint_id) + "manifest.json"


def checkpoint_root(scope: CourseStorageScope) -> str:
    return f"{scope.namespace}/knowledge_markdowns/_resume/"


def _node_prefix(scope: CourseStorageScope, checkpoint_id: str, node: str, state: dict) -> str:
    if node not in _CACHEABLE_NODES:
        raise ValueError("invalid_docgen_checkpoint_node")
    if node in {"prepare_visual_evidence", "prepare_global_seed", "build_document_backbone"}:
        suffix = "whole"
    else:
        task = state.get("chapter_task_seed") if node == "build_chapter_execution_brief" else state.get("chapter_task")
        index = int((task or {}).get("chapter_index") or 0)
        if index <= 0:
            raise ValueError("invalid_docgen_checkpoint_chapter")
        suffix = str(index)
    return checkpoint_prefix(scope, checkpoint_id) + f"{node}/{suffix}/"


def _node_fingerprint(node: str, state: dict) -> str:
    if node == "prepare_visual_evidence":
        value = {key: state.get(key) for key in ("shared_inputs", "visual_model_name", "digest_mode", "model_override")}
    elif node == "prepare_global_seed":
        keys = (
            "docgen_context", "confirmed_plan", "chapter_assignments", "shared_inputs",
            "visual_evidence_items", "digest_mode", "model_override",
        )
        value = {key: state.get(key) for key in keys}
    elif node == "build_document_backbone":
        keys = (
            "course_name", "digest_mode", "chapter_task_seeds", "backbone_research_agenda",
            "high_confidence_evidence_units", "file_summaries", "chapter_generation_plan_seed",
            "learner_profile_text", "model_override",
        )
        value = {key: state.get(key) for key in keys}
    else:
        value = {key: item for key, item in state.items() if key not in _IGNORED_INPUTS}
    return fingerprint(value)


def _valid_output(node: str, output: object, state: dict) -> bool:
    if not isinstance(output, dict) or output.get("error") or output.get("chapter_execution_brief_errors"):
        return False
    if node == "prepare_visual_evidence":
        return isinstance(output.get("visual_evidence_items"), list)
    if node == "prepare_global_seed":
        return isinstance(output.get("intent_core"), dict) and all(
            isinstance(output.get(key), list)
            for key in ("file_summaries", "source_affinity_by_chapter", "high_confidence_evidence_units")
        )
    if node == "build_document_backbone":
        return isinstance(output.get("document_backbone"), dict) and isinstance(output.get("guideline"), dict)
    task = state.get("chapter_task_seed") if node == "build_chapter_execution_brief" else state.get("chapter_task")
    index = int((task or {}).get("chapter_index") or 0)
    field = "chapter_execution_brief_items" if node == "build_chapter_execution_brief" else "chapter_drafts"
    items = output.get(field)
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    if items[0].get("chapter_index") != index:
        return False
    return node != "generate_chapters" or bool(str(items[0].get("markdown") or "").strip())


def _record_reuse(state: dict, node: str, output: dict, scope: CourseStorageScope) -> None:
    if node != "generate_chapters":
        return
    draft = output["chapter_drafts"][0]
    index = int(draft["chapter_index"])
    title = str(draft.get("title") or f"第 {index} 章")
    markdown = str(draft.get("markdown") or "")
    generated = {"chapter_index": index, "title": title, "status": "generated", "word_count": count_words(markdown)}
    kwargs = {"requested_at": state["requested_at"], "build_group_id": state.get("build_group_id") or None, "course_scope": scope}
    try:
        upsert_knowledge_build_chapter_progress(
            state["course_id"], chapter_progress=generated, **kwargs,
        )
        upsert_knowledge_build_chapter_preview(
            state["course_id"], chapter_preview={**generated, "excerpt": markdown[:5000]}, **kwargs,
        )
        append_knowledge_build_recent_event(
            state["course_id"], event={"stage": "chapter_reused", "chapter_index": index, "title": title,
                                       "summary": f"已复用第 {index} 章完整草稿。", "created_at": utcnow()}, **kwargs,
        )
    except Exception:
        logger.exception("docgen_checkpoint_progress_failed", chapter_index=index)


def checkpointed_node(*, context, node: str, handler):
    """Save successful independent nodes; replay only after an explicit continuation."""

    checkpoint_id = str(context.metadata.get("resume_checkpoint_id") or "")
    user_id = str(context.metadata.get("user_id") or "")
    if not checkpoint_id or not user_id or node not in _CACHEABLE_NODES:
        return handler
    scope = build_course_storage_scope(user_id=user_id, course_id=context.course_id)
    resuming = bool(context.metadata.get("resume_build"))

    async def run(state):
        try:
            prefix = _node_prefix(scope, checkpoint_id, node, state)
            attempt = str(state.get("build_group_id") or "")
            if not attempt:
                raise ValueError("missing_docgen_checkpoint_attempt")
            key = prefix + hashlib.sha256(attempt.encode("utf-8")).hexdigest() + ".json"
            input_hash = _node_fingerprint(node, state)
            store = get_content_store()
        except Exception:
            logger.exception("docgen_checkpoint_input_failed", node=node)
            return await handler(state)
        if resuming:
            try:
                saved_keys = await store.list_prefix(prefix)
                for saved_key in sorted(saved_keys, reverse=True):
                    saved = await store.read_json_raw(saved_key)
                    if (not isinstance(saved, dict) or saved.get("input_hash") != input_hash
                            or not _valid_output(node, saved.get("output"), state)
                            or saved.get("output_hash") != fingerprint(saved.get("output"))):
                        continue
                    output = dict(saved["output"])
                    for field in output:
                        if field.endswith(("_ms", "_llm_calls")) or field in {"llm_calls_total", "llm_calls_skipped"}:
                            output[field] = 0
                    _record_reuse(state, node, output, scope)
                    return output
            except Exception:
                logger.warning("docgen_checkpoint_read_failed", node=node, exc_info=True)
        output = await handler(state)
        if _valid_output(node, output, state):
            try:
                await store.write_json_raw(key, {"input_hash": input_hash, "output_hash": fingerprint(output), "output": output})
            except Exception:
                logger.exception("docgen_checkpoint_write_failed", node=node)
        return output

    return run
