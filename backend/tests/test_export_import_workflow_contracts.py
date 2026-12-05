from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401 - ensure all SQLModel tables are registered
from app.models import (
    ChatMessage,
    ChatSession,
    Course,
    CourseFileLink,
    ExamPaper,
    ExamPaperItem,
    KnowledgeEdge,
    KnowledgeGraphSyncRun,
    KnowledgeDocument,
    KnowledgeUnit,
    MasteryDrillAttempt,
    MasteryDrillSession,
    QuestionKnowledgeUnitLink,
    QuestionTemplate,
    QuestionTypeRegistry,
    RawFile,
    RetrievalChunk,
)
from app.schemas.export_import import ExportOptions, ImportOptions
from app.shared.infra.exceptions import AITeachMeError, InvalidImportPackageError
from app.workflows.support import course_shares as course_shares_module
from app.shared.infra.storage import build_course_storage_scope
from app.utils.time import utcnow
from app.workflows.digest.docgen.lib import build_lifecycle as docgen_build_lifecycle
from app.workflows.digest.common import indexing, materialize
from app.workflows.digest.common.section_splitter import split_into_sections
from app.workflows.support.export_import import exports as export_module
from app.workflows.support.export_import import imports as import_module


COURSE_ID = "course_math00000000"
IMPORTED_COURSE_ID = "course_imported1234"
_VALID_PNG_BYTES = b"\x89PNG\r\n\x1a\nverified-image"
EMPTY_DOCS_COURSE_ID = "course_emptydocs000"
LEGACY_DOCS_COURSE_ID = "course_legacydocs00"
PUBLISHED_COVER_FILENAME = "cover.published123.png"
UNPUBLISHED_COVER_FILENAME = "cover.unpublished999.png"


class _FakeStore:
    def __init__(self) -> None:
        self.writes: dict[str, bytes] = {}
        self.read_keys: list[str] = []

    def list_prefix(self, prefix: str) -> list[str]:
        if "/files/" in prefix:
            return sorted(key for key in self.writes if key.startswith(prefix))
        return [
            f"{prefix.rstrip('/')}/cover.png",
            f"{prefix.rstrip('/')}/{PUBLISHED_COVER_FILENAME}",
            f"{prefix.rstrip('/')}/{UNPUBLISHED_COVER_FILENAME}",
        ]

    def read_json_raw(self, key: str) -> dict[str, object] | None:
        if key.endswith("/knowledge_markdowns/manifest.json"):
            namespace = key.split("/knowledge_markdowns/", 1)[0]
            return {
                "docgen_manifest_key": (
                    f"{namespace}/knowledge_markdowns/versions/v0001/stale/docgen_manifest.json"
                )
            }
        if key.endswith("/versions/v0001/receipt/docgen_manifest.json"):
            namespace = key.split("/knowledge_markdowns/", 1)[0]
            return {
                "cover_artifact": {
                    "storage_key": f"{namespace}/assets/docgen/{PUBLISHED_COVER_FILENAME}",
                }
            }
        if key.endswith("/versions/v0001/stale/docgen_manifest.json"):
            namespace = key.split("/knowledge_markdowns/", 1)[0]
            return {
                "cover_artifact": {
                    "storage_key": f"{namespace}/assets/docgen/{UNPUBLISHED_COVER_FILENAME}",
                }
            }
        return None

    def read_text(self, _key: str) -> str:
        return ""

    def read_bytes(self, key: str) -> bytes:
        self.read_keys.append(key)
        if key in self.writes:
            return self.writes[key]
        if key.endswith(PUBLISHED_COVER_FILENAME):
            return b"cover-bytes"
        if key.endswith("/cover.png"):
            return b"stale-cover-bytes"
        raise AssertionError(f"unexpected cover read: {key}")

    def write_bytes(self, key: str, data: bytes) -> None:
        self.writes[key] = data

    def exists(self, key: str) -> bool:
        return key in self.writes

    def delete_prefix(self, prefix: str) -> int:
        self.writes = {key: value for key, value in self.writes.items() if not key.startswith(prefix)}
        return 1

    def user_file_scope(self, *, user_id: str):
        from app.shared.infra.storage.course_scope import build_user_file_storage_scope

        return build_user_file_storage_scope(user_id=user_id)


def _run_store_sync(func, *args, default=None, **kwargs):
    try:
        return func(*args, **kwargs)
    except Exception:
        return default


@pytest.fixture
def export_import_store(monkeypatch: pytest.MonkeyPatch) -> _FakeStore:
    store = _FakeStore()
    monkeypatch.setattr(export_module, "get_content_store", lambda: store)
    monkeypatch.setattr(import_module, "get_content_store", lambda: store)
    monkeypatch.setattr(export_module, "run_store_sync", _run_store_sync)
    monkeypatch.setattr(import_module, "run_store_sync", _run_store_sync)
    monkeypatch.setattr(import_module, "ensure_published_knowledge_manifest", lambda *args, **kwargs: None)
    return store


@pytest.fixture
def session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        yield db


def _seed_course_graph(session: Session) -> None:
    course = Course(
        id=COURSE_ID,
        user_id="user-1",
        name="Linear Algebra",
        description="Matrix course",
        user_intent="Review fundamentals",
        settings_json='{"embedding":{"mode":"enabled"},"course_icon_key":"math"}',
    )
    first = KnowledgeUnit(
        course_id=COURSE_ID,
        knowledge_unit_type="concept",
        canonical_name="Matrices",
        normalized_name="matrices",
        status="active",
    )
    second = KnowledgeUnit(
        course_id=COURSE_ID,
        knowledge_unit_type="concept",
        canonical_name="Determinants",
        normalized_name="determinants",
        status="active",
    )
    planner_session = ChatSession(
        id="session-1",
        course_id=COURSE_ID,
        user_id="user-1",
        title="Planner",
        source="build_planner",
        meta_json={
            "confirmed_plan": {
                "id": "plan-1",
                "course_id": COURSE_ID,
                "selected_file_ids": ["file-old"],
                "plan_json": {"course_id": COURSE_ID, "selected_file_ids": ["file-old"]},
            }
        },
    )
    session.add(course)
    session.add(first)
    session.add(second)
    session.add(planner_session)
    session.add(
        KnowledgeDocument(
            course_id=COURSE_ID,
            chapter_index=1,
            title="Matrices",
            markdown_content="# Matrices",
            markdown_path=(
                f"users/user-1/courses/{COURSE_ID}/knowledge_markdowns/"
                "versions/v0001/receipt/chapter_01_Matrices.md"
            ),
            is_current=True,
            status="published",
        )
    )
    session.commit()
    session.refresh(first)
    session.refresh(second)
    session.add(
        KnowledgeEdge(
            course_id=COURSE_ID,
            source_node_id=int(first.id or 0),
            target_node_id=int(second.id or 0),
            edge_type="prerequisite_for",
            status="active",
            description="Matrices support determinants",
            confidence=0.8,
        )
    )
    session.commit()


def _write_import_fixture(tmp_path: Path, tables: dict[str, list[dict]]) -> Path:
    package_path = tmp_path / "synthetic-import.atmx"
    manifest = export_module._ExportManifest(
        course=export_module._ManifestCourse(course_id=COURSE_ID, name="Import regression"),
    )
    with zipfile.ZipFile(package_path, "w") as archive:
        archive.writestr("manifest.json", manifest.model_dump_json())
        for table_name, records in tables.items():
            archive.writestr(f"db/{table_name}.json", json.dumps({"records": records}))
    return package_path


@pytest.mark.parametrize(("source_status", "expected_status"), [
    (None, "skipped"),
    ("pending", "skipped"),
    ("accepted", "skipped"),
    ("running", "skipped"),
    ("publishing", "skipped"),
    ("completed", "completed"),
    ("partial_failed", "partial_failed"),
    ("skipped", "skipped"),
    ("failed", "failed"),
    ("cancelled", "cancelled"),
])
def test_import_graph_sync_history_does_not_resume_source_tasks(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
    source_status: str | None, expected_status: str,
) -> None:
    timestamp = "2026-10-21T16:45:30"
    package_path = _write_import_fixture(tmp_path, {
        "course": [{
            "id": COURSE_ID, "name": "Geography",
            "build_lock_holder": '{"build_group_id":"source-group"}', "build_lock_at": timestamp,
        }],
        "knowledge_graph_sync_run": [{
            "id": 850, "course_id": COURSE_ID, "build_session_id": "source-build",
            "doc_version_no": 3, "graph_revision_no": 2,
            "metrics_json": '{"unit_change_count":7}',
            "started_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
            "finished_at": None if source_status != expected_status else timestamp,
            **({"status": source_status} if source_status is not None else {}),
        }],
    })

    result = import_module.import_course(
        session, file_path=package_path,
        options=ImportOptions(rebuild_embeddings=False), user_id="import-test",
    )
    session.expire_all()
    run = session.exec(select(KnowledgeGraphSyncRun).where(
        KnowledgeGraphSyncRun.course_id == result.course_id,
    )).one()

    course = session.get(Course, result.course_id)
    assert course is not None
    assert course.build_lock_holder is None
    assert course.build_lock_at is None
    assert run.status == expected_status
    assert run.doc_version_no == 3
    assert run.graph_revision_no == 2
    assert json.loads(run.metrics_json) == {"unit_change_count": 7}
    assert run.started_at == datetime.fromisoformat(timestamp)
    assert run.finished_at is not None
    if source_status != expected_status:
        assert run.build_session_id is None
        assert run.finished_at == run.updated_at
        assert run.updated_at > run.started_at
    else:
        assert run.build_session_id == "source-build"
        assert run.finished_at == datetime.fromisoformat(timestamp)
        assert run.updated_at == datetime.fromisoformat(timestamp)


