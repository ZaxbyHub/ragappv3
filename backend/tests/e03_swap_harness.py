"""Shared fixtures for the issue #1260 index-swap marker checks.

This module holds the FROZEN CONTRACT of the marker surface and every shared
fixture of ``backend/tests/test_e03_swap_in_progress.py``. It lives outside
the test module because of the 500-line test-file cap.

## Frozen contract — the in-progress index-swap marker

The marker is durable state inside the APPLICATION SQLite database (the file
that holds the ``index_generation:`` journal rows and the ``settings_kv``
identity rows), because the backup producer's SQLite snapshot is the only
atomic capture point a cross-process signal can ride on. All four helpers
live in ``backend/app/models/migration_journal.py``, take a
``sqlite3.Connection`` to that database, and are DURABLE ON RETURN: after the
call returns, a SEPARATE connection to the same file observes the change
(the helpers commit their own writes; an implementation that leaves the write
uncommitted does not satisfy the contract).

1. ``begin_index_swap(conn, *, store: str, table_name: str, detail: str | None = None) -> int``
   Durably records that a table replacement for ``(store, table_name)`` is in
   progress and returns the marker id (an ``int``) that identifies THIS
   marker — the id that can be passed to ``mark_index_swap_replacement_started``
   and ``end_index_swap``. The marker records the OWNING PROCESS id
   (``os.getpid()``).

2. ``mark_index_swap_replacement_started(conn, *, swap_id: int) -> None``
   Durably records that the table replacement for marker ``swap_id`` has
   BEGUN (the old table is about to be / has been dropped). Idempotent.

3. ``end_index_swap(conn, *, swap_id: int, outcome: str = "succeeded") -> None``
   Terminally ends marker ``swap_id``. Idempotent (ending twice is not an
   error).

4. ``read_index_swap(conn, *, store: str, table_name: str) -> dict | None``
   Returns the state of the MOST RECENT marker for ``(store, table_name)``:
   ``None`` when there is no marker at all, or when the most recent marker has
   been terminally ended; otherwise a dict with at least:
   ``"swap_id"`` (int), ``"store"`` (str), ``"table_name"`` (str),
   ``"stage"`` (``"swap_started"`` | ``"replacement_started"``) and
   ``"owner_pid"`` (int). ``stage`` is ``"swap_started"`` until
   ``mark_index_swap_replacement_started`` has been called for that marker and
   ``"replacement_started"`` afterwards. The "most recent marker" rule is what
   makes a superseded marker invisible: a stale marker left behind by a dead
   process stops being "in progress" once a later marker for the same
   ``(store, table)`` has been ended.

Consumer rules the checks exercise (PRODUCTION behaviour, not helper API):

- The two table-replacement paths (``VectorStore._swap_chunks_table`` and
  ``VectorStore.commit_dimension_rebuild``) BEGIN a marker BEFORE
  ``drop_table("chunks")``, record ``replacement_started`` BEFORE that drop,
  and END the marker only after the last durable write of the swap (the
  embedding-identity write in ``commit_dimension_rebuild``) — also when the
  swap raises.
- The backup producer (``scripts/backup_set.py::create_backup_set``) refuses
  to publish while a swap is in progress, checking BOTH the LIVE database AND
  its OWN SQLite snapshot, and restarts the attempt.
- A marker whose owner process died is STALE. A stale marker at stage
  ``"swap_started"`` (the replacement never began) is RECOVERED by the next
  backup run (the marker is ended and the run publishes); a stale marker at
  stage ``"replacement_started"`` (the store is half-swapped) fails the backup
  CLOSED until a swap attempt clears it.

## REAL-STORE FIXTURES

Every LanceDB interaction below goes through a REAL lancedb connection
against an ISOLATED store directory (the test's ``tmp_path``):

- the swap paths are driven against a real ``chunks`` table that carries the
  canonical schema (``_chunks_table_schema``), typed non-empty ``float32``
  vectors and a durable embedding-identity sidecar in the application SQLite
  file. A count-only double cannot show whether the replacement really
  landed on disk, whether the identity sidecar really moved, or whether a
  failure happened BEFORE or AFTER the drop;
- the drop/create calls are observed through a thin pass-through spy
  (:class:`ObservedAsyncDB`) that delegates every call to the real
  connection — nothing about the swap's behaviour is stubbed out, and the
  fault the error leg injects is raised by the real ``create_table`` call.
"""

