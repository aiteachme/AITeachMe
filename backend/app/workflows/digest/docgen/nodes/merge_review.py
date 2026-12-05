"""Merge enhanced chapters and run whole-document review."""

from __future__ import annotations

import re
from time import perf_counter

from app.shared.infra.tools.builtin.markdown_processing import build_draft_excerpt
from app.shared.infra.tools.builtin.markdown_processing import count_words
from app.shared.infra.knowledge.build_store import (
    append_knowledge_build_recent_event,
    update_knowledge_build_merge_preview,
    update_knowledge_build_status,
)
from app.utils.time import utcnow
from app.shared.infra.workflow.context import WorkflowContext
from app.workflows.digest.docgen.lib.models import ChapterGenerationTask, EnhancedChapterDraft, ReviewAction
from app.workflows.digest.docgen.lib.publish import build_merged_markdown
from app.workflows.digest.docgen.lib.quality import build_merge_review_report
from app.workflows.digest.docgen.nodes.common import publish_docgen_progress
from app.workflows.digest.docgen.state import DocGenState

_LOCAL_SOURCE_FILE_RE = re.compile(r"^local://file/([^/]+)(?:/|$)")


def _dedupe_enhanced(chapters: list[EnhancedChapterDraft]) -> list[EnhancedChapterDraft]:
    best: dict[int, EnhancedChapterDraft] = {}
    for chapter in chapters:
        existing = best.get(chapter.chapter_index)
        if existing is None or len(chapter.markdown) >= len(existing.markdown):
            best[chapter.chapter_index] = chapter
    return [best[index] for index in sorted(best)]


def _source_file_id_from_url(value: object) -> str | None:
    match = _LOCAL_SOURCE_FILE_RE.match(str(value or "").strip())
    if match is None:
        return None
    file_id = match.group(1).strip()
    return file_id or None


def _source_file_ids_from_chapter(chapter: EnhancedChapterDraft) -> list[str]:
    file_ids: list[str] = []
    for source in list(chapter.sources or []):
        file_id = _source_file_id_from_url(source)
        if file_id is not None:
            file_ids.append(file_id)
    for detail in list(chapter.source_details or []):
        if not isinstance(detail, dict):
            continue
        for key in ("url", "source_ref"):
            file_id = _source_file_id_from_url(detail.get(key))
            if file_id is not None:
                file_ids.append(file_id)
    return list(dict.fromkeys(file_ids))


def _chapter_metadata(
    chapter: EnhancedChapterDraft,
    *,
    digest_mode: str,
    claim_ledger: dict | None = None,
    claim_evidence_map: dict | None = None,
    conflict_report: dict | None = None,
    chapter_review_report: dict | None = None,
    task: ChapterGenerationTask | None = None,
) -> dict:
    # 这里是发布 manifest 的结构化收口，不改写正文；内容修复必须发生在更早的 review/repair 阶段。
    source_scope = dict(chapter.source_scope or {})
    source_file_ids = _source_file_ids_from_chapter(chapter)
    if source_file_ids:
        source_scope["source_file_ids"] = source_file_ids
    return {
        "chapter_index": chapter.chapter_index,
        "title": chapter.title,
        "resolved_title": chapter.title,
        "markdown": chapter.markdown,
        "summary": chapter.summary,
        "tags": [],
        "digest_mode": digest_mode,
        "quantity_constraints": task.quantity_constraints.model_dump(mode="json", exclude_none=True) if task else {},
        "chapter_end_practice_plan": list(task.chapter_end_practice_plan or []) if task else [],
        "source_file_ids": source_file_ids,
        "sources": list(chapter.sources),
        "source_details": list(chapter.source_details),
        "source_scope": source_scope,
        "local_hits": int(source_scope.get("local_hits", 0) or 0),
        "web_hits": int(source_scope.get("web_hits", 0) or 0),
        "query_count": int(source_scope.get("query_count", 0) or 0),
        "read_url_count": int(source_scope.get("read_url_count", 0) or 0),
        "document_count": int(source_scope.get("document_count", 0) or 0),
        "fallback_used": bool(chapter.fallback_used),
        "evidence_ledger": chapter.evidence_ledger.model_dump(mode="json"),
        "claim_ledger_ref": chapter.claim_ledger_ref,
        "claim_ledger": dict(claim_ledger or {}),
        "claim_evidence_map": dict(claim_evidence_map or {}),
        "conflict_report": dict(conflict_report or {}),
        "chapter_review_report": dict(chapter_review_report or {}),
        "conflict_warning_refs": list(chapter.conflict_warning_refs),
        "quality_signals": chapter.quality_signals.model_dump(mode="json"),
        "asset_ids": list(chapter.asset_ids),
        "practice_ids": list(chapter.practice_ids),
        "warnings": list(chapter.warnings),
        "word_count": count_words(chapter.markdown),
    }


