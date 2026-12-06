"""Circuit breaker utility module for external service resilience.

Provides circuit breaker pattern implementation to prevent
cascading failures when external services become unavailable.
"""

import functools
import hashlib
import logging
import time
from dataclasses import dataclass
from enum import Enum
from threading import Lock
from typing import Any, Callable, Optional, TypeVar
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


def is_outage_status(status_code: int) -> bool:
    """Classify an HTTP status as a provider outage (breaker-worthy).

    5xx server errors and 429 rate-limiting mean the provider is unavailable
    or overloaded — retryable outages that should count toward opening the
    circuit breaker. Other 4xx statuses are input/configuration errors that
    would fail identically on every retry and must NOT trip the breaker
    (OPS-002, issue #494). Shared by every breaker-wrapped HTTP call site
    (embeddings, chat completion, reranking) so the classification cannot
    drift between them (review RP-002, PR #576).
    """
    if not isinstance(status_code, int):
        # Non-int statuses (mock transports, exotic adapters) are not
        # classifiable — treat as non-outage rather than raising inside the
        # breaker path.
        return False
    return status_code >= 500 or status_code == 429


class CircuitBreakerState(Enum):
    """Circuit breaker states."""
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerError(Exception):
    """Custom exception raised when a circuit breaker is open.

    Raised when a circuit breaker is open and the operation cannot be performed.
    """

    def __init__(self, message: str, original_error: Optional[Exception] = None):
        super().__init__(message)
        self.original_error = original_error
        self.message = message

    def __str__(self) -> str:
        if self.original_error:
            return f"{self.message}: {self.original_error}"
        return self.message


class CircuitBreakerTrialInFlight(CircuitBreakerError):
    """Raised when another call owns the half-open trial."""


class BreakerNeutralError(Exception):
    """Raised by a breaker-wrapped callable to skip BOTH recordings.

    Some wrapped operations fail in ways that are neither an outage (which
    must charge the breaker) nor a success (which must reset the failure
    streak) — an HTTP 4xx input/config error, for example: it would fail
    identically on every retry, and recording it as a success would erase
    genuine outage evidence accumulated for the same host (issue #717
    review). ``call`` re-raises the wrapped exception transparently without
    touching the counters.
    """

    def __init__(self, original: BaseException, result: Any = None):
        super().__init__(str(original))
        self.original = original
        self.result = result


@dataclass(frozen=True, eq=False)
class _Admission:
    generation: int


