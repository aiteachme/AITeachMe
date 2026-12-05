from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api import chats as chats_api
from app.api import deps
from app.api import export_import as export_import_api
from app.api import user_files as user_files_api
from app.api.deps import CurrentUserContext
from app.models import ChatMessage, ChatSession, Course, IngestStatus, RawFile, TaskStatus
from app.repositories.chats_repo import create_chat_message
from app.schemas.export_import import CoursePackageItem, ImportResultData
from app.utils.course import GLOBAL_COURSE
from app.workflows.support.export_import import exports as export_workflow
from app.workflows.support.export_import import imports as import_workflow


@pytest.fixture
def chat_api_client() -> Generator[tuple[TestClient, Session], None, None]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(
        engine,
        tables=[ChatSession.__table__, ChatMessage.__table__],
    )
    session = Session(engine, expire_on_commit=False)
    app = FastAPI()
    app.include_router(chats_api.global_router)

    def override_get_db() -> Generator[Session, None, None]:
        yield session

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context
    with TestClient(app) as client:
        try:
            yield client, session
        finally:
            session.close()


def test_global_chat_session_api_preserves_session_when_clearing_messages(
    chat_api_client: tuple[TestClient, Session],
) -> None:
    client, session = chat_api_client
    create_response = client.post(
        "/api/v1/chats/sessions/create",
        json={"title": "API Session", "source": "quick_chat"},
    )

    assert create_response.status_code == 200
    created_payload = create_response.json()
    assert created_payload["data"]["session"]["title"] == "API Session"
    session_id = created_payload["data"]["session"]["id"]

    create_chat_message(
        session,
        course_id=GLOBAL_COURSE,
        session_id=session_id,
        role="user",
        content="delete me",
        user_id="api-user",
    )
    create_chat_message(
        session,
        course_id=GLOBAL_COURSE,
        session_id=session_id,
        role="assistant",
        content="delete me too",
        user_id="api-user",
    )

    list_before = client.post("/api/v1/chats/list", json={"session_id": session_id})
    clear_response = client.post("/api/v1/chats/clear", json={"session_id": session_id})
    sessions_after = client.post("/api/v1/chats/sessions/list", json={})
    list_after = client.post("/api/v1/chats/list", json={"session_id": session_id})

    assert list_before.status_code == 200
    assert [item["content"] for item in list_before.json()["data"]["items"]] == [
        "delete me too",
        "delete me",
    ]
    assert clear_response.status_code == 200
    assert clear_response.json()["data"] == {"cleared": True, "deleted_count": 2}
    assert sessions_after.status_code == 200
    assert sessions_after.json()["data"]["total"] == 1
    assert sessions_after.json()["data"]["items"][0]["message_count"] == 0
    assert list_after.status_code == 200
    assert list_after.json()["data"]["items"] == []


