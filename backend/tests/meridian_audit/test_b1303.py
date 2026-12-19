"""Issue #1416 acceptance checks (supersedes #1303).

"Keep valid knowledge rows visible when adjacent metadata is malformed."

A persisted JSON cell that is not well-formed (KMS ``tags_json``, Wiki
``aliases_json``) must not decide whether the *other* rows of the same vault
are visible.  AC1 keeps the valid list, count, search order and vault scope,
and the exact Wiki alias rows the alias lookup and the retrieval path report;
AC2 rules on the JSON consumers a census reaches in the admitted source
shapes, states the construction classes that never reach it, and exercises the
migration path and the fenced writers on their own; AC3 reopens the database and keeps
visibility, sort order and retrieval identities.  RED at base, GREEN after
the fix.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import tempfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

try:
    import b1303_census
except ImportError:  # pragma: no cover - pytest's prepend import mode
    import importlib.util

    _spec = importlib.util.spec_from_file_location(
        "b1303_census", Path(__file__).with_name("b1303_census.py")
    )
    b1303_census = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(b1303_census)

# The AND-form guard is not a generally accepted shape: SQLite's
# left-to-right short-circuit for AND is an evaluation-order detail.  Only
# the two legacy readers that already exist at base may keep it, and each of
# them is a NAMED EXCEPTION in ``b1303_census``: bound to the PLACE of the
# occurrence - the file, the identity of the outermost enclosing function
# (its qualified name, with an ordinal where one file defines that name
# twice, never the bare name), the column and the call - and to the
# statement it sits in, by the digest of the tokenized,
# masked statement, together with the number of times that statement must
# occur in that function.  The place carries no line, so a merge that
# shifts the reviewed statement above a new line keeps the exception, and
# two distinct outermost functions with one name never share a place, so a
# statement moved between them is reported again, except in two limits,
# both accepted by the maintainer: a
# statement moved into, out of or between nested functions of one outermost function
# keeps its place, and where one file already defines a qualified name
# more than once the ordinal that separates them is a position, so a
# reorder of those definitions together with a move of the statement into
# the one that takes its ordinal keeps the exception.  A
# second AND reader of the same column, in another statement or function,
# is a violation; an edit of the reviewed statement makes the exception
# stale; so does a copy of it in the same function, because the count no
# longer matches.
#
# The fenced writer sites are named exceptions for the same reason: the
# payload is validated before the write, and the stamped ids come from a
# predicate that selects valid object payloads only.  Their reachability is
# proved behaviourally by _assert_fenced_writers below.

# vault, slug, title, body, summary, tags_json, source_type, status, updated_at
VALID_KMS_ROWS = [
    (1, "alpha-one", "Alpha One", "alpha body one", "alpha summary", '["alpha","shared"]', "manual", "published", "2024-01-02 00:00:00"),
    (1, "alpha-two", "Alpha Two", "alpha body two", "alpha summary", '["alpha"]', "manual", "published", "2024-01-03 00:00:00"),
    (1, "beta-solo", "Beta Solo", "beta body", "beta summary", '["beta"]', "manual", "published", "2024-01-01 00:00:00"),
    (1, "untagged", "Untagged", "plain body", "plain summary", "[]", "manual", "published", "2024-01-04 00:00:00"),
    (2, "other-vault", "Other Vault", "other body", "other summary", '["alpha"]', "manual", "published", "2024-01-05 00:00:00"),
    (1, "object-tag", "Object Tag Target", "object body", "object summary", '{"scope":"alpha"}', "manual", "published", "2024-01-07 00:00:00"),
    (1, "scalar-tag", "Scalar Tag Target", "scalar body", "scalar summary", '"alpha"', "manual", "published", "2024-01-08 00:00:00"),
]
MALFORMED_KMS_ROWS = [
    (1, "broken-tags", "Broken Tags", "broken body", "broken summary", "not json at all", "manual", "published", "2024-01-06 00:00:00"),
    (2, "other-broken", "Other Broken", "broken body", "broken summary", "also not json", "manual", "published", "2024-01-09 00:00:00"),
]
# vault, canonical_name, entity_type, aliases_json, page_id
VALID_WIKI_ROWS = [
    (1, "Alpha Entity", "concept", '["ALPHA","Alpha Alias"]', 1),
    (1, "Beta Entity", "concept", '["BETA"]', None),
    (2, "Other Vault Entity", "concept", '["ALPHA"]', None),
]
MALFORMED_WIKI_ROWS = [(1, "Broken Entity", "concept", "definitely {not json", None)]
VALID_SLUGS = {row[1] for row in VALID_KMS_ROWS}
_KMS_INSERT = "INSERT INTO kms_entries (vault_id, slug, title, body, summary, tags_json, source_type, status, updated_at) VALUES (?,?,?,?,?,?,?,?,?)"
_WIKI_INSERT = "INSERT INTO wiki_entities (vault_id, canonical_name, entity_type, aliases_json, page_id) VALUES (?,?,?,?,?)"

_TEMP_DIRS = []


def _tmp_dir(prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix))
    _TEMP_DIRS.append(path)
    return path


@pytest.fixture(autouse=True)
def _remove_temp_dirs():
    yield
    left = []
    for path in _TEMP_DIRS:
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            left.append(str(path))
    _TEMP_DIRS.clear()
    assert not left, f"temporary directories could not be removed: {left}"


def _new_db(name: str = "b1303") -> str:
    """A migrated, empty database in a throwaway directory."""
    from app.models.database import run_migrations

    path = str(_tmp_dir("b1303-") / f"{name}.db")
    run_migrations(path)
    return path

def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def _seed(conn: sqlite3.Connection, malformed: bool) -> bool:
    """Clean seeds propagate all errors; malformed seeds catch only IntegrityError, roll back and return False."""
    def insert_rows() -> None:
        conn.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (1, 'Vault One')")
        conn.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (2, 'Vault Two')")
        conn.execute(
            "INSERT INTO wiki_pages (id, vault_id, slug, title, page_type, markdown, summary, status) VALUES"
            " (1, 1, 'alpha-page', 'Alpha Page', 'overview', '# Alpha Page', 'Alpha summary', 'verified')"
        )
        conn.executemany(
            _KMS_INSERT,
            list(VALID_KMS_ROWS) + (MALFORMED_KMS_ROWS if malformed else []),
        )
        conn.executemany(
            _WIKI_INSERT,
            list(VALID_WIKI_ROWS) + (MALFORMED_WIKI_ROWS if malformed else []),
        )
        conn.commit()

    if not malformed:
        insert_rows()
        return True
    try:
        insert_rows()
    except sqlite3.IntegrityError:
        conn.rollback()
        return False
    return True


def _assert_malformed_seed(conn: sqlite3.Connection) -> None:
    """Prove every malformed fixture cell was persisted exactly as declared."""
    kms = conn.execute(
        "SELECT slug, tags_json FROM kms_entries WHERE slug IN (?, ?) ORDER BY slug",
        tuple(row[1] for row in MALFORMED_KMS_ROWS),
    ).fetchall()
    expected_kms = sorted((row[1], row[5]) for row in MALFORMED_KMS_ROWS)
    wiki = conn.execute(
        "SELECT aliases_json FROM wiki_entities WHERE canonical_name = 'Broken Entity'"
    ).fetchone()
    assert [(row[0], row[1]) for row in kms] == expected_kms, (
        f"malformed KMS cells were not stored byte for byte: {kms!r}"
    )
    assert wiki is not None and wiki[0] == MALFORMED_WIKI_ROWS[0][3], (
        f"malformed Wiki cell was not stored byte for byte: {wiki!r}"
    )


def _two_dbs(prefix: str):
    """A clean database and a malformed one, both seeded, both open.

    The connections close again if a seed check fails here, before the
    caller owns them; an open connection keeps its file locked and would
    make the fixture's directory removal fail after the real failure.
    """
    clean_path, broken_path = _new_db(f"{prefix}-clean"), _new_db(f"{prefix}-broken")
    clean, broken = _connect(clean_path), _connect(broken_path)
    try:
        assert _seed(clean, malformed=False), "the clean fixture seed was not committed"
        written = _seed(broken, malformed=True)
        if written:
            _assert_malformed_seed(broken)
    except BaseException:
        clean.close()
        broken.close()
        raise
    return clean_path, broken_path, clean, broken, written

class _Pool:
    """Pool handing out a connection; ``reopen`` opens a fresh one each time."""

    def __init__(self, source, reopen: bool = False) -> None:
        self._source, self._reopen = source, reopen

    def get_connection(self) -> sqlite3.Connection:
        return _connect(self._source) if self._reopen else self._source

    def release_connection(self, conn: sqlite3.Connection) -> None:
        if self._reopen:
            conn.close()

def _capture(fn):
    try:
        return ("ok", fn())
    except Exception as exc:
        return ("raised", type(exc).__name__, str(exc))

def _kms_shapes(store):
    """The vault-scoped reads AC1 requires to be unchanged."""

    def listed(**kwargs):
        return [(e.id, e.slug) for e in store.list_entries(**kwargs)]

    return {
        "kms.list.tag_match": lambda: listed(vault_id=1, tag="alpha"),
        "kms.count.tag_match": lambda: store.count_entries(vault_id=1, tag="alpha"),
        "kms.list.tag_miss": lambda: listed(vault_id=1, tag="nosuchtag"),
        "kms.count.tag_miss": lambda: store.count_entries(vault_id=1, tag="nosuchtag"),
        "kms.list.tag_search": lambda: listed(vault_id=1, tag="alpha", search="One"),
        "kms.count.tag_search": lambda: store.count_entries(vault_id=1, tag="alpha", search="One"),
        "kms.list.other_vault": lambda: listed(vault_id=2, tag="alpha"),
        "kms.count.other_vault": lambda: store.count_entries(vault_id=2, tag="alpha"),
    }

def _wiki_shapes(service, conn):
    """The alias lookup and the public retrieval path."""
    return {
        "wiki.alias_lookup": lambda: [(e.id, e.canonical_name, tuple(e.aliases)) for e in service._entity_exact_match(conn, ["ALPHA"], 1)],
        "wiki.retrieve": lambda: [(ev.label_placeholder, ev.page_id, ev.claim_id, ev.title, ev.slug) for ev in service.retrieve("what is ALPHA", 1)],
    }

def _outcomes(store, service, conn):
    """The outcome of every read, captured instead of raised."""
    shapes = _kms_shapes(store)
    shapes.update(_wiki_shapes(service, conn))
    return {name: _capture(fn) for name, fn in shapes.items()}

def _compare_outcomes(clean: dict, broken: dict, headline: str) -> None:
    """Assert that a malformed cell changed nothing a valid read reports."""
    differing = [name for name in sorted(clean) if clean[name] != broken[name]]
    assert not differing, f"{headline}:\n" + "\n".join(
        f"  {name}: clean={clean[name]!r} malformed={broken[name]!r}" for name in differing
    )

def _assert_tagged_oracle(store, label: str) -> None:
    """The tagged KMS reads of a clean vault are exactly these rows.

    Not merely "not empty" and not merely "equal between the two databases":
    the expected ids in the expected order, the expected count, the list and
    the count agreeing, the tag+search combination, and a paginated tagged
    result whose two pages concatenate to the full order.
    """
    entries = store.list_entries(vault_id=1, tag="alpha")
    ids = [e.id for e in entries]
    assert ids == [7, 6, 2, 1], f"{label}: tagged ids/order {ids!r} != [7, 6, 2, 1]"
    assert store.count_entries(vault_id=1, tag="alpha") == 4 == len(entries), f"{label}: tagged count"
    assert store.list_entries(vault_id=1, tag="nosuchtag") == [], f"{label}: unmatched tag"
    assert store.count_entries(vault_id=1, tag="nosuchtag") == 0, f"{label}: unmatched tag count"
    searched = store.list_entries(vault_id=1, tag="alpha", search="One")
    assert [e.id for e in searched] == [1], f"{label}: tag+search ids {[e.id for e in searched]!r}"
    assert store.count_entries(vault_id=1, tag="alpha", search="One") == 1, f"{label}: tag+search count"
    page1 = [e.id for e in store.list_entries(vault_id=1, tag="alpha", per_page=2, page=1)]
    page2 = [e.id for e in store.list_entries(vault_id=1, tag="alpha", per_page=2, page=2)]
    assert page1 == [7, 6] and page2 == [2, 1], f"{label}: pages {page1!r} {page2!r}"
    assert page1 + page2 == ids, f"{label}: the pages do not concatenate to the full order"
    assert {6, 7} <= set(ids), f"{label}: the object/scalar cells stopped matching the tag"
    assert 3 not in ids, f"{label}: an untagged row matched the tag"

def _assert_wiki_alias_oracle(service, conn, label: str) -> None:
    """The Wiki alias reads of a clean vault are exactly these rows.

    The positive counterpart of the differential in ``_compare_outcomes``:
    an alias a valid row carries resolves to that row, an alias no row
    carries resolves to nothing, the same alias resolves to the other
    vault's row in that vault, and the public retrieval path reports the
    page the alias reaches.  Not merely "not empty" and not merely "equal
    between the two databases": the exact ids, the exact names, the exact
    alias tuples and the exact retrieval identity.
    """
    matched = [
        (e.id, e.canonical_name, tuple(e.aliases))
        for e in service._entity_exact_match(conn, ["ALPHA"], 1)
    ]
    assert matched == [(1, "Alpha Entity", ("ALPHA", "Alpha Alias"))], (
        f"{label}: the alias a valid row carries did not resolve to that row: {matched!r}"
    )
    missing = [
        (e.id, e.canonical_name, tuple(e.aliases))
        for e in service._entity_exact_match(conn, ["NOSUCHALIAS"], 1)
    ]
    assert missing == [], f"{label}: an alias no row carries resolved to a row: {missing!r}"
    other_vault = [
        (e.id, e.canonical_name, tuple(e.aliases))
        for e in service._entity_exact_match(conn, ["ALPHA"], 2)
    ]
    assert other_vault == [(3, "Other Vault Entity", ("ALPHA",))], (
        f"{label}: the alias lookup left the vault scope: {other_vault!r}"
    )
    events = [
        (ev.label_placeholder, ev.page_id, ev.claim_id, ev.title, ev.slug)
        for ev in service.retrieve("what is ALPHA", 1)
    ]
    assert events == [("W1", 1, None, "Alpha Page", "alpha-page")], (
        f"{label}: the retrieval path did not report the aliased page: {events!r}"
    )

def _assert_schema_enforced(path: str, fixture: bool = False) -> None:
    """A malformed write to a CHECK-constrained column is rejected.

    With ``fixture`` (the rejection path of AC1 and AC3) the two fixture
    columns are proven too, so a seed rejected for any other reason cannot
    pass as a schema-enforced rejection.
    """
    probe = sqlite3.connect(path)
    try:
        probe.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (1, 'Vault One')")
        for column in ("related_page_ids_json", "related_claim_ids_json"):
            with pytest.raises(sqlite3.Error) as rejected:
                probe.execute("INSERT INTO wiki_lint_findings (vault_id, finding_type, title, " f"{column}) VALUES (1,'orphan','Malformed','not json')")
            assert "malformed JSON" in str(rejected.value), f"unexpected rejection text for {column}: {rejected.value!r}"
            probe.rollback()
            probe.execute(
                "INSERT INTO wiki_lint_findings (vault_id, finding_type, title, "
                f"{column}) VALUES (1,'orphan','Valid','[1]')"
            )
            probe.commit()
        assert probe.execute("SELECT COUNT(*) FROM wiki_lint_findings").fetchone()[0] == 2
        if fixture:
            _assert_fixture_rejection(probe)
    finally:
        probe.close()

def _assert_fixture_rejection(probe: sqlite3.Connection) -> None:
    """Each fixture column refuses a malformed cell and accepts a valid one."""
    kms = [1, "schema-probe", "Schema Probe", "body", "summary", "not json", "manual", "published", "2024-01-01"]
    wiki = [1, "Schema Probe Entity", "concept", "not json", None]
    for insert, values, cell, column in (
        (_KMS_INSERT, kms, 5, "kms_entries.tags_json"),
        (_WIKI_INSERT, wiki, 3, "wiki_entities.aliases_json"),
    ):
        try:
            probe.execute(insert, values)
        except sqlite3.IntegrityError as rejected:
            probe.rollback()
            if "malformed JSON" not in str(rejected):
                pytest.fail(f"schema rejects {column} without naming malformed JSON: {rejected!r}")
        else:
            pytest.fail(f"schema no longer enforces JSON validity for {column}")
        values[cell] = '["x"]'
        probe.execute(insert, values)
        probe.commit()

def _record_schema_rejection(path: str) -> None:
    """The rejection path of AC1 and AC3: the fixture is schema-enforced.

    Passing here means a malformed cell cannot be written to either fixture
    column, so there is nothing to keep visible beside one.
    """
    _assert_schema_enforced(path, fixture=True)

class _FixtureSchemaConnection:
    """A connection with a stand-in schema for the two fixture columns.

    Stands in for a schema that carries the JSON CHECK on
    ``kms_entries.tags_json`` and ``wiki_entities.aliases_json``.  A malformed
    insert into a column named in ``loose_columns`` is stored with a
    placeholder cell (no CHECK), so the write succeeds whatever the real
    schema underneath would do; into any other fixture column it is refused.
    Every other statement reaches the real connection unchanged.
    """

    def __init__(self, conn: sqlite3.Connection, loose_columns: tuple[str, ...] = ()) -> None:
        self._conn = conn
        self._loose_columns = loose_columns

    def execute(self, sql: str, parameters=()):
        column = next((name for name, table in _FIXTURE_COLUMNS if table in sql), None)
        if column is not None and any(isinstance(value, str) and "not json" in value for value in parameters):
            if column not in self._loose_columns:
                raise sqlite3.IntegrityError("malformed JSON")
            parameters = tuple(
                '["loose"]' if isinstance(value, str) and "not json" in value else value for value in parameters
            )
        return self._conn.execute(sql, parameters)

    def rollback(self) -> None:
        self._conn.rollback()

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

_FIXTURE_COLUMNS = (
    ("kms_entries.tags_json", "kms_entries"),
    ("wiki_entities.aliases_json", "wiki_entities"),
)

def _assert_rejection_path_control(monkeypatch) -> None:
    """The rejection path is exercised on both sides, for each fixture column.

    The schema of this repository does not constrain the fixture columns
    today, so AC1 and AC3 never take the rejection path.  This control runs
    that path against a connection that enforces both columns (it must pass)
    and, for each column alone, against one that leaves only that column
    unconstrained (it must refuse, naming that column), so the path cannot
    pass for a reason unrelated to either fixture column.  Every connection is
    a stand-in built here, so the control holds whether or not the real
    schema enforces the columns.
    """
    real_connect = sqlite3.connect
    legs = [("both", ())] + [(column, (column,)) for column, _ in _FIXTURE_COLUMNS]
    for label, loose_columns in legs:
        path = _new_db(f"rejection-control-{label.replace('.', '-')}")
        with monkeypatch.context() as stand_in:

            def connect(p, *a, **k):
                return _FixtureSchemaConnection(real_connect(p, *a, **k), loose_columns)

            stand_in.setattr(sqlite3, "connect", connect)
            if not loose_columns:
                _record_schema_rejection(path)
            else:
                with pytest.raises(pytest.fail.Exception, match=f"no longer enforces JSON validity for {label}"):
                    _record_schema_rejection(path)

def test_b1303_ac01(monkeypatch):
    """AC1 - valid rows keep their list, count, search order and vault scope.

    Two databases hold the SAME valid rows; the second also holds a malformed
    KMS ``tags_json`` row and a malformed Wiki ``aliases_json`` row.  Every
    tagged read must produce exactly the same result for both databases - same
    ids, same slugs, same order, same counts - so one bad cell can never
    decide whether the other rows are visible.
    """
    from app.services.kms_store import KMSStore
    from app.services.wiki_retrieval import WikiRetrievalService

    _assert_rejection_path_control(monkeypatch)
    clean_path, broken_path, clean, broken, written = _two_dbs("ac01")
    try:
        if not written:
            # The fixture is schema-enforced: the malformed cell is rejected
            # at write time, which AC1 allows.  Record the rejection.
            _record_schema_rejection(broken_path)
            return
        clean_store, broken_store = KMSStore(clean), KMSStore(broken)
        clean_service = WikiRetrievalService(pool=_Pool(clean))
        broken_service = WikiRetrievalService(pool=_Pool(broken))
        _assert_tagged_oracle(clean_store, "clean vault")
        _compare_outcomes(_outcomes(clean_store, clean_service, clean), _outcomes(broken_store, broken_service, broken), "a malformed persisted JSON cell changed the outcome of a knowledge read")
        # The Wiki alias reads carry the positive oracle the tagged KMS
        # reads have: a differential cannot tell a lookup that returns
        # nothing on BOTH databases from one that returns the right rows.
        _assert_wiki_alias_oracle(clean_service, clean, "clean vault")
        _assert_tagged_oracle(broken_store, "malformed vault")
        # The valid rows keep their ids and their order in the unfiltered
        # listing; the malformed row is isolated, not silently dropped.
        clean_all = [(e.id, e.slug) for e in clean_store.list_entries(vault_id=1)]
        broken_all = [(e.id, e.slug) for e in broken_store.list_entries(vault_id=1)]
        valid_subset = [pair for pair in broken_all if pair[1] in VALID_SLUGS]
        assert valid_subset == clean_all, f"the valid rows lost their ids or their sort order: clean={clean_all!r} malformed={valid_subset!r}"
        extra = {slug for _id, slug in broken_all} - {slug for _id, slug in clean_all}
        assert extra == {"broken-tags"}, f"the malformed row was not isolated: extra={extra!r}"
        assert broken_store.count_entries(vault_id=1) == clean_store.count_entries(vault_id=1) + 1
        assert broken_store.count_entries(vault_id=2) == clean_store.count_entries(vault_id=2) + 1
        # AC1's second half: the schema-enforced fixture is RECORDED, not assumed.
        _assert_schema_enforced(broken_path)
    finally:
        clean.close()
        broken.close()

# The census: occurrence-level discovery reconciled against an independent
# raw-text inventory, and a mechanical disposition per occurrence.
def _census_context():
    """The context of the census: the named exceptions and nothing else.

    No schema, no DDL and no alias table: the engine reads the source text
    of the modules, so the safety of a column is never inferred from the
    database, from a name or from a substring.
    """
    return b1303_census.Context(exceptions=dict(b1303_census.NAMED_EXCEPTIONS))

def _scan_source(source, file_rel="backend/app/services/control.py", ctx=None):
    """The dispositions of every occurrence of a synthetic module.

    The same aggregation the production scan uses: an occurrence that
    several resolved expressions hold is judged in the most severe of them.
    """
    starts = b1303_census.line_starts(source)
    literals = b1303_census.scan_literals(source)
    candidates = b1303_census.candidates(file_rel, source, literals)
    scan = b1303_census.Scan([(cand, source, starts) for cand in candidates], [], [])
    return b1303_census.dispositions(scan, ctx or b1303_census.Context())

def _source(sql, function: str = "reader") -> str:
    """A synthetic module that carries one SQL statement."""
    return f"def {function}():\n    sql = {sql!r}\n"

def _fragment_source(fragments, function: str = "reader") -> str:
    """A synthetic module that assembles the fragments into one statement."""
    body = ["sql = " + repr(fragments[0])]
    body.extend("sql += " + repr(fragment) for fragment in fragments[1:])
    return f"def {function}():\n    " + "\n    ".join(body) + "\n"

def _control(source, expected: int, label: str) -> None:
    """Scan one synthetic module and assert its exact violation count.

    A control may leave no unresolved site either: an argument the census
    cannot classify is a failure, not a pass.
    """
    found = _scan_source(source)
    violations = [f"{d.site.line}: {d.reason}" for d in found if d.kind == "violation"]
    unresolved = [f"{d.site.line}: {d.reason}" for d in found if d.kind == "unresolved"]
    assert not unresolved, f"census control {label} left an unresolved site: {unresolved!r}"
    assert len(violations) == expected, (
        f"census control {label} expected {expected} violation(s),"
        f" got {len(violations)}: {violations!r}"
    )

def _exception_probe(source, key_call: str, label: str) -> None:
    """A named exception must not exempt an occurrence it does not name.

    The exception names the place of the occurrence (file, function
    identity, column, call) and the statement it sits in (its digest), and
    how many times that statement must occur there.  An edited statement,
    a moved statement or a different call at the same place leaves the
    exception behind, and the census reports the occurrence again.
    """
    starts = b1303_census.line_starts(source)
    literals = b1303_census.scan_literals(source)
    candidates = b1303_census.candidates("backend/app/services/control.py", source, literals)
    sites = []
    for cand in candidates:
        sites.extend(b1303_census.sites_of(cand, source, starts))
    assert sites, f"census control {label} found no occurrence"
    site = sites[0]
    place = b1303_census.exception_key(site)
    ctx = b1303_census.Context(
        exceptions={
            place[:3] + (key_call, "0" * 16): {
                "count": 1,
                "reason": "probe",
            }
        }
    )
    found = _scan_source(source, ctx=ctx)
    exempt = [d for d in found if d.kind == "exempt"]
    assert not exempt, (
        f"census control {label}: an exception that does not match still exempted {exempt!r}"
    )
    reported = [d for d in found if d.kind in ("violation", "unresolved", "stale")]
    assert reported, f"census control {label}: the occurrence was hidden"

# The movement controls: what a named exception tolerates and what it does
# not.  Each one is a small synthetic module the same engine scans, and
# each one asserts the disposition the engine reaches - not a status code.
# The two same-name controls that follow them pin the other half of the
# place: two distinct outermost functions with one name - the same method
# name on two classes, or one name defined twice at module level - are two
# places, so an exception for the first never exempts the second.
PINNED_FILE = "backend/app/services/control.py"
PINNED_STATEMENT = (
    "SELECT value FROM kms_entries WHERE json_extract(tags_json, '$.a') = ?"
)


def _pinned_source(filler: int = 0, function: str = "reader", statement: str = PINNED_STATEMENT) -> str:
    """A synthetic module that carries the reviewed statement once.

    ``filler`` comment lines are put above the statement: they move it
    down the file and leave its column alone, which is what a merge that
    adds lines above it does.
    """
    above = "    # a line above the statement\n" * filler
    return f"def {function}():\n{above}    sql = {statement!r}\n"


def _pinned_occurrences(source: str) -> list:
    """The occurrences of a synthetic module, with the statement of each."""
    starts = b1303_census.line_starts(source)
    literals = b1303_census.scan_literals(source)
    out = []
    for cand in b1303_census.candidates(PINNED_FILE, source, literals):
        for site in b1303_census.sites_of(cand, source, starts):
            out.append((cand, site))
    return out


def _pinned_context(source: str, count: int = 1) -> b1303_census.Context:
    """A census context that names the occurrence of a synthetic module.

    The key is built by the engine itself - the place of the occurrence and
    the digest of the statement it sits in - so the control states the
    exception instead of hand-writing a key.
    """
    occurrences = _pinned_occurrences(source)
    assert occurrences, "the control module holds no occurrence"
    cand, site = occurrences[0]
    key = b1303_census.exception_key(site) + (b1303_census.digest(cand.text),)
    return b1303_census.Context(
        exceptions={key: {"count": count, "reason": "the reviewed statement"}}
    )


def _assert_line_shift_keeps_the_exception() -> None:
    """A line that moves above a reviewed occurrence keeps its exception.

    A named exception is bound to the place of the occurrence - the file,
    the identity of the outermost enclosing function, the column and the
    call - and not to its line, so a merge that adds a line above the
    reviewed statement leaves the census green.
    """
    before = _pinned_source()
    after = _pinned_source(filler=1)
    ctx = _pinned_context(before)
    found_before = _scan_source(before, ctx=ctx)
    found_after = _scan_source(after, ctx=ctx)
    assert [d.kind for d in found_before] == ["exempt"], (
        "the reviewed occurrence is not exempt:"
        f" {[(d.kind, d.reason) for d in found_before]!r}"
    )
    assert [d.kind for d in found_after] == ["exempt"], (
        "a line above the reviewed occurrence lost the exception:"
        f" {[(d.kind, d.reason) for d in found_after]!r}"
    )
    assert found_before[0].site.line != found_after[0].site.line, (
        "the control did not move the reviewed occurrence"
    )


def _assert_duplicated_statement_is_reported() -> None:
    """A copy of the reviewed statement in the same function is reported.

    The count is what catches a copy: the same statement twice in one
    function is two occurrences where the exception names one, so both are
    stale and the census fails.
    """
    duplicated = (
        "def reader():\n"
        f"    sql = {PINNED_STATEMENT!r}\n"
        f"    sql = {PINNED_STATEMENT!r}\n"
    )
    ctx = _pinned_context(duplicated)
    found = _scan_source(duplicated, ctx=ctx)
    exempt = [d for d in found if d.kind == "exempt"]
    assert not exempt, f"the copy of the reviewed statement is still exempt: {exempt!r}"
    stale = [d for d in found if d.kind == "stale"]
    assert len(stale) == 2, (
        "the copy of the reviewed statement was not reported:"
        f" {[(d.kind, d.reason) for d in found]!r}"
    )


def _assert_moved_statement_is_reported() -> None:
    """A reviewed statement moved to another outermost function is reported again.

    The place of an occurrence names the outermost function it sits in, so a
    statement that moves out of that function finds no exception
    and the census reports it as a violation, except in the two accepted
    limits of the place (nested functions of the same outermost function,
    and the positional ordinal for same-named definitions).
    """
    reviewed = _pinned_source()
    moved = _pinned_source(function="other")
    ctx = _pinned_context(reviewed)
    found = _scan_source(moved, ctx=ctx)
    exempt = [d for d in found if d.kind == "exempt"]
    assert not exempt, f"the moved statement is still exempt: {exempt!r}"
    violations = [d for d in found if d.kind == "violation"]
    assert violations, (
        "the moved statement was not reported:"
        f" {[(d.kind, d.reason) for d in found]!r}"
    )


def _assert_edited_statement_is_reported() -> None:
    """An edited literal in the reviewed statement is reported as stale.

    The digest of the statement is part of what the exception names, so an
    edited literal is not the reviewed statement any more: the census
    reports the occurrence as stale and says what it expected.
    """
    reviewed = _pinned_source()
    edited = _pinned_source(statement=PINNED_STATEMENT.replace("'$.a'", "'$.b'"))
    ctx = _pinned_context(reviewed)
    found = _scan_source(edited, ctx=ctx)
    exempt = [d for d in found if d.kind == "exempt"]
    assert not exempt, f"the edited statement is still exempt: {exempt!r}"
    stale = [d for d in found if d.kind == "stale"]
    assert stale, (
        f"the edited statement was not reported: {[(d.kind, d.reason) for d in found]!r}"
    )
    assert "does not match" in stale[0].reason, (
        f"the stale report does not say what it expected: {stale[0].reason!r}"
    )
    assert "review the occurrence" in stale[0].reason, (
        f"the stale report does not tell the reader what to do: {stale[0].reason!r}"
    )


def _assert_movement_controls() -> None:
    """The four movements a named exception tolerates, and the ones it does not."""
    _assert_line_shift_keeps_the_exception()
    _assert_duplicated_statement_is_reported()
    _assert_moved_statement_is_reported()
    _assert_edited_statement_is_reported()


def _assert_same_named_methods_are_two_places() -> None:
    """The same method name on two classes is two exception places.

    One file defines ``read`` on two classes; each definition holds the
    reviewed statement at the same column, with the same call and the
    same digest.  The exception is stated for the FIRST definition only,
    by the key the engine itself builds: the first occurrence must be
    exempt and the second must still be reported, because the place's
    function part is the qualified identity (``Alpha.read`` versus
    ``Beta.read``), never the shared bare name.
    """
    source = (
        "class Alpha:\n"
        "    def read(self):\n"
        f"        sql = {PINNED_STATEMENT!r}\n"
        "\n"
        "class Beta:\n"
        "    def read(self):\n"
        f"        sql = {PINNED_STATEMENT!r}\n"
    )
    occurrences = _pinned_occurrences(source)
    first = [pair for pair in occurrences if pair[1].function_key == "Alpha.read"]
    second = [pair for pair in occurrences if pair[1].function_key == "Beta.read"]
    assert len(first) == 1 and len(second) == 1, (
        "the two-class control module did not produce one occurrence per class"
        " with a qualified identity:"
        f" {[(c.function, s.function_key, s.line) for c, s in occurrences]!r}"
    )
    first_cand, first_site = first[0]
    _second_cand, second_site = second[0]
    assert first_site.line != second_site.line and first_site.column == second_site.column, (
        "the two-class control module does not hold the statement at one column"
        f" on two lines: {(first_site.line, first_site.column, second_site.line, second_site.column)!r}"
    )
    assert first_site.function_key != second_site.function_key, (
        "the two same-named methods share one exception identity"
        f" ({first_site.function_key!r}): the qualified name is not in the key"
    )
    key = b1303_census.exception_key(first_site) + (b1303_census.digest(first_cand.text),)
    ctx = b1303_census.Context(
        exceptions={key: {"count": 1, "reason": "the reviewed statement"}}
    )
    found = _scan_source(source, ctx=ctx)
    assert len(found) == 2, (
        "the two-class control module did not produce two occurrences:"
        f" {[(d.kind, d.site.function_key, d.site.line) for d in found]!r}"
    )
    exempt = [d for d in found if d.kind == "exempt"]
    assert len(exempt) == 1 and exempt[0].site.function_key == "Alpha.read", (
        "the exception for the first class did not exempt exactly the first"
        f" class: {[(d.kind, d.site.function_key) for d in found]!r}"
    )
    reported = [d for d in found if d.site.function_key == "Beta.read"]
    assert reported and reported[0].kind in ("violation", "stale", "unresolved"), (
        "the same method name in the second class kept the first class's"
        f" exception: {[(d.kind, d.site.function_key, d.reason) for d in found]!r}"
    )


def _assert_same_named_definitions_are_two_places() -> None:
    """One top-level name defined twice is two exception places.

    Two module-level ``reader`` definitions hold the reviewed statement at
    the same column with the same call and the same digest; only the
    document order separates them, so the place carries an ordinal
    (``reader#1`` versus ``reader#2``) that no line shift can change.  The
    exception is stated for the FIRST definition only: the first
    occurrence must be exempt and the second must still be reported.
    """
    source = (
        f"def reader():\n"
        f"    sql = {PINNED_STATEMENT!r}\n"
        "\n"
        f"def reader():\n"
        f"    sql = {PINNED_STATEMENT!r}\n"
    )
    ordered = sorted(_pinned_occurrences(source), key=lambda pair: pair[1].line)
    assert len(ordered) == 2, (
        "the twice-defined control module did not produce two occurrences:"
        f" {[(c.function, s.function_key, s.line) for c, s in ordered]!r}"
    )
    first_cand, first_site = ordered[0]
    _second_cand, second_site = ordered[1]
    assert first_site.line != second_site.line and first_site.column == second_site.column, (
        "the twice-defined control module does not hold the statement at one"
        f" column on two lines:"
        f" {(first_site.line, first_site.column, second_site.line, second_site.column)!r}"
    )
    assert first_site.function_key != second_site.function_key, (
        "the two reader definitions share one exception identity"
        f" ({first_site.function_key!r}): the document-order ordinal is not in"
        " the key"
    )
    key = b1303_census.exception_key(first_site) + (b1303_census.digest(first_cand.text),)
    ctx = b1303_census.Context(
        exceptions={key: {"count": 1, "reason": "the reviewed statement"}}
    )
    found = _scan_source(source, ctx=ctx)
    assert len(found) == 2, (
        "the twice-defined control module did not produce two occurrences:"
        f" {[(d.kind, d.site.function_key, d.site.line) for d in found]!r}"
    )
    exempt = [d for d in found if d.kind == "exempt"]
    assert len(exempt) == 1 and exempt[0].site.function_key == first_site.function_key, (
        "the exception for the first reader definition did not exempt exactly"
        f" that definition: {[(d.kind, d.site.function_key) for d in found]!r}"
    )
    reported = [d for d in found if d.site.function_key == second_site.function_key]
    assert reported and reported[0].kind in ("violation", "stale", "unresolved"), (
        "the second reader definition kept the first definition's exception:"
        f" {[(d.kind, d.site.function_key, d.reason) for d in found]!r}"
    )


def _statement_of(scan, key) -> str:
    """The statement text of the reviewed occurrence named by ``key``.

    ``key`` is the PLACE of the occurrence - the file, the identity of the
    outermost enclosing function, the column and the call - and the digest
    of the statement it sits in.  The line is not part of it: the statement
    is found by what it says, not by where it was when it was reviewed, so
    a merge that shifts it does not break this lookup.
    """
    file, function, column, call, digest = key
    for cand, source, starts in scan.entries:
        if b1303_census.digest(cand.text) != digest:
            continue
        for site in b1303_census.sites_of(cand, source, starts):
            if (site.file, site.function_key, site.column, site.call) == (
                file,
                function,
                column,
                call,
            ):
                return cand.text
    raise AssertionError(f"no reviewed occurrence {key!r} in the census")


# The reviewed statements the behavioural evidence exercises, named by the
# place of their occurrence and by the digest of the statement.  They are
# the keys of the named exceptions that name them.
LEGACY_AND_STATEMENT = (
    "backend/app/api/routes/memories.py",
    "_memory_published_to_wiki",
    23,
    "json_extract",
    "e47a69126b229eb2",
)
WIKI_JOB_FILTER_STATEMENTS = (
    (
        "backend/app/services/wiki_store.py",
        "WikiStore.list_jobs",
        28,
        "json_extract",
        "3414b7d2557b25ec",
    ),
    (
        "backend/app/services/wiki_store.py",
        "WikiStore.list_jobs",
        27,
        "json_extract",
        "9a37aac6ed7f5a57",
    ),
    (
        "backend/app/services/wiki_store.py",
        "WikiStore.list_jobs",
        27,
        "json_extract",
        "574c4b9da4f5d637",
    ),
)


def _assert_named_exceptions_exist() -> None:
    """Every reviewed statement the evidence exercises is a named exception.

    The behavioural evidence and the census table must name the same
    statements: a reviewed statement that the table no longer names is a
    reviewed statement the census would report again.
    """
    for key in (LEGACY_AND_STATEMENT,) + WIKI_JOB_FILTER_STATEMENTS:
        assert key in b1303_census.NAMED_EXCEPTIONS, (
            f"the reviewed statement {key!r} is not a named exception any more"
        )

def _placeholders(text: str) -> int:
    """The number of bound parameters of a statement."""
    masked = b1303_census.mask_sql(text)
    return sum(1 for token in b1303_census.tokenize(masked, text) if token.kind == "param")

def _reported(source, label: str) -> None:
    """Scan one synthetic module and assert that its occurrence is reported.

    A construction the census cannot clear is reported as a violation or as
    an unresolved diagnostic; it is never silently accepted.
    """
    found = _scan_source(source)
    assert found, f"census control {label} found no occurrence"
    reported = [d for d in found if d.kind in ("violation", "unresolved")]
    assert len(reported) == len(found), (
        f"census control {label} must report every occurrence, got"
        f" {[(d.kind, d.reason) for d in found]!r}"
    )

def _raises_malformed(sql: str, params=(), value: str = "not json at all") -> None:
    """The statement raises SQLite's malformed JSON on a malformed cell."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE kms_entries (tags_json TEXT)")
        conn.execute("INSERT INTO kms_entries VALUES (?)", (value,))
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            conn.execute(sql, params).fetchall()
    finally:
        conn.close()

def _scan_module(source, file_rel="backend/app/services/control.py"):
    """The production scan of one synthetic module: both inventories.

    This is the path the production scan takes - the AST walk, the raw-text
    inventory and the dispositions - so a control that runs it exercises
    the reconciliation and not only the dispositions.
    """
    starts = b1303_census.line_starts(source)
    literals = b1303_census.scan_literals(source)
    candidates = b1303_census.candidates(file_rel, source, literals)
    entries = [(cand, source, starts) for cand in candidates]
    scan = b1303_census.Scan(entries, [], [])
    discovery = []
    for cand, text, text_starts in entries:
        discovery.extend(b1303_census.sites_of(cand, text, text_starts))
    independent = b1303_census.lexical_sites(file_rel, source)
    return scan, discovery, independent


def _fixture_sql(source, function, args=()):
    """The SQL the fixture actually assembles, run as the fixture runs it."""
    namespace: dict = {}
    exec(compile(source, "<census-control>", "exec"), namespace)
    value = namespace[function]
    if isinstance(value, type):
        return value().read()
    return value(*args)


def _assembly_control(source, label, function="reader", args=(), expect_call="json_each"):
    """A statically visible SQL assembly must not slip through the census.

    The control runs the production path over a synthetic module and
    asserts that the production scan would fail on it: the occurrence of the
    raising call is reported as a violation or as an unresolved diagnostic,
    and the SQL the fixture really assembles raises SQLite's malformed
    JSON.  A legitimate sibling keeps its own disposition.
    """
    scan, _discovery, _independent = _scan_module(source)
    found = b1303_census.dispositions(scan, b1303_census.Context())
    reported = [d for d in found if d.kind in ("violation", "unresolved")]
    assert reported, (
        f"census control {label} reported no occurrence, got"
        f" {[(d.kind, d.reason) for d in found]!r}"
    )
    sql = _fixture_sql(source, function, args)
    _raises_malformed(sql)


def _assembly_clear(source, label):
    """The counterpart of an assembly control: there is nothing to report."""
    scan, _discovery, _independent = _scan_module(source)
    found = b1303_census.dispositions(scan, b1303_census.Context())
    assert not found, (
        f"census control {label} must report nothing, got"
        f" {[(d.kind, d.reason) for d in found]!r}"
    )

def _known_blind(source, label, function="reader", args=(), expected=()):
    """A construction the census does not read: recorded, not fixed.

    The statement the fixture assembles raises SQLite's malformed JSON on a
    malformed cell, and the census reports exactly the dispositions listed
    here - today, empty or not applicable.  A future engine change that
    makes the census see one of these fails this control, and the residual
    the plan states must be updated with it.
    """
    sql = _fixture_sql(source, function, args)
    _raises_malformed(sql)
    scan, _discovery, _independent = _scan_module(source)
    found = b1303_census.dispositions(scan, b1303_census.Context())
    observed = [(d.kind, d.reason) for d in found]
    assert observed == list(expected), (
        f"known blind control {label} changed: the census now reports"
        f" {observed!r} instead of {list(expected)!r} - the residual the plan"
        " states must be updated with it"
    )


def _assert_known_blind() -> None:
    """The six constructions the census does not read.

    Each one assembles SQL that raises SQLite's malformed JSON on a
    malformed cell, and each one is invisible to the census.  The owner
    accepted this residual (ASK-2, option A); these controls keep it
    visible: if a future engine change makes the census see one of them,
    the control fails and the stated residual must be updated.
    """
    _known_blind(
        "def reader():\n"
        "    prefix, fragment = 'SELECT value FROM kms_entries JOIN ', 'json_each(tags_json)'\n"
        "    sql = prefix + fragment\n"
        "    return sql\n",
        "tuple unpacking",
        expected=[("not-applicable", "the text is not a SQL statement")],
    )
    _known_blind(
        "def reader(flag):\n"
        "    match flag:\n"
        "        case 1:\n"
        "            fragment = 'json_each(tags_json)'\n"
        "        case _:\n"
        "            fragment = 'json_each(?)'\n"
        "    sql = 'SELECT value FROM kms_entries JOIN ' + fragment\n"
        "    return sql\n",
        "a match/case rebinding",
        "reader",
        (1,),
        expected=[
            ("not-applicable", "the text is not a SQL statement"),
            ("not-applicable", "the argument is a bound parameter"),
        ],
    )
    _known_blind(
        "def reader(flag):\n"
        "    fragment = 'json_each(tags_json)'\n"
        "    safe = 'json_each(?)'\n"
        "    sql = 'SELECT value FROM kms_entries JOIN '\n"
        "    if flag:\n"
        "        sql += fragment\n"
        "    else:\n"
        "        sql += safe\n"
        "    return sql\n",
        "a conditional += ",
        "reader",
        (True,),
        expected=[
            ("not-applicable", "the text is not a SQL statement"),
            ("not-applicable", "the text is not a SQL statement"),
        ],
    )
    _known_blind(
        "def reader():\n"
        "    statements = ['SELECT value FROM kms_entries JOIN ' + FRAGMENT"
        " for FRAGMENT in ['json_each(tags_json)']]\n"
        "    return statements[0]\n",
        "an unshadowed comprehension target",
        expected=[("not-applicable", "the text is not a SQL statement")],
    )
    _known_blind(
        "def reader(flag):\n"
        "    fragment = 'json_each(tags_json)' if flag else 'json_each(?)'\n"
        "    sql = 'SELECT value FROM kms_entries JOIN ' + fragment\n"
        "    return sql\n",
        "a conditional expression",
        "reader",
        (True,),
        expected=[
            ("not-applicable", "the text is not a SQL statement"),
            ("not-applicable", "the text is not a SQL statement"),
        ],
    )


def _assert_transformed_spelling_is_not_a_site() -> None:
    """A transformed spelling is outside the census - a known blind spot.

    A complete SQL literal whose function name is only whole after a
    runtime transformation carries no complete call token, so the census
    cannot see it.  The control records that blindness: the statement the
    fixture assembles raises, and the census reports nothing for it.  The
    owner accepted this residual (ASK-2, option A).
    """
    source = (
        "def reader():\n"
        "    sql = \"SELECT value FROM kms_entries JOIN jXon_each(tags_json)\".replace('X', 's')\n"
        "    return sql\n"
    )
    sql = _fixture_sql(source, "reader")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE kms_entries (tags_json TEXT)")
        conn.execute("INSERT INTO kms_entries VALUES ('not json at all')")
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            conn.execute(sql).fetchall()
    finally:
        conn.close()
    _scan, discovery, independent = _scan_module(source)
    found = b1303_census.dispositions(_scan, b1303_census.Context())
    assert not discovery and not independent and not found, (
        "the transformed spelling is now visible to the census: the residual"
        " the plan states must be updated with it"
        f" discovery={discovery!r} independent={independent!r} found={found!r}"
    )


def _assert_census_controls() -> None:
    """The adverse families and their legitimate counterparts.

    Every control is a synthetic module scanned by the same engine that
    scans the production tree.  An adverse family must be reported; its
    legitimate counterpart must not.
    """
    # The legacy AND form is not a generally safe shape: the same reader in
    # another statement is a violation, and the OR variant of the reviewed
    # statement is not exempt even at the reviewed place.
    _control(
        _source(
            "SELECT 1 FROM wiki_activity_log a WHERE json_valid(a.details_json)"
            " AND json_extract(a.details_json, '$.x') = ?"
        ),
        1,
        "the AND form in another statement",
    )
    _exception_probe(
        _source(
            "SELECT 1 FROM wiki_activity_log a WHERE json_valid(a.details_json) OR 1"
            " AND json_extract(a.details_json, '$.x') = ?"
        ),
        "json_extract",
        "the OR form at the reviewed location",
    )
    # An extra boolean term in a CASE defeats the guard; the plain guard does not.
    _control(
        _source("SELECT CASE WHEN json_valid(payload_json) OR 1 THEN json_extract(payload_json, '$.x') END FROM jobs"),
        1,
        "json_valid(col) OR 1 in a CASE",
    )
    _control(
        _source("SELECT CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.x') END FROM jobs"),
        0,
        "the canonical CASE guard",
    )
    # A CHECK that admits malformed JSON is not a guarantee; the canonical one is.
    _control(
        _source("CREATE TABLE critic_t (x TEXT CHECK (json_type(x) IS NULL))"),
        1,
        "a CHECK that admits malformed JSON",
    )
    _control(
        _source("CREATE TABLE critic_t (x TEXT CHECK (json_type(x) = 'array'))"),
        0,
        "the canonical CHECK constraint",
    )
    # A reader that only mentions an alias is not the object-typed branch.
    _control(
        _source("SELECT json_extract(src.value, '$.file_id') FROM other_table other"),
        1,
        "an object-typed reader with an unrelated alias",
    )
    # The canonical argument, a bound parameter and a literal are not parser inputs.
    _control(
        _source("SELECT json_extract(CASE WHEN json_valid(x) THEN x END, '$.a') FROM t"),
        0,
        "the canonical argument",
    )
    _control(_source("SELECT json_extract(?, '$.a') FROM t"), 0, "a bound parameter")
    _control(_source("SELECT json_extract('[1]', '$[0]') FROM t"), 0, "a literal")
    # An assignment in one branch does not overwrite the occurrences of
    # another, and a %-interpolated statement is not dropped.
    branched = (
        "def reader(flag):\n"
        "    if flag:\n"
        "        sql = \"SELECT json_extract(a, '$.x') FROM t\"\n"
        "    else:\n"
        "        sql = \"SELECT json_each(b) FROM t\"\n"
        "    return sql\n"
    )
    found = _scan_source(branched)
    assert len(found) == 2, (
        f"a branch overwrite lost an occurrence: {[d.site.line for d in found]!r}"
    )
    interpolated = (
        "def reader():\n"
        "    sql = \"SELECT json_extract(%s, '$.x') FROM t\" % (col,)\n"
    )
    found = _scan_source(interpolated)
    assert len(found) == 1, f"the %-interpolated occurrence was dropped: {found!r}"
    # A same-count substitution at an exempt site is not exempt.
    _exception_probe(
        _source("UPDATE jobs SET payload_json = json_insert(payload_json, '$.a', 1) WHERE id = ?"),
        "json_set",
        "a same-count substitution at an exempt site",
    )

    # A JSON-looking text inside the SQL's own quoted text or inside a SQL
    # comment is not a call site: the inventory excludes it before it is
    # created, on both sides.
    for label, sql in (
        ("quoted text", "SELECT 'json_each(tags_json)' AS note"),
        ("a SQL comment", "SELECT 1 /* json_each(tags_json) */"),
    ):
        found = _scan_source(_source(sql))
        assert not found, f"census control {label} must not be a site: {found!r}"
    # The quoted text beside a call does not hide the call, and the CHECK or
    # CASE text inside quoted text is not SQL structure.
    for label, sql in (
        ("a quoted CHECK", "SELECT 'CHECK (' AS note, json_extract(tags_json,'$.a') FROM kms_entries"),
        ("a trailing comment", "SELECT json_extract(tags_json,'$.a') FROM kms_entries -- CHECK (json_type(tags_json) = 'array')"),
        ("a block comment", "SELECT json_extract(tags_json,'$.a') FROM kms_entries /* CHECK (json_type(tags_json) = 'array') */"),
        ("a quoted CASE", "SELECT 'CASE WHEN json_valid(tags_json) THEN' AS note, json_extract(tags_json,'$.a') FROM kms_entries"),
        ("a quoted semicolon", "SELECT json_extract(x, '$.a;$.b') FROM kms_entries"),
    ):
        _control(_source(sql), 1, label)
    # A composite argument that begins with a literal or with a parameter is
    # not a literal and not a parameter: the persisted column is still read.
    sql = "SELECT json_extract('' || tags_json, '$.a') FROM kms_entries"
    _reported(_source(sql), "a literal prefix")
    _raises_malformed(sql)
    sql = "SELECT json_extract(? || tags_json, '$.a') FROM kms_entries"
    _reported(_source(sql), "a parameter prefix")
    _raises_malformed(sql, ("",))
    # The canonical argument must be the WHOLE safe shape.
    sql = (
        "SELECT json_extract(CASE WHEN json_valid(tags_json) THEN tags_json"
        " ELSE 'not json' END, '$.a') FROM kms_entries"
    )
    _reported(_source(sql), "a canonical CASE with a malformed ELSE")
    _raises_malformed(sql)
    sql = (
        "SELECT json_extract(CASE WHEN json_valid(tags_json) THEN tags_json"
        " || 'bad' END, '$.a') FROM kms_entries"
    )
    _reported(_source(sql), "a canonical CASE with a trailing THEN expression")
    _raises_malformed(sql, (), "[]")
    _control(
        _source("SELECT json_extract(CASE WHEN json_valid(tags_json) THEN tags_json END, '$.a') FROM kms_entries"),
        0,
        "the canonical argument",
    )
    _control(
        _source("SELECT json_extract(CASE WHEN json_valid(tags_json) THEN tags_json ELSE '[]' END, '$.a') FROM kms_entries"),
        0,
        "the canonical argument with a JSON ELSE",
    )
    _control(
        _source("SELECT json_extract(CASE WHEN json_valid(tags_json) THEN tags_json ELSE NULL END, '$.a') FROM kms_entries"),
        0,
        "the canonical argument with a NULL ELSE",
    )
    # A second WHEN branch is not the first guarded THEN branch.
    _control(
        _source("SELECT CASE WHEN json_valid(tags_json) THEN 0 WHEN 1 THEN json_extract(tags_json, '$.a') END FROM kms_entries"),
        1,
        "a second WHEN branch",
    )
    # A nested CASE carries its own condition.
    _control(
        _source("SELECT CASE WHEN json_valid(x) THEN (CASE WHEN json_valid(y) THEN json_extract(y, '$.a') END) END FROM t"),
        0,
        "a nested CASE with its own condition",
    )
    _control(
        _source("SELECT CASE WHEN json_valid(x) THEN 0 END, CASE WHEN json_valid(y) THEN json_extract(x, '$.a') END FROM t"),
        1,
        "a nested CASE that does not guard the column",
    )
    # A statically recoverable join is a consumer, not a non-site.
    joined = (
        "def reader():\n"
        "    sql = ''.join(['SELECT value FROM kms_entries JOIN json_', 'each(tags_json)'])\n"
    )
    found = _scan_source(joined)
    assert len(found) == 1, f"census control the statically split join found {found!r}"
    _raises_malformed("SELECT value FROM kms_entries JOIN json_each(tags_json)")
    # A persisted-column fragment held in a constant is a consumer.
    fragment = (
        "FRAGMENT = 'json_each(tags_json)'\n"
        "def reader():\n"
        "    sql = 'SELECT value FROM kms_entries JOIN ' + FRAGMENT\n"
    )
    found = _scan_source(fragment)
    assert len(found) == 1 and found[0].kind in ("violation", "unresolved"), (
        f"census control the constant fragment found"
        f" {[(d.kind, d.reason) for d in found]!r}"
    )
    _raises_malformed("SELECT value FROM kms_entries JOIN json_each(tags_json)")
    # An expression index reads a persisted column too.
    _control(
        _source("CREATE INDEX critic_idx ON kms_entries(json_extract(tags_json,'$.a'))"),
        1,
        "an expression index",
    )
    _control(
        _source("CREATE INDEX critic_idx ON kms_entries(json_extract(CASE WHEN json_valid(tags_json) THEN tags_json END,'$.a'))"),
        0,
        "a guarded expression index",
    )
    # A quoted, bracketed or commented persisted argument is a column.
    for label, sql in (
        ("a quoted argument", "SELECT json_extract(\"tags_json\", '$.a') FROM kms_entries"),
        ("a bracketed argument", "SELECT json_extract([tags_json], '$.a') FROM kms_entries"),
        ("a commented argument", "SELECT json_extract(/* persisted */ tags_json, '$.a') FROM kms_entries"),
        ("a trailing comment in the argument", "SELECT json_extract(tags_json /* persisted */, '$.a') FROM kms_entries"),
    ):
        _control(_source(sql), 1, label)
    _control(
        _source("SELECT json_extract(CASE WHEN json_valid(\"tags_json\") THEN \"tags_json\" END, '$.a') FROM kms_entries"),
        0,
        "a guarded quoted argument",
    )
    # A CHECK-like text in a schema default literal is not a constraint: the
    # census reads no schema at all.
    _control(
        _source("CREATE TABLE critic_schema (x TEXT, note TEXT DEFAULT 'CHECK (json_valid(x))')"),
        0,
        "a schema default literal",
    )
    _control(
        _source("SELECT json_extract(x,'$.a') FROM critic_schema"),
        1,
        "a reader of a column without a constraint",
    )

    # The four constructions the round-8 critic demonstrated: a conditional
    # rebinding, an augmented assignment, a comprehension target and a class
    # attribute that shadows a global.  Each fixture assembles the raising
    # SQL itself.
    _assembly_control(
        "def reader(flag):\n"
        "    if flag:\n"
        "        fragment = 'json_each(tags_json)'\n"
        "    else:\n"
        "        fragment = 'json_each(?)'\n"
        "    sql = 'SELECT value FROM kms_entries JOIN ' + fragment\n"
        "    return sql\n",
        "a conditional rebinding",
        "reader",
        (True,),
    )
    _assembly_control(
        "def reader():\n"
        "    fragment = 'json_each(tags_json)'\n"
        "    sql = 'SELECT value FROM kms_entries JOIN '\n"
        "    sql += fragment\n"
        "    return sql\n",
        "an augmented assignment",
    )
    _assembly_control(
        "FRAGMENT = 'json_each(?)'\n"
        "def reader():\n"
        "    statements = ['SELECT value FROM kms_entries JOIN ' + FRAGMENT"
        " for FRAGMENT in ['json_each(tags_json)']]\n"
        "    return statements[0]\n",
        "a comprehension target",
    )
    _assembly_control(
        "FRAGMENT = 'json_each(tags_json)'\n"
        "class Reader:\n"
        "    FRAGMENT = 'json_each(?)'\n"
        "    def read(self):\n"
        "        sql = 'SELECT value FROM kms_entries JOIN ' + FRAGMENT\n"
        "        return sql\n",
        "a class attribute shadowing a global",
        "Reader",
    )
    # A statically visible assembly must not slip through the census: a join
    # whose separator supplies part of the JSON function name, and a
    # function-local constant fragment.  Both statements raise SQLite's
    # malformed JSON, and both controls run the production path - the two
    # inventories and the dispositions - so a census that let them through
    # would leave the production scan GREEN.
    _assembly_control(
        "def reader():\n"
        "    sql = 'json_'.join(['SELECT value FROM kms_entries JOIN ', 'each(tags_json)'])\n"
        "    return sql\n",
        "a nonempty join separator",
        "reader",
    )
    _assembly_control(
        "def reader():\n"
        "    fragment = 'json_each(tags_json)'\n"
        "    sql = 'SELECT value FROM kms_entries JOIN ' + fragment\n"
        "    return sql\n",
        "a function-local constant fragment",
        "reader",
    )
    # The legitimate counterparts stay clear: a join that builds no JSON
    # call and a function-local fragment that is not one.
    _assembly_clear(
        "def reader():\n"
        "    sql = ''.join(['SELECT id FROM kms_entries WHERE tag = ', '?'])\n",
        "a join without a JSON call",
    )
    _assembly_clear(
        "def reader():\n"
        "    fragment = 'plain text'\n"
        "    sql = 'SELECT value FROM kms_entries WHERE tag = ' + fragment\n",
        "a function-local fragment without a JSON call",
    )
def _assert_feedback_branches() -> None:
    """The object-typed feedback branch, exercised in both query variants.

    Each of the two real variants - the vault-scoped one and the
    vault-independent one - is run over an element that is an object (the
    ``file_id`` is read), over an element that is not an object (no vote)
    and over a malformed cell (no vote and no error).
    """
    from app.services.feedback_reranker import FeedbackReranker

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE chat_messages (id INTEGER, session_id INTEGER, role TEXT,"
            " feedback TEXT, sources TEXT)"
        )
        conn.execute("CREATE TABLE chat_sessions (id INTEGER, vault_id INTEGER)")
        conn.execute("INSERT INTO chat_sessions VALUES (1, 1)")
        conn.execute(
            "INSERT INTO chat_messages VALUES (1, 1, 'assistant', 'up', '[{\"file_id\": 7}]')"
        )
        for vault_scope in (False, True):
            query, params = FeedbackReranker._build_feedback_query(vault_scope)
            label = "vault-scoped" if vault_scope else "vault-independent"
            rows = conn.execute(query, params).fetchall()
            assert len(rows) == 1 and rows[0]["file_id"] == 7, (
                f"the {label} object branch did not yield its file_id:"
                f" {[tuple(r) for r in rows]!r}"
            )
            conn.execute("UPDATE chat_messages SET sources = '[\"not an object\"]'")
            rows = conn.execute(query, params).fetchall()
            assert not rows, (
                f"the {label} branch voted for a non-object inner value:"
                f" {[tuple(r) for r in rows]!r}"
            )
            conn.execute("UPDATE chat_messages SET sources = 'not json at all'")
            rows = conn.execute(query, params).fetchall()
            assert not rows, (
                f"the {label} branch voted for a malformed cell:"
                f" {[tuple(r) for r in rows]!r}"
            )
            conn.execute("UPDATE chat_messages SET sources = '[{\"file_id\": 7}]'")
    finally:
        conn.close()

def _assert_legacy_and_form(scan) -> None:
    """The legacy AND-form reader completes with a malformed cell."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE wiki_memory_promotions (memory_id INTEGER, page_id INTEGER)")
        conn.execute("CREATE TABLE wiki_claim_sources (memory_id INTEGER)")
        conn.execute(
            "CREATE TABLE wiki_activity_log (action TEXT, target_type TEXT, target_id INTEGER,"
            " vault_id INTEGER, details_json TEXT)"
        )
        conn.execute("CREATE TABLE wiki_pages (id INTEGER, vault_id INTEGER, markdown TEXT)")
        conn.execute(
            "INSERT INTO wiki_activity_log VALUES ('page_created', 'page', 1, 1,"
            " 'not json at all')"
        )
        statement = _statement_of(scan, LEGACY_AND_STATEMENT)
        rows = conn.execute(statement, (None,) * _placeholders(statement)).fetchall()
        assert rows and not rows[0][0], f"the AND-form reader matched a malformed cell: {rows!r}"
    finally:
        conn.close()

def _assert_wiki_job_filters(scan) -> None:
    """The three outer-CASE Wiki jobs filters, each one on its own.

    Every filter keeps the valid row and rejects the malformed one: the
    malformed row is filtered out by the guard instead of aborting the
    query.  The statement of each filter is the one the census reviewed.
    """
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE jobs (id INTEGER, queue TEXT, status TEXT, payload_json TEXT,"
            " created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO jobs VALUES (1, 'wiki', 'pending',"
            " '{\"vault_id\": 1, \"trigger_type\": \"build\", \"trigger_id\": 42}',"
            " '2026-01-01')"
        )
        conn.execute("INSERT INTO jobs VALUES (2, 'wiki', 'pending', 'not json', '2026-01-01')")
        params = (("wiki", 1), ("wiki", "build"), ("wiki", 42))
        for index, key in enumerate(WIKI_JOB_FILTER_STATEMENTS):
            statement = _statement_of(scan, key)
            sql = statement
            if not sql.lstrip().upper().startswith("SELECT"):
                sql = "SELECT id FROM jobs WHERE queue = ?" + sql
            rows = conn.execute(sql, params[index]).fetchall()
            assert [row[0] for row in rows] == [1], (
                f"the Wiki jobs filter {index + 1} did not keep the valid row and"
                f" reject the malformed one: {rows!r}"
            )
    finally:
        conn.close()

def _assert_old_schema_check_migration() -> None:
    """The real CHECK migration over malformed old-schema values.

    The migration recreates ``wiki_lint_findings`` with the JSON CHECK
    constraints; the two normalisation sites of the census are the ones
    that read the old table's columns while it is rebuilt.  The migration
    runs over a table that holds a malformed value in BOTH constrained
    columns and normalises them, and the migrated schema then rejects a
    malformed value in either column.
    """
    from app.models.database import migrate_add_wiki_lint_findings_json_check

    path = str(_tmp_dir("b1303-old-schema-") / "old.sqlite")
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """
            CREATE TABLE wiki_lint_findings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                finding_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'medium',
                title TEXT NOT NULL,
                details TEXT DEFAULT '',
                related_page_ids_json TEXT DEFAULT '[]',
                related_claim_ids_json TEXT DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'open',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        for title, pages, claims in (
            ("valid", "[1,2,3]", "[10]"),
            ("drifted", "not-json", "{}"),
            ("broken", "definitely {not json", "also not json"),
        ):
            conn.execute(
                "INSERT INTO wiki_lint_findings (vault_id, finding_type, severity, title,"
                " related_page_ids_json, related_claim_ids_json)"
                " VALUES (1, 'orphan', 'low', ?, ?, ?)",
                (title, pages, claims),
            )
        conn.commit()
    finally:
        conn.close()

    migrate_add_wiki_lint_findings_json_check(path)

    conn = sqlite3.connect(path)
    try:
        migrated = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT title, related_page_ids_json, related_claim_ids_json"
                " FROM wiki_lint_findings"
            ).fetchall()
        }
        assert migrated["valid"] == ("[1,2,3]", "[10]"), (
            f"the migration did not preserve the valid row: {migrated!r}"
        )
        assert migrated["drifted"] == ("[]", "[]"), (
            f"the migration did not normalise the drifted row: {migrated!r}"
        )
        assert migrated["broken"] == ("[]", "[]"), (
            f"the migration did not normalise the malformed row: {migrated!r}"
        )
        for column in ("related_page_ids_json", "related_claim_ids_json"):
            with pytest.raises(sqlite3.Error) as rejected:
                conn.execute(
                    "INSERT INTO wiki_lint_findings (vault_id, finding_type, title, "
                    f"{column}) VALUES (1,'orphan','Malformed','not json')"
                )
            assert "malformed JSON" in str(rejected.value), (
                f"unexpected rejection text for {column}: {rejected.value!r}"
            )
            conn.rollback()
    finally:
        conn.close()

