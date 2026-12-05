"""Knowledge-domain API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import PageParams


class DocGenBuildRequest(BaseModel):
    """Trigger knowledge-doc generation."""

    image_understanding_enabled: bool | None = Field(default=None, description="Use the independent multimodal docs lane; omitted uses the saved course preference.")
    resume_build: bool = Field(default=False, description="Continue the interrupted build using its saved completed work.")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "file_ids": ["file_xxx", "file_yyy"],
                "prompt": "Generate review-oriented notes",
                "embedding_resolution": "rebuild",
                "build_type": "docs",
            }
        }
    )

    file_ids: list[str] | None = Field(
        default=None,
        description=(
            "Optional parsed raw file IDs; omitted means auto-pick all available ready files for "
            "the course. Ignored when `confirmed_plan_id` is provided."
        ),
    )
    prompt: str | None = Field(
        default=None,
        description=(
            "Optional user instruction for doc generation. Ignored when `confirmed_plan_id` is "
            "provided and the confirmed plan already freezes the build goal."
        ),
    )
    embedding_resolution: Literal["rebuild", "disable"] | None = Field(
        default=None,
        description="Optional course-level embedding resolution chosen after a precheck conflict.",
    )
    build_type: Literal["docs"] = Field(
        default="docs",
        description=(
            "Build type. Public builds generate knowledge docs and may sync the graph according to settings."
        ),
    )
    confirmed_plan_id: str | None = Field(
        default=None,
        description=(
            "Planner-generated and confirmed build plan ID. `docs` builds require this field; "
            "when provided, the build uses the frozen file selection, chapter plan, and User prompt."
        ),
    )

class KnowledgeUnitsQueryRequest(PageParams):
    """Paginated KnowledgeUnit query."""

    knowledge_unit_type: str | None = Field(default=None, description="Optional KnowledgeUnit type filter.")


class KnowledgeUnitDetailRequest(BaseModel):
    """KnowledgeUnit detail query."""

    knowledge_unit_id: int = Field(description="KnowledgeUnit ID.")

    @model_validator(mode="after")
    def _normalize_knowledge_unit_id(self) -> "KnowledgeUnitDetailRequest":
        self.knowledge_unit_id = int(self.knowledge_unit_id)
        return self


class KnowledgeUnitRelationsRequest(BaseModel):
    """KnowledgeUnit relation query."""

    knowledge_unit_id: int = Field(description="KnowledgeUnit ID.")
    direction: Literal["both", "incoming", "outgoing"] = Field(default="both")
    edge_type: str | None = Field(default=None, description="Optional relation type filter.")


class KnowledgeUnitPathRequest(BaseModel):
    """KnowledgeUnit path query."""

    source_knowledge_unit_id: int = Field(description="Path start KnowledgeUnit ID.")
    target_knowledge_unit_id: int = Field(description="Path target KnowledgeUnit ID.")
    edge_type: str | None = Field(default=None, description="Optional relation type filter.")
    max_depth: int = Field(default=4, ge=1, le=8)


class KnowledgeSubgraphRequest(BaseModel):
    """Focus subgraph query."""

    center_knowledge_unit_id: int | None = Field(default=None, description="Optional center KnowledgeUnit ID.")
    topic: str | None = Field(default=None, description="Optional topic/name text filter.")
    edge_type: str | None = Field(default=None, description="Optional relation type filter.")
    hops: int = Field(default=1, ge=0, le=3)
    limit: int = Field(default=80, ge=1, le=300)


class KnowledgeRelationExplanationRequest(BaseModel):
    """Explain a relation path with evidence snippets."""

    source_knowledge_unit_id: int
    target_knowledge_unit_id: int
    edge_type: str | None = None
    max_depth: int = Field(default=3, ge=1, le=6)


class KnowledgeOverviewRequest(BaseModel):
    """Aggregated knowledge overview query."""

    include: list[str] | None = Field(
        default=None,
        description="Optional sections to include. Omit for default full payload.",
    )
    full: bool = Field(
        default=True,
        description="Whether to return full payload. Current implementation favors full payload.",
    )


class ChunkContextRequest(BaseModel):
    """Chat chunk context query."""

    chunk_id: int = Field(description="Document chunk ID.")


class RetrievalDebugRequest(BaseModel):
    """Debug query for course knowledge retrieval."""

    query: str = Field(min_length=1, description="Query text used for local course retrieval.")
    top_k: int = Field(default=5, ge=1, le=20, description="Maximum chunks to return.")
    enable_rerank: bool = Field(default=True, description="Whether to use the configured rerank model.")
    preview_chars: int = Field(
        default=600,
        ge=120,
        le=2000,
        description="Maximum content preview characters per chunk.",
    )

    @model_validator(mode="after")
    def _normalize_query(self) -> "RetrievalDebugRequest":
        self.query = self.query.strip()
        if not self.query:
            raise ValueError("query must not be empty")
        return self


class RetrievalDebugItem(BaseModel):
    """One retrieved chunk surfaced by the retrieval debug endpoint."""

    chunk_id: int
    file_id: str
    title: str
    header_path: str
    score: float
    source: str
    content_chars: int
    content_preview: str


class RetrievalDebugResponse(BaseModel):
    """Debug payload for one course knowledge retrieval call."""

    course_id: str
    query: str
    top_k: int
    enable_rerank: bool
    elapsed_ms: int
    result_count: int
    notice: str | None = Field(default=None, description="Reason retrieval was skipped, when applicable.")
    items: list[RetrievalDebugItem] = Field(default_factory=list)


class KnowledgeBuildPrecheckConflictData(BaseModel):
    """Structured payload for one build-precheck conflict."""

    reason: str = Field(description="Stable reason code for the precheck conflict.")
    course_model: str | None = Field(default=None, description="Course-bound embedding model, if any.")
    course_dim: int | None = Field(default=None, description="Course-bound embedding dimension, if any.")
    runtime_model: str | None = Field(default=None, description="Current runtime embedding model, if any.")
    runtime_dim: int | None = Field(default=None, description="Current runtime embedding dimension, if any.")
    requires_full_rebuild: bool = Field(
        default=False,
        description="Whether restoring vector mode requires a full rebuild.",
    )
    vector_enabled_after_continue: bool = Field(
        default=False,
        description="Whether vector mode stays enabled after continuing without rebuild.",
    )


class CourseVectorStatusResponse(BaseModel):
    """Course-level vector capability status shown to the UI."""

    mode: str = Field(default="enabled", description="enabled / disabled")
    notice: str | None = Field(default=None, description="User-facing vector capability notice.")
    embedding_model: str | None = Field(default=None, description="Current course-bound embedding model, if any.")
    vector_table: str | None = Field(default=None, description="Current course-scoped vector index reference, if any.")


class CourseVectorIndexRebuildResponse(BaseModel):
    """Result of rebuilding and verifying the current course vector index."""

    status: Literal["ready", "rebuilt"] = Field(description="Verified vector-index state.")
    indexed_chunk_count: int = Field(ge=0, description="Number of chunks verified during this rebuild.")
    vector_status: CourseVectorStatusResponse = Field(
        default_factory=CourseVectorStatusResponse,
        description="Refreshed course-level vector capability status.",
    )


class DocGenBuildData(BaseModel):
    """Knowledge docs build response data."""

    image_understanding_enabled: bool = Field(default=False, description="Effective image-understanding mode frozen for this build.")
    resume_checkpoint_id: str | None = Field(default=None, description="Checkpoint lineage for this build, if storage is available.")

    accepted_file_ids: list[str] = Field(default_factory=list, description="Accepted ready raw file IDs.")
    prompt: str | None = Field(
        default=None,
        description="Effective user prompt for the docs build after planner overrides are applied.",
    )
    ready_file_count: int = Field(default=0, description="Current ready file count for this course.")
    requested_at: datetime = Field(description="Build request timestamp.")
    vector_status: CourseVectorStatusResponse = Field(
        default_factory=CourseVectorStatusResponse,
        description="Current course-level vector capability status.",
    )
    planner_session_id: str | None = Field(default=None, description="Planner session id bound to this build.")
    confirmed_plan_id: str | None = Field(default=None, description="Confirmed build plan id bound to this build.")
    digest_mode: str | None = Field(default=None, description="Digest mode frozen in the confirmed build plan.")
    model_override: str | None = Field(default=None, description="Concrete runtime model selected for this build, if any.")


class DocGenBuildCancelData(BaseModel):
    """Result of cancelling the active knowledge build."""

    course_id: str
    status: str = "cancelled"
    cancelled_task_count: int = 0
    requested_at: datetime | None = None
    message: str = "已终止当前知识构建。"


class KnowledgeGraphBuildData(BaseModel):
    """Knowledge graph rebuild response data."""

    course_id: str = Field(description="Course ID.")
    status: str = Field(default="accepted", description="accepted / running")
    requested_at: datetime = Field(description="Graph build request timestamp.")
    build_group_id: str | None = Field(default=None, description="Runtime build group id.")
    build_session_id: str | None = Field(default=None, description="Graph sync session id.")
    source_file_ids: list[str] = Field(default_factory=list, description="Persisted source raw file IDs from the docs manifest.")
    message: str = Field(default="已开始重建知识图谱。", description="User-facing response message.")


class BuildSampleCardResponse(BaseModel):
    """Lightweight preview card shown while digest is building."""

    title: str
    card_type: str = Field(description="mode / topic / concept / procedure / skill")
    summary: str


class BuildPreviewNodeResponse(BaseModel):
    """One lightweight node preview surfaced during digest polling."""

    name: str
    knowledge_unit_type: str = Field(description="Standard KnowledgeUnit type")


class BuildPreviewChapterProgressResponse(BaseModel):
    """Per-chapter runtime progress shown while docgen is building."""

    chapter_index: int
    title: str
    status: str = Field(description="planned / researching / researched / drafting / drafted / completed")
    source_count: int = 0
    local_hits: int = 0
    web_hits: int = 0
    query_count: int = 0
    word_count: int = 0
    fallback_used: bool = False


class BuildPreviewRecentEventResponse(BaseModel):
    """Recent build events surfaced in the docs waiting UI."""

    stage: str
    chapter_index: int | None = None
    title: str | None = None
    summary: str
    created_at: datetime | None = None
    domains: list[str] = Field(default_factory=list, description="Top domains touched by this event, when applicable.")
    source_titles: list[str] = Field(default_factory=list, description="Short source titles surfaced for this event.")
    source_urls: list[str] = Field(default_factory=list, description="Representative URLs surfaced for this event.")


class BuildPreviewChapterPreviewResponse(BaseModel):
    """Per-chapter live preview surfaced while docgen is progressing."""

    chapter_index: int
    title: str
    status: str = Field(description="planned / generating / generated / enhancing / enhanced / reviewing / reviewed / completed")
    excerpt: str = Field(default="", description="Latest readable excerpt for the chapter preview.")
    latest_headings: list[str] = Field(default_factory=list, description="Recent section headings extracted from the chapter preview.")
    word_count: int = 0
    source_count: int = 0
    updated_at: datetime | None = Field(default=None, description="When this chapter preview was last refreshed.")


class BuildPreviewMergePreviewResponse(BaseModel):
    """Whole-document live preview surfaced before final publish."""

    latest_chapter_titles: list[str] = Field(default_factory=list, description="Latest resolved chapter titles in the merged preview.")
    draft_excerpt: str = Field(default="", description="Short excerpt from the current merged preview.")
    updated_at: datetime | None = Field(default=None, description="When the merged preview was last refreshed.")


class KnowledgeBuildPreviewResponse(BaseModel):
    """Human-facing preview payload for ongoing digest builds."""

    current_stage_description: str | None = Field(default=None, description="Friendly description of the current build stage.")
    digest_mode: str | None = Field(default=None, description="sprint / systematic")
    mode_reason: str | None = Field(default=None, description="Why the current digest mode was selected.")
    processed_chunks: int = Field(default=0, description="How many section chunks have been processed so far.")
    total_chunks: int = Field(default=0, description="Total number of section chunks for this build.")
    doc_sync_section_count: int = Field(default=0, description="How many knowledge-doc sections were analyzed during docs-sync.")
    doc_sync_llm_section_count: int = Field(default=0, description="How many docs-sync sections attempted structured LLM extraction.")
    discovered_node_count: int = Field(default=0, description="Current discovered knowledge-node count.")
    discovered_node_types: dict[str, int] = Field(default_factory=dict, description="Node counts by node type.")
    sample_nodes: list[BuildPreviewNodeResponse] = Field(default_factory=list, description="Sample discovered nodes.")
    sample_cards: list[BuildSampleCardResponse] = Field(default_factory=list, description="Small preview cards for the waiting UI.")
    plan: str | None = Field(default=None, description="Confirmed build plan for the current build.")
    chapter_progress: list[BuildPreviewChapterProgressResponse] = Field(default_factory=list, description="Per-chapter progress for the current build.")
    recent_events: list[BuildPreviewRecentEventResponse] = Field(default_factory=list, description="Recent research / writing / publishing events for this build.")
    chapter_previews: list[BuildPreviewChapterPreviewResponse] = Field(default_factory=list, description="Readable per-chapter live previews for the build workspace.")
    merge_preview: BuildPreviewMergePreviewResponse | None = Field(default=None, description="Merged whole-document preview before final publish.")
    latest_chapter_titles: list[str] = Field(default_factory=list, description="Recently staged or published chapter titles.")
    draft_excerpt: str = Field(default="", description="Short excerpt from the current draft markdown, if any.")


class KnowledgeBuildMetricsResponse(BaseModel):
    """Compact build diagnostics used by polling UIs."""

    llm_total_calls: int = Field(default=0, description="Total LLM calls recorded for the current build session.")
    failed_llm_call_count: int = Field(default=0, description="Failed LLM call count for the current build session.")
    llm_avg_latency_ms: float = Field(default=0.0, description="Average LLM latency in milliseconds.")
    call_count_by_lane: dict[str, int] = Field(default_factory=dict, description="LLM call count grouped by workflow lane.")


class KnowledgeGraphBuildMetricsResponse(BaseModel):
    """Stable graph-build metrics used by docs and graph progress UIs."""

    processed_chunks: int = Field(default=0, description="Legacy parsed-file chunk count; docs-sync builds keep this at 0.")
    doc_sync_section_count: int = Field(default=0, description="Knowledge-doc sections analyzed by kg_doc_sync.")
    doc_sync_unit_changes: int = Field(default=0, description="Knowledge units created or updated by docs-sync.")
    doc_sync_edge_changes: int = Field(default=0, description="Graph edges created or updated by docs-sync.")
    doc_sync_rule_fallback_attempt_count: int = Field(default=0, description="Section LLM failures that attempted local rule fallback.")
    doc_sync_rule_fallback_success_count: int = Field(default=0, description="Section LLM failures recovered by local rule fallback.")
    elapsed_ms: int = Field(default=0, description="Elapsed milliseconds for the latest graph-sync step.")
    revision_no: int = Field(default=0, description="Knowledge graph revision number produced by the latest docs-sync.")
    last_synced_doc_version_no: int = Field(default=0, description="Knowledge document version number last synced into the graph.")
    knowledge_doc_source: str | None = Field(default=None, description="Source of the knowledge document markdown used for docs-sync.")
    knowledge_doc_chapter_count: int = Field(default=0, description="Knowledge document chapter count seen by docs-sync.")
    source_ref_count: int = Field(default=0, description="Structured provenance refs written by the latest graph sync.")
    backbone_unit_count: int = Field(default=0, description="Knowledge units seeded from DocGen document_backbone; kept for compatibility, currently should be 0.")
    backbone_edge_count: int = Field(default=0, description="Knowledge edges added from DocGen document_backbone between already extracted units.")
    stitched_edge_count: int = Field(default=0, description="No-LLM relation-stitching edges added before graph persistence.")
    section_local_stitch_edge_count: int = Field(default=0, description="Edges stitched inside the same section to reduce isolated units.")
    mention_stitch_edge_count: int = Field(default=0, description="Edges stitched from explicit cross-unit mentions in extracted text.")
    graph_isolated_unit_count: int = Field(default=0, description="Extracted units with zero incident edges after relation stitching.")
    graph_component_count: int = Field(default=0, description="Undirected connected component count after relation stitching.")
    graph_largest_component_unit_count: int = Field(default=0, description="Largest connected component size after relation stitching.")
    graph_active_unit_count: int = Field(default=0, description="Extracted active-unit count used for graph health metrics.")
    graph_active_edge_count: int = Field(default=0, description="Extracted active-edge count used for graph health metrics.")
    graph_avg_degree: float = Field(default=0.0, description="Average undirected degree after relation stitching.")
    graph_isolated_unit_pct: float = Field(default=0.0, description="Percentage of extracted units with no incident edge after relation stitching.")
    stable_anchor_count: int = Field(default=0, description="Stable graph anchors seen during the latest docs-sync.")
    deprecated_unit_count: int = Field(default=0, description="Knowledge units deprecated by the latest docs-sync.")
    deprecated_edge_count: int = Field(default=0, description="Knowledge edges deprecated by the latest docs-sync.")
    prefetch_status: str | None = Field(default=None, description="DocGen-side KG prefetch status for the latest auto sync.")
    prefetch_section_count: int = Field(default=0, description="Section payloads produced by the DocGen-side KG prefetch.")
    prefetch_reused_section_count: int = Field(default=0, description="Prefetched section payloads reused by final graph sync.")
    prefetch_catchup_section_count: int = Field(default=0, description="Final sections that required normal catch-up extraction.")
    prefetch_stale_section_count: int = Field(default=0, description="Prefetched section payloads discarded because final content changed.")
    prefetch_failed_section_count: int = Field(default=0, description="Prefetch section payloads that failed before final graph sync.")


class KnowledgeBuildStatusResponse(BaseModel):
    """Minimal runtime metadata exposed to clients for docs polling."""

    image_understanding_enabled: bool = False
    resume_available: bool = Field(default=False, description="Whether this build has a saved continuation record.")

    status: str = Field(description="idle / accepted / running / publishing / completed / failed / cancelled")
    requested_at: datetime = Field(description="Build request timestamp.")
    stage: str = Field(description="Current lifecycle stage for the build.")
    error_message: str | None = Field(default=None, description="Build failure or cancellation reason.")
    draft_available: bool = Field(default=False, description="Whether a staging draft is currently available.")
    progress_pct: int = Field(default=0, description="Persisted backend progress percentage for the current build.")
    planner_session_id: str | None = Field(default=None, description="Planner session id bound to the current build.")
    confirmed_plan_id: str | None = Field(default=None, description="Confirmed build plan id bound to the current build.")
    digest_mode: str | None = Field(default=None, description="Digest mode for the current build.")
    mode_reason: str | None = Field(default=None, description="Reason for the current digest mode.")
    current_stage_description: str | None = Field(default=None, description="Friendly description of the current build stage.")


class KnowledgeBuildLaneRuntimeResponse(BaseModel):
    """One runtime lane snapshot used by polling clients."""

    image_understanding_enabled: bool = False

    lane: Literal["aggregate", "docgen", "graph"]
    build_group_id: str | None = Field(default=None, description="Shared build-group identifier across related lanes.")
    status: str = Field(description="idle / accepted / running / completed / failed / cancelled / skipped / partial_failed")
    stage: str = Field(description="Current lifecycle stage for this lane.")
    started_at: datetime | None = Field(default=None, description="Lane start timestamp.")
    finished_at: datetime | None = Field(default=None, description="Lane finish timestamp when terminal.")
    requested_at: datetime | None = Field(default=None, description="Original request timestamp for this lane.")
    error_message: str | None = Field(default=None, description="Lane failure or cancellation reason.")
    progress_pct: int = Field(default=0, description="Backend progress percentage for this lane.")
    current_stage_description: str | None = Field(default=None, description="Friendly description of the current lane stage.")
    metrics: dict[str, object] = Field(default_factory=dict, description="Compact metrics for this lane.")


class KnowledgeBuildRuntimeResponse(BaseModel):
    """Unified runtime response for aggregate/docgen/graph lanes."""

    build_group_id: str | None = Field(default=None, description="Shared build-group identifier across related lanes.")
    docs_ready: bool = Field(default=False, description="Whether the published knowledge document is available.")
    graph_status: str = Field(default="idle", description="Stable graph lane status used by clients.")
    graph_unhealthy: bool = Field(default=False, description="Whether graph sync reached an unhealthy terminal state.")
    training_unlocked: bool = Field(default=False, description="Whether training entry points may be unlocked.")
    aggregate: KnowledgeBuildLaneRuntimeResponse | None = Field(default=None, description="Aggregate runtime across all required lanes.")
    docgen: KnowledgeBuildLaneRuntimeResponse | None = Field(default=None, description="DocGen lane runtime.")
    graph: KnowledgeBuildLaneRuntimeResponse | None = Field(default=None, description="Graph lane runtime.")
    docgen_preview: KnowledgeBuildPreviewResponse | None = Field(default=None, description="DocGen-oriented preview payload for waiting UIs.")
    docgen_metrics: KnowledgeBuildMetricsResponse | None = Field(default=None, description="DocGen-oriented live diagnostics for waiting UIs.")
    graph_metrics: KnowledgeGraphBuildMetricsResponse = Field(default_factory=KnowledgeGraphBuildMetricsResponse, description="Stable graph-build metrics for progress UIs.")


class DocGenGetResponse(BaseModel):
    """Knowledge docs get response."""

    exists: bool = Field(description="Whether a merged knowledge document exists.")
    markdown: str = Field(default="", description="Merged markdown content.")
    updated_at: datetime | None = Field(default=None, description="Last updated time of the merged markdown.")
    source_file_ids: list[str] = Field(default_factory=list, description="Source raw file IDs used by the published docs.")
    prompt: str | None = Field(default=None, description="User prompt used for the published docs.")
    draft_markdown: str = Field(default="", description="Current staging draft markdown content, if available.")
    draft_updated_at: datetime | None = Field(default=None, description="Last updated time of the staging draft.")
    build: KnowledgeBuildStatusResponse | None = Field(default=None, description="Current or most recent build metadata.")
    build_preview: KnowledgeBuildPreviewResponse | None = Field(
        default=None,
        description="Lightweight preview payload for the ongoing build, surfaced through the docs polling endpoint.",
    )
    build_metrics: KnowledgeBuildMetricsResponse | None = Field(
        default=None,
        description="Compact live build diagnostics surfaced through the docs polling endpoint.",
    )
    vector_status: CourseVectorStatusResponse = Field(
        default_factory=CourseVectorStatusResponse,
        description="Current course-level vector capability status.",
    )
    planner_session_id: str | None = Field(default=None, description="Planner session id bound to this build.")
    confirmed_plan_id: str | None = Field(default=None, description="Confirmed build plan id bound to this build.")
    digest_mode: str | None = Field(default=None, description="Digest mode frozen in the confirmed build plan.")


class KnowledgeDocPublishedHeadingResponse(BaseModel):
    """One root-level heading in the published Markdown."""

    id: str = Field(description="Stable heading id matching the frontend Markdown renderer.")
    text: str = Field(description="Rendered heading text used to derive the id.")
    level: int = Field(ge=1, le=6, description="Markdown heading level.")
    chunk_index: int = Field(ge=0, description="Zero-based chunk containing this heading.")


class KnowledgeDocPublishedChunkSummary(BaseModel):
    """Lightweight metadata for one published Markdown chunk."""

    chunk_index: int = Field(ge=0, description="Zero-based chunk index.")
    chapter_index: int = Field(description="DocGen chapter index represented by this chunk.")
    title: str = Field(description="Published chapter title.")
    heading_id: str = Field(description="Stable id of the chapter H1 heading.")
    char_count: int = Field(ge=0, description="Exact number of Markdown characters in this chunk.")


class KnowledgeDocsPublishedManifestResponse(BaseModel):
    """Version-pinned table of contents for the current published document."""

    exists: bool = Field(default=False, description="Whether a current publication exists.")
    publication_id: str | None = Field(
        default=None,
        description="Opaque id for the exact current publication and overlay snapshot.",
    )
    version_no: int = Field(default=0, ge=0, description="Published DocGen version number.")
    updated_at: datetime | None = Field(default=None, description="Publication update timestamp.")
    chunks: list[KnowledgeDocPublishedChunkSummary] = Field(
        default_factory=list,
        description="Ordered chapter chunks; concatenating their Markdown preserves the source exactly.",
    )
    headings: list[KnowledgeDocPublishedHeadingResponse] = Field(
        default_factory=list,
        description="Ordered root-level heading index across all chunks.",
    )


class KnowledgeDocPublishedChunkResponse(BaseModel):
    """One chunk from an exact current publication snapshot."""

    publication_id: str = Field(description="Publication id supplied by the manifest.")
    version_no: int = Field(ge=1, description="Published DocGen version number.")
    chunk_index: int = Field(ge=0, description="Zero-based chunk index.")
    chapter_index: int = Field(description="DocGen chapter index represented by this chunk.")
    title: str = Field(description="Published chapter title.")
    markdown: str = Field(description="Unmodified Markdown slice for this chunk.")
    headings: list[KnowledgeDocPublishedHeadingResponse] = Field(
        default_factory=list,
        description="Root-level headings contained in this chunk.",
    )


class KnowledgeDocSelectionContext(BaseModel):
    """Context captured around one selected knowledge-doc fragment."""

    selected_text: str = Field(default="", max_length=2000)
    anchor_id: str = Field(default="", max_length=160)
    anchor_title: str | None = Field(default=None, max_length=240)
    heading_path: list[str] = Field(default_factory=list)
    before_text: str | None = Field(default=None, max_length=1000)
    after_text: str | None = Field(default=None, max_length=1000)
    section_title: str | None = Field(default=None, max_length=240)
    section_excerpt: str | None = Field(default=None, max_length=5000)
    section_truncated: bool = False
    local_context_truncated: bool = False


class KnowledgeDocInteractiveSelectionRequest(BaseModel):
    """Generate an interactive HTML block from a document text selection."""

    anchor_id: str = Field(min_length=1, max_length=160)
    selected_text: str = Field(min_length=1, max_length=2000)
    prompt: str | None = Field(default=None, max_length=1000)
    model: str | None = Field(default=None, max_length=120)
    client_reference_id: str | None = Field(default=None, max_length=160)
    force_regenerate: bool = False
    replace_overlay_id: str | None = Field(default=None, max_length=180)
    selection_context: KnowledgeDocSelectionContext | None = None

    @model_validator(mode="after")
    def _normalize_selection(self) -> "KnowledgeDocInteractiveSelectionRequest":
        self.anchor_id = self.anchor_id.strip()
        self.selected_text = self.selected_text.strip()
        self.prompt = (self.prompt or "").strip() or None
        self.model = (self.model or "").strip() or None
        self.client_reference_id = (self.client_reference_id or "").strip() or None
        self.replace_overlay_id = (self.replace_overlay_id or "").strip() or None
        if not self.anchor_id:
            raise ValueError("anchor_id must not be empty")
        if not self.selected_text:
            raise ValueError("selected_text must not be empty")
        return self


class KnowledgeDocInteractiveSelectionResponse(BaseModel):
    """Generated interactive HTML asset anchored back into a knowledge-doc section."""

    overlay_id: str
    anchor_id: str
    title: str
    asset_path: str
    preview_url: str
    link_markdown: str
    version_no: int = 0
    widget_type: str = ""
    widget_outline: dict[str, object] = Field(default_factory=dict)
    widget_config: dict[str, object] = Field(default_factory=dict)
    language_directive: str = ""


class KnowledgeUnitResponse(BaseModel):
    """KnowledgeUnit list item."""

    id: int
    course_id: str
    knowledge_unit_type: str
    knowledge_unit_type_label: str = ""
    canonical_name: str
    status: str
    confidence: float
    type_confidence: float = 1.0
    type_source: str = "llm"
    created_at: datetime
    updated_at: datetime


class EvidenceSummary(BaseModel):
    """Evidence summary used in node detail."""

    id: int
    file_id: str
    chunk_id: int
    quote_text: str
    evidence_role: str
    field_scope: str
    confidence: float


class ChunkContextResponse(BaseModel):
    """Chat chunk context response."""

    chunk_id: int
    file_id: str
    document_title: str
    chunk_title: str
    chunk_header_path: str
    chunk_content: str


class AliasItem(BaseModel):
    """Node alias item."""

    id: int
    alias: str
    language: str
    source: str
    confidence: float
    is_primary: bool


class IncidentEdgeItem(BaseModel):
    """Incident edge item."""

    id: int
    edge_type: str
    edge_type_label: str = ""
    direction: str = Field(description="outgoing or incoming.")
    other_node_id: int
    other_node_name: str
    other_node_type: str
    other_node_type_label: str = ""
    confidence: float


class KnowledgeGraphSourceRefResponse(BaseModel):
    """Structured source reference for a graph unit or edge."""

    id: int
    entity_type: str
    entity_id: int
    sync_run_id: int | None = None
    knowledge_document_id: int | None = None
    chapter_index: int = 0
    chapter_title: str | None = None
    doc_version_no: int = 0
    graph_revision_no: int = 0
    source_kind: str = ""
    anchor: str = ""
    source_file_ids: list[str] = Field(default_factory=list)
    quote_text: str = ""
    confidence: float = 1.0
    created_at: datetime


class NodeRevisionItem(BaseModel):
    """Current revision content for a knowledge node."""

    title: str
    summary: str
    body: str


class KnowledgeUnitDetailResponse(BaseModel):
    """KnowledgeUnit detail response."""

    id: int
    course_id: str
    knowledge_unit_type: str
    knowledge_unit_type_label: str = ""
    canonical_name: str
    normalized_name: str
    status: str
    confidence: float
    type_confidence: float = 1.0
    type_source: str = "llm"
    current_revision: NodeRevisionItem | None = None
    aliases: list[AliasItem] = Field(default_factory=list)
    evidence: list[EvidenceSummary] = Field(default_factory=list)
    source_refs: list[KnowledgeGraphSourceRefResponse] = Field(default_factory=list)
    incident_edges: list[IncidentEdgeItem] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class GraphEdgeResponse(BaseModel):
    """Graph edge item used by full-graph query."""

    id: int
    source_node_id: int
    target_node_id: int
    edge_type: str
    edge_type_label: str = ""
    weight: float
    confidence: float


class KnowledgeRelationResponse(BaseModel):
    """Knowledge relation with endpoint metadata."""

    id: int
    course_id: str
    source_node_id: int
    source_node_name: str
    source_node_type: str
    source_node_type_label: str = ""
    target_node_id: int
    target_node_name: str
    target_node_type: str
    target_node_type_label: str = ""
    edge_type: str
    edge_type_label: str = ""
    description: str = ""
    weight: float
    confidence: float


class FullGraphResponse(BaseModel):
    """Full graph payload for force-graph visualization."""

    nodes: list[KnowledgeUnitResponse] = Field(default_factory=list)
    edges: list[GraphEdgeResponse] = Field(default_factory=list)


class KnowledgePathResponse(BaseModel):
    """A path through the knowledge graph."""

    found: bool = False
    nodes: list[KnowledgeUnitResponse] = Field(default_factory=list)
    edges: list[KnowledgeRelationResponse] = Field(default_factory=list)


class KnowledgeSubgraphResponse(BaseModel):
    """Focused subgraph payload."""

    nodes: list[KnowledgeUnitResponse] = Field(default_factory=list)
    edges: list[KnowledgeRelationResponse] = Field(default_factory=list)
    center_knowledge_unit_id: int | None = None


class KnowledgeRelationEvidenceItem(BaseModel):
    """Evidence surfaced for one relation path step."""

    edge_id: int
    edge_type: str
    edge_type_label: str = ""
    source_node_id: int
    target_node_id: int
    description: str = ""
    evidence: list[EvidenceSummary] = Field(default_factory=list)


class KnowledgeRelationExplanationResponse(BaseModel):
    """Explainable relation path result."""

    path: KnowledgePathResponse
    evidence: list[KnowledgeRelationEvidenceItem] = Field(default_factory=list)


class KnowledgeOverviewStats(BaseModel):
    """Knowledge overview stats."""

    node_count: int = 0
    edge_count: int = 0


class KnowledgeOverviewResponse(BaseModel):
    """Knowledge overview aggregated payload for summary tabs."""

    course_id: str
    generated_at: datetime
    graph: FullGraphResponse | None = None
    stats: KnowledgeOverviewStats = Field(default_factory=KnowledgeOverviewStats)
    vector_status: CourseVectorStatusResponse = Field(
        default_factory=CourseVectorStatusResponse,
        description="Current course-level vector capability status.",
    )
    planner_session_id: str | None = Field(default=None, description="Planner session id bound to this build.")
    confirmed_plan_id: str | None = Field(default=None, description="Confirmed build plan id bound to this build.")
    digest_mode: str | None = Field(default=None, description="Digest mode frozen in the confirmed build plan.")


class ClearKnowledgeResponse(BaseModel):
    """Knowledge clear response."""

    course_id: str
    deleted_counts: dict[str, int] = Field(default_factory=dict)


class BuildPlannerCreateRequest(BaseModel):
    """Create a new planner session and generate the first plan draft."""

    planner_session_id: str | None = Field(
        default=None,
        description=(
            "Optional existing planner session ID to reuse. When omitted, the backend reuses the latest "
            "course planner session or creates a new one."
        ),
    )
    file_ids: list[str] | None = Field(
        default=None,
        description=(
            "Optional uploaded file IDs to bind to the planner session. Files may still be parsing; "
            "planner prefers parsed content and falls back to filenames/metadata when needed."
        ),
    )
    user_prompt: str = Field(description="Learner prompt or requested document target.")
    digest_mode: Literal["sprint", "systematic"] | None = Field(default=None, description="Optional requested digest mode.")
    title: str | None = Field(default=None, description="Optional planner session title.")
    model: str | None = Field(default=None, description="Optional per-request planner model. Omit or use settings for configured defaults.")
    entry_source: Literal["home_arrow"] | None = Field(
        default=None,
        description="Optional analytics-only entry source for the first planner request.",
    )


class BuildPlannerDiagnosticAnswerRequest(BaseModel):
    """Structured answer to a planner pre-diagnosis question."""

    question: str = Field(description="Question text from the current planner diagnose item.")
    answer: str = Field(description="User answer for the question.")


class BuildPlannerMessageRequest(BaseModel):
    """Append one planner revision message."""

    message: str = Field(description="User feedback used to revise the current plan draft.")
    model: str | None = Field(default=None, description="Optional per-request planner model. Omit or use settings for configured defaults.")
    refresh_diagnosis: bool = Field(
        default=False,
        description="Generate a fresh pre-diagnosis before revising the current plan.",
    )
    diagnose_answers: list[BuildPlannerDiagnosticAnswerRequest] = Field(default_factory=list)
    diagnose_status: Literal["answered", "skipped"] | None = Field(default=None)
    diagnose_note: str = Field(default="")


class BuildPlannerAdjustClickResponse(BaseModel):
    """Acknowledgement for entering planner adjustment mode."""

    acknowledged: bool = True
    planner_session_id: str
    course_id: str
    status: str = ""
    has_latest_plan: bool = False
    latest_plan_chapter_count: int = 0


class BuildPlannerTurnResponse(BaseModel):
    id: int | None = None
    role: str
    content: str
    plan_json: dict[str, object] | None = None
    created_at: datetime


class BuildPlannerChapterResponse(BaseModel):
    chapter_index: int
    title: str
    objective: str = ""
    required_elements: list[str] = Field(default_factory=list)
    writing_instructions: str = ""


class BuildPlannerDiagnosticQuestionResponse(BaseModel):
    question: str
    purpose: str = ""
    options: list[str] = Field(default_factory=list)
    answer: str = ""


class BuildPlannerPlanResponse(BaseModel):
    course_id: str
    selected_file_ids: list[str] = Field(default_factory=list)
    course_name: str = ""
    course_icon: str = ""
    user_prompt: str
    digest_mode: str
    planning_note: str = ""
    suggestion: str = ""
    plan: str = ""
    chapters: list[BuildPlannerChapterResponse] = Field(default_factory=list)
    diagnose: list[BuildPlannerDiagnosticQuestionResponse] = Field(default_factory=list)
    diagnose_status: str = ""
    diagnose_note: str = ""
    status: str = "draft"
    planner_session_id: str | None = None
    confirmed_plan_id: str | None = None
    model_override: str | None = None


class BuildPlannerSessionResponse(BaseModel):
    session_id: str
    course_id: str
    title: str
    status: str
    revision: int
    latest_plan: BuildPlannerPlanResponse
    model_override: str | None = None
    turns: list[BuildPlannerTurnResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class BuildPlannerCancelResponse(BaseModel):
    course_id: str
    status: str = "cancelled"
    cancelled_task_count: int = 0
    message: str = "已停止当前方案生成。"


class BuildPlannerConfirmResponse(BaseModel):
    planner_session_id: str
    confirmed_plan_id: str
    version_no: int = 1
    course_id: str
    status: str
    digest_mode: str
    model_override: str | None = None
    selected_file_ids: list[str] = Field(default_factory=list)
    user_prompt: str
    course_name: str = ""
    course_icon: str = ""
    planning_note: str = ""
    suggestion: str = ""
    plan: str
    chapters: list[BuildPlannerChapterResponse] = Field(default_factory=list)
    diagnose: list[BuildPlannerDiagnosticQuestionResponse] = Field(default_factory=list)
    diagnose_status: str = ""
    diagnose_note: str = ""
    status_history: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
