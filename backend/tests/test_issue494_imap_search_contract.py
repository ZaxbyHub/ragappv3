"""
Issue #494 acceptance checks — AC20 (EMAIL-003) and AC21 (EMAIL-004): the
IMAP SEARCH call is issued with a positional None and the unseen-count
helper compares aioimaplib result objects to strings.

Root causes (verified at base a543361, aioimaplib 2.0.1):
- AC20: email_service.py ``_poll_once`` and routes/email.py
  ``_get_unseen_count`` both call ``imap_client.search(None, 'UNSEEN')``.
  aioimaplib 2.0.1's signature is
  ``search(self, *criteria, charset: Optional[str] = 'utf-8')`` and its
  protocol serializes ``('CHARSET', charset) + criteria`` when charset is
  not None — so the production call transmits the wire line
  ``<tag> SEARCH CHARSET utf-8  UNSEEN`` (the None criterion is str-joined
  as an EMPTY criterion, producing a double space) instead of the intended
  ``<tag> SEARCH UNSEEN`` (charset=None + criteria UNSEEN only).
- AC21: routes/email.py ``_get_unseen_count`` compares the select() result
  (an ``aioimaplib.Response`` namedtuple) directly to the string 'OK'
  (``result = await imap_client.select(...)`` with no unpacking), so the
  count is always -1 even when select succeeds. The greeting check shares
  AC18's bug (wait_hello_from_server() returns None on success).

Checks:
- AC20 (one node, both call sites + wire bytes): the production call must
  invoke the client with criteria ('UNSEEN',) and charset=None, at BOTH
  ``email_service._poll_once`` and ``routes._get_unseen_count``; the
  recorded args are then serialized through the REAL aioimaplib protocol
  (``IMAP4ClientProtocol.search`` with a capture stand-in for execute) and
  the wire lines must be ``<tag> UID SEARCH UNSEEN`` for polling and
  ``<tag> SEARCH UNSEEN`` for the status count.
- AC21: with real-shaped ``Response('OK', ...)`` results for
  greeting/login/select and ``Response('OK', [b'1 2 3'])`` for search,
  ``_get_unseen_count`` must return 3.
"""

import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

# Add parent directory to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# Stub missing optional dependencies (mirrors the other backend test files)
try:
    import lancedb  # noqa: F401
except ImportError:
    import types
    sys.modules['lancedb'] = types.ModuleType('lancedb')

try:
    import pyarrow  # noqa: F401
except ImportError:
    import types
    sys.modules['pyarrow'] = types.ModuleType('pyarrow')

try:
    from unstructured.partition.auto import partition  # noqa: F401
except ImportError:
    import types
    _unstructured = types.ModuleType('unstructured')
    _unstructured.__path__ = []
    _unstructured.partition = types.ModuleType('unstructured.partition')
    _unstructured.partition.__path__ = []
    _unstructured.partition.auto = types.ModuleType('unstructured.partition.auto')
    _unstructured.partition.auto.partition = lambda *args, **kwargs: []
    sys.modules['unstructured'] = _unstructured
    sys.modules['unstructured.partition'] = _unstructured.partition
    sys.modules['unstructured.partition.auto'] = _unstructured.partition.auto

import aioimaplib  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from app.config import Settings  # noqa: E402
from app.models.database import SQLiteConnectionPool  # noqa: E402
from app.services.background_tasks import BackgroundProcessor  # noqa: E402
from app.services.document_processor import DocumentProcessingError  # noqa: E402
from app.services.email_service import EmailIngestionService  # noqa: E402
from app.services.upload_path import UploadPathProvider  # noqa: E402


