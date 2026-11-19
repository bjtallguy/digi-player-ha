"""State, outcomes and safety-policy types shared by the control daemon."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True, slots=True)
class AmplifierState:
    """A state observation from a feedback-capable amplifier transport."""

    power: bool | None
    source: str | None
    volume: int | None
    muted: bool | None


class StateConfidence(str, Enum):
    """How safely the daemon may act on an amplifier observation."""

    UNKNOWN = "unknown"
    OBSERVED = "observed"
    TRUSTED = "trusted"


@dataclass(frozen=True, slots=True)
class EstimatedAmplifierState:
    """A conservative state estimate, distinct from a raw observation."""

    amplifier: AmplifierState
    confidence: StateConfidence


@dataclass(frozen=True, slots=True)
class CommandedAmplifierTarget:
    """The daemon's requested target, never assumed to be physical truth."""

    volume: int | None = None
    source: str | None = None
    power: bool | None = None


class OperationName(str, Enum):
    """The closed set of hook-facing daemon operations."""

    PREPARE = "prepare"
    SET_VOLUME = "set_volume"
    PLAYBACK_STOPPED = "playback_stopped"
    STATUS = "status"


class OperationOutcome(str, Enum):
    """Stable outcomes for IPC and concurrent-operation callers."""

    COMPLETED = "completed"
    SUPERSEDED = "superseded"
    RETRYABLE_FAILURE = "retryable_failure"
    UNSAFE_FAILURE = "unsafe_failure"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class PlaybackReadiness:
    """Daemon-owned playback readiness alongside a fresh physical observation.

    ``powered`` is deliberately not inferred from the amplifier's physical
    power bit.  It is a session latch set only after the complete preparation
    transaction has succeeded.
    """

    powered: bool
    amplifier: AmplifierState
    idle_standby_pending: bool
    # Daemon-owned logical mute, deliberately distinct from ``amplifier.muted``.
    # The SR250 has no discrete mute command (profile capability
    # ``functional_volume_zero``), so mute is a latch over a ramp to zero and
    # cannot be recovered from the physical observation alone: a volume of zero
    # that the user dialled in by hand is not a mute.  Home Assistant's
    # ``media_player.is_volume_muted`` needs this field, not the physical one.
    muted: bool = False


@dataclass(frozen=True, slots=True)
class PreparationPolicy:
    """Per-profile values required to make playback safe to begin."""

    source: str
    safe_start_volume: int
    maximum_volume: int
    transition_interlock_seconds: float = 10.0
    relay_ready_seconds: float = 8.0
    idle_standby_seconds: float = 15 * 60
    retry_max_attempts: int = 1
    retry_initial_backoff_seconds: float = 0.0
    retry_maximum_backoff_seconds: float = 0.0

    def __post_init__(self) -> None:
        if not 0 <= self.safe_start_volume <= self.maximum_volume <= 100:
            raise ValueError("safe_start_volume must be within maximum_volume (0..100)")
        if (
            self.transition_interlock_seconds < 0
            or self.relay_ready_seconds < 0
            or self.idle_standby_seconds < 0
            or self.retry_initial_backoff_seconds < 0
            or self.retry_maximum_backoff_seconds < 0
        ):
            raise ValueError("delays must not be negative")
        if self.retry_max_attempts < 1:
            raise ValueError("retry_max_attempts must be positive")
        if self.retry_maximum_backoff_seconds < self.retry_initial_backoff_seconds:
            raise ValueError("retry maximum backoff must not be below initial backoff")


class ControlError(RuntimeError):
    """A failed or unsafe control operation; callers must leave playback blocked."""


class AuthenticationError(ControlError):
    """A caller did not present the configured local API token."""


class RetryableControlError(ControlError):
    """A fresh observation may establish a safe path on a later bounded attempt."""


class UnsafeControlError(ControlError):
    """A condition that must fail closed without retrying a control operation."""
