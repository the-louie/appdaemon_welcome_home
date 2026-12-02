# appdaemon_welcome_home

Lights the way when someone comes home after the house has gone to night mode, and turns
those lights off again, room by room, once everyone at home is in bed.

## What it does

- **Only in night mode** (`irisone.time_state` = `night`).
- **Arrival**: an adult who has been away for at least 15 minutes comes home. Signals:
  1. the phone's GPS puts the person `home` (measured: first, 1–1.5 min before the
     driveway camera and the front door);
  2. the driveway camera sees a person while an away adult's phone is within 3 km;
  3. the Bermuda Bluetooth tracker goes `home` (a late fallback).
- **On**: every light in `group.welcome_home_lightning` that is off comes on at once.
  Once, 16 min later, it switches back on any of them a still-running night scene turned off.
- **Off**: when every adult at home is in bed (home, phone charging, phone in the
  bedroom, for 3 min), at least 5 min after the last arrival; or at the 2 h cap. Off runs
  room by room in random order, 1–5 min between rooms.
- It only ever turns off what it turned on. A light switched by hand while it is
  active is left alone. Leaving night mode hands everything back to `automatic_lights`.

## Configuration

See `config.yaml.example`. Wrong shapes raise at start-up. `dry_run: true` logs the
decisions and switches nothing.

## Log codes

`WH001` start-up, `WH002`/`WH003` state file, `WH004` missing entity, `WH005` area lookup,
`WH010` decision, `WH011` on, `WH012` off plan, `WH013` light switched by hand.

## Tests

`tests/test_welcome_home.py` in the hass repo.
