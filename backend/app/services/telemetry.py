"""Turn correlation and measured telemetry (issue #518, Workstream E3).

Per-turn correlation ids, stage durations, and first-useful-content latency
are retained for local snapshots. Queue measurements, provider outcomes,
embedding cache hits, and HTTP request metrics are exposed as Prometheus text
at ``GET /metrics``. Provider HTTP calls carry W3C ``traceparent`` and
``X-Request-ID`` headers.

Multiprocess-safe aggregation: every ``Telemetry`` instance owning a
``registry_dir`` flushes its counters to a per-process JSON shard in that
directory; ``metrics_text()`` aggregates every shard, so one scraper per
replica set observes the sum. (Polling-grade aggregation; a Redis or OTel
collector upgrade path is documented in docs/operations.md.)

``TELEMETRY_ENABLED=false`` (or ``Telemetry(enabled=False)``) is inert:
recorders are no-ops, snapshots stay empty, no ``ragapp_`` samples are
rendered, and no correlation headers are produced.

OTLP export is an OPTIONAL EXTRA: installing the pinned packages from
backend/requirements-otel.txt and setting OTEL_EXPORTER_OTLP_ENDPOINT
activates ``maybe_init_otel_export()`` (called from ``init_telemetry``),
which bridges the counters here to an OTLP metric exporter. Without the
packages or the endpoint nothing OTel-related loads. The GenAI semantic
conventions (open-telemetry/semantic-conventions-genai) are Development
status with no stable release as of 2026-09 — pin the exact version you
deploy and do not describe them as stable (docs/operations.md).
"""

import hashlib
import json
import logging
import math
import os
import secrets
import socket
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Dict, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

PROVIDER_OUTCOMES = ("ok", "partial", "unavailable", "empty")

# Module-local alias for the shard serializer. Tests patch THIS, not
# ``json.dumps`` — telemetry imports the stdlib module, so patching
# ``telemetry.json.dumps`` would mutate json for the whole process.
_dumps = json.dumps

METRIC_CHAT_TURNS = "ragapp_chat_turns_total"
METRIC_QUEUE_DEPTH = "ragapp_queue_depth"
METRIC_QUEUE_WAIT = "ragapp_queue_wait_seconds"
METRIC_PROVIDER_CALLS = "ragapp_provider_calls_total"
METRIC_EVALUATOR_FAIL_OPEN = "ragapp_retrieval_evaluator_fail_open_total"
METRIC_EMBEDDING_CACHE_HITS = "ragapp_embedding_cache_hits_total"
METRIC_SHARD_FLUSH_FAILURES = "ragapp_telemetry_shard_flush_failures_total"
METRIC_HTTP_REQUESTS = "ragapp_http_requests_total"
METRIC_HTTP_DURATION = "ragapp_http_request_duration_seconds"
HTTP_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
TURN_HISTORY_CAP = 10000

# Per-class cap on retained queue-wait/queue-depth history (issue #936 AC6):
# the lists are re-serialized in full on every write-through flush, so an
# unbounded history grows shard size and lock-hold time with process
# lifetime. 200 samples per class keeps percentiles honest while bounding
# the serialized blob.
QUEUE_HISTORY_CAP = 200

# Rate-limit window (seconds, monotonic) for operator-facing WARNINGs about
# shard flush failures and skipped shards (issue #936 AC1/AC3): a persistent
# failure must be visible but must not flood the log on every record.
_FLUSH_WARN_INTERVAL = 60.0
# Bound for the per-shard warning-suppression ledger (r2 review RP-2/PO-2):
# entries are keyed by per-incarnation shard names and previously grew
# monotonically; past this cap the oldest entries are evicted (an evicted
# shard may warn again once — the harmless direction).
_WARN_STATE_MAX = 1024

# Retention window (seconds) before a same-domain dead shard can be retired.
_SHARD_STALE_SECONDS = 3600.0

# Magnitude ceiling for a single queue-list sample (a wait in seconds or a
# queue depth): anything above 1e9 is not a real measurement, and letting
# one through lets the cross-shard SUM overflow into OverflowError (which
# would 500 the unauthenticated /metrics scrape — the exact contract
# violation this validation exists to prevent).
_MAX_QUEUE_SAMPLE = 1e9
# HTTP counters and cumulative duration can legitimately exceed the queue
# sample ceiling on busy, long-lived workers.
_MAX_HTTP_AGGREGATE = 2**53
# POSIX pid_t is a signed int32; os.kill() converts the pid through
# _Py_PARSE_PID and raises OverflowError (an ArithmeticError, NOT an
# OSError) above INT_MAX — the r2 swarm review (F-001, critic-confirmed)
# showed a hostile shard NAME with a 20+ digit pid segment escaping the
# prune's except-OSError guard and 500ing unauthenticated /metrics on
# every scrape. The prune never probes a pid above this bound (such a
# shard is retained as unknown-ownership, the conservative direction),
# and _pid_alive's POSIX leg catches OverflowError defensively.
_MAX_PID = 2**31 - 1


def _escape_label(value: str) -> str:
    """Escape a label value for the Prometheus text exposition format.

    Issue #936 AC4: every label interpolated into ``metrics_text`` goes
    through here, so shard-sourced strings can never inject ``"``, ``\\``
    or a newline into the exposition.
    """
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def _host_tag() -> str:
    """Stable 8-hex tag for this host, embedded in new-format shard names.

    Issue #936 AC5: a shard name carries its owner's host so the retention
    prune never deletes a shard whose pid it cannot meaningfully probe (a
    live worker on another host would look dead to this host's pid check).
    """
    return hashlib.sha256(
        socket.gethostname().encode("utf-8", "replace")
    ).hexdigest()[:8]


_HOST_TAG = _host_tag()


