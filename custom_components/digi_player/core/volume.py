"""Pure, capped ramp planning used before any amplifier command is issued."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import time
import math
from collections.abc import Awaitable, Callable

from .model import AmplifierState, ControlError, OperationOutcome


@dataclass(frozen=True, slots=True)
class RampPlan:
    target: int
    steps: tuple[int, ...]
    step_interval_seconds: float

    @property
    def duration_seconds(self) -> float:
        return self.step_interval_seconds * max(0, len(self.steps) - 1)


def plan_ramp(
    start: int,
    requested_target: int,
    *,
    maximum: int,
    upward_seconds: float,
    downward_seconds: float,
    minimum_upward_delta: int = 0,
    minimum_upward_seconds: float = 0,
    maximum_step_delta: int = 100,
    maximum_downward_step_delta: int | None = None,
    minimum_interval_seconds: float,
) -> RampPlan:
    """Return monotonic integer steps, clamped before scheduling any work.

    ``start`` may be above ``maximum``: the front-panel knob can leave the
    amplifier there.  The target is always clamped to ``maximum``, so from
    above the ceiling a plan can only ever be a decrease.
    """
    if start < 0 or maximum < 1:
        raise ValueError("start and maximum must define a safe volume range")
    if (
        upward_seconds <= 0
        or downward_seconds <= 0
        or minimum_interval_seconds < 0
        or minimum_upward_delta < 0
        or minimum_upward_seconds < 0
        or maximum_step_delta < 1
        or (maximum_downward_step_delta is not None and maximum_downward_step_delta < 1)
    ):
        raise ValueError("ramp durations must be positive and interval non-negative")
    target = min(max(requested_target, 0), maximum)
    if target == start:
        return RampPlan(target, (), 0.0)
    direction = 1 if target > start else -1
    full_range_seconds = upward_seconds if direction > 0 else downward_seconds
    delta = abs(target - start)
    duration = full_range_seconds * delta / maximum
    if direction > 0 and minimum_upward_delta and delta >= minimum_upward_delta:
        duration = max(duration, minimum_upward_seconds)
    # A ramp with N writes has N-1 audible intervals.  The first conservative
    # increment happens immediately; the final target is reached at `duration`.
    # This preserves the transport rate limit and, unlike the former N-interval
    # formula, allows a two-step 25→35 ramp to occupy its full quality interval.
    maximum_steps = (
        max(1, int(duration / minimum_interval_seconds) + 1)
        if minimum_interval_seconds
        else delta
    )
    # A physical step is also bounded.  When the transport's safe command
    # rate cannot fit those steps inside the nominal duration, smoothness wins:
    # the actual ramp extends rather than sending an audible large jump.
    # Going down is never a safety risk, so a profile may allow larger
    # downward steps; by default both directions share one cap.
    step_cap = maximum_step_delta
    if direction < 0 and maximum_downward_step_delta is not None:
        step_cap = maximum_downward_step_delta
    minimum_steps_for_smoothness = math.ceil(delta / step_cap)
    step_count = min(delta, max(maximum_steps, minimum_steps_for_smoothness))
    steps = tuple(
        start + direction * round(delta * index / step_count)
        for index in range(1, step_count + 1)
    )
    interval = 0.0 if step_count == 1 else max(minimum_interval_seconds, duration / (step_count - 1))
    return RampPlan(target, steps, interval)


StateReader = Callable[[], Awaitable[AmplifierState]]
VolumeWriter = Callable[[int], Awaitable[AmplifierState | None]]
Sleep = Callable[[float], Awaitable[None]]


class VolumeRampEngine:
    """One coalescing, feedback-verified volume worker per amplifier."""

    def __init__(
        self, *, state_reader: StateReader, set_volume: VolumeWriter, maximum: int,
        upward_seconds: float, downward_seconds: float, minimum_interval_seconds: float,
        minimum_upward_delta: int = 0, minimum_upward_seconds: float = 0,
        maximum_step_delta: int = 100,
        maximum_downward_step_delta: int | None = None,
        sleep: Sleep = asyncio.sleep, lock: asyncio.Lock | None = None,
        serial_lock: asyncio.Lock | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = state_reader; self._write = set_volume; self._maximum = maximum
        self._up = upward_seconds; self._down = downward_seconds; self._interval = minimum_interval_seconds
        self._minimum_upward_delta = minimum_upward_delta
        self._minimum_upward_seconds = minimum_upward_seconds
        self._maximum_step_delta = maximum_step_delta
        self._maximum_downward_step_delta = maximum_downward_step_delta
        self._sleep = sleep; self._lock = lock or asyncio.Lock(); self._generation = 0
        self._clock = clock
        # This lock owns complete physical ramp transactions.  It is separate
        # from the small metadata lock above, so a newer request can coalesce
        # while a ramp is in progress.  The daemon passes the observer's shared
        # serial lock here; tests and standalone users receive a private lock.
        self._serial_lock = serial_lock or asyncio.Lock()
        self._target: int | None = None; self._requested = 0; self._waiters: dict[int, asyncio.Future[OperationOutcome]] = {}
        self._worker: asyncio.Task[None] | None = None
        self._last_nonzero_target: int | None = None
        self._target_changed = asyncio.Event()

    async def set_target(self, requested: int) -> OperationOutcome:
        target = min(max(requested, 0), self._maximum)
        if target:
            self._last_nonzero_target = target
        async with self._lock:
            self._generation += 1; generation = self._generation; self._target = target
            self._requested = requested
            self._target_changed.set()
            future: asyncio.Future[OperationOutcome] = asyncio.get_running_loop().create_future()
            self._waiters[generation] = future
            if self._worker is None or self._worker.done(): self._worker = asyncio.create_task(self._run())
        return await future

    async def restore_last_nonzero_target(self) -> OperationOutcome:
        if self._last_nonzero_target is None:
            return OperationOutcome.UNSAFE_FAILURE
        return await self.set_target(self._last_nonzero_target)

    async def ramp_to_locked(self, requested: int) -> OperationOutcome:
        """Ramp while the caller already owns the shared serial lock.

        Preparation and standby use this path so their state queries and ramp
        cannot interleave with source or power commands.  It deliberately does
        not alter the coalescing generation used by external volume requests.
        """
        target = min(max(requested, 0), self._maximum)
        stalled_at: int | None = None
        while True:
            state = await self._read()
            if state.volume is None:
                return OperationOutcome.UNSAFE_FAILURE
            plan = plan_ramp(
                state.volume,
                target,
                maximum=self._maximum,
                upward_seconds=self._up,
                downward_seconds=self._down,
                minimum_upward_delta=self._minimum_upward_delta,
                minimum_upward_seconds=self._minimum_upward_seconds,
                maximum_step_delta=self._maximum_step_delta,
                maximum_downward_step_delta=self._maximum_downward_step_delta,
                minimum_interval_seconds=self._interval,
            )
            replan = False
            observed = state
            for index, step in enumerate(plan.steps):
                try:
                    command_started = self._clock()
                    observed = await self._write(step) or await self._read()
                except Exception:
                    return OperationOutcome.UNAVAILABLE
                if observed.volume is None or observed.volume > step:
                    return OperationOutcome.UNSAFE_FAILURE
                if observed.volume < step:
                    replan = True
                    break
                if index + 1 < len(plan.steps) and plan.step_interval_seconds:
                    await self._sleep(max(0.0, plan.step_interval_seconds - (self._clock() - command_started)))
            if replan:
                # A replan is only safe while the amplifier is still moving.
                # An accepted command that does not take effect would otherwise
                # replan forever, holding the shared serial lock and wedging
                # every other operation, so a second attempt from an unchanged
                # level fails closed instead.
                if observed.volume == stalled_at:
                    return OperationOutcome.UNSAFE_FAILURE
                stalled_at = observed.volume
                continue
            return (
                OperationOutcome.COMPLETED
                if observed.volume == target
                else OperationOutcome.UNSAFE_FAILURE
            )

    async def _run(self) -> None:
        try:
            async with self._serial_lock:
                next_state: AmplifierState | None = None
                stalled_at: int | None = None
                while True:
                    async with self._lock:
                        generation, target = self._generation, self._target
                        requested = self._requested
                        # A change recorded before this generation was captured
                        # is already represented by `generation`; only a later
                        # request should interrupt its inter-step wait.
                        self._target_changed.clear()
                        # Targets older than the one taken up here will never
                        # run: answer them now, or their callers wait forever.
                        self._finish_older_than(generation, OperationOutcome.SUPERSEDED)
                    assert target is not None
                    state = next_state or await self._read()
                    next_state = None
                    if state.volume is None:
                        self._finish_all(OperationOutcome.UNSAFE_FAILURE)
                        return
                    if target < state.volume < requested:
                        # The knob has the amplifier above the ceiling and the
                        # request is for even more (an MA volume-up): clamping
                        # it would make "up" quieter. Leave the listener's
                        # level alone.
                        self._finish(generation, OperationOutcome.COMPLETED)
                        async with self._lock:
                            if generation == self._generation:
                                return
                        continue
                    if target == 0 and state.volume > 0 and self._last_nonzero_target is None:
                        # Nothing has been set through the engine yet (e.g.
                        # just after a restart), so remember the verified level
                        # this fade starts from -- capped at the ceiling, as the
                        # knob may have left it above -- or a later unmute has
                        # nothing to restore and must fail.
                        self._last_nonzero_target = min(state.volume, self._maximum)
                    plan = plan_ramp(
                        state.volume,
                        target,
                        maximum=self._maximum,
                        upward_seconds=self._up,
                        downward_seconds=self._down,
                        minimum_upward_delta=self._minimum_upward_delta,
                        minimum_upward_seconds=self._minimum_upward_seconds,
                        maximum_step_delta=self._maximum_step_delta,
                maximum_downward_step_delta=self._maximum_downward_step_delta,
                        minimum_interval_seconds=self._interval,
                    )
                    superseded = False
                    replan = False
                    observed = state
                    for index, step in enumerate(plan.steps):
                        async with self._lock:
                            if generation != self._generation:
                                superseded = True
                                break
                        command_started = self._clock()
                        observed = await self._write(step) or await self._read()
                        if observed.volume is None or observed.volume > step:
                            self._finish_all(OperationOutcome.UNSAFE_FAILURE)
                            return
                        if observed.volume < step:
                            # A known manual/downward change is safe, but the
                            # stale plan must never manufacture an unverified
                            # increase.
                            replan = True
                            break
                        if index + 1 < len(plan.steps) and plan.step_interval_seconds:
                            interrupted = await self._wait_for_target_change(
                                max(0.0, plan.step_interval_seconds - (self._clock() - command_started))
                            )
                            if interrupted:
                                superseded = True
                                break
                    if superseded:
                        # `observed` came from the immediately preceding
                        # feedback-bearing volume command, so it is safe to
                        # replan from it without spending another serial round
                        # trip before correcting the user's latest intent.
                        next_state = observed
                        self._finish(generation, OperationOutcome.SUPERSEDED)
                        continue
                    if replan:
                        # See ``ramp_to_locked``: an unmoving amplifier must
                        # not be replanned indefinitely.
                        if observed.volume == stalled_at:
                            self._finish_all(OperationOutcome.UNSAFE_FAILURE)
                            return
                        stalled_at = observed.volume
                        continue
                    if observed.volume != target:
                        self._finish_all(OperationOutcome.UNSAFE_FAILURE)
                        return
                    self._finish(generation, OperationOutcome.COMPLETED)
                    async with self._lock:
                        if generation == self._generation:
                            return
        except asyncio.CancelledError:
            self._finish_all(OperationOutcome.UNAVAILABLE)
            raise
        except Exception:
            self._finish_all(OperationOutcome.UNAVAILABLE)

    async def _wait_for_target_change(self, seconds: float) -> bool:
        """Wait for an inter-step interval, unless a newer intent arrives."""
        if seconds <= 0:
            return self._target_changed.is_set()
        sleep_task = asyncio.create_task(self._sleep(seconds))
        changed_task = asyncio.create_task(self._target_changed.wait())
        done, pending = await asyncio.wait(
            {sleep_task, changed_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if changed_task in done:
            self._target_changed.clear()
            return True
        return False

    async def close(self) -> None:
        """Stop any ramp in progress, for a host that outlives this engine.

        Waiting callers are released as UNAVAILABLE. A ramp only ever moves
        toward its target, so stopping it part-way leaves the amplifier at an
        intermediate volume, never above the target.
        """
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self._finish_all(OperationOutcome.UNAVAILABLE)

    def _finish(self, generation: int, outcome: OperationOutcome) -> None:
        future = self._waiters.pop(generation, None)
        if future is not None and not future.done(): future.set_result(outcome)

    def _finish_older_than(self, generation: int, outcome: OperationOutcome) -> None:
        for older in tuple(self._waiters):
            if older < generation:
                self._finish(older, outcome)

    def _finish_all(self, outcome: OperationOutcome) -> None:
        for generation in tuple(self._waiters): self._finish(generation, outcome)