class AsyncCircuitBreaker:
    """Async-aware circuit breaker implementation.

    The circuit breaker has three states:
    - CLOSED: Normal operation, requests pass through
    - OPEN: Circuit is tripped, requests fail immediately
    - HALF_OPEN: Testing if service has recovered after timeout
    """

    def __init__(
        self,
        fail_max: int = 5,
        reset_timeout: float = 60,
        success_threshold: int = 1,
        name: Optional[str] = None,
    ):
        """Initialize the circuit breaker.

        Args:
            fail_max: Number of consecutive failures before opening the circuit
            reset_timeout: Seconds to wait before transitioning to half-open
            success_threshold: Number of successes in half-open to close the circuit
            name: Name of the circuit breaker for logging

        Raises:
            ValueError: If fail_max < 1, reset_timeout <= 0, or success_threshold < 1
        """
        if fail_max < 1:
            raise ValueError(f"fail_max must be >= 1, got {fail_max}")
        if reset_timeout <= 0:
            raise ValueError(f"reset_timeout must be > 0, got {reset_timeout}")
        if success_threshold < 1:
            raise ValueError(f"success_threshold must be >= 1, got {success_threshold}")

        self.fail_max = fail_max
        self.reset_timeout = reset_timeout
        self.success_threshold = success_threshold
        self.name = name or "unnamed"

        self._state = CircuitBreakerState.CLOSED
        self._fail_counter = 0
        self._success_counter = 0
        self._last_failure_time: Optional[float] = None
        self._generation = 0
        self._trial: Optional[_Admission] = None
        self._reset_pending = False
        # Settings may reset from a worker thread. Hold this only for state
        # transitions, never across an await or a provider call.
        self._lock = Lock()

    @property
    def current_state(self) -> CircuitBreakerState:
        """Get the current state of the circuit breaker."""
        with self._lock:
            return self._state

    @property
    def fail_counter(self) -> int:
        """Get the current failure count."""
        with self._lock:
            return self._fail_counter

    def _transition_to_open(self) -> None:
        """Transition the circuit to OPEN state."""
        self._state = CircuitBreakerState.OPEN
        self._generation += 1
        # Monotonic clock: a backward wall-clock step (NTP correction, VM
        # resume) must not pin an OPEN breaker past its reset timeout
        # (issue #717).
        self._last_failure_time = time.monotonic()

    def _transition_to_half_open(self) -> None:
        """Transition the circuit to HALF_OPEN state."""
        self._state = CircuitBreakerState.HALF_OPEN
        self._success_counter = 0

    def _transition_to_closed(self) -> None:
        """Transition the circuit to CLOSED state."""
        self._state = CircuitBreakerState.CLOSED
        self._fail_counter = 0
        self._success_counter = 0
        self._last_failure_time = None

    def reset(self) -> None:
        """Clear breaker state for reconfiguration after any owned trial ends."""
        with self._lock:
            self._generation += 1
            if self._trial is not None:
                self._reset_pending = True
                return
            self._reset_state()
        logger.info("Circuit breaker '%s' reset to CLOSED", self.name)

    def _reset_state(self) -> None:
        self._state = CircuitBreakerState.CLOSED
        self._fail_counter = 0
        self._success_counter = 0
        self._last_failure_time = None
        self._reset_pending = False

    def _check_timeout(self) -> None:
        """Check if the reset timeout has expired and transition to half-open."""
        if self._state == CircuitBreakerState.OPEN:
            if self._last_failure_time is not None:
                elapsed = time.monotonic() - self._last_failure_time
                if elapsed >= self.reset_timeout:
                    self._transition_to_half_open()

    def record_success(self) -> None:
        """Record a success when no admitted trial owns the breaker."""
        with self._lock:
            previous = self._state
            if self._trial is None:
                self._record_success()
            current = self._state
        self._log_outcome(previous, current)

    def _record_success(self) -> None:
        if self._state == CircuitBreakerState.HALF_OPEN:
            self._success_counter += 1
            if self._success_counter >= self.success_threshold:
                self._transition_to_closed()
        elif self._state == CircuitBreakerState.CLOSED:
            # Reset failure counter on success in closed state
            if self._fail_counter > 0:
                self._fail_counter = 0

    def record_failure(self, admission: Optional[_Admission] = None) -> None:
        """Record a failed call if its admission is still current."""
        with self._lock:
            previous = self._state
            if self._can_record(admission):
                self._record_failure()
            current = self._state
        self._log_outcome(previous, current)

    def _record_failure(self) -> None:
        if self._state == CircuitBreakerState.HALF_OPEN:
            # Any failure in half-open goes back to open
            self._transition_to_open()
        elif self._state == CircuitBreakerState.CLOSED:
            self._fail_counter += 1
            if self._fail_counter >= self.fail_max:
                self._transition_to_open()

    def __call__(self, func: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap a function with circuit breaker protection.

        This allows using the circuit breaker as a decorator or wrapper:
            result = await circuit_breaker(func)(*args, **kwargs)

        Args:
            func: The function to wrap

        Returns:
            A wrapped function that will use circuit breaker protection
        """
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            return await self.call(func, *args, **kwargs)
        return wrapper

    def acquire(self) -> _Admission:
        """Admit one caller or raise. Pair each admission with finish()."""
        with self._lock:
            if self._trial is not None:
                raise CircuitBreakerTrialInFlight(
                    f"Circuit breaker '{self.name}' is half-open with a trial in flight"
                )
            self._check_timeout()
            if self._state == CircuitBreakerState.OPEN:
                raise CircuitBreakerError(f"Circuit breaker '{self.name}' is open")
            admission = _Admission(self._generation)
            if self._state == CircuitBreakerState.HALF_OPEN:
                self._trial = admission
            return admission

    def _can_record(self, admission: Optional[_Admission]) -> bool:
        # A request from before reset or opening cannot settle a newer
        # generation. Only the owner may change a held trial's state.
        return (
            (self._trial is None or admission is self._trial)
            and (admission is None or admission.generation == self._generation)
        )

    def finish(self, admission: _Admission, *, succeeded: Optional[bool] = None) -> None:
        """Apply an outcome and release any trial owned by this admission."""
        reset_applied = False
        with self._lock:
            previous = self._state
            if self._can_record(admission):
                if succeeded is True:
                    self._record_success()
                elif succeeded is False:
                    self._record_failure()
            if self._trial is admission:
                self._trial = None
                if self._reset_pending:
                    self._reset_state()
                    reset_applied = True
            current = self._state
        if reset_applied:
            logger.info("Circuit breaker '%s' reset to CLOSED", self.name)
        else:
            self._log_outcome(previous, current)

    def _log_outcome(self, previous: CircuitBreakerState, current: CircuitBreakerState) -> None:
        if previous is current:
            return
        if current is CircuitBreakerState.OPEN:
            logger.warning(
                "Circuit breaker '%s' opened after %d consecutive failures",
                self.name,
                self.fail_max,
            )
        elif current is CircuitBreakerState.CLOSED:
            logger.info("Circuit breaker '%s' closed - service recovered", self.name)

    async def call(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Call a function with circuit breaker protection.

        Args:
            func: The async function to call
            *args: Positional arguments for the function
            **kwargs: Keyword arguments for the function

        Returns:
            The result of the function call

        Raises:
            CircuitBreakerError: If the circuit is open
            Exception: Any exception raised by the function
        """
        succeeded = None
        admission = self.acquire()
        try:
            result = await func(*args, **kwargs)
        except BreakerNeutralError as neutral:
            # Input/configuration failures neither charge the breaker nor
            # erase accumulated outage evidence (issue #717).
            raise neutral.original from neutral
        except Exception:
            succeeded = False
            raise
        else:
            succeeded = True
            return result
        finally:
            self.finish(admission, succeeded=succeeded)


def circuit_breaker(cb: AsyncCircuitBreaker) -> Callable[[F], F]:
    """Decorator to wrap async functions with circuit breaker protection.

    Args:
        cb: The circuit breaker instance to use for protection.

    Returns:
        A decorator that wraps the function with circuit breaker logic.

    Example:
        @circuit_breaker(embeddings_cb)
        async def get_embeddings(text: str) -> list[float]:
            # Function implementation
            pass
    """
    def decorator(func: F) -> F:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            return await cb.call(func, *args, **kwargs)
        return wrapper  # type: ignore[return-value]
    return decorator


# Pre-configured circuit breakers for different external services

embeddings_cb = AsyncCircuitBreaker(
    fail_max=5,
    reset_timeout=30,
    name="embeddings",
)

llm_cb = AsyncCircuitBreaker(
    fail_max=5,
    reset_timeout=60,
    name="llm",
)


def create_llm_circuit_breaker(name: str = "llm") -> AsyncCircuitBreaker:
    """Return a fresh per-instance LLM circuit breaker.

    Each LLMClient instance owns its own breaker so failures on one
    backend (e.g. Instant) cannot trip the breaker for another
    (e.g. Thinking).
    """
    return AsyncCircuitBreaker(fail_max=5, reset_timeout=60, name=name)


reranking_cb = AsyncCircuitBreaker(
    fail_max=3,
    reset_timeout=30,
    name="reranking",
)


def _derive_probe_host_key(base_url: str) -> str:
    """Derive the per-host breaker key for a model-probe base URL.

    Probes to the same server (scheme + host[:port], any API-route suffix)
    share one breaker; different servers never do. Note the sharing is
    host-granular by design: a setup-wizard probe typed against the SAME
    host as a configured endpoint uses that endpoint's breaker (one
    failure budget per server). The key is case-normalized so
    ``http://Host:8080`` and ``http://host:8080`` share one breaker
    (issue #717 review); URLs without a scheme+host fall back to the raw
    string as their own key.
    """
    parts = urlsplit(base_url.strip())
    if parts.scheme and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    return base_url


class ModelCheckerBreakerRegistry:
    """Per-host circuit breakers for model probes (issue #717).

    Replaces the single process-global breaker: consecutive failures on host
    A open A's breaker only, so a dead endpoint can no longer flip healthy
    endpoints to "unavailable" (FU-004's same-host fail-fast is preserved —
    the registry exposes the attributes the existing pins read).
    """

    def __init__(
        self,
        fail_max: int = 3,
        reset_timeout: float = 30,
        name: str = "model_checker",
    ) -> None:
        self.fail_max = fail_max
        self.reset_timeout = reset_timeout
        self.name = name
        self._breakers: "dict[str, AsyncCircuitBreaker]" = {}

    def breaker_for(self, base_url: str) -> AsyncCircuitBreaker:
        """Return the breaker for the probed host, creating it on first use.

        The breaker name carries a short hash of the host key, not the
        host itself: breaker names surface in CircuitBreakerError text that
        reaches non-admin deep-health responses, so the configured
        provider endpoint must not be disclosed through them (issue #717
        review).
        """
        key = _derive_probe_host_key(base_url)
        breaker = self._breakers.get(key)
        if breaker is None:
            short = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
            breaker = AsyncCircuitBreaker(
                fail_max=self.fail_max,
                reset_timeout=self.reset_timeout,
                name=f"{self.name}:{short}",
            )
            self._breakers[key] = breaker
        return breaker

    def reset(self) -> None:
        """Reset every per-host breaker and clear the registry."""
        for breaker in self._breakers.values():
            breaker.reset()
        self._breakers.clear()
        logger.info("model-checker breaker registry reset")


model_checker_cb = ModelCheckerBreakerRegistry(
    fail_max=3,
    reset_timeout=30,
    name="model_checker",
)