def _process_domain() -> Optional[str]:
    """Identify the Linux boot and PID namespace in which PIDs are meaningful."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        namespace = os.readlink("/proc/self/ns/pid")
    except (OSError, UnicodeError):
        return None
    return hashlib.sha256(f"{boot}:{namespace}".encode()).hexdigest()[:16]


_PROCESS_DOMAIN = _process_domain()


def _is_windows() -> bool:
    """Platform predicate for the liveness probe (LC-1 seam).

    Module-level so tests can patch THIS instead of the process-global
    ``os.name``: patching ``os.name`` changes the ``os`` module seen by
    pathlib and pytest internals, and an assertion failure inside the
    patched window crashes failure REPORTING (INTERNALERROR PosixPath on
    Windows) — the exact failure the first draft of the spoofing test hit.
    """
    return os.name == "nt"


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness probe for a LOCAL pid. Conservative on error.

    Issue #936 AC5. NEVER ``os.kill`` on Windows: any signal other than the
    console-event constants is delivered via TerminateProcess. Error
    mapping (both platforms): permission denied / unknown error -> ALIVE
    (a retention leak is strictly safer than deleting a live worker's
    shard); a confirmed nonexistent pid -> dead.
    """
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if _is_windows():
        import ctypes
        from ctypes import wintypes

        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD,  # dwDesiredAccess
                wintypes.BOOL,  # bInheritHandle
                wintypes.DWORD,  # dwProcessId
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            # 0x1000 = PROCESS_QUERY_LIMITED_INFORMATION.
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                try:
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            err = ctypes.get_last_error()
            # 87 (ERROR_INVALID_PARAMETER): the pid does not exist.
            if err == 87:
                return False
            # 5 (ERROR_ACCESS_DENIED) and anything else: treat as alive —
            # the probe could not establish death.
            return True
        except Exception:  # noqa: BLE001 — probe must never raise
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OverflowError:
        # Unrepresentable pid (defensive; the prune's _MAX_PID gate keeps
        # such pids from reaching this probe): treat as alive — retention
        # over deletion, never an escaping exception (r2 review F-001).
        return True
    except OSError:
        # PermissionError and any other probe failure: alive (conservative).
        return True


def _coerce_counter(value, ceiling=_MAX_QUEUE_SAMPLE) -> "int | None":
    """Counter-field coercion for shard validation: int >= 0, bool rejected.

    Returns None when the value is not a valid counter (issue #936 AC3 —
    the read side validates shape before merging anything).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    # Magnitude ceiling (r2 review F-007, user-approved parity fix; also
    # closes the external review's F-03 int-to-str 500): an
    # arbitrary-precision counter (10**401, or a 4300-digit literal) passes
    # the int checks, but a scraper parses sample values as float64 and a
    # value beyond its range errors the WHOLE scrape — and a sum of such
    # counters can exceed Python's 4300-digit int-to-str limit, raising
    # ValueError inside the f-string render. Same ceiling class the queue
    # samples got in ca200349; a real counter above 1e9 per process is not
    # a real measurement.
    if value > ceiling:
        return None
    return value


def _safe_label_str(value) -> bool:
    """True when the string survives UTF-8 response encoding (external
    review F-02): json.loads accepts lone surrogates ("\\ud800") in keys,
    and the /metrics body is UTF-8-encoded only at response construction —
    a surrogate label key raises UnicodeEncodeError THERE and 500s the
    scrape. Reject such keys at validation instead (a shape skip with a
    WARNING, never an escaping exception).
    """
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_sample(value, ceiling=_MAX_QUEUE_SAMPLE) -> bool:
    """Check a finite nonnegative sample within its field's ceiling."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)) or value < 0:
        return False
    # Magnitude ceiling BEFORE any float conversion: int-vs-float comparison
    # is exact in Python, so a 10**308 sample (which converts to a finite
    # float fine and would pass isfinite) is rejected here — otherwise two
    # such samples in the merged list overflow sum(waits) into
    # OverflowError at the average, re-opening the /metrics 500 the
    # contract forbids (final-critic delta finding 1, executed).
    if value > ceiling:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # json.loads parses exact arbitrary-precision ints; a 400-digit
        # sample is not representable as a finite float and is exactly what
        # the finite-number contract rejects (swarm review L2R-2, executed).
        return False


def _valid_shard(obj) -> "tuple[bool, str]":
    """Validate a parsed shard blob against the shard schema.

    Issue #936 AC3/AC4. Every field is OPTIONAL (older shards stay
    readable); a present field must match its type exactly or the whole
    shard is skipped with a WARNING: bools are not counters, evaluator
    reason keys must be write-side allowlisted, queue samples must be
    finite non-negative numbers. Returns (ok, reason).
    """
    if not isinstance(obj, dict):
        return False, "shard is not a JSON object"
    requests = obj.get("http_requests", {})
    if not isinstance(requests, dict):
        return False, "http_requests is not an object"
    for status, count in requests.items():
        if (not isinstance(status, str) or len(status) != 3
                or not status.isascii() or not status.isdigit()
                or not 100 <= int(status) <= 599
                or _coerce_counter(count, _MAX_HTTP_AGGREGATE) is None):
            return False, "invalid HTTP request counter"
    duration = obj.get("http_duration", {})
    if not isinstance(duration, dict):
        return False, "http_duration is not an object"
    buckets = duration.get("buckets", [0] * len(HTTP_DURATION_BUCKETS))
    count = duration.get("count", 0)
    duration_sum = duration.get("sum", 0)
    if (not isinstance(buckets, list) or len(buckets) != len(HTTP_DURATION_BUCKETS)
            or any(_coerce_counter(value, _MAX_HTTP_AGGREGATE) is None for value in buckets)
            or _coerce_counter(count, _MAX_HTTP_AGGREGATE) is None
            or not _valid_sample(duration_sum, _MAX_HTTP_AGGREGATE)
            or any(a > b for a, b in zip(buckets, buckets[1:]))
            or any(value > count for value in buckets)):
        return False, "invalid HTTP duration histogram"
    for key in ("chat_turns", "embedding_cache_hits", "shard_flush_failures"):
        if key in obj and _coerce_counter(obj[key]) is None:
            return False, f"{key} is not a non-negative int"
    reasons = obj.get("evaluator_fail_opens", {})
    if not isinstance(reasons, dict):
        return False, "evaluator_fail_opens is not an object"
    for reason, count in reasons.items():
        if not isinstance(reason, str) or reason not in EVALUATOR_FAIL_OPEN_REASONS:
            return False, f"evaluator_fail_opens key not allowlisted: {reason!r}"
        if _coerce_counter(count) is None:
            return False, "evaluator_fail_opens value is not a non-negative int"
    for list_key in ("queue_waits", "queue_depths"):
        mapping = obj.get(list_key, {})
        if not isinstance(mapping, dict):
            return False, f"{list_key} is not an object"
        depths = list_key == "queue_depths"
        for cls, samples in mapping.items():
            if (
                not isinstance(cls, str)
                or not _safe_label_str(cls)
                or not isinstance(samples, list)
            ):
                return False, f"{list_key}[{cls!r}] is not a list"
            for sample in samples:
                # Depths are int-only (the writer emits int(depth); the
                # approved plan types them int) — a fractional depth is a
                # malformed sample (swarm review L1-8).
                if depths and (isinstance(sample, bool)
                               or not isinstance(sample, int)):
                    return False, f"{list_key}[{cls!r}] has an invalid sample"
                if not _valid_sample(sample):
                    return False, f"{list_key}[{cls!r}] has an invalid sample"
    summaries = obj.get("queue_summaries", {})
    if not isinstance(summaries, dict):
        return False, "queue_summaries is not an object"
    for cls, summary in summaries.items():
        if not _safe_label_str(cls) or not isinstance(summary, dict):
            return False, "invalid queue summary"
        if cls in obj.get("queue_waits", {}) or cls in obj.get("queue_depths", {}):
            return False, "duplicate queue summary"
        count = summary.get("count")
        total = summary.get("sum")
        depth = summary.get("depth")
        if (
            _coerce_counter(count, QUEUE_HISTORY_CAP) is None
            or count == 0
            or not _valid_sample(total, QUEUE_HISTORY_CAP * _MAX_QUEUE_SAMPLE)
            or total > count * _MAX_QUEUE_SAMPLE
            or not isinstance(depth, int)
            or not _valid_sample(depth)
        ):
            return False, f"invalid queue summary for {cls!r}"
    calls = obj.get("provider_calls", {})
    if not isinstance(calls, dict):
        return False, "provider_calls is not an object"
    for provider, outcomes in calls.items():
        if (
            not isinstance(provider, str)
            or not _safe_label_str(provider)
            or not isinstance(outcomes, dict)
        ):
            return False, f"provider_calls[{provider!r}] is not an object"
        for outcome, count in outcomes.items():
            # Read-side allowlist (r2 review F-008, user-approved parity
            # fix): the write side rejects any outcome outside
            # PROVIDER_OUTCOMES (record_provider_call), so a shard carrying
            # an unallowlisted outcome key is hostile — without this gate a
            # fabricated series merges into the unauthenticated exposition
            # (the evaluator-reason leg was already allowlisted here; this
            # closes the asymmetry the r2 lanes found).
            if outcome not in PROVIDER_OUTCOMES:
                return False, (
                    f"provider_calls[{provider!r}] outcome not allowlisted: "
                    f"{outcome!r}"
                )
            if _coerce_counter(count) is None:
                return False, f"provider_calls[{provider!r}] value is invalid"
    return True, ""

