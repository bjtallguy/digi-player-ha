"""Local-only Home Assistant integration for digi-player amplifier control.

Never submitted to Home Assistant core (requirements V2-3). It exists so
Music Assistant can bind power, volume and mute to a real entity through MA's
own `PlayerControl` mechanism, without a native MA provider.

An entry either talks to `digi-playerd` over HTTP, or owns a serial port and
runs digi-player's control core in-process (`backend.py`).
"""

from __future__ import annotations

import logging

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event

from .api import DigiPlayerClient, DigiPlayerError
from .backend import SerialBackend, load_sr250_profile
from .const import COMMAND_TIMEOUT_SECONDS, CONF_WATCHED_PLAYER, DOMAIN
from .coordinator import DigiPlayerCoordinator

_LOGGER = logging.getLogger(__name__)

# Buffering is playback that has not produced sound yet, not inactivity.
_ACTIVE_STATES = {MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING}

PLATFORMS: list[Platform] = [Platform.MEDIA_PLAYER]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one amplifier from a config entry."""
    client: DigiPlayerClient | SerialBackend
    backend: SerialBackend | None = None
    if CONF_DEVICE in entry.data:
        profile = await hass.async_add_executor_job(load_sr250_profile)
        client = backend = SerialBackend(entry.data[CONF_DEVICE], profile)
        try:
            await client.start()
        except DigiPlayerError as error:
            # Also covers an AUX-2 port whose ESPHome entry has not loaded yet:
            # Home Assistant retries, and nothing has been sent to the amplifier.
            await client.close()
            raise ConfigEntryNotReady(str(error)) from error
        entry.async_on_unload(client.close)
    else:
        client = DigiPlayerClient(
            async_get_clientsession(hass),
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry.data[CONF_TOKEN],
        )
    coordinator = DigiPlayerCoordinator(hass, client, entry)
    # Fail setup loudly if the daemon is unreachable now, rather than
    # presenting an entity that silently never works.
    await coordinator.async_config_entry_first_refresh()

    if backend is not None and (watched := entry.options.get(CONF_WATCHED_PLAYER)):
        _async_watch_player(hass, entry, backend, coordinator, watched)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Tear the entry down cleanly, leaving the amplifier untouched.

    Removing this integration must never change amplifier state. For a daemon
    entry the daemon keeps running; for a serial entry the backend's close
    (registered at setup) stops any pending standby and releases the port.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            hass.data.pop(DOMAIN, None)
    return unloaded


def _is_active(state: State | None) -> bool:
    return state is not None and state.state in _ACTIVE_STATES


@callback
def _async_watch_player(
    hass: HomeAssistant,
    entry: ConfigEntry,
    backend: SerialBackend,
    coordinator: DigiPlayerCoordinator,
    entity_id: str,
) -> None:
    """Drive the idle timer from the player that feeds this amplifier.

    The AUX-2 has no playback hooks, so without this nothing would start the
    inactivity timer. Leaving playback (stopped, paused, off, unavailable)
    starts it, and playback resuming cancels it. Neither sends a command to
    the amplifier: on expiry the core runs the same validated safe standby
    as "off".
    """

    async def _update(active: bool) -> None:
        try:
            if active:
                await backend.playback_started(COMMAND_TIMEOUT_SECONDS)
            else:
                await backend.playback_stopped(COMMAND_TIMEOUT_SECONDS)
        except DigiPlayerError as error:
            _LOGGER.warning("Could not update the idle timer from %s: %s", entity_id, error)
        await coordinator.async_request_refresh()

    @callback
    def _changed(event: Event[EventStateChangedData]) -> None:
        active = _is_active(event.data["new_state"])
        if active == _is_active(event.data["old_state"]):
            return
        entry.async_create_background_task(hass, _update(active), "digi_player idle timer")

    entry.async_on_unload(async_track_state_change_event(hass, [entity_id], _changed))
    # An amplifier left on with nothing playing (for example after a restart)
    # still goes to standby once the idle window passes.
    if not _is_active(hass.states.get(entity_id)):
        entry.async_create_background_task(hass, _update(False), "digi_player idle timer")


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