@pytest.mark.parametrize("timestamp", [
    "2026-10-16T08:00:00",
    "2026-10-16T08:00:00Z",
    "2026-10-16T16:00:00+08:00",
])
def test_import_course_accepts_naive_and_aware_package_dates(
    session: Session, export_import_store: _FakeStore, tmp_path: Path, timestamp: str,
) -> None:
    package_path = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "Dates", "created_at": timestamp}],
        "chat_session": [{
            "id": "old-chat", "course_id": COURSE_ID, "title": "Dates",
            "created_at": timestamp, "updated_at": timestamp, "last_message_at": timestamp,
        }],
        "knowledge_document": [{
            "id": 1, "course_id": COURSE_ID, "title": "Dates", "chapter_index": 1,
            "created_at": timestamp, "updated_at": timestamp, "published_at": None,
        }],
    })

    result = import_module.import_course(
        session, file_path=package_path,
        options=ImportOptions(rebuild_embeddings=False), user_id="import-test",
    )

    assert result.imported_counts == {"course": 1, "knowledge_document": 1, "chat_session": 1}
    assert result.warnings == []
    session.expire_all()
    chat = session.exec(select(ChatSession).where(ChatSession.course_id == result.course_id)).one()
    document = session.exec(select(KnowledgeDocument).where(KnowledgeDocument.course_id == result.course_id)).one()
    assert isinstance(chat.created_at, datetime)
    assert isinstance(document.created_at, datetime)
    assert document.published_at is None


@pytest.mark.parametrize("preload_existing_file", [False, True])
@pytest.mark.parametrize("commit", [False, True])
def test_import_course_reports_constraint_conflict_and_rolls_back(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
    preload_existing_file: bool, commit: bool,
) -> None:
    existing_file = None
    if preload_existing_file:
        existing_file = RawFile(
            id="existing-file", user_id="import-test",
            filename="existing.md", filetype="md", file_path="existing.md",
        )
        session.add(existing_file)
        session.commit()
        session.expire_all()
        assert session.get(RawFile, "existing-file") is existing_file

    package_path = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "Conflicting links"}],
        "raw_file": [{"id": "old-file", "filename": "source.md", "filetype": "md", "file_path": ""}],
        "knowledge_unit": [
            {"id": index, "course_id": COURSE_ID, "knowledge_unit_type": "concept",
             "canonical_name": "Lists", "normalized_name": "lists"}
            for index in (1, 2)
        ],
    })

    with pytest.raises(InvalidImportPackageError, match="knowledge_unit"):
        import_module.import_course(
            session, file_path=package_path,
            options=ImportOptions(rebuild_embeddings=False), user_id="import-test", commit=commit,
        )

    assert session.is_active
    assert session.exec(select(Course)).all() == []
    assert session.exec(select(RawFile)).all() == ([] if existing_file is None else [existing_file])
    assert session.exec(select(CourseFileLink)).all() == []
    assert export_import_store.writes == {}


@pytest.mark.parametrize("existing_owner", [None, "import-test", "another-user"])
@pytest.mark.parametrize("different_parse_signature", [False, True])
def test_import_legacy_duplicate_sources_preserves_links_and_citations(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
    existing_owner: str | None, different_parse_signature: bool,
) -> None:
    existing_file = None
    file_data = {
        "filename": "lists.md", "filetype": "md", "file_path": "",
        "content_hash": "a" * 64, "file_size_bytes": 20,
        "parse_request_signature": "default", "status": "completed",
        "markdown_content": "# Lists\nA list contains ordered elements.",
    }
    if existing_owner:
        existing_file = RawFile(id="existing-source", user_id=existing_owner, **file_data)
        session.add(existing_file)
        session.commit()

    package_path = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "Legacy source reuse"}],
        "raw_file": [
            {**file_data, "id": "old-a", "user_id": "export-author"},
            {**file_data, "id": "old-b", "user_id": "export-author",
             "parse_request_signature": "alternate" if different_parse_signature else "default"},
        ],
        "course_file": [
            {"id": index, "file_id": old_id, "course_id": COURSE_ID}
            for index, old_id in enumerate(("old-a", "old-b"), 1)
        ],
        "retrieval_chunk": [
            {"id": index, "file_id": old_id, "course_id": COURSE_ID,
             "title": "Lists", "level": 1, "header_path": "Lists", "chunk_index": 1,
             "digest_chunk_uid": f"legacy-{old_id}", "content": file_data["markdown_content"]}
            for index, old_id in enumerate(("old-a", "old-b"), 10)
        ],
        "chat_session": [{"id": "old-chat", "course_id": COURSE_ID, "title": "Lists"}],
        "chat_message": [{
            "id": 99, "session_id": "old-chat", "course_id": COURSE_ID,
            "turn_id": "legacy-turn", "role": "assistant", "content": "See the source.", "source_chunk_id": 11,
            "contexts_json": [{"chunk_id": 11, "file_id": "old-b"}],
        }],
    })

    result = import_module.import_course(
        session, file_path=package_path,
        options=ImportOptions(rebuild_embeddings=False), user_id="import-test",
    )

    expected_count = 2 if different_parse_signature else 1
    links = session.exec(select(CourseFileLink).where(CourseFileLink.course_id == result.course_id)).all()
    chunks = session.exec(select(RetrievalChunk).where(RetrievalChunk.course_id == result.course_id)).all()
    message = session.exec(select(ChatMessage).where(ChatMessage.course_id == result.course_id)).one()
    assert len(links) == len(chunks) == expected_count
    assert {chunk.file_id for chunk in chunks} == {link.file_id for link in links}
    assert all(session.get(RawFile, link.file_id).user_id == "import-test" for link in links)
    if existing_owner == "import-test":
        assert "existing-source" in {link.file_id for link in links}
    elif existing_owner:
        assert "existing-source" not in {link.file_id for link in links}
        assert existing_file.user_id == existing_owner
    cited = session.get(RetrievalChunk, message.source_chunk_id)
    assert cited is not None
    assert message.contexts_json == [{"chunk_id": cited.id, "file_id": cited.file_id}]
    assert cited.content == file_data["markdown_content"]


@pytest.mark.parametrize("conflict", [
    {"content": "Different content"}, {"title": "Different title"},
    {"level": 2}, {"header_path": "Different section"}, {"is_active": False},
])
def test_import_does_not_merge_conflicting_retrieval_chunks(
    session: Session, export_import_store: _FakeStore, tmp_path: Path, conflict: dict,
) -> None:
    chunk = {
        "course_id": COURSE_ID, "file_id": "old-file", "chunk_index": 1,
        "title": "Lists", "level": 1, "header_path": "Lists", "content": "Lists are ordered.",
    }
    package_path = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "Conflicting chunks"}],
        "raw_file": [{"id": "old-file", "filename": "lists.md", "filetype": "md", "file_path": ""}],
        "retrieval_chunk": [
            {**chunk, "id": 1, "digest_chunk_uid": "old-a"},
            {**chunk, **conflict, "id": 2, "digest_chunk_uid": "old-b"},
        ],
    })

    with pytest.raises(InvalidImportPackageError, match="retrieval_chunk"):
        import_module.import_course(
            session, file_path=package_path,
            options=ImportOptions(rebuild_embeddings=False), user_id="import-test",
        )

    assert session.is_active
    assert session.exec(select(Course)).all() == []
    assert session.exec(select(RawFile)).all() == []
    assert session.exec(select(RetrievalChunk)).all() == []


def test_export_preview_and_archive_include_selected_course_graph(
    session: Session,
    export_import_store: _FakeStore,
) -> None:
    _seed_course_graph(session)
    options = ExportOptions(
        include_raw_markdowns=False,
        include_knowledge_docs=True,
        include_chat_history=False,
        include_exam_history=False,
        include_profile=False,
    )

    preview = export_module.preview_export(session, course_id=COURSE_ID, options=options)
    package_path = export_module.export_course(session, course_id=COURSE_ID, options=options)

    try:
        assert preview.course_name == "Linear Algebra"
        assert preview.stats.knowledge_unit_count == 2
        assert preview.stats.knowledge_edge_count == 1
        assert preview.stats.confirmed_build_plan_count == 1

        with zipfile.ZipFile(package_path, "r") as zf:
            names = set(zf.namelist())
            manifest = json.loads(zf.read("manifest.json"))
            units = json.loads(zf.read("db/knowledge_unit.json"))
            chat_sessions = json.loads(zf.read("db/chat_session.json"))

        assert "db/course.json" in names
        assert "knowledge/cover.png" in names
        assert manifest["course"]["course_id"] == COURSE_ID
        assert manifest["stats"]["knowledge_unit_count"] == 2
        assert manifest["package"]["capabilities"] == ["course_metadata", "knowledge_graph", "knowledge_docs"]
        assert units["count"] == 2
        assert chat_sessions["count"] == 1
        assert export_import_store.writes == {}
    finally:
        package_path.unlink(missing_ok=True)


def test_share_snapshot_strips_private_data_from_real_export(
    session: Session,
    export_import_store: _FakeStore,
) -> None:
    del export_import_store
    _seed_course_graph(session)
    course = session.get(Course, COURSE_ID)
    assert course is not None
    options = ExportOptions(
        include_raw_files=False,
        include_raw_markdowns=False,
        include_knowledge_docs=True,
        include_chat_history=False,
        include_exam_history=False,
        include_profile=False,
    )
    package_path = export_module.export_course(session, course_id=COURSE_ID, options=options)
    snapshot_path: Path | None = None

    try:
        snapshot_path, _stats = course_shares_module._build_share_snapshot(
            package_path,
            course=course,
            options=options,
        )
        with zipfile.ZipFile(snapshot_path, "r") as archive:
            names = set(archive.namelist())
            unpacked = b"\n".join(archive.read(name) for name in names)
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))

        assert names == {
            "manifest.json",
            "db/course.json",
            "db/knowledge_document.json",
            "db/knowledge_unit.json",
            "db/knowledge_edge.json",
        }
        assert manifest["extensions"]["share_snapshot_schema"] == "aiteachme.course-share.v1"
        for private_marker in (
            b"Review fundamentals",
            b"embedding",
            b"file-old",
            b"session-1",
            b"user-1",
        ):
            assert private_marker not in unpacked
    finally:
        package_path.unlink(missing_ok=True)
        if snapshot_path is not None:
            snapshot_path.unlink(missing_ok=True)