import gc
import io
import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "backend"))

import lancedb  # noqa: E402
import pyarrow as pa  # noqa: E402
from backend.app.config import settings as backend_settings  # noqa: E402

import app  # noqa: E402
from app.config import settings as app_settings  # noqa: E402
from app.models import migration_journal  # noqa: E402
from app.services import vector_store as vs_mod  # noqa: E402
from scripts import backup_set as backup_set_module  # noqa: E402

# The checks must exercise the TREE UNDER TEST, never an installed copy of
# the package (the venv carries no 'app' package, but a developer machine
# might).
assert Path(app.__file__).resolve().parent.parent == (
    _REPO_ROOT / "backend"
).resolve(), (
    f"the imported 'app' package is not the tree under test: {app.__file__}"
)
assert Path(backup_set_module.__file__).resolve().parent == (
    _REPO_ROOT / "scripts"
).resolve(), (
    "the imported 'scripts.backup_set' is not the tree under test: "
    f"{backup_set_module.__file__}"
)

TEST_KEY = b"0123456789abcdef0123456789abcdef"
STORE = "vector_store"
TABLE = "chunks"
OLD_DIM = 4
NEW_DIM = 8
OLD_MODEL = "ac4-old-model"
NEW_MODEL = "ac4-new-model"
NEW_PREFIX_HASH = "0123456789abcdef"


def key_provider():
    """The (key, key version) pair the producer encrypts the snapshot with."""
    return (TEST_KEY, "v1")


# ---------------------------------------------------------------------------
# The marker surface (named failures when it is absent)
# ---------------------------------------------------------------------------


def surface(name, criterion):
    """The marker helper, or a NAMED failure naming the missing surface."""
    fn = getattr(migration_journal, name, None)
    assert fn is not None, (
        f"{criterion}: migration_journal must provide {name} — the durable "
        "in-progress index-swap marker surface issue #1260 requires"
    )
    return fn


def require_surface(criterion, *names):
    """Fail FIRST, with a named assertion, when the marker surface is absent."""
    for name in names:
        surface(name, criterion)


def exception_text(exc):
    """The refusal text plus its cause chain (the producer nests messages)."""
    parts = []
    current = exc
    seen = 0
    while current is not None and seen < 6:
        parts.append(str(current))
        current = current.__cause__ or current.__context__
        seen += 1
    return " | ".join(parts)


def read_marker(db_path):
    """The marker state for (vector_store, chunks) read through the reader."""
    reader = surface("read_index_swap", "AC4/AC5/AC6")
    conn = sqlite3.connect(str(db_path))
    try:
        return reader(conn, store=STORE, table_name=TABLE)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The application SQLite database (journal + identity sidecar + files)
# ---------------------------------------------------------------------------


def seed_app_db(db_path, *, with_files=False):
    """The application database: the journal and the settings_kv sidecar."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(migration_journal.MIGRATION_JOURNAL_DDL)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS settings_kv ("
            "key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP)"
        )
        if with_files:
            conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
            for i in (1, 2, 3):
                conn.execute("INSERT INTO files VALUES (?, ?)", (i, f"file-{i}"))
            conn.execute(
                "INSERT INTO migration_journal (migration_name, phase, outcome, detail)"
                " VALUES ('index_generation:vector_store:chunks', 'succeeded', 'ok', 'gen1')"
            )
        conn.commit()
    finally:
        conn.close()


def identity_rows(db_path):
    """The durable embedding-identity sidecar (settings_kv) as a dict."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT key, value FROM settings_kv").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {str(key): value for key, value in rows}


def latest_generation_id(db_path):
    """The newest ``index_generation:`` journal row id of the live database."""
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT id FROM migration_journal"
            " WHERE migration_name LIKE 'index_generation:%'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else int(row[0])


