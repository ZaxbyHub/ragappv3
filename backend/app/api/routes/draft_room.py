"""Draft Room HTTP API (issues #435/#436, ``specs/draft-room/SPEC.md`` sections 7-9).

Private, owner-scoped drafting projects: project/brief CRUD, raw-input upload
and metadata (never `files`/LanceDB/Wiki/KMS), the durable parse-job lifecycle,
the compile pipeline (enqueue/stage history/cancel/retry), the evidence, claim
and finding ledgers with human finding disposition, the human-only Ready
transition, manual Markdown revisions, Markdown export, promotion into a
normal vault document, and an authenticated SSE notification stream.

Promotion (``POST /drafts/{id}/promote``, issue #437 / SPEC PR 4) is the one
operation that requires vault ``write`` rather than ``read``: it copies the
selected input's bytes or renders the selected revision's ``content_md`` as
a ``.md`` file, then calls ``app.services.draft_promotion`` — the shared
internal ingestion seam a normal document upload also uses — to create a
normal `files` row and enqueue it for ordinary ingestion/indexing. It never
mutates the source `draft_inputs`/`draft_revisions` row and never pretends
the promoted document is already indexed.

Compile-surface invariants enforced here (SPEC sections 8.2, 9.1, 12.5):

* ``Idempotency-Key`` is ASCII 1-128 characters, scoped to the authenticated
  user plus a canonical request fingerprint. Same key + same fingerprint
  returns the existing job; same key + a different fingerprint is 409.
* Large bodies (stage artifacts, evidence passages, claim ledgers) are paged
  or explicitly fetched — never embedded in a summary response.
* Users may never select the ``assemble`` start stage: the accepted enum is
  derived from :data:`~app.services.draft_pipeline.COMPILE_STAGE_ORDER` with
  ``intake`` and ``assemble`` removed, and every accepted start stage still
  runs through Fact and Assemble because the orchestrator always walks the
  whole tuple.
* Applying a finding creates an immutable manual revision under span/hash
  optimistic concurrency (a stale span is 409, never a silent overwrite),
  invalidates Fact/Ready, and never happens without a user actor.
* Ready is a human action only. Nothing in this module — and nothing in
  ``draft_pipeline`` — can reach ``status='ready'`` except
  :func:`mark_revision_ready`, which is reachable solely from the owner's
  authenticated request.
* No response field is ever named ``confidence``, ``support``,
  ``correctness``, ``entailment``, ``verification`` or
  ``support_probability``. The only score name is ``lexical_overlap_score``
  (SPEC section 12.3).

Authorization (SPEC section 9.1) is evaluated on every request:

* Every draft is loaded by BOTH ``draft_id`` and ``created_by`` — an owner
  mismatch is 404, never 403, so draft existence is never disclosed across
  owners. ``DraftStore`` enforces this at the query level; routes never
  fetch-then-authorize.
* After ownership, most operations additionally require current vault
  ``read`` permission (403 ``vault_access_revoked`` otherwise). The
  exceptions — list (annotated, never suppressed), job cancel, and
  whole-draft delete — stay available after vault access is revoked because
  they only expose owner metadata or reduce private data (SPEC section 9.1
  rule 3).
* Every child route (input/job/revision) resolves exclusively through its
  owning draft via ``DraftStore``; a child ID alone is never sufficient
  authorization.

Error contract (SPEC section 8.3): store/storage exceptions are translated to
:class:`DraftRoomHTTPError`, whose handler (registered in ``app.main``)
renders ``{"detail": "...", "code": "...", "context": {...}}`` with
``context`` omitted when empty. Framework ``RequestValidationError`` is left
untouched — FastAPI's standard 422 shape still applies to it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Annotated, Any, Callable, Generic, Optional, TypeVar
from urllib.parse import quote

import anyio
import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from app.api.deps import (
    _evaluate_policy,
    _resolve_active_user,
    get_background_processor,
    get_current_active_user,
    get_db,
    get_db_pool,
    get_draft_job_processor,
    get_evaluate_policy,
    log_db_released,
)
from app.config import settings
from app.limiter import limiter
from app.models.database import SQLiteConnectionPool
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import csrf_protect
from app.services.background_tasks import BackgroundProcessor
from app.services.document_artifacts import RASTER_IMAGE_EXTENSIONS
from app.services.draft_deletion import DraftDeletionService
from app.services.draft_events import build_event, get_draft_event_bus
from app.services.draft_evidence_freshness import enforce_evidence_freshness
from app.services.draft_input_storage import (
    DraftInputStorage,
    DraftInputStorageError,
)
from app.services.draft_pipeline import (
    COMPILE_STAGE_ORDER,
    compile_fingerprint,
    compile_fingerprint_payload,
)
from app.services.draft_promotion import (
    DraftPromotionDuplicateError,
    DraftPromotionError,
    DraftPromotionPathConflictError,
    DraftPromotionTooLargeError,
    promote_input,
    promote_revision,
)
from app.services.draft_prompts import PROMPT_BUNDLE_VERSION
from app.services.draft_provider_policy import (
    ProviderPolicyError,
    assert_provider_allowed,
)
from app.services.draft_store import (
    CLAIM_STATUSES,
    DRAFT_MODES,
    DRAFT_TIERS,
    FINDING_SEVERITIES,
    FINDING_STATUSES,
    INPUT_AUTHORITIES,
    INPUT_ROLES,
    DraftClaimRecord,
    DraftClaimSourceRecord,
    DraftConflictError,
    DraftEvidenceRecord,
    DraftFindingRecord,
    DraftInputRecord,
    DraftJobRecord,
    DraftNotFoundError,
    DraftRecord,
    DraftRevisionRecord,
    DraftStageRecord,
    DraftStore,
    DraftStoreError,
    canonical_json,
    sha256_text,
)
from app.services.folder_store import FolderStore
from app.services.security_audit import safe_record_security_event
from app.services.tag_store import TagStore
from app.services.task_drain import drain_audit, drained_unit
from app.services.upload_validation import fold_title_separators, secure_filename

logger = logging.getLogger(__name__)

# 503 codes that are a deliberate configuration decision, not a server fault:
# the room is switched off (`DRAFT_ROOM_ENABLED` defaults to false) or the
# configured model provider is not permitted. `draft_room_exception_handler`
# logs these at WARNING so a deployment that has not enabled the room does not
# emit one ERROR record per mutating request (issue #789 review F-013). Every
# other 5xx stays ERROR.
_CONFIGURATION_5XX_CODES: frozenset[str] = frozenset(
    {
        "draft_room_disabled",
        "provider_origin_not_allowed",
        "provider_scheme_not_allowed",
        "provider_policy_misconfigured",
    }
)

# Draft Room's own upload allowlist excludes raster images (parse-only text
# seam, issue #460). The vault image allowlist is a document-ingestion feature,
# so raster images are filtered out here and Draft Room does not accept
# standalone images. Kept as a module constant so the route and its tests share
# one source of truth (PRR-014).
DRAFT_ROOM_ALLOWED_EXTENSIONS: set[str] = set(settings.allowed_extensions) - set(
    RASTER_IMAGE_EXTENSIONS
)

router = APIRouter(prefix="/draft-room", tags=["draft-room"])

T = TypeVar("T")

_PIECE_TYPES = ("article", "report", "brief", "press_release", "other")
_TRANSFORMATION_STRENGTHS = ("light", "moderate", "substantial")
_DRAFTING_PRIORITIES = ("manuscript", "vault", "balanced")
_PROMOTE_SOURCE_TYPES = ("input", "revision")
_MAX_PROMOTE_TAG_IDS = 50

#: Issue #1135 claim 2: the maximum page value for which
#: ``(page - 1) * per_page`` cannot overflow the SQLite signed-64-bit bind
#: for EVERY ``per_page <= 100`` — beyond it the oversized offset escapes
#: Query validation and dies at the bind as an unhandled 500, so every
#: paginated list route bounds ``page`` here and answers 422 instead.
#: Intentional API tightening: formerly-valid huge-page requests that
#: returned empty 200 lists are now refused.
MAX_LIST_PAGE: int = ((2**63 - 1) // 100) + 1

# ── compile-surface constants (SPEC sections 8.1, 8.2, 12.5) ────────────────

#: Stages a *user* may name as a compile/retry start point. Derived from the
#: orchestrator's canonical order rather than re-typed, so the two can never
#: drift: ``intake`` is machine-only bookkeeping and ``assemble`` must NEVER be
#: user-selectable (SPEC section 8.1 — "it never accepts or exposes `assemble`
#: as a user-selected start"). Every stage listed here still continues through
#: Fact and Assemble, because ``_CompileRun.execute`` walks the whole of
#: ``COMPILE_STAGE_ORDER`` regardless of where the run is resumed.
_MACHINE_ONLY_STAGES: frozenset[str] = frozenset({"intake", "assemble"})
_START_STAGES: tuple[str, ...] = tuple(
    stage for stage in COMPILE_STAGE_ORDER if stage not in _MACHINE_ONLY_STAGES
)
_DEFAULT_START_STAGE = "research"

#: An Assemble failure normalizes to ``fact`` on retry (SPEC section 8.1).
_RETRY_STAGE_NORMALIZATION: dict[str, str] = {"assemble": "fact", "intake": "research"}

#: Draft statuses a compile may legally start from. Kept as an explicit
#: allowlist because ``DraftStore``'s transition tables are module-private; a
#: Ready draft is first invalidated to ``needs_review`` inside the same
#: transaction, so the write always lands on ``queued`` from a legal prior.
#: Draft statuses from which applying a finding may legally land on
#: ``needs_review``. Mirrors the ``_DRAFT_TRANSITIONS`` edges into
#: ``needs_review``; ``archived`` is excluded (an archived draft accepts no
#: revisions), and ``failed``/``cancelled`` are included since the
#: stuck-draft recovery edge landed (issue #788): applying a finding is one
#: of the paths that recovers a compile-cancelled/failed draft with a current
#: revision back into review.
_APPLY_FINDING_ALLOWED_PRIOR_STATUSES: frozenset[str] = frozenset(
    {"draft", "needs_review", "ready", "failed", "cancelled"}
)

_COMPILE_ALLOWED_PRIOR_STATUSES: frozenset[str] = frozenset(
    {"draft", "needs_review", "failed", "cancelled", "ready"}
)

#: Claim verdicts that are non-waivable Ready blockers (SPEC section 12.5
#: rule 3). Mirrors ``draft_pipeline._BLOCKING_CLAIM_STATUSES``.
_BLOCKING_CLAIM_STATUSES: frozenset[str] = frozenset(
    {"contradicted", "unsupported", "ambiguous", "stale"}
)

#: Revision fact states in which a Fact result currently describes the text
#: (SPEC section 8.2 export rules). Anything else is ``not_run``/``running``/
#: ``invalidated`` and needs an explicit acknowledgement to export.
_FACT_CURRENT_STATUSES: frozenset[str] = frozenset({"passed", "findings"})

#: Upper bound on rows scanned when a listing needs an in-Python filter the
#: store's paged accessors do not express (claim ``status``; finding
#: ``status``/``severity`` are bound in SQL by
#: ``DraftStore.findings_page_after_authorization``).
#: Reads are still issued through the store's ``limit``/``offset`` methods in
#: ``_LIST_SCAN_CHUNK``-sized pages; this only bounds how deep the scan goes
#: so a pathological ledger cannot be pulled into memory. A single revision's
#: ledger is bounded far below this by ``draft_max_sections`` and the
#: pipeline's per-stage finding caps.
_LIST_SCAN_CHUNK = 200
_MAX_LIST_SCAN_ROWS = 2000

#: Bounded number of evidence citations attached to one returned claim.
_MAX_CLAIM_SOURCES = 50

_IDEMPOTENCY_HEADER = "Idempotency-Key"


# ── error contract (SPEC section 8.3) ───────────────────────────────────────


class DraftRoomHTTPError(HTTPException):
    """Draft Room error: repo-standard ``detail`` plus stable ``code``/``context``.

    ``context`` holds only documented non-secret scalar identifiers (e.g.
    ``existing_input_id``); the exception handler registered in ``app.main``
    omits the key entirely when it is empty.
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        code: str,
        context: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.code = code
        self.context = context or {}


async def draft_room_exception_handler(
    request: Request, exc: DraftRoomHTTPError
) -> JSONResponse:
    """Render ``{"detail", "code", "context"?}`` for every :class:`DraftRoomHTTPError`.

    Registered in ``app.main`` above the SPA catch-all. ``context`` is
    omitted (not sent as ``{}``) when empty, matching SPEC section 8.3.

    5xx responses are logged with their cause and target before rendering
    (issue #789): a server error that leaves no ERROR record is invisible to
    operators. 4xx stays unlogged — client errors are normal traffic.
    """
    if exc.status_code >= 500:
        # A deliberate configuration/feature gate is not a server fault: 503s
        # for `draft_room_disabled` and the provider-policy codes are expected
        # traffic on a deployment that has not enabled the room, and the
        # feature flag defaults to off — logging them at ERROR turned every
        # mutating attempt on such a deployment into an alert-grade record
        # (issue #789 review F-013). Genuine 5xx stays ERROR.
        log = (
            logger.warning
            if exc.status_code == 503 and exc.code in _CONFIGURATION_5XX_CODES
            else logger.error
        )
        log(
            "draft_room: %s %s -> %s %s cause=%r",
            request.method,
            request.url.path,
            exc.status_code,
            exc.code,
            exc.__cause__,
        )
    body: dict[str, Any] = {"detail": exc.detail, "code": exc.code}
    if exc.context:
        body["context"] = exc.context
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


def _map_store_error(exc: DraftStoreError) -> DraftRoomHTTPError:
    """Translate a :class:`DraftStoreError` into its documented HTTP status/code."""
    if isinstance(exc, DraftNotFoundError):
        status_code = 404
    elif exc.code == "limit_exceeded":
        status_code = 413
    elif exc.code == "validation_failed":
        status_code = 422
    elif isinstance(exc, DraftConflictError):
        status_code = 409
    else:
        status_code = 500
    context: dict[str, Any] = {}
    existing_input_id = getattr(exc, "existing_input_id", None)
    if existing_input_id is not None:
        context["existing_input_id"] = existing_input_id
    if status_code >= 500:
        # An unmapped store code is a server fault: ``str(exc)`` can carry
        # store internals (driver messages, SQL fragments), so the client gets
        # a generic detail while the handler's >=500 branch logs the cause
        # (issue #917).
        return DraftRoomHTTPError(
            status_code, "draft store operation failed", exc.code, context
        )
    return DraftRoomHTTPError(status_code, str(exc), exc.code, context)


def _map_storage_error(exc: DraftInputStorageError) -> DraftRoomHTTPError:
    """Translate a :class:`DraftInputStorageError` into its documented HTTP status/code."""
    status_by_code = {
        "input_too_large": 413,
        "unsupported_input": 415,
        "invalid_storage_path": 400,
    }
    status_code = status_by_code.get(exc.code, 500)
    if status_code >= 500:
        # Unknown storage code -> server fault; same generic-detail rule as
        # ``_map_store_error`` (issue #917).
        return DraftRoomHTTPError(
            status_code, "draft input storage failed", exc.code
        )
    return DraftRoomHTTPError(status_code, str(exc), exc.code)


async def _run_store(conn: sqlite3.Connection, func: Callable[[], T]) -> T:
    """Run a blocking ``DraftStore`` call off the event loop, mapping its errors.

    Issue #1292: the store writes through the request-scoped connection, so the
    work takes a worker token on that connection's lease. Without it a
    cancellation would let ``get_db`` release and requeue a handle the store is
    still using."""
    try:
        return await to_thread_on_connection(conn, func)
    except DraftStoreError as exc:
        raise _map_store_error(exc) from exc


def _worker_available(worker: Any) -> bool:
    """Honest worker availability for Draft Room capability flags and gates.

    Presence remains the baseline (the #789 guardrail installs a bare
    ``object()`` stub as a live worker), and when the worker exposes task
    liveness (``is_alive``) that read is AND-ed in: a processor whose
    ``start()`` was swallowed by lifespan's ``_safe_await`` — mounted with
    ``_running=False`` — or whose poll loop died after a successful start is
    NOT available, because nothing will claim the jobs these routes enqueue
    (issues #902/#911). Task liveness, not proof of forward progress.
    """
    if worker is None:
        return False
    is_alive = getattr(worker, "is_alive", None)
    if is_alive is None:
        return True
    # Both shapes ship: ``is_alive`` is a property on the real processors
    # (plain bool) and a method on stub doubles — accept either.
    return bool(is_alive() if callable(is_alive) else is_alive)


def _require_draft_worker(worker: Any) -> None:
    """Refuse fresh Draft Room enqueues when no live worker can claim them.

    Answers 503 ``worker_unavailable`` (SPEC section 8.3's unavailable-before-
    enqueue class). Callers place this AFTER authentication, ownership and
    idempotency-replay resolution and BEFORE the first side effect, so a
    genuine replay still returns its original job and a refusal leaves
    nothing to undo (issues #902/#911).
    """
    if not _worker_available(worker):
        raise DraftRoomHTTPError(
            503, "draft room worker is unavailable", "worker_unavailable"
        )


def _require_enabled() -> None:
    """Gate every mutating Draft Room route behind ``draft_room_enabled``.

    That covers create, edit, upload, revision-create, archive/restore, compile,
    Ready, promote, job retry, finding disposition, and single-input delete —
    each mutates private data or project state.

    Capability discovery, owner list/read/export, job cancel, and whole-draft
    delete stay available even when disabled so an owner can always inspect and
    clean up their private data (SPEC section 9.2). Single-input delete is a
    piecemeal mutation and is NOT on that allowlist: with the room disabled,
    whole-draft delete is the cleanup path.
    """
    if not settings.draft_room_enabled:
        raise DraftRoomHTTPError(503, "draft room is disabled", "draft_room_disabled")


async def _require_vault_read(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "read"):
        raise DraftRoomHTTPError(
            403, "no read access to this vault", "vault_access_revoked"
        )


async def _require_vault_write(evaluate: Callable, user: dict, vault_id: int) -> None:
    """Promotion's own gate (SPEC section 8.2): unlike every other Draft Room
    operation, promotion creates a normal vault document and therefore needs
    vault ``write``, not just ``read``. Losing write access disables promotion
    without blocking the private read/export/delete rights vault ``read``
    (or a revoked vault) still allows (issue #437)."""
    if not await evaluate(user, "vault", vault_id, "write"):
        raise DraftRoomHTTPError(
            403, "no write access to this vault", "vault_write_required"
        )


async def _vault_access_label(evaluate: Callable, user: dict, vault_id: int) -> str:
    """``'write' | 'read' | 'revoked'`` for a list-row annotation (never suppresses)."""
    if await evaluate(user, "vault", vault_id, "write"):
        return "write"
    if await evaluate(user, "vault", vault_id, "read"):
        return "read"
    return "revoked"


def get_draft_input_storage() -> DraftInputStorage:
    return DraftInputStorage(Path(settings.data_dir) / "draft-room")


# ── request/response contracts (SPEC sections 7, 8.1) ───────────────────────


_BriefItem = Annotated[str, Field(min_length=1, max_length=500)]


class DraftBrief(BaseModel):
    """Assignment brief, validated verbatim against SPEC section 7."""

    piece_type: str
    audience: str = Field(..., min_length=1, max_length=500)
    purpose: str = Field(..., min_length=1, max_length=1000)
    tone: str = Field("clear and direct", min_length=1, max_length=500)
    target_words: int = Field(..., ge=100, le=20000)
    transformation_strength: str
    primary_input_id: Optional[int] = None
    must_include: list[_BriefItem] = Field(default_factory=list, max_length=50)
    must_avoid: list[_BriefItem] = Field(default_factory=list, max_length=50)
    preserve_quotes: bool = True
    preserve_numbers: bool = True
    preserve_uncertainty: bool = True
    drafting_priority: str = "balanced"
    additional_instructions: str = Field("", max_length=4000)

    @field_validator("piece_type")
    @classmethod
    def _check_piece_type(cls, v: str) -> str:
        if v not in _PIECE_TYPES:
            raise ValueError(f"piece_type must be one of {_PIECE_TYPES}")
        return v

    @field_validator("transformation_strength")
    @classmethod
    def _check_transformation_strength(cls, v: str) -> str:
        if v not in _TRANSFORMATION_STRENGTHS:
            raise ValueError(
                f"transformation_strength must be one of {_TRANSFORMATION_STRENGTHS}"
            )
        return v

    @field_validator("drafting_priority")
    @classmethod
    def _check_drafting_priority(cls, v: str) -> str:
        if v not in _DRAFTING_PRIORITIES:
            raise ValueError(f"drafting_priority must be one of {_DRAFTING_PRIORITIES}")
        return v


class DraftCreateRequest(BaseModel):
    vault_id: int
    title: str = Field(..., min_length=1, max_length=300)
    mode: str
    tier: str = "standard"
    brief: DraftBrief

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, v: str) -> str:
        if v not in DRAFT_MODES:
            raise ValueError(f"mode must be one of {sorted(DRAFT_MODES)}")
        return v

    @field_validator("tier")
    @classmethod
    def _check_tier(cls, v: str) -> str:
        if v not in DRAFT_TIERS:
            raise ValueError(f"tier must be one of {sorted(DRAFT_TIERS)}")
        return v