# Valid reasons for record_evaluator_fail_open (issue #712, AC7 wiring).
EVALUATOR_FAIL_OPEN_REASONS = (
    "exception",
    "empty_response",
    "unexpected_response",
    "no_think_retry_exception",
    "no_think_retry_empty",
    "no_think_retry_unexpected",
)

_turn_var: ContextVar[Optional[str]] = ContextVar("ragapp_turn_id", default=None)


def set_current_turn(turn_id: Optional[str]) -> None:
    """Bind the per-turn correlation id for the current task context."""
    _turn_var.set(turn_id)


def current_turn_id() -> Optional[str]:
    return _turn_var.get()


def _status_to_outcome(status: Optional[str]) -> str:
    if status is None or status == "ok":
        return "ok"
    if status in ("timeout", "request_error", "unavailable", "circuit_open",
                  "http_error", "invalid_json", "admission_rejected",
                  "url_blocked", "invalid_response", "inband_error"):
        # url_blocked/invalid_response added by the issue #717 review: an
        # SSRF-blocked or unparseable provider response is an outage-class
        # outcome, not a soft partial. inband_error (issue #719 review PRR-003)
        # is a mid-stream provider failure the LLM client charges the breaker
        # for; counting it as partial would under-report provider health while
        # the breaker simultaneously treats it as an outage.
        return "unavailable"
    if status == "empty":
        return "empty"
    return "partial"