class RecordingIMAPClient:
    """Fake IMAP client mirroring installed aioimaplib 2.0.1 contracts.

    Greeting returns None on success; login/select/logout/search return real
    ``aioimaplib.Response`` namedtuples; search records its invocation.
    """

    def __init__(self, search_lines=(b"",)):
        self.search_lines = list(search_lines)
        self.search_calls = []
        self.uid_search_calls = []
        self.login_called = False
        self.selected_mailbox = None
        self.logged_out = False

    async def wait_hello_from_server(self):
        return None  # installed aioimaplib 2.0.1 success contract

    async def login(self, username, password):
        self.login_called = True
        return aioimaplib.Response("OK", [b"LOGIN completed"])

    async def select(self, mailbox):
        self.selected_mailbox = mailbox
        return aioimaplib.Response("OK", [b"1 EXISTS"])

    async def search(self, *args, **kwargs):
        self.search_calls.append((args, kwargs))
        return aioimaplib.Response("OK", self.search_lines)

    async def uid_search(self, *args, **kwargs):
        self.uid_search_calls.append((args, kwargs))
        return aioimaplib.Response("OK", self.search_lines)

    async def logout(self):
        self.logged_out = True
        return aioimaplib.Response("OK", [b"BYE"])


class _EmailHarness(unittest.IsolatedAsyncioTestCase):
    """Shared setUp: real service + temp DB."""

    def _make_service(self):
        self.temp_dir = tempfile.mkdtemp()
        self.settings = Settings()
        self.settings.imap_enabled = True
        self.settings.imap_host = "test.example.com"
        self.settings.imap_port = 993
        self.settings.imap_username = "test@example.com"
        self.settings.imap_password = SecretStr("password123")
        self.settings.imap_mailbox = "INBOX"
        self.settings.data_dir = Path(self.temp_dir)
        self.settings.uploads_dir.mkdir(parents=True, exist_ok=True)

        db_path = os.path.join(self.temp_dir, "test.db")
        from app.models.database import init_db
        init_db(db_path)
        self.pool = SQLiteConnectionPool(db_path, max_size=2)
        self.service = EmailIngestionService(self.settings, self.pool, AsyncMock())

    def _teardown_service(self):
        self.pool.close_all()
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class TestSearchCommandContract(_EmailHarness):
    """AC20 — DISCRIMINATING: SEARCH must be criteria-only with charset=None."""

    async def test_ac20_search_invoked_as_criteria_only_charset_none(self):
        """Both SEARCH variants must send only the UNSEEN criterion."""
        self._make_service()
        try:
            # ── Call site 1: EmailIngestionService._poll_once ─────────────
            service_fake = RecordingIMAPClient()
            with patch.object(
                self.service, "_connect_with_backoff",
                AsyncMock(return_value=service_fake),
            ):
                await self.service._poll_once()
            service_call = (
                service_fake.uid_search_calls[0]
                if service_fake.uid_search_calls else None
            )

            # ── Call site 2: routes/email.py _get_unseen_count ────────────
            from app.api.routes.email import _get_unseen_count

            routes_fake = RecordingIMAPClient()
            with patch.object(aioimaplib, "IMAP4_SSL",
                              return_value=routes_fake), \
                 patch.object(aioimaplib, "IMAP4",
                              return_value=routes_fake):
                await _get_unseen_count(self.service)
            routes_call = (
                routes_fake.search_calls[0]
                if routes_fake.search_calls else None
            )

            print("AC20 CHECK: FAIL")
            for label, call in (
                ("email_service._poll_once", service_call),
                ("routes.email._get_unseen_count", routes_call),
            ):
                self.assertIsNotNone(
                    call,
                    f"{label} never issued a SEARCH command — check the "
                    f"greeting/select handling on the same path",
                )
                args, kwargs = call
                self.assertEqual(
                    args,
                    ("UNSEEN",),
                    f"{label} must issue SEARCH with criteria ('UNSEEN',) "
                    f"only — a positional None becomes an empty criterion "
                    f"on the wire. Recorded args: {args!r}",
                )
                self.assertIs(
                    kwargs.get("charset", "MISSING"),
                    None,
                    f"{label} must pass charset=None (the library default "
                    f"'utf-8' adds 'CHARSET utf-8' to the wire command). "
                    f"Recorded kwargs: {kwargs!r}",
                )

            # ── Wire serialization via the REAL aioimaplib protocol ──────
            await self._assert_wire_line_is_criteria_only(service_call, by_uid=True)
            await self._assert_wire_line_is_criteria_only(routes_call, by_uid=False)
        finally:
            self._teardown_service()

    async def _assert_wire_line_is_criteria_only(self, call, *, by_uid):
        """Serialize the recorded production args with the real protocol.

        ``IMAP4ClientProtocol.search`` builds the Command exactly as the
        library does and ``execute`` sends ``str(command)``; a capture
        stand-in for execute records the Command without a server. This is
        the exact wire line the production call produces.
        """
        args, kwargs = call
        charset = kwargs.get("charset", "utf-8")  # library default
        loop = asyncio.get_running_loop()
        protocol = aioimaplib.IMAP4ClientProtocol(loop)
        captured = []

        async def capture_execute(command, scrub=None):
            captured.append(command)
            return aioimaplib.Response("OK", [b""])

        protocol.execute = capture_execute
        await protocol.search(*args, charset=charset, by_uid=by_uid)

        command = captured[0]
        wire_line = str(command)
        expected = "UID SEARCH UNSEEN" if by_uid else "SEARCH UNSEEN"
        self.assertEqual(
            wire_line,
            f"{command.tag} {expected}",
            f"the real aioimaplib serialization of the production call "
            f"must be '<tag> {expected}'; got {wire_line!r} "
            f"(a positional None criterion or a non-None charset corrupts "
            f"the command)",
        )


