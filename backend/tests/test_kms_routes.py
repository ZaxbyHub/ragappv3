"""Additional tests for KMS route fixes from PR 124 review findings.

Covers:
- kms_enabled master switch (503 when disabled)
- Blank slug validation (422 for empty slug)
- CSRF protection (403 without CSRF token)
- .pptx MIME type in imap_allowed_mime_types
- KMSCompileProcessor lifecycle via require_kms_enabled dependency
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Stub optional heavy deps so importing app.main is cheap in CI.
try:
    import lancedb  # noqa: F401
except ImportError:
    import types
    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import pyarrow  # noqa: F401
except ImportError:
    import types
    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

from _db_pool import SimpleConnectionPool
from fastapi.testclient import TestClient
from kms_schema_assertions import assert_kms_schema

from app.api.deps import get_db
from app.config import settings
from app.main import app
from app.security import csrf_protect
from app.services.auth_service import compute_client_fingerprint, create_access_token


class KMSFixTestBase(unittest.TestCase):
    """Base class for KMS fix tests."""

    def setUp(self):
        self.client = TestClient(app)
        # Override default User-Agent so fingerprint validation matches token
        self.client.headers["user-agent"] = ""
        self._temp_dir = tempfile.mkdtemp()

        self._original_jwt_secret = settings.jwt_secret_key
        self._original_users_enabled = settings.users_enabled
        self._original_data_dir = settings.data_dir
        self._original_kms_enabled = settings.kms_enabled

        settings.data_dir = Path(self._temp_dir)
        settings.jwt_secret_key = os.urandom(32).hex()
        settings.users_enabled = True
        settings.kms_enabled = True  # Default to True for most tests

        self._db_path = str(Path(self._temp_dir) / "app.db")

        from app.models.database import _pool_cache, _pool_cache_lock

        with _pool_cache_lock:
            for _path, pool in list(_pool_cache.items()):
                pool.close_all()
            _pool_cache.clear()

        from app.models.database import init_db, run_migrations

        init_db(self._db_path)
        run_migrations(self._db_path)
        self._connection_pool = SimpleConnectionPool(self._db_path)

        def override_get_db():
            conn = self._connection_pool.get_connection()
            try:
                yield conn
            finally:
                self._connection_pool.release_connection(conn)

        app.dependency_overrides[get_db] = override_get_db
        # CSRF is exercised separately; bypass it for the JWT-based route tests.
        app.dependency_overrides[csrf_protect] = lambda: "test-csrf"

        conn = self._connection_pool.get_connection()
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            pw = "test-password-hash"
            conn.execute(
                "INSERT OR IGNORE INTO users (id, username, hashed_password, full_name, role, is_active) VALUES (1,'superadmin',?, 'Super','superadmin',1)",
                (pw,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO users (id, username, hashed_password, full_name, role, is_active) VALUES (3,'member1',?, 'Member One','member',1)",
                (pw,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO vaults (id, name, description) VALUES (2,'Write Vault','w')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO vault_members (vault_id, user_id, permission, granted_by) VALUES (2,3,'write',1)"
            )
            conn.commit()
        finally:
            self._connection_pool.release_connection(conn)

    def tearDown(self):
        from app.models.database import _pool_cache, _pool_cache_lock

        with _pool_cache_lock:
            for _path, pool in list(_pool_cache.items()):
                pool.close_all()
            _pool_cache.clear()

        settings.jwt_secret_key = self._original_jwt_secret
        settings.users_enabled = self._original_users_enabled
        settings.data_dir = self._original_data_dir
        settings.kms_enabled = self._original_kms_enabled
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(csrf_protect, None)
        if hasattr(self, "_connection_pool"):
            self._connection_pool.close_all()
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    def _headers(self, user_id, username, role):
        return {"Authorization": f"Bearer {create_access_token(user_id, username, role, client_fingerprint=compute_client_fingerprint(''))}"}

    def _write_headers(self):
        return self._headers(3, "member1", "member")


# ---------------------------------------------------------------------------
# Test: kms_enabled master switch
# ---------------------------------------------------------------------------


class TestKMSJobResponseContract(KMSFixTestBase):
    def test_job_responses_and_openapi_schemas(self):
        headers = self._write_headers()
        openapi = app.openapi()
        paths = openapi["paths"]
        queued_schema = paths["/api/kms/recompile"]["post"]["responses"]["202"]
        compile_schema = paths["/api/kms/documents/{file_id}/compile"]["post"][
            "responses"
        ]["202"]
        self.assertEqual(compile_schema["content"], queued_schema["content"])
        self.assertTrue(queued_schema["content"]["application/json"]["schema"])

        queued = self.client.post("/api/kms/recompile?vault_id=2", headers=headers)
        self.assertEqual(queued.status_code, 202, queued.text)
        job_id = queued.json()["job_id"]
        listing = self.client.get("/api/kms/jobs?vault_id=2", headers=headers)
        detail = self.client.get(f"/api/kms/jobs/{job_id}?vault_id=2", headers=headers)
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(listing.json()["jobs"], [detail.json()])
        self.assertEqual(detail.json()["id"], job_id)
        self.assertEqual(detail.json()["status"], queued.json()["status"])
        queued_json_schema = queued_schema["content"]["application/json"]["schema"]
        assert_kms_schema(queued.json(), queued_json_schema, openapi)
        schemas = {}
        for path, response in (
            ("/api/kms/jobs", listing),
            ("/api/kms/jobs/{job_id}", detail),
        ):
            schema = paths[path]["get"]["responses"]["200"]["content"][
                "application/json"
            ]["schema"]
            self.assertTrue(schema)
            schemas[path] = schema
            assert_kms_schema(response.json(), schema, openapi)

        broken = detail.json()
        del broken["created_at"]
        with self.assertRaisesRegex(AssertionError, "required field created_at missing"):
            assert_kms_schema(broken, schemas["/api/kms/jobs/{job_id}"], openapi)

        conn = self._connection_pool.get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO files (file_name, file_path, file_size, status, vault_id) "
                "VALUES ('contract.txt', '/contract.txt', 12, 'indexed', 2)"
            )
            file_id = cursor.lastrowid
            conn.commit()
        finally:
            self._connection_pool.release_connection(conn)
        compiled = self.client.post(
            f"/api/kms/documents/{file_id}/compile?vault_id=2", headers=headers
        )
        self.assertEqual(compiled.status_code, 202, compiled.text)
        assert_kms_schema(compiled.json(), queued_json_schema, openapi)


    def test_legacy_job_with_null_created_at_keeps_its_wire_value(self):
        conn = self._connection_pool.get_connection()
        try:
            cursor = conn.execute(
                "INSERT INTO kms_compile_jobs (vault_id, trigger_type, status, created_at) "
                "VALUES (2, 'manual', 'pending', NULL)"
            )
            job_id = cursor.lastrowid
            conn.commit()
        finally:
            self._connection_pool.release_connection(conn)

        headers = self._write_headers()
        with patch.object(settings, "wiki_kms_job_lease_enabled", False):
            detail = self.client.get(f"/api/kms/jobs/{job_id}?vault_id=2", headers=headers)
            listing = self.client.get("/api/kms/jobs?vault_id=2", headers=headers)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertIsNone(detail.json()["created_at"])
        self.assertIn(detail.json(), listing.json()["jobs"])


class TestKMSEnabledSwitch(KMSFixTestBase):
    """Tests for the kms_enabled master switch (PR 124 review finding)."""

    def test_kms_disabled_list_entries_returns_503(self):
        """GET /api/kms/entries returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.get(
            "/api/kms/entries?vault_id=2",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_create_entry_returns_503(self):
        """POST /api/kms/entries returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry"},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_get_entry_returns_503(self):
        """GET /api/kms/entries/{id} returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.get(
            "/api/kms/entries/1",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_update_entry_returns_503(self):
        """PUT /api/kms/entries/{id} returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.put(
            "/api/kms/entries/1",
            json={"title": "Updated Title"},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_delete_entry_returns_503(self):
        """DELETE /api/kms/entries/{id} returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.delete(
            "/api/kms/entries/1",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_search_returns_503(self):
        """GET /api/kms/search returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.get(
            "/api/kms/search?vault_id=2&q=test",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_compile_document_returns_503(self):
        """POST /api/kms/documents/{id}/compile returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.post(
            "/api/kms/documents/1/compile?vault_id=2",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_recompile_returns_503(self):
        """POST /api/kms/recompile returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.post(
            "/api/kms/recompile?vault_id=2",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_disabled_list_jobs_returns_503(self):
        """GET /api/kms/jobs returns 503 when kms_enabled=False."""
        settings.kms_enabled = False
        response = self.client.get(
            "/api/kms/jobs?vault_id=2",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.json()["detail"].lower())

    def test_kms_enabled_list_entries_succeeds(self):
        """GET /api/kms/entries returns 200 when kms_enabled=True."""
        settings.kms_enabled = True
        response = self.client.get(
            "/api/kms/entries?vault_id=2",
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 200)


# ---------------------------------------------------------------------------
# Test: Blank slug validation
# ---------------------------------------------------------------------------


class TestBlankSlugValidation(KMSFixTestBase):
    """Tests for blank/empty slug validation (PR 124 review finding).

    These tests use a CSRF override because they test slug validation,
    not CSRF protection. The CSRF dependency is overridden to bypass
    the CSRF manager check.
    """

    def setUp(self):
        super().setUp()
        # Override CSRF protection for slug validation tests
        # (these tests are about slug validation, not CSRF)
        app.dependency_overrides[csrf_protect] = lambda: "test-csrf-token"

    def tearDown(self):
        app.dependency_overrides.pop(csrf_protect, None)
        super().tearDown()

    def test_create_entry_with_blank_slug_returns_422(self):
        """POST /api/kms/entries with slug="" returns 422."""
        response = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry", "slug": ""},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 422)

    def test_update_entry_with_blank_slug_returns_422(self):
        """PUT /api/kms/entries/{id} with slug="" returns 422."""
        # First create a valid entry
        create_resp = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry", "slug": "valid-slug"},
            headers=self._write_headers(),
        )
        self.assertEqual(create_resp.status_code, 201)
        entry_id = create_resp.json()["id"]

        # Now try to update with blank slug
        response = self.client.put(
            f"/api/kms/entries/{entry_id}",
            json={"slug": ""},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 422)

    def test_create_entry_with_valid_slug_succeeds(self):
        """POST /api/kms/entries with a valid slug succeeds."""
        response = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry", "slug": "my-valid-slug"},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["slug"], "my-valid-slug")

    def test_create_entry_with_none_slug_succeeds(self):
        """POST /api/kms/entries with slug=None (null) succeeds - slug is optional."""
        response = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry", "slug": None},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 201)

    def test_update_entry_with_valid_slug_succeeds(self):
        """PUT /api/kms/entries/{id} with a valid slug succeeds."""
        # First create a valid entry
        create_resp = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry"},
            headers=self._write_headers(),
        )
        self.assertEqual(create_resp.status_code, 201)
        entry_id = create_resp.json()["id"]

        # Update with valid slug
        response = self.client.put(
            f"/api/kms/entries/{entry_id}",
            json={"slug": "updated-slug"},
            headers=self._write_headers(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["slug"], "updated-slug")


# ---------------------------------------------------------------------------
# Test: CSRF protection
# ---------------------------------------------------------------------------


class TestKMSCSRFProtection(KMSFixTestBase):
    """Tests for CSRF protection on KMS write endpoints (PR 124 review finding).

    These tests verify that write endpoints return 403 when no valid CSRF token
    is provided. The CSRF token must be in both the cookie and the X-CSRF-Token header.

    These tests set up a proper CSRF manager so that the CSRF check is actually reached,
    allowing us to test the 403 response for missing CSRF tokens.
    """

    def setUp(self):
        super().setUp()
        # The base class overrides csrf_protect to bypass CSRF for ordinary CRUD
        # tests. Remove that override here so the real csrf_protect dependency
        # runs and we can assert the 403 behaviour for missing/invalid tokens.
        app.dependency_overrides.pop(csrf_protect, None)
        # Set up a mock CSRF manager on app.state so csrf_protect doesn't fail with 503
        # We want to test 403 (CSRF token missing/mismatch), not 503 (CSRF service unavailable)
        class MockCSRFManager:
            def validate_token(self, token):
                # Always return True so we can test the token mismatch/cookie check
                return True

        app.state.csrf_manager = MockCSRFManager()

    def tearDown(self):
        super().tearDown()

    def test_create_entry_without_csrf_returns_403(self):
        """POST /api/kms/entries without CSRF token returns 403."""
        response = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry"},
            headers=self._write_headers(),
            # No X-CSRF-Token header and no CSRF cookie
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("csrf", response.json()["detail"].lower())

    def test_update_entry_without_csrf_returns_403(self):
        """PUT /api/kms/entries/{id} without CSRF token returns 403."""
        # First create a valid entry (need CSRF token for this)
        app.dependency_overrides[csrf_protect] = lambda: "test-csrf-token"
        create_resp = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry"},
            headers=self._write_headers(),
        )
        self.assertEqual(create_resp.status_code, 201)
        entry_id = create_resp.json()["id"]
        app.dependency_overrides.pop(csrf_protect, None)

        # Now try without CSRF - should get 403
        response = self.client.put(
            f"/api/kms/entries/{entry_id}",
            json={"title": "Updated Title"},
            headers=self._write_headers(),
            # No X-CSRF-Token header
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("csrf", response.json()["detail"].lower())

    def test_delete_entry_without_csrf_returns_403(self):
        """DELETE /api/kms/entries/{id} without CSRF token returns 403."""
        # First create a valid entry (need CSRF token for this)
        app.dependency_overrides[csrf_protect] = lambda: "test-csrf-token"
        create_resp = self.client.post(
            "/api/kms/entries",
            json={"vault_id": 2, "title": "Test Entry"},
            headers=self._write_headers(),
        )
        self.assertEqual(create_resp.status_code, 201)
        entry_id = create_resp.json()["id"]
        app.dependency_overrides.pop(csrf_protect, None)

        response = self.client.delete(
            f"/api/kms/entries/{entry_id}",
            headers=self._write_headers(),
            # No X-CSRF-Token header
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("csrf", response.json()["detail"].lower())

    def test_compile_document_without_csrf_returns_403(self):
        """POST /api/kms/documents/{id}/compile without CSRF token returns 403."""
        # Seed a file first (need CSRF for this too)
        app.dependency_overrides[csrf_protect] = lambda: "test-csrf-token"
        conn = self._connection_pool.get_connection()
        try:
            cur = conn.execute(
                "INSERT INTO files (vault_id, file_path, file_name, file_size, status, parsed_text) VALUES (?,?,?,?,?,?)",
                (2, "/uploads/seed.txt", "seed.txt", 24, "indexed", "alpha beta gamma"),
            )
            conn.commit()
            file_id = cur.lastrowid
        finally:
            self._connection_pool.release_connection(conn)

        # Make the compile request without CSRF
        app.dependency_overrides.pop(csrf_protect, None)
        response = self.client.post(
            f"/api/kms/documents/{file_id}/compile?vault_id=2",
            headers=self._write_headers(),
            # No X-CSRF-Token header
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("csrf", response.json()["detail"].lower())

    def test_recompile_without_csrf_returns_403(self):
        """POST /api/kms/recompile without CSRF token returns 403."""
        response = self.client.post(
            "/api/kms/recompile?vault_id=2",
            headers=self._write_headers(),
            # No X-CSRF-Token header
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("csrf", response.json()["detail"].lower())


# ---------------------------------------------------------------------------
# Test: .pptx MIME type in imap_allowed_mime_types
# ---------------------------------------------------------------------------


class TestPPTXMimeType(KMSFixTestBase):
    """Tests for .pptx MIME type in imap_allowed_mime_types (PR 124 review finding)."""

    def test_pptx_mime_type_in_imap_allowed_types(self):
        """application/vnd.openxmlformats-officedocument.presentationml.presentation is in imap_allowed_mime_types."""
        pptx_mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        self.assertIn(pptx_mime, settings.imap_allowed_mime_types)


if __name__ == "__main__":
    unittest.main()
