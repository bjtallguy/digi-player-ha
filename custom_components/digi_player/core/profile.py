"""Strict, data-only amplifier profile loading for the V1 control daemon."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .model import PreparationPolicy

_PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")
_SOURCE = re.compile(r"[A-Z0-9]+")
_SERIAL_DEVICE = re.compile(r"/dev/[A-Za-z0-9_.-]+")
_CONTROL_VALUES = {
    "power": {"none", "toggle", "discrete", "trigger"},
    "volume": {"none", "relative", "absolute"},
    "source": {"none", "discrete", "cycle"},
    "mute": {"none", "toggle", "discrete", "functional_volume_zero"},
}
_FEEDBACK_VALUES = {"none", "polled", "event"}
_SUPPORTED_DRIVERS = {
    "arcam_fmj": {
        "power": {"discrete"},
        "volume": {"absolute"},
        "source": {"discrete"},
        "mute": {"functional_volume_zero"},
        "feedback": {"none", "polled"},
    }
}


class ProfileValidationError(ValueError):
    """Profile data was malformed, unsafe, or unsupported by its driver."""


@dataclass(frozen=True, slots=True)
class TransportProfile:
    """The safe, fixed transport configuration accepted by the daemon."""

    driver: str
    serial_device: str
    timeout_seconds: float


@dataclass(frozen=True, slots=True)
class CapabilityProfile:
    power: str
    volume: str
    source: str
    mute: str


@dataclass(frozen=True, slots=True)
class FeedbackProfile:
    power: str
    volume: str
    source: str
    mute: str


@dataclass(frozen=True, slots=True)
class RetryProfile:
    max_attempts: int
    initial_backoff_seconds: float
    maximum_backoff_seconds: float


@dataclass(frozen=True, slots=True)
class RampProfile:
    upward_seconds: float
    downward_seconds: float
    minimum_upward_delta: int
    minimum_upward_seconds: float
    maximum_step_delta: int
    minimum_command_interval_seconds: float
    # Going down is never a safety risk, so falls may take larger steps.
    maximum_downward_step_delta: int


@dataclass(frozen=True, slots=True)
class AmplifierProfile:
    """All V1 daemon configuration for one amplifier, after validation."""

    identifier: str
    transport: TransportProfile
    playback_source: str
    safe_start_volume: int
    maximum_volume: int
    capabilities: CapabilityProfile
    feedback: FeedbackProfile
    transition_interlock_seconds: float
    relay_ready_seconds: float
    retry: RetryProfile
    ramp: RampProfile
    idle_timeout_seconds: float

    def preparation_policy(self) -> PreparationPolicy:
        """Adapt validated profile data to the existing preparation core."""
        return PreparationPolicy(
            source=self.playback_source,
            safe_start_volume=self.safe_start_volume,
            maximum_volume=self.maximum_volume,
            transition_interlock_seconds=self.transition_interlock_seconds,
            relay_ready_seconds=self.relay_ready_seconds,
            idle_standby_seconds=self.idle_timeout_seconds,
            retry_max_attempts=self.retry.max_attempts,
            retry_initial_backoff_seconds=self.retry.initial_backoff_seconds,
            retry_maximum_backoff_seconds=self.retry.maximum_backoff_seconds,
        )


def default_sr250_profile_path() -> Path:
    """Return the repository-shipped profile used by local development/tests."""
    return Path(__file__).resolve().parent / "profiles" / "arcam-sr250.json"


def load_profile(path: Path) -> AmplifierProfile:
    """Load one JSON profile, rejecting unknown fields before daemon startup."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ProfileValidationError(f"cannot read profile: {path}") from error
    except json.JSONDecodeError as error:
        raise ProfileValidationError(f"invalid JSON profile: {path}") from error
    return profile_from_data(data)