class TestUnseenCountWithRealResponses(_EmailHarness):
    """AC21 — DISCRIMINATING: unseen count with real-shaped responses."""

    async def test_ac21_unseen_count_returns_uid_count(self):
        """Response('OK', [b'1 2 3']) for search must yield an unseen count
        of 3.

        At the pre-fix base _get_unseen_count returns -1 (greeting None is
        compared to 'OK'; the select() Response is compared to 'OK' without
        unpacking).
        """
        self._make_service()
        try:
            from app.api.routes.email import _get_unseen_count

            fake = RecordingIMAPClient(search_lines=[b"1 2 3"])
            with patch.object(aioimaplib, "IMAP4_SSL", return_value=fake), \
                 patch.object(aioimaplib, "IMAP4", return_value=fake):
                count = await _get_unseen_count(self.service)

            print("AC21 CHECK: FAIL")
            self.assertEqual(
                count,
                3,
                f"_get_unseen_count must count the UIDs (3) from a real-shaped "
                f"aioimaplib Response; got {count!r} (Response objects are "
                f"compared to the string 'OK' instead of being unpacked / "
                f"checked via .result)",
            )
            self.assertTrue(fake.logged_out, "client must be logged out")
        finally:
            self._teardown_service()


class TestLogoutAbortFailurePath(_EmailHarness):
    """#745 AC6 (T1-01-K-14): a fake whose greeting times out AND whose
    logout() raises ``aioimaplib.Abort`` — the real aioimaplib failure
    shape when the connection never reached NONAUTH (locked 2.0.3 raises
    ``Abort("command LOGOUT illegal in state STARTED")``; wheel-verified).
    The status helper returns -1 when the connection fails, even if logout aborts.
    """
    async def test_unseen_count_returns_minus_one_when_logout_aborts(self):
        self._make_service()
        try:
            from app.api.routes.email import _get_unseen_count

            # The greeting leg raises TimeoutError (the realistic failed-
            # connection entry into the except clause); the finally logout
            # then raises Abort — the exact #797 AC4 probe shape.
            class GreetingTimeoutLogoutAbortClient:
                async def wait_hello_from_server(self):
                    raise asyncio.TimeoutError("greeting timed out")

                async def logout(self):
                    raise aioimaplib.Abort(
                        "command LOGOUT illegal in state STARTED"
                    )

            fake = GreetingTimeoutLogoutAbortClient()
            fake.protocol = SimpleNamespace(transport=Mock())
            with (
                patch.object(aioimaplib, "IMAP4_SSL", return_value=fake),
                patch.object(aioimaplib, "IMAP4", return_value=fake),
            ):
                outcome = await _get_unseen_count(self.service)
            self.assertEqual(outcome, -1)
            fake.protocol.transport.close.assert_called_once_with()
        finally:
            self._teardown_service()