def test_mastery_drill_history_is_excluded_from_course_packages(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_course_graph(session)
    template = QuestionTemplate(
        course_id=COURSE_ID,
        question_type="single_choice",
        difficulty="medium",
        stem="Which matrix is invertible?",
        stem_hash="mastery-drill-export-template",
        options_json='["A", "B"]',
        answer="A",
        explanation="A has a non-zero determinant.",
    )
    session.add(template)
    session.flush()
    paper = ExamPaper(
        course_id=COURSE_ID,
        user_id="user-1",
        exam_mode="mastery_drill",
        status="graded",
        total_items=1,
        total_score=1.0,
        score_obtained=1.0,
    )
    session.add(paper)
    session.flush()
    item = ExamPaperItem(
        exam_paper_id=int(paper.id or 0),
        question_template_id=int(template.id or 0),
        item_order=1,
        stem_snapshot=template.stem,
        options_snapshot_json=template.options_json,
        answer_snapshot=template.answer,
        explanation_snapshot=template.explanation,
        difficulty=template.difficulty,
        question_type=template.question_type,
        answer_content="A",
        is_correct=True,
        score=1.0,
        score_obtained=1.0,
        score_max=1.0,
    )
    session.add(item)
    session.flush()
    drill = MasteryDrillSession(
        exam_paper_id=int(paper.id or 0),
        course_id=COURSE_ID,
        user_id="user-1",
        session_key="mastery-drill-export-session",
        status="completed",
        total_attempts=2,
        wrong_attempts=1,
        completion_key="mastery-drill-export-complete",
        completed_at=utcnow(),
    )
    session.add(drill)
    session.flush()
    session.add_all(
        [
            MasteryDrillAttempt(
                mastery_drill_session_id=int(drill.id or 0),
                exam_paper_item_id=int(item.id or 0),
                question_template_id=int(template.id or 0),
                attempt_no=1,
                attempt_key="mastery-drill-export-attempt-1",
                request_hash="request-hash-1",
                status="graded",
                answer_content="B",
                is_correct=False,
                score_obtained=0.0,
                score_max=1.0,
                answered_at=utcnow(),
            ),
            MasteryDrillAttempt(
                mastery_drill_session_id=int(drill.id or 0),
                exam_paper_item_id=int(item.id or 0),
                question_template_id=int(template.id or 0),
                attempt_no=2,
                attempt_key="mastery-drill-export-attempt-2",
                request_hash="request-hash-2",
                status="graded",
                answer_content="A",
                is_correct=True,
                score_obtained=1.0,
                score_max=1.0,
                answered_at=utcnow(),
            ),
        ]
    )
    session.commit()

    package_path = export_module.export_course(
        session,
        course_id=COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=False,
            include_chat_history=False,
            include_exam_history=True,
            include_profile=False,
        ),
    )
    target_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(target_engine)
    monkeypatch.setattr(import_module, "_create_unique_course_id", lambda _session: IMPORTED_COURSE_ID)

    try:
        with zipfile.ZipFile(package_path, "r") as exported:
            names = set(exported.namelist())
            assert "db/mastery_drill_session.json" not in names
            assert "db/mastery_drill_attempt.json" not in names
            exported_papers = json.loads(exported.read("db/exam_paper.json"))
            assert exported_papers["count"] == 0

        with Session(target_engine, expire_on_commit=False) as target_session:
            result = import_module.import_course(
                target_session,
                file_path=package_path,
                options=ImportOptions(new_course_name="Imported Algebra", rebuild_embeddings=False),
                user_id="user-2",
            )
            imported_templates = target_session.exec(
                select(QuestionTemplate).where(QuestionTemplate.course_id == IMPORTED_COURSE_ID)
            ).all()
            imported_papers = target_session.exec(
                select(ExamPaper).where(ExamPaper.course_id == IMPORTED_COURSE_ID)
            ).all()
            imported_drills = target_session.exec(
                select(MasteryDrillSession).where(MasteryDrillSession.course_id == IMPORTED_COURSE_ID)
            ).all()
            imported_attempts = target_session.exec(select(MasteryDrillAttempt)).all()

        assert len(imported_templates) == 1
        assert imported_papers == []
        assert imported_drills == []
        assert imported_attempts == []
        assert result.imported_counts.get("exam_paper", 0) == 0
        assert "mastery_drill_session" not in result.imported_counts
        assert "mastery_drill_attempt" not in result.imported_counts
    finally:
        package_path.unlink(missing_ok=True)


def test_export_skips_stale_cover_without_current_published_docs(
    session: Session,
    export_import_store: _FakeStore,
) -> None:
    session.add(
        Course(
            id=EMPTY_DOCS_COURSE_ID,
            user_id="user-1",
            name="Empty Docs",
        )
    )
    session.commit()

    package_path = export_module.export_course(
        session,
        course_id=EMPTY_DOCS_COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=True,
            include_chat_history=False,
            include_exam_history=False,
            include_profile=False,
        ),
    )

    try:
        with zipfile.ZipFile(package_path, "r") as zf:
            assert "knowledge/cover.png" not in set(zf.namelist())
        assert export_import_store.read_keys == []
    finally:
        package_path.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "invalid_path",
    [
        (
            f"users/foreign-user/courses/{COURSE_ID}/knowledge_markdowns/"
            "versions/v0001/receipt/chapter_02_Determinants.md"
        ),
        (
            f"users/user-1/courses/{COURSE_ID}/knowledge_markdowns/"
            "versions/v0001"
        ),
    ],
)
def test_export_skips_cover_when_versioned_current_docs_have_invalid_receipt_path(
    session: Session,
    export_import_store: _FakeStore,
    invalid_path: str,
) -> None:
    _seed_course_graph(session)
    session.add(
        KnowledgeDocument(
            course_id=COURSE_ID,
            chapter_index=2,
            title="Determinants",
            markdown_content="# Determinants",
            markdown_path=invalid_path,
            is_current=True,
            status="published",
        )
    )
    session.commit()

    package_path = export_module.export_course(
        session,
        course_id=COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=True,
            include_chat_history=False,
            include_exam_history=False,
            include_profile=False,
        ),
    )

    try:
        with zipfile.ZipFile(package_path, "r") as zf:
            assert "knowledge/cover.png" not in set(zf.namelist())
        assert export_import_store.read_keys == []
    finally:
        package_path.unlink(missing_ok=True)


def test_export_skips_legacy_storage_cover_without_current_doc_reference(
    session: Session,
    export_import_store: _FakeStore,
) -> None:
    session.add(
        Course(
            id=LEGACY_DOCS_COURSE_ID,
            user_id="user-1",
            name="Legacy Docs",
        )
    )
    session.add(
        KnowledgeDocument(
            course_id=LEGACY_DOCS_COURSE_ID,
            chapter_index=1,
            title="Legacy Chapter",
            markdown_content="# Legacy Chapter\n\nNo published cover reference.",
            markdown_path=None,
            is_current=True,
            status="published",
        )
    )
    session.commit()

    package_path = export_module.export_course(
        session,
        course_id=LEGACY_DOCS_COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=True,
            include_chat_history=False,
            include_exam_history=False,
            include_profile=False,
        ),
    )

    try:
        with zipfile.ZipFile(package_path, "r") as zf:
            assert "knowledge/cover.png" not in set(zf.namelist())
        assert export_import_store.read_keys == []
    finally:
        package_path.unlink(missing_ok=True)


def test_import_rewrites_legacy_docgen_cover_reference(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session.add(
        Course(
            id=LEGACY_DOCS_COURSE_ID,
            user_id="user-1",
            name="Legacy Docs",
        )
    )
    session.add(
        KnowledgeDocument(
            course_id=LEGACY_DOCS_COURSE_ID,
            chapter_index=1,
            title="Legacy Chapter",
            markdown_content=(
                f"![](../assets/docgen/{PUBLISHED_COVER_FILENAME})\n\n"
                "# Legacy Chapter"
            ),
            markdown_path=(
                f"users/user-1/courses/{LEGACY_DOCS_COURSE_ID}/"
                "knowledge_markdowns/chapter_01.md"
            ),
            is_current=True,
            status="published",
        )
    )
    session.commit()

    package_path = export_module.export_course(
        session,
        course_id=LEGACY_DOCS_COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=True,
            include_chat_history=False,
            include_exam_history=False,
            include_profile=False,
        ),
    )
    target_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(target_engine)
    monkeypatch.setattr(
        import_module,
        "_create_unique_course_id",
        lambda _session: IMPORTED_COURSE_ID,
    )

    try:
        with zipfile.ZipFile(package_path, "r") as exported:
            assert exported.read("knowledge/cover.png") == b"cover-bytes"

        with Session(target_engine, expire_on_commit=False) as target_session:
            import_module.import_course(
                target_session,
                file_path=package_path,
                options=ImportOptions(
                    new_course_name="Imported Legacy Docs",
                    rebuild_embeddings=False,
                ),
                user_id="user-2",
            )
            imported_doc = target_session.exec(
                select(KnowledgeDocument).where(
                    KnowledgeDocument.course_id == IMPORTED_COURSE_ID,
                    KnowledgeDocument.is_current.is_(True),
                    KnowledgeDocument.status == "published",
                )
            ).one()

        assert PUBLISHED_COVER_FILENAME not in imported_doc.markdown_content
        assert imported_doc.markdown_content.count(
            "![](../assets/docgen/cover.png)"
        ) == 1
        assert imported_doc.markdown_content.endswith("# Legacy Chapter")
    finally:
        package_path.unlink(missing_ok=True)