def test_demo_courses_api_sets_no_store_headers_and_catalog_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(export_import_api.router)

    monkeypatch.setattr(
        export_import_api,
        "list_available_courses",
        lambda: [
            CoursePackageItem(
                filename="course-one",
                course_name="Course One",
                file_size_bytes=10,
                stats={"chapters": 2},
            ),
            CoursePackageItem(
                filename="course-two",
                course_name="Course Two",
                file_size_bytes=20,
                stats={"chapters": 3},
            ),
        ],
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/demo-courses")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
    assert response.headers["Pragma"] == "no-cache"
    assert response.headers["Expires"] == "0"
    assert response.headers["X-Demo-Courses-Count"] == "2"
    assert response.headers["X-Demo-Courses-Catalog"].endswith("/catalog/v1/index.json")
    assert response.json()["data"] == [
        {
            "filename": "course-one",
            "course_name": "Course One",
            "file_size_bytes": 10,
            "exported_at": None,
            "stats": {"chapters": 2},
        },
        {
            "filename": "course-two",
            "course_name": "Course Two",
            "file_size_bytes": 20,
            "exported_at": None,
            "stats": {"chapters": 3},
        },
    ]


def test_import_course_upload_accepts_atmx_filename(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(export_import_api.router)

    def override_get_db() -> Generator[object, None, None]:
        yield object()

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    def fake_import_course(
        session: object,
        *,
        file_path: Any,
        options: Any,
        user_id: str,
    ) -> ImportResultData:
        del session
        assert str(file_path).endswith(".atmx")
        assert getattr(options, "new_course_name", None) == "导入测试"
        assert user_id == "api-user"
        return ImportResultData(
            course_id="course_import_api",
            course_name="导入测试",
            imported_counts={"course": 1},
            warnings=[],
        )

    monkeypatch.setattr(export_import_api, "import_course", fake_import_course)
    monkeypatch.setattr(
        export_import_api,
        "spawn_imported_embedding_rebuild_background",
        lambda *args, **kwargs: False,
    )
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/courses/import",
            files={"file": ("课程.atmx", io.BytesIO(b"fake"), "application/octet-stream")},
            data={"new_course_name": "导入测试"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["course_id"] == "course_import_api"


@pytest.mark.parametrize("source", ["upload", "demo"])
def test_import_reports_success_when_background_index_scheduling_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
) -> None:
    """A committed course must not be reported as a failed import."""

    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("manifest.json", json.dumps({
            "format_version": "1.0",
            "course": {"course_id": "course_source123456", "name": "测试课程"},
        }, ensure_ascii=False))
        archive.writestr("db/course.json", json.dumps({
            "records": [{"id": "course_source123456", "name": "测试课程"}],
        }, ensure_ascii=False))
    package_bytes = package.getvalue()

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    app = FastAPI()
    app.include_router(export_import_api.router)

    def override_get_db() -> Generator[Session, None, None]:
        with Session(engine, expire_on_commit=False) as session:
            yield session

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context
    monkeypatch.setattr(import_workflow, "get_content_store", lambda: SimpleNamespace())
    monkeypatch.setattr(export_workflow, "get_content_store", lambda: SimpleNamespace())
    monkeypatch.setattr(import_workflow, "ensure_published_knowledge_manifest", lambda *args, **kwargs: None)

    def fail_to_schedule(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("background task registry unavailable")

    monkeypatch.setattr(export_import_api, "spawn_imported_embedding_rebuild_background", fail_to_schedule)
    if source == "demo":
        demo_package = tmp_path / "demo.atmx"
        demo_package.write_bytes(package_bytes)
        monkeypatch.setattr(
            export_import_api, "download_course_package", lambda identifier: (demo_package, "demo.atmx"),
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        if source == "upload":
            response = client.post(
                "/api/v1/courses/import",
                files={"file": ("course.atmx", package_bytes, "application/octet-stream")},
            )
        else:
            response = client.post("/api/v1/demo-courses/demo/import", json={})

    with Session(engine) as session:
        courses = session.exec(select(Course)).all()
    assert response.status_code == 200
    assert len(courses) == 1
    assert response.json()["data"]["course_id"] == courses[0].id
    assert "检索索引" in response.json()["data"]["warnings"][0]


@pytest.mark.parametrize("source", ["upload", "demo"])
def test_import_reports_success_when_temporary_file_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str,
) -> None:
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("manifest.json", json.dumps({
            "format_version": "1.0", "course": {"course_id": "course_source123456", "name": "测试课程"},
        }, ensure_ascii=False))
        archive.writestr("db/course.json", json.dumps({"records": [{"id": "course_source123456", "name": "测试课程"}]}))
    package_bytes = package.getvalue()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    app = FastAPI()
    app.include_router(export_import_api.router)

    def override_get_db() -> Generator[Session, None, None]:
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = lambda: CurrentUserContext(
        user_id="api-user", email=None, is_local=True,
    )
    monkeypatch.setattr(import_workflow, "get_content_store", lambda: SimpleNamespace())
    monkeypatch.setattr(export_workflow, "get_content_store", lambda: SimpleNamespace())
    monkeypatch.setattr(import_workflow, "ensure_published_knowledge_manifest", lambda *args, **kwargs: None)
    monkeypatch.setattr(export_import_api, "spawn_imported_embedding_rebuild_background", lambda *args, **kwargs: False)

    captured: dict[str, Path] = {}
    original_copy = export_import_api._copy_upload_to_temp_file
    original_unlink = Path.unlink

    async def capture_copy(file: Any, target_path: Path) -> None:
        captured["path"] = target_path
        await original_copy(file, target_path)

    def fail_import_file_cleanup(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == captured.get("path"):
            raise PermissionError("synthetic cleanup failure")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(export_import_api, "_copy_upload_to_temp_file", capture_copy)
    if source == "demo":
        captured["path"] = tmp_path / "demo.atmx"
        captured["path"].write_bytes(package_bytes)
        monkeypatch.setattr(export_import_api, "download_course_package", lambda identifier: (captured["path"], "demo.atmx"))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_import_file_cleanup)
            with TestClient(app, raise_server_exceptions=False) as client:
                if source == "upload":
                    response = client.post(
                        "/api/v1/courses/import", files={"file": ("course.atmx", package_bytes, "application/octet-stream")},
                    )
                else:
                    response = client.post("/api/v1/demo-courses/demo/import", json={})
        with Session(engine) as session:
            courses = session.exec(select(Course)).all()
        assert response.status_code == 200
        assert len(courses) == 1
        assert response.json()["data"]["course_id"] == courses[0].id
    finally:
        if "path" in captured:
            original_unlink(captured["path"], missing_ok=True)
        engine.dispose()


def test_import_warns_when_chunks_exist_but_index_was_not_scheduled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(export_import_api.router)
    app.dependency_overrides[deps.get_db] = lambda: object()
    app.dependency_overrides[deps.get_current_user_context] = lambda: CurrentUserContext(
        user_id="api-user", email=None, is_local=True,
    )
    monkeypatch.setattr(export_import_api, "import_course", lambda *args, **kwargs: ImportResultData(
        course_id="course_import_api", course_name="测试课程", imported_counts={"retrieval_chunk": 1},
    ))
    monkeypatch.setattr(export_import_api, "spawn_imported_embedding_rebuild_background", lambda *args, **kwargs: False)
    with TestClient(app) as client:
        response = client.post("/api/v1/courses/import", files={"file": ("course.atmx", b"package")})
    assert response.status_code == 200
    assert "检索索引未启动" in response.json()["data"]["warnings"][0]


def test_user_file_detail_returns_single_file_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(user_files_api.router)
    raw_file = RawFile(
        id="file_api_detail",
        user_id="api-user",
        filename="线性代数.pdf",
        filetype="pdf",
        file_path="users/api-user/files/file_api_detail/source.pdf",
        markdown_path="users/api-user/files/file_api_detail/markdown.md",
        asset_dir="users/api-user/files/file_api_detail/assets",
        status=TaskStatus.COMPLETED.value,
        ingest_status=IngestStatus.READY_FOR_DIGEST.value,
    )

    def override_get_db() -> Generator[object, None, None]:
        yield object()

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    async def resolve_markdown(_raw_file: RawFile) -> str:
        return "# 线性代数\n\n矩阵与向量"

    monkeypatch.setattr(user_files_api, "get_user_file_or_raise", lambda *_args, **_kwargs: raw_file)
    monkeypatch.setattr(user_files_api, "resolve_file_markdown_content", resolve_markdown)
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    with TestClient(app) as client:
        response = client.get("/api/v1/files/file_api_detail")

    assert response.status_code == 200
    assert response.json()["data"]["id"] == "file_api_detail"
    assert response.json()["data"]["markdown_content"].startswith("# 线性代数")
    assert response.json()["data"]["asset_base_url"] == "/api/v1/files/assets/file_api_detail/"


def test_user_file_asset_falls_back_to_flattened_parser_filename(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(user_files_api.router)
    raw_file = RawFile(
        id="file_api_asset",
        user_id="api-user",
        filename="paper.pdf",
        filetype="pdf",
        file_path="users/api-user/files/file_api_asset/source.pdf",
        asset_dir="users/api-user/files/file_api_asset/assets",
        status=TaskStatus.COMPLETED.value,
        ingest_status=IngestStatus.READY_FOR_DIGEST.value,
    )
    requested_keys: list[str] = []

    class FakeContentStore:
        async def read_bytes(self, storage_key: str) -> bytes:
            requested_keys.append(storage_key)
            if storage_key.endswith("/page 1.png") and "/images/" not in storage_key:
                return b"png-data"
            raise FileNotFoundError(storage_key)

    def override_get_db() -> Generator[object, None, None]:
        yield object()

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    monkeypatch.setattr(user_files_api, "get_raw_file_by_id_for_user", lambda *_args, **_kwargs: raw_file)
    monkeypatch.setattr(user_files_api, "get_content_store", lambda: FakeContentStore())
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    with TestClient(app) as client:
        response = client.get("/api/v1/files/assets/file_api_asset/images/page%201.png")

    assert response.status_code == 200
    assert response.content == b"png-data"
    assert response.headers["content-type"] == "image/png"
    assert requested_keys == [
        "users/api-user/files/file_api_asset/assets/images/page 1.png",
        "users/api-user/files/file_api_asset/assets/page 1.png",
    ]


def test_user_file_detail_can_return_metadata_without_loading_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(user_files_api.router)
    raw_file = RawFile(
        id="file_api_metadata",
        user_id="api-user",
        filename="large.pdf",
        filetype="pdf",
        file_path="users/api-user/files/file_api_metadata/source.pdf",
        markdown_path="users/api-user/files/file_api_metadata/markdown.md",
        status=TaskStatus.COMPLETED.value,
        ingest_status=IngestStatus.READY_FOR_DIGEST.value,
    )
    requested_include_values: list[bool] = []

    def override_get_db() -> Generator[object, None, None]:
        yield object()

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    def get_file(*_args, **kwargs):
        requested_include_values.append(bool(kwargs.get("include_markdown_content")))
        return raw_file

    async def unexpected_resolve(_raw_file: RawFile) -> str:
        pytest.fail("metadata-only detail must not load the full Markdown")

    monkeypatch.setattr(user_files_api, "get_user_file_or_raise", get_file)
    monkeypatch.setattr(user_files_api, "resolve_file_markdown_content", unexpected_resolve)
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    with TestClient(app) as client:
        response = client.get("/api/v1/files/file_api_metadata?include_markdown=false")

    assert response.status_code == 200
    assert response.json()["data"]["markdown_content"] == ""
    assert response.json()["data"]["markdown_ready"] is True
    assert requested_include_values == [False]


def test_user_file_markdown_is_returned_in_character_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(user_files_api.router)
    markdown = "第一段。\n\n" + ("正文" * 3_000)
    raw_file = RawFile(
        id="file_api_chunk",
        user_id="api-user",
        filename="large.pdf",
        filetype="pdf",
        file_path="users/api-user/files/file_api_chunk/source.pdf",
        markdown_path="users/api-user/files/file_api_chunk/markdown.md",
        status=TaskStatus.COMPLETED.value,
        ingest_status=IngestStatus.READY_FOR_DIGEST.value,
    )

    def override_get_db() -> Generator[object, None, None]:
        yield object()

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    monkeypatch.setattr(user_files_api, "get_user_file_or_raise", lambda *_args, **_kwargs: raw_file)
    monkeypatch.setattr(
        user_files_api,
        "get_raw_file_markdown_chunk_for_user",
        lambda *_args, **kwargs: (
            markdown[kwargs["offset"] : kwargs["offset"] + kwargs["limit"]],
            len(markdown),
        ),
    )
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    with TestClient(app) as client:
        first = client.get("/api/v1/files/file_api_chunk/markdown?offset=0&limit=4096")
        second = client.get("/api/v1/files/file_api_chunk/markdown?offset=4096&limit=4096")

    assert first.status_code == 200
    assert first.json()["data"]["content"] == markdown[:4096]
    assert first.json()["data"]["next_offset"] == 4096
    assert first.json()["data"]["done"] is False
    assert second.status_code == 200
    assert second.json()["data"]["content"] == markdown[4096:]
    assert second.json()["data"]["done"] is True


def test_storage_only_markdown_is_backfilled_after_first_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[RawFile.__table__])
    session = Session(engine, expire_on_commit=False)
    markdown = "# 存储正文\n\n" + ("分页内容" * 3_000)
    raw_file = RawFile(
        id="file_storage_only",
        user_id="api-user",
        filename="storage-only.pdf",
        filetype="pdf",
        file_path="users/api-user/files/file_storage_only/source.pdf",
        markdown_path="users/api-user/files/file_storage_only/markdown.md",
        status=TaskStatus.COMPLETED.value,
        ingest_status=IngestStatus.READY_FOR_DIGEST.value,
    )
    session.add(raw_file)
    session.commit()
    session.refresh(raw_file)
    original_updated_at = raw_file.updated_at
    storage_reads: list[str] = []

    async def resolve_markdown(raw_file: RawFile) -> str:
        storage_reads.append(str(raw_file.markdown_path))
        return markdown

    def override_get_db() -> Generator[Session, None, None]:
        yield session

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    monkeypatch.setattr(user_files_api, "resolve_file_markdown_content", resolve_markdown)
    app = FastAPI()
    app.include_router(user_files_api.router)
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    try:
        with TestClient(app) as client:
            first = client.get("/api/v1/files/file_storage_only/markdown?offset=0&limit=4096")
            second = client.get("/api/v1/files/file_storage_only/markdown?offset=4096&limit=4096")

        assert first.status_code == 200
        assert first.json()["data"]["content"] == markdown[:4096]
        assert second.status_code == 200
        assert second.json()["data"]["content"] == markdown[4096:8192]
        assert storage_reads == ["users/api-user/files/file_storage_only/markdown.md"]
        session.expire_all()
        persisted = session.get(RawFile, "file_storage_only")
        assert persisted.markdown_content == markdown
        assert persisted.updated_at == original_updated_at
    finally:
        session.close()


def test_storage_only_markdown_is_served_when_backfill_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(user_files_api.router)
    markdown = "# 已恢复正文\n\n正文内容"
    raw_file = RawFile(
        id="file_backfill_failure",
        user_id="api-user",
        filename="storage-only.pdf",
        filetype="pdf",
        file_path="users/api-user/files/file_backfill_failure/source.pdf",
        markdown_path="users/api-user/files/file_backfill_failure/markdown.md",
        status=TaskStatus.COMPLETED.value,
        ingest_status=IngestStatus.READY_FOR_DIGEST.value,
    )

    class FakeSession:
        rolled_back = False

        def add(self, _raw_file: RawFile) -> None:
            raise RuntimeError("database unavailable")

        def commit(self) -> None:
            raise AssertionError("commit must not run after add fails")

        def rollback(self) -> None:
            self.rolled_back = True

    session = FakeSession()

    def override_get_db() -> Generator[FakeSession, None, None]:
        yield session

    def override_current_user_context() -> CurrentUserContext:
        return CurrentUserContext(user_id="api-user", email=None, is_local=True)

    async def resolve_markdown(_raw_file: RawFile) -> str:
        return markdown

    monkeypatch.setattr(user_files_api, "get_user_file_or_raise", lambda *_args, **_kwargs: raw_file)
    monkeypatch.setattr(user_files_api, "get_raw_file_markdown_chunk_for_user", lambda *_args, **_kwargs: ("", 0))
    monkeypatch.setattr(user_files_api, "resolve_file_markdown_content", resolve_markdown)
    app.dependency_overrides[deps.get_db] = override_get_db
    app.dependency_overrides[deps.get_current_user_context] = override_current_user_context

    with TestClient(app) as client:
        response = client.get("/api/v1/files/file_backfill_failure/markdown?offset=0&limit=4096")

    assert response.status_code == 200
    assert response.json()["data"]["content"] == markdown
    assert session.rolled_back is True