class TestConnectionAttemptCleanup(_EmailHarness):
    async def test_greeting_failure_closes_transport_before_retry(self):
        self._make_service()
        try:
            failed = RecordingIMAPClient()
            failed.protocol = SimpleNamespace(transport=Mock())
            failed.wait_hello_from_server = AsyncMock(side_effect=TimeoutError)
            succeeded = RecordingIMAPClient()

            def open_connection(*args, **kwargs):
                if not failed.wait_hello_from_server.await_count:
                    return failed
                failed.protocol.transport.close.assert_called_once_with()
                return succeeded

            async def elapsed_backoff(awaitable, timeout):
                awaitable.close()
                raise TimeoutError

            with (
                patch.object(aioimaplib, "IMAP4_SSL", side_effect=open_connection),
                patch("app.services.email_service.asyncio.wait_for", side_effect=elapsed_backoff),
            ):
                self.assertIs(await self.service._connect_with_backoff(), succeeded)
                self.assertTrue(succeeded.login_called)
        finally:
            self._teardown_service()

    async def test_cancellation_cancels_pending_client_setup(self):
        self._make_service()
        client_setup = asyncio.create_task(asyncio.Event().wait())
        try:
            client = RecordingIMAPClient()
            client._client_task = client_setup
            client.protocol = SimpleNamespace(transport=Mock())
            greeting_started = asyncio.Event()

            async def wait_without_greeting():
                greeting_started.set()
                await asyncio.Event().wait()

            client.wait_hello_from_server = wait_without_greeting
            with patch.object(aioimaplib, "IMAP4_SSL", return_value=client):
                poller = asyncio.create_task(self.service._connect_with_backoff())
                try:
                    await asyncio.wait_for(greeting_started.wait(), 1)
                finally:
                    poller.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(poller, 1)
            self.assertTrue(client_setup.cancelled())
            client.protocol.transport.close.assert_called_once_with()
        finally:
            client_setup.cancel()
            await asyncio.gather(client_setup, return_exceptions=True)
            self._teardown_service()


class EmailUIDClient(RecordingIMAPClient):
    def __init__(self, subject="[Test Vault] Filing"):
        super().__init__()
        msg = EmailMessage()
        msg["Subject"] = subject
        msg.set_content("A document")
        msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="report.pdf")
        self.raw = msg.as_bytes()
        self.stores = []

    async def uid(self, command, uid, *args):
        if command == "STORE":
            self.stores.append((uid, *args))
            return aioimaplib.Response("OK", [b"STORE completed"])
        if command != "FETCH":
            raise AssertionError(command)
        if args == ("(RFC822.SIZE)",):
            return aioimaplib.Response("OK", [f"1 FETCH (UID {uid} RFC822.SIZE {len(self.raw)})".encode()])
        if args == ("(BODY.PEEK[])",):
            return aioimaplib.Response(
                "OK", [f"1 FETCH (UID {uid} BODY[] {{{len(self.raw)}}}".encode(), self.raw, b")"]
            )
        raise AssertionError(args)


