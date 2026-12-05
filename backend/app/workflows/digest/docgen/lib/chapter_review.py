"""Chapter-level review for enhanced DocGen drafts."""

from __future__ import annotations

from app.shared.infra.tools.builtin.markdown_processing import count_words
from app.workflows.digest.docgen.lib.presentation_policy import find_docgen_presentation_issues
from app.workflows.digest.docgen.lib.models import (
    ChapterGenerationTask,
    ChapterReviewReport,
    ClaimEvidenceMap,
    ClaimLedger,
    ConflictReport,
    EnhancedChapterDraft,
    ReviewAction,
    ReviewedChapterDraft,
)
from app.workflows.digest.docgen.lib.quality import evidence_support_score
from app.workflows.digest.docgen.lib.unit_tests import unit_test_structure_issues


def _chapter_anchor(draft: EnhancedChapterDraft) -> str:
    return draft.title or f"chapter:{draft.chapter_index}"


def _rule_review_chapter(
    *,
    draft: EnhancedChapterDraft,
    task: ChapterGenerationTask | None,
    claim_ledger: ClaimLedger | None,
    claim_evidence_map: ClaimEvidenceMap | None,
    conflict_report: ConflictReport | None,
    digest_mode: str = "",
) -> tuple[ReviewedChapterDraft, ChapterReviewReport, list[ReviewAction]]:
    """执行无需 LLM 的章节复核兜底。

    规则复核只检查确定性的证据、长度、结构、渲染和冲突信号。
    教学语义覆盖由 Writer 提示词负责，不能用字符片段命中率代替。
    """

    del digest_mode
    task = task or ChapterGenerationTask(chapter_index=draft.chapter_index, confirmed_title=draft.title)
    coverage_score = 0.0
    missing: list[str] = []
    support_score = evidence_support_score(claim_evidence_map or ClaimEvidenceMap(chapter_index=draft.chapter_index))
    quality_score = draft.quality_signals.quality_score or 0.0
    word_count = count_words(draft.markdown)
    warnings: list[str] = []
    actions: list[ReviewAction] = []
    scope_constraints = [
        "不得补入其他章节的知识对象；如果材料里出现 forbidden_scope 中的主题，只能一句带过作为前后联系，不能新增为独立小节。"
    ] if task.forbidden_scope else []
    rendering_issues = find_docgen_presentation_issues(draft.markdown)
    if rendering_issues:
        warnings.extend(rendering_issues)
        actions.append(
            ReviewAction(
                action_id=f"review_ch{draft.chapter_index:02d}_surface_rendering",
                action_type="surface_patch",
                chapter_index=draft.chapter_index,
                severity="warning",
                reason="Markdown 展示与学习结构异常：" + "；".join(rendering_issues),
                target_anchor=_chapter_anchor(draft),
                instruction="修复 Markdown 展示结构与学习块完整性，包括标题层级、加粗/高亮闭合、表格、callout、代码块、公式、Mermaid、长段落、过长列表，以及例题/练习的题目、解析和答案字段。",
                constraints=[
                    "不得新增无依据知识点。",
                    "不得改变章节标题和章节顺序。",
                    "例题或练习缺少字段时，只能基于章节已有内容、执行合同或材料证据补齐。",
                    "优先调整 Markdown 标记、空行、fenced block 边界、阅读分组和安全高亮表达。",
                    *scope_constraints,
                ],
                expected_effect="章节 Markdown 可以稳定渲染，并且重点、提示块、表格、代码块、公式、Mermaid、例题和练习都能清晰显示。",
            )
        )
    warnings.extend(unit_test_structure_issues(draft.markdown)[:4])
    # Example density, training-chapter role, self-check completeness and task
    # taxonomy are semantic judgments. They are handled by the structured LLM
    # review prompt, not by local keyword matching.
    if support_score < task.evidence_support_threshold and list((claim_ledger or ClaimLedger()).items or []):
        warnings.append("部分主张证据支撑偏弱。")
        actions.append(
            ReviewAction(
                action_id=f"review_ch{draft.chapter_index:02d}_evidence",
                action_type="record_only",
                chapter_index=draft.chapter_index,
                severity="warning",
                reason="主张证据支撑低于阈值。",
                target_anchor=_chapter_anchor(draft),
                instruction="记录低支撑主张及现有来源映射，后续资料补充或人工复核时优先检查。",
                constraints=[
                    "不得为了提高启发式分数而生成免责声明或重复正文。",
                    "不得把本地资料没有覆盖的内容伪装成材料原文。",
                    "warning、support score 和 claim/evidence 映射必须保留在 manifest。",
                    *scope_constraints,
                ],
                expected_effect="低支撑信号保持可见，但不触发一次无法获得新证据的冗余模型改写。",
            )
        )
    if word_count < task.min_word_count:
        warnings.append(f"章节偏短：当前约 {word_count} 字，低于计划的 {task.min_word_count} 字。")
    unresolved_conflicts = int((conflict_report or ConflictReport()).unresolved_count or 0)
    if unresolved_conflicts > 0:
        warnings.append("仍存在未解决的低证据或冲突提示。")
    report = ChapterReviewReport(
        report_id=f"ch{draft.chapter_index:02d}_review",
        chapter_index=draft.chapter_index,
        passed=True,
        coverage_score=coverage_score,
        coverage_evaluated=False,
        evidence_support_score=support_score,
        quality_score=quality_score,
        missing_elements=missing,
        warnings=warnings,
        fallback_used=False,
    )
    reviewed = ReviewedChapterDraft.model_validate(
        {
            **draft.model_dump(mode="json"),
            "review_report_ref": report.report_id,
            "warnings": [*draft.warnings, *warnings],
            "patched": False,
        }
    )
    return reviewed, report, actions


async def review_chapter(
    *,
    draft: EnhancedChapterDraft,
    task: ChapterGenerationTask | None,
    claim_ledger: ClaimLedger | None,
    claim_evidence_map: ClaimEvidenceMap | None,
    conflict_report: ConflictReport | None,
    digest_mode: str = "",
    guideline_summary: dict | None = None,
    dispatch_item: dict | None = None,
    chapter_contract: dict | None = None,
    evidence_items: list[dict] | None = None,
    learner_profile_text: str = "",
) -> tuple[ReviewedChapterDraft, ChapterReviewReport, list[ReviewAction]]:
    """Validate one chapter with deterministic guardrails after the writer pass."""

    del guideline_summary, dispatch_item, chapter_contract, evidence_items, learner_profile_text

    rule_reviewed, rule_report, rule_actions = _rule_review_chapter(
        draft=draft,
        task=task,
        claim_ledger=claim_ledger,
        claim_evidence_map=claim_evidence_map,
        conflict_report=conflict_report,
        digest_mode=digest_mode,
    )
    report = rule_report.model_copy(
        update={
            "review_mode": "rule_guardrail",
            "llm_action_count": 0,
            "rule_action_count": len(rule_actions),
        }
    )
    reviewed = ReviewedChapterDraft.model_validate(
        {
            **rule_reviewed.model_dump(mode="json"),
            "review_report_ref": report.report_id,
        }
    )
    return reviewed, report, rule_actions


__all__ = ["review_chapter"]