def manifest_generation_id(manifest):
    """The generation the published manifest binds its lancedb item to."""
    items = [i for i in manifest.get("items", []) if i.get("kind") == "lancedb"]
    if not items:
        return None
    generation = items[0].get("generation")
    if not generation:
        return None
    return int(generation.get("id"))


def patch_settings(monkeypatch, store_dir, *, embedding_model=OLD_MODEL, embedding_dim=OLD_DIM):
    """Point BOTH application settings singletons at the isolated store.

    ``app.config.settings`` (read by ``app.services.vector_store``) and
    ``backend.app.config.settings`` (read by ``scripts.backup_set``) are
    TWO DISTINCT Settings objects — the producer imports the ``backend.``
    package path — so the store's ``sqlite_path``/``lancedb_path`` are only
    rebound when BOTH are patched. Otherwise the producer would snapshot the
    developer's database while the vector store writes the test's.
    """
    for target in (app_settings, backend_settings):
        monkeypatch.setattr(target, "data_dir", Path(store_dir))
        monkeypatch.setattr(target, "embedding_model", embedding_model)
        monkeypatch.setattr(target, "embedding_dim", embedding_dim)
        monkeypatch.setattr(target, "vector_metric", "cosine")
        monkeypatch.setattr(target, "optimize_mode", "manual")


# ---------------------------------------------------------------------------
# The LanceDB side
# ---------------------------------------------------------------------------


def chunk_record(chunk_id, *, dim=OLD_DIM, text="chunk text", file_id="1"):
    """A canonical chunk record (the shape the store writes)."""
    return {
        "id": chunk_id,
        "text": text,
        "file_id": file_id,
        "vault_id": "0",
        "chunk_index": 0,
        "chunk_scale": "default",
        "sparse_embedding": None,
        "metadata": "{}",
        "parent_doc_id": "1",
        "parent_window_start": 0,
        "parent_window_end": 0,
        "chunk_position": 0,
        "embedding": [((i + 1) * 0.25) for i in range(dim)],
    }


def staged_frame(dim, ids, texts, file_ids):
    """A frame with the canonical schema and typed non-empty vectors.

    Built through the production schema helper so the staged payload has the
    SAME typed columns the live table carries (a fixed-size ``float32``
    embedding list), not a column-less stand-in.
    """
    schema = vs_mod._chunks_table_schema(dim)
    count = len(ids)
    table = pa.Table.from_pydict(
        {
            "id": list(ids),
            "text": list(texts),
            "file_id": list(file_ids),
            "vault_id": ["0"] * count,
            "chunk_index": [0] * count,
            "chunk_scale": ["default"] * count,
            "sparse_embedding": [""] * count,
            "metadata": ["{}"] * count,
            "parent_doc_id": [None] * count,
            "parent_window_start": [None] * count,
            "parent_window_end": [None] * count,
            "chunk_position": [None] * count,
            "embedding": [
                [((index + 1) * 0.25) for index in range(dim)] for _ in ids
            ],
        },
        schema=schema,
    )
    return table.to_pandas()


def new_store(lance_dir):
    """A VectorStore bound to the isolated store directory."""
    return vs_mod.VectorStore(db_path=Path(lance_dir))


async def seed_real_store(lance_dir, *, dim=OLD_DIM, records=()):
    """Create a REAL ``chunks`` table (canonical schema, typed vectors)."""
    store = vs_mod.VectorStore(db_path=Path(lance_dir))
    await store.connect()
    try:
        await store.init_table(dim)
        if records:
            await store.add_chunks(list(records))
    finally:
        close_connection(store)


def close_connection(store):
    """Close the store's async connection (its loop may already be gone)."""
    connection = getattr(store, "db", None)
    if connection is None:
        return
    closer = getattr(connection, "close", None)
    if closer is not None:
        closer()


def _list_table_names(db):
    """The table names of a SYNC lancedb connection (paginated API)."""
    names = []
    token = None
    seen = set()
    while True:
        response = db.list_tables(page_token=token)
        names.extend(response.tables)
        token = response.page_token
        if not token:
            return names
        if token in seen:
            raise RuntimeError("lancedb list_tables returned a repeated token")
        seen.add(token)