class Telemetry:
    """In-process measured-metrics recorder with multiprocess aggregation."""

    def __init__(self, *, enabled: bool = True, registry_dir: Optional[Path] = None):
        self.enabled = enabled
        self.registry_dir = Path(registry_dir) if registry_dir else None
        self._chat_turns = 0
        self._stage_durations: Dict[str, Dict[str, float]] = {}
        self._queue_waits: Dict[str, list] = {}
        self._queue_depths: Dict[str, list] = {}
        self._first_useful: Dict[str, float] = {}
        self._provider_calls: Dict[str, Dict[str, int]] = {}
        self._stage_totals: Dict[str, float] = {}
        self._embedding_cache_hits = 0
        self._evaluator_fail_opens: Dict[str, int] = {}
        self._http_requests: Dict[str, int] = {}
        self._http_duration_buckets = [0] * len(HTTP_DURATION_BUCKETS)
        self._http_duration_count = 0
        self._http_duration_sum = 0.0
        # Issue #936 AC1: operator-visible flush-failure accounting plus the
        # rate-limit state for the WARNING (None = the next failure ALWAYS
        # warns; a fresh process whose monotonic clock is below the interval
        # must not have its first failure silenced).
        self._shard_flush_failures = 0
        self._last_flush_warning: Optional[float] = None
        # Per-key rate-limit timestamps for skipped-shard/warning suppression.
        self._warn_state: Dict[str, float] = {}
        # Include boot and PID namespace identity before probing a peer PID.
        domain = _PROCESS_DOMAIN or "unknown"
        self._shard_name = (
            f"telemetry-{_HOST_TAG}-{domain}-{os.getpid()}-"
            f"{secrets.token_hex(8)}.json"
        )
        self._otel_observers: list = []
        # Guards every counter/dict mutation and the shard serialization so a
        # recorder can never interleave with another thread's serializer
        # iteration (RuntimeError: dictionary changed size during iteration)
        # or lose += updates. Every recorder call site is on the event loop
        # today, so the lock is currently uncontended; it makes the invariant
        # hold for any future worker-thread caller. Reentrant: _flush_shard /
        # metrics_text / the OTel observer re-enter guarded paths.
        self._lock = threading.RLock()
        self._shard_writer = threading.Lock()
        self._flush_pending = False

    # ----------------------------------------------------------- recorders

    def record_chat_turn(self, turn_id: str) -> None:
        if not self.enabled or not turn_id:
            return
        with self._lock:
            self._chat_turns += 1
        self._flush_shard()
        # Observers are foreign code — never inside the critical section.
        self._notify_otel_observers()

    def record_stage(self, turn_id: str, stage: str, duration_seconds: float) -> None:
        if not self.enabled or not turn_id:
            return
        with self._lock:
            if turn_id not in self._stage_durations:
                if len(self._stage_durations) >= TURN_HISTORY_CAP:
                    self._stage_durations.pop(next(iter(self._stage_durations)))
            self._stage_durations.setdefault(turn_id, {})[stage] = float(
                duration_seconds
            )
            # PR #595 review F-002: keep a running per-stage accumulator so the
            # OTel observer can read totals in O(1) — the previous
            # re-scan-all-history implementation blocked the event loop with
            # O(every-turn-ever) work on every record.
            self._stage_totals[stage] = (
                self._stage_totals.get(stage, 0.0) + float(duration_seconds)
            )
        # Observers are foreign code — never inside the critical section.
        self._notify_otel_observers()

    def record_queue_wait(self, admission_class: str, wait_seconds: float,
                          depth: int = 0) -> None:
        if not self.enabled:
            return
        with self._lock:
            waits = self._queue_waits.setdefault(str(admission_class), [])
            waits.append(float(wait_seconds))
            depths = self._queue_depths.setdefault(str(admission_class), [])
            depths.append(int(depth))
            # Issue #936 AC6: cap BOTH histories at QUEUE_HISTORY_CAP so the
            # write-through flush blob and the lock-hold time stop growing
            # with process lifetime (the oldest samples fall off).
            if len(waits) > QUEUE_HISTORY_CAP:
                del waits[0]
            if len(depths) > QUEUE_HISTORY_CAP:
                del depths[0]

    def record_first_useful_content(self, turn_id: str, seconds: float) -> None:
        if not self.enabled or not turn_id:
            return
        with self._lock:
            if turn_id not in self._first_useful:
                if len(self._first_useful) >= TURN_HISTORY_CAP:
                    self._first_useful.pop(next(iter(self._first_useful)))
            self._first_useful[turn_id] = float(seconds)

    def record_http_request(self, status_code: int, duration_seconds: float) -> None:
        """Record a completed HTTP response with bounded status labels."""
        if not self.enabled:
            return
        status = str(status_code) if 100 <= status_code <= 599 else "500"
        duration = float(duration_seconds)
        if not math.isfinite(duration):
            return
        duration = max(0.0, duration)
        with self._lock:
            self._http_requests[status] = self._http_requests.get(status, 0) + 1
            self._http_duration_count += 1
            self._http_duration_sum += duration
            for index, boundary in enumerate(HTTP_DURATION_BUCKETS):
                if duration <= boundary:
                    self._http_duration_buckets[index] += 1
        self._flush_shard()

    def record_provider_call(self, provider: str, outcome: str) -> None:
        if outcome not in PROVIDER_OUTCOMES:
            raise ValueError(
                f"unknown provider outcome {outcome!r}; expected one of "
                f"{PROVIDER_OUTCOMES}"
            )
        if not self.enabled:
            return
        with self._lock:
            per_provider = self._provider_calls.setdefault(str(provider), {})
            per_provider[outcome] = per_provider.get(outcome, 0) + 1
        self._flush_shard()

    def record_embedding_cache(self, hit: bool) -> None:
        if not self.enabled:
            return
        with self._lock:
            if hit:
                self._embedding_cache_hits += 1
        self._flush_shard()

    def record_evaluator_fail_open(self, reason: str) -> None:
        """Count one RetrievalEvaluator fail-open by cause (issue #712).

        The counter is exposed at ``GET /metrics`` as
        ``ragapp_retrieval_evaluator_fail_open_total{reason=...}`` — the
        production read site for the evaluator-outage signal. This telemetry
        family is the sole production counter for that signal (issue #1397).
        Write-through like every counter so cross-process scrapers see it
        immediately.
        """
        if not self.enabled:
            return
        if reason not in EVALUATOR_FAIL_OPEN_REASONS:
            raise ValueError(
                f"unknown evaluator fail-open reason {reason!r}; expected one "
                f"of {EVALUATOR_FAIL_OPEN_REASONS}"
            )
        with self._lock:
            self._evaluator_fail_opens[reason] = (
                self._evaluator_fail_opens.get(reason, 0) + 1
            )
        self._flush_shard()

    # ------------------------------------------------------------- reading

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "chat_turns": self._chat_turns,
                "stage_durations": {
                    turn: dict(stages)
                    for turn, stages in self._stage_durations.items()
                },
                "queue_waits": {
                    cls: list(v) for cls, v in self._queue_waits.items()
                },
                "queue_depths": {
                    cls: list(v) for cls, v in self._queue_depths.items()
                },
                "first_useful_content": dict(self._first_useful),
                "provider_calls": {
                    provider: dict(outcomes)
                    for provider, outcomes in self._provider_calls.items()
                },
                "embedding_cache_hits": self._embedding_cache_hits,
                "evaluator_fail_opens": dict(self._evaluator_fail_opens),
            }

    def attach_otel_observer(self, observer) -> None:
        """Register the OTLP bridge observer (called on its export cadence)."""
        self._otel_observers.append(observer)

    def _notify_otel_observers(self) -> None:
        for observer in list(self._otel_observers):
            try:
                observer(None)
            except Exception:  # noqa: BLE001 — export must never break records
                logger.debug("otel observer failed", exc_info=True)

    def stage_totals(self) -> Dict[str, float]:
        """Running per-stage duration totals (O(1); PR #595 review F-002)."""
        with self._lock:
            return dict(self._stage_totals)

    def reset(self) -> None:
        with self._shard_writer, self._lock:
            self._flush_pending = False
            self._chat_turns = 0
            self._stage_durations = {}
            self._stage_totals = {}
            self._queue_waits = {}
            self._queue_depths = {}
            self._first_useful = {}
            self._provider_calls = {}
            self._embedding_cache_hits = 0
            self._evaluator_fail_opens = {}
            self._http_requests = {}
            self._http_duration_buckets = [0] * len(HTTP_DURATION_BUCKETS)
            self._http_duration_count = 0
            self._http_duration_sum = 0.0
            self._shard_flush_failures = 0
            self._last_flush_warning = None
            self._warn_state = {}
            if self.registry_dir is not None:
                shard = self.registry_dir / self._shard_name
                try:
                    shard.unlink(missing_ok=True)
                except OSError:  # pragma: no cover — best effort
                    pass
        with self._lock:
            pending = self._flush_pending
        if pending:
            self._flush_shard()

    # ------------------------------------------------------ multiprocess

    def _flush_shard(self) -> None:
        if self.registry_dir is None:
            return
        # Let the active writer carry concurrent updates into its next
        # snapshot. Recorders never wait on a lock held across registry I/O.
        with self._lock:
            self._flush_pending = True
            if not self._shard_writer.acquire(blocking=False):
                return
        released = False
        try:
            while True:
                wrote = self._write_shard_snapshot(self.registry_dir)
                with self._lock:
                    if not wrote or not self._flush_pending:
                        self._shard_writer.release()
                        released = True
                        return
        finally:
            if not released:
                with self._lock:
                    self._shard_writer.release()

    def _write_shard_snapshot(self, registry_dir: Path) -> bool:
        try:
            with self._lock:
                self._flush_pending = False
                counts = self._local_counts()
                # Keep each process's rolling-window weight and latest depth
                # without serializing every observation on each flush.
                counts.pop("queue_waits")
                counts.pop("queue_depths")
                counts["queue_summaries"] = {
                    key: {
                        "count": len(waits),
                        "sum": sum(waits),
                        "depth": self._queue_depths[key][-1],
                    }
                    for key, waits in self._queue_waits.items()
                    if waits
                }
                payload = _dumps(counts)
            registry_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = registry_dir / (self._shard_name + ".tmp")
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, registry_dir / self._shard_name)
        except Exception:  # noqa: BLE001 — telemetry must never raise
            with self._lock:
                self._shard_flush_failures += 1
                now = time.monotonic()
                warn = (
                    self._last_flush_warning is None
                    or now - self._last_flush_warning >= _FLUSH_WARN_INTERVAL
                )
                if warn:
                    self._last_flush_warning = now
            if warn:
                logger.warning(
                    "Telemetry shard flush failed (shard=%s); counters "
                    "are not persisting to the registry directory — "
                    "see ragapp_telemetry_shard_flush_failures_total",
                    self._shard_name,
                )
            logger.debug("telemetry shard flush failed", exc_info=True)
            return False
        return True

    def _forget_shard_warnings(self, shard_name: str) -> None:
        """Drop the warning-ledger keys of a pruned shard (r2 review RP-2).

        The ledger keys are prefixed with the shard name (read:/parse:/
        shape:); once its file is gone the suppression state is dead weight
        and would keep the name immortal in the map.
        """
        with self._lock:
            for prefix in ("read:", "parse:", "shape:"):
                self._warn_state.pop(prefix + shard_name, None)

    def _rate_limited_warning(self, key: str, message: str, *args) -> None:
        """Log one WARNING per key per _FLUSH_WARN_INTERVAL (issue #936 AC3).

        Skipped/unreadable shards warn once a minute per shard instead of on
        every scrape; the underlying condition stays observable without
        flooding the log. The _warn_state map is guarded by the reentrant
        lock (implementation-review F3: callers may already hold it; every
        counter/dict mutation on this class goes through the same guard).
        """
        with self._lock:
            now = time.monotonic()
            last = self._warn_state.get(key)
            if last is not None and now - last < _FLUSH_WARN_INTERVAL:
                return
            # Bounded ledger (r2 review RP-2/PO-2): _warn_state is keyed by
            # per-incarnation shard names and nothing evicted entries, so
            # it grew monotonically for the process lifetime. Evict the
            # oldest entries (insertion order) past the cap — an evicted
            # shard may warn again once, which is the harmless direction.
            while len(self._warn_state) >= _WARN_STATE_MAX:
                self._warn_state.pop(next(iter(self._warn_state)))
            self._warn_state[key] = now
        logger.warning(message, *args)

    def _aggregate_counts(self) -> dict:
        totals = {
            "chat_turns": 0,
            "queue_waits": {},
            "queue_depths": {},
            "queue_summaries": {},
            "provider_calls": {},
            "embedding_cache_hits": 0,
            "evaluator_fail_opens": {},
            "shard_flush_failures": 0,
            "http_requests": {},
            "http_duration": {
                "buckets": [0] * len(HTTP_DURATION_BUCKETS),
                "count": 0,
                "sum": 0.0,
            },
        }
        shards_by_name: dict = {}
        if self.registry_dir is not None and self.registry_dir.exists():
            now = time.time()
            # Read live files before listing retired files. A concurrent rename
            # is then visible in at least one listing. Deduplicate by the
            # original incarnation name if a file is seen in both places.
            for pattern in ("telemetry-*.json", "retired-telemetry-*.json"):
                for entry in sorted(self.registry_dir.glob(pattern)):
                    retired = entry.name.startswith("retired-")
                    name = entry.name[8:] if retired else entry.name
                    if name == self._shard_name:
                        continue
                    try:
                        stat = entry.stat()
                        modified = stat.st_mtime_ns
                        raw = entry.read_text(encoding="utf-8")
                    except (OSError, UnicodeError):
                        self._rate_limited_warning(
                            f"read:{name}",
                            "Telemetry shard unreadable (path=%s); "
                            "skipping it in /metrics aggregation", entry,
                        )
                        continue
                    try:
                        parsed = json.loads(raw)
                    except (ValueError, RecursionError):
                        self._rate_limited_warning(
                            f"parse:{name}",
                            "Telemetry shard is not valid JSON (path=%s); "
                            "skipping it in /metrics aggregation", entry,
                        )
                        continue
                    valid, reason = _valid_shard(parsed)
                    if not valid:
                        self._rate_limited_warning(
                            f"shape:{name}",
                            "Telemetry shard failed validation (path=%s, %s); "
                            "skipping it in /metrics aggregation", entry, reason,
                        )
                        continue
                    parts = name[:-5].split("-")
                    destination = entry.with_name("retired-" + name)
                    if (not retired and now - stat.st_mtime > _SHARD_STALE_SECONDS
                            and len(parts) == 5 and parts[0] == "telemetry"
                            and parts[1] == _HOST_TAG and _PROCESS_DOMAIN
                            and parts[2] == _PROCESS_DOMAIN
                            and parts[3].isascii() and parts[3].isdigit()
                            and len(parts[3]) <= 10 and int(parts[3]) <= _MAX_PID
                            and len(parts[4]) == 16
                            and all(char in "0123456789abcdef" for char in parts[4])
                            and not destination.exists()
                            and not _pid_alive(int(parts[3]))):
                        try:
                            os.replace(entry, destination)
                            retired = True
                            self._forget_shard_warnings(name)
                        except OSError:
                            # Another scraper may have retired it. The validated
                            # snapshot remains useful until the retired scan.
                            pass
                    previous = shards_by_name.get(name)
                    if previous is None or modified >= previous[0]:
                        shards_by_name[name] = (modified, parsed, retired)
            # Crash-leftover temp siblings (issue #936 AC2): an interrupted
            # atomic write strands a ".tmp" file; reclaim stale ones. An
            # in-flight temp write has a fresh mtime and is naturally spared.
            for entry in sorted(
                self.registry_dir.glob("telemetry-*.json.tmp")
            ):
                try:
                    if now - entry.stat().st_mtime > _SHARD_STALE_SECONDS:
                        entry.unlink(missing_ok=True)
                except OSError:  # pragma: no cover — racing unlink/stat
                    continue
        # Merge under the lock: the local shard references LIVE dicts, so an
        # unlocked .items() iteration races concurrent recorders (the same
        # RuntimeError class _flush_shard guards against).
        with self._lock:
            shards_by_name[self._shard_name] = (0, self._local_counts(), False)
            shards = [
                (shard, retired)
                for _, shard, retired in (
                    shards_by_name[name] for name in sorted(shards_by_name)
                )
            ]
            for shard, retired in shards:
                totals["chat_turns"] += int(shard.get("chat_turns", 0))
                totals["embedding_cache_hits"] += int(
                    shard.get("embedding_cache_hits", 0)
                )
                for reason, count in shard.get("evaluator_fail_opens", {}).items():
                    merged_eval = totals["evaluator_fail_opens"]
                    merged_eval[reason] = merged_eval.get(reason, 0) + int(count)
                for cls, waits in ({} if retired else shard.get("queue_waits", {})).items():
                    # Per-SHARD cap only (final-critic finding 1): the cap
                    # bounds what each process retains and serializes; the
                    # CROSS-SHARD aggregate sums every shard's retained
                    # window. Trimming the merged list instead would let
                    # whichever shard sorts last monopolize the queue-wait
                    # average (executed probes: two capped shards, true mean
                    # 5.0, the merged trim reported 0.0 or 10.0 —
                    # whichever shard sorts last wins).
                    merged_waits = totals["queue_waits"].setdefault(cls, [])
                    merged_waits.extend(waits[-QUEUE_HISTORY_CAP:])
                for cls, depths in ({} if retired else shard.get("queue_depths", {})).items():
                    merged_depths = totals["queue_depths"].setdefault(cls, [])
                    merged_depths.extend(depths[-QUEUE_HISTORY_CAP:])
                for cls, summary in ({} if retired else shard.get("queue_summaries", {})).items():
                    combined = totals["queue_summaries"].setdefault(
                        cls, {"count": 0, "sum": 0.0}
                    )
                    combined["count"] += summary["count"]
                    combined["sum"] += summary["sum"]
                    totals["queue_depths"].setdefault(cls, []).append(summary["depth"])
                for provider, outcomes in shard.get("provider_calls", {}).items():
                    merged = totals["provider_calls"].setdefault(provider, {})
                    for outcome, count in outcomes.items():
                        merged[outcome] = merged.get(outcome, 0) + int(count)
                for status, count in shard.get("http_requests", {}).items():
                    http_counts = totals["http_requests"]
                    http_counts[status] = http_counts.get(status, 0) + count
                duration = shard.get("http_duration", {})
                histogram = totals["http_duration"]
                histogram["count"] += duration.get("count", 0)
                histogram["sum"] += duration.get("sum", 0.0)
                for index, value in enumerate(duration.get("buckets", [])):
                    histogram["buckets"][index] += value
                totals["shard_flush_failures"] += int(
                    shard.get("shard_flush_failures", 0)
                )
        return totals

    def _local_counts(self) -> dict:
        return {
            "chat_turns": self._chat_turns,
            "queue_waits": self._queue_waits,
            "queue_depths": self._queue_depths,
            "provider_calls": self._provider_calls,
            "embedding_cache_hits": self._embedding_cache_hits,
            "evaluator_fail_opens": self._evaluator_fail_opens,
            "shard_flush_failures": self._shard_flush_failures,
            "http_requests": self._http_requests,
            "http_duration": {
                "buckets": self._http_duration_buckets,
                "count": self._http_duration_count,
                "sum": self._http_duration_sum,
            },
        }

    def metrics_text(self) -> str:
        if not self.enabled:
            return ""
        self._flush_shard()
        totals = self._aggregate_counts()
        # Issue #936 AC7: every HELP/TYPE line and every sample interpolates
        # the METRIC_* constants — no metric name appears as a string literal
        # here, so a constant rename can never desync the exposition from
        # its samples (label values go through _escape_label per AC4).
        lines = [
            f"# HELP {METRIC_CHAT_TURNS} Chat turns recorded.",
            f"# TYPE {METRIC_CHAT_TURNS} counter",
            f"{METRIC_CHAT_TURNS} {totals['chat_turns']}",
        ]
        for cls in sorted(totals["queue_depths"]):
            depths = totals["queue_depths"][cls]
            lines.append(
                f'{METRIC_QUEUE_DEPTH}{{admission_class="{_escape_label(cls)}"}} '
                f"{depths[-1] if depths else 0}"
            )
        queue_classes = totals["queue_waits"].keys() | totals["queue_summaries"].keys()
        for cls in sorted(queue_classes):
            waits = totals["queue_waits"].get(cls, [])
            summary = totals["queue_summaries"].get(cls, {"count": 0, "sum": 0.0})
            count = len(waits) + summary["count"]
            avg = (sum(waits) + summary["sum"]) / count if count else 0.0
            lines.append(
                f'{METRIC_QUEUE_WAIT}{{admission_class="{_escape_label(cls)}"}} '
                f"{avg:.6f}"
            )
        for provider in sorted(totals["provider_calls"]):
            for outcome in sorted(totals["provider_calls"][provider]):
                count = totals["provider_calls"][provider][outcome]
                lines.append(
                    f'{METRIC_PROVIDER_CALLS}{{provider="{_escape_label(provider)}",'
                    f'outcome="{_escape_label(outcome)}"}} {count}'
                )
        lines.append(
            f"# HELP {METRIC_EMBEDDING_CACHE_HITS} Embedding cache hits."
        )
        lines.append(f"# TYPE {METRIC_EMBEDDING_CACHE_HITS} counter")
        lines.append(
            f"{METRIC_EMBEDDING_CACHE_HITS} {totals['embedding_cache_hits']}"
        )

        lines.append(
            f"# HELP {METRIC_EVALUATOR_FAIL_OPEN} Retrieval "
            "evaluator fail-opens by cause (issue #712)."
        )
        lines.append(f"# TYPE {METRIC_EVALUATOR_FAIL_OPEN} counter")
        for reason in sorted(totals["evaluator_fail_opens"]):
            count = totals["evaluator_fail_opens"][reason]
            lines.append(
                f'{METRIC_EVALUATOR_FAIL_OPEN}{{reason="{_escape_label(reason)}"}} '
                f"{count}"
            )
        lines.append(
            f"# HELP {METRIC_SHARD_FLUSH_FAILURES} Failed telemetry shard "
            "flushes (counters not persisting to the registry directory)."
        )
        lines.append(f"# TYPE {METRIC_SHARD_FLUSH_FAILURES} counter")
        lines.append(
            f"{METRIC_SHARD_FLUSH_FAILURES} {totals['shard_flush_failures']}"
        )
        lines.append(f"# HELP {METRIC_HTTP_REQUESTS} HTTP responses by status.")
        lines.append(f"# TYPE {METRIC_HTTP_REQUESTS} counter")
        for status, count in sorted(totals["http_requests"].items()):
            lines.append(f'{METRIC_HTTP_REQUESTS}{{status="{status}"}} {count}')
        lines.append(f"# HELP {METRIC_HTTP_DURATION} HTTP response duration in seconds.")
        lines.append(f"# TYPE {METRIC_HTTP_DURATION} histogram")
        histogram = totals["http_duration"]
        for boundary, count in zip(HTTP_DURATION_BUCKETS, histogram["buckets"]):
            lines.append(f'{METRIC_HTTP_DURATION}_bucket{{le="{boundary}"}} {count}')
        lines.append(f'{METRIC_HTTP_DURATION}_bucket{{le="+Inf"}} {histogram["count"]}')
        lines.append(f'{METRIC_HTTP_DURATION}_sum {histogram["sum"]}')
        lines.append(f'{METRIC_HTTP_DURATION}_count {histogram["count"]}')
        return "\n".join(lines) + "\n"


