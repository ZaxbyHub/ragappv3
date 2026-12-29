"""Trusted driver boundary. Project files are data, never host commands."""

from dataclasses import dataclass
from threading import Event
from typing import Callable, Protocol


@dataclass(frozen=True)
class InputFile:
    path: str
    content: bytes


@dataclass(frozen=True)
class DriverResult:
    exit_code: int | None
    checks: tuple[tuple[str, str], ...]


class Driver(Protocol):
    def run(self, run_id: str, files: tuple[InputFile, ...], profile: dict, cancelled: Event) -> DriverResult:
        """Run a fixed action in a disposable guest with independent limits."""
        ...

    def cleanup(self, run_id: str) -> bool:
        """Stop and independently verify all resources, including after a crash."""
        ...


class PreviewDriver(Driver, Protocol):
    """Optional preview support; none of these observations are test results.

    A driver must bound its own lease and input queue, and frame/input must
    return promptly or raise. It calls ready only after a frame is available,
    without holding a lock needed by frame, input, or cleanup. The driver
    returns True only when its independently enforced lease expires normally;
    guest-authored status must not determine that result.
    """

    def is_preview(self, profile: dict) -> bool: ...

    def run_preview(self, run_id: str, files: tuple[InputFile, ...], profile: dict,
                    cancelled: Event, ready: Callable[[], None]) -> bool: ...

    def frame(self, run_id: str) -> bytes: ...

    def input(self, run_id: str, event: dict) -> None: ...