def profile_from_data(data: Mapping[str, Any]) -> AmplifierProfile:
    """Validate data parsed from JSON; no value is interpreted as a command."""
    _exact_keys(
        data,
        {"schema_version", "id", "transport", "playback", "capabilities", "feedback", "timing", "retry", "ramp", "idle"},
        "profile",
    )
    if _integer(data, "schema_version", "profile") != 1:
        raise ProfileValidationError("unsupported profile schema_version")
    identifier = _string(data, "id", "profile")
    if not _PROFILE_ID.fullmatch(identifier):
        raise ProfileValidationError("profile id must be a lowercase dash-separated identifier")

    transport_data = _mapping(data, "transport", "profile")
    _exact_keys(transport_data, {"driver", "serial_device", "timeout_seconds"}, "transport")
    driver = _string(transport_data, "driver", "transport")
    if driver not in _SUPPORTED_DRIVERS:
        raise ProfileValidationError("unsupported transport driver")
    serial_device = _string(transport_data, "serial_device", "transport")
    if not _SERIAL_DEVICE.fullmatch(serial_device):
        raise ProfileValidationError("serial_device must be a single device under /dev")
    transport = TransportProfile(
        driver=driver,
        serial_device=serial_device,
        timeout_seconds=_positive_number(transport_data, "timeout_seconds", "transport"),
    )

    playback = _mapping(data, "playback", "profile")
    _exact_keys(playback, {"source", "safe_start_volume", "maximum_volume"}, "playback")
    source = _string(playback, "source", "playback")
    if not _SOURCE.fullmatch(source):
        raise ProfileValidationError("playback source must use an uppercase source-code form")
    safe_start_volume = _volume(playback, "safe_start_volume", "playback")
    maximum_volume = _volume(playback, "maximum_volume", "playback")
    if safe_start_volume > maximum_volume:
        raise ProfileValidationError("safe_start_volume must not exceed maximum_volume")

    capabilities = _capabilities(_mapping(data, "capabilities", "profile"))
    feedback = _feedback(_mapping(data, "feedback", "profile"))
    _validate_driver_support(driver, capabilities, feedback)

    timing = _mapping(data, "timing", "profile")
    _exact_keys(timing, {"transition_interlock_seconds", "relay_ready_seconds"}, "timing")
    retry_data = _mapping(data, "retry", "profile")
    _exact_keys(retry_data, {"max_attempts", "initial_backoff_seconds", "maximum_backoff_seconds"}, "retry")
    ramp_data = _mapping(data, "ramp", "profile")
    _exact_keys(
        ramp_data,
        {
            "upward_seconds",
            "downward_seconds",
            "minimum_upward_delta",
            "minimum_upward_seconds",
            "maximum_step_delta",
            "maximum_downward_step_delta",
            "minimum_command_interval_seconds",
        },
        "ramp",
    )
    idle_data = _mapping(data, "idle", "profile")
    _exact_keys(idle_data, {"timeout_seconds"}, "idle")

    retry = RetryProfile(
        max_attempts=_positive_integer(retry_data, "max_attempts", "retry"),
        initial_backoff_seconds=_nonnegative_number(retry_data, "initial_backoff_seconds", "retry"),
        maximum_backoff_seconds=_nonnegative_number(retry_data, "maximum_backoff_seconds", "retry"),
    )
    if retry.maximum_backoff_seconds < retry.initial_backoff_seconds:
        raise ProfileValidationError("retry maximum_backoff_seconds must not be below initial_backoff_seconds")

    minimum_upward_delta = _positive_integer(ramp_data, "minimum_upward_delta", "ramp")
    minimum_upward_seconds = _positive_number(ramp_data, "minimum_upward_seconds", "ramp")
    maximum_step_delta = _positive_integer(ramp_data, "maximum_step_delta", "ramp")
    maximum_downward_step_delta = _positive_integer(
        ramp_data, "maximum_downward_step_delta", "ramp"
    )
    minimum_command_interval_seconds = _nonnegative_number(
        ramp_data, "minimum_command_interval_seconds", "ramp"
    )
    if minimum_upward_seconds < minimum_command_interval_seconds:
        raise ProfileValidationError(
            "ramp minimum_upward_seconds must not be below minimum_command_interval_seconds"
        )

    return AmplifierProfile(
        identifier=identifier,
        transport=transport,
        playback_source=source,
        safe_start_volume=safe_start_volume,
        maximum_volume=maximum_volume,
        capabilities=capabilities,
        feedback=feedback,
        transition_interlock_seconds=_nonnegative_number(timing, "transition_interlock_seconds", "timing"),
        relay_ready_seconds=_nonnegative_number(timing, "relay_ready_seconds", "timing"),
        retry=retry,
        ramp=RampProfile(
            upward_seconds=_positive_number(ramp_data, "upward_seconds", "ramp"),
            downward_seconds=_positive_number(ramp_data, "downward_seconds", "ramp"),
            minimum_upward_delta=minimum_upward_delta,
            minimum_upward_seconds=minimum_upward_seconds,
            maximum_step_delta=maximum_step_delta,
            minimum_command_interval_seconds=minimum_command_interval_seconds,
            maximum_downward_step_delta=maximum_downward_step_delta,
        ),
        idle_timeout_seconds=_positive_number(idle_data, "timeout_seconds", "idle"),
    )


