"""Conservative feedback observation and power-transition history for V1."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from .model import AmplifierState, ControlError, EstimatedAmplifierState, StateConfidence
from .transport import AmplifierTransport

Clock = Callable[[], float]


@dataclass(frozen=True, slots=True)
class ObserverSnapshot:
    """Diagnostic-only state; reading it never issues a transport operation."""

    estimate: EstimatedAmplifierState
    last_observation_at: float | None
    stable_since: float | None
    last_power_transition_at: float | None
    power_transition_safe: bool


class StateObserver:
    """Observe feedback without promoting an unverified state to trusted state."""

    def __init__(
        self,
        transport: AmplifierTransport,
        *,
        transition_interlock_seconds: float,
        clock: Clock = time.monotonic,
        lock: asyncio.Lock | None = None,
    ) -> None:
        if transition_interlock_seconds < 0:
            raise ValueError("transition interlock must not be negative")
        self._transport = transport
        self._interlock = transition_interlock_seconds
        self._clock = clock
        self.lock = lock or asyncio.Lock()
        self._state: AmplifierState | None = None
        self._confidence = StateConfidence.UNKNOWN
        self._last_observation_at: float | None = None
        self._stable_since: float | None = None
        self._last_power_transition_at: float | None = None

    async def poll(self) -> AmplifierState:
        """Take one serialized observation and update conservative confidence."""
        async with self.lock:
            return await self.poll_locked()

    async def poll_locked(self) -> AmplifierState:
        """Observe while the caller holds ``lock`` shared with control commands."""
        try:
            observed = await self._transport.query_state()
        except Exception as error:
            self._invalidate_locked()
            raise ControlError("amplifier observation unavailable") from error
        now = self._clock()
        if self._last_observation_at is not None and now < self._last_observation_at:
            # Never let a bad clock move manufacture elapsed safe time.
            self._invalidate_locked()
            raise ControlError("observation clock moved backwards")
        self._record_observation_locked(observed, now)
        return observed

    async def record_power_transition(self) -> None:
        """Record a successfully issued power command until feedback re-verifies it."""
        async with self.lock:
            await self.record_power_transition_locked()

    async def record_power_transition_locked(self) -> None:
        """Record a power command while a controller already holds ``lock``."""
        now = self._clock()
        if self._last_observation_at is not None and now < self._last_observation_at:
            self._invalidate_locked()
            raise ControlError("observation clock moved backwards")
        self._last_power_transition_at = now
        self._stable_since = now
        self._confidence = StateConfidence.OBSERVED

    def snapshot(self) -> ObserverSnapshot:
        """Return the current ledger without querying or otherwise mutating it."""
        state = self._state or AmplifierState(None, None, None, None)
        return ObserverSnapshot(
            estimate=EstimatedAmplifierState(state, self._confidence),
            last_observation_at=self._last_observation_at,
            stable_since=self._stable_since,
            last_power_transition_at=self._last_power_transition_at,
            power_transition_safe=self._power_transition_safe(),
        )

    def _record_observation_locked(self, observed: AmplifierState, now: float) -> None:
        previous = self._state
        self._state = observed
        self._last_observation_at = now
        if previous is None or observed != previous:
            self._stable_since = now
            if previous is not None and observed.power != previous.power:
                self._last_power_transition_at = now
            self._confidence = StateConfidence.OBSERVED
            return
        if self._stable_since is not None and self._elapsed(self._stable_since, now) >= self._interlock:
            self._confidence = StateConfidence.TRUSTED

    def _invalidate_locked(self) -> None:
        self._state = None
        self._confidence = StateConfidence.UNKNOWN
        self._last_observation_at = None
        self._stable_since = None
        self._last_power_transition_at = None

    def _power_transition_safe(self) -> bool:
        if self._confidence is not StateConfidence.TRUSTED or self._stable_since is None:
            return False
        return self._elapsed(self._stable_since, self._clock()) >= self._interlock

    @staticmethod
    def _elapsed(start: float, end: float) -> float:
        return max(0.0, end - start)
