"""Frozen AC1 contract for issue #1237 upload migration errors.

Benign skips retain the legacy failed semantics without entering the new
errors channel. Real per-file failures get one redacted category per file.
The readiness endpoint exposes only the error count and stays healthy.
"""

from __future__ import annotations

import ast
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

BACKEND = Path(__file__).resolve().parents[1]
LIFESPAN_PATH = BACKEND / "app" / "lifespan.py"


@pytest.fixture
def migration_case(tmp_path, monkeypatch):
    from app.services import upload_path

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    vault_root = tmp_path / "vaults"

    def get_upload_dir(_provider, vault_id):
        destination = vault_root / str(vault_id)
        destination.mkdir(parents=True, exist_ok=True)
        return destination

    monkeypatch.setattr(
        upload_path, "settings", SimpleNamespace(uploads_dir=uploads)
    )
    monkeypatch.setattr(
        upload_path.UploadPathProvider, "get_upload_dir", get_upload_dir
    )
    return upload_path, uploads, vault_root


def _legacy_file(uploads: Path, name: str = "private-upload.txt") -> Path:
    path = uploads / name
    path.write_bytes(b"original upload bytes")
    return path


def test_orphaned_upload_is_a_skip_not_a_migration_error(
    migration_case, monkeypatch
):
    upload_path, uploads, _vault_root = migration_case
    source = _legacy_file(uploads)

    monkeypatch.setattr(
        upload_path,
        "_lookup_vault_id_for_path",
        Mock(side_effect=ValueError("private row lookup detail")),
    )

    result = upload_path.migrate_uploads()

    assert result.failed == [source.name]
    assert result.errors == []


def test_existing_destination_is_a_skip_not_a_migration_error(
    migration_case, monkeypatch
):
    upload_path, uploads, vault_root = migration_case
    source = _legacy_file(uploads)
    destination = vault_root / "7" / source.name
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"existing destination bytes")
    monkeypatch.setattr(
        upload_path, "_lookup_vault_id_for_path", lambda _path: 7
    )

    result = upload_path.migrate_uploads()

    assert result.failed == [source.name]
    assert result.errors == []
    assert source.read_bytes() == b"original upload bytes"
    assert destination.read_bytes() == b"existing destination bytes"


def test_already_migrated_backup_is_not_an_error_on_rerun(
    migration_case, monkeypatch
):
    upload_path, uploads, vault_root = migration_case
    source = _legacy_file(uploads)
    lookup = Mock(
        side_effect=[7, ValueError("private backup lookup detail")]
    )
    monkeypatch.setattr(upload_path, "_lookup_vault_id_for_path", lookup)
    monkeypatch.setattr(
        upload_path, "_set_file_row_path", lambda _old, _new: 1
    )

    first = upload_path.migrate_uploads()
    second = upload_path.migrate_uploads()
    backup = source.with_suffix(source.suffix + ".migrated")
    destination = vault_root / "7" / source.name

    assert first.migrated == 1
    assert first.errors == []
    assert backup.exists()
    assert destination.read_bytes() == b"original upload bytes"
    assert second.failed == [backup.name]
    assert second.errors == []


def test_copy_failure_is_reported_with_a_redacted_category(
    migration_case, monkeypatch
):
    upload_path, uploads, _vault_root = migration_case
    source = _legacy_file(uploads)
    monkeypatch.setattr(
        upload_path, "_lookup_vault_id_for_path", lambda _path: 7
    )
    monkeypatch.setattr(
        upload_path,
        "shutil",
        SimpleNamespace(copy2=Mock(side_effect=OSError("private copy detail"))),
    )

    result = upload_path.migrate_uploads()

    assert result.migrated == 0
    assert result.failed == [source.name]
    assert result.errors == ["copy"]
    assert source.name not in repr(result.errors)
    assert str(source) not in repr(result.errors)
    assert "private copy detail" not in repr(result.errors)