_singleton: Optional[Telemetry] = None


def init_telemetry(registry_dir: Optional[Path] = None) -> Telemetry:
    """(Re)bind the process singleton to the current telemetry_enabled.

    When ``registry_dir`` is not given, the settings-configured
    ``telemetry_registry_dir`` applies (swarm review F-008): deployments
    running multiple workers point it at one shared directory so
    ``GET /metrics`` aggregates every shard; empty = single-process counters.
    """
    global _singleton
    from app.config import settings

    if registry_dir is None:
        configured = str(
            getattr(settings, "telemetry_registry_dir", "") or ""
        )
        registry_dir = Path(configured) if configured else None
    global _tracer, _tracer_resolved
    _tracer = None
    _tracer_resolved = False
    _singleton = Telemetry(
        enabled=bool(getattr(settings, "telemetry_enabled", True)),
        registry_dir=registry_dir,
    )
    # OTLP export (PRR-017): only when telemetry itself is enabled — a
    # disabled telemetry surface must never open export network connections,
    # including from test environments where the endpoint env var may be set.
    if _singleton.enabled:
        maybe_init_otel_export()
    return _singleton


def get_telemetry() -> Telemetry:
    global _singleton
    if _singleton is None:
        init_telemetry()
    return _singleton


def reset_telemetry() -> None:
    """Test/teardown hook — drop the singleton (see conftest reset fixture)."""
    global _singleton
    _singleton = None