class DraftUpdateRequest(BaseModel):
    lock_version: int
    title: Optional[str] = Field(None, min_length=1, max_length=300)
    brief: Optional[DraftBrief] = None
    tier: Optional[str] = None

    @field_validator("tier")
    @classmethod
    def _check_tier(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in DRAFT_TIERS:
            raise ValueError(f"tier must be one of {sorted(DRAFT_TIERS)}")
        return v


class LockVersionRequest(BaseModel):
    lock_version: int


class LockedSpan(BaseModel):
    start: int = Field(..., ge=0)
    end: int = Field(..., ge=0)
    sha256: str = Field(..., min_length=64, max_length=64)
    reason: str = Field(..., min_length=1, max_length=500)

    @model_validator(mode="after")
    def _check_range(self) -> "LockedSpan":
        if self.end <= self.start:
            raise ValueError("locked span end must be greater than start")
        return self


class InputUpdateRequest(BaseModel):
    role: Optional[str] = None
    authority: Optional[str] = None
    as_of_date: Optional[str] = None
    clear_as_of_date: bool = False
    locked_spans: Optional[list[LockedSpan]] = None

    @field_validator("role")
    @classmethod
    def _check_role(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in INPUT_ROLES:
            raise ValueError(f"role must be one of {sorted(INPUT_ROLES)}")
        return v

    @field_validator("authority")
    @classmethod
    def _check_authority(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in INPUT_AUTHORITIES:
            raise ValueError(f"authority must be one of {sorted(INPUT_AUTHORITIES)}")
        return v


class RevisionCreateRequest(BaseModel):
    base_revision_id: Optional[int] = Field(...)
    lock_version: int
    content_md: str = Field(..., min_length=1)

    @field_validator("content_md")
    @classmethod
    def _check_content_md_length(cls, v: str) -> str:
        # Checked dynamically against the live setting (not baked into a
        # `Field(max_length=...)` at import time) so a test or operator
        # change to the setting takes effect immediately. Reuses the
        # existing Draft Room content-size ceiling rather than inventing a
        # new config knob; this is a defense-in-depth cap at creation time —
        # the promotion path enforces the vault's actual byte-size limit
        # (`settings.max_file_size_mb`) against the rendered `.md` bytes
        # regardless of how the revision was created (manual or pipeline).
        max_chars = settings.draft_max_total_parsed_chars
        if len(v) > max_chars:
            raise ValueError(f"content_md must not exceed {max_chars} characters")
        return v


def _validate_start_stage(value: Optional[str]) -> Optional[str]:
    """Reject any stage a user may not select — ``assemble`` above all."""
    if value is None:
        return None
    if value not in _START_STAGES:
        raise ValueError(f"start_stage must be one of {list(_START_STAGES)}")
    return value


class CompileRequest(BaseModel):
    """SPEC section 8.1. ``base_revision_id`` is required but may be null, and
    is null only when the draft has no current revision."""

    base_revision_id: Optional[int] = Field(...)
    lock_version: int
    start_stage: str = _DEFAULT_START_STAGE

    @field_validator("start_stage")
    @classmethod
    def _check_start_stage(cls, v: str) -> str:
        return _validate_start_stage(v)  # type: ignore[return-value]


class RetryJobRequest(BaseModel):
    """SPEC section 8.1. Omitting ``start_stage`` restarts at the failed or
    incomplete stage; an Assemble failure normalizes to ``fact``."""

    start_stage: Optional[str] = None

    @field_validator("start_stage")
    @classmethod
    def _check_start_stage(cls, v: Optional[str]) -> Optional[str]:
        return _validate_start_stage(v)


class FindingDispositionRequest(BaseModel):
    """SPEC section 8.2. ``note`` is the user's own reason; it is required and
    must be non-empty for ``waive``."""

    action: str
    base_revision_id: Optional[int] = Field(...)
    lock_version: int
    note: Optional[str] = Field(None, max_length=2000)

    @field_validator("action")
    @classmethod
    def _check_action(cls, v: str) -> str:
        if v not in ("apply", "dismiss", "waive"):
            raise ValueError("action must be one of ['apply', 'dismiss', 'waive']")
        return v


class ReadyRequest(BaseModel):
    lock_version: int
    acknowledge_source_only: bool = False


class PromoteRequest(BaseModel):
    """SPEC sections 3.4, 6.4, 8.2, issue #437.

    The destination vault is always ``draft.vault_id`` — a body-supplied
    ``vault_id`` is deliberately not accepted, so promotion can never write
    into a vault other than the one the draft itself belongs to.
    ``source_type`` is validated in the route (not here) against
    :data:`_PROMOTE_SOURCE_TYPES` so an invalid value gets the Draft Room
    ``{"detail","code":"validation_failed"}`` envelope rather than the
    framework's default validation-error shape.
    """

    source_type: str
    source_id: int
    title: str = Field(..., min_length=1, max_length=300)
    folder_id: Optional[int] = None
    tag_ids: list[int] = Field(default_factory=list, max_length=_MAX_PROMOTE_TAG_IDS)


class PromoteResponse(BaseModel):
    promotion_id: int
    draft_id: int
    vault_id: int
    source_type: str
    source_id: int
    source_sha256: str
    file_id: int
    filename: str
    created_at: str


class DraftSummary(BaseModel):
    id: int
    vault_id: int
    vault_access: str
    title: str
    mode: str
    status: str
    tier: str
    lock_version: int
    current_revision_id: Optional[int]
    active_job_id: Optional[int]
    input_count: int
    open_blocker_count: int
    created_at: str
    updated_at: str
    ready_at: Optional[str]
    # Additive, backward-compatible fields beyond SPEC section 8.1's
    # DraftSummary list — required by issue #437's Ready acceptance
    # criterion ("show Ready actor/time"), which SPEC 8.1 predates.
    # ``ready_by`` is the existing `drafts.ready_by` column (already written
    # by `_sync_mark_ready`), populated on every DraftSummary the draft was
    # ever marked Ready on. ``ready_by_username`` is resolved best-effort
    # from the users table, but ONLY on the single-draft detail fetch
    # (`_build_detail`) — it is always ``None`` on every `_build_summary`
    # construction (list rows and every other mutation response: create,
    # patch, archive, restore, ready), because `list_drafts` calls
    # `_build_summary` once per row and resolving a username there would be
    # an N+1 query against `users` for every listed draft. It is also
    # ``None`` when the draft was never marked Ready, and when the approving
    # user record no longer exists (a deleted user is never given a
    # fabricated placeholder name) — but the dominant reason a caller sees
    # ``None`` here in practice is simply "this was a list/summary response,
    # not the detail endpoint".
    ready_by: Optional[int]
    ready_by_username: Optional[str]


class DraftInput(BaseModel):
    id: int
    role: str
    authority: str
    as_of_date: Optional[str]
    original_name: str
    extension: str
    media_type: Optional[str]
    size_bytes: int
    content_sha256: str
    parse_status: str
    parse_error: Optional[str]
    parsed_char_count: Optional[int]
    active_parse_job_id: Optional[int]
    last_parse_job_id: Optional[int]
    created_at: str


class DraftInputContent(BaseModel):
    input_id: int
    parse_status: str
    parsed_text: Optional[str]


class DraftJob(BaseModel):
    id: int
    draft_id: int
    job_type: str
    status: str
    start_stage: Optional[str]
    active_stage: Optional[str]
    progress_percent: float
    model_call_count: int
    max_model_calls: int
    retry_count: int
    # Compile-gate and retry-lineage fields. Without these a client cannot see
    # the resume-gate fingerprint a retry will be judged against, nor which
    # parent a retry descends from, so an inherited-checkpoint run is
    # indistinguishable from a full recompile.
    parent_job_id: Optional[int]
    attempt_no: int
    compile_input_sha256: Optional[str]
    prompt_bundle_version: Optional[str]
    timeout_seconds: int
    cancel_requested_at: Optional[str]
    heartbeat_at: Optional[str]
    error_code: Optional[str]
    error_message: Optional[str]
    created_at: str
    started_at: Optional[str]
    completed_at: Optional[str]


class DraftRevisionSummary(BaseModel):
    id: int
    revision_no: int
    parent_revision_id: Optional[int]
    job_id: Optional[int]
    source: str
    content_sha256: str
    fact_status: str
    is_current: bool
    created_by: Optional[int]
    created_at: str


class DraftRevisionDetail(BaseModel):
    summary: DraftRevisionSummary
    content_md: str
    sections: list[Any]
    citations: list[Any]
    qa_summary: dict[str, Any]


class DraftDetail(BaseModel):
    summary: DraftSummary
    brief: dict[str, Any]
    inputs: list[DraftInput]
    current_revision_summary: Optional[DraftRevisionSummary]
    active_compile_job: Optional[DraftJob]
    revision_count: int
    evidence_count: int
    claim_counts_by_status: dict[str, int]
    finding_counts_by_severity: dict[str, int]


class DraftInputUploadResponse(BaseModel):
    input: DraftInput
    job: DraftJob


class DraftStage(BaseModel):
    """One immutable compile-stage attempt (SPEC section 8.1).

    ``content_md`` is populated only when the caller passes
    ``include_content=true``; ``artifact`` is the stage's validated structured
    artifact, decoded from its stored canonical JSON.
    """

    id: int
    job_id: int
    stage: str
    attempt: int
    status: str
    input_sha256: str
    artifact_sha256: Optional[str]
    candidate_sha256: Optional[str]
    semantic_changed: bool
    prompt_id: Optional[str]
    prompt_version: Optional[str]
    prompt_sha256: Optional[str]
    model_name: Optional[str]
    temperature: Optional[float]
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    error_code: Optional[str]
    error_message: Optional[str]
    started_at: Optional[str]
    completed_at: Optional[str]
    artifact: Any
    content_md: Optional[str] = None


class DraftEvidence(BaseModel):
    """A retrieval-time evidence snapshot. Carries display metadata and the
    snapshotted passage only — never a storage path or a secret."""

    id: int
    job_id: int
    label: str
    source_kind: str
    title: str
    passage: str
    passage_sha256: str
    source_content_sha256: str
    draft_input_id: Optional[int]
    file_id: Optional[int]
    wiki_page_id: Optional[int]
    wiki_claim_id: Optional[int]
    kms_entry_id: Optional[int]
    chunk_uid: Optional[str]
    page_number: Optional[int]
    section: Optional[str]
    retrieval_score: Optional[float]
    authority: str
    as_of_date: Optional[str]
    source_updated_at: Optional[str]
    source_deleted_at: Optional[str]
    source_deleted: bool


class DraftClaimSource(BaseModel):
    """One evidence citation on a claim.

    ``lexical_overlap_score`` is a per-citation lexical diagnostic. SPEC
    section 12.3 forbids presenting it as claim confidence, factual
    confidence, support probability, verification, or entailment, and this is
    the ONLY score name on the Draft Room wire.
    """

    id: int
    claim_id: int
    evidence_id: int
    relationship: str
    exact_quote: str
    passage_start: Optional[int]
    passage_end: Optional[int]
    lexical_overlap_score: Optional[float]


class DraftClaim(BaseModel):
    id: int
    revision_id: int
    ordinal: int
    claim_text: str
    # NULL when the claim has no verifiable span (issue #517, DRAFT-010).
    claim_sha256: Optional[str]
    span_start: Optional[int]
    span_end: Optional[int]
    claim_type: str
    status: str
    severity: str
    rationale: str
    retrieval_audit: Any
    resolution: str
    resolved_by: Optional[int]
    resolved_at: Optional[str]
    resolution_note: Optional[str]
    sources: list[DraftClaimSource]


class DraftFinding(BaseModel):
    """A finding plus its disposition eligibility (SPEC section 8.2).

    The flags mirror the guards the disposition route actually enforces
    (issue #788), so a client never offers an action the server refuses:

    * ``can_apply`` requires an open finding with a suggestion and span, the
      finding raised against the draft's **current** revision, a draft status
      the apply path accepts (``_APPLY_FINDING_ALLOWED_PRIOR_STATUSES``), and
      no active compile job.
    * ``can_dismiss`` is False for every blocker — blockers may only be applied
      or validly waived — and False once the draft is archived.
    * ``can_waive`` additionally requires ``waivable`` and, like dismiss, an
      unarchived draft.
    """

    id: int
    draft_id: int
    revision_id: Optional[int]
    job_id: Optional[int]
    stage: str
    rule_id: str
    rule_version: str
    category: str
    severity: str
    status: str
    waivable: bool
    message: str
    original_text: Optional[str]
    suggestion: Optional[str]
    span_start: Optional[int]
    span_end: Optional[int]
    span_text_sha256: Optional[str]
    resolved_by: Optional[int]
    resolved_at: Optional[str]
    resolution_note: Optional[str]
    waiver_rule_version: Optional[str]
    waiver_text_sha256: Optional[str]
    created_at: str
    can_apply: bool
    can_dismiss: bool
    can_waive: bool


class FindingDispositionResponse(BaseModel):
    finding: DraftFinding
    revision: Optional[DraftRevisionSummary]


class DraftRoomCapabilities(BaseModel):
    enabled: bool
    modes: list[str]
    tiers: list[str]
    piece_types: list[str]
    transformation_strengths: list[str]
    limits: dict[str, Any]
    export_formats: list[str]
    logical_model_modes: list[str]
    default_logical_mode: str
    compile_start_stages: list[str]
    compile_stage_order: list[str]
    prompt_bundle_version: str
    editorial_gates_installed: bool
    compile_available: bool
    upload_available: bool
    findings_available: bool
    claims_available: bool
    evidence_available: bool
    ready_available: bool
    promote_available: bool


class PaginatedResponse(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    per_page: int


# ── record -> response conversions ──────────────────────────────────────────


def _to_draft_input(
    record: DraftInputRecord,
    active_parse_job_id: Optional[int],
    last_parse_job_id: Optional[int],
) -> DraftInput:
    return DraftInput(
        id=record.id,
        role=record.role,
        authority=record.authority,
        as_of_date=record.as_of_date,
        original_name=record.original_name,
        extension=record.extension,
        media_type=record.media_type,
        size_bytes=record.size_bytes,
        content_sha256=record.content_sha256,
        parse_status=record.parse_status,
        parse_error=record.parse_error,
        parsed_char_count=record.parsed_char_count,
        active_parse_job_id=active_parse_job_id,
        last_parse_job_id=last_parse_job_id,
        created_at=record.created_at,
    )


def _to_job(record: DraftJobRecord) -> DraftJob:
    return DraftJob(
        id=record.id,
        draft_id=record.draft_id,
        job_type=record.job_type,
        status=record.status,
        start_stage=record.start_stage,
        active_stage=record.active_stage,
        progress_percent=record.progress_percent,
        model_call_count=record.model_call_count,
        max_model_calls=record.max_model_calls,
        retry_count=record.retry_count,
        parent_job_id=record.parent_job_id,
        attempt_no=record.attempt_no,
        compile_input_sha256=record.compile_input_sha256,
        prompt_bundle_version=record.prompt_bundle_version,
        timeout_seconds=record.timeout_seconds,
        cancel_requested_at=record.cancel_requested_at,
        heartbeat_at=record.heartbeat_at,
        error_code=record.error_code,
        error_message=record.error_message,
        created_at=record.created_at,
        started_at=record.started_at,
        completed_at=record.completed_at,
    )


def _to_revision_summary(record: DraftRevisionRecord) -> DraftRevisionSummary:
    return DraftRevisionSummary(
        id=record.id,
        revision_no=record.revision_no,
        parent_revision_id=record.parent_revision_id,
        job_id=record.job_id,
        source=record.source,
        content_sha256=record.content_sha256,
        fact_status=record.fact_status,
        is_current=bool(record.is_current),
        created_by=record.created_by,
        created_at=record.created_at,
    )


def _to_revision_detail(record: DraftRevisionRecord) -> DraftRevisionDetail:
    return DraftRevisionDetail(
        summary=_to_revision_summary(record),
        content_md=record.content_md or "",
        sections=json.loads(record.sections_json or "[]"),
        citations=json.loads(record.citations_json or "[]"),
        qa_summary=json.loads(record.qa_summary_json or "{}"),
    )


def _json_or(raw: Optional[str], default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _to_stage(record: DraftStageRecord, *, include_content: bool) -> DraftStage:
    return DraftStage(
        id=record.id,
        job_id=record.job_id,
        stage=record.stage,
        attempt=record.attempt,
        status=record.status,
        input_sha256=record.input_sha256,
        artifact_sha256=record.artifact_sha256,
        candidate_sha256=record.candidate_sha256,
        semantic_changed=bool(record.semantic_changed),
        prompt_id=record.prompt_id,
        prompt_version=record.prompt_version,
        prompt_sha256=record.prompt_sha256,
        model_name=record.model_name,
        temperature=record.temperature,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
        error_code=record.error_code,
        error_message=record.error_message,
        started_at=record.started_at,
        completed_at=record.completed_at,
        artifact=_json_or(record.artifact_json, {}),
        content_md=record.content_md if include_content else None,
    )


def _to_evidence(record: DraftEvidenceRecord) -> DraftEvidence:
    return DraftEvidence(
        id=record.id,
        job_id=record.job_id,
        label=record.label,
        source_kind=record.source_kind,
        title=record.title,
        passage=record.passage,
        passage_sha256=record.passage_sha256,
        source_content_sha256=record.source_content_sha256,
        draft_input_id=record.draft_input_id,
        file_id=record.file_id,
        wiki_page_id=record.wiki_page_id,
        wiki_claim_id=record.wiki_claim_id,
        kms_entry_id=record.kms_entry_id,
        chunk_uid=record.chunk_uid,
        page_number=record.page_number,
        section=record.section,
        retrieval_score=record.retrieval_score,
        authority=record.authority,
        as_of_date=record.as_of_date,
        source_updated_at=record.source_updated_at,
        source_deleted_at=record.source_deleted_at,
        source_deleted=record.source_deleted_at is not None,
    )


def _to_claim_source(record: DraftClaimSourceRecord) -> DraftClaimSource:
    return DraftClaimSource(
        id=record.id,
        claim_id=record.claim_id,
        evidence_id=record.evidence_id,
        relationship=record.relationship,
        exact_quote=record.exact_quote,
        passage_start=record.passage_start,
        passage_end=record.passage_end,
        lexical_overlap_score=record.lexical_overlap_score,
    )


def _to_claim(
    record: DraftClaimRecord, sources: list[DraftClaimSourceRecord]
) -> DraftClaim:
    return DraftClaim(
        id=record.id,
        revision_id=record.revision_id,
        ordinal=record.ordinal,
        claim_text=record.claim_text,
        claim_sha256=record.claim_sha256,
        span_start=record.span_start,
        span_end=record.span_end,
        claim_type=record.claim_type,
        status=record.status,
        severity=record.severity,
        rationale=record.rationale,
        retrieval_audit=_json_or(record.retrieval_audit_json, {}),
        resolution=record.resolution,
        resolved_by=record.resolved_by,
        resolved_at=record.resolved_at,
        resolution_note=record.resolution_note,
        sources=[_to_claim_source(s) for s in sources],
    )


def _to_finding(
    record: DraftFindingRecord,
    *,
    current_revision_id: Optional[int] = None,
    draft_status: Optional[str] = None,
    has_active_compile: bool = False,
) -> DraftFinding:
    """Render a finding with disposition flags the route can actually honor.

    ``can_apply``/``can_dismiss``/``can_waive`` agree with the disposition
    route's guards (issue #788): apply additionally requires revision
    currency, a draft status the apply path accepts, and no active compile;
    dismiss/waive are refused only on archived drafts. Parameter defaults
    are asymmetric by design: ``draft_status=None`` keeps the legacy
    status-blind behavior for callers that pass nothing, while
    ``current_revision_id=None`` yields ``can_apply=False`` — a caller that
    cannot determine the current revision must not advertise apply (the
    route 409s ``finding_revision_stale``).
    """
    is_open = record.status == "open"
    is_blocker = record.severity == "blocker"
    return DraftFinding(
        id=record.id,
        draft_id=record.draft_id,
        revision_id=record.revision_id,
        job_id=record.job_id,
        stage=record.stage,
        rule_id=record.rule_id,
        rule_version=record.rule_version,
        category=record.category,
        severity=record.severity,
        status=record.status,
        waivable=bool(record.waivable),
        message=record.message,
        original_text=record.original_text,
        suggestion=record.suggestion,
        span_start=record.span_start,
        span_end=record.span_end,
        span_text_sha256=record.span_text_sha256,
        resolved_by=record.resolved_by,
        resolved_at=record.resolved_at,
        resolution_note=record.resolution_note,
        waiver_rule_version=record.waiver_rule_version,
        waiver_text_sha256=record.waiver_text_sha256,
        created_at=record.created_at,
        can_apply=bool(
            is_open
            and record.suggestion is not None
            and record.span_start is not None
            and record.span_end is not None
            and record.revision_id is not None
            and record.revision_id == current_revision_id
            and (
                draft_status is None
                or draft_status in _APPLY_FINDING_ALLOWED_PRIOR_STATUSES
            )
            and not has_active_compile
        ),
        # SPEC section 8.2: dismiss is allowed only for non-blockers; the
        # store refuses every disposition on an archived draft.
        can_dismiss=bool(
            is_open
            and not is_blocker
            and (draft_status is None or draft_status != "archived")
        ),
        can_waive=bool(
            is_open
            and record.waivable
            and (draft_status is None or draft_status != "archived")
        ),
    )


def _sync_active_job(
    store: DraftStore, *, draft_id: int, owner_id: int
) -> Optional[DraftJobRecord]:
    """The draft's one active (pending/running) job, if any. Sync — call via ``to_thread``."""
    for job_status in ("running", "pending"):
        jobs, _total = store.list_jobs(
            draft_id=draft_id, owner_id=owner_id, status=job_status, page=1, per_page=1
        )
        if jobs:
            return jobs[0]
    return None


def _sync_active_compile_job(
    store: DraftStore, *, draft_id: int, owner_id: int
) -> Optional[DraftJobRecord]:
    """The draft's one active ``compile`` job, if any. Sync — via ``to_thread``."""
    for job_status in ("running", "pending"):
        jobs, _total = store.list_jobs(
            draft_id=draft_id,
            owner_id=owner_id,
            job_type="compile",
            status=job_status,
            page=1,
            per_page=1,
        )
        if jobs:
            return jobs[0]
    return None


# ── scoped counters ──────────────────────────────────────────────────────────
#
# Every counter below constrains through the owning draft (SPEC section 9.1
# rule 5) — a child ID is never globally sufficient authorization. They exist
# because ``DraftStore`` ships paged list accessors but no COUNT accessors, and
# a listing contract of ``{items, total, page, per_page}`` needs a real total
# that does not require materializing the rows.


def _sync_open_blocker_count(
    conn: sqlite3.Connection, draft_id: int, *, current_revision_id: Optional[int]
) -> int:
    """Open blockers applicable to the draft's CURRENT revision (issue #516 /
    DRAFT-020). Blockers are revision-scoped: a historical (superseded-
    revision) open blocker must neither gate Ready nor inflate this count —
    only findings raised against the current revision block it. A draft with
    no current revision has no applicable blockers by definition."""
    if current_revision_id is None:
        return 0
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM draft_findings "
            "WHERE draft_id = ? AND revision_id = ? "
            "AND severity = 'blocker' AND status = 'open'",
            (draft_id, current_revision_id),
        ).fetchone()[0]
    )


def _sync_count_stages(conn: sqlite3.Connection, *, job_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM draft_job_stages WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
    )


def _sync_count_evidence(conn: sqlite3.Connection, *, job_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM draft_evidence WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
    )


def _sync_ledger_counts(
    conn: sqlite3.Connection, *, draft_id: int, current_revision_id: Optional[int]
) -> dict[str, Any]:
    """Evidence/claim/finding roll-ups for ``GET /drafts/{id}`` detail.

    Open findings are counted revision-scoped (issue #516 / DRAFT-020):
    ``finding_counts_by_severity`` reflects only findings applicable to the
    draft's CURRENT revision — historical open findings stay visible through
    the findings list endpoints but no longer inflate the detail roll-up. A
    draft with no current revision has no applicable findings."""
    finding_counts: dict[str, int] = {}
    if current_revision_id is not None:
        for row in conn.execute(
            "SELECT severity, COUNT(*) FROM draft_findings "
            "WHERE draft_id = ? AND revision_id = ? AND status = 'open' "
            "GROUP BY severity",
            (draft_id, current_revision_id),
        ).fetchall():
            finding_counts[str(row[0])] = int(row[1])

    claim_counts: dict[str, int] = {}
    evidence_count = 0
    if current_revision_id is not None:
        for row in conn.execute(
            "SELECT status, COUNT(*) FROM draft_claims WHERE revision_id = ? "
            "GROUP BY status",
            (current_revision_id,),
        ).fetchall():
            claim_counts[str(row[0])] = int(row[1])
        evidence_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM draft_evidence e "
                "WHERE e.job_id = (SELECT job_id FROM draft_revisions WHERE id = ?)",
                (current_revision_id,),
            ).fetchone()[0]
        )
    return {
        "evidence_count": evidence_count,
        "claim_counts_by_status": claim_counts,
        "finding_counts_by_severity": finding_counts,
    }


def _sync_resolve_username(
    conn: sqlite3.Connection, user_id: Optional[int]
) -> Optional[str]:
    """Best-effort ``users.id -> users.username`` lookup for display only.

    Returns ``None`` when ``user_id`` is ``None`` (nothing to resolve) or when
    no such user row exists (the account was deleted since) — never a
    fabricated placeholder. Mirrors the plain ``SELECT username FROM users
    WHERE id = ?`` pattern already used for this exact lookup elsewhere in
    the codebase (e.g. ``app.api.routes.organizations``); no shared
    id-to-username helper exists in this repo to reuse instead.
    """
    if user_id is None:
        return None
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    return None if row is None else str(row["username"])


def _sync_summary_extras(
    conn: sqlite3.Connection, store: DraftStore, draft: DraftRecord
) -> dict[str, Any]:
    current = store.get_current_revision(draft_id=draft.id, owner_id=draft.created_by)
    inputs = store.list_inputs(draft_id=draft.id, owner_id=draft.created_by)
    active_job = _sync_active_job(store, draft_id=draft.id, owner_id=draft.created_by)
    return {
        "current_revision_id": current.id if current else None,
        "active_job_id": active_job.id if active_job else None,
        "input_count": len(inputs),
        "open_blocker_count": _sync_open_blocker_count(
            conn, draft.id, current_revision_id=current.id if current else None
        ),
    }


def _sync_detail_extras(
    conn: sqlite3.Connection, store: DraftStore, draft: DraftRecord
) -> dict[str, Any]:
    inputs = store.list_inputs(draft_id=draft.id, owner_id=draft.created_by)
    input_rows = [
        (
            record,
            store.get_active_parse_job_id(record.id),
            store.get_last_parse_job_id(record.id),
        )
        for record in inputs
    ]
    current = store.get_current_revision(draft_id=draft.id, owner_id=draft.created_by)
    active_job = _sync_active_job(store, draft_id=draft.id, owner_id=draft.created_by)
    active_compile = _sync_active_compile_job(
        store, draft_id=draft.id, owner_id=draft.created_by
    )
    return {
        "inputs": input_rows,
        "current": current,
        "active_job": active_job,
        "active_compile_job": active_compile,
        "revision_count": store.count_revisions(draft.id),
        "open_blocker_count": _sync_open_blocker_count(
            conn, draft.id, current_revision_id=current.id if current else None
        ),
        "ledger": _sync_ledger_counts(
            conn,
            draft_id=draft.id,
            current_revision_id=current.id if current else None,
        ),
        # Resolved only here (the single-draft detail fetch), never in
        # `_sync_summary_extras` — that one backs `list_drafts`, which calls
        # `_build_summary` once per row, so joining/looking up a username
        # there would be an N+1 query against `users` for every listed
        # draft. The list endpoint still reports `ready_by` (already on the
        # loaded `DraftRecord`, no extra query) and leaves the display name
        # `None`.
        "ready_by_username": _sync_resolve_username(conn, draft.ready_by),
    }


async def _build_summary(
    conn: sqlite3.Connection,
    store: DraftStore,
    draft: DraftRecord,
    evaluate: Callable,
    user: dict,
) -> DraftSummary:
    extras = await to_thread_on_connection(conn, _sync_summary_extras, conn, store, draft)
    vault_access = await _vault_access_label(evaluate, user, draft.vault_id)
    return DraftSummary(
        id=draft.id,
        vault_id=draft.vault_id,
        vault_access=vault_access,
        title=draft.title,
        mode=draft.mode,
        status=draft.status,
        tier=draft.tier,
        lock_version=draft.lock_version,
        current_revision_id=extras["current_revision_id"],
        active_job_id=extras["active_job_id"],
        input_count=extras["input_count"],
        open_blocker_count=extras["open_blocker_count"],
        created_at=draft.created_at,
        updated_at=draft.updated_at,
        ready_at=draft.ready_at,
        ready_by=draft.ready_by,
        # Not resolved here: this backs `list_drafts`, which calls
        # `_build_summary` once per row — resolving a username here would be
        # an N+1 `users` lookup. See `_build_detail` for the single-draft
        # fetch where the join cost is fine.
        ready_by_username=None,
    )


async def _build_detail(
    conn: sqlite3.Connection,
    store: DraftStore,
    draft: DraftRecord,
    evaluate: Callable,
    user: dict,
) -> DraftDetail:
    extras = await to_thread_on_connection(conn, _sync_detail_extras, conn, store, draft)
    vault_access = await _vault_access_label(evaluate, user, draft.vault_id)
    current = extras["current"]
    active_job = extras["active_job"]
    summary = DraftSummary(
        id=draft.id,
        vault_id=draft.vault_id,
        vault_access=vault_access,
        title=draft.title,
        mode=draft.mode,
        status=draft.status,
        tier=draft.tier,
        lock_version=draft.lock_version,
        current_revision_id=current.id if current else None,
        active_job_id=active_job.id if active_job else None,
        input_count=len(extras["inputs"]),
        open_blocker_count=extras["open_blocker_count"],
        created_at=draft.created_at,
        updated_at=draft.updated_at,
        ready_at=draft.ready_at,
        ready_by=draft.ready_by,
        ready_by_username=extras["ready_by_username"],
    )
    active_compile = extras["active_compile_job"]
    ledger = extras["ledger"]
    return DraftDetail(
        summary=summary,
        brief=json.loads(draft.brief_json or "{}"),
        inputs=[_to_draft_input(*row) for row in extras["inputs"]],
        current_revision_summary=_to_revision_summary(current) if current else None,
        active_compile_job=_to_job(active_compile) if active_compile else None,
        revision_count=extras["revision_count"],
        evidence_count=ledger["evidence_count"],
        claim_counts_by_status=ledger["claim_counts_by_status"],
        finding_counts_by_severity=ledger["finding_counts_by_severity"],
    )


def _validate_locked_spans(spans: list[LockedSpan], parsed_text: Optional[str]) -> str:
    """Validate bounds/non-overlap/hash equality against the input's parsed text.

    Raises:
        DraftRoomHTTPError: 422 for out-of-bounds/overlapping spans (or spans
            supplied against an input with no parsed text yet), 409 when a
            span's hash no longer matches the current text (SPEC section 7).
    """
    if not spans:
        return "[]"
    if parsed_text is None:
        raise DraftRoomHTTPError(
            422,
            "input has no parsed text to validate locked spans against",
            "locked_spans_invalid",
        )
    text_len = len(parsed_text)
    ordered = sorted(spans, key=lambda s: s.start)
    prev_end = -1
    for span in ordered:
        if span.start < 0 or span.end > text_len:
            raise DraftRoomHTTPError(
                422, "locked span is out of bounds", "locked_spans_invalid"
            )
        if span.start < prev_end:
            raise DraftRoomHTTPError(
                422, "locked spans must not overlap", "locked_spans_invalid"
            )
        prev_end = span.end
        actual = sha256_text(parsed_text[span.start : span.end])
        if actual != span.sha256.lower():
            raise DraftRoomHTTPError(
                409,
                "locked span hash does not match current input text",
                "locked_spans_stale",
            )
    return json.dumps(
        [s.model_dump() for s in spans], sort_keys=True, separators=(",", ":")
    )


async def _delete_input_row_best_effort(
    store: DraftStore, *, draft_id: int, owner_id: int, input_id: int
) -> None:
    """Best-effort rollback of a reserved input row after a later upload step fails.

    Uses ``best_effort=True``: the row was created by this same request and its
    bytes have already been discarded, so the in-use / active-job refusal guards
    do not apply. Applying them here would strand a row whose file is gone and
    permanently 409 the owner's re-upload on ``UNIQUE(draft_id, content_sha256)``.
    """
    try:
        await asyncio.to_thread(
            store.delete_input_row,
            draft_id=draft_id,
            owner_id=owner_id,
            input_id=input_id,
            best_effort=True,
        )
    except DraftStoreError:
        logger.error(
            "draft_room: rollback delete_input_row failed draft_id=%s input_id=%s",
            draft_id,
            input_id,
        )


#: Upper bound on how long a cancelled upload request waits for its detached
#: commit task to settle (finalize → enqueue → compensation) before
#: propagating the cancellation anyway. The deadline is anchored at the FIRST
#: cancellation and never restarted by repeated cancels (issue #913, plan R2b).
_UPLOAD_COMMIT_DRAIN_SECONDS = 30.0

#: Upper bound on the compensation's own runtime once shielded (mirrors
#: ``draft_promotion._COMPENSATION_TIMEOUT_SECONDS``).
_UPLOAD_COMPENSATE_TIMEOUT_SECONDS = 30.0

#: Strong references to in-flight detached upload commit tasks so CPython
#: cannot garbage-collect them mid-flight (plan R2b / check C21).
_INFLIGHT_UPLOAD_COMMITS: set["asyncio.Task[Any]"] = set()


async def drain_inflight_upload_commits(timeout: float = 10.0) -> None:
    """Shutdown drain for detached upload commit tasks (review PRR-020).

    Waits (bounded) for in-flight commit tasks to settle so lifespan closes
    the pool only after every commit/compensation decided its outcome; tasks
    still pending at the deadline are left to loop teardown + startup
    recovery, and the abandonment is logged for operators.
    """
    if not _INFLIGHT_UPLOAD_COMMITS:
        return
    _done, pending = await asyncio.wait(set(_INFLIGHT_UPLOAD_COMMITS), timeout=timeout)
    if pending:
        logger.error(
            "draft_room: %d upload commit task(s) still in flight at "
            "shutdown after %ss — their outcomes belong to startup recovery",
            len(pending),
            timeout,
        )


def _consume_upload_commit(
    task: "asyncio.Task[Any]", *, draft_id: int, input_id: int
) -> None:
    """Detach the strong reference and consume the outcome (plan R2b).

    Retrieving the exception here (class name only — never payload text,
    paths, or manuscript content) is what prevents "Task exception was never
    retrieved" for failures that outlive the request.
    """
    _INFLIGHT_UPLOAD_COMMITS.discard(task)
    if task.cancelled():
        # Review BOT-02: a commit cancelled mid-flight (loop shutdown) has
        # already run its shielded cleanup; leave one operator record.
        logger.warning(
            "draft_room: upload commit task cancelled (draft_id=%s input_id=%s)",
            draft_id,
            input_id,
        )
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "draft_room: upload commit task failed: %s (draft_id=%s input_id=%s)",
            type(exc).__name__,
            draft_id,
            input_id,
        )


