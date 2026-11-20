# digi-player amplifier control

A Home Assistant `media_player` **control surface** for an amplifier driven by
[`digi-playerd`](https://github.com/bjtallguy/digi-player) over RS-232.

This integration does not play anything. It exposes power, volume and mute for
an amplifier that `digi-playerd` already owns, so that Music Assistant can bind
them through its `PlayerControl` mechanism (`power_control`, `volume_control`,
`mute_control`) to the player that actually streams the audio.

## What it is, and what it is not

- **It reaches the amplifier one of two ways**, chosen when you add it:
  - **Serial port.** The integration owns an RS-232 port, such as RS-232
    Port 1 on a Home Assistant Connect AUX-2, and runs digi-player's control
    core in-process ([vendored](#vendored-control-core)). No Pi is needed.
  - **digi-playerd.** It speaks HTTP to the daemon on a Pi, which remains the
    single owner of the RS-232 connection.
- **It is not a player.** It deliberately does not declare `PLAY_MEDIA`. It
  declares exactly four features: `TURN_ON`, `TURN_OFF`, `VOLUME_SET` and
  `VOLUME_MUTE`.
- **Its one Python dependency is `arcam-fmj`**, pinned to the version Home
  Assistant's own Arcam integration uses, so serial entries can speak to the
  amplifier.

### Do not point `arcam_fmj` at the same amplifier

Exactly one process may own the serial connection. If you also configure Home
Assistant's stock `arcam_fmj` integration against the same serial port (or the
port `digi-playerd` uses), the two will fight over it, and `arcam_fmj` bypasses
every ceiling, ramp and interlock this integration enforces. Pick one.

## Requirements

- Home Assistant 2026.5 or newer (the release that added serial ports over
  ESPHome).
- Either a serial port wired to the amplifier's RS-232 port, or a running
  `digi-playerd` reachable over your LAN with its HTTP API enabled and an API
  token configured.

## Installation

### HACS (recommended)

1. HACS → Integrations → three-dot menu → **Custom repositories**.
2. Add `https://github.com/bjtallguy/digi-player-ha`, category **Integration**.
3. Install "digi-player amplifier control", then restart Home Assistant.

### Manual

Copy `custom_components/digi_player/` into your Home Assistant `config`
directory so it lands at `/config/custom_components/digi_player/`, then restart.

## Configuration

Settings → Devices & Services → **Add Integration** → "digi-player amplifier
control", then choose how the amplifier is connected.

**Serial port.** Pick the port from the list. A Home Assistant Connect AUX-2's
ports appear as "RS-232 Port 1" and "RS-232 Port 2". Before saving, the
integration opens the port and reads the amplifier's state, so a wrong port, a
loose cable or the wrong TX/RX switch position (an Arcam SR250 needs **II**) is
rejected here.

**digi-playerd**, then supply:

| Field | Value |
|---|---|
| Host | the address of the machine running `digi-playerd` |
| Port | `9760` |
| Token | the contents of `/etc/digi-player/api-token` |

All three are validated against the live daemon before anything is stored, so a
typo is rejected at this step rather than becoming a broken entity.

## Behaviour worth knowing

- **Power reflects the daemon's derived readiness, not raw amplifier power.**
  An amplifier that is switched on but on the wrong source still reads `off`,
  so Music Assistant performs a real preparation rather than assuming it can
  play.
- **An unreachable daemon makes the entity `unavailable`**, which Music
  Assistant treats as off. A daemon that cannot be reached never looks ready.
- **Turning it off** puts a serial-connected amplifier into standby straight
  away, by the same safe path the idle timer uses: fade to zero, standby,
  verify. With `digi-playerd`, whose API has no standby operation, it starts
  the daemon's idle policy instead.
- **Standby after inactivity** (serial entries): under **Configure**, choose
  the player that feeds the amplifier, such as the AUX-2's Sendspin player.
  When it stops playing, the amplifier goes to standby after 15 minutes, by the
  same safe path as turning it off; playing again cancels the timer. Stopping
  also withdraws "ready", so the next play prepares the amplifier again. Bind
  Music Assistant's power control to this entity so that happens
  automatically.
- `physical_power`, `source` and `idle_standby_pending` are exposed as
  diagnostic attributes.

## Vendored control core

`custom_components/digi_player/core/` is a byte-for-byte copy of
[digi-player](https://github.com/bjtallguy/digi-player)'s amplifier-control
modules: the preparation controller, volume ramp, state observer, safe standby,
SR250 profile and Arcam serial transport. It is the groundwork for running that
logic inside Home Assistant on a serial port, such as a Home Assistant Connect
AUX-2's RS-232 port. Nothing in the integration uses it yet.

Never edit it here. Change digi-player, then re-vendor from a named commit:

```bash
scripts/vendor-core.sh ../digi-player <commit>
```

`tests/test_vendored_core.py` fails if the copy differs from the commit
recorded in `core/__init__.py`.

## Licence

Apache 2.0 — see [LICENSE](LICENSE).