def test_size_mismatch_is_reported_with_a_redacted_category(
    migration_case, monkeypatch
):
    upload_path, uploads, _vault_root = migration_case
    source = _legacy_file(uploads)
    real_copy2 = shutil.copy2

    def copy_truncated(source_path, destination_path):
        result = real_copy2(source_path, destination_path)
        destination = Path(destination_path)
        destination.write_bytes(destination.read_bytes()[:-1])
        return result

    monkeypatch.setattr(
        upload_path, "_lookup_vault_id_for_path", lambda _path: 7
    )
    monkeypatch.setattr(upload_path.shutil, "copy2", copy_truncated)

    result = upload_path.migrate_uploads()

    assert result.migrated == 0
    assert result.failed == [source.name]
    assert result.errors == ["size_mismatch"]
    assert source.name not in repr(result.errors)
    assert str(source) not in repr(result.errors)


def test_row_update_failure_is_reported_with_a_redacted_category(
    migration_case, monkeypatch
):
    upload_path, uploads, vault_root = migration_case
    source = _legacy_file(uploads)
    monkeypatch.setattr(
        upload_path, "_lookup_vault_id_for_path", lambda _path: 7
    )
    monkeypatch.setattr(
        upload_path,
        "_set_file_row_path",
        Mock(side_effect=RuntimeError("private database detail")),
    )

    result = upload_path.migrate_uploads()

    destination = vault_root / "7" / source.name
    assert result.migrated == 0
    assert result.failed == [source.name]
    assert result.errors == ["row_update"]
    assert source.read_bytes() == b"original upload bytes"
    assert not destination.exists()
    assert source.name not in repr(result.errors)
    assert str(source) not in repr(result.errors)
    assert "private database detail" not in repr(result.errors)


def test_healthz_reports_only_error_count_without_degrading_readiness(
    migration_case
):
    _upload_path, uploads, _vault_root = migration_case
    source = _legacy_file(uploads)
    upload_path_result = SimpleNamespace(
        errors=["copy"],
        total=1,
        migrated=0,
        failed=[source.name],
        can_rollback=False,
    )

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routes.health import router

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.state.db_pool = SimpleNamespace(recent_capacity_wait=lambda: False)
    app.state.migrations_ok = True
    app.state.upload_migration_ok = True
    app.state.upload_migration_error_count = len(upload_path_result.errors)
    app.state.vector_store = SimpleNamespace(table=object(), _ready=True)
    app.state.embedding_service = object()

    with TestClient(app) as client:
        response = client.get("/api/healthz")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["details"]["upload_migration_error_count"] == 1
    assert source.name not in response.text
    assert str(source) not in response.text


def test_lifespan_records_error_count_without_marking_migration_failed():
    tree = ast.parse(LIFESPAN_PATH.read_text(encoding="utf-8"))

    def assigns_attribute(scope, name: str) -> bool:
        return any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and target.attr == name
                for assigned_target in node.targets
                for target in ast.walk(assigned_target)
            )
            for node in ast.walk(scope)
        )

    migration_tries = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Try)
        and any(
            isinstance(child, ast.Name) and child.id == "migrate_uploads"
            for child in ast.walk(node)
        )
    ]
    assert migration_tries, "AC1-LIFESPAN migration try block is missing"
    assert any(
        assigns_attribute(scope, "upload_migration_error_count")
        and any(
            isinstance(child, ast.Attribute) and child.attr == "errors"
            for child in ast.walk(scope)
        )
        and any(
            isinstance(child, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and target.attr == "upload_migration_ok"
                for assigned_target in child.targets
                for target in ast.walk(assigned_target)
            )
            and isinstance(child.value, ast.Constant)
            and child.value.value is True
            for statement in scope.body
            for child in ast.walk(statement)
        )
        for scope in migration_tries
    ), (
        "AC1-LIFESPAN must record the error count from MigrationResult.errors "
        "and keep upload_migration_ok true after the migration returns"
    )
