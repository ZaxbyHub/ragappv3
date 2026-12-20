"""
Email ingestion service for IMAP-based document processing.

Provides EmailIngestionService class that periodically polls an IMAP inbox,
extracts document attachments, and enqueues them for processing via BackgroundProcessor.
Supports vault routing via subject tags [VaultName] or #vaultname.
"""

import asyncio
import email
import email.policy
import logging
import os
import re
import sqlite3
import tempfile
from contextlib import suppress
from datetime import datetime
from email.header import decode_header
from email.message import EmailMessage
from typing import Optional, Sequence, Union
from uuid import uuid4

import aioimaplib
import bleach

from app.config import Settings
from app.models.database import SQLiteConnectionPool
from app.services.atomic_write import temp_sibling
from app.services.background_tasks import BackgroundProcessor
from app.services.document_processor import DocumentProcessingError
from app.services.upload_path import UploadPathProvider

logger = logging.getLogger(__name__)

# Allowed HTML tags for sanitization
ALLOWED_TAGS = ['p', 'br', 'strong', 'em', 'ul', 'ol', 'li']

# Maximum email size limit (50MB)
MAX_EMAIL_SIZE = 50 * 1024 * 1024  # 50MB in bytes

# Maximum number of attachments per email (default 10)
MAX_ATTACHMENTS_PER_EMAIL = 10

# Literal size hint at the end of an untagged FETCH metadata line, e.g.
# b"7 FETCH (UID 7 RFC822 {1234}" announces a 1234-byte literal (RFC 3501).
_FETCH_LITERAL_HINT_RE = re.compile(rb'\{(\d+)\}$')
_CONNECT_BACKOFF_SECONDS = (5, 15, 30, 60)
_IMAP_COMMAND_TIMEOUT = 30


def _first_bracketed(subject: str) -> Optional[str]:
    """Content of the first ``[...]`` holding at least one character.

    Same result as ``re.search(r'\\[([^\\]]+)\\]', subject).group(1)`` but
    linear: the closing ``]`` for a ``[`` is the next ``]``, and a ``[``
    followed directly by ``]`` is skipped.
    """
    i = subject.find("[")
    while i >= 0:
        j = subject.find("]", i + 1)
        if j < 0:
            return None
        if j > i + 1:
            return subject[i + 1:j]
        i = subject.find("[", j)
    return None


class _IMAPAuthenticationError(Exception):
    """The poller needs corrected credentials before it can resume."""


class _EmailVaultRoutingError(ValueError):
    """A message has no valid route to a vault."""


async def close_imap_transport(client: aioimaplib.IMAP4) -> None:
    """Finish local connection cleanup even when an IMAP LOGOUT cannot complete."""
    # aioimaplib starts the transport setup before wait_hello_from_server()
    # and provides no public method to cancel setup or close the TCP stream.
    connection = getattr(client, "_client_task", None)
    try:
        if connection is not None:
            if not connection.done():
                connection.cancel()
            await asyncio.gather(connection, return_exceptions=True)
    finally:
        transport = getattr(getattr(client, "protocol", None), "transport", None)
        if transport is not None:
            with suppress(OSError, RuntimeError):
                transport.close()


def _extract_rfc822_literal(lines: Sequence[bytes]) -> Optional[bytes]:
    """
    Extract the RFC822 literal payload from aioimaplib fetch response lines.

    An aioimaplib fetch returns ``Response(result, lines)``, where
    ``lines`` is a flat list of bytes entries: the untagged FETCH metadata
    line(s) (a line announcing a literal ends with a ``{N}`` size hint),
    then the N literal message bytes, then a closing ``)`` line and the
    tagged status line. The literal is the entry directly after a ``{N}``
    metadata line, with a length matching the announced size.

    Args:
        lines: Response.lines from a whole-message fetch

    Returns:
        The literal message bytes, or None if no literal payload is present
    """
    for index, line in enumerate(lines):
        if not isinstance(line, (bytes, bytearray)):
            continue
        hint = _FETCH_LITERAL_HINT_RE.search(line)
        if hint is None:
            continue
        expected_size = int(hint.group(1))
        if index + 1 >= len(lines):
            continue
        literal = lines[index + 1]
        if not isinstance(literal, (bytes, bytearray)):
            continue
        if len(literal) == expected_size:
            return bytes(literal)
    return None