# vault, finding_type, title, details, origin, status
_LINT_ROWS = [
    (1, "orphan", "Handbook Notes", '{"subtype":"curator"}', "linter", "open"),
    (1, "orphan", "Ordinary Finding", "{}", "linter", "open"),
]
MALFORMED_LINT_ROW = (1, "orphan", "Broken Finding", "definitely {not json", "linter", "open")

def _seed_lint_rows(conn: sqlite3.Connection, malformed: bool) -> None:
    rows = list(_LINT_ROWS) + ([MALFORMED_LINT_ROW] if malformed else [])
    for vault_id, finding_type, title, details, origin, status in rows:
        conn.execute(
            "INSERT INTO wiki_lint_findings (vault_id, finding_type, title, details, origin, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (vault_id, finding_type, title, details, origin, status, "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
        )
    conn.commit()

def _lint_outcomes(path: str) -> list:
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT id, title, origin, status FROM wiki_lint_findings ORDER BY id").fetchall()
        return [(r[0], r[1], r[2], r[3]) for r in rows]
    finally:
        conn.close()

def _assert_malformed_job_failed(conn, job_id: int, label: str) -> None:
    """The malformed-payload job is failed with the malformed-payload reason
    and its stored payload is byte-identical: fenced off, not repaired.
    """
    state = conn.execute(
        "SELECT status, error, payload_json FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert tuple(state) == ("failed", "malformed_job_payload", "{"), (
        f"{label}: the malformed payload job was not failed: {tuple(state)!r}"
    )

def _assert_fenced_writers(tmp_path, monkeypatch) -> None:
    """The fenced writers never touch a malformed payload.

    The three ``json_set(payload_json, ...)`` families are exempt from the
    census only because the payload is validated before the write (the job
    fails with ``malformed_job_payload``) or because the stamped ids come
    from a predicate that selects valid object payloads only.  Each family
    gets its OWN malformed-payload fixture row - the two reindex/settle
    rows are ``running`` when the function is called, the reverse-sync row
    is ``pending`` - and a no-op settle fails the oracle.
    """
    from app.config import settings
    from app.models.database import run_migrations
    from app.services.background_tasks import BackgroundProcessor
    from app.services.job_lease import ensure_jobs_schema

    db_path = str(tmp_path / "fenced.sqlite")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        ensure_jobs_schema(conn)
        conn.executemany(
            "INSERT INTO jobs (id, queue, payload_json, status, worker_id, attempts)"
            " VALUES (?, ?, '{', ?, ?, 1)",
            [
                (1, "reindex", "running", "owner"),
                (2, "wiki", "pending", None),
                (3, "reindex", "running", "settle-owner"),
                (4, "reindex", "running", "noop-owner"),
            ],
        )
        conn.commit()

        processor = BackgroundProcessor.__new__(BackgroundProcessor)
        processor.processor = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(conn)))
        processor._reindex_embed_all = AsyncMock()
        processor._run_task_processing = AsyncMock()

        # (1) _run_reindex_job_row: the malformed payload fails the job.
        row = conn.execute("SELECT * FROM jobs WHERE id = 1").fetchone()
        asyncio.run(processor._run_reindex_job_row(row, "owner"))
        _assert_malformed_job_failed(conn, 1, "_run_reindex_job_row")
        processor._reindex_embed_all.assert_not_awaited()

        # (2) _settle_stalled_reindex: its OWN running malformed job (3).
        monkeypatch.setattr(settings, "jobs_stall_timeout_seconds", 5.0)
        asyncio.run(processor._settle_stalled_reindex(3, "settle-owner"))
        _assert_malformed_job_failed(conn, 3, "_settle_stalled_reindex")

        # (2b) Negative control: a no-op settle does NOT satisfy the oracle.
        async def _noop_settle(job_id: int, worker_id: str) -> None:
            return None

        asyncio.run(_noop_settle(4, "noop-owner"))
        with pytest.raises(AssertionError):
            _assert_malformed_job_failed(conn, 4, "no-op settle")

        # (3) _reverse_sync_disabled_queues: the malformed row is not copied.
        monkeypatch.setattr(settings, "wiki_kms_job_lease_enabled", False)
        processor._reverse_sync_disabled_queues()
        state = conn.execute("SELECT payload_json, status FROM jobs WHERE id = 2").fetchone()
        copied = conn.execute("SELECT COUNT(*) FROM wiki_compile_jobs").fetchone()[0]
        assert tuple(state) == ("{", "pending"), (
            f"the malformed row was rewritten by the reverse sync: {tuple(state)!r}"
        )
        assert copied == 0, "the malformed row was copied into the legacy table"
    finally:
        conn.close()