def build_merge_review_node(*, context: WorkflowContext):
    """构建章节合并和发布前检查节点。

    这里不再做重知识复核，只负责把 reviewed/enhanced drafts 按章节收口、
    生成发布 metadata、合并整本 Markdown，并记录发布前完整性问题。
    """

    async def merge_review_node(state: DocGenState) -> dict:
        """合并章节并生成 merge review report。"""

        if state.get("error"):
            return {}
        started_at = perf_counter()
        raw_chapters = list(state.get("reviewed_chapter_drafts") or []) or list(state.get("enhanced_chapter_drafts") or [])
        enhanced = _dedupe_enhanced(
            [
                EnhancedChapterDraft.model_validate(item)
                for item in raw_chapters
            ]
        )
        if not enhanced:
            return {"error": "没有可发布的增强章节。"}
        empty_chapters = [
            chapter.chapter_index for chapter in enhanced
            if not re.sub(r"(?m)^\s*#{1,6}\s+.*$", "", chapter.markdown).strip()
        ]
        if empty_chapters:
            return {"error": "以下章节没有正文，请继续构建：" + "、".join(str(index) for index in empty_chapters)}
        expected_chapter_count = len(list(state.get("chapter_tasks") or []))
        review = build_merge_review_report(
            enhanced_chapters=enhanced,
            expected_chapter_count=expected_chapter_count,
            plan=str((state.get("docgen_context") or {}).get("plan") or ""),
            chapter_tasks=list(state.get("chapter_tasks") or []),
            review_actions=[ReviewAction.model_validate(item) for item in state.get("review_actions") or []],
        )
        if not review.passed:
            errors = [issue.detail for issue in review.issues if issue.severity == "error"]
            return {
                "error": "发布前检查未通过：" + "；".join(errors),
                "merge_review_report": review.model_dump(mode="json"),
                "merge_review_ms": int((perf_counter() - started_at) * 1000),
            }
        claim_ledgers_by_chapter = {
            int(item.get("chapter_index", 0) or 0): item
            for item in list(state.get("claim_ledgers") or [])
        }
        claim_maps_by_chapter = {
            int(item.get("chapter_index", 0) or 0): item
            for item in list(state.get("claim_evidence_maps") or [])
        }
        conflict_reports_by_chapter = {
            int(item.get("chapter_index", 0) or 0): item
            for item in list(state.get("conflict_reports") or [])
        }
        review_reports_by_chapter = {
            int(item.get("chapter_index", 0) or 0): item
            for item in list(state.get("chapter_review_reports") or [])
        }
        tasks_by_chapter = {
            task.chapter_index: task
            for task in (ChapterGenerationTask.model_validate(item) for item in state.get("chapter_tasks") or [])
        }
        for issue in review.issues:
            if issue.issue_type != "unresolved_review_error":
                continue
            for chapter in enhanced:
                if issue.chapter_index and chapter.chapter_index != issue.chapter_index:
                    continue
                warning = "自动复核待确认：" + (issue.detail or "请核对本章内容。")[:240]
                if warning not in chapter.quality_signals.warnings:
                    chapter.quality_signals.warnings.append(warning)
        chapter_metadatas = []
        for chapter in enhanced:
            chapter_metadatas.append(
                _chapter_metadata(
                    chapter,
                    digest_mode=state.get("digest_mode") or "",
                    claim_ledger=claim_ledgers_by_chapter.get(chapter.chapter_index),
                    claim_evidence_map=claim_maps_by_chapter.get(chapter.chapter_index),
                    conflict_report=conflict_reports_by_chapter.get(chapter.chapter_index),
                    chapter_review_report=review_reports_by_chapter.get(chapter.chapter_index),
                    task=tasks_by_chapter.get(chapter.chapter_index),
                )
            )
        cover_artifact = dict(state.get("cover_artifact") or {})
        cover_markdown = str(state.get("cover_markdown") or "").strip()
        merged_markdown = build_merged_markdown(
            chapter_metadatas,
            document_context=dict(state.get("document_context") or {}),
            cover_markdown=cover_markdown,
        )
        elapsed_ms = int((perf_counter() - started_at) * 1000)
        update_knowledge_build_status(
            state["course_id"],
            requested_at=state["requested_at"],
            build_group_id=state.get("build_group_id") or None,
            status="running",
            stage="merge_reviewed",
            digest_mode=state.get("digest_mode") or None,
            staged_chapter_count=len(chapter_metadatas),
            current_stage_description=(
                "整本文档检查完成，准备发布。"
                if review.decision == "publish"
                else f"整本文档检查完成，带 {len(review.issues)} 个 warning 发布。"
            ),
            draft_available=bool(merged_markdown.strip()),
        )
        update_knowledge_build_merge_preview(
            state["course_id"],
            requested_at=state["requested_at"],
            build_group_id=state.get("build_group_id") or None,
            merge_preview={
                "latest_chapter_titles": [chapter["title"] for chapter in chapter_metadatas],
                "draft_excerpt": build_draft_excerpt(merged_markdown, max_chars=1600),
            },
        )
        append_knowledge_build_recent_event(
            state["course_id"],
            requested_at=state["requested_at"],
            build_group_id=state.get("build_group_id") or None,
            event={
                "stage": "merge_reviewed",
                "summary": f"合并检查完成，决策：{review.decision}，问题数：{len(review.issues)}。",
                "created_at": utcnow(),
            },
        )
        await publish_docgen_progress(
            context,
            state=state,
            stage="merge_reviewed",
            payload={
                "chapter_count": len(chapter_metadatas),
                "decision": review.decision,
                "issue_count": len(review.issues),
            },
        )
        return {
            "chapter_metadatas": chapter_metadatas,
            "cover_artifact": dict(cover_artifact or {}),
            "cover_markdown": cover_markdown,
            "merged_markdown": merged_markdown,
            "enriched_markdown": merged_markdown,
            "merge_review_report": review.model_dump(mode="json"),
            "merge_review_ms": elapsed_ms,
        }

    return merge_review_node


__all__ = ["build_merge_review_node"]