def store_snapshot(lance_dir):
    """Read the REAL store through a FRESH connection.

    Returns the table names plus, per table, the row ids, the row count and
    the typed embedding payload (its width and how many vectors are non-empty).
    """
    db = lancedb.connect(str(lance_dir))
    try:
        names = sorted(_list_table_names(db))
        snapshot = {"tables": names}
        for name in names:
            table = db.open_table(name)
            arrow = table.to_arrow()
            schema = arrow.schema
            field = schema.field("embedding") if "embedding" in schema.names else None
            vectors = (
                arrow.column("embedding").to_pylist() if field is not None else []
            )
            snapshot[name] = {
                "rows": arrow.num_rows,
                "ids": (
                    arrow.column("id").to_pylist() if "id" in schema.names else []
                ),
                "vector_dim": (
                    field.type.list_size
                    if field is not None and pa.types.is_fixed_size_list(field.type)
                    else None
                ),
                "vector_count": len([vector for vector in vectors if vector]),
            }
            del table
        return snapshot
    finally:
        del db
        gc.collect()


def new_leg(tmp_path, name, *, with_files=True, seed_plain_table=True, monkeypatch=None):
    """An isolated per-leg store directory (application db + lancedb dir).

    When ``monkeypatch`` is given, the PRODUCER's settings singleton
    (``scripts.backup_set``) is rebound to the leg's directory too, so the
    producer snapshots this leg's database and not the developer's.
    """
    store = Path(tmp_path) / name
    store.mkdir()
    seed_app_db(store / "app.db", with_files=with_files)
    if seed_plain_table:
        seed_lancedb(store / "lancedb")
    if monkeypatch is not None:
        monkeypatch.setattr(backup_set_module.settings, "data_dir", store)
    return store


def open_live_table(lance_dir):
    """A live (SYNC) handle on the store's ``chunks`` table."""
    db = lancedb.connect(str(lance_dir))
    return db, db.open_table("chunks")


def seed_lancedb(lance_dir):
    """A real LanceDB chunks table (the vector side of the store)."""
    lance_dir.mkdir(parents=True, exist_ok=True)
    db = lancedb.connect(str(lance_dir))
    try:
        db.create_table(
            "chunks",
            data=[
                {"chunk_id": str(i), "file_id": str(i), "text": f"seeded-{i}"}
                for i in (1, 2, 3)
            ],
        )
    finally:
        del db
        gc.collect()


def live_file_ids(lance_dir):
    """The file ids the LIVE table carries."""
    db = lancedb.connect(str(lance_dir))
    try:
        table = db.open_table("chunks")
        return [str(v) for v in table.to_arrow().column("file_id").to_pylist()]
    finally:
        del table
        del db
        gc.collect()


def tagged_file_ids(set_dir, tag):
    """The file ids the PUBLISHED set's tagged table carries."""
    db = lancedb.connect(str(Path(set_dir) / backup_set_module.LANCEDB_DIRNAME))
    try:
        table = db.open_table("chunks")
        table.checkout(tag)
        return [str(v) for v in table.to_arrow().column("file_id").to_pylist()]
    finally:
        del table
        del db
        gc.collect()


def tagged_ids(set_dir, tag):
    """The chunk ids the PUBLISHED set's tagged table carries."""
    db = lancedb.connect(str(Path(set_dir) / backup_set_module.LANCEDB_DIRNAME))
    try:
        table = db.open_table("chunks")
        table.checkout(tag)
        return [str(v) for v in table.to_arrow().column("id").to_pylist()]
    finally:
        del table
        del db
        gc.collect()


def live_tags(lance_dir):
    """The tags the live store carries."""
    db = lancedb.connect(str(lance_dir))
    try:
        table = db.open_table("chunks")
        return list(table.tags.list())
    finally:
        del table
        del db
        gc.collect()


# ---------------------------------------------------------------------------
# The per-leg scenarios (real stores, real swaps)
# ---------------------------------------------------------------------------


def old_records():
    """The live table's three rows (one row per claiming file)."""
    return [
        chunk_record("old-1", file_id="1"),
        chunk_record("old-2", file_id="2"),
        chunk_record("old-3", file_id="3"),
    ]