def test_b1303_ac02(monkeypatch):
    """AC2 - the census rules on the JSON consumers it reaches in the admitted
    source shapes; the migration path and the fenced writers run on their own.

    The census walks every module under ``backend/app`` and finds, in the
    admitted source shapes, every JSON-function call occurrence twice: once
    with an AST walk over the statically recoverable string expressions (each
    occurrence on its own, with its file, line and column) and once with a
    raw-text scan of the literals (a different front end).  Six construction
    classes never reach it at all; they are stated below, where the residual
    is documented.  The two inventories must agree
    occurrence by occurrence; a difference fails with a diagnostic, and the
    totals are generated from this run.  Both inventories scan the MASKED
    text, so a JSON-looking text inside the SQL's own quoted text or inside
    a SQL comment is not a call site.

    An occurrence is ruled on mechanically:

    * the WHOLE argument is one bound parameter or one literal: not
      applicable - a composite expression that begins with one is not;
    * the WHOLE argument is ``CASE WHEN json_valid(X) THEN X END``, or that
      shape with an ``ELSE`` whose operand is exactly ``NULL`` or a string
      literal whose text is well-formed JSON: guarded;
    * the call sits in the THEN branch of a CASE branch whose WHEN
      condition is exactly ``json_valid(<the same column>)`` and no other
      branch of that CASE reads the column: guarded;
    * the call sits inside a CHECK clause whose WHOLE predicate is exactly
      ``json_valid(<column>)`` or ``json_type(<column>) = '<literal>'`` for
      the same column: guarded - the same-statement CHECK guarantee;
    * a named exception: exempt;
    * everything else: a violation.

    Nothing is inferred from the schema, from an alias or from a substring,
    and an occurrence the census cannot classify is reported.

    WHAT THIS DOES NOT ESTABLISH.  The census reads the source shapes it
    admits - a literal, an f-string, a concatenation, a name bound to such a
    shape in a scope the census can read, a ``''.join([...])`` list, an
    augmented assignment of such a shape - and nothing else.  A statement
    whose text is produced at run time by a transformation of a literal, by
    tuple unpacking, by a ``match``/``case`` rebinding, by a conditional
    ``+=``, by an unshadowed comprehension target or by a conditional
    expression never reaches a disposition: the census neither reports nor
    clears it, and it does not enumerate consumers.  The six classes are
    recorded as KNOWN BLIND controls below; each executes and raises
    SQLite's ``malformed JSON`` while the census reports exactly what it
    reports today.

    The reviewed occurrences that are not canonical are named exceptions.
    Each one is bound to the PLACE of the occurrence - the file, the
    identity of the outermost enclosing function (its qualified name,
    with an ordinal where one file defines that name twice, never the
    bare name), the column and the call - and to the statement it sits
    in, by the digest of the tokenized, masked statement, and to the
    number of times that statement must occur in that function.  The
    place carries no line: a statement that moves inside its function
    keeps its exception, so a merge that shifts it does not turn this
    check red, and two distinct outermost functions with one name are
    two places, so an exception for the first of them never exempts the
    second.  A same-count substitution, an edited
    predicate or an edited literal changes the digest, and a copy of the
    statement changes the count, so the exception goes stale and the
    census reports the site again; a statement that moves to another
    outermost function, or to another file, finds no exception and is a violation
    again, with two stated limits, both accepted by the maintainer: a statement moved into, out of or between
    nested functions of one outermost function keeps its place, and where one
    file already defines a qualified name more than once, the ordinal
    that separates them is a position, so a reorder of those definitions
    together with a move of the statement into the one that takes its
    ordinal keeps the exception.  Every one of them carries its own
    behavioural evidence: a malformed insert into a CHECK-constrained
    column is rejected while a valid one is accepted, the real CHECK
    migration normalises a malformed old-schema value in both constrained
    columns, the object-typed feedback branch is exercised in both query
    variants with an object, a non-object and a malformed inner value, the
    legacy AND-form reader completes with a malformed cell, the three
    outer-CASE Wiki jobs filters keep the valid row and reject the malformed
    one, and the fenced writers never touch a malformed payload.

    RED at base, GREEN after the fix.
    """
    from app.models.database import migrate_wiki_lint_findings_legacy_backfill

    root = next(p for p in Path(__file__).resolve().parents if (p / "backend" / "app").is_dir())

    # The rule engine is pinned by in-file controls: every adverse family
    # and its legitimate counterpart.
    _assert_census_controls()
    _assert_known_blind()
    _assert_transformed_spelling_is_not_a_site()
    # What a named exception tolerates, and what it does not: a line that
    # moves above the occurrence, a copy of the statement, a move to
    # another function and an edited literal.
    _assert_movement_controls()
    # What the place separates: two distinct outermost functions with one
    # name - the same method name on two classes, one name defined twice
    # at module level - are two places, so an exception for the first
    # never exempts the second.
    _assert_same_named_methods_are_two_places()
    _assert_same_named_definitions_are_two_places()
    _assert_named_exceptions_exist()

    # The census: two independent inventories of every JSON-function call
    # occurrence in the admitted source shapes, reconciled by location.
    scan = b1303_census.scan_tree(root)
    discovery_keys = [(s.file, s.line, s.column, s.call) for s in scan.discovery]
    independent_keys = [(s.file, s.line, s.column, s.call) for s in scan.independent]
    duplicates = sorted({key for key in discovery_keys if discovery_keys.count(key) > 1})
    assert not duplicates, (
        "the census found the same occurrence twice: the occurrence is reachable"
        " through two resolved expressions (a fragment and the statement that"
        " consumes it), so the two inventories cannot pair it one-to-one:"
        f" {duplicates!r}"
    )
    assert sorted(discovery_keys) == sorted(independent_keys), (
        "the census and the independent inventory disagree about the JSON call sites:\n"
        "  only in the census:\n"
        + "\n".join(f"    {key}" for key in sorted(set(discovery_keys) - set(independent_keys)))
        + "\n  only in the independent inventory:\n"
        + "\n".join(f"    {key}" for key in sorted(set(independent_keys) - set(discovery_keys)))
    )
    # The totals are generated from this run; none of them is carried forward.
    assert discovery_keys, "the census found no JSON call occurrence at all"
    assert len(discovery_keys) > 100, f"the census found only {len(discovery_keys)} occurrences"

    ctx = _census_context()
    dispositions = b1303_census.dispositions(scan, ctx)

    # An occurrence the census cannot classify is a failure, not a pass.
    unresolved = [d for d in dispositions if d.kind == "unresolved"]
    assert not unresolved, "unresolved persisted-column JSON consumer(s):\n" + "\n".join(
        f"  {d.site.file}:{d.site.line} [{d.site.function}]: {d.reason}\n"
        "    Fix: use an accepted json_valid CASE guard or JSON CHECK, or add a reasoned entry to NAMED_EXCEPTIONS."
        for d in unresolved
    )
    # A named exception that no longer matches its occurrence is stale.
    stale = [d for d in dispositions if d.kind == "stale"]
    assert not stale, "stale named exception(s):\n" + "\n".join(
        f"  {d.site.file}:{d.site.line} [{d.site.function}]: {d.reason}" for d in stale
    )
    # Every named exception must still name the occurrences it names, and
    # no more: the exempt occurrences are counted per place, and the count
    # each exception names is the number of its occurrences.
    exempt: dict = {}
    for d in dispositions:
        if d.kind == "exempt":
            place = b1303_census.exception_key(d.site)
            exempt[place] = exempt.get(place, 0) + 1
    expected: dict = {}
    for key, spec in ctx.exceptions.items():
        place = tuple(key[:4])
        expected[place] = expected.get(place, 0) + spec.get("count", 1)
    for place, count in sorted(expected.items()):
        assert exempt.get(place, 0) == count, (
            f"the named exception(s) at {place!r} matched {exempt.get(place, 0)}"
            f" occurrence(s) where they name {count}; a moved, substituted,"
            " edited or duplicated occurrence is not exempt"
        )
    assert len(exempt) == len(expected), (
        f"the census exempted {len(exempt)} place(s) but {len(expected)} were named"
    )

    # The behavioural evidence of the named exceptions.
    _assert_fenced_writers(_tmp_dir("b1303-fenced-"), monkeypatch)
    _assert_feedback_branches()
    _assert_legacy_and_form(scan)
    _assert_wiki_job_filters(scan)
    _assert_old_schema_check_migration()

    # The migration path, exercised on its own: the real backfill runs over
    # a database that holds a malformed ``details`` cell beside valid rows.
    # The valid row's title does not start with ``Curator ``, so only the
    # JSON arm of the migration can relabel it.
    clean_path, broken_path = _new_db("ac02-mig-clean"), _new_db("ac02-mig-broken")
    for path, malformed in ((clean_path, False), (broken_path, True)):
        conn = _connect(path)
        _seed_lint_rows(conn, malformed)
        conn.close()
    migrate_wiki_lint_findings_legacy_backfill(clean_path)
    migrate_wiki_lint_findings_legacy_backfill(broken_path)
    clean_outcomes = _lint_outcomes(clean_path)
    broken_outcomes = _lint_outcomes(broken_path)
    assert broken_outcomes[: len(clean_outcomes)] == clean_outcomes, f"the malformed details cell changed the migration outcome of the valid rows: clean={clean_outcomes!r} malformed={broken_outcomes!r}"
    assert clean_outcomes[0][2] == "curator", f"the JSON arm of the migration did not relabel the valid row: {clean_outcomes!r}"
    assert clean_outcomes[1][2] == "linter", f"an unrelated legacy row was relabelled: {clean_outcomes!r}"
    assert broken_outcomes[-1][2] == "linter", f"the malformed details row was relabelled by the migration: {broken_outcomes!r}"

    # The production census: every persisted-column JSON parser input the
    # census reaches must be guarded.
    violations = [
        f"{d.site.file}:{d.site.line} [{d.site.function}]: {d.reason}\n"
        "    Fix: use an accepted json_valid CASE guard or JSON CHECK, or add a reasoned entry to NAMED_EXCEPTIONS."
        for d in dispositions
        if d.kind == "violation"
    ]
    assert not violations, "unguarded persisted-column JSON parser input(s):\n" + "\n".join(
        f"  {item}" for item in violations
    )