# ------------------------------------------------------------------ tracing
# Issue #518 frontier-audit amendment: "Instrument FastAPI and httpx with
# OpenTelemetry ... emit gen_ai.* spans". Spans are emitted through the SAME
# optional extra as the OTLP metric bridge (backend/requirements-otel.txt):
# when the extra is absent (the default, air-gapped install) the tracer is a
# no-op shim and nothing here imports opentelemetry at all.


class _NoOpSpan:
    """Context-manager stand-in returned by the no-op tracer."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def set_attribute(self, key, value) -> None:
        return None


class _NoOpTracer:
    """Zero-cost tracer used when the optional OTel extra is not installed."""

    def start_as_current_span(self, name: str, **kwargs):
        return _NoOpSpan()

    def start_span(self, name: str, **kwargs):
        return _NoOpSpan()


_tracer = None
_tracer_resolved = False


def _resolve_tracer():
    """Resolve the span tracer, installing a real pipeline when possible.

    With the optional extra importable and telemetry enabled, this installs
    OUR OWN TracerProvider (PR #595 review F-001a: relying on the global
    default left every span non-recording — nothing was ever exported, and
    the ProxyTracer defeated the no-op gate so the middleware attached for
    zero benefit). With an OTLP endpoint configured the provider exports
    spans via BatchSpanProcessor; without one, spans are still REAL
    (recording, parented, measured) and simply dropped at the end — the
    documented export upgrade path is setting the endpoint. Without the
    extra (the default, air-gapped install) this returns the no-op shim and
    nothing opentelemetry-related is imported.
    """
    global _tracer, _tracer_resolved
    if _tracer_resolved:
        return _tracer
    # Resolve telemetry FIRST: init_telemetry() resets the tracer globals
    # (F-009 re-resolve), and it can run inside the get_telemetry() call
    # below — mutating the globals before it would be clobbered.
    telemetry_enabled = get_telemetry().enabled
    _tracer_resolved = True
    _tracer = _NoOpTracer()
    if telemetry_enabled:
        try:
            from opentelemetry import trace as _otel_trace
            from opentelemetry.sdk.trace import TracerProvider as _SdkProvider

            sdk_provider = _SdkProvider()
            endpoint = os.environ.get(_OTLP_EXPORT_ENV, "").strip()
            if endpoint:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )
                from opentelemetry.sdk.trace.export import BatchSpanProcessor

                sdk_provider.add_span_processor(
                    BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
                )
            _otel_trace.set_tracer_provider(sdk_provider)
            _tracer = sdk_provider.get_tracer("ragapp.telemetry")
        except ImportError:
            # Documented off-state: the optional extra is not installed.
            pass
        except Exception:  # noqa: BLE001 — tracing must never break records
            logger.debug("tracer resolution failed", exc_info=True)
    return _tracer


def get_tracer():
    """Public tracer surface (span emission; no-op without the extra)."""
    return _resolve_tracer()


def _active_span_context():
    """Return (trace_id_hex, span_id_hex) from the current span, or None.

    Used by correlation_headers() so the outbound W3C traceparent carries a
    REAL span context when tracing is active, instead of a synthesized id.
    """
    tracer = _resolve_tracer()
    if isinstance(tracer, _NoOpTracer):
        return None
    try:
        from opentelemetry import trace as _otel_trace

        ctx = _otel_trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid:
            return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
    except Exception:  # noqa: BLE001 — correlation must never raise
        logger.debug("span-context read failed", exc_info=True)
    return None


def start_span(name: str, **kwargs):
    """Start a span (no-op context manager without the optional extra)."""
    return _resolve_tracer().start_as_current_span(name, **kwargs)


def register_span_middleware(app) -> None:
    """Attach the per-request server-span middleware when tracing is live.

    No-op (registers nothing) when the tracer is the shim, so default
    installs keep the exact request path they had before.
    """
    if isinstance(_resolve_tracer(), _NoOpTracer):
        return
    from app.middleware.telemetry_span import TelemetrySpanMiddleware

    app.add_middleware(TelemetrySpanMiddleware)


def correlation_headers() -> Dict[str, str]:
    """W3C traceparent + X-Request-ID for the current turn.

    Empty dict when telemetry is disabled or no correlation identity is set.
    The identity is the current turn id, falling back to the inbound request
    id stamped by LoggingMiddleware (request_id_var) so RequestIdFilter's
    logging identity and the outbound header are the SAME value.

    Defense-in-depth (swarm review F-004): an id that is not safe as an HTTP
    header value (e.g. client-poisoned obs-text) is replaced by a
    deterministic ASCII surrogate so outbound provider calls can never raise
    UnicodeEncodeError inside circuit-breaker-wrapped code. The middleware
    already regenerates unsafe inbound ids; this guards any other path that
    sets a correlation id.
    """
    telemetry = get_telemetry()
    if not telemetry.enabled:
        return {}
    turn_id = current_turn_id()
    if not turn_id:
        from app.utils.request_context import request_id_var

        turn_id = request_id_var.get() or None
    if not turn_id:
        return {}
    from app.utils.request_context import is_safe_request_id

    if not is_safe_request_id(turn_id):
        turn_id = "gen-{}".format(
            hashlib.sha256(turn_id.encode("utf-8", "replace")).hexdigest()[:16]
        )
    # W3C traceparent from the ACTIVE span context when tracing is live
    # (issue #518 amendment); fall back to the deterministic synthesized ids
    # so the outbound header is stable for a given turn either way.
    span_ctx = _active_span_context()
    if span_ctx is not None:
        trace_id, span_id = span_ctx
    else:
        trace_id = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()[:32]
        span_id = secrets.token_hex(8)
    return {
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "X-Request-ID": turn_id,
    }


def register_metrics_route(app) -> None:
    """Attach GET /metrics (text/plain Prometheus exposition)."""
    from fastapi.responses import PlainTextResponse
    from starlette.concurrency import run_in_threadpool

    @app.get("/metrics", include_in_schema=False)
    async def metrics_endpoint() -> PlainTextResponse:
        telemetry = get_telemetry()
        exposition = (
            await run_in_threadpool(telemetry.metrics_text)
            if telemetry.registry_dir is not None
            else telemetry.metrics_text()
        )
        return PlainTextResponse(exposition, media_type="text/plain")


# Pinned alongside backend/requirements-otel.txt (the optional extra).
_OTLP_EXPORT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
_otel_export_started = False
_otel_attach = None


def maybe_init_otel_export() -> bool:
    """Bridge the telemetry counters to OTLP when the optional extra is on.

    Activation requires BOTH the pinned optional packages
    (backend/requirements-otel.txt) AND ``OTEL_EXPORTER_OTLP_ENDPOINT``.
    Returns True when an OTLP pipeline was started. Import failures are
    the documented off-state, not an error: air-gapped installs never
    install the extra and this function is a no-op.
    """
    import os

    global _otel_export_started, _otel_attach
    if _otel_export_started:
        if _otel_attach is not None:
            _otel_attach(get_telemetry())
        return True
    endpoint = os.environ.get(_OTLP_EXPORT_ENV, "").strip()
    if not endpoint:
        return False
    try:
        from opentelemetry import metrics as otel_metrics
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import (
            PeriodicExportingMetricReader,
        )
        from opentelemetry.sdk.resources import Resource
    except ImportError:
        logger.info(
            "OTEL_EXPORTER_OTLP_ENDPOINT is set but the optional OTel extra "
            "is not installed (backend/requirements-otel.txt); OTLP export "
            "stays off."
        )
        return False

    telemetry = get_telemetry()
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=endpoint)
    )
    # Each worker is the sole writer of its cumulative OTLP series. An
    # opaque identifier distinguishes workers without exposing their PID.
    resource = Resource.create({"service.instance.id": str(uuid4())})
    provider = MeterProvider(metric_readers=[reader], resource=resource)
    meter = provider.get_meter("ragapp.telemetry")
    counter = meter.create_counter("ragapp_chat_turns_total")
    # E3 closure (#518 amendment, "emit gen_ai.* spans and metrics"): a
    # gen_ai-named operation-duration counter driven by the stage
    # recorder, so the OTLP bridge exports GenAI-convention metrics
    # alongside the ragapp_* bridge. Naming follows the Development-status
    # semantic-conventions-genai set — do not describe as stable. The
    # operation names here are this app's stage names (planning /
    # searching / reading / generation), not GenAI client operations.
    genai_counter = meter.create_counter("gen_ai.client.operation.duration")
    observer_lock = threading.Lock()
    observed = {"instance": None, "last": 0, "stages": {}}

    def _attach(instance):
        def _observe(_options):
            # Serialize snapshots and baselines so concurrent callbacks do
            # not export the same local increment more than once.
            with observer_lock:
                if instance is not _singleton:
                    return
                if observed["instance"] is not instance:
                    observed.update(instance=instance, last=0, stages={})
                with instance._lock:
                    turns = instance._chat_turns
                    stage_totals = dict(instance._stage_totals)
                delta = turns - observed["last"]
                observed["last"] = turns
                if delta > 0:
                    counter.add(delta)
                for stage, total in stage_totals.items():
                    stage_delta = total - observed["stages"].get(stage, 0.0)
                    if stage_delta > 0:
                        genai_counter.add(
                            stage_delta,
                            attributes={"gen_ai.operation.name": stage},
                        )
                observed["stages"] = stage_totals
        instance.attach_otel_observer(_observe)

    otel_metrics.set_meter_provider(provider)
    _otel_attach = _attach
    _attach(telemetry)
    _otel_export_started = True
    logger.info("OTLP metric export started (endpoint configured)")
    return True