def replacement_frame():
    """The staged payload of the staging swap (same dimension, new rows)."""
    return staged_frame(
        OLD_DIM,
        ["new-1", "new-2", "new-3"],
        ["replacement one", "replacement two", "replacement three"],
        ["1", "2", "3"],
    )


def rebuilt_frame():
    """The staged payload of the dimension rebuild (new dimension, new rows)."""
    return staged_frame(
        NEW_DIM,
        ["new-1", "new-2", "new-3"],
        ["rebuilt one", "rebuilt two", "rebuilt three"],
        ["1", "2", "3"],
    )


def short_frame():
    """A staged payload with FEWER rows than the live table holds."""
    return staged_frame(
        OLD_DIM,
        ["short-1", "short-2"],
        ["short one", "short two"],
        ["1", "2"],
    )


def recovered_frame():
    """The staged payload the recovery swap installs after an interrupted swap."""
    return staged_frame(
        OLD_DIM,
        ["recovered-1", "recovered-2", "recovered-3"],
        ["recovered one", "recovered two", "recovered three"],
        ["1", "2", "3"],
    )


async def run_staging_swap(lance_dir, observer):
    """Drive ``_swap_chunks_table`` against a REAL store."""
    store = new_store(lance_dir)
    await store.connect()
    try:
        await store.init_table(OLD_DIM)
        await store.add_chunks(old_records())
        store.db = ObservedAsyncDB(store.db, observer)
        await store._swap_chunks_table(
            replacement_frame(), migration_name="ac4-staging-swap"
        )
    finally:
        close_connection(store)


async def run_dimension_commit(lance_dir, observer):
    """Drive ``commit_dimension_rebuild`` against a REAL store."""
    store = new_store(lance_dir)
    await store.connect()
    try:
        await store.init_table(OLD_DIM)
        await store.add_chunks(old_records())
        handle = await store.begin_dimension_rebuild(
            NEW_DIM,
            staged_metadata={
                "model_id": NEW_MODEL,
                "prefix_hash": NEW_PREFIX_HASH,
            },
        )
        await store.add_chunks(
            [
                chunk_record("new-1", dim=NEW_DIM, file_id="1"),
                chunk_record("new-2", dim=NEW_DIM, file_id="2"),
                chunk_record("new-3", dim=NEW_DIM, file_id="3"),
            ],
            target=handle,
        )
        store.db = ObservedAsyncDB(store.db, observer)
        original_metadata = store.record_embedding_metadata

        async def observed_metadata(*args, **kwargs):
            observer.observe("record_embedding_metadata")
            return await original_metadata(*args, **kwargs)

        store.record_embedding_metadata = observed_metadata
        await store.commit_dimension_rebuild(handle)
    finally:
        close_connection(store)


async def run_failing_swap(lance_dir, observer):
    """Drive ``_swap_chunks_table`` into the injected post-drop create fault."""
    store = new_store(lance_dir)
    await store.connect()
    try:
        await store.init_table(OLD_DIM)
        await store.add_chunks(old_records())
        store.db = ObservedAsyncDB(store.db, observer, fail_create="chunks")
        await store._swap_chunks_table(
            short_frame(), migration_name="ac4-failing-swap"
        )
    finally:
        close_connection(store)


async def run_recovery_swap(lance_dir):
    """The successor swap that recovers an interrupted swap (same real store)."""
    store = new_store(lance_dir)
    await store.connect()
    try:
        await store.init_table(OLD_DIM)
        await store._swap_chunks_table(
            recovered_frame(), migration_name="ac6-recovery-swap"
        )
    finally:
        close_connection(store)


# ---------------------------------------------------------------------------
# The observation spy over a REAL async LanceDB connection
# ---------------------------------------------------------------------------


