"""Synthetic #1474 regression checks for unified search and WikiReadTool.

The fixture uses one indexed source file for both a compiler-linked Wiki page
and its document-sourced KMS entry. A same-vault pending successor must leave
both visible; making that successor fully indexed hides old-only evidence, and
clearing the link restores it.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("JWT_SECRET_KEY", "test-superseded-discovery-key-32chars!")
os.environ.setdefault("ADMIN_SECRET_TOKEN", "test-admin-key")
os.environ.setdefault("REDIS_URL", "")

# The CI lock omits unstructured; keep imports deterministic like the
# neighboring WikiReadTool and unified-search acceptance files.
try:
    from unstructured.partition.auto import partition  # noqa: F401
except ImportError:
    _unstructured = types.ModuleType("unstructured")
    _unstructured.__path__ = []
    _partition = types.ModuleType("unstructured.partition")
    _partition.__path__ = []
    _auto = types.ModuleType("unstructured.partition.auto")
    _auto.partition = lambda *args, **kwargs: []
    _chunking = types.ModuleType("unstructured.chunking")
    _chunking.__path__ = []
    _title = types.ModuleType("unstructured.chunking.title")
    _title.chunk_by_title = lambda *args, **kwargs: []
    _documents = types.ModuleType("unstructured.documents")
    _documents.__path__ = []
    _elements = types.ModuleType("unstructured.documents.elements")
    _elements.Element = type("Element", (), {})
    _unstructured.partition = _partition
    _partition.auto = _auto
    _chunking.title = _title
    _documents.elements = _elements
    for _name, _module in (
        ("unstructured", _unstructured),
        ("unstructured.partition", _partition),
        ("unstructured.partition.auto", _auto),
        ("unstructured.chunking", _chunking),
        ("unstructured.chunking.title", _title),
        ("unstructured.documents", _documents),
        ("unstructured.documents.elements", _elements),
    ):
        sys.modules[_name] = _module

from app.api.routes.search import unified_search  # noqa: E402
from app.models.database import init_db, run_migrations  # noqa: E402
from app.services.agentic_tools import WikiReadTool  # noqa: E402
from app.services.kms_store import KMSStore  # noqa: E402
from app.services.wiki_store import WikiStore  # noqa: E402

_VAULT_ID = 1474
_TERM = "zephyrstone"
_PAGE_MARKER = "1474 source-backed wiki marker zephyrstone."


async def _allow_vault_read(user, resource_type, resource_id, action):
    return True


def _result_types(response):
    types_seen = set()
    for result in response.results:
        types_seen.add(result.type)
        types_seen.update(rep.type for rep in result.representations)
    return types_seen


class TestSupersededDiscoverySurfaces(unittest.IsolatedAsyncioTestCase):
    """AC: old-only Wiki/KMS discovery evidence tracks indexed replacement."""

    def setUp(self):
        self._temp_dir = tempfile.mkdtemp()
        self._db_path = str(Path(self._temp_dir) / "app.db")
        init_db(self._db_path)
        run_migrations(self._db_path)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")

        self._conn.execute(
            "INSERT INTO vaults (id, name, description) VALUES (?, ?, '')",
            (_VAULT_ID, "Superseded discovery vault"),
        )
        cursor = self._conn.execute(
            "INSERT INTO files (file_name, file_path, file_size, status, "
            "chunk_count, vault_id, parsed_text) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "zephyrstone-source.txt",
                "/uploads/zephyrstone-source.txt",
                100,
                "indexed",
                1,
                _VAULT_ID,
                _PAGE_MARKER,
            ),
        )
        self._old_file_id = int(cursor.lastrowid)

        page = WikiStore(self._conn).create_page(
            vault_id=_VAULT_ID,
            title="Zephyrstone Source Page",
            page_type="overview",
            slug="zephyrstone-source-page",
            markdown=_PAGE_MARKER,
            summary="A source-backed Zephyrstone page.",
            status="verified",
        )
        self._page_id = page.id
        WikiStore(self._conn).attach_file(
            self._page_id, self._old_file_id, _VAULT_ID
        )
        entry = KMSStore(self._conn).upsert_document_entry(
            vault_id=_VAULT_ID,
            file_id=self._old_file_id,
            title="Zephyrstone KMS Source",
            body="The Zephyrstone source entry remains searchable.",
            summary="Zephyrstone source summary.",
        )
        self._kms_entry_id = entry.id

    def tearDown(self):
        self._conn.close()
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    async def _search(self):
        return await unified_search(
            q=_TERM,
            vault_id=_VAULT_ID,
            types="wiki,kms",
            limit=20,
            db=self._conn,
            user={"id": 0, "role": "superadmin"},
            evaluate=_allow_vault_read,
        )

    async def _read_wiki_page(self):
        tool = WikiReadTool(
            self._conn,
            _allow_vault_read,
            {"id": 0, "role": "superadmin"},
        )
        return await tool.execute(page_id=self._page_id)

    async def test_indexed_successor_hides_old_only_evidence_until_link_cleared(self):
        response = await self._search()
        self.assertEqual(
            _result_types(response),
            {"wiki", "kms"},
            "initial results must include the source-backed Wiki page and KMS entry",
        )
        page_read = await self._read_wiki_page()
        self.assertTrue(
            page_read.success, "the authorized WikiReadTool read must succeed"
        )
        self.assertIn(_PAGE_MARKER, page_read.output)

        successor_cursor = self._conn.execute(
            "INSERT INTO files (file_name, file_path, file_size, status, "
            "chunk_count, vault_id, parsed_text, supersedes_file_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "zephyrstone-successor.txt",
                "/uploads/zephyrstone-successor.txt",
                100,
                "processing",
                0,
                _VAULT_ID,
                "Replacement source pending indexing.",
                self._old_file_id,
            ),
        )
        successor_id = int(successor_cursor.lastrowid)
        self._conn.commit()

        pending = await self._search()
        self.assertEqual(
            _result_types(pending),
            {"wiki", "kms"},
            "a pending successor must not hide old-source Wiki/KMS evidence",
        )

        self._conn.execute(
            "UPDATE files SET status = 'indexed' WHERE id = ?", (successor_id,)
        )
        self._conn.commit()

        replaced = await self._search()
        self.assertEqual(
            _result_types(replaced),
            set(),
            "a fully indexed same-vault successor must hide old-only Wiki/KMS evidence",
        )
        hidden_page_read = await self._read_wiki_page()
        self.assertFalse(
            hidden_page_read.success,
            "WikiReadTool must hide a page whose only source is superseded",
        )
        self.assertNotIn(_PAGE_MARKER, hidden_page_read.output)

        self._conn.execute(
            "UPDATE files SET supersedes_file_id = NULL WHERE id = ?",
            (successor_id,),
        )
        self._conn.commit()

        restored = await self._search()
        self.assertEqual(
            _result_types(restored),
            {"wiki", "kms"},
            "clearing the link must restore old-source Wiki/KMS evidence",
        )
        restored_page_read = await self._read_wiki_page()
        self.assertTrue(
            restored_page_read.success,
            "clearing the link must restore the authorized WikiReadTool page",
        )
        self.assertIn(_PAGE_MARKER, restored_page_read.output)