def _capabilities(data: Mapping[str, Any]) -> CapabilityProfile:
    _exact_keys(data, set(_CONTROL_VALUES), "capabilities")
    values = {name: _string(data, name, "capabilities") for name in _CONTROL_VALUES}
    for name, value in values.items():
        if value not in _CONTROL_VALUES[name]:
            raise ProfileValidationError(f"unsupported {name} capability")
    return CapabilityProfile(**values)


def _feedback(data: Mapping[str, Any]) -> FeedbackProfile:
    _exact_keys(data, {"power", "volume", "source", "mute"}, "feedback")
    values = {name: _string(data, name, "feedback") for name in ("power", "volume", "source", "mute")}
    if any(value not in _FEEDBACK_VALUES for value in values.values()):
        raise ProfileValidationError("unsupported feedback mode")
    return FeedbackProfile(**values)


def _validate_driver_support(driver: str, capabilities: CapabilityProfile, feedback: FeedbackProfile) -> None:
    supported = _SUPPORTED_DRIVERS[driver]
    for field in ("power", "volume", "source", "mute"):
        value = getattr(capabilities, field)
        if value != "none" and value not in supported[field]:
            raise ProfileValidationError(f"{driver} does not support {field} capability {value}")
        feedback_value = getattr(feedback, field)
        if feedback_value not in supported["feedback"]:
            raise ProfileValidationError(f"{driver} does not support {feedback_value} {field} feedback")


def _exact_keys(data: Mapping[str, Any], expected: set[str], context: str) -> None:
    received = set(data)
    missing = expected - received
    unknown = received - expected
    if missing:
        raise ProfileValidationError(f"{context} missing required field: {sorted(missing)[0]}")
    if unknown:
        raise ProfileValidationError(f"{context} contains unsupported field: {sorted(unknown)[0]}")


def _mapping(data: Mapping[str, Any], field: str, context: str) -> Mapping[str, Any]:
    value = data.get(field)
    if not isinstance(value, Mapping):
        raise ProfileValidationError(f"{context} field {field} must be a table")
    return value


def _string(data: Mapping[str, Any], field: str, context: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value:
        raise ProfileValidationError(f"{context} field {field} must be a non-empty string")
    return value


def _integer(data: Mapping[str, Any], field: str, context: str) -> int:
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileValidationError(f"{context} field {field} must be an integer")
    return value


def _positive_integer(data: Mapping[str, Any], field: str, context: str) -> int:
    value = _integer(data, field, context)
    if value < 1:
        raise ProfileValidationError(f"{context} field {field} must be positive")
    return value


def _volume(data: Mapping[str, Any], field: str, context: str) -> int:
    value = _integer(data, field, context)
    if not 0 <= value <= 100:
        raise ProfileValidationError(f"{context} field {field} must be within 0..100")
    return value


def _nonnegative_number(data: Mapping[str, Any], field: str, context: str) -> float:
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ProfileValidationError(f"{context} field {field} must be a non-negative number")
    return float(value)


def _positive_number(data: Mapping[str, Any], field: str, context: str) -> float:
    value = _nonnegative_number(data, field, context)
    if value == 0:
        raise ProfileValidationError(f"{context} field {field} must be positive")
    return value