class ObservedAsyncDB:
    """A pass-through spy over a REAL async LanceDB connection.

    Every call is delegated to the real connection — the swap's behaviour is
    never stubbed out. Only ``drop_table`` and ``create_table`` are
    intercepted, so the check can observe the marker state (read through a
    SEPARATE SQLite connection) at the exact instant the swap touches the
    store. ``fail_create`` injects the fault INTO the real ``create_table``
    call, which is the post-drop failure the error leg must exercise.
    """

    def __init__(self, real, observer, *, fail_create=None):
        self._real = real
        self._observer = observer
        self._fail_create = fail_create

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def drop_table(self, name):
        self._observer.observe(f"drop_table:{name}")
        return await self._real.drop_table(name)

    async def create_table(self, name, data=None, schema=None, **kwargs):
        self._observer.observe(f"create_table:{name}")
        if self._fail_create == name:
            raise RuntimeError("the replacement table could not be created")
        return await self._real.create_table(name, data=data, schema=schema, **kwargs)


class Observer:
    """Records the marker state and the identity sidecar at each store call."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.events = []

    def observe(self, event):
        self.events.append(
            (event, read_marker(self.db_path), identity_rows(self.db_path))
        )

    def event_names(self):
        """The observed store calls, in order."""
        return [name for name, _marker, _identity in self.events]

    def state_at(self, event):
        """The marker state observed at ``event``."""
        for name, marker, _identity in self.events:
            if name == event:
                return marker
        raise AssertionError(
            f"AC4: the swap never reached {event!r} (events: {self.event_names()})"
        )

    def identity_at(self, event):
        """The durable identity sidecar observed at ``event``."""
        for name, _marker, identity in self.events:
            if name == event:
                return identity
        raise AssertionError(
            f"AC4: the swap never reached {event!r} (events: {self.event_names()})"
        )

    def current(self):
        """The marker state right now."""
        return read_marker(self.db_path)


# ---------------------------------------------------------------------------
# The producer seams
# ---------------------------------------------------------------------------


class SwapTagProxy:
    """``table.tags`` proxy that lets the owner act around the tag cut."""

    def __init__(self, owner):
        self._owner = owner

    def create(self, tag, version):
        self._owner.on_tag_cut(tag)
        return self._owner.table.tags.create(tag, version)

    def delete(self, tag):
        self._owner.on_tag_delete(tag)
        return self._owner.table.tags.delete(tag)

    def __getattr__(self, name):
        return getattr(self._owner.table.tags, name)


class SwapTableProxy:
    """Table proxy whose ``tags.create`` can begin a swap marker."""

    create_tag = None  # force the producer onto the ``table.tags`` branch

    def __init__(self, table, owner):
        self.table = table
        self.tags = SwapTagProxy(owner)

    @property
    def version(self):
        return self.table.version

    def __getattr__(self, name):
        return getattr(self.table, name)


class MarkerOwner:
    """Begins an in-progress swap marker when the producer cuts the tag."""

    def __init__(self, db_path, table):
        self.db_path = Path(db_path)
        self.table = table
        self.cut_calls = 0
        self.swap_id = None

    def _begin(self):
        begin = surface("begin_index_swap", "AC5")
        conn = sqlite3.connect(str(self.db_path))
        try:
            self.swap_id = begin(
                conn, store=STORE, table_name=TABLE, detail="ac5 tag cut"
            )
        finally:
            conn.close()

    def on_tag_cut(self, tag):
        self.cut_calls += 1
        self._begin()

    def on_tag_delete(self, tag):
        return None


class MarkerFirstAttemptOnly(MarkerOwner):
    """Begins the marker on the FIRST tag cut only.

    The marker is ended when the producer rolls that failed attempt's tag
    back — the producer's own retry seam (``_rollback_tags`` deletes the tag
    it created), so the SECOND attempt runs with no marker in progress.
    """

    def on_tag_cut(self, tag):
        self.cut_calls += 1
        if self.cut_calls > 1:
            return
        self._begin()

    def on_tag_delete(self, tag):
        if self.swap_id is None:
            return
        end = surface("end_index_swap", "AC5")
        conn = sqlite3.connect(str(self.db_path))
        try:
            end(conn, swap_id=self.swap_id)
        finally:
            conn.close()


class MarkerEndedAtCut(MarkerOwner):
    """Ends a marker that was ALREADY set when the producer was called.

    The producer's own SQLite snapshot was therefore taken mid-swap: the
    snapshot carries an in-progress marker while the LIVE database does not
    any more, so only a check of the producer's own snapshot can catch it.
    """

    def __init__(self, db_path, table, swap_id):
        super().__init__(db_path, table)
        self.swap_id = swap_id

    def on_tag_cut(self, tag):
        self.cut_calls += 1
        end = surface("end_index_swap", "AC5")
        conn = sqlite3.connect(str(self.db_path))
        try:
            end(conn, swap_id=self.swap_id)
        finally:
            conn.close()


def producer_run(store, out_dir):
    """Run the producer against the leg's store; return its refusal (or None).

    The live table handle is opened HERE and released when this call returns,
    so every producer run reads the store as it is at that moment.
    """
    lance_dir = store / "lancedb"
    live_db, live_table = open_live_table(lance_dir)
    refusal = None
    try:
        backup_set_module.create_backup_set(
            out_dir,
            lancedb_dir=lance_dir,
            lancedb_tables={"chunks": live_table},
            key_provider=key_provider,
        )
    except backup_set_module.BackupError as exc:
        refusal = exc
    del live_table
    del live_db
    gc.collect()
    return refusal


def producer_leg_at_tag_cut(store, out_dir):
    """Leg (i): the marker is begun AT TAG TIME and never ended."""
    db_path = store / "app.db"
    lance_dir = store / "lancedb"
    live_db, live_table = open_live_table(lance_dir)
    owner = MarkerOwner(db_path, live_table)
    raised = capture_refusal(
        lambda: backup_set_module.create_backup_set(
            out_dir,
            lancedb_dir=lance_dir,
            lancedb_tables={"chunks": SwapTableProxy(live_table, owner)},
            key_provider=key_provider,
        )
    )
    del live_table
    del live_db
    gc.collect()
    return raised


def producer_leg_marker_before(store, out_dir):
    """Leg (ii): the marker is set BEFORE the producer is called."""
    db_path = store / "app.db"
    lance_dir = store / "lancedb"
    begin = surface("begin_index_swap", "AC5")
    conn = sqlite3.connect(str(db_path))
    try:
        begin(conn, store=STORE, table_name=TABLE, detail="ac5 pre-existing")
    finally:
        conn.close()
    live_db, live_table = open_live_table(lance_dir)
    raised = capture_refusal(
        lambda: backup_set_module.create_backup_set(
            out_dir,
            lancedb_dir=lance_dir,
            lancedb_tables={"chunks": live_table},
            key_provider=key_provider,
        )
    )
    del live_table
    del live_db
    gc.collect()
    return raised


def producer_leg_snapshot_mid_swap(store, out_dir):
    """Leg (ii-b): the producer's OWN SQLite snapshot was taken mid-swap."""
    db_path = store / "app.db"
    lance_dir = store / "lancedb"
    begin = surface("begin_index_swap", "AC5")
    conn = sqlite3.connect(str(db_path))
    try:
        swap_id = begin(
            conn, store=STORE, table_name=TABLE, detail="ac5 mid-swap snapshot"
        )
    finally:
        conn.close()
    live_db, live_table = open_live_table(lance_dir)
    owner = MarkerEndedAtCut(db_path, live_table, swap_id)
    raised = None
    attempts = []
    try:
        attempts = run_producer(
            out_dir, lance_dir, SwapTableProxy(live_table, owner)
        )
    except backup_set_module.BackupError as exc:
        raised = exc
    del live_table
    del live_db
    gc.collect()
    return raised, attempts