def test_b1303_ac03():
    """AC3 - reopening the database preserves visibility, order and identity.

    The affected database is closed and reopened with a fresh connection (and
    the retrieval runs through the public ``retrieve()`` path).  The unaffected
    entries and aliases keep their visibility, their sort order and their
    retrieval identities - the ids and the W1, W2, ... labels - and the
    malformed rows are still there, byte-identical.
    """
    from app.services.kms_store import KMSStore
    from app.services.wiki_retrieval import WikiRetrievalService

    clean_path, broken_path, clean, broken, written = _two_dbs("ac03")
    try:
        clean.close()
        broken.close()
        if not written:
            # The fixture is schema-enforced: nothing to isolate.
            _record_schema_rejection(broken_path)
            return
        # Reopened with fresh connections.
        clean, broken = _connect(clean_path), _connect(broken_path)
        clean_store, broken_store = KMSStore(clean), KMSStore(broken)
        clean_service = WikiRetrievalService(pool=_Pool(clean_path, reopen=True))
        broken_service = WikiRetrievalService(pool=_Pool(broken_path, reopen=True))
        _assert_tagged_oracle(clean_store, "reopened clean vault")
        clean_outcomes = _outcomes(clean_store, clean_service, clean)
        broken_outcomes = _outcomes(broken_store, broken_service, broken)
        _compare_outcomes(clean_outcomes, broken_outcomes, "reopening the database changed what the unaffected rows show")
        _assert_tagged_oracle(broken_store, "reopened malformed vault")
        # The retrieval identities survive the reopen: same ids, same W-labels.
        clean_labels = [ev[0] for ev in clean_outcomes["wiki.retrieve"][1]]
        broken_labels = [ev[0] for ev in broken_outcomes["wiki.retrieve"][1]]
        assert clean_labels, "the retrieval fixture produced no evidence at all"
        assert clean_labels == [f"W{i}" for i in range(1, len(clean_labels) + 1)], f"unexpected retrieval labels: {clean_labels!r}"
        assert broken_labels == clean_labels, f"the retrieval identities changed: clean={clean_labels!r} malformed={broken_labels!r}"
        # The malformed rows are still present, byte-identical.
        kms_rows = broken.execute("SELECT slug, tags_json FROM kms_entries WHERE slug IN ('broken-tags','other-broken') ORDER BY slug").fetchall()
        assert [(r[0], r[1]) for r in kms_rows] == [("broken-tags", "not json at all"), ("other-broken", "also not json")], f"the malformed KMS rows were rewritten or dropped: {kms_rows!r}"
        wiki_rows = broken.execute("SELECT canonical_name, aliases_json FROM wiki_entities WHERE canonical_name = 'Broken Entity'").fetchall()
        assert [(r[0], r[1]) for r in wiki_rows] == [("Broken Entity", "definitely {not json")], f"the malformed Wiki row was rewritten or dropped: {wiki_rows!r}"
        assert broken.execute("SELECT COUNT(*) FROM kms_entries").fetchone()[0] == clean.execute("SELECT COUNT(*) FROM kms_entries").fetchone()[0] + 2, "rows were silently discarded"
    finally:
        clean.close()
        broken.close()