async def _compensate_upload_enrollment(
    db_pool: SQLiteConnectionPool,
    storage: "DraftInputStorage",
    *,
    draft_id: int,
    owner_id: int,
    input_id: int,
    relpath: str,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Roll back a failed upload commit: unlink the finalized bytes and the
    reserved input row (#913).

    Each step catches ``CancelledError`` separately from ``Exception``: a
    native ``task.cancel()`` delivered at an await is recorded and RE-RAISED
    after both steps have run, so a cancel landing on the unlink cannot skip
    the row rollback and no cancel is ever swallowed (a cancel landing on the
    row delete's own await abandons that delete; the row is then left for
    startup recovery). There is deliberately NO inner ``CancelScope`` here: the
    caller's ``move_on_after(_UPLOAD_COMPENSATE_TIMEOUT_SECONDS, shield=True)``
    is the bound, and an inner shield would block that deadline from ever
    being delivered (review PRR-004 — the sibling ``draft_promotion``
    compensation correctly carries the bound on its own wrapper only).

    The row delete reuses ``conn`` — the commit task's still-open pooled
    connection — when provided (review PRR-019: a failing upload must not
    stack a third pool checkout on top of the two already held); otherwise it
    checks out its own ASYNC pooled connection (review PRR-001: never a
    synchronous on-loop checkout, never the request's connection).
    """
    cancelled: Optional[BaseException] = None
    try:
        await asyncio.to_thread(
            lambda: storage.resolve(relpath).unlink(missing_ok=True)
        )
    except asyncio.CancelledError as exc:
        cancelled = exc
    except Exception:
        logger.error(
            "draft_room: upload commit rollback unlink failed draft_id=%s input_id=%s",
            draft_id,
            input_id,
        )
    try:
        if conn is not None:
            await _delete_input_row_best_effort(
                DraftStore(conn),
                draft_id=draft_id,
                owner_id=owner_id,
                input_id=input_id,
            )
        else:
            async with db_pool.connection_async() as rollback_conn:
                await _delete_input_row_best_effort(
                    DraftStore(rollback_conn),
                    draft_id=draft_id,
                    owner_id=owner_id,
                    input_id=input_id,
                )
    except asyncio.CancelledError as exc:
        if cancelled is None:
            cancelled = exc
    except Exception:
        logger.error(
            "draft_room: upload commit rollback input-row delete failed "
            "draft_id=%s input_id=%s",
            draft_id,
            input_id,
        )
    if cancelled is not None:
        raise cancelled


async def _compensate_upload_enrollment_shielded(
    db_pool: SQLiteConnectionPool,
    storage: "DraftInputStorage",
    *,
    draft_id: int,
    owner_id: int,
    input_id: int,
    relpath: str,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Bounded wrapper around :func:`_compensate_upload_enrollment`.

    ``anyio.CancelScope(shield=True)`` is the primitive that actually
    protects a block from an already-cancelled outer scope (Starlette
    delivers a dropped connection as anyio task-group cancellation, which
    re-raises at the next checkpoint regardless of ``asyncio.shield``) — the
    same reason ``draft_promotion`` shields its own compensation.
    """
    with anyio.move_on_after(_UPLOAD_COMPENSATE_TIMEOUT_SECONDS, shield=True):
        await _compensate_upload_enrollment(
            db_pool,
            storage,
            draft_id=draft_id,
            owner_id=owner_id,
            input_id=input_id,
            relpath=relpath,
            conn=conn,
        )
        return
    logger.warning(
        "draft_room: upload commit rollback timed out after %ss "
        "(draft_id=%s input_id=%s) — an orphan may exist",
        _UPLOAD_COMPENSATE_TIMEOUT_SECONDS,
        draft_id,
        input_id,
    )


def _export_filename(title: str, revision_no: int, tag: str) -> str:
    """Filesystem-safe export name preserving as much of the title as possible.

    ``secure_filename`` strips client *paths* (``os.path.basename`` first), so
    feeding it a raw title would silently drop everything before a ``/`` or
    ``\\`` (issue #789: ``A/B test results`` exported as
    ``B_test_results-rev1-REVIEW.md``). In a title the separator is content,
    not a path, so it is rewritten to an underscore before sanitizing; the
    ASCII-safe name itself is unchanged for pure-ASCII separator-free titles.
    """
    folded = fold_title_separators(title)
    safe_title = secure_filename(folded.replace(" ", "_")) or "draft"
    base = f"{safe_title}-rev{revision_no}"
    if tag:
        base = f"{base}-{tag}"
    return f"{base}.md"


# ── paged listing helper ─────────────────────────────────────────────────────


def _scan_filtered(
    fetch: Callable[[int, int], list[T]],
    keep: Callable[[T], bool],
    *,
    page: int,
    per_page: int,
) -> tuple[list[T], int]:
    """Page a store listing that needs a filter the store does not express.

    Reads exclusively through the store's ``limit``/``offset`` accessors, in
    :data:`_LIST_SCAN_CHUNK`-sized pages, stopping at
    :data:`_MAX_LIST_SCAN_ROWS`. Returns ``(page_items, total_matched)``.
    """
    matched: list[T] = []
    offset = 0
    while offset < _MAX_LIST_SCAN_ROWS:
        chunk = fetch(_LIST_SCAN_CHUNK, offset)
        if not chunk:
            break
        matched.extend(row for row in chunk if keep(row))
        if len(chunk) < _LIST_SCAN_CHUNK:
            break
        offset += _LIST_SCAN_CHUNK
    start = max(page - 1, 0) * per_page
    return matched[start : start + per_page], len(matched)


# ── idempotency and request fingerprints (SPEC section 8.2) ──────────────────


def _validate_idempotency_key(raw: Optional[str]) -> Optional[str]:
    """Validate the ``Idempotency-Key`` header: ASCII, 1-128, printable."""
    if raw is None:
        return None
    if not (1 <= len(raw) <= 128):
        raise DraftRoomHTTPError(
            422,
            "idempotency-key must be 1 to 128 characters",
            "invalid_idempotency_key",
        )
    if not raw.isascii() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        raise DraftRoomHTTPError(
            422,
            "idempotency-key must contain only printable ascii characters",
            "invalid_idempotency_key",
        )
    return raw


def _sync_input_snapshot(store: DraftStore, draft: DraftRecord) -> list[list[Any]]:
    """The draft's inputs reduced to identity + content hashes, ID-ordered."""
    inputs = store.list_inputs(draft_id=draft.id, owner_id=draft.created_by)
    return [
        [r.id, r.role, r.authority, r.content_sha256, r.parsed_text_sha256 or ""]
        for r in sorted(inputs, key=lambda r: r.id)
    ]


def _request_fingerprint(
    *,
    operation: str,
    draft: DraftRecord,
    base_revision_id: Optional[int],
    start_stage: str,
    parent_job_id: Optional[int],
    input_snapshot: list[list[Any]],
) -> str:
    """Canonical fingerprint an ``Idempotency-Key`` is scoped to.

    SPEC section 8.2: "Reusing a key for the same authenticated user and
    identical request fingerprint returns the original job and status; reusing
    it for a different draft, input snapshot, base revision, or requested start
    stage returns 409." Those four dimensions are the payload here, plus the
    operation and prompt-bundle version so a compile and a retry, or two runs
    across a prompt-bundle upgrade, can never alias. The authenticated user is
    not hashed in — it is the other half of the key's scope and is enforced by
    the ``(created_by, idempotency_key)`` unique index.

    ``start_stage`` is the client's *requested* stage, deliberately not the
    server-normalized one: for a fresh compile the normalized value is always
    ``research`` (issue #789), which would alias every requested stage under
    one key. The *compile* fingerprint (checkpoint-resume identity,
    ``_sync_compile_fingerprint``) keeps hashing the normalized stage — the
    two fingerprints answer different questions. A retry hashes the parent
    job's frozen ``input_revision_id`` rather than the live current revision,
    because the retried job itself changes the current revision on success and
    must not invalidate its own replay (issue #789).
    """
    return sha256_text(
        canonical_json(
            {
                "operation": operation,
                "draft_id": draft.id,
                "base_revision_id": base_revision_id,
                "start_stage": start_stage,
                "parent_job_id": parent_job_id,
                "brief_sha256": sha256_text(draft.brief_json or ""),
                "mode": draft.mode,
                "tier": draft.tier,
                "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
                "inputs": input_snapshot,
            }
        )
    )


def _sync_compile_fingerprint(
    store: DraftStore, draft: DraftRecord, *, start_stage: str
) -> str:
    """Recompute the orchestrator's canonical compile fingerprint.

    Must stay byte-identical to ``draft_pipeline._build_context``'s
    ``fingerprint``, which is what the pipeline compares
    ``draft_jobs.compile_input_sha256`` against to decide whether stage
    checkpoints may be resumed (SPEC section 10.1 item 6). If the two ever
    drift, the only consequence is that resume is refused and every stage is
    re-run — the safe direction. ``TestCompileFingerprintParity`` in
    ``tests/draft_room/test_draft_compile_routes.py`` pins the equality
    permanently, for every selectable ``start_stage``.

    The payload itself lives in ``draft_pipeline.compile_fingerprint_payload``
    so the two sides cannot drift field-by-field; only the *sourcing* of the
    values differs (this side reads the route's ``DraftStore``, the pipeline
    side reads its already-built input snapshots). ``start_stage`` is hashed in
    per SPEC section 5.4, so it must be the NORMALIZED value that will be
    written to ``draft_jobs.start_stage`` — the pipeline hashes
    ``job.start_stage``.
    """
    inputs = store.list_inputs(draft_id=draft.id, owner_id=draft.created_by)
    snapshot: list[list[Any]] = []
    for record in sorted(inputs, key=lambda r: r.id):
        parsed_sha = record.parsed_text_sha256
        if not parsed_sha:
            parsed = (
                store.get_input_parsed_text(
                    draft_id=draft.id, owner_id=draft.created_by, input_id=record.id
                )
                or ""
            )
            parsed_sha = sha256_text(parsed)
        snapshot.append(
            [
                record.id,
                record.role,
                record.authority,
                record.as_of_date,
                record.content_sha256,
                parsed_sha,
            ]
        )
    prior = store.get_current_revision(draft_id=draft.id, owner_id=draft.created_by)
    return compile_fingerprint(
        compile_fingerprint_payload(
            draft_id=draft.id,
            vault_id=draft.vault_id,
            brief_hash=sha256_text(draft.brief_json or ""),
            mode=draft.mode,
            tier=draft.tier,
            prior_revision_sha256=prior.content_sha256 if prior else "",
            inputs=snapshot,
        ),
        start_stage,
    )


def _instant_model_label() -> str:
    from app.services.llm_client import instant_endpoint

    return instant_endpoint(settings)[1]


def _instant_url() -> str:
    from app.services.llm_client import instant_endpoint

    return instant_endpoint(settings)[0]


def _model_snapshot() -> dict[str, Any]:
    """Non-secret logical-model identifiers recorded with a compile job.

    SPEC section 9.2: "Persist provider kind, model name, prompt ID/hash,
    temperature and timing for audit. Never persist API keys, authorization
    headers, or secret-bearing endpoint query strings." Only model *names* and
    the logical mode are stored here — no URL, host, or credential.
    """
    return {
        "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
        "logical_modes": {
            "thinking": settings.chat_model or "unconfigured",
            "instant": (
                _instant_model_label() or settings.chat_model or "unconfigured"
            ),
        },
        "default_logical_mode": settings.draft_default_logical_mode,
    }


def _provider_base_url_for_mode(logical_mode: str) -> str:
    """Provider base URL for a logical mode.

    Mirrors ``draft_pipeline._provider_base_url``: SPEC section 14.2 requires
    single-model deployments to work, so an unconfigured ``instant`` endpoint
    degrades to the ``thinking`` one instead of failing. ``editorial`` uses
    its own endpoint when set, else the ``thinking`` one.
    """
    if logical_mode == "editorial":
        return (settings.editorial_chat_url or settings.ollama_chat_url or "").strip()
    if logical_mode == "instant":
        # Topology-aware like draft_pipeline: unified serves Instant from the
        # Thinking pair, so a stale INSTANT_CHAT_URL is never probed/judged.
        return (_instant_url() or settings.ollama_chat_url or "").strip()
    return (settings.ollama_chat_url or "").strip()




_EMPTY_REVISION_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _assert_revision_nonempty(row) -> None:
    """Ready, Export and Promote must refuse an empty revision. A compile
    once approved a zero-character revision whose hash was the SHA-256 of
    the empty string.

    Accepts a DraftRevisionRecord (attribute access) or a dict (key
    access). Text that was not loaded fails closed (409 revision_empty):
    callers must load content_md before calling this.
    """
    if row is None:
        raise DraftRoomHTTPError(
            409, "this revision has no text; it cannot be approved, exported, or promoted",
            "revision_empty",
        )
    if isinstance(row, dict):
        text = row.get("content_md")
        digest = row.get("content_sha256")
    else:
        text = getattr(row, "content_md", None)
        digest = getattr(row, "content_sha256", None)
    if text is None:
        # Content was not loaded, so the revision cannot be judged: fail
        # closed. A summary row reaching this guard would otherwise wave
        # through a whitespace-only revision whose hash is not the
        # empty-string hash. Every route that calls this loads content
        # (include_content=True, or the in-transaction SELECT of content_md).
        raise DraftRoomHTTPError(
            409, "this revision has no text; it cannot be approved, exported, or promoted",
            "revision_empty",
        )
    empty = not text.strip() or digest == _EMPTY_REVISION_SHA256
    if empty:
        raise DraftRoomHTTPError(
            409, "this revision has no text; it cannot be approved, exported, or promoted",
            "revision_empty",
        )


def _assert_rewrite_has_manuscript(draft_id: int, db: sqlite3.Connection) -> None:
    """Reject a rewrite-mode compile with no manuscript-role input at
    enqueue: without a manuscript the whole pipeline runs on an empty
    candidate."""
    row = db.execute(
        "SELECT COUNT(*) FROM draft_inputs WHERE draft_id=? AND role='manuscript'",
        (draft_id,),
    ).fetchone()
    count = row[0] if row else 0
    if not count:
        raise DraftRoomHTTPError(
            422,
            "rewrite-mode compiles require a source with the manuscript role",
            "rewrite_requires_manuscript",
        )



def _assert_provider_policy(*, sensitive: bool) -> None:
    """Enforce the section 9.2 provider-origin allowlist BEFORE enqueue.

    The pipeline re-checks before every model call; this gate stops a job that
    could never legally run from being queued at all. The error never echoes
    the configured allowlist or the rejected endpoint (section 9.2: "Never
    return the allowlist or raw endpoint to non-admin clients").
    """
    for logical_mode in ("thinking", "instant", "editorial"):
        try:
            assert_provider_allowed(
                _provider_base_url_for_mode(logical_mode), sensitive=sensitive
            )
        except ProviderPolicyError as exc:
            raise DraftRoomHTTPError(
                503,
                "the configured model provider is not permitted for this draft",
                exc.code,
            ) from None


# Reachability preflight: the allowlist gate above proves the origin is
# PERMITTED, not that it answers. A compile spends ~10 minutes on Research,
# Outline and Draft before the first editorial (Copy) call; if a provider is
# down, the job must fail at enqueue with a code the dialog can show instead
# of burning the pipeline first (a compile can spend ~10 minutes in Research,
# Outline and Draft before the first editorial call reveals the outage).
_PREFLIGHT_PROBE_TIMEOUT_SECONDS = 4.0


async def _provider_reachable(base_url: str) -> bool:
    """GET /v1/models with a short timeout. Responds even while a model is
    loading (llama.cpp), so this is a liveness check, not a warm one."""
    try:
        # SSRFSafeTransport: these URLs are operator-settable through the
        # settings API; re-validate the resolved address at request time.
        from app.services.ssrf_transport import SSRFSafeTransport

        async with httpx.AsyncClient(
            timeout=_PREFLIGHT_PROBE_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=SSRFSafeTransport(),
        ) as probe:
            resp = await probe.get(base_url.rstrip("/") + "/v1/models")
        return resp.status_code < 500
    except Exception:
        return False


async def _preflight_providers(sensitive: bool) -> None:
    """Fail fast when a provider the compile will call is unreachable."""
    # Issue #1289: `_assert_provider_policy` reaches DNS for every logical
    # mode, so the whole gate runs on a worker thread instead of the loop.
    await asyncio.to_thread(_assert_provider_policy, sensitive=sensitive)
    for logical_mode in ("thinking", "instant", "editorial"):
        base_url = _provider_base_url_for_mode(logical_mode)
        if not base_url:
            continue
        if not await _provider_reachable(base_url):
            raise DraftRoomHTTPError(
                503,
                "the model provider for this draft is not reachable",
                "provider_unreachable",
            )



# ── transactional compile/disposition/Ready helpers ──────────────────────────
#
# MODULE-OWNERSHIP NOTE (issue #436): ``DraftStore`` — owned by another agent
# and already shipped — has no compile enqueue/retry, no "apply this finding as
# a revision", and no Ready transition. Each of those writes spans several
# tables and MUST be atomic (SPEC sections 8.2 and 12.5: applying a finding
# "creates a new immutable manual revision in the same transaction"; Ready
# "applies this policy transactionally"), so they are implemented here as
# synchronous ``BEGIN IMMEDIATE`` helpers that mirror the store's own
# discipline: one write transaction, explicit prior-status allowlists instead
# of ad-hoc status strings, and rollback on any exception. They take the raw
# connection because a single transaction must span the tables. They should
# move into ``draft_store`` the next time that file is in scope.


def _conflict(detail: str, code: str, **context: Any) -> DraftRoomHTTPError:
    return DraftRoomHTTPError(409, detail, code, context or None)


def _stale_lock_conflict() -> DraftConflictError:
    """The one error every stale-``lock_version`` raise emits (issue #789).

    The store's ``DraftConflictError`` default code is the generic
    ``conflict``; the same condition on the disposition path already used the
    precise ``stale_lock_version``. One condition, one code, everywhere —
    clients can distinguish "reload and retry" from every other conflict
    without parsing detail strings.
    """
    err = DraftConflictError("draft was modified by another request; reload and retry")
    err.code = "stale_lock_version"
    return err


def _sync_is_idempotent_replay(
    conn: sqlite3.Connection,
    *,
    draft_id: int,
    owner_id: int,
    idempotency_key: Optional[str],
    request_fingerprint: str,
) -> bool:
    """Read-only pre-check mirroring ``_sync_enqueue_compile``'s replay match.

    True only when ``idempotency_key`` already names a job on this draft with
    an identical request fingerprint, i.e. exactly the case the enqueue
    returns unchanged. Routes use it to skip the live provider probe for a
    genuine replay (the stored response must not depend on provider
    liveness). A missing key or a different-fingerprint reuse returns False,
    so the normal preflight and the enqueue's 409 conflict still apply.
    """
    if idempotency_key is None:
        return False
    existing = conn.execute(
        "SELECT draft_id, input_json FROM draft_jobs "
        "WHERE created_by = ? AND idempotency_key = ?",
        (owner_id, idempotency_key),
    ).fetchone()
    if existing is None:
        return False
    stored = _json_or(existing[1], {})
    return (
        int(existing[0]) == draft_id
        and stored.get("request_fingerprint") == request_fingerprint
    )


def _sync_enqueue_compile(
    conn: sqlite3.Connection,
    *,
    draft_id: int,
    owner_id: int,
    lock_version: int,
    base_revision_id: Optional[int],
    requested_start_stage: str,
    normalized_start_stage: str,
    idempotency_key: Optional[str],
    request_fingerprint: str,
    compile_fingerprint: str,
    input_snapshot: list[list[Any]],
    parent_job_id: Optional[int],
    attempt_no: int,
    worker_available: bool = True,
) -> tuple[int, bool]:
    """Create one ``compile`` job atomically. Returns ``(job_id, created)``.

    ``created=False`` means an ``Idempotency-Key`` replay matched an existing
    job with an identical request fingerprint and that job is returned
    unchanged. A key reused with a *different* fingerprint raises 409.

    ``worker_available=False`` refuses FRESH enqueues with 503
    ``worker_unavailable`` after replay resolution and the state guards and
    before the first mutation (issues #911/#902): a genuine replay still
    returns its original job even while the worker is down, and a refusal
    leaves Ready state, events and rows exactly as they were.
    """
    store = DraftStore(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT vault_id, status, tier, lock_version, ready_revision_id "
            "FROM drafts WHERE id = ? AND created_by = ?",
            (draft_id, owner_id),
        ).fetchone()
        if row is None:
            raise DraftNotFoundError("draft not found")
        vault_id, status, _tier, current_lock, ready_revision_id = (
            int(row[0]),
            str(row[1]),
            str(row[2]),
            int(row[3]),
            row[4],
        )

        # Idempotency replay is resolved before any guard so a retried request
        # returns the original job even once the draft has moved on.
        if idempotency_key is not None:
            existing = conn.execute(
                "SELECT id, draft_id, input_json FROM draft_jobs "
                "WHERE created_by = ? AND idempotency_key = ?",
                (owner_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                stored = _json_or(existing[2], {})
                if (
                    int(existing[1]) == draft_id
                    and stored.get("request_fingerprint") == request_fingerprint
                ):
                    conn.rollback()
                    return int(existing[0]), False
                raise _conflict(
                    "this idempotency-key was already used for a different request",
                    "idempotency_key_conflict",
                )

        if current_lock != lock_version:
            raise _stale_lock_conflict()
        if status not in _COMPILE_ALLOWED_PRIOR_STATUSES:
            raise _conflict(
                "draft is not in a state that can start a compile", "invalid_state"
            )

        active = conn.execute(
            "SELECT id FROM draft_jobs WHERE draft_id = ? "
            "AND status IN ('pending','running') LIMIT 1",
            (draft_id,),
        ).fetchone()
        if active is not None:
            raise _conflict(
                "a job is already active for this draft",
                "active_job",
                active_job_id=int(active[0]),
            )

        input_rows = conn.execute(
            "SELECT parse_status FROM draft_inputs WHERE draft_id = ?", (draft_id,)
        ).fetchall()
        if not input_rows:
            raise _conflict("draft has no inputs to compile", "inputs_not_ready")
        if any(str(r[0]) != "ready" for r in input_rows):
            raise _conflict(
                "every input must finish parsing before compile", "inputs_not_ready"
            )

        current = conn.execute(
            "SELECT id FROM draft_revisions WHERE draft_id = ? AND is_current = 1",
            (draft_id,),
        ).fetchone()
        current_id = None if current is None else int(current[0])
        if base_revision_id != current_id:
            raise _conflict(
                "base_revision_id does not match the draft's current revision",
                "stale_base_revision",
            )

        # Issues #911/#902: fresh enqueue needs a live claimer. Placement is
        # load-bearing: AFTER the replay resolution above (a replayed key
        # returns its original job even while the worker is down) and AFTER
        # the state guards (so 404/409 precedence is unchanged), BEFORE the
        # Ready invalidation below (a refusal must leave no mutation behind).
        if not worker_available:
            raise DraftRoomHTTPError(
                503, "draft room worker is unavailable", "worker_unavailable"
            )

        # SPEC section 8.2: "a Ready draft is invalidated first". Ready ->
        # needs_review -> queued keeps every write on a legal edge.
        if status == "ready" or ready_revision_id is not None:
            conn.execute(
                "UPDATE drafts SET status = 'needs_review', ready_revision_id = NULL, "
                "ready_by = NULL, ready_at = NULL WHERE id = ?",
                (draft_id,),
            )
            store._insert_event(  # noqa: SLF001 - see MODULE-OWNERSHIP NOTE
                draft_id=draft_id,
                event_type="ready_invalidated",
                actor_user_id=owner_id,
                revision_id=(
                    int(ready_revision_id) if ready_revision_id is not None else None
                ),
                payload={"reason": "compile_requested"},
            )

        input_json = canonical_json(
            {
                "request_fingerprint": request_fingerprint,
                "requested_start_stage": requested_start_stage,
                "normalized_start_stage": normalized_start_stage,
                "start_stage_normalized": normalized_start_stage
                != requested_start_stage,
                "base_revision_id": base_revision_id,
                "inputs": input_snapshot,
                "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
            }
        )
        brief_row = conn.execute(
            "SELECT brief_json FROM drafts WHERE id = ?", (draft_id,)
        ).fetchone()
        try:
            cur = conn.execute(
                "INSERT INTO draft_jobs (draft_id, vault_id, created_by, job_type, "
                "parent_job_id, attempt_no, idempotency_key, start_stage, "
                "input_revision_id, input_json, brief_snapshot_json, "
                "model_snapshot_json, prompt_bundle_version, compile_input_sha256, "
                "max_model_calls, timeout_seconds) "
                "VALUES (?, ?, ?, 'compile', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    draft_id,
                    vault_id,
                    owner_id,
                    parent_job_id,
                    attempt_no,
                    idempotency_key,
                    normalized_start_stage,
                    base_revision_id,
                    input_json,
                    str(brief_row[0]) if brief_row else "{}",
                    canonical_json(_model_snapshot()),
                    PROMPT_BUNDLE_VERSION,
                    compile_fingerprint,
                    settings.draft_job_max_model_calls,
                    settings.draft_job_timeout_seconds,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # Either the one-active-compile index or the (created_by,
            # idempotency_key) index lost a race. Both are conflicts, never 500s.
            # Discriminate by the violated constraint's identity (issue #789):
            # sqlite reports plain unique-index violations as a COLUMN list
            # ("UNIQUE constraint failed: draft_jobs.created_by,
            # draft_jobs.idempotency_key") and names the index only for
            # expression indexes, so match either shape; the prefix anchor
            # keeps CHECK/NOT NULL/FK messages out. When one INSERT violates
            # both indexes at once, whichever sqlite reports first picks the
            # arm — both outcomes are correct (replay-return the winner, or
            # active_job).
            msg = str(exc)
            if msg.startswith("UNIQUE constraint failed") and (
                "idempotency_key" in msg or "idx_draft_jobs_idempotency" in msg
            ):
                # The key index lost the race. This path may RETURN (a racing
                # identical replay gets the winner), so it owns its rollback —
                # a return must not rely on the outer except's conn.rollback().
                conn.rollback()
                winner = conn.execute(
                    "SELECT id, draft_id, input_json FROM draft_jobs "
                    "WHERE created_by = ? AND idempotency_key = ?",
                    (owner_id, idempotency_key),
                ).fetchone()
                if winner is not None:
                    stored = _json_or(winner[2], {})
                    if (
                        int(winner[1]) == draft_id
                        and stored.get("request_fingerprint") == request_fingerprint
                    ):
                        return int(winner[0]), False
                # Same wording as the pre-check conflict above so one condition
                # answers with one detail string (issue #789 review F-021).
                raise _conflict(
                    "this idempotency-key was already used for a different request",
                    "idempotency_key_conflict",
                ) from exc
            # The one-active-compile index lost the race. Re-read the winner so
            # this arm carries the same `active_job_id` context the pre-check arm
            # gives the identical condition (issue #789 review F-009); the read
            # is best-effort and the conflict stands without it.
            conn.rollback()
            active_row = conn.execute(
                "SELECT id FROM draft_jobs WHERE draft_id = ? "
                "AND status IN ('pending','running') LIMIT 1",
                (draft_id,),
            ).fetchone()
            context = {"active_job_id": int(active_row[0])} if active_row else None
            raise _conflict(
                "a job is already active for this draft",
                "active_job",
                **(context or {}),
            ) from exc
        job_id = int(cur.lastrowid)

        conn.execute(
            "UPDATE drafts SET status = 'queued', "
            "lock_version = lock_version + 1, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND created_by = ?",
            (draft_id, owner_id),
        )
        store._insert_event(  # noqa: SLF001 - see MODULE-OWNERSHIP NOTE
            draft_id=draft_id,
            event_type="compile_requested",
            actor_user_id=owner_id,
            job_id=job_id,
            revision_id=base_revision_id,
            payload={
                "requested_start_stage": requested_start_stage,
                "start_stage": normalized_start_stage,
                "start_stage_normalized": normalized_start_stage
                != requested_start_stage,
                "compile_input_sha256": compile_fingerprint,
                "request_fingerprint": request_fingerprint,
                "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
                "parent_job_id": parent_job_id,
                "attempt_no": attempt_no,
            },
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return job_id, True


def _sync_normalize_start_stage(
    conn: sqlite3.Connection, *, job_id: Optional[int], requested: str
) -> str:
    """Move ``requested`` back to the first missing/incomplete prerequisite.

    SPEC section 8.1: "The server verifies that every prerequisite checkpoint
    before ``start_stage`` ... is completed. Otherwise it moves ``start_stage``
    backward to the first missing/mismatched prerequisite."

    ``job_id`` is the job whose checkpoints are being reused (the parent job on
    a retry). A fresh compile has none, so it always normalizes back to
    ``research``.
    """
    if job_id is None:
        return _DEFAULT_START_STAGE
    completed = {
        str(row[0])
        for row in conn.execute(
            "SELECT stage FROM draft_job_stages WHERE job_id = ? AND status = "
            "'completed' AND artifact_sha256 IS NOT NULL",
            (job_id,),
        ).fetchall()
    }
    for stage in COMPILE_STAGE_ORDER:
        if stage == requested:
            return requested
        if stage not in completed:
            # The first prerequisite that never completed. ``intake`` is machine
            # -only, so a gap there still surfaces as the earliest user-
            # selectable stage.
            return _DEFAULT_START_STAGE if stage in _MACHINE_ONLY_STAGES else stage
    return requested


def _sync_apply_finding(
    conn: sqlite3.Connection,
    *,
    draft_id: int,
    owner_id: int,
    finding_id: int,
    lock_version: int,
    base_revision_id: Optional[int],
    note: Optional[str],
) -> int:
    """Apply a finding's suggestion as a new immutable manual revision.

    One ``BEGIN IMMEDIATE`` transaction (SPEC section 8.2): verify the span is
    unchanged, splice exactly that span, insert the immutable revision, make it
    current, mark the finding ``applied``, invalidate Ready, and audit. A span
    whose stored hash no longer matches the base revision's bytes is a 409 —
    never a silent overwrite of somebody else's edit.

    Returns the new revision ID.
    """
    store = DraftStore(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        draft_row = conn.execute(
            "SELECT status, lock_version, ready_revision_id FROM drafts "
            "WHERE id = ? AND created_by = ?",
            (draft_id, owner_id),
        ).fetchone()
        if draft_row is None:
            raise DraftNotFoundError("draft not found")
        status, current_lock, ready_revision_id = (
            str(draft_row[0]),
            int(draft_row[1]),
            draft_row[2],
        )
        if current_lock != lock_version:
            raise _stale_lock_conflict()
        if status == "archived":
            raise _conflict(
                "archived draft cannot accept new revisions", "invalid_state"
            )
        active = conn.execute(
            "SELECT id FROM draft_jobs WHERE draft_id = ? AND job_type = 'compile' "
            "AND status IN ('pending','running') LIMIT 1",
            (draft_id,),
        ).fetchone()
        if active is not None:
            raise _conflict("a compile job is active for this draft", "active_job")

        finding = conn.execute(
            "SELECT revision_id, status, suggestion, span_start, span_end, "
            "span_text_sha256, severity, rule_id, rule_version FROM draft_findings "
            "WHERE id = ? AND draft_id = ?",
            (finding_id, draft_id),
        ).fetchone()
        if finding is None:
            raise DraftNotFoundError("finding not found")
        (
            finding_revision_id,
            finding_status,
            suggestion,
            span_start,
            span_end,
            span_text_sha256,
            severity,
            rule_id,
            rule_version,
        ) = finding
        if finding_status != "open":
            raise _conflict(
                "finding has already been dispositioned", "finding_not_open"
            )
        if suggestion is None or span_start is None or span_end is None:
            raise DraftRoomHTTPError(
                422,
                "finding has no suggested replacement span to apply",
                "finding_not_applicable",
            )

        current = conn.execute(
            "SELECT id, content_md FROM draft_revisions "
            "WHERE draft_id = ? AND is_current = 1",
            (draft_id,),
        ).fetchone()
        if current is None:
            raise _conflict(
                "draft has no current revision to apply a finding to",
                "stale_base_revision",
            )
        current_id, content_md = int(current[0]), str(current[1])
        if base_revision_id != current_id:
            raise _conflict(
                "base_revision_id does not match the draft's current revision",
                "stale_base_revision",
            )
        if finding_revision_id is None or int(finding_revision_id) != current_id:
            raise _conflict(
                "finding was raised against a different revision",
                "finding_revision_stale",
            )

        span_start, span_end = int(span_start), int(span_end)
        if not (0 <= span_start < span_end <= len(content_md)):
            raise _conflict(
                "finding span no longer fits the current revision", "stale_span"
            )
        # Optimistic concurrency on the exact bytes the finding was raised
        # against (SPEC section 8.2: "unchanged span hash").
        if span_text_sha256 is not None and sha256_text(
            content_md[span_start:span_end]
        ) != str(span_text_sha256):
            raise _conflict(
                "the text this finding refers to has changed since it was raised",
                "stale_span",
            )

        new_content = content_md[:span_start] + str(suggestion) + content_md[span_end:]
        next_no = int(
            conn.execute(
                "SELECT COALESCE(MAX(revision_no), 0) + 1 FROM draft_revisions "
                "WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()[0]
        )
        conn.execute(
            "UPDATE draft_revisions SET is_current = 0 WHERE id = ?", (current_id,)
        )
        cur = conn.execute(
            "INSERT INTO draft_revisions (draft_id, parent_revision_id, job_id, "
            "revision_no, source, content_md, content_sha256, fact_status, "
            "is_current, created_by) "
            "VALUES (?, ?, NULL, ?, 'manual', ?, ?, 'not_run', 1, ?)",
            (
                draft_id,
                current_id,
                next_no,
                new_content,
                sha256_text(new_content),
                owner_id,
            ),
        )
        revision_id = int(cur.lastrowid)

        conn.execute(
            "UPDATE draft_findings SET status = 'applied', resolved_by = ?, "
            "resolved_at = CURRENT_TIMESTAMP, resolution_note = ? WHERE id = ?",
            (owner_id, note, finding_id),
        )
        # Any prior factual approval described the old bytes. Guard the prior
        # status against _DRAFT_TRANSITIONS: applying a finding lands on
        # needs_review, so a failed/cancelled draft is now a legal prior (the
        # stuck-draft recovery edge, issue #788) exactly as it is for a manual
        # revision, while queued/running (a compile is in flight) and archived
        # remain refused here. Mirrors DraftStore.create_manual_revision, which
        # routes the same edge through _check_transition; the allowlist itself
        # is _APPLY_FINDING_ALLOWED_PRIOR_STATUSES above.
        prior_status_row = conn.execute(
            "SELECT status FROM drafts WHERE id = ? AND created_by = ?",
            (draft_id, owner_id),
        ).fetchone()
        prior_status = prior_status_row[0] if prior_status_row else None
        if prior_status not in _APPLY_FINDING_ALLOWED_PRIOR_STATUSES:
            raise _conflict(
                "a finding cannot be applied from this draft status",
                "invalid_draft_status",
                draft_status=str(prior_status),
            )
        conn.execute(
            "UPDATE drafts SET status = 'needs_review', ready_revision_id = NULL, "
            "ready_by = NULL, ready_at = NULL, lock_version = lock_version + 1, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND created_by = ?",
            (draft_id, owner_id),
        )
        store._insert_event(  # noqa: SLF001 - see MODULE-OWNERSHIP NOTE
            draft_id=draft_id,
            event_type="revision_created",
            actor_user_id=owner_id,
            revision_id=revision_id,
            payload={
                "source": "manual",
                "revision_no": next_no,
                "finding_id": finding_id,
            },
        )
        store._insert_event(  # noqa: SLF001 - see MODULE-OWNERSHIP NOTE
            draft_id=draft_id,
            event_type="finding_applied",
            actor_user_id=owner_id,
            revision_id=revision_id,
            payload={
                "finding_id": finding_id,
                "rule_id": str(rule_id),
                "rule_version": str(rule_version),
                "severity": str(severity),
                "span_text_sha256": span_text_sha256,
            },
        )
        if ready_revision_id is not None:
            store._insert_event(  # noqa: SLF001 - see MODULE-OWNERSHIP NOTE
                draft_id=draft_id,
                event_type="ready_invalidated",
                actor_user_id=owner_id,
                revision_id=revision_id,
                payload={"reason": "finding_applied"},
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return revision_id


def _sync_mark_ready(
    conn: sqlite3.Connection,
    *,
    draft_id: int,
    owner_id: int,
    revision_id: int,
    lock_version: int,
    acknowledge_source_only: bool,
) -> dict[str, Any]:
    """Apply the SPEC section 12.5 Ready policy transactionally.

    This is the ONLY place in the Draft Room backend that writes
    ``drafts.status = 'ready'``, and it is reachable only from the owner's
    authenticated ``POST .../ready`` request — rule 8: "the authenticated owner
    supplies the final human action; the processor, route retry, or finding
    resolver cannot call the Ready transition internally."

    Returns a small audit payload (hashes/IDs only) describing what was checked.
    """
    store = DraftStore(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        draft_row = conn.execute(
            "SELECT status, lock_version, tier FROM drafts "
            "WHERE id = ? AND created_by = ?",
            (draft_id, owner_id),
        ).fetchone()
        if draft_row is None:
            raise DraftNotFoundError("draft not found")
        status, current_lock, tier = (
            str(draft_row[0]),
            int(draft_row[1]),
            str(draft_row[2]),
        )
        if current_lock != lock_version:
            raise _stale_lock_conflict()
        # 'needs_review' is the only prior status with a legal edge to 'ready'.
        if status != "needs_review":
            raise _conflict(
                "only a draft awaiting review can be marked ready", "invalid_state"
            )

        # Rule 1: no active job.
        active = conn.execute(
            "SELECT id FROM draft_jobs WHERE draft_id = ? "
            "AND status IN ('pending','running') LIMIT 1",
            (draft_id,),
        ).fetchone()
        if active is not None:
            raise _conflict("a job is active for this draft", "active_job")

        # Rule 1: the revision is the current one.
        revision = conn.execute(
            "SELECT is_current, content_md, content_sha256, fact_status, job_id, "
            "qa_summary_json FROM draft_revisions WHERE id = ? AND draft_id = ?",
            (revision_id, draft_id),
        ).fetchone()
        if revision is None:
            raise DraftNotFoundError("revision not found")
        (
            is_current,
            content_md,
            content_sha256,
            fact_status,
            job_id,
            qa_summary_json,
        ) = revision
        if not int(is_current):
            raise _conflict(
                "only the draft's current revision can be marked ready",
                "not_current_revision",
            )
        # A zero-character revision (hash of the empty string) can never be
        # marked Ready.
        if not (content_md or "").strip() or content_sha256 == _EMPTY_REVISION_SHA256:
            raise DraftRoomHTTPError(
                409,
                "this revision has no text; it cannot be approved, exported, or promoted",
                "revision_empty",
            )

        # Rule 2: Fact ran and its successful candidate is byte-identical.
        if str(fact_status) not in _FACT_CURRENT_STATUSES:
            raise _conflict(
                "this revision has no current fact-check result", "fact_not_current"
            )
        if job_id is None:
            raise _conflict(
                "this revision has no compile job to verify fact against",
                "fact_not_current",
            )
        fact_stage = conn.execute(
            "SELECT candidate_sha256 FROM draft_job_stages "
            "WHERE job_id = ? AND stage = 'fact' AND status = 'completed' "
            "ORDER BY attempt DESC LIMIT 1",
            (int(job_id),),
        ).fetchone()
        if fact_stage is None or fact_stage[0] != content_sha256:
            raise _conflict(
                "the successful fact candidate does not match this revision",
                "fact_candidate_mismatch",
            )

        # Rules 3-5: open blockers block. Advisory info/warning findings never
        # do. Blockers are revision-scoped (issue #516 / DRAFT-020): only
        # open blockers raised against THIS revision gate its Ready — a
        # historical blocker on a superseded revision stays open in history
        # but must not wedge the corrected current revision.
        open_blockers = conn.execute(
            "SELECT id, waivable FROM draft_findings WHERE draft_id = ? "
            "AND revision_id = ? "
            "AND severity = 'blocker' AND status = 'open'",
            (draft_id, revision_id),
        ).fetchall()
        if open_blockers:
            non_waivable = [int(r[0]) for r in open_blockers if not int(r[1])]
            if non_waivable:
                raise _conflict(
                    "a non-waivable blocker must be resolved by a new revision",
                    "non_waivable_blocker",
                    blocker_count=len(non_waivable),
                )
            raise _conflict(
                "every blocking finding must be applied or validly waived",
                "unresolved_blocker",
                blocker_count=len(open_blockers),
            )

        # Rule 6: a waiver only counts with an actor, a reason, the same rule
        # version, and an unchanged span hash.
        for row in conn.execute(
            "SELECT id, resolved_by, resolution_note, rule_version, "
            "waiver_rule_version, waiver_text_sha256, span_start, span_end "
            "FROM draft_findings WHERE draft_id = ? AND revision_id = ? "
            "AND severity = 'blocker' AND status = 'waived'",
            (draft_id, revision_id),
        ).fetchall():
            (
                w_id,
                resolved_by,
                resolution_note,
                rule_version,
                waiver_rule_version,
                waiver_text_sha256,
                w_start,
                w_end,
            ) = row
            if (
                resolved_by is None
                or not str(resolution_note or "").strip()
                or waiver_rule_version != rule_version
            ):
                raise _conflict(
                    "a waived blocker is missing a valid actor, reason, or rule "
                    "version",
                    "invalid_waiver",
                    finding_id=int(w_id),
                )
            if w_start is not None and w_end is not None:
                actual = sha256_text(str(content_md)[int(w_start) : int(w_end)])
                if waiver_text_sha256 != actual:
                    raise _conflict(
                        "a waived blocker's text changed after it was waived",
                        "stale_waiver",
                        finding_id=int(w_id),
                    )

        # Rule 3: unqualified factual claim verdicts are non-waivable blockers.
        # Resolution is deliberately NOT part of this predicate (issue #788 /
        # S05-SK-04): ``set_claim_resolution`` documents resolution as "an
        # audit annotation, not a gate", so a blocking verdict blocks Ready
        # regardless of its audit resolution.
        unresolved_claims = int(
            conn.execute(
                "SELECT COUNT(*) FROM draft_claims WHERE revision_id = ? "
                "AND status IN "
                "('contradicted','unsupported','ambiguous','stale')",
                (revision_id,),
            ).fetchone()[0]
        )
        if unresolved_claims:
            raise _conflict(
                "unqualified contradicted, unsupported, ambiguous or stale claims "
                "must be revised before ready",
                "unresolved_claim_blocker",
                claim_count=unresolved_claims,
            )

        # SPEC section 12.6: evidence must still be current inside the Ready
        # transaction. This re-resolves every typed evidence identity against
        # the live source in the draft's owner/vault scope and compares
        # existence, canonical content hash and update/delete metadata, rather
        # than trusting the source_deleted_at flag the hooks may not have
        # reached. On staleness it stamps source_deleted_at, marks the revision
        # invalidated, opens non-waivable blockers, returns a Ready draft to
        # needs_review and records the event -- committing that before the 409
        # so the invalidation survives the refusal.
        freshness = enforce_evidence_freshness(
            conn,
            draft_id=draft_id,
            revision_id=revision_id,
            job_id=int(job_id),
            actor_user_id=owner_id,
        )
        if not freshness.is_current:
            conn.commit()
            raise _conflict(
                "evidence this revision depends on changed or was deleted",
                freshness.reasons[0] if freshness.reasons else "evidence_changed",
                evidence_count=len(freshness.issues),
            )

        # Rule 7: a source-only run needs an explicit acknowledgement.
        qa_summary = _json_or(qa_summary_json, {})
        source_only = bool(qa_summary.get("source_only"))
        if source_only and not acknowledge_source_only:
            raise _conflict(
                "this draft was compiled with no vault evidence and requires "
                "acknowledge_source_only=true",
                "source_only_acknowledgment_required",
            )

        conn.execute(
            "UPDATE drafts SET status = 'ready', ready_revision_id = ?, "
            "ready_by = ?, ready_at = CURRENT_TIMESTAMP, "
            "lock_version = lock_version + 1, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND created_by = ?",
            (revision_id, owner_id, draft_id, owner_id),
        )
        store._insert_event(  # noqa: SLF001 - see MODULE-OWNERSHIP NOTE
            draft_id=draft_id,
            event_type="ready_marked",
            actor_user_id=owner_id,
            revision_id=revision_id,
            payload={
                "content_sha256": str(content_sha256),
                "fact_status": str(fact_status),
                "tier": tier,
                "source_only": source_only,
                "acknowledge_source_only": acknowledge_source_only,
            },
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {
        "revision_id": revision_id,
        "content_sha256": str(content_sha256),
        "fact_status": str(fact_status),
        "tier": tier,
        "source_only": source_only,
        "acknowledge_source_only": acknowledge_source_only,
    }


async def _assert_waiver_text_unchanged(
    conn: sqlite3.Connection,
    store: DraftStore,
    draft_id: int,
    owner_id: int,
    finding: DraftFindingRecord,
) -> None:
    """A waiver is only valid against unchanged text (SPEC section 8.2/12.5.6).

    The finding's span hash is re-derived from the revision it was raised
    against; if the bytes moved, the waiver would be granted for text nobody
    reviewed, so it is refused with 409 ``stale_span``.
    """
    if (
        finding.revision_id is None
        or finding.span_start is None
        or finding.span_end is None
        or finding.span_text_sha256 is None
    ):
        return
    revision = await _run_store(conn,
        lambda: store.get_revision(
            draft_id=draft_id,
            owner_id=owner_id,
            revision_id=int(finding.revision_id),
            include_content=True,
        )
    )
    content = revision.content_md or ""
    span_start, span_end = int(finding.span_start), int(finding.span_end)
    if (
        not (0 <= span_start < span_end <= len(content))
        or sha256_text(content[span_start:span_end]) != finding.span_text_sha256
    ):
        raise _conflict(
            "the text this finding refers to has changed since it was raised",
            "stale_span",
        )


def _sync_get_finding(
    conn: sqlite3.Connection, *, draft_id: int, owner_id: int, finding_id: int
) -> DraftFindingRecord:
    """Load one finding, constrained through its owning draft (section 9.1 rule 5)."""
    return DraftStore(conn).get_finding(
        draft_id=draft_id, owner_id=owner_id, finding_id=finding_id
    )


# ── capabilities ─────────────────────────────────────────────────────────────


@router.get("/capabilities", response_model=DraftRoomCapabilities)
async def get_capabilities(
    request: Request,
    user: dict = Depends(get_current_active_user),
) -> DraftRoomCapabilities:
    return DraftRoomCapabilities(
        enabled=settings.draft_room_enabled,
        modes=sorted(DRAFT_MODES),
        tiers=sorted(DRAFT_TIERS),
        piece_types=list(_PIECE_TYPES),
        transformation_strengths=list(_TRANSFORMATION_STRENGTHS),
        limits={
            "max_inputs": settings.draft_max_inputs,
            "max_total_input_mb": settings.draft_max_total_input_mb,
            "max_total_parsed_chars": settings.draft_max_total_parsed_chars,
            "parse_timeout_seconds": settings.draft_parse_timeout_seconds,
            "upload_rate_limit": settings.draft_upload_rate_limit,
            "poll_interval_seconds": settings.draft_poll_interval_seconds,
            "compile_rate_limit": settings.draft_compile_rate_limit,
            "max_sections": settings.draft_max_sections,
            "job_timeout_seconds": settings.draft_job_timeout_seconds,
            "job_max_model_calls": settings.draft_job_max_model_calls,
            "max_correction_loops": settings.draft_qa_retry_limit,
            "max_page_size": 100,
        },
        export_formats=["md"],
        logical_model_modes=["instant", "thinking"],
        default_logical_mode=settings.draft_default_logical_mode,
        compile_start_stages=list(_START_STAGES),
        compile_stage_order=list(COMPILE_STAGE_ORDER),
        # Read-only. The bundle version is owned by draft_prompts, which
        # defines the prompts it names; it is deliberately not an operator
        # setting, because pinning it would let a stale value satisfy the
        # resume gate and reuse checkpoints built from different prompts.
        prompt_bundle_version=PROMPT_BUNDLE_VERSION,
        # "Full editorial gates" means Copy, Standards and Fact are all
        # installed in the orchestrator's canonical order, so no compile can
        # reach Assemble without them.
        editorial_gates_installed=all(
            gate in COMPILE_STAGE_ORDER
            for gate in ("lint", "copy", "standards", "fact")
        ),
        # Honest capability reporting (SPEC section 8.2). Each flag below is
        # True because the feature is reachable end to end: the route exists
        # here, its store accessors shipped in draft_store, and the compile
        # orchestrator that populates the ledgers shipped in draft_pipeline —
        # except the worker-backed flags, which are derived from task
        # liveness: startup continues with ``app.state.draft_job_processor =
        # None`` when DraftJobProcessor fails to construct, lifespan's
        # ``_safe_await`` swallows a failed ``start()`` leaving the object
        # mounted but not running, and a poll-loop death after a successful
        # start leaves the object present with no claimer. Advertising work
        # nothing will claim is the "promise jobs nothing will ever claim"
        # condition #789 condemned for compile; parse/upload (one processor
        # unit claims both job types) and promotion (the shared ingestion
        # worker) get the same honesty here, and the enqueue routes enforce
        # the same read server-side (issues #902/#911).
        compile_available=_worker_available(
            getattr(request.app.state, "draft_job_processor", None)
        ),
        upload_available=_worker_available(
            getattr(request.app.state, "draft_job_processor", None)
        ),
        findings_available=True,
        claims_available=True,
        evidence_available=True,
        ready_available=True,
        # Promotion (issue #437 / SPEC PR 4) is reachable end to end:
        # POST /drafts/{id}/promote exists in this module and calls
        # app.services.draft_promotion, the shared internal ingestion seam —
        # but only when the ingestion worker can actually consume the
        # enqueued job (#902).
        promote_available=_worker_available(
            getattr(request.app.state, "background_processor", None)
        ),
    )


# ── drafts ───────────────────────────────────────────────────────────────────


@router.post("/drafts", status_code=201, response_model=DraftSummary)
async def create_draft(
    body: DraftCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftSummary:
    _require_enabled()
    await _require_vault_read(evaluate, user, body.vault_id)
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db,
        lambda: store.create_draft(
            vault_id=body.vault_id,
            created_by=owner_id,
            title=body.title,
            mode=body.mode,
            tier=body.tier,
            brief_json=json.dumps(
                body.brief.model_dump(), sort_keys=True, separators=(",", ":")
            ),
        )
    )
    return await _build_summary(db, store, draft, evaluate, user)


@router.get("/drafts", response_model=PaginatedResponse[DraftSummary])
async def list_drafts(
    vault_id: Optional[int] = Query(None),
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftSummary]:
    owner_id = int(user["id"])
    store = DraftStore(db)
    drafts, total = await _run_store(db,
        lambda: store.list_drafts(
            owner_id=owner_id,
            vault_id=vault_id,
            status=status,
            page=page,
            per_page=per_page,
        )
    )
    # Rows whose vault access was revoked are intentionally included (never
    # suppressed) so the owner can still find and delete them (SPEC 9.1).
    items = [await _build_summary(db, store, d, evaluate, user) for d in drafts]
    return PaginatedResponse[DraftSummary](
        items=items, total=total, page=page, per_page=per_page
    )


@router.get("/drafts/{draft_id}", response_model=DraftDetail)
async def get_draft_detail(
    draft_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> DraftDetail:
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    return await _build_detail(db, store, draft, evaluate, user)


@router.patch("/drafts/{draft_id}", response_model=DraftSummary)
@router.post("/drafts/{draft_id}", response_model=DraftSummary, include_in_schema=False)
async def update_draft(
    draft_id: int,
    body: DraftUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftSummary:
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    brief_json = None
    if body.brief is not None:
        brief_json = json.dumps(
            body.brief.model_dump(), sort_keys=True, separators=(",", ":")
        )
    updated = await _run_store(db,
        lambda: store.update_draft(
            draft_id=draft_id,
            owner_id=owner_id,
            lock_version=body.lock_version,
            title=body.title,
            brief_json=brief_json,
            tier=body.tier,
        )
    )
    return await _build_summary(db, store, updated, evaluate, user)


@router.post("/drafts/{draft_id}/archive", response_model=DraftSummary)
async def archive_draft(
    draft_id: int,
    body: LockVersionRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftSummary:
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    updated = await _run_store(db,
        lambda: store.archive_draft(
            draft_id=draft_id, owner_id=owner_id, lock_version=body.lock_version
        )
    )
    return await _build_summary(db, store, updated, evaluate, user)


@router.post("/drafts/{draft_id}/restore", response_model=DraftSummary)
async def restore_draft(
    draft_id: int,
    body: LockVersionRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftSummary:
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    updated = await _run_store(db,
        lambda: store.restore_draft(
            draft_id=draft_id, owner_id=owner_id, lock_version=body.lock_version
        )
    )
    return await _build_summary(db, store, updated, evaluate, user)


@router.delete("/drafts/{draft_id}", status_code=204)
async def delete_draft(
    draft_id: int,
    request: Request,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    storage: DraftInputStorage = Depends(get_draft_input_storage),
    _csrf_token: str = Depends(csrf_protect),
) -> None:
    """Whole-draft purge. Owner-only — allowed even after vault access loss
    so a user who lost access can still remove their private data."""
    owner_id = int(user["id"])
    store = DraftStore(db)
    # Ownership check first: a draft owned by someone else is 404, never 403.
    await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    deletion = DraftDeletionService(storage)

    # Issue #1068: the deletion service's store-internal commits and the
    # draft_deleted audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised. The store /
    # storage error mapping stays verbatim INSIDE the unit.
    async def _unit() -> None:
        try:
            await to_thread_on_connection(db,
                deletion.delete_draft, store, draft_id=draft_id, owner_id=owner_id
            )
        except DraftStoreError as exc:
            raise _map_store_error(exc) from exc
        except DraftInputStorageError as exc:
            # delete_draft tombstones every input before dropping the rows, so a
            # filesystem fault surfaces here as well. Mapped like delete_draft_input
            # does, rather than escaping as an unhandled 500.
            raise _map_storage_error(exc) from exc
        # Recorded through the global HMAC audit log (not draft_events, which
        # cascade-deletes) only once deletion has actually succeeded — writing
        # it earlier would leave a signed, tamper-evident row asserting a
        # deletion that a guard check (e.g. DraftConflictError code='active_job'
        # -> 409) rejected. `security_audit_log` has no foreign key on drafts
        # (app/models/database.py) and this event's metadata is just the
        # `draft_id`, so nothing about the record depends on the draft's rows
        # still existing — recording after the cascade loses no information
        # while guaranteeing the record only ever reflects a real deletion
        # (SPEC section 9.3).
        await drain_audit(
            safe_record_security_event(
                db,
                event_type="draft_deleted",
                actor=user,
                request=request,
                metadata={"draft_id": draft_id},
            )
        )

    await drained_unit(_unit())


# ── inputs ───────────────────────────────────────────────────────────────────


@router.post(
    "/drafts/{draft_id}/inputs",
    status_code=202,
    response_model=DraftInputUploadResponse,
)
@limiter.limit(settings.draft_upload_rate_limit)
async def upload_draft_input(
    request: Request,
    draft_id: int,
    role: str = Form(...),
    authority: str = Form("unknown"),
    as_of_date: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    storage: DraftInputStorage = Depends(get_draft_input_storage),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
    draft_worker: Any = Depends(get_draft_job_processor),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftInputUploadResponse:
    _require_enabled()
    if role not in INPUT_ROLES:
        raise DraftRoomHTTPError(
            422, f"role must be one of {sorted(INPUT_ROLES)}", "validation_failed"
        )
    if authority not in INPUT_AUTHORITIES:
        raise DraftRoomHTTPError(
            422,
            f"authority must be one of {sorted(INPUT_AUTHORITIES)}",
            "validation_failed",
        )
    if file is None or not file.filename:
        raise DraftRoomHTTPError(400, "file is required", "missing_file")

    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)

    # Issue #911: refuse the upload BEFORE staging any bytes or reserving any
    # row when no live worker can claim the parse job it would enqueue (a
    # stale capabilities cache or raw API client would otherwise enqueue a
    # job nothing ever claims and the upload polls forever).
    _require_draft_worker(draft_worker)

    # Cheap pre-check on count before streaming bytes (SPEC section 6.2); the
    # byte-total limit is re-checked atomically inside reserve_input once the
    # upload's real size is known.
    existing_inputs = await _run_store(db,
        lambda: store.list_inputs(draft_id=draft_id, owner_id=owner_id)
    )
    if len(existing_inputs) >= settings.draft_max_inputs:
        raise DraftRoomHTTPError(
            413,
            f"draft already holds the maximum of {settings.draft_max_inputs} inputs",
            "limit_exceeded",
        )

    try:
        staged = await storage.stage_upload(
            file,
            # Draft Room is a parse-only text seam and must keep its own
            # acceptance behavior unchanged (issue #460). The vault image
            # allowlist is a document-ingestion feature, so raster images are
            # filtered out here: Draft Room does not extract standalone images.
            allowed_extensions=DRAFT_ROOM_ALLOWED_EXTENSIONS,
            max_file_bytes=settings.max_file_size_mb * 1024 * 1024,
        )
    except DraftInputStorageError as exc:
        raise _map_storage_error(exc) from exc

    try:
        input_record = await _run_store(db,
            lambda: store.reserve_input(
                draft_id=draft_id,
                owner_id=owner_id,
                role=role,
                authority=authority,
                as_of_date=as_of_date,
                original_name=staged.original_name,
                stored_name=staged.stored_name,
                extension=staged.extension,
                media_type=staged.media_type,
                size_bytes=staged.size_bytes,
                content_sha256=staged.content_sha256,
                max_inputs=settings.draft_max_inputs,
                max_total_input_bytes=settings.draft_max_total_input_mb * 1024 * 1024,
            )
        )
    except BaseException:
        # Any failure here — not just the translated DraftRoomHTTPError —
        # must discard the staged `.part` file (SPEC section 6.1: "Delete
        # partial files on any error"). `_run_store` only translates
        # DraftStoreError; a raw sqlite3.OperationalError (e.g. "database is
        # locked") would otherwise propagate untranslated and strand the
        # staged bytes until the 24h startup reconcile.
        await asyncio.to_thread(storage.discard, staged)
        raise

    async def _commit_upload() -> Any:
        """Finalize + enqueue as ONE cancellation-atomic unit (#913, R2).

        Recovery-critical registration (#799/#854 shutdown gate): the commit
        task is already tracked in _INFLIGHT_UPLOAD_COMMITS (the drain's
        authoritative registry); this registration is belt-and-suspenders so
        the critical-work registry is also non-empty while the unit runs.

        Runs as its own task owning a POOL connection for every DB step: the
        request dependency releases its connection at teardown, and this
        continuation may legitimately outlive the request (a cancelled upload
        is drained, not abandoned), so it must never touch the request's
        ``DraftStore`` past that point (plan R2a). On failure the compensation
        runs under the same ownership. The stored staged handle is moved to
        its final path before the job row exists; every failure path leaves
        either (row + final bytes + parse job) or (no row + no bytes).
        """
        try:
            await asyncio.to_thread(
                storage.finalize, staged, input_record.storage_relpath
            )
        except BaseException as exc:
            # SPEC 6.1: "Delete partial files on any error." The staged
            # `.part` under `.incoming` is discarded here (the compensation
            # below unlinks the FINAL path, which never came to exist), so a
            # failed finalize leaves no bytes behind at all.
            # BOT-01: CancelledError derives from BaseException — a
            # cancellation delivered at the finalize await (loop shutdown
            # cancels this detached task) must run the same cleanup before
            # propagating, so both best-effort steps run under a shield and
            # the original exception is re-raised afterwards. The anyio
            # shield does NOT absorb a native task.cancel() (it is delivered
            # at the next await — review r2 probe), so a cancel landing on
            # the discard is recorded and re-raised only after the row
            # rollback has run, mirroring _compensate_upload_enrollment.
            late_cancel: Optional[BaseException] = None
            with anyio.CancelScope(shield=True):
                try:
                    await asyncio.to_thread(storage.discard, staged)
                except asyncio.CancelledError as discard_cancel:
                    late_cancel = discard_cancel
                except Exception:
                    logger.error(
                        "draft_room: finalize-failure staged discard failed "
                        "draft_id=%s input_id=%s",
                        draft_id,
                        input_record.id,
                    )
                await _compensate_upload_enrollment_shielded(
                    db_pool,
                    storage,
                    draft_id=draft_id,
                    owner_id=owner_id,
                    input_id=input_record.id,
                    relpath=input_record.storage_relpath,
                )
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.error(
                "draft_room: failed to finalize staged upload draft_id=%s input_id=%s",
                draft_id,
                input_record.id,
            )
            if late_cancel is not None:
                raise late_cancel
            raise DraftRoomHTTPError(
                500, "failed to store uploaded file", "internal_error"
            ) from exc
        compensated = False
        try:
            # PRR-001: the async checkout variant runs the blocking pool wait
            # on the pool's dedicated checkout executor (#645) — the compliant
            # pattern this module's SSE route already models.
            async with db_pool.connection_async() as commit_conn:
                commit_store = DraftStore(commit_conn)
                try:
                    return await _run_store(commit_conn,
                        lambda: commit_store.enqueue_parse_job(
                            draft_id=draft_id,
                            owner_id=owner_id,
                            input_id=input_record.id,
                            timeout_seconds=settings.draft_parse_timeout_seconds,
                        )
                    )
                except BaseException:
                    # A translated domain error AND a raw infrastructure error
                    # must both roll the upload back (row + finalized bytes),
                    # and a fault inside the compensation must never replace
                    # the original error (issues #516/#789/#913).
                    # PRR-019: the connection is still open here — reuse it
                    # for the row delete instead of stacking a third checkout.
                    compensated = True
                    # No log here: the done-callback's sanitized outcome
                    # record (_consume_upload_commit) is the single ERROR line
                    # for this failure — a second record would duplicate the
                    # operator signal without adding information.
                    await _compensate_upload_enrollment_shielded(
                        db_pool,
                        storage,
                        draft_id=draft_id,
                        owner_id=owner_id,
                        input_id=input_record.id,
                        relpath=input_record.storage_relpath,
                        conn=commit_conn,
                    )
                    raise
        except BaseException:
            # PRR-018: a checkout failure (pool exhausted / closed) raises
            # from the async-with header — INSIDE this compensating try — so
            # the rollback runs even though there is no commit connection to
            # reuse (the compensation's own checkout failing is logged and
            # startup recovery re-enqueues the row).
            if not compensated:
                compensated = True
                await _compensate_upload_enrollment_shielded(
                    db_pool,
                    storage,
                    draft_id=draft_id,
                    owner_id=owner_id,
                    input_id=input_record.id,
                    relpath=input_record.storage_relpath,
                )
            raise

    async def _commit_upload_registered() -> Any:
        from app.services.shutdown_gate import critical_shutdown_work

        async with critical_shutdown_work("upload-commit"):
            return await _commit_upload()

    commit_task = asyncio.create_task(_commit_upload_registered())
    _INFLIGHT_UPLOAD_COMMITS.add(commit_task)
    commit_task.add_done_callback(
        lambda task, _d=draft_id, _i=input_record.id: _consume_upload_commit(
            task, draft_id=_d, input_id=_i
        )
    )

    try:
        # ``wait_for`` around ``shield``: the shield keeps the detached commit
        # task running no matter what happens to this await, while the
        # timeout bounds a wedged finalize/enqueue on the UNCANCELLED path.
        # Both cancellation shapes — native ``task.cancel()`` and an anyio
        # client-disconnect scope — raise CancelledError at this await
        # immediately (an anyio shield around it would absorb a native cancel
        # until its own timeout instead, probe-verified), handing control to
        # the drain below.
        job = await asyncio.wait_for(
            asyncio.shield(commit_task), timeout=_UPLOAD_COMMIT_DRAIN_SECONDS
        )
    except asyncio.TimeoutError:
        # No cancellation — the commit itself exceeded the drain bound on a
        # wedged pool/filesystem. The detached task still owns the outcome
        # and will commit or compensate when its threads return.
        logger.error(
            "draft_room: upload commit did not settle within %ss "
            "(draft_id=%s input_id=%s) — the detached task owns the outcome",
            _UPLOAD_COMMIT_DRAIN_SECONDS,
            draft_id,
            input_record.id,
        )
        raise DraftRoomHTTPError(
            503,
            "upload is still being processed; check the draft inputs list "
            "before retrying",
            "commit_pending",
        )
    except asyncio.CancelledError as first_cancel:
        # Drain the commit task under ONE monotonic deadline (anchored at
        # this first cancellation; repeated cancels are absorbed and counted,
        # never restart the clock) inside a shielded scope so an outer anyio
        # cancellation cannot cut the drain short. Shutdown still unwinds:
        # the original cancellation is re-raised once the outcome settles or
        # the deadline passes, and the detached task remains the sole owner
        # of a still-pending outcome (plan R2b).
        cancels = 1
        with anyio.CancelScope(shield=True):
            deadline = time.monotonic() + _UPLOAD_COMMIT_DRAIN_SECONDS
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    done, _pending = await asyncio.wait(
                        {commit_task}, timeout=remaining
                    )
                except asyncio.CancelledError:
                    cancels += 1
                    continue
                if done:
                    break
        if not commit_task.done():
            logger.error(
                "draft_room: upload commit drain timed out after %ss "
                "(draft_id=%s input_id=%s cancels=%d) — the detached task "
                "owns the outcome",
                _UPLOAD_COMMIT_DRAIN_SECONDS,
                draft_id,
                input_record.id,
                cancels,
            )
        raise first_cancel

    return DraftInputUploadResponse(
        input=_to_draft_input(input_record, job.id, job.id),
        job=_to_job(job),
    )


@router.patch("/drafts/{draft_id}/inputs/{input_id}", response_model=DraftInput)
@router.post("/drafts/{draft_id}/inputs/{input_id}", response_model=DraftInput, include_in_schema=False)
async def update_draft_input(
    draft_id: int,
    input_id: int,
    body: InputUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftInput:
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)

    locked_spans_json = None
    if body.locked_spans is not None:
        parsed_text = await _run_store(db,
            lambda: store.get_input_parsed_text(
                draft_id=draft_id, owner_id=owner_id, input_id=input_id
            )
        )
        locked_spans_json = _validate_locked_spans(body.locked_spans, parsed_text)

    updated = await _run_store(db,
        lambda: store.update_input_metadata(
            draft_id=draft_id,
            owner_id=owner_id,
            input_id=input_id,
            role=body.role,
            authority=body.authority,
            as_of_date=body.as_of_date,
            clear_as_of_date=body.clear_as_of_date,
            locked_spans_json=locked_spans_json,
        )
    )
    active_job_id, last_job_id = await to_thread_on_connection(db,
        lambda: (
            store.get_active_parse_job_id(input_id),
            store.get_last_parse_job_id(input_id),
        )
    )
    return _to_draft_input(updated, active_job_id, last_job_id)


@router.get(
    "/drafts/{draft_id}/inputs/{input_id}/content", response_model=DraftInputContent
)
async def get_draft_input_content(
    draft_id: int,
    input_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> DraftInputContent:
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    record = await _run_store(db,
        lambda: store.get_input(draft_id=draft_id, owner_id=owner_id, input_id=input_id)
    )
    parsed_text = await _run_store(db,
        lambda: store.get_input_parsed_text(
            draft_id=draft_id, owner_id=owner_id, input_id=input_id
        )
    )
    return DraftInputContent(
        input_id=input_id, parse_status=record.parse_status, parsed_text=parsed_text
    )


@router.delete("/drafts/{draft_id}/inputs/{input_id}", status_code=204)
async def delete_draft_input(
    draft_id: int,
    input_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    storage: DraftInputStorage = Depends(get_draft_input_storage),
    _csrf_token: str = Depends(csrf_protect),
) -> None:
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    deletion = DraftDeletionService(storage)
    try:
        await to_thread_on_connection(db,
            deletion.delete_input,
            store,
            draft_id=draft_id,
            owner_id=owner_id,
            input_id=input_id,
        )
    except DraftStoreError as exc:
        raise _map_store_error(exc) from exc
    except DraftInputStorageError as exc:
        raise _map_storage_error(exc) from exc


# ── jobs ─────────────────────────────────────────────────────────────────────


@router.get("/drafts/{draft_id}/jobs", response_model=PaginatedResponse[DraftJob])
async def list_draft_jobs(
    draft_id: int,
    job_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftJob]:
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    jobs, total = await _run_store(db,
        lambda: store.list_jobs(
            draft_id=draft_id,
            owner_id=owner_id,
            job_type=job_type,
            status=status,
            page=page,
            per_page=per_page,
        )
    )
    return PaginatedResponse[DraftJob](
        items=[_to_job(j) for j in jobs], total=total, page=page, per_page=per_page
    )


@router.get("/drafts/{draft_id}/jobs/{job_id}", response_model=DraftJob)
async def get_draft_job(
    draft_id: int,
    job_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> DraftJob:
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    job = await _run_store(db,
        lambda: store.get_job(draft_id=draft_id, owner_id=owner_id, job_id=job_id)
    )
    return _to_job(job)


@router.get(
    "/drafts/{draft_id}/jobs/{job_id}/stages",
    response_model=PaginatedResponse[DraftStage],
)
async def list_draft_job_stages(
    draft_id: int,
    job_id: int,
    include_content: bool = Query(False),
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftStage]:
    """Ordered stage attempts and their validated artifacts (SPEC section 8.2).

    Stage bodies are large, so this is paged and ``content_md`` is returned
    only when ``include_content=true`` — never in a job summary.
    """
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    # Resolve the job through its owning draft first: a child ID alone is
    # never sufficient authorization (SPEC section 9.1 rule 5).
    await _run_store(db,
        lambda: store.get_job(draft_id=draft_id, owner_id=owner_id, job_id=job_id)
    )
    stages, total = await _run_store(db,
        lambda: (
            store.list_stages(
                job_id=job_id, limit=per_page, offset=max(page - 1, 0) * per_page
            ),
            _sync_count_stages(db, job_id=job_id),
        )
    )
    return PaginatedResponse[DraftStage](
        items=[_to_stage(s, include_content=include_content) for s in stages],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.post("/drafts/{draft_id}/jobs/{job_id}/cancel", response_model=DraftJob)
async def cancel_draft_job(
    request: Request,
    draft_id: int,
    job_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftJob:
    """Owner-only — allowed even after vault access loss (SPEC 9.1: cancelling
    only reduces private processing, it does not expose vault-derived content)."""
    owner_id = int(user["id"])
    store = DraftStore(db)
    # Bound by the drained unit below; pre-initialized purely so the unit's
    # `nonlocal` target exists (the unit either assigns it or raises).
    job: Optional[DraftJobRecord] = None

    # Issue #1068: request_job_cancel's store-internal commit and the
    # draft_job_cancelled audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised.
    async def _unit() -> None:
        nonlocal job
        job = await _run_store(db,
            lambda: store.request_job_cancel(
                draft_id=draft_id, owner_id=owner_id, job_id=job_id
            )
        )
        await drain_audit(
            safe_record_security_event(
                db,
                event_type="draft_job_cancelled",
                actor=user,
                request=request,
                metadata={
                    "draft_id": draft_id,
                    "job_id": job_id,
                    "job_type": job.job_type,
                    "status": job.status,
                },
            )
        )

    await drained_unit(_unit())
    return _to_job(job)


@router.post(
    "/drafts/{draft_id}/jobs/{job_id}/retry", status_code=202, response_model=DraftJob
)
@limiter.limit(settings.draft_compile_rate_limit)
async def retry_draft_job(
    request: Request,
    draft_id: int,
    job_id: int,
    body: Optional[RetryJobRequest] = None,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    draft_worker: Any = Depends(get_draft_job_processor),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftJob:
    """Retry a failed/cancelled job.

    A parse retry delegates to the store. A compile retry creates a *child*
    job — the terminal job is preserved for audit and never mutated — and
    obeys the same ``Idempotency-Key`` contract as compile. SPEC section 9.2
    makes a compile retry count as a compile request, so the compile rate
    limit applies to this route.
    """
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    parent = await _run_store(db,
        lambda: store.get_job(draft_id=draft_id, owner_id=owner_id, job_id=job_id)
    )

    if parent.job_type != "compile":
        # Precedence parity with the compile branch (review PRR-006): the
        # invalid-state 409 fires before the worker-gate 503. The code stays
        # the store's ``conflict`` (what this branch answered at base) so only
        # the ordering changes, not the client-visible contract.
        if parent.status not in ("failed", "cancelled"):
            raise _conflict("only a failed or cancelled job can be retried", "conflict")
        # Issue #911: a parse retry enqueues onto the same DraftJobProcessor
        # poll loop as uploads — refuse it when no live worker can claim it
        # (after the ownership fetch above, before any new row).
        _require_draft_worker(draft_worker)
        job = await _run_store(db,
            lambda: store.retry_parse_job(
                draft_id=draft_id,
                owner_id=owner_id,
                job_id=job_id,
                timeout_seconds=settings.draft_parse_timeout_seconds,
            )
        )
        return _to_job(job)

    if parent.status not in ("failed", "cancelled"):
        raise _conflict(
            "only a failed or cancelled job can be retried", "invalid_state"
        )
    if (getattr(draft, "mode", "") or "") == "rewrite":
        _assert_rewrite_has_manuscript(draft_id, db)
    # Evaluated in the route (not inside the thread unit) so the read is a
    # single fresh observation per request; the thread function enforces it
    # after replay/guards, before the first mutation (issue #911).
    worker_ok = _worker_available(draft_worker)

    requested = (body.start_stage if body else None) or _RETRY_STAGE_NORMALIZATION.get(
        parent.active_stage or "", parent.active_stage or _DEFAULT_START_STAGE
    )
    requested = _RETRY_STAGE_NORMALIZATION.get(requested, requested)
    if requested not in _START_STAGES:
        requested = _DEFAULT_START_STAGE

    idempotency_key = _validate_idempotency_key(
        request.headers.get(_IDEMPOTENCY_HEADER)
    )

    def _prepare_retry() -> dict[str, Any]:
        # The *compile* fingerprint hashes the NORMALIZED stage (SPEC section
        # 5.4) because it is the checkpoint-resume identity; the *request*
        # fingerprint below hashes the client's requested stage because it is
        # the idempotency identity (SPEC section 8.2, issue #789).
        normalized = _sync_normalize_start_stage(db, job_id=job_id, requested=requested)
        return {
            "input_snapshot": _sync_input_snapshot(store, draft),
            "compile_fingerprint": _sync_compile_fingerprint(
                store, draft, start_stage=normalized
            ),
            "current_revision": store.get_current_revision(
                draft_id=draft_id, owner_id=owner_id
            ),
            "normalized": normalized,
        }

    prepared = await _run_store(db, _prepare_retry)
    current_revision = prepared["current_revision"]
    base_revision_id = current_revision.id if current_revision else None
    fingerprint = _request_fingerprint(
        operation="retry",
        draft=draft,
        # The parent's frozen base, not the live current revision: the retried
        # job itself changes the current revision on success, and a replay
        # after that must still match this fingerprint (issue #789).
        base_revision_id=parent.input_revision_id,
        start_stage=requested,
        parent_job_id=job_id,
        input_snapshot=prepared["input_snapshot"],
    )
    # Provider preflight runs before any job row exists, but a genuine
    # Idempotency-Key replay returns the stored job and must not depend on a
    # live provider probe.
    if not await _run_store(db,
        lambda: _sync_is_idempotent_replay(
            db,
            draft_id=draft_id,
            owner_id=owner_id,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
    ):
        await _preflight_providers(sensitive=draft.tier == "sensitive")
    # Bound by the drained unit below; pre-initialized purely so the unit's
    # `nonlocal` target exists (the unit either assigns it or raises).
    job: Optional[DraftJobRecord] = None

    # Issue #1068: _sync_enqueue_compile's commit, the post-commit job read
    # that feeds the gate, and the gated draft_job_retried audit tail form ONE
    # drained unit — a cancellation delivered exactly at the commit await
    # (after the commit work completed) is absorbed until the audit row is
    # written, then re-raised.
    async def _unit() -> None:
        nonlocal job
        new_job_id, created = await _run_store(db,
            lambda: _sync_enqueue_compile(
                db,
                draft_id=draft_id,
                owner_id=owner_id,
                lock_version=draft.lock_version,
                base_revision_id=base_revision_id,
                requested_start_stage=requested,
                normalized_start_stage=prepared["normalized"],
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                compile_fingerprint=prepared["compile_fingerprint"],
                input_snapshot=prepared["input_snapshot"],
                parent_job_id=job_id,
                attempt_no=parent.attempt_no + 1,
                worker_available=worker_ok,
            )
        )
        job = await _run_store(db,
            lambda: store.get_job(
                draft_id=draft_id, owner_id=owner_id, job_id=new_job_id
            )
        )
        if created:
            await drain_audit(
                safe_record_security_event(
                    db,
                    event_type="draft_job_retried",
                    actor=user,
                    request=request,
                    metadata={
                        "draft_id": draft_id,
                        "job_id": new_job_id,
                        "parent_job_id": job_id,
                        "start_stage": prepared["normalized"],
                        "requested_start_stage": requested,
                        "compile_input_sha256": prepared["compile_fingerprint"],
                        "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
                    },
                )
            )

    await drained_unit(_unit())
    return _to_job(job)


# ── compile ──────────────────────────────────────────────────────────────────


@router.post("/drafts/{draft_id}/compile", status_code=202, response_model=DraftJob)
@limiter.limit(settings.draft_compile_rate_limit)
async def compile_draft(
    request: Request,
    draft_id: int,
    body: CompileRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    draft_worker: Any = Depends(get_draft_job_processor),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftJob:
    """Enqueue one compile job (SPEC section 8.2).

    Snapshots the brief, the input/revision hashes, the prompt bundle and the
    non-secret model IDs onto the job row. The provider-origin allowlist is
    enforced *before* enqueue so a job that could never legally call a model is
    never queued; the orchestrator re-checks before every call.

    ``start_stage`` can never be ``assemble`` — the accepted enum excludes it —
    and is normalized backward to the first prerequisite checkpoint that is
    missing, which for a fresh compile is always ``research``.
    """
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    if (getattr(draft, "mode", "") or "") == "rewrite":
        _assert_rewrite_has_manuscript(draft_id, db)
    # Evaluated in the route (not inside the thread unit) so the read is a
    # single fresh observation per request; the thread function enforces it
    # after replay/guards, before the first mutation (issue #911).
    worker_ok = _worker_available(draft_worker)

    idempotency_key = _validate_idempotency_key(
        request.headers.get(_IDEMPOTENCY_HEADER)
    )

    def _prepare_compile() -> dict[str, Any]:
        # The *compile* fingerprint hashes the NORMALIZED stage (SPEC section
        # 5.4) because it is the checkpoint-resume identity; the *request*
        # fingerprint below hashes the client's requested stage because it is
        # the idempotency identity (SPEC section 8.2, issue #789).
        normalized = _sync_normalize_start_stage(
            db, job_id=None, requested=body.start_stage
        )
        return {
            "input_snapshot": _sync_input_snapshot(store, draft),
            "compile_fingerprint": _sync_compile_fingerprint(
                store, draft, start_stage=normalized
            ),
            "normalized": normalized,
        }

    prepared = await _run_store(db, _prepare_compile)
    fingerprint = _request_fingerprint(
        operation="compile",
        draft=draft,
        base_revision_id=body.base_revision_id,
        start_stage=body.start_stage,
        parent_job_id=None,
        input_snapshot=prepared["input_snapshot"],
    )
    # Provider preflight runs before any job row exists, but a genuine
    # Idempotency-Key replay returns the stored job and must not depend on a
    # live provider probe.
    if not await _run_store(db,
        lambda: _sync_is_idempotent_replay(
            db,
            draft_id=draft_id,
            owner_id=owner_id,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
    ):
        await _preflight_providers(sensitive=draft.tier == "sensitive")
    # Bound by the drained unit below; pre-initialized purely so the unit's
    # `nonlocal` target exists (the unit either assigns it or raises).
    job: Optional[DraftJobRecord] = None

    # Issue #1068: _sync_enqueue_compile's commit, the post-commit job read,
    # and the created-branch draft_compile_requested audit tail form ONE
    # drained unit — a cancellation delivered exactly at the commit await
    # (after the commit work completed) is absorbed until the audit row is
    # written, then re-raised. The idempotent-replay else arm shares the same
    # `if created:` gate (its created=False exits are rollback-preceded — no
    # applied mutation, per the #1068 census classification), so it rides
    # along inside the unit unchanged.
    async def _unit() -> None:
        nonlocal job
        job_id, created = await _run_store(db,
            lambda: _sync_enqueue_compile(
                db,
                draft_id=draft_id,
                owner_id=owner_id,
                lock_version=body.lock_version,
                base_revision_id=body.base_revision_id,
                requested_start_stage=body.start_stage,
                normalized_start_stage=prepared["normalized"],
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                compile_fingerprint=prepared["compile_fingerprint"],
                input_snapshot=prepared["input_snapshot"],
                parent_job_id=None,
                attempt_no=1,
                worker_available=worker_ok,
            )
        )
        job = await _run_store(db,
            lambda: store.get_job(draft_id=draft_id, owner_id=owner_id, job_id=job_id)
        )
        if created:
            await drain_audit(
                safe_record_security_event(
                    db,
                    event_type="draft_compile_requested",
                    actor=user,
                    request=request,
                    metadata={
                        "draft_id": draft_id,
                        "job_id": job_id,
                        "start_stage": prepared["normalized"],
                        "requested_start_stage": body.start_stage,
                        "base_revision_id": body.base_revision_id,
                        "compile_input_sha256": prepared["compile_fingerprint"],
                        "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
                        "tier": draft.tier,
                        "idempotent_replay": False,
                    },
                )
            )
        else:
            # Idempotent replay. The job's request snapshot is a large body, so it
            # is fetched explicitly through the store's dedicated accessor rather
            # than being carried on the DraftJob summary (SPEC section 8.2).
            stored = await _run_store(db,
                lambda: store.get_job_json_field(job_id=job_id, field="input_json")
            )
            await drain_audit(
                safe_record_security_event(
                    db,
                    event_type="draft_compile_requested",
                    actor=user,
                    request=request,
                    metadata={
                        "draft_id": draft_id,
                        "job_id": job_id,
                        "start_stage": stored.get("normalized_start_stage"),
                        "idempotent_replay": True,
                    },
                )
            )

    await drained_unit(_unit())
    return _to_job(job)


# ── SSE events ───────────────────────────────────────────────────────────────


@router.get("/drafts/{draft_id}/events")
async def draft_room_events_stream(
    request: Request, draft_id: int
) -> StreamingResponse:
    """Authenticated notification stream (SPEC section 8.4).

    Auth and the vault read-permission check run against a short-lived pooled
    connection acquired directly from ``request.app.state.db_pool`` and
    released BEFORE the ``StreamingResponse`` begins — mirroring
    ``wiki.py``'s ``GET /api/wiki/events`` (issue #301 connection-lifecycle
    pattern). ``Depends(get_db)`` is deliberately not used here: FastAPI only
    runs its teardown after the whole stream completes, which would pin a
    pool slot for the connection's entire lifetime.
    """
    pool = request.app.state.db_pool
    async with pool.connection_async() as conn:
        user = await _resolve_active_user(
            conn,
            request,
            request.headers.get("authorization"),
            request.cookies.get("access_token"),
        )
        owner_id = int(user["id"])
        store = DraftStore(conn)
        try:
            draft = store.get_draft(draft_id, owner_id)
        except DraftNotFoundError:
            raise DraftRoomHTTPError(404, "draft not found", "not_found")
        if not await _evaluate_policy(conn, user, "vault", draft.vault_id, "read"):
            raise DraftRoomHTTPError(
                403, "no read access to this vault", "vault_access_revoked"
            )
        active_job = _sync_active_job(store, draft_id=draft_id, owner_id=owner_id)
        vault_id = draft.vault_id
    # <-- pooled connection released here, before the SSE stream starts.
    log_db_released("draft_room_events_stream", vault_id=vault_id)

    bus = get_draft_event_bus()
    queue = bus.subscribe(draft_id)

    async def event_generator():
        try:
            subscribed = build_event(
                "subscribed",
                draft_id=draft_id,
                job_id=active_job.id if active_job else None,
                status=active_job.status if active_job else None,
            )
            yield f"data: {json.dumps(subscribed)}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            bus.unsubscribe(draft_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


# ── revisions ────────────────────────────────────────────────────────────────


@router.get(
    "/drafts/{draft_id}/revisions",
    response_model=PaginatedResponse[DraftRevisionSummary],
)
async def list_draft_revisions(
    draft_id: int,
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftRevisionSummary]:
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    revisions, total = await _run_store(db,
        lambda: store.list_revisions(
            draft_id=draft_id, owner_id=owner_id, page=page, per_page=per_page
        )
    )
    return PaginatedResponse[DraftRevisionSummary](
        items=[_to_revision_summary(r) for r in revisions],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get(
    "/drafts/{draft_id}/revisions/{revision_id}", response_model=DraftRevisionDetail
)
async def get_draft_revision(
    draft_id: int,
    revision_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> DraftRevisionDetail:
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    revision = await _run_store(db,
        lambda: store.get_revision(
            draft_id=draft_id,
            owner_id=owner_id,
            revision_id=revision_id,
            include_content=True,
        )
    )
    return _to_revision_detail(revision)


@router.post(
    "/drafts/{draft_id}/revisions", status_code=201, response_model=DraftRevisionDetail
)
async def create_draft_revision(
    draft_id: int,
    body: RevisionCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftRevisionDetail:
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    revision = await _run_store(db,
        lambda: store.create_manual_revision(
            draft_id=draft_id,
            owner_id=owner_id,
            lock_version=body.lock_version,
            base_revision_id=body.base_revision_id,
            content_md=body.content_md,
        )
    )
    return _to_revision_detail(revision)


@router.post(
    "/drafts/{draft_id}/revisions/{revision_id}/ready", response_model=DraftSummary
)
async def mark_revision_ready(
    request: Request,
    draft_id: int,
    revision_id: int,
    body: ReadyRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> DraftSummary:
    """Mark a revision human-approved (SPEC section 12.5).

    The complete precondition list, applied in one transaction by
    :func:`_sync_mark_ready`:

    1. the caller owns the draft and still holds vault ``read``;
    2. the revision is the draft's *current* revision;
    3. the draft has no pending/running job;
    4. ``fact_status`` is ``passed`` or ``findings``;
    5. the successful Fact stage's ``candidate_sha256`` equals the revision's
       ``content_sha256`` byte for byte;
    6. no open ``blocker`` finding remains — a non-waivable one can only be
       cleared by a new revision, a waivable one by a valid waiver;
    7. every waived blocker on this revision has an actor, a non-empty reason,
       the same rule version, and an unchanged span-text hash;
    8. no claim on the revision is still ``open`` with a ``contradicted``,
       ``unsupported``, ``ambiguous`` or ``stale`` verdict;
    9. no evidence the revision depends on has been deleted since Research
       (which instead invalidates Fact and refuses Ready);
    10. a source-only compile requires ``acknowledge_source_only=true``.

    This route is the only path to ``status='ready'`` anywhere in Draft Room —
    rule 8: no processor, retry, or finding resolver can reach it.
    """
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)

    # Issue #1068: _sync_mark_ready's store-internal commit and the
    # draft_ready_marked audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised.
    async def _unit() -> None:
        audit = await _run_store(db,
            lambda: _sync_mark_ready(
                db,
                draft_id=draft_id,
                owner_id=owner_id,
                revision_id=revision_id,
                lock_version=body.lock_version,
                acknowledge_source_only=body.acknowledge_source_only,
            )
        )
        await drain_audit(
            safe_record_security_event(
                db,
                event_type="draft_ready_marked",
                actor=user,
                request=request,
                metadata={"draft_id": draft_id, **audit},
            )
        )

    await drained_unit(_unit())
    updated = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    return await _build_summary(db, store, updated, evaluate, user)


@router.post("/drafts/{draft_id}/revisions/{revision_id}/export")
async def export_draft_revision(
    request: Request,
    draft_id: int,
    revision_id: int,
    format: str = Query("md"),
    acknowledge_not_fact_checked: bool = Query(False),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> Response:
    """Return the exact stored revision bytes with fact/approval-status headers.

    Filename matrix (SPEC section 8.2):

    ============================  ===================  ==========================
    Revision state                Acknowledgement      Filename
    ============================  ===================  ==========================
    fact ``not_run``/``running``  ``acknowledge_not_   ``<title>-rev<N>-UNVERIFIED.md``
    /``invalidated``              fact_checked=true``
    fact ``passed``/``findings``  not required         ``<title>-rev<N>-REVIEW.md``
    but not the Ready revision
    the draft's current           not required         ``<title>-rev<N>.md``
    human-Ready revision
    ============================  ===================  ==========================

    ``X-Draft-Fact-Status`` carries the stored ``fact_status`` verbatim and
    ``X-Draft-Approval-Status`` is ``ready`` or ``not_ready``. The Markdown
    body is returned byte for byte and is never prefixed with a warning or
    otherwise mutated. ``X-Draft-Open-Blockers`` discloses how many ``blocker``
    findings are still ``open`` against the exported revision, so the
    recipient cannot miss unresolved issues the body itself does not show.
    """
    if format != "md":
        raise DraftRoomHTTPError(
            422, "unsupported export format", "unsupported_export_format"
        )
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    revision = await _run_store(db,
        lambda: store.get_revision(
            draft_id=draft_id,
            owner_id=owner_id,
            revision_id=revision_id,
            include_content=True,
        )
    )
    _assert_revision_nonempty(revision)

    fact_status = revision.fact_status
    fact_current = fact_status in _FACT_CURRENT_STATUSES
    # "Only the draft's current human-Ready revision uses the ordinary
    # title/revision filename" — Ready is a property of the draft, so it needs
    # all three: the human approval pointer, the Ready status, and currency.
    is_ready = bool(
        draft.ready_revision_id == revision.id
        and draft.status == "ready"
        and revision.is_current
    )
    if not fact_current:
        if not acknowledge_not_fact_checked:
            raise DraftRoomHTTPError(
                422,
                "export requires acknowledge_not_fact_checked=true because "
                "this revision has no current fact-check result",
                "export_ack_required",
            )
        tag = "UNVERIFIED"
    elif is_ready:
        tag = ""
    else:
        tag = "REVIEW"
    approval_status = "ready" if is_ready else "not_ready"
    open_blockers = await _run_store(db,
        lambda: store.count_open_blockers(
            draft_id=draft_id, owner_id=owner_id, revision_id=revision.id
        )
    )

    filename = _export_filename(draft.title, revision.revision_no, tag)

    # Issue #1068: record_event("exported")'s store-internal commit and the
    # draft_exported audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised.
    async def _unit() -> None:
        await _run_store(db,
            lambda: store.record_event(
                draft_id=draft_id,
                owner_id=owner_id,
                event_type="exported",
                actor_user_id=owner_id,
                revision_id=revision.id,
                payload={
                    "format": "md",
                    "fact_status": fact_status,
                    "approval_status": approval_status,
                    "content_sha256": revision.content_sha256,
                    "open_blockers": open_blockers,
                    "acknowledged_not_fact_checked": bool(acknowledge_not_fact_checked),
                },
            )
        )
        await drain_audit(
            safe_record_security_event(
                db,
                event_type="draft_exported",
                actor=user,
                request=request,
                metadata={
                    "draft_id": draft_id,
                    "revision_id": revision.id,
                    "format": "md",
                    "fact_status": fact_status,
                    "approval_status": approval_status,
                    "content_sha256": revision.content_sha256,
                },
            )
        )

    await drained_unit(_unit())
    # RFC 6266: the ASCII-safe ``filename`` parameter stays for legacy
    # clients, and the additive ``filename*`` parameter carries the raw title
    # (percent-encoded, ``safe=""`` so a title's own ``/`` never passes
    # through) so non-ASCII titles survive end-to-end for modern clients
    # (issue #789 — the ASCII name deliberately ASCII-folds them).
    raw_name = fold_title_separators(draft.title or "draft")
    disposition = (
        f'attachment; filename="{filename}"; '
        f"filename*=UTF-8''{quote(raw_name, safe='')}-rev{revision.revision_no}"
    )
    if tag:
        disposition += f"-{tag}"
    disposition += ".md"
    return Response(
        content=revision.content_md or "",
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": disposition,
            "X-Draft-Fact-Status": fact_status,
            "X-Draft-Approval-Status": approval_status,
            "X-Draft-Content-Sha256": revision.content_sha256,
            "X-Draft-Open-Blockers": str(open_blockers),
        },
    )


def _validate_promotion_organization(
    db: sqlite3.Connection,
    *,
    vault_id: int,
    folder_id: Optional[int],
    tag_ids: list[int],
) -> None:
    """Reject an unusable ``folder_id``/``tag_ids`` *before any promotion side
    effect runs* — no copied bytes, no ``files`` row, no ``draft_promotions``
    row, no enqueue. A promotion that reports failure after already writing
    the document would make the audit trail lie and turn a client retry into
    a duplicate, so every id here must be confirmed to exist and belong to
    ``vault_id`` up front, never discovered as a failure afterward.
    """
    if folder_id is not None:
        row = db.execute(
            "SELECT vault_id FROM folders WHERE id = ?", (folder_id,)
        ).fetchone()
        if row is None:
            raise DraftRoomHTTPError(
                404, "folder not found", "folder_not_found", {"folder_id": folder_id}
            )
        if int(row["vault_id"]) != vault_id:
            raise DraftRoomHTTPError(
                409,
                "folder belongs to a different vault",
                "folder_wrong_vault",
                {"folder_id": folder_id},
            )
    for tag_id in tag_ids:
        row = db.execute("SELECT vault_id FROM tags WHERE id = ?", (tag_id,)).fetchone()
        if row is None:
            raise DraftRoomHTTPError(
                404, "tag not found", "tag_not_found", {"tag_id": tag_id}
            )
        if int(row["vault_id"]) != vault_id:
            raise DraftRoomHTTPError(
                409,
                "tag belongs to a different vault",
                "tag_wrong_vault",
                {"tag_id": tag_id},
            )


def _duplicate_context(exc: DraftPromotionDuplicateError) -> dict[str, Any]:
    """``{"existing_file_id": <id>}`` when the conflicting file id is known,
    else ``{}`` (never a fabricated placeholder like ``-1``). ``context`` is
    itself omitted from the response entirely when empty (see
    ``DraftRoomHTTPError``/``draft_room_exception_handler``)."""
    if exc.existing_file_id is None:
        return {}
    return {"existing_file_id": exc.existing_file_id}


async def _run_promotion(
    coro,
    *,
    db: sqlite3.Connection,
    request: Request,
    user: dict,
    draft_id: int,
):
    """Await a ``promote_input``/``promote_revision`` call and translate its
    domain errors, shared by both the input and revision branches below.

    When ``exc.cleanup_incomplete`` is set — the promotion service's own
    compensation (delete the just-created ``files``/``draft_promotions`` rows
    and the bytes) itself failed after a later step in the same attempt
    failed — an orphan may genuinely exist. That is recorded as its own
    security-audit event so an operator can find it, and surfaced with a
    status/code distinguishable from an ordinary clean failure.
    """
    try:
        return await coro
    except DraftPromotionDuplicateError as exc:
        if exc.cleanup_incomplete:
            # Issue #916: a failed compensation is a server-side fault (an
            # orphan may exist) even though the response is a client 4xx, so
            # the error channel carries one record with draft_id + class
            # name only — never the exception message (the #789 leak class).
            logger.error(
                "draft_room: promotion cleanup incomplete draft_id=%s error=%s",
                draft_id,
                type(exc).__name__,
            )
            await _record_promotion_cleanup_failure(db, request, user, draft_id, exc)
        raise DraftRoomHTTPError(
            409, str(exc), "duplicate_document", _duplicate_context(exc)
        ) from exc
    except DraftPromotionTooLargeError as exc:
        if exc.cleanup_incomplete:
            # Issue #916 (same shape as the duplicate branch above).
            logger.error(
                "draft_room: promotion cleanup incomplete draft_id=%s error=%s",
                draft_id,
                type(exc).__name__,
            )
            await _record_promotion_cleanup_failure(db, request, user, draft_id, exc)
        raise DraftRoomHTTPError(413, str(exc), "promotion_too_large") from exc
    except DraftPromotionPathConflictError as exc:
        if exc.cleanup_incomplete:
            # Issue #916 (same shape as the duplicate branch above). This
            # ERROR coexists with the #1119 WARNING below by design: the
            # warning discloses the raw destination path of the
            # client-triggerable conflict; the ERROR reports the failed
            # cleanup — distinct facts, distinct channels.
            logger.error(
                "draft_room: promotion cleanup incomplete draft_id=%s error=%s",
                draft_id,
                type(exc).__name__,
            )
            await _record_promotion_cleanup_failure(db, request, user, draft_id, exc)
        # issue #1119: the client-visible 409 detail is a fixed string — it
        # must not echo the server filesystem destination path that
        # str(exc) embeds. The RAW path (repr-escaping-free, so single
        # backslashes survive on Windows) is logged server-side from the
        # structured attribute. Level is warning, not error: this is a
        # client-triggerable 409 (the module doctrine at :296-299 keeps 4xx
        # out of the error channel; review PO-001).
        logger.warning(
            "draft_room: promotion path conflict draft_id=%s dest_path=%s (%s)",
            draft_id,
            getattr(exc, "dest_path", None),
            exc,
        )
        raise DraftRoomHTTPError(
            409,
            "a files row already exists for the destination path",
            "promotion_path_conflict",
        ) from exc
    except DraftPromotionError as exc:
        # A 500 must never be silent (issue #789): every exit from this branch
        # carries the exception into the server log. The cleanup-incomplete
        # sub-branch answers with a fixed client detail — the raw wrapped
        # exception text (which embeds infra errors like pool exhaustion) is
        # logged here and recorded in the audit event, not echoed to clients.
        logger.exception("draft_room: promotion failed draft_id=%s", draft_id)
        if exc.cleanup_incomplete:
            await _record_promotion_cleanup_failure(db, request, user, draft_id, exc)
            raise DraftRoomHTTPError(
                500,
                "promotion failed and cleanup could not be verified",
                "promotion_failed_incomplete_cleanup",
            ) from exc
        raise DraftRoomHTTPError(500, "promotion failed", "internal_error") from exc


async def _record_promotion_cleanup_failure(
    db: sqlite3.Connection,
    request: Request,
    user: dict,
    draft_id: int,
    exc: DraftPromotionError,
) -> None:
    """Best-effort audit trail for the rare case where a failed promotion's
    own compensating deletes also failed, so an orphan ``files`` row,
    ``draft_promotions`` row, or on-disk file may still exist. Distinct
    ``event_type`` from ``draft_promoted`` so operators can search for it
    specifically."""
    await drain_audit(
        safe_record_security_event(
            db,
            event_type="draft_promotion_cleanup_failed",
            actor=user,
            request=request,
            metadata={"draft_id": draft_id, "detail": str(exc)},
        )
    )


def _apply_promotion_organization(
    db: sqlite3.Connection,
    *,
    vault_id: int,
    file_id: int,
    folder_id: Optional[int],
    tag_ids: list[int],
) -> None:
    """Apply an already-validated folder/tag assignment to a just-promoted file.

    Reuses the exact stores the folders/tags surface already uses (never
    duplicated logic). Callers must run :func:`_validate_promotion_organization`
    first — by the time this runs, the promotion itself has already happened
    (the ``files``/``draft_promotions`` rows exist and ingestion is enqueued),
    so a failure here (e.g. a concurrent delete of the folder/tag between
    validation and this call) must never be reported as a promotion failure;
    see the caller for how that is surfaced instead.
    """
    if folder_id is not None:
        FolderStore(db).move_documents(vault_id, [file_id], folder_id)
    if tag_ids:
        TagStore(db).assign_tags(vault_id, [file_id], tag_ids)


@router.post(
    "/drafts/{draft_id}/promote", status_code=202, response_model=PromoteResponse
)
@limiter.limit(settings.draft_upload_rate_limit)
async def promote_draft_source(
    request: Request,
    draft_id: int,
    body: PromoteRequest,
    db: sqlite3.Connection = Depends(get_db),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
    background_processor: BackgroundProcessor = Depends(get_background_processor),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    storage: DraftInputStorage = Depends(get_draft_input_storage),
    _csrf_token: str = Depends(csrf_protect),
) -> PromoteResponse:
    """Copy a draft input or revision into the draft's vault as a normal
    document and enqueue it through the existing ingestion/indexing workflow
    (SPEC sections 3.4, 6.4, 8.2; issue #437).

    Promotion never mutates the source ``draft_inputs``/``draft_revisions``
    row and never marks it indexed — the promoted bytes are a copy, written
    by :mod:`app.services.draft_promotion`, the internal ingestion seam a
    normal document upload also reaches (duplicate-content check, a `files`
    row, ``background_processor.enqueue``) — but promotion performs its own
    exclusive `files`-row insert rather than the shared path-keyed upsert
    ``_do_upload`` uses, so it can never adopt or corrupt a document it did
    not create (see the service module's docstring). It requires vault
    ``write`` — not just ``read`` — because, unlike every other Draft Room
    operation, it creates a document other vault members can see.
    """
    _require_enabled()
    if body.source_type not in _PROMOTE_SOURCE_TYPES:
        raise DraftRoomHTTPError(
            422,
            f"source_type must be one of {sorted(_PROMOTE_SOURCE_TYPES)}",
            "validation_failed",
        )

    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_write(evaluate, user, draft.vault_id)

    if draft.status == "archived":
        raise DraftRoomHTTPError(
            409, "an archived draft cannot be promoted", "invalid_state"
        )

    # Issue #902: promotion enqueues normal ingestion through the shared
    # background processor — refuse it BEFORE copying any bytes or creating
    # any `files`/`draft_promotions` row when that worker cannot consume the
    # job (a None processor today answers a post-compensation 500
    # `promotion_failed_incomplete_cleanup`; a mounted-but-not-running one
    # answers 202 for a job nobody claims). The gate reads the INJECTED
    # processor (the same object this route uses to enqueue).
    _require_draft_worker(background_processor)

    # Validate the organization target(s) up front, before any promotion side
    # effect (copied bytes, `files` row, `draft_promotions` row, enqueue) —
    # see `_validate_promotion_organization` for why this must run first.
    if body.folder_id is not None or body.tag_ids:
        await to_thread_on_connection(db,
            _validate_promotion_organization,
            db,
            vault_id=draft.vault_id,
            folder_id=body.folder_id,
            tag_ids=body.tag_ids,
        )

    revision_fact_status: Optional[str] = None
    was_ready_revision: Optional[bool] = None
    # Bound by the drained unit below; pre-initialized purely so the unit's
    # `nonlocal` target exists (the unit either assigns it or raises).
    result = None

    # Issue #1068: the promotion service's files-row registration commit (via
    # _run_promotion, BOTH the input and the revision arm), the post-commit
    # organization assignment, the draft_events row, and the draft_promoted
    # audit tail form ONE drained unit — a cancellation delivered exactly at
    # the commit await (after the commit work completed) is absorbed until
    # the audit row is written, then re-raised. The three BaseException
    # guards keep their semantics verbatim INSIDE the unit.
    async def _unit() -> None:
        nonlocal result, revision_fact_status, was_ready_revision
        if body.source_type == "input":
            input_record = await _run_store(db,
                lambda: store.get_input(
                    draft_id=draft_id, owner_id=owner_id, input_id=body.source_id
                )
            )
            if input_record.parse_status != "ready":
                raise DraftRoomHTTPError(
                    409, "input is not ready for promotion", "input_not_ready"
                )
            result = await _run_promotion(
                promote_input(
                    storage=storage,
                    db_pool=db_pool,
                    background_processor=background_processor,
                    draft_id=draft_id,
                    vault_id=draft.vault_id,
                    title=body.title,
                    promoted_by=owner_id,
                    input_record=input_record,
                ),
                db=db,
                request=request,
                user=user,
                draft_id=draft_id,
            )
        else:
            revision_record = await _run_store(db,
                lambda: store.get_revision(
                    draft_id=draft_id,
                    owner_id=owner_id,
                    revision_id=body.source_id,
                    include_content=True,
                )
            )
            # An empty revision can never be promoted.
            _assert_revision_nonempty(revision_record)
            revision_fact_status = revision_record.fact_status
            was_ready_revision = bool(draft.ready_revision_id == revision_record.id)
            result = await _run_promotion(
                promote_revision(
                    storage=storage,
                    db_pool=db_pool,
                    background_processor=background_processor,
                    draft_id=draft_id,
                    vault_id=draft.vault_id,
                    title=body.title,
                    promoted_by=owner_id,
                    revision_record=revision_record,
                ),
                db=db,
                request=request,
                user=user,
                draft_id=draft_id,
            )

        # The promotion itself has now genuinely happened (`files` and
        # `draft_promotions` rows exist, ingestion is enqueued) — organization
        # (folder/tags) was already validated to exist in this vault above, but a
        # race (e.g. concurrent delete) could still make the assignment itself
        # fail. That must never be reported as a promotion failure: the document
        # exists and a client retry would create a duplicate. Record it in the
        # audit payload instead of raising.
        organization_error: Optional[str] = None
        if body.folder_id is not None or body.tag_ids:
            try:
                await to_thread_on_connection(db,
                    _apply_promotion_organization,
                    db,
                    vault_id=draft.vault_id,
                    file_id=result.file_id,
                    folder_id=body.folder_id,
                    tag_ids=body.tag_ids,
                )
            except BaseException as exc:  # noqa: BLE001 — must not turn a real success into a reported failure; includes cancellation, which must not skip the audit write below either
                organization_error = str(exc)
                logger.warning(
                    "draft_room: promotion organization step failed after promotion "
                    "succeeded (draft_id=%s file_id=%s): %s",
                    draft_id,
                    result.file_id,
                    exc,
                )

        # The promotion has genuinely happened (files/draft_promotions rows
        # exist, ingestion is enqueued) -- exactly like `organization_error`
        # above, nothing from this point on may turn the response into a
        # failure. `record_event` starts with `DraftStore.get_draft`, which 404s
        # if the draft was deleted between enqueue and here; that must be
        # recorded and logged, never allowed to make the client believe the
        # promotion it can already see evidence of (a real, enqueued document)
        # never happened.
        draft_event_error: Optional[str] = None
        try:
            await _run_store(db,
                lambda: store.record_event(
                    draft_id=draft_id,
                    owner_id=owner_id,
                    event_type="promoted",
                    actor_user_id=owner_id,
                    revision_id=result.source_id
                    if body.source_type == "revision"
                    else None,
                    payload={
                        "source_type": result.source_type,
                        "source_id": result.source_id,
                        "vault_id": result.vault_id,
                        "file_id": result.file_id,
                    },
                )
            )
        except BaseException as exc:  # noqa: BLE001 — must not turn a real success into a reported failure; includes cancellation, which must not skip the audit write below either
            draft_event_error = str(exc)
            logger.warning(
                "draft_room: failed to record draft_events row after promotion "
                "succeeded (draft_id=%s file_id=%s): %s",
                draft_id,
                result.file_id,
                exc,
            )

        # The very last thing that may be skipped, and even this must not
        # prevent the 202 response: nothing before this point can propagate
        # past it any more (both guards above now catch BaseException), so this
        # is deliberately the final opportunity to record provenance for a
        # promotion that has already, irreversibly, happened.
        try:
            await drain_audit(
                safe_record_security_event(
                    db,
                    event_type="draft_promoted",
                    actor=user,
                    request=request,
                    metadata={
                        "draft_id": draft_id,
                        "source_type": result.source_type,
                        "source_id": result.source_id,
                        "source_sha256": result.source_sha256,
                        "vault_id": result.vault_id,
                        "file_id": result.file_id,
                        "filename": result.filename,
                        "revision_fact_status": revision_fact_status,
                        "was_ready_revision": was_ready_revision,
                        "organization_error": organization_error,
                        "draft_event_error": draft_event_error,
                    },
                )
            )
        except BaseException as exc:  # noqa: BLE001 — the promotion already succeeded; this must not prevent the response either
            logger.warning(
                "draft_room: failed to record draft_promoted security audit "
                "event (draft_id=%s file_id=%s): %s",
                draft_id,
                result.file_id,
                exc,
            )

    await drained_unit(_unit())

    return PromoteResponse(
        promotion_id=result.promotion_id,
        draft_id=result.draft_id,
        vault_id=result.vault_id,
        source_type=result.source_type,
        source_id=result.source_id,
        source_sha256=result.source_sha256,
        file_id=result.file_id,
        filename=result.filename,
        created_at=result.created_at,
    )


# ── evidence, claims, findings ───────────────────────────────────────────────


@router.get(
    "/drafts/{draft_id}/evidence", response_model=PaginatedResponse[DraftEvidence]
)
async def list_draft_evidence(
    draft_id: int,
    job_id: Optional[int] = Query(None),
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftEvidence]:
    """Paginated evidence snapshots with a deleted-source marker.

    Defaults to the job that produced the draft's current revision. Evidence
    passages are large, so they are only ever reachable through this paged
    route — never embedded in a draft summary or detail.
    """
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)

    if job_id is not None:
        # Resolve through the owning draft before the evidence query.
        await _run_store(db,
            lambda: store.get_job(draft_id=draft_id, owner_id=owner_id, job_id=job_id)
        )
        resolved_job_id: Optional[int] = job_id
    else:
        current = await _run_store(db,
            lambda: store.get_current_revision(draft_id=draft_id, owner_id=owner_id)
        )
        resolved_job_id = current.job_id if current else None
    if resolved_job_id is None:
        return PaginatedResponse[DraftEvidence](
            items=[], total=0, page=page, per_page=per_page
        )

    records, total = await _run_store(db,
        lambda: (
            store.list_evidence(
                job_id=resolved_job_id,
                limit=per_page,
                offset=max(page - 1, 0) * per_page,
            ),
            _sync_count_evidence(db, job_id=resolved_job_id),
        )
    )
    return PaginatedResponse[DraftEvidence](
        items=[_to_evidence(r) for r in records],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get("/drafts/{draft_id}/claims", response_model=PaginatedResponse[DraftClaim])
async def list_draft_claims(
    draft_id: int,
    revision_id: Optional[int] = Query(None),
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftClaim]:
    """Paginated atomic claims with their authorized source links.

    Each source carries ``lexical_overlap_score`` — a per-citation lexical
    diagnostic, never a confidence or verification score (SPEC section 12.3).
    """
    if status is not None and status not in CLAIM_STATUSES:
        raise DraftRoomHTTPError(
            422, f"status must be one of {sorted(CLAIM_STATUSES)}", "validation_failed"
        )
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)

    if revision_id is not None:
        # Constrain the revision through the owning draft before reading claims.
        revision = await _run_store(db,
            lambda: store.get_revision(
                draft_id=draft_id,
                owner_id=owner_id,
                revision_id=revision_id,
                include_content=False,
            )
        )
    else:
        revision = await _run_store(db,
            lambda: store.get_current_revision(draft_id=draft_id, owner_id=owner_id)
        )
    if revision is None:
        return PaginatedResponse[DraftClaim](
            items=[], total=0, page=page, per_page=per_page
        )
    target_revision_id = revision.id

    def _load() -> tuple[list[DraftClaimRecord], int]:
        return _scan_filtered(
            lambda limit, offset: store.list_claims(
                revision_id=target_revision_id, limit=limit, offset=offset
            ),
            lambda record: status is None or record.status == status,
            page=page,
            per_page=per_page,
        )

    claims, total = await _run_store(db, _load)
    sources = await _run_store(db,
        lambda: {
            claim.id: store.list_claim_sources(
                claim_id=claim.id, limit=_MAX_CLAIM_SOURCES
            )
            for claim in claims
        }
    )
    return PaginatedResponse[DraftClaim](
        items=[_to_claim(c, sources.get(c.id, [])) for c in claims],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get(
    "/drafts/{draft_id}/findings", response_model=PaginatedResponse[DraftFinding]
)
async def list_draft_findings(
    draft_id: int,
    revision_id: Optional[int] = Query(None),
    status: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    page: int = Query(1, ge=1, le=MAX_LIST_PAGE),
    per_page: int = Query(50, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> PaginatedResponse[DraftFinding]:
    """Paginated findings plus their disposition eligibility."""
    if status is not None and status not in FINDING_STATUSES:
        raise DraftRoomHTTPError(
            422,
            f"status must be one of {sorted(FINDING_STATUSES)}",
            "validation_failed",
        )
    if severity is not None and severity not in FINDING_SEVERITIES:
        raise DraftRoomHTTPError(
            422,
            f"severity must be one of {sorted(FINDING_SEVERITIES)}",
            "validation_failed",
        )
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)

    # The disposition flags must agree with the disposition route (issue
    # #788): fetch the current revision and the compile-liveness probe so
    # every item's can_apply reflects revision currency, draft status, and
    # active-compile eligibility. All post-authorization child reads share
    # ONE store hop and never re-read the drafts row (issue #901 AC3);
    # authorization order is unchanged — ownership, then vault read, then
    # child reads (SPEC 9.1 rule 2).
    current_revision_id, has_active_compile, findings, total = await _run_store(db,
        lambda: store.findings_page_after_authorization(
            draft_id=draft_id,
            revision_id=revision_id,
            status=status,
            severity=severity,
            limit=per_page,
            offset=max(page - 1, 0) * per_page,
        )
    )
    return PaginatedResponse[DraftFinding](
        items=[
            _to_finding(
                f,
                current_revision_id=current_revision_id,
                draft_status=draft.status,
                has_active_compile=has_active_compile,
            )
            for f in findings
        ],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.post(
    "/drafts/{draft_id}/findings/{finding_id}/disposition",
    response_model=FindingDispositionResponse,
)
async def dispose_draft_finding(
    request: Request,
    response: Response,
    draft_id: int,
    finding_id: int,
    body: FindingDispositionRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
) -> FindingDispositionResponse:
    """Apply, dismiss, or waive a finding (SPEC section 8.2).

    * ``apply`` needs a current-revision finding with a suggestion and an
      unchanged span hash. It splices exactly that span into a new immutable
      manual revision in one transaction and invalidates Ready/Fact. A stale
      span is 409 ``stale_span``, never a silent overwrite. Responds 201.
    * ``dismiss`` is prohibited for blockers (409 ``blocker_not_dismissable``).
    * ``waive`` needs ``waivable=1``, an unchanged span text and rule version,
      a user actor, and a non-empty ``note``.
    * ``dismiss``/``waive`` of a finding that is no longer ``open`` is refused
      409 ``finding_not_open`` with ``lock_version`` unchanged (issue #901);
      earlier preconditions keep their own codes (a blocker's dismissal is
      refused 409 ``blocker_not_dismissable``, a non-waivable waive 409
      ``finding_not_waivable``, a blank note 422).
    * A constraint violation raised inside the disposition transaction
      (``sqlite3.IntegrityError``) keeps the 409 ``conflict`` mapping; other
      storage faults (e.g. ``sqlite3.OperationalError`` lock contention)
      surface as server-side 5xx, NOT 409 (issue #901).

    Dismiss and waive additionally refuse an archived draft (409
    ``invalid_state``) and a stale ``lock_version`` (409
    ``stale_lock_version``) from inside the same transaction that writes the
    status change, the lock bump, and the audit event — so all three persist
    together or not at all (issue #788).

    Pipeline-authored resolutions use the internal ``resolved_by_revision``
    status and never travel through this route, so they cannot impersonate a
    user action.
    """
    _require_enabled()
    owner_id = int(user["id"])
    store = DraftStore(db)
    draft = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    await _require_vault_read(evaluate, user, draft.vault_id)
    finding = await _run_store(db,
        lambda: _sync_get_finding(
            db, draft_id=draft_id, owner_id=owner_id, finding_id=finding_id
        )
    )
    if draft.lock_version != body.lock_version:
        raise _conflict(
            "draft was modified by another request; reload and retry",
            "stale_lock_version",
        )

    new_revision: Optional[DraftRevisionRecord] = None

    # Issue #1068: the disposition's store-internal commit (whichever of the
    # three arms ran — _sync_apply_finding's splice transaction,
    # dismiss_finding's, or waive_finding's guarded transaction) and the
    # draft_finding_{action} audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised. The
    # post-commit revision read (apply arm) stays inside the unit with the
    # audit that consumes it.
    async def _unit() -> None:
        nonlocal new_revision
        if body.action == "apply":
            revision_id = await _run_store(db,
                lambda: _sync_apply_finding(
                    db,
                    draft_id=draft_id,
                    owner_id=owner_id,
                    finding_id=finding_id,
                    lock_version=body.lock_version,
                    base_revision_id=body.base_revision_id,
                    note=body.note,
                )
            )
            new_revision = await _run_store(db,
                lambda: store.get_revision(
                    draft_id=draft_id,
                    owner_id=owner_id,
                    revision_id=revision_id,
                    include_content=False,
                )
            )
            response.status_code = 201
        elif body.action == "dismiss":
            if finding.severity == "blocker":
                raise _conflict(
                    "a blocker cannot be dismissed; resolve it with a revision or a "
                    "valid waiver",
                    "blocker_not_dismissable",
                )
            await _run_store(db,
                lambda: store.dismiss_finding(
                    draft_id=draft_id,
                    finding_id=finding_id,
                    resolved_by=owner_id,
                    resolution_note=body.note,
                    lock_version=body.lock_version,
                )
            )
        else:
            if not (body.note or "").strip():
                raise DraftRoomHTTPError(
                    422,
                    "waiving a finding requires a non-empty note",
                    "waiver_reason_required",
                )
            if not finding.waivable:
                raise _conflict("this finding is not waivable", "finding_not_waivable")
            await _assert_waiver_text_unchanged(
                db, store, draft_id, owner_id, finding
            )
            await _run_store(db,
                lambda: store.waive_finding(
                    draft_id=draft_id,
                    finding_id=finding_id,
                    resolved_by=owner_id,
                    resolution_note=str(body.note),
                    # SPEC section 8.2: a waiver pins the rule version and the exact
                    # text it was granted against, so a later edit invalidates it.
                    waiver_rule_version=finding.rule_version,
                    waiver_text_sha256=finding.span_text_sha256,
                    lock_version=body.lock_version,
                )
            )

        # No route-tail draft_events row: each disposition writes exactly one
        # ``draft_events`` row inside its own transaction — apply's has existed
        # there all along, and dismiss/waive moved theirs into DraftStore with
        # the same guards (issue #788 / T1-08-K-02). (The best-effort global
        # ``security_audit_log`` tail below is a separate, platform-level
        # record, not the draft event ledger.) The note text stays in
        # ``draft_findings.resolution_note``; payloads carry IDs and codes only.
        await drain_audit(
            safe_record_security_event(
                db,
                event_type=f"draft_finding_{body.action}",
                actor=user,
                request=request,
                metadata={
                    "draft_id": draft_id,
                    "finding_id": finding_id,
                    "action": body.action,
                    "rule_id": finding.rule_id,
                    "rule_version": finding.rule_version,
                    "severity": finding.severity,
                    # SPEC 6.3 / 17.1 item 24 (issue #1135 claim 1): the
                    # non-cascaded security audit log must stay content-free.
                    # The span hash stays in draft_findings (waiver-text
                    # pinning reads it there); it must NOT ride the audit
                    # row, which survives draft deletion.
                    "revision_id": new_revision.id
                    if new_revision
                    else finding.revision_id,
                },
            )
        )

    await drained_unit(_unit())
    updated = await _run_store(db,
        lambda: _sync_get_finding(
            db, draft_id=draft_id, owner_id=owner_id, finding_id=finding_id
        )
    )
    refreshed = await _run_store(db, lambda: store.get_draft(draft_id, owner_id))
    # The response's currency clause must use the same input the list route
    # uses (issue #901 AC2): the draft's CURRENT revision. Apply already
    # holds it — the splice just created it — so only dismiss/waive pay for
    # the read.
    current_revision = (
        new_revision
        if new_revision is not None
        else await _run_store(db,
            lambda: store.get_current_revision(draft_id=draft_id, owner_id=owner_id)
        )
    )
    return FindingDispositionResponse(
        finding=_to_finding(
            updated,
            current_revision_id=(
                new_revision.id
                if new_revision is not None
                else (current_revision.id if current_revision is not None else None)
            ),
            draft_status=refreshed.status,
            has_active_compile=await _run_store(db,
                lambda: store.has_active_compile_job(draft_id)
            ),
        ),
        revision=_to_revision_summary(new_revision) if new_revision else None,
    )
