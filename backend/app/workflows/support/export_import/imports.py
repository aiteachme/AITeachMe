"""Course package import workflows."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import tempfile
import uuid
import zipfile
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import structlog
from langsmith import tracing_context
from pydantic import ValidationError
from sqlalchemy import inspect
from sqlmodel import Session, select

from app.models import ChatSession, Course, KnowledgeDocument, QuestionKnowledgeUnitLink, RawFile, RetrievalChunk
from app.repositories.knowledge import knowledge_repo
from app.repositories import initial_exam_repo
from app.schemas.export_import import ImportOptions, ImportResultData
from app.shared.infra.embedding import aembed_texts
from app.shared.infra.course import (
    get_runtime_embedding_config,
    should_generate_course_embeddings,
)
from app.shared.infra.llm_support import get_llm_concurrency_limit
from app.shared.infra.observability.trace import langsmith_trace, llm_trace_scope
from app.shared.infra.storage import (
    CourseStorageScope,
    build_file_storage_segment,
    build_course_storage_scope,
    get_content_store,
    run_store_sync,
)
from app.shared.infra.exceptions import (
    ImportPackageTooLargeError,
    InvalidImportPackageError,
    LLMCallError,
    MissingLLMApiKeyError,
)
from app.shared.kernel.question_types import (
    UnsupportedQuestionTypeError,
    require_supported_question_type_key,
)
from app.workflows.digest.docgen.lib.published_manifest import ensure_published_knowledge_manifest
from app.workflows.digest.common.retrieval_identity import published_knowledge_docs_source_id
from app.shared.infra.llm_support.common import build_completion_contexts
from app.workflows.support.export_import.exports import (
    TABLE_REGISTRY,
    _DOCGEN_COVER_MARKDOWN_RE,
    _create_unique_course_id,
    _import_table,
    _read_manifest,
)
from app.workflows.support.export_import.limits import (
    MAX_IMPORT_ARCHIVE_MEMBERS,
    MAX_IMPORTED_ASSET_BYTES,
    MAX_IMPORT_PACKAGE_BYTES,
    MAX_IMPORT_PACKAGE_SIZE_MB,
)

logger = structlog.get_logger()

_DOCGEN_COVER_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_SHARE_ASSET_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_SHARE_ASSET_ROOT = "share_assets"
MAX_IMPORTED_SHARE_ASSET_BYTES = MAX_IMPORTED_ASSET_BYTES
_IMPORT_EMBEDDING_BATCH_SIZE = 1
_IMPORT_EMBEDDING_MAX_CONCURRENCY = 1
_IMPORT_EMBEDDING_FOREGROUND_SLOT_RESERVE = 2
_IMPORT_EMBEDDING_GLOBAL_FRACTION_DIVISOR = 3


def _validate_imported_question_types(table_name: str, records: list[dict[str, Any]]) -> None:
    """Reject runtime records whose question type is not implemented."""

    if records and table_name in {"question_type_package_version", "question_type_package_asset", "question_type_package_import"}:
        raise InvalidImportPackageError("自定义题型功能已移除，暂不支持导入包含自定义题型的课程包。")
    if table_name == "exam_paper":
        for record in records:
            snapshot = record.get("config_snapshot_json") or "{}"
            try:
                snapshot = json.loads(snapshot) if isinstance(snapshot, str) else snapshot
            except (TypeError, ValueError) as exc:
                raise InvalidImportPackageError("课程包的试卷配置格式无效。") from exc
            if not isinstance(snapshot, dict):
                raise InvalidImportPackageError("课程包的试卷配置格式无效。")
            if snapshot.get("question_type_runtimes"):
                raise InvalidImportPackageError("自定义题型功能已移除，暂不支持导入包含自定义题型的课程包。")
            for question_type in snapshot.get("question_types") or []:
                try:
                    require_supported_question_type_key(question_type)
                except UnsupportedQuestionTypeError as exc:
                    raise InvalidImportPackageError("课程包的试卷配置包含不支持的题型。") from exc
        return
    if table_name not in {"question_template", "exam_paper_item", "question_type_registry"}:
        return

    for record in records:
        field_name = "type_key" if table_name == "question_type_registry" else "question_type"
        if (
            str(record.get(field_name) or "").startswith("custom_")
            or record.get("question_type_version_id") is not None
            or (table_name == "question_type_registry" and record.get("source") == "upload")
        ):
            raise InvalidImportPackageError("自定义题型功能已移除，暂不支持导入包含自定义题型的课程包。")
        field_name = "type_key" if table_name == "question_type_registry" else "question_type"
        try:
            record[field_name] = require_supported_question_type_key(record.get(field_name))
        except UnsupportedQuestionTypeError as exc:
            record_id = record.get("id", "unknown")
            question_type = exc.question_type or "<empty>"
            raise InvalidImportPackageError(
                f"数据表 `{table_name}` 的记录 `{record_id}` 包含不支持的题型 `{question_type}`。"
            ) from exc


def _import_embedding_rebuild_concurrency_limit(global_limit: int | None = None) -> int:
    """Keep imported-course embedding rebuild from occupying all LLM slots."""

    llm_limit = max(
        1,
        int(get_llm_concurrency_limit() if global_limit is None else global_limit or 1),
    )
    if llm_limit <= _IMPORT_EMBEDDING_FOREGROUND_SLOT_RESERVE:
        return 1
    return max(
        1,
        min(
            _IMPORT_EMBEDDING_MAX_CONCURRENCY,
            llm_limit - _IMPORT_EMBEDDING_FOREGROUND_SLOT_RESERVE,
            max(1, llm_limit // _IMPORT_EMBEDDING_GLOBAL_FRACTION_DIVISOR),
        ),
    )


def _import_embedding_rebuild_route_unavailable_reason() -> str | None:
    """Return a reason when imported-course embedding rebuild cannot be routed."""

    try:
        runtime = get_runtime_embedding_config()
        model = (runtime.embedding_model or "").strip()
        if not model:
            return "embedding_model_not_configured"
        build_completion_contexts(task_type="embedding", model=model)
    except (LLMCallError, MissingLLMApiKeyError) as exc:
        return str(exc)
    except Exception as exc:  # pragma: no cover - defensive config guard
        logger.warning("course_import_embedding_route_preflight_failed", error=str(exc))
        return str(exc)
    return None


def _restore_missing_published_source(
    records: list[dict], *, extract_dir: Path, course_id: str,
) -> None:
    """Backfill source metadata omitted by older packages, preserving their chunks."""
    source_id = published_knowledge_docs_source_id(course_id)
    if any(record.get("id") == source_id for record in records):
        return
    chunk_file = extract_dir / "db" / "retrieval_chunk.json"
    if not chunk_file.exists():
        return
    chunks = _read_table_records(chunk_file, "retrieval_chunk")
    if not any(record.get("file_id", record.get("document_id")) == source_id for record in chunks):
        return
    # The missing source body cannot be recovered exactly from chunks. Keep
    # the existing chunks and published docs; republishing updates this source.
    records.append({
        "id": source_id, "origin_course_id": course_id,
        "filename": "课程知识文档.md", "filetype": "markdown", "file_path": "",
    })


@contextmanager
def _temporary_import_directory():
    temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    try:
        yield Path(temp_dir.name)
    finally:
        try:
            temp_dir.cleanup()
        except OSError:
            logger.exception("course_import_temp_directory_cleanup_failed")


def import_course(
    session: Session,
    *,
    file_path: Path,
    options: ImportOptions | None = None,
    user_id: str = "local",
    commit: bool = True,
) -> ImportResultData:
    """Import one course from an ``.atmx`` archive.

    ``commit=False`` leaves the imported rows in the caller's transaction so
    an outer use case can atomically persist related records. The caller must
    clean the imported course storage if that outer transaction later fails.
    """

    options = options or ImportOptions()

    with _temporary_import_directory() as tmpdir:
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                _safe_extract_archive(zf, tmpdir)
            manifest = _read_manifest(tmpdir)
        except InvalidImportPackageError:
            raise
        except ImportPackageTooLargeError:
            raise
        except zipfile.BadZipFile as exc:
            raise InvalidImportPackageError("请上传有效的 .atmx 文件。") from exc
        except (OSError, ValueError, ValidationError) as exc:
            raise InvalidImportPackageError(str(exc)) from exc

        new_course_id = _create_unique_course_id(session)
        new_name = (options.new_course_name or manifest.course.name or "导入课程").strip() or "导入课程"
        legacy_subject = bool((manifest.model_extra or {}).get("subject")) and not (tmpdir / "db" / "course.json").exists()

        id_map: dict[str, dict[Any, Any]] = {}
        imported_counts: dict[str, int] = {}
        warnings: list[str] = []

        try:
            # Retired package tables are no longer in TABLE_REGISTRY. Reject
            # their records explicitly instead of silently ignoring them.
            for table_name in ("question_type_package_version", "question_type_package_asset", "question_type_package_import"):
                db_file = tmpdir / "db" / f"{table_name}.json"
                if db_file.exists():
                    _validate_imported_question_types(table_name, _read_table_records(db_file, table_name))
            for spec in TABLE_REGISTRY:
                db_file = tmpdir / "db" / f"{spec.name}.json"
                if legacy_subject and spec.name == "course":
                    legacy_file = tmpdir / "db" / "subject.json"
                    records = _read_table_records(legacy_file, "subject") if legacy_file.exists() else []
                    if len(records) != 1 or str(records[0].get("slug") or "") != manifest.course.course_id:
                        raise InvalidImportPackageError("旧版课程包的课程信息缺失或不一致。")
                    records[0]["id"] = manifest.course.course_id
                elif legacy_subject and spec.name == "course_file" and not db_file.exists():
                    legacy_files = tmpdir / "db" / "raw_file.json"
                    raw_records = _read_table_records(legacy_files, "raw_file") if legacy_files.exists() else []
                    records = [{"id": item["id"], "file_id": item["id"]} for item in raw_records if item.get("id") is not None]
                else:
                    records = _read_table_records(db_file, spec.name) if db_file.exists() else []
                if spec.name == "raw_file":
                    _restore_missing_published_source(
                        records, extract_dir=tmpdir, course_id=manifest.course.course_id,
                    )
                if spec.name == "exam_paper":
                    records = [
                        record
                        for record in records
                        if str(record.get("exam_mode") or "") != "mastery_drill"
                    ]
                if not records:
                    continue
                _validate_imported_question_types(spec.name, records)
                count = _import_table(
                    session,
                    spec,
                    records,
                    id_map=id_map,
                    new_course_id=new_course_id,
                    new_name=new_name,
                    user_id=user_id,
                    warnings=warnings,
                )
                imported_counts[spec.name] = count

            if legacy_subject and not (tmpdir / "db" / "question_knowledge_unit_link.json").exists():
                link_count = _import_legacy_question_links(session, tmpdir=tmpdir, id_map=id_map, warnings=warnings)
                if link_count:
                    imported_counts["question_knowledge_unit_link"] = link_count
            legacy_plan_count = _import_legacy_confirmed_build_plans(
                session,
                tmpdir=tmpdir,
                course_id=new_course_id,
                user_id=user_id,
                id_map=id_map,
                warnings=warnings,
            )
            if legacy_plan_count:
                imported_counts["confirmed_build_plan"] = legacy_plan_count

            _require_imported_course(
                session,
                course_id=new_course_id,
                imported_counts=imported_counts,
            )
            _unpack_files(
                session,
                tmpdir,
                new_course_id,
                user_id=user_id,
                file_id_map=id_map.get("raw_file", {}),
                warnings=warnings,
                legacy_subject=legacy_subject,
            )
            if legacy_subject and not imported_counts.get("retrieval_chunk"):
                chunk_count, added_source = _backfill_legacy_retrieval_chunks(
                    session, course_id=new_course_id, user_id=user_id, id_map=id_map,
                )
                if chunk_count:
                    imported_counts["retrieval_chunk"] = chunk_count
                    imported_counts["raw_file"] = imported_counts.get("raw_file", 0) + int(added_source)
                    warnings.append("旧版课程的检索切片已根据正文重建，历史对话中的资料引用可能无法完全恢复。")
                else:
                    warnings.append("旧版课程包未包含可重建的检索正文，部分资料检索可能不可用。")
            ensure_published_knowledge_manifest(
                session,
                course_id=new_course_id,
                course_scope=build_course_storage_scope(user_id=user_id, course_id=new_course_id),
            )
            _reconcile_imported_planner_metadata(
                session,
                course_id=new_course_id,
                id_map=id_map,
            )
            initial_exam_repo.ensure_course_initial_exam_job(
                session,
                course_id=new_course_id,
                user_id=user_id,
                status="completed",
                last_error_code="imported_course_backfill",
                auto_commit=False,
            )
            if commit:
                session.commit()
            else:
                session.flush()
        except Exception:
            file_scope = get_content_store().user_file_scope(user_id=user_id)
            imported_file_prefixes = set()
            for item in [*session.identity_map.values(), *session.new]:
                if not isinstance(item, RawFile):
                    continue
                # Failed flushes expire ORM attributes. Read only loaded state
                # so cleanup cannot query the failed transaction before rollback.
                data = inspect(item).dict
                if (
                    data.get("user_id") == user_id
                    and data.get("origin_course_id") == new_course_id
                    and data.get("id")
                ):
                    imported_file_prefixes.add(
                        file_scope.file_prefix(file_id=data["id"], filename=data.get("filename"))
                    )
            session.rollback()
            cleanup_imported_course_artifacts(
                new_course_id,
                user_id=user_id,
            )
            content_store = get_content_store()
            for prefix in imported_file_prefixes:
                run_store_sync(content_store.delete_prefix, prefix, default=0)
            raise

        if options.rebuild_embeddings:
            _rebuild_imported_embeddings(
                session,
                course_id=new_course_id,
                imported_counts=imported_counts,
                warnings=warnings,
            )

        logger.info(
            "course_imported",
            course_id=new_course_id,
            course_name=new_name,
            counts=imported_counts,
        )
        return ImportResultData(
            course_id=new_course_id,
            course_name=new_name,
            imported_counts=imported_counts,
            warnings=warnings,
        )


def _import_legacy_question_links(
    session: Session,
    *,
    tmpdir: Path,
    id_map: dict[str, dict[Any, Any]],
    warnings: list[str],
) -> int:
    """Restore question-to-knowledge links embedded in subject-era records."""

    count = 0
    skipped = 0
    seen: set[tuple[str, Any, Any]] = set()
    for table_name, question_field in (
        ("question_template", "question_template_id"),
        ("exam_paper_item", "exam_paper_item_id"),
    ):
        path = tmpdir / "db" / f"{table_name}.json"
        if not path.exists():
            continue
        for record in _read_table_records(path, table_name):
            question_id = _lookup_imported_id(record.get("id"), id_map.get(table_name) or {})
            if question_id is None:
                continue
            raw_refs = record.get("knowledge_unit_refs_json") or []
            try:
                refs = json.loads(raw_refs) if isinstance(raw_refs, str) else raw_refs
            except (TypeError, ValueError):
                refs = []
            refs = [item for item in refs if isinstance(item, dict)] if isinstance(refs, list) else []
            if not refs and record.get("knowledge_unit_id") is not None:
                refs = [{"knowledge_unit_id": record["knowledge_unit_id"], "coverage_weight": 1.0}]
            for ref in refs:
                unit_id = _lookup_imported_id(ref.get("knowledge_unit_id"), id_map.get("knowledge_unit") or {})
                if unit_id is None:
                    skipped += 1
                    continue
                key = (question_field, question_id, unit_id)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    weight = float(ref.get("coverage_weight", 1.0))
                except (TypeError, ValueError):
                    weight = 1.0
                if not math.isfinite(weight):
                    weight = 1.0
                session.add(QuestionKnowledgeUnitLink(
                    **{question_field: question_id}, knowledge_unit_id=unit_id,
                    coverage_weight=max(0.0, min(1.0, weight)),
                ))
                count += 1
    if count:
        session.flush()
    if skipped:
        warnings.append(f"旧版课程有 {skipped} 条题目知识点关联缺少对应知识点，已跳过。")
    return count


def _backfill_legacy_retrieval_chunks(
    session: Session,
    *,
    course_id: str,
    user_id: str,
    id_map: dict[str, dict[Any, Any]],
) -> tuple[int, bool]:
    """Rebuild missing subject-era text chunks using the canonical section splitter."""

    from app.workflows.digest.common.prepare import normalize_markdown_content
    from app.workflows.digest.common.section_splitter import split_into_sections

    file_ids = set((id_map.get("raw_file") or {}).values())
    sources = list(session.exec(select(RawFile).where(RawFile.id.in_(file_ids), RawFile.user_id == user_id)).all()) if file_ids else []
    docs = session.exec(
        select(KnowledgeDocument)
        .where(KnowledgeDocument.course_id == course_id, KnowledgeDocument.is_current.is_(True), KnowledgeDocument.status == "published")
        .order_by(KnowledgeDocument.order_index, KnowledgeDocument.chapter_index, KnowledgeDocument.id)
    ).all()
    published_text = "\n\n".join(
        str(doc.markdown_content or doc.content_markdown or "").strip()
        for doc in docs if str(doc.markdown_content or doc.content_markdown or "").strip()
    )
    added_source = False
    if published_text:
        source_id = published_knowledge_docs_source_id(course_id)
        source = session.get(RawFile, source_id)
        if source is None:
            source = RawFile(
                id=source_id, user_id=user_id, origin_course_id=course_id,
                filename="课程知识文档.md", filetype="markdown", file_path="",
                markdown_content=normalize_markdown_content(published_text),
            )
            session.add(source)
            session.flush()
            added_source = True
        if all(item.id != source.id for item in sources):
            sources.append(source)

    count = 0
    for source in sources:
        markdown = normalize_markdown_content(source.markdown_content or "")
        for section in split_into_sections(markdown, file_id=source.id, filename=source.filename):
            session.add(RetrievalChunk(
                course_id=course_id, file_id=source.id, title=section.title,
                level=section.level, header_path=section.header_path,
                chunk_index=section.chunk_index, digest_chunk_uid=section.digest_chunk_uid,
                content=section.normalized_content,
            ))
            count += 1
    if count:
        session.flush()
    return count, added_source


def _reconcile_imported_planner_metadata(
    session: Session,
    *,
    course_id: str,
    id_map: dict[str, dict[Any, Any]],
) -> None:
    """Remap planner chat-session metadata after all import ids are known."""

    file_id_map = id_map.get("raw_file") or {}
    plan_id_map = id_map.get("confirmed_build_plan") or {}
    if not file_id_map and not plan_id_map:
        return

    sessions = list(session.exec(select(ChatSession).where(ChatSession.course_id == course_id)).all())
    for item in sessions:
        raw_meta = item.meta_json or {}
        if isinstance(raw_meta, str):
            try:
                raw_meta = json.loads(raw_meta)
            except Exception:
                raw_meta = {}
        meta = dict(raw_meta or {}) if isinstance(raw_meta, dict) else {}
        selected_file_ids = meta.get("selected_file_ids")
        if isinstance(selected_file_ids, list):
            remapped_ids = []
            for old_id in selected_file_ids:
                new_id = _lookup_imported_or_existing_id(old_id, file_id_map)
                if new_id is not None:
                    remapped_ids.append(new_id)
            meta["selected_file_ids"] = remapped_ids

        def reconcile_confirmed_plan(confirmed_plan: dict[str, Any]) -> dict[str, Any]:
            confirmed_plan = dict(confirmed_plan)
            selected_file_ids = confirmed_plan.get("selected_file_ids")
            if isinstance(selected_file_ids, list) and file_id_map:
                confirmed_plan["selected_file_ids"] = [
                    new_id
                    for old_id in selected_file_ids
                    if (new_id := _lookup_imported_or_existing_id(old_id, file_id_map)) is not None
                ]
            plan_json = confirmed_plan.get("plan_json")
            if isinstance(plan_json, dict):
                plan_json = dict(plan_json)
                plan_json["selected_file_ids"] = list(confirmed_plan.get("selected_file_ids") or [])
                confirmed_plan["plan_json"] = plan_json
            return confirmed_plan

        confirmed_plan_id = meta.get("confirmed_plan_id")
        if confirmed_plan_id is not None and plan_id_map:
            meta["confirmed_plan_id"] = _lookup_imported_or_existing_id(confirmed_plan_id, plan_id_map)

        confirmed_plan = meta.get("confirmed_plan")
        if isinstance(confirmed_plan, dict):
            meta["confirmed_plan"] = reconcile_confirmed_plan(confirmed_plan)

        confirmed_plan_history = meta.get("confirmed_plan_history")
        if isinstance(confirmed_plan_history, list):
            meta["confirmed_plan_history"] = [
                reconcile_confirmed_plan(item)
                for item in confirmed_plan_history
                if isinstance(item, dict)
            ]

        item.meta_json = meta
        session.add(item)


def _import_legacy_confirmed_build_plans(
    session: Session,
    *,
    tmpdir: Path,
    course_id: str,
    user_id: str,
    id_map: dict[str, dict[Any, Any]],
    warnings: list[str],
) -> int:
    db_file = tmpdir / "db" / "confirmed_build_plan.json"
    if not db_file.exists():
        return 0

    records = _read_table_records(db_file, "confirmed_build_plan")
    if not records:
        return 0

    session_id_map = id_map.get("chat_session") or {}
    file_id_map = id_map.get("raw_file") or {}
    plan_id_map: dict[Any, Any] = {}
    id_map["confirmed_build_plan"] = plan_id_map
    imported_count = 0

    for record in records:
        old_session_id = record.get("planner_session_id")
        new_session_id = _lookup_imported_id(old_session_id, session_id_map)
        if not new_session_id:
            warnings.append(f"confirmed_build_plan: planner_session_id {old_session_id!r} not found in chat_session")
            continue
        session_item = session.get(ChatSession, str(new_session_id))
        if session_item is None:
            continue

        old_plan_id = record.get("id")
        new_plan_id = uuid.uuid4().hex
        plan_id_map[old_plan_id] = new_plan_id

        selected_file_ids = []
        for old_file_id in list(record.get("selected_file_ids_json") or []):
            new_file_id = _lookup_imported_id(old_file_id, file_id_map)
            if new_file_id is not None:
                selected_file_ids.append(new_file_id)

        plan_json = dict(record.get("plan_json") or {})
        plan_json["course_id"] = course_id
        plan_json["selected_file_ids"] = selected_file_ids
        plan_json["chapters"] = list(record.get("chapter_plan_json") or [])
        plan_json["build_constraints"] = dict(record.get("build_constraints_json") or {})
        plan_json["plan"] = record.get("plan_summary") or ""
        plan_json["planner_session_id"] = str(new_session_id)
        plan_json["confirmed_plan_id"] = new_plan_id

        raw_meta = session_item.meta_json or {}
        if isinstance(raw_meta, str):
            try:
                raw_meta = json.loads(raw_meta)
            except Exception:
                raw_meta = {}
        meta = dict(raw_meta or {}) if isinstance(raw_meta, dict) else {}
        meta["confirmed_plan_id"] = new_plan_id
        meta["confirmed_plan"] = {
            "id": new_plan_id,
            "version_no": int(record.get("version_no") or 1),
            "course_id": course_id,
            "planner_session_id": str(new_session_id),
            "user_id": user_id,
            "status": record.get("status") or "confirmed",
            "user_prompt": record.get("user_prompt") or "",
            "digest_mode": record.get("digest_mode") or "",
            "selected_file_ids": selected_file_ids,
            "chapters": list(record.get("chapter_plan_json") or []),
            "build_constraints": dict(record.get("build_constraints_json") or {}),
            "plan": record.get("plan_summary") or "",
            "plan_json": plan_json,
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
        }
        meta["confirmed_plan_history"] = [dict(meta["confirmed_plan"])]
        session_item.meta_json = meta
        session.add(session_item)
        imported_count += 1

    return imported_count


def _lookup_imported_id(old_id: Any, value_map: dict[Any, Any]) -> Any | None:
    try:
        new_id = value_map.get(old_id)
    except TypeError:
        return None
    if new_id is None and isinstance(old_id, str) and old_id.isdigit():
        new_id = value_map.get(int(old_id))
    if new_id is None and isinstance(old_id, int):
        new_id = value_map.get(str(old_id))
    return new_id


def _lookup_imported_or_existing_id(old_id: Any, value_map: dict[Any, Any]) -> Any | None:
    new_id = _lookup_imported_id(old_id, value_map)
    if new_id is not None:
        return new_id
    old_text = str(old_id)
    for mapped_id in value_map.values():
        if old_id == mapped_id or old_text == str(mapped_id):
            return old_id
    return None


def _safe_extract_archive(zf: zipfile.ZipFile, target_dir: Path) -> None:
    """Extract a course package after validating paths and archive size."""

    target_root = target_dir.resolve()
    members = zf.infolist()
    if len(members) > MAX_IMPORT_ARCHIVE_MEMBERS:
        raise InvalidImportPackageError(
            f"压缩包文件数超过 {MAX_IMPORT_ARCHIVE_MEMBERS} 个。"
        )

    total_size = 0
    for member in members:
        total_size += int(member.file_size or 0)
        if total_size > MAX_IMPORT_PACKAGE_BYTES:
            raise ImportPackageTooLargeError(MAX_IMPORT_PACKAGE_SIZE_MB)
        member_path = target_dir / member.filename
        resolved = member_path.resolve()
        try:
            resolved.relative_to(target_root)
        except ValueError as exc:
            raise InvalidImportPackageError(f"压缩包包含不安全路径 `{member.filename}`。") from exc
    zf.extractall(target_dir)


def _read_table_records(db_file: Path, table_name: str) -> list[dict[str, Any]]:
    """Read one exported table JSON file with strict shape checks."""

    try:
        data = json.loads(db_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InvalidImportPackageError(f"`db/{table_name}.json` 不是有效 JSON。") from exc

    if not isinstance(data, dict):
        raise InvalidImportPackageError(f"`db/{table_name}.json` 顶层必须是对象。")

    records = data.get("records", [])
    if not isinstance(records, list):
        raise InvalidImportPackageError(f"`db/{table_name}.json` 的 records 必须是数组。")

    normalized: list[dict[str, Any]] = []
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            raise InvalidImportPackageError(
                f"`db/{table_name}.json` 第 {index} 条记录必须是对象。"
            )
        normalized.append(record)
    return normalized


def _require_imported_course(
    session: Session,
    *,
    course_id: str,
    imported_counts: dict[str, int],
) -> None:
    """Fail malformed packages before returning a phantom import success."""

    if int(imported_counts.get("course", 0) or 0) != 1:
        raise InvalidImportPackageError("课程包缺少有效的 course 数据。")

    course = session.exec(select(Course).where(Course.id == course_id)).first()
    if course is None:
        raise InvalidImportPackageError("课程包未能生成有效课程。")


def _exported_raw_file_segments(extract_dir: Path) -> dict[Any, str]:
    db_file = extract_dir / "db" / "raw_file.json"
    if not db_file.exists():
        return {}

    data = json.loads(db_file.read_text(encoding="utf-8"))
    segments: dict[Any, str] = {}
    for record in data.get("records", []):
        old_id = record.get("id")
        file_id = record.get("uid") or record.get("id")
        if old_id is None or not file_id:
            continue
        segments[str(old_id)] = build_file_storage_segment(
            file_id=str(file_id),
            filename=record.get("filename"),
        )
        if record.get("uid") is not None:
            segments[str(record.get("uid"))] = build_file_storage_segment(
                file_id=str(file_id),
                filename=record.get("filename"),
            )
        segments[old_id] = build_file_storage_segment(
            file_id=str(file_id),
            filename=record.get("filename"),
        )
    return segments


def _unpack_files(
    session: Session,
    extract_dir: Path,
    new_course_id: str,
    *,
    user_id: str,
    file_id_map: dict[Any, Any],
    warnings: list[str] | None = None,
    legacy_subject: bool = False,
) -> None:
    """Write packaged files into ContentStore using remapped file ids."""

    course_scope = build_course_storage_scope(user_id=user_id, course_id=new_course_id)
    cs = get_content_store()

    def _raw_file_for_old_id(old_id: Any) -> RawFile | None:
        new_id = _lookup_imported_id(old_id, file_id_map)
        if new_id is None:
            return None
        raw_file = session.get(RawFile, str(new_id))
        if (
            raw_file is None
            or raw_file.user_id != user_id
        ):
            return None
        return raw_file

    file_segments = _exported_raw_file_segments(extract_dir)
    restored_segments: set[tuple[str, str]] = set()
    skipped_assets = 0
    missing_reused_assets = 0
    missing_source_assets = 0
    unfinished_files = 0
    for old_id, file_segment in file_segments.items():
        raw_file = _raw_file_for_old_id(old_id)
        if raw_file is None:
            continue
        segment_key = (raw_file.id, file_segment)
        if segment_key in restored_segments:
            continue
        restored_segments.add(segment_key)

        newly_imported_file = raw_file.origin_course_id == new_course_id
        raw_dir = extract_dir / "files" / "raw_files" / file_segment
        legacy_id = str(old_id) if legacy_subject and str(old_id).isdigit() else ""
        restored_original = False
        if newly_imported_file and raw_file.file_path and raw_dir.exists():
            raw_candidates = sorted(item for item in raw_dir.iterdir() if item.is_file() and item.stem == "raw")
            if raw_candidates:
                run_store_sync(cs.write_bytes, raw_file.file_path, raw_candidates[0].read_bytes())
                restored_original = True
        elif newly_imported_file and raw_file.file_path and legacy_id:
            extension = f".{str(raw_file.filetype or '').lstrip('.')}"
            if re.fullmatch(r"\.[A-Za-z0-9]{1,12}", extension):
                old_raw = extract_dir / "files" / "raw_files" / f"{legacy_id}{extension}"
                if old_raw.is_file():
                    run_store_sync(cs.write_bytes, raw_file.file_path, old_raw.read_bytes())
                    restored_original = True

        if newly_imported_file and raw_file.file_path and not restored_original and raw_file.status in {"pending", "processing"}:
            raw_file.status = "failed"
            raw_file.ingest_status = "failed"
            raw_file.current_step = None
            raw_file.error_message = "课程包未包含尚未解析完成的原始资料，请重新上传。"
            session.add(raw_file)
            unfinished_files += 1

        markdown_path = extract_dir / "files" / "raw_markdowns" / file_segment / "markdown.md"
        if not markdown_path.exists() and legacy_id:
            markdown_path = extract_dir / "files" / "raw_markdowns" / f"{legacy_id}.md"
        if newly_imported_file and raw_file.markdown_path and markdown_path.exists():
            run_store_sync(cs.write_bytes, raw_file.markdown_path, markdown_path.read_bytes())
            if legacy_subject and not raw_file.markdown_content:
                try:
                    raw_file.markdown_content = markdown_path.read_text(encoding="utf-8")
                    session.add(raw_file)
                except UnicodeDecodeError:
                    if warnings is not None:
                        warnings.append("旧版资料正文不是有效的 UTF-8，无法用于重建检索。")

        asset_dir = extract_dir / "files" / "assets" / file_segment
        if not asset_dir.exists() and legacy_id:
            asset_dir = extract_dir / "files" / "assets" / legacy_id
        asset_files = [item for item in sorted(asset_dir.rglob("*")) if item.is_file()] if asset_dir.exists() else []
        if newly_imported_file and raw_file.file_path and (raw_file.image_count or 0) > len(asset_files):
            missing_source_assets += 1
        if asset_dir.exists():
            if not raw_file.asset_dir and newly_imported_file:
                raw_file.asset_dir = cs.user_file_scope(user_id=user_id).asset_prefix(
                    file_id=raw_file.id, filename=raw_file.filename,
                ).rstrip("/")
                session.add(raw_file)
            asset_prefix = raw_file.asset_dir.rstrip("/") + "/" if raw_file.asset_dir else ""
            for asset_file in asset_files:
                if asset_file.is_symlink():
                    raise InvalidImportPackageError("资料图片包含不安全的符号链接。")
                suffix = asset_file.suffix.lower()
                if suffix not in _SHARE_ASSET_IMAGE_EXTENSIONS:
                    skipped_assets += 1
                    continue
                if asset_file.stat().st_size > MAX_IMPORTED_SHARE_ASSET_BYTES:
                    raise InvalidImportPackageError("单个资料图片不能超过 16 MiB。")
                data = asset_file.read_bytes()
                if not _share_asset_magic_matches(suffix, data):
                    skipped_assets += 1
                    continue
                relative = asset_file.relative_to(asset_dir).as_posix()
                target_key = f"{asset_prefix}{relative}"
                if not newly_imported_file:
                    if not asset_prefix or not run_store_sync(cs.exists, target_key):
                        missing_reused_assets += 1
                    continue
                run_store_sync(cs.write_bytes, target_key, data)

    if missing_reused_assets and warnings is not None:
        warnings.insert(0, f"复用的资料缺少 {missing_reused_assets} 个图片，请检查资料库或重新上传。")
    if missing_source_assets and warnings is not None:
        warnings.insert(0, f"有 {missing_source_assets} 份资料的解析图片未包含在课程包中。")
    if unfinished_files and warnings is not None:
        warnings.insert(0, f"有 {unfinished_files} 份资料尚未解析完成且没有原文件，请重新上传。")
    if skipped_assets and warnings is not None:
        warnings.insert(0, f"有 {skipped_assets} 个资料图片或附件因格式或安全限制未能恢复。")

    if legacy_subject:
        legacy_docgen_assets = extract_dir / "files" / "assets" / "docgen"
        skipped_docgen_assets = 0
        if legacy_docgen_assets.exists():
            for asset_file in sorted(legacy_docgen_assets.rglob("*")):
                if not asset_file.is_file():
                    continue
                suffix = asset_file.suffix.lower()
                if suffix not in _SHARE_ASSET_IMAGE_EXTENSIONS:
                    skipped_docgen_assets += 1
                    continue
                if asset_file.stat().st_size > MAX_IMPORTED_SHARE_ASSET_BYTES:
                    raise InvalidImportPackageError("单个课程图片不能超过 16 MiB。")
                data = asset_file.read_bytes()
                if not _share_asset_magic_matches(suffix, data):
                    skipped_docgen_assets += 1
                    continue
                relative = asset_file.relative_to(legacy_docgen_assets).as_posix()
                run_store_sync(cs.write_bytes, f"{course_scope.namespace}/assets/docgen/{relative}", data)
        if skipped_docgen_assets and warnings is not None:
            warnings.insert(0, f"旧版课程有 {skipped_docgen_assets} 个图示或附件因格式或安全限制未能恢复。")

    _restore_share_assets(
        extract_dir,
        course_scope=course_scope,
        content_store=cs,
        warnings=warnings,
    )

    src_knowledge = extract_dir / "knowledge"
    restored_cover_name = ""
    if src_knowledge.exists():
        # Published chapter markdown is imported from KnowledgeDocument rows; only
        # non-DB docgen assets need to be restored.
        for item in sorted(src_knowledge.iterdir()):
            if not item.is_file():
                continue
            if item.stem == "cover" and item.suffix.lower() in _DOCGEN_COVER_IMAGE_EXTENSIONS:
                key = f"{course_scope.namespace}/assets/docgen/{item.name}"
                run_store_sync(cs.write_bytes, key, item.read_bytes())
                restored_cover_name = item.name
                break

    if not restored_cover_name:
        return

    first_published_doc = session.exec(
        select(KnowledgeDocument)
        .where(
            KnowledgeDocument.course_id == new_course_id,
            KnowledgeDocument.is_current.is_(True),
            KnowledgeDocument.status == "published",
        )
        .order_by(
            KnowledgeDocument.order_index,
            KnowledgeDocument.chapter_index,
            KnowledgeDocument.id,
        )
    ).first()
    if first_published_doc is None:
        return

    cover_markdown = f"![](../assets/docgen/{restored_cover_name})"

    def restore_cover_reference(markdown: str | None) -> str:
        body = str(markdown or "").strip()
        if _DOCGEN_COVER_MARKDOWN_RE.search(body):
            return _DOCGEN_COVER_MARKDOWN_RE.sub(cover_markdown, body)
        return f"{cover_markdown}\n\n{body}".strip()

    effective_markdown = (
        str(first_published_doc.markdown_content or "").strip()
        or str(first_published_doc.content_markdown or "").strip()
    )
    first_published_doc.markdown_content = restore_cover_reference(effective_markdown)
    session.add(first_published_doc)


def _restore_share_assets(
    extract_dir: Path,
    *,
    course_scope: CourseStorageScope,
    content_store: Any,
    warnings: list[str] | None = None,
) -> None:
    """Restore only bounded, signature-verified passive image assets."""

    asset_root = (extract_dir / _SHARE_ASSET_ROOT).resolve()
    if not asset_root.exists():
        return

    skipped_count = 0
    for candidate in sorted(asset_root.rglob("*")):
        if not candidate.is_file():
            continue
        if candidate.is_symlink():
            raise InvalidImportPackageError("分享资产包含不安全的符号链接。")

        resolved = candidate.resolve()
        try:
            relative = resolved.relative_to(asset_root)
        except ValueError as exc:
            raise InvalidImportPackageError("分享资产路径超出允许目录。") from exc

        suffix = resolved.suffix.lower()
        if suffix not in _SHARE_ASSET_IMAGE_EXTENSIONS:
            skipped_count += 1
            continue
        if resolved.stat().st_size > MAX_IMPORTED_SHARE_ASSET_BYTES:
            raise InvalidImportPackageError("单个分享图片资产不能超过 16 MiB。")

        data = resolved.read_bytes()
        if not _share_asset_magic_matches(suffix, data):
            skipped_count += 1
            continue
        key = f"{course_scope.namespace}/assets/{relative.as_posix()}"
        run_store_sync(content_store.write_bytes, key, data)

    if skipped_count and warnings is not None:
        warnings.insert(0, f"有 {skipped_count} 个图示或附件因格式或安全限制未能恢复，相关内容可能无法显示。")


def _share_asset_magic_matches(suffix: str, data: bytes) -> bool:
    if suffix == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff")
    if suffix == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if suffix == ".webp":
        return len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    return False


def cleanup_imported_course_artifacts(course_id: str, *, user_id: str) -> None:
    """Best-effort storage cleanup after an import transaction fails."""

    cs = get_content_store()
    try:
        run_store_sync(
            cs.delete_prefix,
            build_course_storage_scope(user_id=user_id, course_id=course_id).course_prefix(),
        )
    except Exception as exc:  # pragma: no cover - best-effort cleanup
        logger.warning(
            "course_import_artifact_cleanup_failed",
            course_id=course_id,
            error=str(exc),
        )


def _rebuild_imported_embeddings(
    session: Session,
    *,
    course_id: str,
    imported_counts: dict[str, int],
    warnings: list[str],
) -> None:
    """Best-effort rebuild for imported retrieval chunk embeddings."""

    if int(imported_counts.get("retrieval_chunk", 0) or 0) <= 0:
        return

    course_record = session.exec(select(Course).where(Course.id == course_id)).first()
    if course_record is None:
        warnings.append("embedding_rebuild: imported course not found after commit")
        return

    if not should_generate_course_embeddings(session, course_id=course_id):
        logger.info(
            "course_import_embedding_skipped",
            course_id=course_id,
            reason="course_vectors_disabled_or_unavailable",
        )
        return
    runtime = get_runtime_embedding_config()

    chunks = list(
        session.exec(
            select(RetrievalChunk)
            .where(
                RetrievalChunk.course_id == course_id,
                RetrievalChunk.is_active.is_(True),
            )
            .order_by(RetrievalChunk.file_id, RetrievalChunk.chunk_index)
        ).all()
    )
    chunk_rows = [chunk for chunk in chunks if chunk.id is not None]
    if not chunk_rows:
        return

    payloads = [f"{chunk.title}\n{chunk.content}".strip() for chunk in chunk_rows]
    concurrency_limit = _import_embedding_rebuild_concurrency_limit()
    embeddings = _run_async(
        aembed_texts(
            payloads,
            batch_size=_IMPORT_EMBEDDING_BATCH_SIZE,
            soft_fail=True,
            model=runtime.embedding_model,
            max_concurrent=concurrency_limit,
        )
    )
    if not embeddings:
        logger.warning(
            "course_import_embedding_soft_failed",
            course_id=course_id,
            chunk_count=len(chunk_rows),
            concurrency_limit=concurrency_limit,
        )
        warnings.append("embedding_rebuild: skipped because embedding service is unavailable")
        return

    try:
        embedding_dim = len(embeddings[0]) if embeddings else 0
        with langsmith_trace(
            name="导入课程：持久化向量索引",
            run_type="tool",
            inputs={
                "course_id": course_id,
                "chunk_count": len(chunk_rows),
                "embedding_dim": embedding_dim,
            },
            course_id=course_id,
            workflow="course_import_embeddings",
            lane="background",
            node="persist_vector_index",
            extra_metadata={"vector_persist_phase": "upsert_and_verify"},
            extra_tags=["phase:vector_persist"],
        ) as persist_trace:
            knowledge_repo.bulk_insert_embeddings(
                session,
                course_id=course_id,
                chunk_ids=[int(chunk.id) for chunk in chunk_rows],
                embeddings=embeddings,
                embedding_model=runtime.embedding_model,
            )
            if persist_trace is not None:
                persist_trace.end(
                    outputs={
                        "status": "verified",
                        "indexed_chunk_count": len(chunk_rows),
                        "embedding_dim": embedding_dim,
                    }
                )
    except Exception as exc:
        logger.warning(
            "course_import_embedding_rebuild_failed",
            course_id=course_id,
            concurrency_limit=concurrency_limit,
            error=str(exc),
        )
        warnings.append(f"embedding_rebuild: failed: {exc}")


def _rebuild_imported_embeddings_with_new_session(
    *,
    course_id: str,
    imported_counts: dict[str, int],
    warnings: list[str],
) -> None:
    from app.shared.infra.database import managed_session

    with managed_session() as session:
        _rebuild_imported_embeddings(
            session,
            course_id=course_id,
            imported_counts=imported_counts,
            warnings=warnings,
        )


def _rebuild_imported_embeddings_with_trace(
    *,
    course_id: str,
    imported_counts: dict[str, int],
    warnings: list[str],
) -> None:
    workflow = "course_import_embeddings"
    lane = "background"
    node = "rebuild_retrieval_embeddings"
    chunk_count = int(imported_counts.get("retrieval_chunk", 0) or 0)
    concurrency_limit = _import_embedding_rebuild_concurrency_limit()
    started = time.monotonic()
    with llm_trace_scope(
        course_id=course_id,
        workflow=workflow,
        lane=lane,
        node=node,
    ):
        with langsmith_trace(
            name="导入课程：重建检索索引",
            run_type="chain",
            inputs={
                "course_id": course_id,
                "retrieval_chunk_count": chunk_count,
                "embedding_concurrency_limit": concurrency_limit,
            },
            course_id=course_id,
            workflow=workflow,
            lane=lane,
            node=node,
            extra_metadata={
                "background_sidecar": "course_import_embeddings",
                "retrieval_chunk_count": chunk_count,
                "embedding_concurrency_limit": concurrency_limit,
            },
            extra_tags=["background:course_import_embeddings"],
        ) as trace_run:
            with (
                tracing_context(parent=trace_run)
                if trace_run is not None
                else nullcontext()
            ):
                _rebuild_imported_embeddings_with_new_session(
                    course_id=course_id,
                    imported_counts=imported_counts,
                    warnings=warnings,
                )
            if trace_run is not None:
                trace_run.end(
                    outputs={
                        "status": "completed" if not warnings else "completed_with_warnings",
                        "elapsed_s": round(time.monotonic() - started, 2),
                        "retrieval_chunk_count": chunk_count,
                        "embedding_concurrency_limit": concurrency_limit,
                        "warning_count": len(warnings),
                    }
                )


async def rebuild_imported_embeddings_background(
    *,
    course_id: str,
    imported_counts: dict[str, int],
) -> None:
    """Rebuild imported course embeddings without holding up the import response."""

    warnings: list[str] = []
    await asyncio.to_thread(
        _rebuild_imported_embeddings_with_trace,
        course_id=course_id,
        imported_counts=dict(imported_counts),
        warnings=warnings,
    )
    if warnings:
        logger.warning(
            "course_import_embedding_background_warnings",
            course_id=course_id,
            warnings=warnings,
        )


def spawn_imported_embedding_rebuild_background(
    background_task_registry: Any | None,
    *,
    course_id: str,
    imported_counts: dict[str, int],
) -> bool:
    """Schedule imported-course embedding rebuild, returning whether it was queued."""

    if int(imported_counts.get("retrieval_chunk", 0) or 0) <= 0:
        return False
    if background_task_registry is None:
        logger.warning(
            "course_import_embedding_background_registry_missing",
            course_id=course_id,
        )
        return False
    route_unavailable_reason = _import_embedding_rebuild_route_unavailable_reason()
    if route_unavailable_reason:
        logger.info(
            "course_import_embedding_background_skipped",
            course_id=course_id,
            reason=route_unavailable_reason,
        )
        return False

    coroutine = rebuild_imported_embeddings_background(
        course_id=course_id,
        imported_counts=imported_counts,
    )
    try:
        background_task_registry.spawn(
            coroutine,
            kind="course.import.embeddings",
            course_id=course_id,
            name=f"course.import.embeddings:{course_id}",
        )
    except Exception:
        coroutine.close()
        raise
    return True


def schedule_imported_embeddings_with_warnings(
    background_task_registry: Any | None,
    result: ImportResultData,
    *,
    scheduler: Callable[..., bool] | None = None,
) -> None:
    """Keep post-commit index scheduling failures separate from import success."""

    try:
        scheduled = (scheduler or spawn_imported_embedding_rebuild_background)(
            background_task_registry,
            course_id=result.course_id,
            imported_counts=result.imported_counts,
        )
    except Exception:
        logger.exception("course_import_embedding_schedule_failed", course_id=result.course_id)
        result.warnings.insert(0, "课程已导入，但检索索引启动失败，部分资料检索可能不可用，请联系管理员。")
        return
    if scheduled:
        result.warnings.append("课程已导入，检索索引正在后台准备，请稍后查看课程检索状态。")
    elif int(result.imported_counts.get("retrieval_chunk", 0) or 0) > 0:
        result.warnings.insert(0, "课程已导入，但检索索引未启动，部分资料检索可能不可用，请检查模型配置。")


def _run_async(coro):
    """Run one coroutine safely from sync import flows."""

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


__all__ = [
    "cleanup_imported_course_artifacts",
    "import_course",
    "rebuild_imported_embeddings_background",
    "schedule_imported_embeddings_with_warnings",
    "spawn_imported_embedding_rebuild_background",
]