def test_import_course_remaps_ids_and_restores_docgen_assets(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_course_graph(session)
    course = session.get(Course, COURSE_ID)
    course.build_lock_holder = '{"build_group_id":"source-group"}'
    course.build_lock_at = utcnow()
    session.add(course)
    session.commit()
    package_path = export_module.export_course(
        session,
        course_id=COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=True,
            include_chat_history=False,
            include_exam_history=False,
            include_profile=False,
        ),
    )
    with zipfile.ZipFile(package_path, "r") as archive:
        exported_course = json.loads(archive.read("db/course.json").decode("utf-8"))["records"][0]
        assert "build_lock_holder" not in exported_course
        assert "build_lock_at" not in exported_course
    with zipfile.ZipFile(package_path, "a", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("share_assets/docgen/figure.png", _VALID_PNG_BYTES)
        zf.writestr("share_assets/docgen/active.html", "<script>alert(1)</script>")
        zf.writestr("share_assets/docgen/vector.svg", "<svg><script>alert(1)</script></svg>")
        zf.writestr("share_assets/docgen/fake.png", b"<html>not an image</html>")

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(import_module, "_create_unique_course_id", lambda session: IMPORTED_COURSE_ID)
    reexport_path: Path | None = None

    try:
        with Session(engine, expire_on_commit=False) as target_session:
            result = import_module.import_course(
                target_session,
                file_path=package_path,
                options=ImportOptions(new_course_name="Imported Algebra", rebuild_embeddings=False),
                user_id="user-2",
            )
            imported_course = target_session.exec(select(Course).where(Course.id == IMPORTED_COURSE_ID)).first()
            imported_units = target_session.exec(select(KnowledgeUnit).where(KnowledgeUnit.course_id == IMPORTED_COURSE_ID)).all()
            imported_edges = target_session.exec(select(KnowledgeEdge).where(KnowledgeEdge.course_id == IMPORTED_COURSE_ID)).all()
            imported_doc = target_session.exec(
                select(KnowledgeDocument)
                .where(
                    KnowledgeDocument.course_id == IMPORTED_COURSE_ID,
                    KnowledgeDocument.is_current.is_(True),
                    KnowledgeDocument.status == "published",
                )
                .order_by(
                    KnowledgeDocument.order_index,
                    KnowledgeDocument.chapter_index,
                    KnowledgeDocument.id,
                )
            ).first()
            published_result = docgen_build_lifecycle.get_docgen_result(
                target_session,
                course_id=IMPORTED_COURSE_ID,
                course_scope=build_course_storage_scope(
                    user_id="user-2",
                    course_id=IMPORTED_COURSE_ID,
                ),
            )
            reexport_path = export_module.export_course(
                target_session,
                course_id=IMPORTED_COURSE_ID,
                options=ExportOptions(
                    include_raw_markdowns=False,
                    include_knowledge_docs=True,
                    include_chat_history=False,
                    include_exam_history=False,
                    include_profile=False,
                ),
            )
            with zipfile.ZipFile(reexport_path, "r") as reexported:
                reexported_cover = reexported.read("knowledge/cover.png")

        assert result.course_id == IMPORTED_COURSE_ID
        assert result.course_name == "Imported Algebra"
        assert result.imported_counts["course"] == 1
        assert result.imported_counts["knowledge_unit"] == 2
        assert result.imported_counts["knowledge_edge"] == 1
        assert imported_course is not None
        assert imported_course.user_id == "user-2"
        assert imported_course.name == "Imported Algebra"
        assert len(imported_units) == 2
        assert len(imported_edges) == 1
        assert imported_doc is not None
        assert imported_doc.markdown_path is None
        assert imported_doc.markdown_content.startswith(
            "![](../assets/docgen/cover.png)\n\n# Matrices"
        )
        assert imported_doc.markdown_content.count(
            "![](../assets/docgen/cover.png)"
        ) == 1
        assert published_result.exists is True
        assert "![](../assets/docgen/cover.png)" in published_result.markdown
        assert "# Matrices" in published_result.markdown
        assert reexported_cover == b"cover-bytes"
        assert any(key.endswith("/assets/docgen/cover.png") for key in export_import_store.writes)
        shared_asset_key = f"users/user-2/courses/{IMPORTED_COURSE_ID}/assets/docgen/figure.png"
        assert export_import_store.writes[shared_asset_key] == _VALID_PNG_BYTES
        assert not any(key.endswith(("active.html", "vector.svg", "fake.png")) for key in export_import_store.writes)
        assert any("3 个图示或附件" in warning for warning in result.warnings)
    finally:
        package_path.unlink(missing_ok=True)
        if reexport_path is not None:
            reexport_path.unlink(missing_ok=True)


def test_import_course_can_defer_commit_and_cleanup_storage(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_course_graph(session)
    package_path = export_module.export_course(
        session,
        course_id=COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=False,
            include_knowledge_docs=True,
            include_chat_history=False,
            include_exam_history=False,
            include_profile=False,
        ),
    )
    target_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(target_engine)
    monkeypatch.setattr(import_module, "_create_unique_course_id", lambda session: IMPORTED_COURSE_ID)

    try:
        with Session(target_engine, expire_on_commit=False) as target_session:
            result = import_module.import_course(
                target_session,
                file_path=package_path,
                options=ImportOptions(new_course_name="Deferred Algebra", rebuild_embeddings=False),
                user_id="user-2",
                commit=False,
            )
            assert result.course_id == IMPORTED_COURSE_ID
            assert target_session.get(Course, IMPORTED_COURSE_ID) is not None

            target_session.rollback()
            assert target_session.get(Course, IMPORTED_COURSE_ID) is None

        import_module.cleanup_imported_course_artifacts(
            IMPORTED_COURSE_ID,
            user_id="user-2",
        )
        imported_prefix = f"users/user-2/courses/{IMPORTED_COURSE_ID}/"
        assert not any(key.startswith(imported_prefix) for key in export_import_store.writes)
    finally:
        target_engine.dispose()
        package_path.unlink(missing_ok=True)


@pytest.mark.parametrize("include_sources", [True, False])
def test_export_includes_unlinked_retrieval_sources_only_for_this_course(
    session: Session, export_import_store: _FakeStore, include_sources: bool,
) -> None:
    source_id = "published-knowledge-docs-" + hashlib.sha256(COURSE_ID.encode()).hexdigest()[:24]
    session.add_all([
        Course(id=COURSE_ID, user_id="user-1", name="Lists"),
        Course(id="course-other", user_id="user-2", name="Private"),
        RawFile(id=source_id, user_id="user-1", origin_course_id=COURSE_ID,
                filename="课程知识文档.md", filetype="markdown", file_path="", markdown_content="# Lists\n\nList content."),
        RawFile(id="uploaded", user_id="user-1", filename="notes.md", filetype="markdown", file_path=""),
        RawFile(id="unrelated", user_id="user-2", origin_course_id="course-other",
                filename="private.md", filetype="markdown", file_path="", markdown_content="Private content"),
        CourseFileLink(course_id=COURSE_ID, file_id="uploaded"),
        RetrievalChunk(course_id=COURSE_ID, file_id=source_id, title="Lists", level=1,
                       header_path="Lists", chunk_index=0, digest_chunk_uid="list-chunk", content="List content."),
        RetrievalChunk(course_id="course-other", file_id="unrelated", title="Private", level=1,
                       header_path="Private", chunk_index=0, digest_chunk_uid="private-chunk", content="Private content"),
    ])
    session.commit()
    options = ExportOptions(include_raw_markdowns=include_sources, include_knowledge_docs=False)
    preview = export_module.preview_export(session, course_id=COURSE_ID, options=options)
    package_path = export_module.export_course(session, course_id=COURSE_ID, options=options)
    try:
        with zipfile.ZipFile(package_path) as archive:
            if include_sources:
                sources = json.loads(archive.read("db/raw_file.json"))["records"]
                chunks = json.loads(archive.read("db/retrieval_chunk.json"))["records"]
                links = json.loads(archive.read("db/course_file.json"))["records"]
                assert {record["id"] for record in sources} == {source_id, "uploaded"}
                assert {record["file_id"] for record in chunks} == {source_id}
                assert {record["file_id"] for record in links} == {"uploaded"}
                assert preview.stats.raw_file_count == 2
                assert json.loads(archive.read("manifest.json"))["stats"]["raw_file_count"] == 2
            else:
                assert "db/raw_file.json" not in archive.namelist()
                assert "db/retrieval_chunk.json" not in archive.namelist()
                assert preview.stats.raw_file_count == 0
    finally:
        package_path.unlink(missing_ok=True)


@pytest.mark.anyio
@pytest.mark.parametrize("source_metadata", ["present", "empty", "missing"])
async def test_import_preserves_published_retrieval_sources_and_can_reindex(
    session: Session, export_import_store: _FakeStore, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, source_metadata: str,
) -> None:
    source_id = "published-knowledge-docs-" + hashlib.sha256(COURSE_ID.encode()).hexdigest()[:24]
    new_source_id = "published-knowledge-docs-" + hashlib.sha256(IMPORTED_COURSE_ID.encode()).hexdigest()[:24]
    markdown = "# Lists\n\nLists store values.\n\n## Indexing\n\nPositions start at zero."
    sections = split_into_sections(markdown, file_id=source_id, filename="课程知识文档.md")
    tables = {
        "course": [{"id": COURSE_ID, "user_id": "user-1", "name": "Lists"}],
        "raw_file": [{"id": source_id, "user_id": "user-1", "origin_course_id": COURSE_ID,
                      "filename": "课程知识文档.md", "filetype": "markdown", "file_path": "",
                      "markdown_content": markdown}] if source_metadata == "present" else [],
        "retrieval_chunk": [
            {"id": 100 + index, "course_id": COURSE_ID, "file_id": source_id,
             "title": section.title, "level": section.level, "header_path": section.header_path,
             "chunk_index": section.chunk_index, "digest_chunk_uid": section.digest_chunk_uid,
             "content": section.normalized_content, "embedding_model": "old-model", "vector_ref": "old-table"}
            for index, section in enumerate(sections)
        ],
        "knowledge_document": [{"id": 10, "course_id": COURSE_ID, "chapter_index": 1,
                                "title": "Lists", "markdown_content": markdown,
                                "status": "published", "is_current": True}],
        "chat_session": [{"id": "chat-old", "course_id": COURSE_ID, "user_id": "user-1", "title": "QA"}],
        "chat_message": [{"id": 200, "course_id": COURSE_ID, "user_id": "user-1",
                          "session_id": "chat-old", "turn_id": "turn", "role": "assistant", "content": "Lists store values.",
                          "source_chunk_id": 100, "contexts_json": [{"chunk_id": 100, "file_id": source_id}]}],
    }
    if source_metadata == "missing":
        tables.pop("raw_file")
    package_path = tmp_path / "published.atmx"
    with zipfile.ZipFile(package_path, "w") as archive:
        archive.writestr("manifest.json", json.dumps({
            "format_version": "1.0", "course": {"course_id": COURSE_ID, "name": "Lists"},
        }))
        for table, records in tables.items():
            archive.writestr(f"db/{table}.json", json.dumps({"table": table, "records": records}))
    monkeypatch.setattr(import_module, "_create_unique_course_id", lambda db: IMPORTED_COURSE_ID)
    result = import_module.import_course(
        session, file_path=package_path, user_id="user-2", options=ImportOptions(rebuild_embeddings=False),
    )
    assert result.imported_counts["retrieval_chunk"] == len(sections)
    assert result.imported_counts["raw_file"] == 1
    assert result.warnings == []
    source = session.get(RawFile, new_source_id)
    assert source is not None
    assert source.user_id == "user-2"
    assert source.origin_course_id == IMPORTED_COURSE_ID
    assert session.get(RawFile, source_id) is None
    chunks = session.exec(select(RetrievalChunk).where(RetrievalChunk.course_id == IMPORTED_COURSE_ID)).all()
    assert {chunk.file_id for chunk in chunks} == {new_source_id}
    assert all(chunk.embedding_model is None and chunk.vector_ref is None for chunk in chunks)
    chunk_ids = {int(chunk.id) for chunk in chunks}
    message = session.exec(select(ChatMessage).where(ChatMessage.course_id == IMPORTED_COURSE_ID)).one()
    assert message.source_chunk_id in chunk_ids
    assert message.contexts_json == [{"chunk_id": message.source_chunk_id, "file_id": new_source_id}]

    @contextmanager
    def transaction():
        with Session(session.get_bind(), expire_on_commit=False) as db:
            yield db
            db.commit()

    monkeypatch.setattr(materialize, "managed_session", transaction)
    monkeypatch.setattr(materialize, "_load_chunk_manifest", lambda cid: None)
    monkeypatch.setattr(materialize, "_write_chunk_manifest", lambda *args: "manifest.json")
    monkeypatch.setattr(materialize, "get_runtime_embedding_config", lambda: SimpleNamespace(embedding_model=None))
    monkeypatch.setattr(materialize, "get_course_vector_capability", lambda *args: SimpleNamespace(writable=False))
    await indexing.index_published_knowledge_docs_for_retrieval(
        course_id=IMPORTED_COURSE_ID, markdown=markdown, raise_errors=True,
    )
    session.expire_all()
    reindexed = session.exec(select(RetrievalChunk).where(RetrievalChunk.course_id == IMPORTED_COURSE_ID)).all()
    assert {int(chunk.id) for chunk in reindexed} == chunk_ids
    assert session.get(RawFile, new_source_id).markdown_content == markdown
    reexport_path = export_module.export_course(session, course_id=IMPORTED_COURSE_ID)
    try:
        with zipfile.ZipFile(reexport_path) as archive:
            assert json.loads(archive.read("db/retrieval_chunk.json"))["count"] == len(sections)
            assert {record["id"] for record in json.loads(archive.read("db/raw_file.json"))["records"]} == {new_source_id}
    finally:
        reexport_path.unlink(missing_ok=True)


def test_import_course_remaps_chat_context_citation_ids(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del export_import_store
    course = Course(id=COURSE_ID, user_id="user-1", name="Citation Course")
    unit = KnowledgeUnit(
        course_id=COURSE_ID,
        knowledge_unit_type="concept",
        canonical_name="Eigenvalues",
        normalized_name="eigenvalues",
        status="active",
    )
    raw_file = RawFile(
        id="file-old",
        user_id="user-1",
        origin_course_id=COURSE_ID,
        origin_course_name="Citation Course",
        filename="lecture.pdf",
        filetype="pdf",
        file_path="users/user-1/files/file-old/raw.pdf",
        markdown_content="# Eigenvalues",
        content_hash="sha256-old-chat-context",
        file_size_bytes=128,
        status="completed",
        ingest_status="completed",
    )
    link = CourseFileLink(user_id="user-1", course_id=COURSE_ID, file_id=raw_file.id)
    chat_session = ChatSession(
        id="chat-1",
        course_id=COURSE_ID,
        user_id="user-1",
        title="Citation Chat",
        source="quick_chat",
    )
    session.add(course)
    session.add(unit)
    session.add(raw_file)
    session.add(link)
    session.add(chat_session)
    session.commit()
    session.refresh(unit)

    chunk = RetrievalChunk(
        course_id=COURSE_ID,
        file_id=raw_file.id,
        title="Eigenvalues section",
        level=1,
        header_path="Eigenvalues",
        chunk_index=1,
        digest_chunk_uid="chunk-old",
        content="Eigenvalues summarize linear transformations.",
    )
    session.add(chunk)
    session.commit()
    session.refresh(chunk)

    old_chunk_id = int(chunk.id or 0)
    old_unit_id = int(unit.id or 0)
    session.add(
        ChatMessage(
            course_id=COURSE_ID,
            user_id="user-1",
            session_id=chat_session.id,
            turn_id="turn-1",
            role="assistant",
            content="See the cited section.",
            source_chunk_id=old_chunk_id,
            contexts_json=[
                {
                    "chunk_id": old_chunk_id,
                    "file_id": raw_file.id,
                    "title": "Eigenvalues section",
                    "header_path": "Eigenvalues",
                    "score": 0.91,
                    "knowledge_unit_id": old_unit_id,
                    "knowledge_unit_name": "Eigenvalues",
                    "knowledge_unit_type": "concept",
                    "retrieval_source": "vector",
                }
            ],
        )
    )
    session.commit()

    package_path = export_module.export_course(
        session,
        course_id=COURSE_ID,
        options=ExportOptions(
            include_raw_markdowns=True,
            include_knowledge_docs=False,
            include_chat_history=True,
            include_exam_history=False,
            include_profile=False,
        ),
    )
    monkeypatch.setattr(import_module, "_create_unique_course_id", lambda session: IMPORTED_COURSE_ID)

    try:
        import_module.import_course(
            session,
            file_path=package_path,
            options=ImportOptions(new_course_name="Imported Citations", rebuild_embeddings=False),
            user_id="user-2",
        )

        imported_message = session.exec(
            select(ChatMessage).where(
                ChatMessage.course_id == IMPORTED_COURSE_ID,
                ChatMessage.role == "assistant",
            )
        ).first()
        imported_unit = session.exec(
            select(KnowledgeUnit).where(
                KnowledgeUnit.course_id == IMPORTED_COURSE_ID,
                KnowledgeUnit.canonical_name == "Eigenvalues",
            )
        ).first()

        assert imported_message is not None
        assert imported_unit is not None
        assert imported_message.source_chunk_id is not None
        assert imported_message.source_chunk_id != old_chunk_id

        imported_chunk = session.get(RetrievalChunk, imported_message.source_chunk_id)
        contexts = imported_message.contexts_json

        assert imported_chunk is not None
        assert isinstance(contexts, list)
        assert contexts[0]["chunk_id"] == imported_message.source_chunk_id
        assert contexts[0]["file_id"] == imported_chunk.file_id
        assert contexts[0]["knowledge_unit_id"] == imported_unit.id
    finally:
        package_path.unlink(missing_ok=True)


def test_manifest_and_table_helpers_expose_package_contract(tmp_path: Path) -> None:
    manifest = export_module._build_manifest(
        Course(id=COURSE_ID, user_id="user-1", name="Linear Algebra", settings_json='{"course_icon_key":"math"}'),
        {
            "course": [{"id": COURSE_ID}],
            "knowledge_unit": [{"id": 1}],
            "chat_session": [{"meta_json": {"confirmed_plan": {"id": "plan-1"}}}],
        },
        ExportOptions(include_raw_markdowns=True, include_chat_history=True, include_exam_history=False, include_profile=True),
    )

    manifest_dir = tmp_path / "package"
    manifest_dir.mkdir()
    (manifest_dir / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")

    read_back = export_module._read_manifest(manifest_dir)
    table_contract = export_module._build_manifest_tables({"course": [{}], "unknown": [{}, {}]})

    assert "raw_file_metadata" in manifest.package.capabilities
    assert "profile" in manifest.package.capabilities
    assert manifest.stats.confirmed_build_plan_count == 1
    assert read_back.package.kind == "course_export"
    assert table_contract[0].name == "course"
    assert table_contract[1].id_type == "auto"


def test_settings_and_foreign_key_remap_helpers_normalize_import_records() -> None:
    record = {
        "settings_json": {"embedding": {"mode": "enabled"}},
        "course_id": "old",
        "source_file_ids_json": '["old-file", "missing"]',
        "entity_type": "unit",
        "entity_id": "old-unit",
    }
    disabled_record = {
        "settings_json": {"embedding": {"mode": "disabled"}, "course_icon_key": "math"},
    }
    warnings: list[str] = []
    id_map: dict[str, dict[Any, Any]] = {
        "raw_file": {"old-file": "new-file"},
        "knowledge_unit": {"old-unit": 10},
    }

    export_module._prepare_imported_course_settings(record, "Linear Algebra")
    export_module._prepare_imported_course_settings(disabled_record, "Linear Algebra")
    export_module._remap_json_int_list_text_field(
        record,
        "source_file_ids_json",
        "raw_file",
        id_map,
        "knowledge_graph_source_ref",
        warnings,
    )
    export_module._remap_graph_source_ref_entity(record, id_map, warnings)

    assert "embedding" not in json.loads(record["settings_json"])
    disabled_settings = json.loads(disabled_record["settings_json"])
    assert "embedding" not in disabled_settings
    assert disabled_settings["course_icon_key"] == "math"
    assert json.loads(record["source_file_ids_json"]) == ["new-file"]
    assert record["entity_id"] == 10
    assert warnings == ["knowledge_graph_source_ref.source_file_ids_json: ref missing not found in raw_file"]

    fk_record = {"question_template_id": "1", "source_ids": ["1", "2", "missing"]}
    export_module._remap_fk(fk_record, "question_template_id", "question_template", {"question_template": {1: 100}}, "link", warnings)
    export_module._remap_id_list_field(
        fk_record,
        "source_ids",
        "question_template",
        {"question_template": {"1": 100, 2: 200}},
        "link",
        warnings,
    )

    assert fk_record["question_template_id"] == 100
    assert fk_record["source_ids"] == [100, 200]
    assert warnings[-1] == "link.source_ids: ref missing not found in question_template"


def test_planner_meta_remap_updates_plan_identity_and_selected_files() -> None:
    record = {
        "id": "new-session",
        "meta_json": {
            "planner_session_id": "old-session",
            "selected_file_ids": ["old-file", "missing"],
            "latest_plan": {
                "course_id": "old-course",
                "course": "old-course",
                "planner_session_id": "old-session",
                "selected_file_ids": ["old-file"],
                "planner_context": {"planner_session_id": "old-session"},
            },
            "confirmed_plan_id": "old-plan",
            "confirmed_plan": {
                "id": "old-plan",
                "course_id": "old-course",
                "selected_file_ids": ["old-file"],
                "plan_json": {
                    "course_id": "old-course",
                    "selected_file_ids": ["old-file"],
                    "planner_context": {"planner_session_id": "old-session"},
                },
            },
        },
    }
    warnings: list[str] = []

    export_module._remap_planner_meta(
        record,
        new_course_id=IMPORTED_COURSE_ID,
        user_id="user-2",
        id_map={"raw_file": {"old-file": "new-file"}},
        warnings=warnings,
    )

    meta = record["meta_json"]
    assert meta["planner_session_id"] == "new-session"
    assert meta["selected_file_ids"] == ["new-file"]
    assert meta["latest_plan"]["course_id"] == IMPORTED_COURSE_ID
    assert meta["latest_plan"]["course"] == IMPORTED_COURSE_ID
    assert meta["latest_plan"]["planner_session_id"] == "new-session"
    assert meta["latest_plan"]["selected_file_ids"] == ["new-file"]
    assert meta["latest_plan"]["planner_context"]["planner_session_id"] == "new-session"
    assert meta["confirmed_plan"]["course_id"] == IMPORTED_COURSE_ID
    assert meta["confirmed_plan"]["user_id"] == "user-2"
    assert meta["confirmed_plan"]["selected_file_ids"] == ["new-file"]
    assert meta["confirmed_plan"]["plan_json"]["confirmed_plan_id"] == meta["confirmed_plan"]["id"]
    assert meta["confirmed_plan"]["plan_json"]["planner_context"]["planner_session_id"] == "new-session"
    assert meta["confirmed_plan_history"][0]["id"] == meta["confirmed_plan"]["id"]


def test_import_archive_validation_rejects_bad_shapes_and_paths(tmp_path: Path) -> None:
    traversal_zip = tmp_path / "traversal.atmx"
    with zipfile.ZipFile(traversal_zip, "w") as zf:
        zf.writestr("../evil.txt", "no")

    with zipfile.ZipFile(traversal_zip, "r") as zf:
        with pytest.raises(InvalidImportPackageError):
            import_module._safe_extract_archive(zf, tmp_path / "extract")

    bad_table = tmp_path / "bad.json"
    bad_table.write_text('{"records": "not-a-list"}', encoding="utf-8")
    with pytest.raises(InvalidImportPackageError):
        import_module._read_table_records(bad_table, "course")

    bad_manifest_dir = tmp_path / "bad-manifest"
    bad_manifest_dir.mkdir()
    (bad_manifest_dir / "manifest.json").write_text('{"format_version":"999","course":{"course_id":"x","name":"x"}}', encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported format version"):
        export_module._read_manifest(bad_manifest_dir)


def test_public_share_asset_extraction_accepts_docgen_relative_prefix() -> None:
    documents = [
        {
            "markdown_content": (
                "![](../assets/docgen/cover.png)\n"
                "![](../../assets/private.png)\n"
                "![](../assets/docgen/../private.png)"
            )
        }
    ]

    assert export_module.extract_referenced_asset_paths(
        documents,
        local_only=True,
    ) == ["docgen/cover.png"]


def test_unpack_files_restores_share_assets_without_cover(
    session: Session,
    tmp_path: Path,
    export_import_store: _FakeStore,
) -> None:
    share_asset = tmp_path / "share_assets" / "docgen" / "figure.png"
    share_asset.parent.mkdir(parents=True)
    share_asset.write_bytes(_VALID_PNG_BYTES)

    import_module._unpack_files(
        session,
        tmp_path,
        IMPORTED_COURSE_ID,
        user_id="user-2",
        file_id_map={},
    )

    expected_key = (
        f"users/user-2/courses/{IMPORTED_COURSE_ID}/assets/docgen/figure.png"
    )
    assert export_import_store.writes[expected_key] == _VALID_PNG_BYTES


def test_restore_share_assets_requires_safe_type_magic_and_size(
    tmp_path: Path,
    export_import_store: _FakeStore,
) -> None:
    share_root = tmp_path / "share_assets" / "nested"
    share_root.mkdir(parents=True)
    valid_assets = {
        "image.png": _VALID_PNG_BYTES,
        "photo.jpg": b"\xff\xd8\xff\xe0jpeg",
        "photo.jpeg": b"\xff\xd8\xff\xe1jpeg",
        "animation.gif": b"GIF89aimage",
        "diagram.webp": b"RIFF\x04\x00\x00\x00WEBPimage",
    }
    for filename, data in valid_assets.items():
        (share_root / filename).write_bytes(data)
    (share_root / "active.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (share_root / "vector.svg").write_text("<svg><script>alert(1)</script></svg>", encoding="utf-8")
    (share_root / "fake.png").write_bytes(b"<html>not an image</html>")

    course_scope = import_module.build_course_storage_scope(
        user_id="user-2",
        course_id=IMPORTED_COURSE_ID,
    )
    import_module._restore_share_assets(
        tmp_path,
        course_scope=course_scope,
        content_store=export_import_store,
    )

    expected_keys = {
        f"{course_scope.namespace}/assets/nested/{filename}"
        for filename in valid_assets
    }
    assert set(export_import_store.writes) == expected_keys
    assert all(export_import_store.writes[key] == valid_assets[key.rsplit("/", 1)[-1]] for key in expected_keys)

    large_root = tmp_path / "large" / "share_assets"
    large_root.mkdir(parents=True)
    large_image = large_root / "too-large.png"
    with large_image.open("wb") as file:
        file.write(_VALID_PNG_BYTES)
        file.truncate(import_module.MAX_IMPORTED_SHARE_ASSET_BYTES + 1)

    with pytest.raises(InvalidImportPackageError, match="16 MiB"):
        import_module._restore_share_assets(
            tmp_path / "large",
            course_scope=course_scope,
            content_store=export_import_store,
        )


def test_import_lookup_and_background_rebuild_scheduling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(import_module, "_import_embedding_rebuild_route_unavailable_reason", lambda: None)

    assert import_module._lookup_imported_id("1", {1: "one"}) == "one"
    assert import_module._lookup_imported_id(2, {"2": "two"}) == "two"
    assert import_module._lookup_imported_or_existing_id("existing", {"old": "existing"}) == "existing"
    assert import_module._import_embedding_rebuild_concurrency_limit(global_limit=10) == 1
    assert import_module._import_embedding_rebuild_concurrency_limit(global_limit=3) == 1
    assert import_module._import_embedding_rebuild_concurrency_limit(global_limit=1) == 1
    assert import_module.spawn_imported_embedding_rebuild_background(
        None,
        course_id=IMPORTED_COURSE_ID,
        imported_counts={"retrieval_chunk": 0},
    ) is False
    assert import_module.spawn_imported_embedding_rebuild_background(
        None,
        course_id=IMPORTED_COURSE_ID,
        imported_counts={"retrieval_chunk": 2},
    ) is False

    class Registry:
        def __init__(self) -> None:
            self.names: list[str] = []

        def spawn(self, coroutine, **kwargs) -> None:
            coroutine.close()
            self.names.append(kwargs["name"])

    registry = Registry()
    assert import_module.spawn_imported_embedding_rebuild_background(
        registry,
        course_id=IMPORTED_COURSE_ID,
        imported_counts={"retrieval_chunk": 2},
    ) is True
    assert registry.names == [f"course.import.embeddings:{IMPORTED_COURSE_ID}"]


def test_import_embedding_rebuild_not_scheduled_when_model_route_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        import_module,
        "_import_embedding_rebuild_route_unavailable_reason",
        lambda: "embedding route unavailable",
    )

    class Registry:
        def spawn(self, coroutine, **_kwargs) -> None:  # pragma: no cover - must not be called
            coroutine.close()
            raise AssertionError("background rebuild should not be scheduled")

    assert import_module.spawn_imported_embedding_rebuild_background(
        Registry(),
        course_id=IMPORTED_COURSE_ID,
        imported_counts={"retrieval_chunk": 2},
    ) is False


def test_imported_embedding_rebuild_reserves_foreground_llm_slots(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    session.add(
        Course(
            id=IMPORTED_COURSE_ID,
            user_id="user-2",
            name="Imported Algebra",
            settings_json='{"embedding":{"mode":"enabled"}}',
        )
    )
    session.add(
        RawFile(
            id="imported-file-1",
            user_id="user-2",
            filename="algebra.md",
            filetype="markdown",
            file_path="algebra.md",
        )
    )
    for index in range(5):
        session.add(
            RetrievalChunk(
                course_id=IMPORTED_COURSE_ID,
                file_id="imported-file-1",
                title=f"Chunk {index}",
                level=1,
                header_path=f"Chunk {index}",
                chunk_index=index,
                digest_chunk_uid=f"chunk-{index}",
                content=f"content {index}",
            )
        )
    session.commit()

    async def fake_aembed_texts(texts, *, batch_size=None, soft_fail=False, model=None, max_concurrent=None, **_kwargs):
        captured["text_count"] = len(texts)
        captured["batch_size"] = batch_size
        captured["soft_fail"] = soft_fail
        captured["model"] = model
        captured["max_concurrent"] = max_concurrent
        return [[0.1, 0.2] for _ in texts]

    def fake_bulk_insert_embeddings(_session, *, course_id, chunk_ids, embeddings, embedding_model=None):
        captured["course_id"] = course_id
        captured["chunk_ids"] = list(chunk_ids)
        captured["embedding_count"] = len(embeddings)
        captured["embedding_model"] = embedding_model

    monkeypatch.setattr(import_module, "should_generate_course_embeddings", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        import_module,
        "get_runtime_embedding_config",
        lambda: SimpleNamespace(embedding_model="text-embedding-v4"),
    )
    monkeypatch.setattr(import_module, "get_llm_concurrency_limit", lambda: 10)
    monkeypatch.setattr(import_module, "aembed_texts", fake_aembed_texts)
    monkeypatch.setattr(import_module.knowledge_repo, "bulk_insert_embeddings", fake_bulk_insert_embeddings)

    warnings: list[str] = []
    import_module._rebuild_imported_embeddings(
        session,
        course_id=IMPORTED_COURSE_ID,
        imported_counts={"retrieval_chunk": 5},
        warnings=warnings,
    )

    assert warnings == []
    assert captured["text_count"] == 5
    assert captured["batch_size"] == 1
    assert captured["soft_fail"] is True
    assert captured["model"] == "text-embedding-v4"
    assert captured["max_concurrent"] == 1
    assert captured["course_id"] == IMPORTED_COURSE_ID
    assert captured["embedding_count"] == 5
    assert captured["embedding_model"] == "text-embedding-v4"


def test_course_content_can_be_exported_without_retired_types_and_imported(
    session: Session, export_import_store: _FakeStore,
) -> None:
    _seed_course_graph(session)
    session.add(QuestionTypeRegistry(course_id=COURSE_ID, scope="course", type_key="custom_old",
                                     display_name="历史题型", source="upload", is_system=False))
    session.commit()
    options = ExportOptions(include_raw_markdowns=False, include_knowledge_docs=True,
                            include_chat_history=False, include_exam_history=False, include_profile=False)
    preview = export_module.preview_export(session, course_id=COURSE_ID, options=options)
    assert preview.stats.question_type_registry_count == 0
    package = export_module.export_course(session, course_id=COURSE_ID, options=options)
    try:
        with zipfile.ZipFile(package) as archive:
            assert "db/question_type_registry.json" not in archive.namelist()
            assert "db/question_type_package_version.json" not in archive.namelist()
        result = import_module.import_course(session, file_path=package,
            options=ImportOptions(rebuild_embeddings=False), user_id="user-2")
        assert session.get(Course, result.course_id) is not None
        assert result.imported_counts.get("question_type_registry", 0) == 0
    finally:
        package.unlink(missing_ok=True)


@pytest.mark.parametrize("include_chat", [False, True])
@pytest.mark.parametrize("include_profile", [False, True])
def test_export_profile_and_planner_data_follow_options(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    include_chat: bool,
    include_profile: bool,
) -> None:
    from app.repositories.confirmed_plan_repo import get_confirmed_plan_by_session
    from app.workflows.digest.common.contracts import DigestConfirmedPlanContract

    _seed_course_graph(session)
    course = session.get(Course, COURSE_ID)
    course.profile_json = json.dumps({"mastery": "private-profile"})
    planner = session.get(ChatSession, "session-1")
    confirmed = dict(planner.meta_json["confirmed_plan"])
    confirmed["plan_json"] = {
        "course_name": "Linear Algebra",
        "chapters": [{"chapter_index": 1, "title": "Matrices"}],
        "diagnose": [{"question": "基础如何？", "answer": "private-answer"}],
        "diagnose_status": "answered",
        "diagnose_note": "private-note",
        "docgen_history_brief": "private-transcript",
        "planner_context": {"docgen_history_brief": "private-transcript"},
    }
    planner.meta_json = {"confirmed_plan": confirmed}
    session.add(course)
    session.add(planner)
    session.commit()
    original_meta = json.loads(json.dumps(planner.meta_json))
    original_profile = course.profile_json

    package = export_module.export_course(
        session,
        course_id=COURSE_ID,
        options=ExportOptions(
            include_chat_history=include_chat,
            include_profile=include_profile,
            include_exam_history=False,
        ),
    )
    try:
        with zipfile.ZipFile(package) as archive:
            exported_course = json.loads(archive.read("db/course.json"))["records"][0]
            exported_planner = json.loads(archive.read("db/chat_session.json"))["records"][0]
        exported_plan = exported_planner["meta_json"]["confirmed_plan"]["plan_json"]
        assert exported_course["profile_json"] == (original_profile if include_profile else "{}")
        assert ("private-transcript" in json.dumps(exported_planner)) is include_chat
        keep_diagnosis = include_chat or include_profile
        assert ("private-answer" in json.dumps(exported_plan)) is keep_diagnosis
        assert ("private-note" in json.dumps(exported_plan)) is keep_diagnosis
        assert course.profile_json == original_profile
        assert planner.meta_json == original_meta

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        monkeypatch.setattr(import_module, "_create_unique_course_id", lambda _session: IMPORTED_COURSE_ID)
        with Session(engine, expire_on_commit=False) as target:
            import_module.import_course(
                target, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="user-2",
            )
            imported_session = target.exec(
                select(ChatSession).where(ChatSession.course_id == IMPORTED_COURSE_ID)
            ).one()
            imported_plan = get_confirmed_plan_by_session(
                target, course_id=IMPORTED_COURSE_ID, planner_session_id=imported_session.id, user_id="user-2",
            )
            assert imported_plan is not None
            contract = DigestConfirmedPlanContract.model_validate(imported_plan.plan_json)
            assert contract.chapters[0].title == "Matrices"
            assert bool(contract.diagnose) is keep_diagnosis
        engine.dispose()
    finally:
        package.unlink(missing_ok=True)


def test_course_package_sanitizes_metadata_and_restores_source_images_and_evidence(
    session: Session,
    export_import_store: _FakeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_course_graph(session)
    file_scope = export_import_store.user_file_scope(user_id="user-1")
    asset_prefix = file_scope.asset_prefix(file_id="file-source", filename="资料.pdf")
    raw_file = RawFile(
        id="file-source", user_id="user-1", filename="资料.pdf", filetype="pdf",
        file_path="source.pdf", asset_dir=asset_prefix.rstrip("/"), status="completed",
        markdown_content="![图片](../assets/image.png)",
        parse_metadata_json=json.dumps({"mineru": {"api_token": "secret-token", "model_version": "vlm"}}),
        parse_metadata="unstructured-secret-token",
    )
    session.add(raw_file)
    session.add(CourseFileLink(course_id=COURSE_ID, user_id="user-1", file_id=raw_file.id))
    chunk = RetrievalChunk(
        id=77, course_id=COURSE_ID, file_id=raw_file.id, title="资料", level=1,
        header_path="[]", chunk_index=0, content="资料正文",
    )
    session.add(chunk)
    session.flush()
    evidence = json.dumps([{"file_id": raw_file.id, "chunk_id": chunk.id, "quote_text": "资料正文"}])
    node = session.exec(select(KnowledgeUnit).where(KnowledgeUnit.course_id == COURSE_ID)).first()
    edge = session.exec(select(KnowledgeEdge).where(KnowledgeEdge.course_id == COURSE_ID)).one()
    node.evidence_refs_json = evidence
    edge.evidence_refs_json = evidence
    planner = session.get(ChatSession, "session-1")
    planner.meta_json = {
        **planner.meta_json,
        "user_prompt": "未确认的私人输入",
        "latest_summary": "私人草稿摘要",
        "confirmed_plan_history": [{"user_prompt": "旧方案隐私"}],
    }
    session.add(node)
    session.add(edge)
    session.add(planner)
    session.commit()
    export_import_store.writes[f"{asset_prefix}image.png"] = _VALID_PNG_BYTES
    export_import_store.writes[f"{asset_prefix}unsafe.svg"] = b"<svg><script/></svg>"

    package = export_module.export_course(
        session, course_id=COURSE_ID,
        options=ExportOptions(include_chat_history=False, include_exam_history=False, include_profile=False),
    )
    try:
        with zipfile.ZipFile(package) as archive:
            exported_raw = json.loads(archive.read("db/raw_file.json"))["records"][0]
            exported_planner = json.loads(archive.read("db/chat_session.json"))["records"][0]
            assert "secret-token" not in json.dumps(exported_raw)
            assert json.loads(exported_raw["parse_metadata_json"])["mineru"]["model_version"] == "vlm"
            assert "私人" not in json.dumps(exported_planner, ensure_ascii=False)
            assert "db/chat_message.json" not in archive.namelist()
            assert any(name.endswith("/image.png") for name in archive.namelist())
        assert "secret-token" in raw_file.parse_metadata_json

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        monkeypatch.setattr(import_module, "_create_unique_course_id", lambda _session: IMPORTED_COURSE_ID)
        with Session(engine, expire_on_commit=False) as target:
            result = import_module.import_course(
                target, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="user-2",
            )
            imported_file = target.exec(select(RawFile).where(RawFile.user_id == "user-2")).one()
            imported_chunk = target.exec(select(RetrievalChunk).where(RetrievalChunk.course_id == IMPORTED_COURSE_ID)).one()
            imported_node = target.exec(
                select(KnowledgeUnit).where(KnowledgeUnit.course_id == IMPORTED_COURSE_ID, KnowledgeUnit.canonical_name == "Matrices")
            ).one()
            imported_edge = target.exec(select(KnowledgeEdge).where(KnowledgeEdge.course_id == IMPORTED_COURSE_ID)).one()
            for item in (imported_node, imported_edge):
                ref = json.loads(item.evidence_refs_json)[0]
                assert ref["file_id"] == imported_file.id
                assert ref["chunk_id"] == imported_chunk.id
                assert ref["chunk_id"] != chunk.id
            assert export_import_store.writes[f"{imported_file.asset_dir}/image.png"] == _VALID_PNG_BYTES
            assert f"{imported_file.asset_dir}/unsafe.svg" not in export_import_store.writes
            assert any("资料图片或附件" in warning for warning in result.warnings)
        engine.dispose()
    finally:
        package.unlink(missing_ok=True)


def test_legacy_subject_package_restores_content_assets_links_and_retrieval(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
) -> None:
    legacy_id = "subj_legacy123"
    package = tmp_path / "legacy.atmx"
    tables = {
        "subject": [{"id": 1, "slug": legacy_id, "name": "旧课程"}],
        "raw_file": [{
            "id": 42, "uid": "old-file", "subject": legacy_id, "filename": "资料.pdf",
            "filetype": "pdf", "file_path": "old.pdf", "status": "completed", "markdown_content": "# 资料\n\n资料正文",
        }],
        "knowledge_document": [{
            "id": 10, "subject": legacy_id, "chapter_index": 1, "title": "章节",
            "markdown_content": "# 章节\n\n课程正文", "is_current": True, "status": "published",
        }],
        "knowledge_unit": [{
            "id": 11, "subject": legacy_id, "knowledge_unit_type": "concept",
            "canonical_name": "知识点", "normalized_name": "知识点",
        }],
        "question_template": [{
            "id": 20, "subject": legacy_id, "question_type": "single_choice", "difficulty": "easy",
            "stem": "题目", "stem_hash": "old-stem", "answer": "A", "explanation": "解释",
            "knowledge_unit_refs_json": json.dumps([{"knowledge_unit_id": 11, "coverage_weight": 0.7}]),
        }],
        "exam_paper": [{"id": 30, "subject": legacy_id, "exam_mode": "practice"}],
        "exam_paper_item": [{
            "id": 40, "exam_paper_id": 30, "question_template_id": 20, "item_order": 1,
            "stem_snapshot": "题目", "answer_snapshot": "A", "explanation_snapshot": "解释",
            "difficulty": "easy", "question_type": "single_choice", "knowledge_unit_id": 11,
        }],
    }
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("manifest.json", json.dumps({
            "format_version": "1.0", "subject": {"slug": legacy_id, "name": "旧课程"},
        }, ensure_ascii=False))
        for name, records in tables.items():
            archive.writestr(f"db/{name}.json", json.dumps({"records": records}, ensure_ascii=False))
        archive.writestr("files/raw_files/42.pdf", b"%PDF-synthetic")
        archive.writestr("files/raw_markdowns/42.md", "# 资料\n\n资料正文")
        archive.writestr("files/assets/42/image.png", _VALID_PNG_BYTES)
        archive.writestr("files/assets/docgen/interactive.html", "<script>untrusted()</script>")

    result = import_module.import_course(
        session, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="legacy-user",
    )
    imported_file = session.exec(select(RawFile).where(RawFile.filename == "资料.pdf")).one()
    assert session.exec(select(CourseFileLink).where(CourseFileLink.course_id == result.course_id)).one().file_id == imported_file.id
    assert export_import_store.writes[imported_file.file_path] == b"%PDF-synthetic"
    assert export_import_store.writes[f"{imported_file.asset_dir}/image.png"] == _VALID_PNG_BYTES
    assert result.imported_counts["raw_file"] == 2
    assert result.imported_counts["retrieval_chunk"] > 0
    links = session.exec(select(QuestionKnowledgeUnitLink)).all()
    assert len(links) == 2
    assert {link.coverage_weight for link in links} == {0.7, 1.0}
    assert any("图示或附件" in warning for warning in result.warnings)
    assert not any(key.endswith("interactive.html") for key in export_import_store.writes)


def test_import_does_not_overwrite_reused_library_file_assets(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
) -> None:
    file_scope = export_import_store.user_file_scope(user_id="target-user")
    existing_prefix = file_scope.asset_prefix(file_id="existing-file", filename="资料.pdf")
    session.add(RawFile(
        id="existing-file", user_id="target-user", origin_course_id="course_existing123",
        filename="资料.pdf", filetype="pdf", file_path="existing.pdf", status="completed",
        content_hash="same-hash", file_size_bytes=123, asset_dir=existing_prefix.rstrip("/"),
    ))
    session.commit()
    export_import_store.writes[f"{existing_prefix}present.png"] = _VALID_PNG_BYTES
    package = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "导入课程"}],
        "raw_file": [{
            "id": "old-file", "filename": "资料.pdf", "filetype": "pdf", "file_path": "old.pdf",
            "status": "completed", "content_hash": "same-hash", "file_size_bytes": 123,
        }],
        "course_file": [{"id": 1, "file_id": "old-file"}],
    })
    segment = export_module.build_file_storage_segment(file_id="old-file", filename="资料.pdf")
    with zipfile.ZipFile(package, "a") as archive:
        archive.writestr(f"files/assets/{segment}/present.png", b"\x89PNG\r\n\x1a\nnew-content")
        archive.writestr(f"files/assets/{segment}/missing.png", _VALID_PNG_BYTES)

    result = import_module.import_course(
        session, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="target-user",
    )
    assert session.exec(select(CourseFileLink).where(CourseFileLink.course_id == result.course_id)).one().file_id == "existing-file"
    assert export_import_store.writes[f"{existing_prefix}present.png"] == _VALID_PNG_BYTES
    assert f"{existing_prefix}missing.png" not in export_import_store.writes
    assert any("复用的资料缺少 1 个图片" in warning for warning in result.warnings)


def test_import_marks_unfinished_source_without_original_as_failed(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
) -> None:
    del export_import_store
    package = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "课程"}],
        "raw_file": [{
            "id": "unfinished", "filename": "资料.pdf", "filetype": "pdf", "file_path": "old.pdf",
            "status": "processing", "ingest_status": "fast_parsing", "image_count": 1,
            "parse_metadata_json": json.dumps({"paddle_ocr": {"api_token": "do-not-import"}}),
        }],
        "course_file": [{"id": 1, "file_id": "unfinished"}],
    })
    result = import_module.import_course(
        session, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="user-2",
    )
    raw_file = session.exec(select(RawFile).where(RawFile.user_id == "user-2")).one()
    assert raw_file.status == "failed"
    assert raw_file.ingest_status == "failed"
    assert "重新上传" in raw_file.error_message
    assert "do-not-import" not in raw_file.parse_metadata_json
    assert any("尚未解析完成" in warning for warning in result.warnings)
    assert any("解析图片未包含" in warning for warning in result.warnings)