class TestEmailPollDispositions(_EmailHarness):
    def setUp(self):
        self._make_service()
        self.addCleanup(self._teardown_service)

    async def test_policy_rejects_are_acknowledged_without_queueing(self):
        for subject in ("No tag", "[Missing Vault] Filing"):
            with self.subTest(subject=subject):
                client = EmailUIDClient(subject)
                with self.assertRaises(ValueError):
                    await self.service._process_email(client, "71")
                self.assertEqual(client.stores, [("71", "+FLAGS", "\\Seen")])
        self.service.background_processor.enqueue.assert_not_awaited()

    async def test_database_failure_does_not_acknowledge_mail(self):
        client = EmailUIDClient()
        self.service._resolve_vault_id = AsyncMock(side_effect=sqlite3.OperationalError("busy"))
        with self.assertRaises(sqlite3.OperationalError):
            await self.service._process_email(client, "71")
        self.assertEqual(client.stores, [])
        self.service.background_processor.enqueue.assert_not_awaited()

    async def test_permanent_auth_failure_stops_polling_after_one_attempt(self):
        client = RecordingIMAPClient()
        client.login = AsyncMock(return_value=aioimaplib.Response("NO", [b"Rejected"]))
        self.service._running = True
        with patch.object(aioimaplib, "IMAP4_SSL", return_value=client) as connect:
            await asyncio.wait_for(self.service._polling_loop(), timeout=1)
        self.assertFalse(self.service._running)
        connect.assert_called_once()
        client.login.assert_awaited_once()

    async def test_transport_timeout_stops_processing_the_current_uid_list(self):
        client = RecordingIMAPClient(search_lines=[b"71 72"])
        self.service._connect_with_backoff = AsyncMock(return_value=client)
        self.service._process_email = AsyncMock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            await self.service._poll_once()
        self.service._process_email.assert_awaited_once_with(client, "71")
        self.assertTrue(client.logged_out)

    async def test_active_maintenance_leaves_mail_unread_without_publishing(self):
        client = EmailUIDClient()
        processor = BackgroundProcessor.__new__(BackgroundProcessor)
        processor.maintenance_service = SimpleNamespace(
            get_flag_cached=lambda: SimpleNamespace(enabled=True)
        )
        processor.enqueue = AsyncMock(side_effect=DocumentProcessingError("Maintenance mode"))
        self.service.background_processor = processor
        self.service._resolve_vault_id = AsyncMock(return_value=1)
        uploads = Path(self.temp_dir) / "mail-test"
        with patch.object(UploadPathProvider, "get_upload_dir", return_value=uploads):
            with self.assertRaises(DocumentProcessingError):
                await self.service._process_email(client, "71")
        self.assertFalse(uploads.exists())
        processor.enqueue.assert_not_awaited()
        self.assertEqual(client.stores, [])

    async def test_maintenance_transition_retains_already_published_file(self):
        client = EmailUIDClient()
        processor = BackgroundProcessor.__new__(BackgroundProcessor)
        processor.maintenance_service = SimpleNamespace(
            get_flag_cached=Mock(side_effect=[SimpleNamespace(enabled=False), SimpleNamespace(enabled=True)])
        )

        self.service.background_processor = processor
        self.service._resolve_vault_id = AsyncMock(return_value=1)
        uploads = Path(self.temp_dir) / "mail-test"
        with patch.object(UploadPathProvider, "get_upload_dir", return_value=uploads):
            with self.assertRaises(DocumentProcessingError):
                await self.service._process_email(client, "71")
        self.assertEqual([path.read_bytes() for path in uploads.iterdir()], [b"%PDF"])
        self.assertEqual(client.stores, [])


class TestUIDAcknowledgementTimeout(_EmailHarness):
    async def test_silent_uid_store_times_out_without_retrying_the_connection(self):
        self._make_service()
        try:
            async def no_response(*args):
                await asyncio.Event().wait()

            client = type("SilentIMAPClient", (), {})()
            client.uid = AsyncMock(side_effect=no_response)

            async def check_acknowledgement():
                with self.assertRaises(TimeoutError):
                    await self.service._mark_seen(client, "71")

            # A missing command deadline would trip the outer watchdog instead
            # of returning from the inner assertion.
            with patch("app.services.email_service._IMAP_COMMAND_TIMEOUT", 0, create=True):
                await asyncio.wait_for(check_acknowledgement(), timeout=1)
            client.uid.assert_awaited_once_with("STORE", "71", "+FLAGS", "\\Seen")
        finally:
            self._teardown_service()


if __name__ == "__main__":
    unittest.main()
