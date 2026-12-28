"""Coordinator for one digi-player amplifier: polled, plus live reports."""

from __future__ import annotations

import logging
from dataclasses import replace

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AmplifierStatus, DigiPlayerAuthError, DigiPlayerClient, DigiPlayerError
from .backend import SerialBackend
from .const import COMMAND_TIMEOUT_SECONDS, DOMAIN, SCAN_INTERVAL
from .core.model import AmplifierState

_LOGGER = logging.getLogger(__name__)


class DigiPlayerCoordinator(DataUpdateCoordinator[AmplifierStatus]):
    """Keep one amplifier's state current without out-running the serial link."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: DigiPlayerClient | SerialBackend,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.title}",
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self.entry = entry

    async def _async_update_data(self) -> AmplifierStatus:
        try:
            return await self.client.get_state(COMMAND_TIMEOUT_SECONDS)
        except DigiPlayerAuthError as error:
            # Prompt re-authentication rather than retrying a token that the
            # daemon has already refused.
            raise ConfigEntryAuthFailed(str(error)) from error
        except DigiPlayerError as error:
            # UpdateFailed marks the entity unavailable. That is the safe
            # reading: Music Assistant treats "unavailable" as off, so a
            # daemon we cannot reach never looks ready for playback.
            raise UpdateFailed(str(error)) from error

    @callback
    def async_handle_amplifier_report(self, report: AmplifierState, muted: bool) -> None:
        """Apply an unsolicited amplifier report without a serial round trip.

        Serial entries only. A volume change -- the knob, or a step of one of
        our own ramps -- is shown at once, so Music Assistant's slider follows
        the amplifier instead of trailing it by a poll or a whole ramp
        (bench, 2026-11-20). A power or source change can end the prepared
        session, which only the controller decides, so it asks for a full
        (debounced) refresh instead. `muted` is the controller's logical
        mute, which changes as a fade starts (bench, 2026-11-21).
        """
        status = self.data
        if status is None:
            return
        if report.power != status.physical_power or report.source != status.source:
            self.hass.async_create_task(self.async_request_refresh())
            return
        volume = status.volume if report.volume is None else report.volume
        if volume != status.volume or muted != status.muted:
            self.async_set_updated_data(replace(status, volume=volume, muted=muted))