def producer_leg_restart(store, out_dir):
    """Leg (iii): the marker is observed on the first attempt only."""
    db_path = store / "app.db"
    lance_dir = store / "lancedb"
    live_db, live_table = open_live_table(lance_dir)
    owner = MarkerFirstAttemptOnly(db_path, live_table)
    attempts = run_producer(out_dir, lance_dir, SwapTableProxy(live_table, owner))
    del live_table
    del live_db
    gc.collect()
    return attempts


def producer_leg_control(store, out_dir):
    """Leg (iv): no marker at all — the control run."""
    lance_dir = store / "lancedb"
    live_db, live_table = open_live_table(lance_dir)
    attempts = run_producer(out_dir, lance_dir, live_table)
    del live_table
    del live_db
    gc.collect()
    return attempts


def run_producer(out_dir, lance_dir, table):
    """Run the producer; return the per-attempt "tagged lancedb table" logs."""
    messages = []
    handler = logging.StreamHandler(io.StringIO())
    handler.emit = lambda record: messages.append(record.getMessage())
    backup_set_module.logger.addHandler(handler)
    backup_set_module.logger.setLevel(logging.INFO)
    try:
        backup_set_module.create_backup_set(
            out_dir,
            lancedb_dir=lance_dir,
            lancedb_tables={"chunks": table},
            key_provider=key_provider,
        )
    finally:
        backup_set_module.logger.removeHandler(handler)
    return [m for m in messages if "tagged lancedb table" in m]