def test_import_succeeds_when_extraction_directory_cleanup_fails(
    session: Session, export_import_store: _FakeStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del export_import_store
    package = _write_import_fixture(tmp_path, {"course": [{"id": COURSE_ID, "name": "课程"}]})
    extraction_dir = tmp_path / "extracted"
    extraction_dir.mkdir()

    class FailingTemporaryDirectory:
        def __init__(self, **_kwargs: Any) -> None:
            self.name = str(extraction_dir)

        def cleanup(self) -> None:
            raise PermissionError("synthetic cleanup failure")

    monkeypatch.setattr(import_module.tempfile, "TemporaryDirectory", FailingTemporaryDirectory)
    result = import_module.import_course(
        session, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="user-2",
    )
    assert session.get(Course, result.course_id) is not None


def test_import_discards_evidence_when_source_was_not_exported(
    session: Session, export_import_store: _FakeStore, tmp_path: Path,
) -> None:
    del export_import_store
    package = _write_import_fixture(tmp_path, {
        "course": [{"id": COURSE_ID, "name": "课程"}],
        "knowledge_unit": [{
            "id": 11, "knowledge_unit_type": "concept", "canonical_name": "知识点", "normalized_name": "知识点",
            "evidence_refs_json": json.dumps([{"file_id": "missing", "chunk_id": 12}]),
        }],
    })
    result = import_module.import_course(
        session, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="user-2",
    )
    node = session.exec(select(KnowledgeUnit).where(KnowledgeUnit.course_id == result.course_id)).one()
    assert json.loads(node.evidence_refs_json) == []
    assert any("证据引用缺少资料或切片" in warning for warning in result.warnings)


def test_export_rejects_source_image_that_cannot_be_imported(
    session: Session, export_import_store: _FakeStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_course_graph(session)
    prefix = export_import_store.user_file_scope(user_id="user-1").asset_prefix(
        file_id="file-image", filename="资料.pdf",
    )
    session.add(RawFile(
        id="file-image", user_id="user-1", filename="资料.pdf", filetype="pdf", file_path="raw.pdf",
        asset_dir=prefix.rstrip("/"), status="completed",
    ))
    session.add(CourseFileLink(course_id=COURSE_ID, user_id="user-1", file_id="file-image"))
    session.commit()
    export_import_store.writes[f"{prefix}image.png"] = _VALID_PNG_BYTES
    monkeypatch.setattr(export_module, "MAX_IMPORTED_ASSET_BYTES", 8)
    with pytest.raises(AITeachMeError) as exc:
        export_module.export_course(session, course_id=COURSE_ID)
    assert exc.value.status_code == 413
    assert exc.value.error_code == "EXPORT_PACKAGE_TOO_LARGE"


def test_source_images_roundtrip_through_s3_storage_interface(
    session: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.shared.infra.storage.content_store import ContentStore
    from app.shared.infra.storage.s3_store import S3ArtifactStore

    class MemoryS3Client:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}

        def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
            return {"Contents": [
                {"Key": key, "Size": len(value)}
                for key, value in self.objects.items() if key.startswith(kwargs["Prefix"])
            ], "IsTruncated": False}

        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            return {"Body": io.BytesIO(self.objects[kwargs["Key"]])}

        def put_object(self, **kwargs: Any) -> None:
            self.objects[kwargs["Key"]] = kwargs["Body"]

    client = MemoryS3Client()
    s3 = object.__new__(S3ArtifactStore)
    s3._bucket = "test-bucket"
    s3._call_with_refresh = lambda handler: handler(client)

    async def run_sync(handler: Any, *args: Any, **kwargs: Any) -> Any:
        return handler(*args, **kwargs)

    s3._run_sync = run_sync
    store = ContentStore(s3)
    monkeypatch.setattr(export_module, "get_content_store", lambda: store)
    monkeypatch.setattr(import_module, "get_content_store", lambda: store)
    monkeypatch.setattr(export_module, "is_cloud_mode", lambda: True)
    monkeypatch.setattr(import_module, "ensure_published_knowledge_manifest", lambda *args, **kwargs: None)
    session.add(Course(id=COURSE_ID, user_id="source-user", name="课程"))
    prefix = store.user_file_scope(user_id="source-user").asset_prefix(file_id="file-source", filename="资料.pdf")
    session.add(RawFile(
        id="file-source", user_id="source-user", filename="资料.pdf", filetype="pdf", file_path="raw.pdf",
        asset_dir=prefix.rstrip("/"), status="completed", markdown_content="![图片](../assets/image.png)",
    ))
    session.add(CourseFileLink(course_id=COURSE_ID, user_id="source-user", file_id="file-source"))
    session.commit()
    client.objects[f"{prefix}image.png"] = _VALID_PNG_BYTES

    package = export_module.export_course(session, course_id=COURSE_ID, options=ExportOptions(include_knowledge_docs=False))
    try:
        result = import_module.import_course(
            session, file_path=package, options=ImportOptions(rebuild_embeddings=False), user_id="target-user",
        )
        imported_file = session.exec(select(RawFile).where(RawFile.user_id == "target-user")).one()
        assert result.imported_counts["raw_file"] == 1
        assert imported_file.storage_backend == "s3"
        assert client.objects[f"{imported_file.asset_dir}/image.png"] == _VALID_PNG_BYTES
    finally:
        package.unlink(missing_ok=True)
