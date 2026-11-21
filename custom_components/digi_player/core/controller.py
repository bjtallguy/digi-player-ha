"""Serialized, fail-closed playback preparation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from .model import (
    AmplifierState,
    ControlError,
    PlaybackReadiness,
    PreparationPolicy,
    RetryableControlError,
    UnsafeControlError,
    OperationOutcome,
)
from .transport import AmplifierTransport
from .idle_state import IdleDeadlineStateError, IdleDeadlineStore

Sleep = Callable[[float], Awaitable[None]]
IdleExpiryAction = Callable[[], Awaitable[None]]
StateReader = Callable[[], Awaitable[AmplifierState]]
PowerTransitionRecorder = Callable[[], Awaitable[None]]
VolumeSetter = Callable[[int], Awaitable[OperationOutcome]]
VolumeRestorer = Callable[[], Awaitable[OperationOutcome]]


class PreparationController:
    """Own the full power-on/readiness transaction for one amplifier."""

    def __init__(
        self,
        transport: AmplifierTransport,
        policy: PreparationPolicy,
        *,
        sleep: Sleep = asyncio.sleep,
        on_idle_expired: IdleExpiryAction | None = None,
        lock: asyncio.Lock | None = None,
        state_reader: StateReader | None = None,
        record_power_transition: PowerTransitionRecorder | None = None,
        set_volume: VolumeSetter | None = None,
        set_preparation_volume: VolumeSetter | None = None,
        restore_volume: VolumeRestorer | None = None,
        idle_deadline_store: IdleDeadlineStore | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._policy = policy
        self._sleep = sleep
        self._lock = lock or asyncio.Lock()
        self._state_reader = state_reader or transport.query_state
        self._record_power_transition = record_power_transition
        self._set_volume = set_volume
        self._set_preparation_volume = set_preparation_volume
        self._restore_volume = restore_volume
        self._on_idle_expired = on_idle_expired
        self._idle_deadline_store = idle_deadline_store
        self._clock = clock
        self._idle_task: asyncio.Task[None] | None = None
        # Never reconstruct readiness from raw state after a process restart.
        # A fresh successful prepare is required before audio may start.
        self._powered = False
        # Daemon-owned logical mute.  Starts false after a restart for the same
        # reason ``_powered`` does: a physical volume of zero is not evidence
        # that this daemon muted the amplifier.
        self._muted = False
        # True once a prepare attempt has begun commanding the amplifier, so a
        # later attempt in the same call cannot mistake the half-configured
        # result for an amplifier that was already warm.
        self._cold_start_in_progress = False
        self.last_prepare_attempts = 0
        #: The volume the last prepare faded down from because it was above the
        #: ceiling, or None when no reduction was needed.
        self.last_prepare_reduced_from: int | None = None

    async def set_volume(self, volume: int) -> OperationOutcome:
        """Apply a requested volume.  Always.

        Two rules here were learned the hard way on the bench (2026-09-20),
        and both matter:

        *A volume of zero is not a mute.*  Sendspin implements its own mute by
        calling the volume hook with zero, and restores by calling it again
        with the previous level.  Latching ``_muted`` on a zero volume made
        the daemon treat every Sendspin mute as its own, and Sendspin never
        calls the mute operation, so nothing could clear it.

        *A requested volume is never withheld.*  Swallowing a non-zero volume
        because the daemon believed itself muted left the amplifier silent and
        the volume control dead.  The safety rule this project actually holds
        is that volume must never rise from an **unknown** state -- not that a
        volume the user explicitly asked for should be withheld.  Music
        Assistant keeps its own muted players muted at the UI level; the
        daemon does not need to second-guess an explicit request.
        """
        if self._set_volume is None:
            return OperationOutcome.UNAVAILABLE
        outcome = await self._set_volume(volume)
        if outcome is OperationOutcome.COMPLETED and volume > 0:
            # An applied non-zero volume means the amplifier is audible again,
            # whatever the latch believed.  Zero deliberately does NOT set the
            # latch: only an explicit mute does.
            self._muted = False
        return outcome

    async def set_muted(self, muted: bool) -> OperationOutcome:
        """Mute or unmute via the existing ramp; never via a blind volume write.

        The SR250 profile declares ``mute: functional_volume_zero`` and the
        ``arcam_fmj`` driver supports no other mute capability, so mute is a
        ramp to zero and unmute is a restore of the last non-zero target.

        The flag changes when the fade starts, not when it ends (bench
        2026-11-21). Every step of a fade is reported live, so a flag that
        waited showed "muted" through a whole unmute, and a mute pressed
        during that fade was taken as already done. A fade that fails puts
        the flag back, so trying again tries the fade again. A superseded
        fade leaves it: whatever overtook it sets its own.
        """
        if muted == self._muted:
            return OperationOutcome.COMPLETED
        fade = self._set_volume if muted else self._restore_volume
        if fade is None:
            return OperationOutcome.UNAVAILABLE
        self._muted = muted
        outcome = await (fade(0) if muted else fade())
        if outcome not in (OperationOutcome.COMPLETED, OperationOutcome.SUPERSEDED):
            self._muted = not muted
        return outcome

    @property
    def muted(self) -> bool:
        """The logical mute: where the latest mute or unmute is heading."""
        return self._muted

    async def state(self) -> AmplifierState:
        """Return a fresh physical state observation; never infer missing fields."""
        async with self._lock:
            return await self._state_reader()

    async def playback_readiness(self) -> PlaybackReadiness:
        """Return the derived player state, clearing it on unsafe drift.

        A physical observation which is on but not configured for playback is
        diagnostic information, never evidence that audio may start.
        """
        async with self._lock:
            try:
                physical = await self._require_known_power()
            except Exception:
                self._powered = False
                raise
            if self._powered:
                try:
                    self._validate_session(physical)
                except ControlError:
                    # Power or source drift ends the preparation-readiness
                    # session but remains diagnostic data, not a failed
                    # status request.
                    self._powered = False
            return PlaybackReadiness(
                powered=self._powered,
                amplifier=physical,
                idle_standby_pending=self._idle_task is not None and not self._idle_task.done(),
                muted=self._muted,
            )

    async def prepare(self) -> AmplifierState:
        """Prepare the amplifier and return only when playback is safe to start.

        A state-query failure, unknown power state, incorrect final state, or
        any transport exception fails closed: the caller receives an error and
        must not start audio.
        """
        async with self._lock:
            self._cancel_idle_timer(clear_persisted=True)
            self.last_prepare_reduced_from = None
            if self._powered:
                try:
                    ready = await self._require_known_power()
                    self._validate_ready(ready)
                    return ready
                except ControlError:
                    self._powered = False
            self._powered = False
            self._cold_start_in_progress = False
            for attempt in range(1, self._policy.retry_max_attempts + 1):
                self.last_prepare_attempts = attempt
                try:
                    final = await self._prepare_once()
                except UnsafeControlError:
                    self._powered = False
                    raise
                except RetryableControlError as error:
                    self._powered = False
                    if attempt == self._policy.retry_max_attempts:
                        raise ControlError(f"safe preparation retries exhausted: {error}") from error
                    await self._sleep(self._retry_backoff(attempt))
                except ControlError:
                    self._powered = False
                    raise
                except Exception as error:
                    self._powered = False
                    if attempt == self._policy.retry_max_attempts:
                        raise ControlError("safe preparation retries exhausted") from error
                    await self._sleep(self._retry_backoff(attempt))
                else:
                    self._powered = True
                    return final
            raise AssertionError("retry loop must return or raise")

    async def _prepare_once(self) -> AmplifierState:
        initial = await self._require_known_power()
        # Sendspin dispatches hook_start asynchronously, after audio has
        # started.  A warm SR250 already on the selected input at a verified,
        # capped level is therefore ready as-is: reapplying the cold-start
        # volume would make audible playback dip.  Cold starts and source
        # changes retain the stricter safe-start sequence below.
        if (
            initial.power
            and initial.source == self._policy.source
            and not self._cold_start_in_progress
        ):
            if initial.volume is not None and initial.volume > self._policy.maximum_volume:
                return await self._reduce_to_ceiling(initial)
            self._validate_capped_volume(initial)
            return initial

        # From here the attempt commands the amplifier.  Should it fail and be
        # retried, the amplifier will be powered and on the right source purely
        # because of this attempt — which previously satisfied the warm-start
        # test above, so the retry returned "ready" without ever completing the
        # safe-start volume.  A cold start must stay a cold start for the rest
        # of the call.
        self._cold_start_in_progress = True
        started_in_standby = not initial.power
        if not initial.power:
            # The amplifier may have reached standby by a path this daemon did
            # not control (front panel, remote, another controller) and can
            # remember any prior volume.  Correct it here, while still in
            # standby and before power-on is ever sent: relays cannot be
            # closed yet, no serial telemetry confirms relay state, and any
            # correction attempted after power-on would be an unverified
            # guess against physical timing rather than the verified
            # read-then-write this is.  A ramp/write failure or a genuinely
            # unknown volume must still refuse rather than power on regardless.
            if self._set_preparation_volume is None:
                await self._transport.set_volume(self._policy.safe_start_volume)
            else:
                outcome = await self._set_preparation_volume(self._policy.safe_start_volume)
                if outcome is not OperationOutcome.COMPLETED:
                    raise RetryableControlError("standby volume correction did not complete")
            corrected = await self._require_known_power()
            self._validate_safe_start_volume(corrected)
            await self._sleep(self._policy.transition_interlock_seconds)
            rechecked = await self._require_known_power()
            if rechecked.power:
                raise RetryableControlError("amplifier power changed during interlock")
            await self._transport.power_on()
            if self._record_power_transition is not None:
                await self._record_power_transition()

        await self._sleep(self._policy.relay_ready_seconds)
        powered = await self._require_known_power()
        if not powered.power:
            raise RetryableControlError("amplifier did not report powered after preparation")
        # A standby-originated transition already had its volume corrected
        # above.  Select the intended source before re-confirming the
        # safe-level ramp, so a source switch never occurs at an elevated
        # volume.
        if started_in_standby:
            await self._transport.select_source(self._policy.source)
            selected = await self._require_known_power()
            if selected.source != self._policy.source:
                raise RetryableControlError("amplifier source did not reach the requested value")
        if self._set_preparation_volume is None:
            await self._transport.set_volume(self._policy.safe_start_volume)
        else:
            outcome = await self._set_preparation_volume(self._policy.safe_start_volume)
            if outcome is not OperationOutcome.COMPLETED:
                raise RetryableControlError("safe-start volume ramp did not complete")
        volume_set = await self._require_known_power()
        self._validate_safe_start_volume(volume_set)
        if not started_in_standby:
            await self._transport.select_source(self._policy.source)
        final = await self._require_known_power()
        self._validate_ready(final)
        return final

    def _retry_backoff(self, attempt: int) -> float:
        return min(
            self._policy.retry_initial_backoff_seconds * (2 ** (attempt - 1)),
            self._policy.retry_maximum_backoff_seconds,
        )

    async def playback_stopped(self) -> None:
        """End playback and begin the daemon-owned idle standby interval.

        The default expiry action is deliberately a no-op. A real standby
        action is injected only when it has its own validated controller.
        """
        async with self._lock:
            self._powered = False
            if self._idle_task is None or self._idle_task.done():
                self._arm_idle_timer(self._policy.idle_standby_seconds)

    async def standby_now(self) -> None:
        """Put the amplifier into standby now, by the validated idle-standby path.

        This is an explicit "off" from a user. It runs exactly what idle expiry
        runs -- a verified fade to zero, the discrete standby command, then
        verification -- without the wait. A pending idle standby is cancelled
        first and readiness is withdrawn, so playback must be prepared again.
        """
        if self._on_idle_expired is None:
            raise ControlError("no validated standby action is configured")
        async with self._lock:
            self._powered = False
            self._cancel_idle_timer(clear_persisted=True)
            await self._on_idle_expired()

    async def restore_idle_deadline(self) -> bool:
        """Resume only a valid deadline recorded during this same system boot.

        A missing, corrupt, inaccessible, or previous-boot journal returns
        ``False`` without scheduling a standby action.  That is intentional:
        restart recovery must favour leaving the amplifier on.
        """
        async with self._lock:
            if self._idle_deadline_store is None or (self._idle_task and not self._idle_task.done()):
                return False
            try:
                remaining = self._idle_deadline_store.remaining(now=self._clock())
            except IdleDeadlineStateError:
                return False
            if remaining is None:
                return False
            self._idle_task = asyncio.create_task(self._expire_idle(remaining))
            return True

    async def close(self) -> None:
        """Stop the idle timer for a host that outlives this controller.

        A process exit already does this. An in-process host, such as the Home
        Assistant integration, must call it on unload, so a pending idle
        standby can never fire after the host has let go of the amplifier. The
        amplifier is not touched, and a persisted deadline is kept, exactly as
        a process exit would leave it.
        """
        task = self._idle_task
        self._cancel_idle_timer(clear_persisted=False)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def _arm_idle_timer(self, delay_seconds: float) -> None:
        if self._idle_deadline_store is not None:
            try:
                self._idle_deadline_store.arm(now=self._clock(), delay_seconds=delay_seconds)
            except IdleDeadlineStateError as error:
                raise ControlError("idle deadline could not be persisted") from error
        self._idle_task = asyncio.create_task(self._expire_idle(delay_seconds))

    def _cancel_idle_timer(self, *, clear_persisted: bool) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        if clear_persisted and self._idle_deadline_store is not None:
            try:
                self._idle_deadline_store.clear()
            except IdleDeadlineStateError as error:
                raise ControlError("idle deadline could not be cleared") from error

    async def _expire_idle(self, delay_seconds: float) -> None:
        try:
            await self._sleep(delay_seconds)
            async with self._lock:
                if self._idle_deadline_store is not None:
                    try:
                        self._idle_deadline_store.clear()
                    except IdleDeadlineStateError:
                        # A stale deadline must not survive this attempt and
                        # become an automatic post-restart standby action.
                        return
                if self._on_idle_expired is not None:
                    await self._on_idle_expired()
        except asyncio.CancelledError:
            raise
        finally:
            if self._idle_task is asyncio.current_task():
                self._idle_task = None

    async def _require_known_power(self) -> AmplifierState:
        try:
            state = await self._state_reader()
        except ControlError as error:
            raise RetryableControlError("amplifier state query failed") from error
        except Exception as error:
            raise RetryableControlError("amplifier state query failed") from error
        if state.power is None:
            raise UnsafeControlError("amplifier power state is unknown")
        return state

    async def _reduce_to_ceiling(self, initial: AmplifierState) -> AmplifierState:
        """Fade a warm amplifier left above the ceiling down to it.

        The front-panel knob can put the amplifier above the profile ceiling.
        Playing then fades it down to the ceiling and plays (BJ, 2026-11-20),
        rather than refusing: a verified decrease is always safe.  The level it
        came from is kept in ``last_prepare_reduced_from`` so a front end can
        say what happened.
        """
        assert initial.volume is not None
        if self._set_preparation_volume is None:
            await self._transport.set_volume(self._policy.maximum_volume)
        else:
            outcome = await self._set_preparation_volume(self._policy.maximum_volume)
            if outcome is not OperationOutcome.COMPLETED:
                raise RetryableControlError("reduction to the volume ceiling did not complete")
        reduced = await self._require_known_power()
        self._validate_ready(reduced)
        if self.last_prepare_reduced_from is None:
            # A retried attempt starts part-way down; report the original level.
            self.last_prepare_reduced_from = initial.volume
        return reduced

    def _validate_session(self, state: AmplifierState) -> None:
        """Whether a prepared session is still valid while playing.

        Like ``_validate_ready`` except for the ceiling: a level above it,
        set by the listener's own hand on the front panel, does not end the
        session (BJ, 2026-11-20 -- doing so made Music Assistant stop the
        music on a single click of the knob). The ceiling still bounds every
        requested volume and every fresh preparation.
        """
        if state.power is not True:
            raise RetryableControlError("amplifier is not powered")
        if state.source != self._policy.source:
            raise RetryableControlError("amplifier source did not reach the requested value")
        if state.volume is None:
            raise UnsafeControlError("amplifier volume is unknown")

    def _validate_ready(self, state: AmplifierState) -> None:
        if state.power is not True:
            raise RetryableControlError("amplifier is not powered")
        if state.source != self._policy.source:
            raise RetryableControlError("amplifier source did not reach the requested value")
        self._validate_capped_volume(state)

    def _validate_safe_start_volume(self, state: AmplifierState) -> None:
        if state.volume != self._policy.safe_start_volume:
            raise RetryableControlError("amplifier volume did not reach the safe start value")

    def _validate_capped_volume(self, state: AmplifierState) -> None:
        if state.volume is None:
            raise UnsafeControlError("amplifier volume is unknown")
        if not 0 <= state.volume <= self._policy.maximum_volume:
            raise RetryableControlError("amplifier volume is outside the configured ceiling")