def assert_refused(criterion, out_dir, lance_dir, exc):
    """The producer refused, named the swap, published nothing, left no tags."""
    text = exception_text(exc)
    assert "swap" in text.lower(), (
        f"{criterion}: the producer's refusal does not name the swap: {text!r}"
    )
    assert not (out_dir / backup_set_module.MANIFEST_NAME).exists(), (
        f"{criterion}: the producer PUBLISHED a backup set while an index "
        "swap was in progress — the set would pair the pre-swap SQLite "
        "image with post-swap vectors"
    )
    live_tags_now = live_tags(lance_dir)
    assert live_tags_now == [], (
        f"{criterion}: the producer left live backup tags behind after the "
        f"refusal: {live_tags_now}"
    )


def capture_refusal(producer):
    """Run the producer; return the BackupError it raised, or None."""
    try:
        producer()
    except backup_set_module.BackupError as exc:
        return exc
    return None


# ---------------------------------------------------------------------------
# A dead marker owner (a child process that dies mid-swap)
# ---------------------------------------------------------------------------

_DEAD_OWNER_CODE = """
import os
import sqlite3
import sys

sys.path.insert(0, sys.argv[2])
sys.path.insert(0, sys.argv[3])

from app.models import migration_journal

conn = sqlite3.connect(sys.argv[1])
swap_id = migration_journal.begin_index_swap(
    conn, store="vector_store", table_name="chunks", detail="dead owner")
if sys.argv[4] == "replacement":
    migration_journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
conn.close()
os._exit(0)
"""


def spawn_dead_owner(db_path, stage):
    """A child process that begins a marker and dies without ending it."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _DEAD_OWNER_CODE,
            str(db_path),
            str(_REPO_ROOT / "backend"),
            str(_REPO_ROOT),
            stage,
        ],
        cwd=str(_REPO_ROOT / "backend"),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"the child owner process failed (rc={proc.returncode}): {proc.stderr}"
    )


__all__ = [
    "NEW_DIM",
    "NEW_MODEL",
    "NEW_PREFIX_HASH",
    "OLD_DIM",
    "OLD_MODEL",
    "STORE",
    "TABLE",
    "MarkerEndedAtCut",
    "MarkerFirstAttemptOnly",
    "MarkerOwner",
    "ObservedAsyncDB",
    "Observer",
    "SwapTableProxy",
    "SwapTagProxy",
    "assert_refused",
    "capture_refusal",
    "chunk_record",
    "close_connection",
    "exception_text",
    "identity_rows",
    "key_provider",
    "latest_generation_id",
    "live_file_ids",
    "live_tags",
    "manifest_generation_id",
    "new_leg",
    "new_store",
    "open_live_table",
    "patch_settings",
    "producer_leg_at_tag_cut",
    "producer_leg_control",
    "producer_leg_marker_before",
    "producer_leg_restart",
    "producer_run",
    "producer_leg_snapshot_mid_swap",
    "read_marker",
    "require_surface",
    "rebuilt_frame",
    "recovered_frame",
    "replacement_frame",
    "run_dimension_commit",
    "run_failing_swap",
    "run_producer",
    "run_recovery_swap",
    "run_staging_swap",
    "seed_app_db",
    "seed_lancedb",
    "old_records",
    "short_frame",
    "seed_real_store",
    "spawn_dead_owner",
    "staged_frame",
    "store_snapshot",
    "surface",
    "tagged_file_ids",
    "tagged_ids",
]