class EmailIngestionService:
    """
    Email ingestion service for IMAP-based document processing.

    Periodically polls an IMAP mailbox for UNSEEN emails, extracts document
    attachments, and enqueues them for processing via BackgroundProcessor.
    Supports vault routing via subject tags [VaultName] or #vaultname.

    Attributes:
        settings: Settings instance with IMAP configuration
        pool: SQLiteConnectionPool for database access
        background_processor: BackgroundProcessor for document processing
        _stop_event: asyncio.Event for graceful shutdown
        _polling_task: Reference to the polling coroutine
        _running: Boolean indicating if service is active
        _last_error: Last error message (for health check)
    """

    def __init__(
        self,
        settings: Settings,
        pool: SQLiteConnectionPool,
        background_processor: BackgroundProcessor,
    ):
        """
        Initialize the email ingestion service.

        Args:
            settings: Settings instance with IMAP configuration
            pool: SQLiteConnectionPool for database access
            background_processor: BackgroundProcessor for document processing
        """
        self.settings = settings
        self.pool = pool
        self.background_processor = background_processor
        self._stop_event = asyncio.Event()
        self._polling_task: Optional[asyncio.Task] = None
        self._running = False
        self._last_error: Optional[str] = None
        self._last_poll_time: Optional[datetime] = None
        self._current_backoff_delay: Optional[int] = None

    async def start_polling(self) -> None:
        """
        Start the IMAP polling loop.

        Begins polling the IMAP mailbox at configured intervals if imap_enabled.
        Safe to call multiple times - will not create duplicate pollers.
        """
        if self._running:
            logger.warning("Email ingestion service is already running")
            return

        if not self.settings.imap_enabled:
            logger.info("IMAP email ingestion is disabled, service not started")
            return

        self._running = True
        self._stop_event.clear()
        self._polling_task = asyncio.create_task(self._polling_loop())
        self._polling_task.add_done_callback(self._on_polling_task_done)
        logger.info("Email ingestion service started")

    def _on_polling_task_done(self, task: asyncio.Task) -> None:
        """Callback invoked when the polling task finishes — logs unhandled exceptions."""
        if task.cancelled():
            logger.info("Email polling task was cancelled")
            self._running = False
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Email polling task exited with an unhandled exception: %s",
                exc,
                exc_info=exc,
            )
            self._running = False

    async def stop_polling(self) -> None:
        """
        Stop the email ingestion service gracefully.

        Signals the service to shut down and waits for the polling task
        to complete. If the task does not stop within the timeout, it
        is cancelled. This mirrors the FileWatcher.stop() pattern so
        that callers (e.g. lifespan shutdown) can be certain the poller
        is no longer active before tearing down shared resources (pool,
        background_processor). The timeout is bounded at 5.0 seconds.
        """
        if not self._running:
            logger.warning("Email ingestion service is not running")
            return

        logger.info("Stopping email ingestion service...")
        self._stop_event.set()

        if self._polling_task is not None:
            try:
                await asyncio.wait_for(self._polling_task, timeout=5.0)
            except asyncio.TimeoutError:
                logger.warning(
                    "Email polling task did not stop gracefully, cancelling..."
                )
                self._polling_task.cancel()
                try:
                    await self._polling_task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                # Propagation from an outer cancellation — let it through.
                raise

        logger.info("Email ingestion service stopped")

    def is_healthy(self) -> bool:
        """
        Check if the email ingestion service is healthy.

        Returns:
            True if the service is running without recent errors, False otherwise
        """
        return self._running and self._last_error is None

    def get_last_poll_time(self) -> Optional[datetime]:
        """
        Get the timestamp of the last successful poll.

        Returns:
            Datetime of last poll, or None if no poll has completed
        """
        return self._last_poll_time

    def get_current_backoff_delay(self) -> Optional[int]:
        """
        Get the current backoff delay in seconds.

        Returns:
            Current backoff delay in seconds, or None if not in backoff
        """
        return self._current_backoff_delay

    async def _polling_loop(self) -> None:
        """
        Main polling loop that periodically checks for new emails.

        Continuously polls at configured intervals until stop_event is set.
        Handles exceptions gracefully to keep the service running.
        """
        interval_seconds = self.settings.imap_poll_interval

        while not self._stop_event.is_set():
            try:
                await self._poll_once()
                # Clear last error on successful poll
                self._last_error = None
            except asyncio.CancelledError:
                logger.info("Polling loop cancelled")
                break
            except _IMAPAuthenticationError as e:
                self._last_error = str(e)
                logger.error("%s", e)
                break
            except (OSError, RuntimeError, aioimaplib.AioImapException) as e:
                self._last_error = str(e)
                logger.error(f"Error during email polling: {e}", exc_info=True)
            except Exception as e:
                self._last_error = str(e)
                logger.error(
                    "Unexpected error in email polling loop (stopping service): %s",
                    e,
                    exc_info=True,
                )
                break

            # Wait for next poll interval or shutdown
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=interval_seconds
                )
            except asyncio.TimeoutError:
                # Timeout means interval elapsed, continue to next poll
                pass

        self._running = False
        logger.info("Email ingestion service stopped")

    async def _poll_once(self) -> None:
        """
        Single poll iteration: connect, process emails, mark seen.

        1. Connect to IMAP with backoff
        2. Search for UNSEEN emails
        3. Process each email
        4. Mark emails as seen

        Raises:
            Exception: If connection or processing fails
        """
        imap_client = None
        try:
            imap_client = await self._connect_with_backoff()

            # Select mailbox
            selected = await imap_client.select(self.settings.imap_mailbox)
            if selected.result != 'OK':
                raise OSError("Could not select the configured IMAP mailbox")
            logger.debug(f"Selected mailbox: {self.settings.imap_mailbox}")

            # Use stable UIDs because an expunge can renumber messages
            # between queue acceptance and acknowledging the email.
            response = await imap_client.uid_search('UNSEEN', charset=None)
            if response.result != 'OK':
                logger.warning(f"IMAP search failed: {response.result}")
                return

            uids = response.lines[0].split() if response.lines else []
            logger.info(f"Found {len(uids)} UNSEEN emails")

            # Process each email
            for uid in uids:
                uid_str = uid.decode() if isinstance(uid, bytes) else str(uid)
                try:
                    await self._process_email(imap_client, uid_str)
                except (ConnectionError, TimeoutError, aioimaplib.AioImapException):
                    raise  # Reconnect before attempting any later UIDs.
                except (OSError, RuntimeError, ValueError, sqlite3.Error, DocumentProcessingError) as e:
                    logger.error(f"Error processing email UID {uid_str}: {e}", exc_info=True)
                    # Continue to next email even if one fails

            # Update last poll time on successful completion
            self._last_poll_time = datetime.now()

        except (OSError, RuntimeError, aioimaplib.AioImapException) as e:
            logger.error(f"Error during poll iteration: {e}", exc_info=True)
            raise
        finally:
            if imap_client:
                try:
                    await imap_client.logout()
                    logger.debug("IMAP connection closed")
                except (OSError, aioimaplib.AioImapException) as e:
                    logger.warning(f"Error closing IMAP connection: {e}")
                finally:
                    await close_imap_transport(imap_client)

    async def _connect_with_backoff(self) -> Union[aioimaplib.IMAP4_SSL, aioimaplib.IMAP4]:
        """
        Connect to IMAP server with exponential backoff.

        Retries after waits of 5, 15, 30 and 60 seconds.
        Authentication errors are permanent and propagate immediately.

        Returns:
            Connected aioimaplib.IMAP4_SSL client

        Raises:
            ConnectionError: If retry attempts are exhausted.
            asyncio.CancelledError: If polling stops during backoff.
            _IMAPAuthenticationError: If the credentials are rejected.
        """
        for attempts, delay in enumerate((*_CONNECT_BACKOFF_SECONDS, None), start=1):
            if self._stop_event.is_set():
                break
            try:
                logger.debug(
                    f"Connecting to IMAP server {self.settings.imap_host}:"
                    f"{self.settings.imap_port} (attempt {attempts})"
                )

                if self.settings.imap_use_ssl:
                    imap_client = aioimaplib.IMAP4_SSL(
                        host=self.settings.imap_host,
                        port=self.settings.imap_port,
                        timeout=_IMAP_COMMAND_TIMEOUT
                    )
                else:
                    imap_client = aioimaplib.IMAP4(
                        host=self.settings.imap_host,
                        port=self.settings.imap_port,
                        timeout=_IMAP_COMMAND_TIMEOUT
                    )

                try:
                    await imap_client.wait_hello_from_server()
                    result, _ = await imap_client.login(
                        self.settings.imap_username,
                        self.settings.imap_password.get_secret_value(),
                    )
                    if result != 'OK':
                        raise _IMAPAuthenticationError(
                            "IMAP authentication failed: check username/password"
                        )
                except BaseException:
                    # The poller owns the client only after a successful login.
                    await close_imap_transport(imap_client)
                    raise

                logger.info(f"IMAP connection established after {attempts} attempt(s)")
                # Clear backoff delay on successful connection
                self._current_backoff_delay = None
                return imap_client

            except (OSError, RuntimeError, aioimaplib.AioImapException) as e:
                if "authentication" in str(e).lower():
                    raise _IMAPAuthenticationError(
                        "IMAP authentication failed: check username/password"
                    ) from e
                if delay is None:
                    raise ConnectionError(f"IMAP connection failed after {attempts} attempts") from e
                logger.warning(
                    "IMAP connection attempt %d failed (%s). Backoff %ds.",
                    attempts, type(e).__name__, delay,
                )
                self._current_backoff_delay = delay
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                finally:
                    self._current_backoff_delay = None

        raise asyncio.CancelledError("Email ingestion service stopped during connection attempt")

    async def _mark_seen(self, imap_client, uid: str, message_kind: str = "email") -> None:
        """Acknowledge one UID, retrying tagged rejections and propagating transport failures."""
        for attempt in range(3):
            try:
                # aioimaplib's UID STORE path does not apply the client timeout.
                async with asyncio.timeout(_IMAP_COMMAND_TIMEOUT):
                    response = await imap_client.uid('STORE', uid, '+FLAGS', '\\Seen')
                if response.result != 'OK':
                    raise OSError(f"IMAP STORE returned {response.result}")
                return
            except (ConnectionError, TimeoutError, aioimaplib.AioImapException):
                raise
            except OSError as e:
                if attempt == 2:
                    raise OSError(f"Failed to mark {message_kind} UID {uid} as Seen after retries") from e

    async def _process_email(self, imap_client: aioimaplib.IMAP4_SSL, uid: str) -> None:
        """
        Process a single email: extract content, save attachments, enqueue.

        Fetches email content, parses with email.message_from_bytes(),
        extracts subject and sender, resolves vault from subject tag,
        extracts and validates attachments, publishes complete files,
        and queues via background_processor.enqueue().

        Args:
            imap_client: Connected IMAP client
            uid: Email UID to process

        Raises:
            Exception: If email processing fails
        """
        # Check email size before fetching to prevent DoS
        response = await imap_client.uid('FETCH', uid, '(RFC822.SIZE)')
        if response.result != 'OK' or not response.lines:
            logger.warning(f"Failed to fetch email size for UID {uid}")
            return

        # Extract size from the metadata lines
        # (format: b"123 (UID 123 RFC822.SIZE 456)")
        size_match = None
        for line in response.lines:
            if isinstance(line, (bytes, bytearray)):
                size_match = re.search(rb'RFC822\.SIZE (\d+)', line)
                if size_match:
                    break
        if not size_match:
            logger.warning("No IMAP size returned for email UID %s", uid)
            return

        email_size = int(size_match.group(1))
        if email_size > MAX_EMAIL_SIZE:
            size_mb = email_size / (1024 * 1024)
            max_mb = MAX_EMAIL_SIZE / (1024 * 1024)
            logger.warning(
                f"Email UID {uid} too large ({size_mb:.2f}MB > {max_mb:.2f}MB), skipping"
            )
            # A size policy rejection is terminal and should not be re-polled.
            await self._mark_seen(imap_client, uid, "oversized email")
            return

        # PEEK leaves the message unread until policy or enqueue resolves it.
        response = await imap_client.uid('FETCH', uid, '(BODY.PEEK[])')
        if response.result != 'OK' or not response.lines:
            logger.warning(f"Failed to fetch email UID {uid}")
            return

        # Extract the RFC822 literal payload from the flat response lines
        raw_email = _extract_rfc822_literal(response.lines)
        if raw_email is None:
            logger.warning(f"No RFC822 literal payload found for email UID {uid}")
            return
        msg: EmailMessage = email.message_from_bytes(raw_email, policy=email.policy.default)

        # Extract subject and sender
        subject = self._decode_header_value(msg.get('Subject', ''))
        sender = self._decode_header_value(msg.get('From', ''))

        # #982: sender/subject are user-derived — only length-bounded forms
        # at default level (sanitizing strips control chars, it is not
        # redaction); full values at DEBUG.
        logger.info(
            f"Processing email from sender (sender_len={len(sender)}):"
            f" subject (subject_len={len(subject)})"
        )
        logger.debug(
            f"Processing email from {self._sanitize_log_value(sender)}:"
            f" {self._sanitize_log_value(subject)}"
        )

        # Extract vault name from subject tag [VaultName] or #vaultname
        vault_name = self._extract_vault_name(subject)
        try:
            vault_id = await self._resolve_vault_id(vault_name)
        except _EmailVaultRoutingError:
            await self._mark_seen(imap_client, uid)
            raise
        logger.debug(f"Resolved vault_id={vault_id} for vault_name={self._sanitize_log_value(vault_name)}")

        # Extract and process attachments
        processed_attachments = 0
        for part in msg.walk():
            # Skip non-attachment parts
            if part.get_content_disposition() != 'attachment':
                continue

            # Check attachment count limit
            if processed_attachments >= MAX_ATTACHMENTS_PER_EMAIL:
                logger.warning(
                    f"Email has more than {MAX_ATTACHMENTS_PER_EMAIL} attachments, "
                    f"skipping remaining attachments"
                )
                break

            # Validate attachment
            is_valid, reason = self._validate_attachment(part)
            if not is_valid:
                category = (
                    "disallowed_mime_type" if reason.startswith("Disallowed MIME type:") else "file_too_large"
                )
                logger.info("Skipping attachment: %s", category)
                logger.debug("Attachment rejection detail: %s", self._sanitize_log_value(reason))
                continue

            if self.background_processor is None:
                raise RuntimeError("Email ingestion queue is unavailable")

            # An already-active maintenance gate should leave no published
            # file. Enqueue checks again because the flag may change.
            await self.background_processor.check_enqueue_maintenance()
            file_path = await self._save_attachment(part, vault_id)
            accepted = await self.background_processor.enqueue(
                file_path=file_path,
                source='email',
                email_subject=subject,
                email_sender=sender,
                vault_id=vault_id,
            )
            if not accepted:
                raise OSError("Email attachment was not accepted by the queue")
            processed_attachments += 1

        if processed_attachments == 0:
            # issue #982 Family B: the From address is user-derived PII —
            # bounded form at default level (the sanitizer strips control
            # chars only, it is not redaction), full value at DEBUG.
            logger.info(
                "No valid document attachments found in email "
                f"(sender_len={len(self._sanitize_log_value(sender))})"
            )
            logger.debug(
                "No valid document attachments in email from %s",
                self._sanitize_log_value(sender),
            )
        else:
            logger.info(
                f"Processed {processed_attachments} attachment(s) from email "
                f"(sender_len={len(self._sanitize_log_value(sender))})"
            )
            logger.debug(
                "Processed attachments from email from %s",
                self._sanitize_log_value(sender),
            )
        await self._mark_seen(imap_client, uid)

    def _sanitize_log_value(self, value: str) -> str:
        """
        Sanitize a value for logging by removing newlines and control characters.

        Prevents log injection attacks where malicious email content could
        inject newlines or control characters into logs.

        Args:
            value: Raw value to sanitize

        Returns:
            Sanitized value with newlines and control characters replaced with spaces
        """
        if not value:
            return ""
        # Replace newlines, carriage returns, tabs and other control characters
        return re.sub(r'[\r\n\t\x00-\x1f\x7f-\x9f]', ' ', str(value))

    def _sanitize_filename(self, filename: str) -> str:
        """
        Sanitize filename to prevent path traversal attacks.

        Uses os.path.basename() to extract just the filename portion,
        removing any directory traversal attempts.

        Args:
            filename: Raw filename from email attachment

        Returns:
            Sanitized filename with path traversal removed
        """
        if not filename:
            return filename
        # Normalize Windows backslash separators then extract basename
        return os.path.basename(filename.replace("\\", "/"))

    def _extract_vault_name(self, subject: str) -> Optional[str]:
        """
        Extract vault name from subject tag [VaultName] or #vaultname.

        Args:
            subject: Email subject line

        Returns:
            First matching vault name or None
        """
        # First non-empty [VaultName] group (empty pairs such as "[]" are skipped)
        bracketed = _first_bracketed(subject)
        if bracketed is not None:
            return bracketed.strip()

        # Pattern for #vaultname - captures hashtag word
        hashtag_pattern = r'#(\w+)'
        match = re.search(hashtag_pattern, subject)
        if match:
            return match.group(1).strip()

        return None

    def _validate_attachment(self, part) -> tuple[bool, str]:
        """
        Validate attachment by MIME type and file size.

        Checks MIME type against whitelist (imap_allowed_mime_types)
        and file size against max (imap_max_attachment_size).
        Checks actual payload size instead of Content-Length header.

        Args:
            part: Email message part (attachment)

        Returns:
            Tuple of (is_valid, reason) where reason explains why invalid
        """
        # Check MIME type
        content_type = part.get_content_type()
        if content_type not in self.settings.imap_allowed_mime_types:
            return False, f"Disallowed MIME type: {content_type}"

        # Check actual payload size (not Content-Length header which can be spoofed)
        payload = part.get_payload(decode=True)
        if payload:
            size_bytes = len(payload)
            if size_bytes > self.settings.imap_max_attachment_size:
                size_mb = size_bytes / (1024 * 1024)
                max_mb = self.settings.imap_max_attachment_size / (1024 * 1024)
                return False, f"File too large: {size_mb:.2f}MB (max {max_mb:.2f}MB)"

        return True, ""

    async def _save_attachment(self, part, vault_id: int) -> str:
        """
        Save attachment to the vault-specific uploads directory.

        Publish only complete files with an extension derived from MIME type.

        Args:
            part: Email message part (attachment)
            vault_id: Target vault ID for upload directory

        Returns:
            Path to the saved attachment

        Raises:
            OSError: If saving fails
        """
        # Determine file extension
        content_type = part.get_content_type()
        ext_map = {
            'application/pdf': '.pdf',
            'text/plain': '.txt',
            'text/markdown': '.md',
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '.xlsx',
            'application/vnd.openxmlformats-officedocument.presentationml.presentation': '.pptx',
            'application/vnd.ms-excel': '.xls',
            'text/csv': '.csv',
            'application/json': '.json',
            'application/sql': '.sql',
            'text/x-python': '.py',
            'application/javascript': '.js',
            'text/html': '.html',
            'text/css': '.css',
            'application/xml': '.xml',
            'application/x-yaml': '.yaml',
            'text/x-log': '.log',
        }
        ext = ext_map.get(content_type, '.bin')

        # Use vault-specific upload directory
        provider = UploadPathProvider()
        upload_dir = provider.get_upload_dir(vault_id)

        # Ensure uploads directory exists
        upload_dir.mkdir(parents=True, exist_ok=True)

        final_path = upload_dir / f"email_{uuid4().hex}{ext}"
        fd, staged = tempfile.mkstemp(
            prefix=".", suffix=temp_sibling(final_path).name, dir=upload_dir
        )
        try:
            try:
                data = memoryview(part.get_payload(decode=True) or b"")
                while data:
                    written = os.write(fd, data)
                    if written == 0:
                        raise OSError("Attachment write made no progress")
                    data = data[written:]
            finally:
                os.close(fd)
            os.replace(staged, final_path)
        except (OSError, RuntimeError, ValueError) as e:
            with suppress(OSError):
                os.unlink(staged)
            raise OSError(f"Failed to save attachment: {e}") from e

        logger.debug("Saved attachment to: %s", final_path)
        return str(final_path)

    async def _resolve_vault_id(self, vault_name: Optional[str]) -> int:
        """
        Resolve vault ID from vault name (case-insensitive).

        Raises ValueError if vault_name is None or vault is not found.
        """
        if vault_name is None:
            raise _EmailVaultRoutingError(
                "Email has no vault tag. Configure a [VaultName] subject prefix or reject the email."
            )

        conn = await self.pool.get_connection_async()
        try:
            cursor = conn.execute(
                "SELECT id FROM vaults WHERE LOWER(name) = LOWER(?)",
                (vault_name,)
            )
            row = cursor.fetchone()
            if row:
                vault_id = row["id"]
                logger.debug(f"Resolved vault '{self._sanitize_log_value(vault_name)}' to id={vault_id}")
                return vault_id

            # #982: the raised text is formatted by the caller's per-email
            # ERROR (exc_info) at default level — keep the user-chosen name
            # out of it; the full name travels at DEBUG only.
            logger.debug(
                f"Email references vault '{self._sanitize_log_value(vault_name)}'"
                f" which does not exist in the database. Rejecting email."
            )
            raise _EmailVaultRoutingError(
                f"Email references vault which does not exist in the database "
                f"(name_len={len(vault_name) if vault_name else 0}). Rejecting email."
            )
        finally:
            self.pool.release_connection(conn)

    def _decode_header_value(self, value: str) -> str:
        """
        Decode email header value (handles encoded words).

        Args:
            value: Raw header value

        Returns:
            Decoded header value as string
        """
        if not value:
            return ""

        decoded_parts = []
        for part, encoding in decode_header(value):
            if isinstance(part, bytes):
                try:
                    decoded_parts.append(part.decode(encoding or 'utf-8', errors='replace'))
                except (LookupError, UnicodeDecodeError):
                    decoded_parts.append(part.decode('utf-8', errors='replace'))
            else:
                decoded_parts.append(str(part))

        return ''.join(decoded_parts)

    def _sanitize_html(self, html: str) -> str:
        """
        Sanitize HTML content using bleach.

        Args:
            html: Raw HTML content

        Returns:
            Sanitized HTML with allowed tags only
        """
        return bleach.clean(
            html,
            tags=ALLOWED_TAGS,
            strip=True,
            strip_comments=True
        )
