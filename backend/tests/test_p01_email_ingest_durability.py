"""Acceptance checks for email ingestion fidelity, issue #797."""

import asyncio
import errno
import logging
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import SecretStr

from app.config import Settings
from app.services.email_service import EmailIngestionService


class Response:
    def __init__(self, result="OK", lines=()):
        self.result = result
        self.lines = list(lines)


class SeenIMAP:
    """Small RFC3501-aware fake: only a body fetch or STORE marks Seen."""

    def __init__(self, raw=b"", *, uid="1"):
        self.raw = raw
        self.unseen_uid = uid
        self.seen = {uid: False}
        self.stores = []
        self.events = []
        self.store_results = []

    async def uid_search(self, criteria, charset=None):
        self.events.append(("UID SEARCH", criteria, charset))
        return Response(lines=[self.unseen_uid.encode()])

    async def uid(self, command, uid, *args):
        self.events.append(("UID", command, uid, *args))
        if command == "FETCH":
            return await self.fetch(uid, args[0])
        if command == "STORE":
            return await self.store(uid, *args)
        raise AssertionError(f"unexpected UID command: {command}")

    async def fetch(self, uid, items):
        self.events.append(("FETCH", uid, items))
        if "RFC822.SIZE" in items:
            return Response(lines=[f"{uid} FETCH (RFC822.SIZE {len(self.raw)})".encode()])
        if "RFC822" in items or "BODY[" in items or "BODY.PEEK[" in items:
            if "PEEK" not in items:
                self.seen[uid] = True
            return Response(lines=[f"{uid} FETCH (RFC822 {{{len(self.raw)}}}".encode(), self.raw, b")", b"a1 OK"])
        return Response(lines=[])

    async def store(self, uid, *args):
        self.stores.append((uid, args))
        result = self.store_results.pop(0) if self.store_results else "OK"
        if result == "OK" and "+FLAGS" in args and "\\Seen" in args:
            self.seen[uid] = True
        return Response(result=result, lines=[b"STORE completed"] if result == "OK" else [b"STORE rejected"])

    async def logout(self):
        return Response()


class Processor:
    def __init__(self, failure=None):
        self.items = []
        self.failure = failure

    async def check_enqueue_maintenance(self):
        pass

    async def enqueue(self, **item):
        if self.failure:
            raise self.failure
        self.items.append(item)
        if hasattr(self, "event_sink"):
            self.event_sink.append(("ENQUEUE", item.get("vault_id")))
        return True


class EmailIngestDurabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings()
        self.settings.data_dir = Path(self.temp.name)
        self.settings.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.settings.imap_enabled = True
        self.settings.imap_username = "test@example.com"
        self.settings.imap_password = SecretStr("test-password")
        self.settings.imap_poll_interval = 0
        self.processor = Processor()
        self.service = EmailIngestionService(self.settings, None, self.processor)
        provider = type("TempUploadProvider", (), {
            "get_upload_dir": lambda _self, vault_id: Path(self.temp.name) / "uploads" / str(vault_id)
        })
        self._upload_provider_patch = patch("app.services.email_service.UploadPathProvider", provider)
        self._upload_provider_patch.start()

    def tearDown(self):
        self._upload_provider_patch.stop()
        self.temp.cleanup()

    def message(self, *, subject="[Vault1] Filing", sender="alice.sender@example.com"):
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg.set_content("Plain text body")
        return msg

    async def test_ac1_queue_failure_leaves_message_unseen(self):
        msg = self.message()
        msg.add_attachment(b"%PDF-1.7 sample", maintype="application", subtype="pdf", filename="report.pdf")
        fake = SeenIMAP(msg.as_bytes())
        self.processor.failure = OSError("queue unavailable")
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=1)
        with self.assertRaises(OSError):
            await self.service._process_email(fake, "1")
        self.assertFalse(fake.seen["1"])

    async def _run_polling_failure(self):
        self.service._running = True
        self.service._stop_event.clear()
        calls = 0
        original = self.service._poll_once

        async def counted_poll():
            nonlocal calls
            calls += 1
            try:
                await original()
            finally:
                if calls == 2:
                    self.service._stop_event.set()

        self.service._poll_once = counted_poll

        async def immediate_timeout(awaitable, timeout):
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise asyncio.TimeoutError()

        with patch("app.services.email_service.asyncio.wait_for", side_effect=immediate_timeout):
            await self.service._polling_loop()
        return calls

    async def test_ac2_connection_give_up_does_not_stop_polling(self):
        with patch("app.services.email_service.aioimaplib.IMAP4_SSL", side_effect=OSError("offline")):
            calls = await self._run_polling_failure()
        self.assertEqual(calls, 2)

    async def test_ac3_attachment_write_failure_does_not_stop_polling(self):
        msg = self.message()
        msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="report.pdf")
        fake = SeenIMAP(msg.as_bytes())
        async def connected():
            return fake
        self.service._connect_with_backoff = connected
        async def select(_mailbox): return Response()
        async def search(*_criteria, **_kwargs): return Response(lines=[b"1"])
        fake.select, fake.search = select, search
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=1)
        write = patch("app.services.email_service.os.write", side_effect=OSError(errno.ENOSPC, "No space left on device"))
        with write as write_mock:
            calls = await self._run_polling_failure()
        self.assertEqual(calls, 2)
        self.assertEqual(write_mock.call_count, 2)

    async def test_ac4_status_count_returns_minus_one_if_logout_aborts(self):
        import aioimaplib

        from app.api.routes import email as email_route

        class Client:
            async def wait_hello_from_server(self):
                raise asyncio.TimeoutError()

        client = Client()
        client.logout = AsyncMock(
            side_effect=aioimaplib.Abort("command LOGOUT illegal in state STARTED")
        )
        client.protocol = SimpleNamespace(transport=Mock())
        service = type("Service", (), {"settings": self.settings})()
        with patch.object(email_route.aioimaplib, "IMAP4_SSL", return_value=client):
            try:
                outcome = await email_route._get_unseen_count(service)
            except Exception as exc:  # make the captured failure comparable to the contract
                outcome = type(exc).__name__
        self.assertEqual(outcome, -1)
        client.logout.assert_awaited_once_with()
        client.protocol.transport.close.assert_called_once_with()

    async def test_ac5_default_allowed_mimes_save_with_allowed_extensions(self):
        failures = []
        for mime in self.settings.imap_allowed_mime_types:
            maintype, subtype = mime.split("/", 1)
            part = EmailMessage()
            part.set_content(b"sample", maintype=maintype, subtype=subtype)
            part.add_header("Content-Disposition", "attachment", filename="sample")
            path = await self.service._save_attachment(part, 1)
            if Path(path).suffix not in self.settings.allowed_extensions:
                failures.append(path)
        self.assertEqual(failures, [])

    async def test_ac6_sender_address_is_not_logged_at_info(self):
        msg = self.message()
        fake = SeenIMAP(msg.as_bytes())
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=1)
        with self.assertLogs("app.services.email_service", level=logging.INFO) as captured:
            await self.service._process_email(fake, "1")
        self.assertFalse(any("alice.sender@example.com" in row for row in captured.output))

    async def test_ac7_retry_warning_names_timeout_type(self):
        async def greeting_failure(self_client):
            raise TimeoutError()
        class Client:
            wait_hello_from_server = greeting_failure
        async def immediate_timeout(awaitable, timeout):
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise asyncio.TimeoutError()
        with patch("app.services.email_service.aioimaplib.IMAP4_SSL", return_value=Client()), \
             patch("app.services.email_service.asyncio.wait_for", side_effect=immediate_timeout), \
             self.assertLogs("app.services.email_service", level=logging.WARNING) as captured:
            with self.assertRaises(Exception):
                await self.service._connect_with_backoff()
        self.assertTrue(any("TimeoutError" in row for row in captured.output))

    async def test_ac9_short_writes_are_retried_until_payload_is_complete(self):
        part = EmailMessage()
        part.set_content(b"0123456789", maintype="application", subtype="pdf")
        part.add_header("Content-Disposition", "attachment", filename="ten.pdf")
        real_write = os.write
        def short_write(fd, payload):
            return real_write(fd, payload[:4])
        with patch("app.services.email_service.os.write", side_effect=short_write) as write_mock:
            path = await self.service._save_attachment(part, 1)
        self.assertEqual(Path(path).read_bytes(), b"0123456789")
        self.assertEqual(write_mock.call_count, 3)

    async def test_ac10_backoff_waits_up_to_documented_sixty_seconds(self):
        timeouts = []
        async def immediate_timeout(awaitable, timeout):
            if hasattr(awaitable, "close"):
                awaitable.close()
            timeouts.append(timeout)
            raise asyncio.TimeoutError()
        with patch("app.services.email_service.aioimaplib.IMAP4_SSL", side_effect=OSError("offline")) as connect, \
             patch("app.services.email_service.asyncio.wait_for", side_effect=immediate_timeout):
            with self.assertRaises(Exception):
                await self.service._connect_with_backoff()
        self.assertEqual(timeouts[-1], 60)
        self.assertEqual(timeouts, [5, 15, 30, 60])
        self.assertEqual(connect.call_count, 5)

    async def test_uid_acknowledgement_follows_successful_enqueue(self):
        msg = self.message()
        msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="report.pdf")
        fake = SeenIMAP(msg.as_bytes(), uid="71")
        self.processor.event_sink = fake.events
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=23)
        await self.service._process_email(fake, "71")
        events = [event for event in fake.events if event[0] in {"ENQUEUE", "UID"}]
        self.assertEqual(events, [
            ("UID", "FETCH", "71", "(RFC822.SIZE)"),
            ("UID", "FETCH", "71", "(BODY.PEEK[])"),
            ("ENQUEUE", 23),
            ("UID", "STORE", "71", "+FLAGS", "\\Seen"),
        ])
        self.assertTrue(fake.seen["71"])

    async def test_uid_store_no_keeps_message_unseen_after_retry(self):
        msg = self.message()
        msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="report.pdf")
        fake = SeenIMAP(msg.as_bytes())
        fake.store_results = ["NO", "NO", "NO"]
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=23)
        with self.assertRaises(OSError):
            await self.service._process_email(fake, "1")
        self.assertFalse(fake.seen["1"])
        self.assertEqual(len(fake.stores), 3)
        self.assertEqual(len(self.processor.items), 1)

    async def test_zero_progress_write_cleans_staging_without_publishing(self):
        part = EmailMessage()
        part.set_content(b"complete PDF", maintype="application", subtype="pdf")
        upload_dir = Path(self.temp.name) / "uploads" / "1"
        with patch("app.services.email_service.os.write", return_value=0):
            with self.assertRaises(OSError):
                await self.service._save_attachment(part, 1)
        self.assertEqual(list(upload_dir.iterdir()), [])

    async def test_raw_text_message_emits_no_document(self):
        fake = SeenIMAP(self.message().as_bytes())
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=1)
        await self.service._process_email(fake, "1")
        self.assertEqual(self.processor.items, [])

    async def test_raw_multipart_inline_and_attachment_emits_exact_file(self):
        msg = self.message()
        msg.add_alternative("<p>HTML body<img src='cid:chart'></p>", subtype="html")
        msg.add_attachment(
            b"inline document", maintype="application", subtype="pdf",
            disposition="inline", filename="chart.pdf", cid="<chart>",
        )
        msg.add_attachment(b"%PDF-1.7 evidence", maintype="application", subtype="pdf", filename="evidence.pdf")
        fake = SeenIMAP(msg.as_bytes())
        self.service._resolve_vault_id = lambda name: asyncio.sleep(0, result=17)
        await self.service._process_email(fake, "1")
        self.assertEqual(len(self.processor.items), 1)
        item = self.processor.items[0]
        self.assertEqual(item["vault_id"], 17)
        self.assertEqual(item["source"], "email")
        self.assertEqual(Path(item["file_path"]).name.endswith(".pdf"), True)
        self.assertEqual(Path(item["file_path"]).read_bytes(), b"%PDF-1.7 evidence")
