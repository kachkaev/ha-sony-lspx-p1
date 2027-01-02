# How the integration fits together

What cannot be seen from any one file: which module does what, how a poll and a command travel through them, what keeps them from getting in each other's way, and where to start with a change. The reasons behind single decisions are in the modules' own comments, the projector's behaviour is in [protocol.md](protocol.md), and the rules to keep are in [AGENTS.md](../AGENTS.md).

## Layers

Everything is in `custom_components/sony_lspx_p1/`. Each layer imports only those below it (except for type checking); the coordinator also calls the background helpers, which `__init__.py` hands to it (the clock and the web settings always, before the first poll; the Weather poster's only when a weather entity is chosen in the options).

| Layer | Modules | Job |
| --- | --- | --- |
| Dashboard card | `frontend/sony-lspx-p1-card.js` | Runs in the browser. Knows only Home Assistant's entities and actions, nothing of the Python code |
| Entities and actions | `media_player.py`, `number.py`, `select.py`, `switch.py`, `button.py`, `sensor.py`, `time.py` on the bases in `entity.py`; `hdmi_standby.py` (a select that acts by itself); `services.py` | Show the coordinator's state, hand changes to it |
| Background helpers | `clock.py`, `weather.py`, `web_settings.py` | Keep the clock, the Weather poster and the settings behind the projector's HTTP API in step, between polls |
| Coordinator | `coordinator.py`, with `link_health.py` and `link_status.py` | One per projector. Polls, runs commands in order, follows start-ups and turns failures into Home Assistant errors. `link_health.py` keeps count of what the polls say of the link and decides on repair issues and on asking to pair again; `link_status.py` guesses why the projector cannot be reached |
| Client | `client.py`, with `errors.py`, `link_stats.py` (counters for diagnostics) and `bluez_agent.py` (pairing on Linux) | The Bluetooth link: connects when needed, sends one command at a time, disconnects when idle, pairs |
| Formats | `protocol.py`, `tunnel.py`, `web_api.py` | Bytes and JSON to values and back, with no Bluetooth of their own |

Beside the layers: `__init__.py` puts the parts together and serves the card, `config_flow.py` pairs with a client of its own (when pairing again, it first frees the link of the running one), `repairs.py` offers Restart for a stuck projector, and `diagnostics.py` collects what the others recorded (and reads the Weather poster's code from the projector). `const.py` and `redaction.py` (which takes Bluetooth addresses out of texts) serve several layers.

The formats and the client use no Home Assistant APIs, so the command-line tools (`tools/lspx_cli.py`, `tools/at_projector.py`) drive a projector with the same client.

There are three ways to the projector, all over Bluetooth and through the client:

- **Commands** (`client.command`): an opcode and a payload, for nearly everything.
- **The bonding service** (`client.bond_command`, and `client.read_controllers` for the list): the registered controllers ("Smartphones added"), removing, blocking or allowing one (`services.py`), and the restriction on adding more.
- **The tunnel** (`client.web_request`): an HTTP request in several Bluetooth steps, for the clock, the timers and the two poster settings, which have no command.

## A poll

1. Home Assistant's timer calls the coordinator every minute. Polls also follow a power or source change, a start-up that ends and a notification from the projector.
2. The coordinator looks up the projector's current Bluetooth device (the poll fails here if nothing hears it), calls `client.read_state()` and tells `link_health.py` how it went.
3. The client reads the power first, then sends the commands in `STATE_READS` (and those in `STATIC_READS`, until each has been read once), and last asks the bonding service for the restriction on adding smartphones and their list. In standby it skips what a sleeping main board cannot answer. A read the projector rejects leaves only its own field of `ProjectorState` unknown, with the reason in `errors`. The whole poll fails when the power cannot be read (a start-up allows for one rejected then), the link is lost, no reply comes or the projector no longer accepts Home Assistant; a failure of the bonding reads never fails it.
4. Back in the coordinator, a source chosen in standby is switched to if the projector is now up, and changes made by commands during the poll are applied to the result (below).
5. The clock and the web settings are told that a poll is done, and may start a background request while the link is still open. The Weather poster listens for updates like an entity does.
6. Home Assistant stores the new state and updates the entities if it changed. The client disconnects about two seconds after its last command.

Between polls the coordinator sends single reads in two cases: the HDMI status, 20 and 40 seconds after a poll, while HDMI shows and the HDMI status sensor is enabled; and what the projector shows, every 10 seconds while it starts up, until a poll follows.

Most entities are available while polls succeed and the field they show is known; some need more, as the sliders of the Custom picture modes need one of those modes chosen. A few stay available without the projector: [details.md](details.md#how-it-works) lists them.

## A change

Say someone moves the brightness slider on the card:

1. The card shows the new value at once and calls `number.set_value`. Related settings share a lane (`LANES`), which sends one change at a time, and of each setting only the latest value.
2. The number entity calls `coordinator.async_command(call, apply)`: `call` is the client method that sends the value, `apply` writes the result into a `ProjectorState`.
3. The client sends the command, reads the setting back and returns what the projector now says. If the projector is still starting up, the coordinator waits and tries again.
4. The coordinator runs `apply` on the current state and updates the entities, so the card sees the confirmed value without waiting for a poll. The link stays open for about 15 seconds, in case more changes follow.
5. If it failed, the coordinator raises a translated error, which the card shows.

`apply` can run **more than once**: on the current state, and on the result of each poll in flight, which may have read the old value. It must be safe to repeat and leave alone the fields that the command did not change.

Some changes have their own coordinator method because they take several commands or start the projector up: `async_set_power`, `async_select_source`, `async_reboot`, `async_set_weather`. The HTTP settings go through `WebSettingsCoordinator`, a second coordinator with its own state, which sends its requests through the main one.

## What waits for what

| Guard | Held for | So that |
| --- | --- | --- |
| `LSPXClient._lock` | One command (connecting, encrypting the link and a second try included), one tunnel request, one pairing attempt or a disconnect | Replies cannot be mixed up |
| `LSPXCoordinator._switching` | A source switch, a power change, Restart, a Weather update or a tunnel request | Another of these cannot land between its steps |
| `LSPXCoordinator._applied` (a log, not a lock) | While any poll is in flight | The poll cannot undo a command that finished meanwhile |

A poll holds neither lock throughout. It takes the client's lock again for every read, so a command from an entity waits for one read, not for all of them. A change of several commands (Auto off, set, read back) takes that lock for each, so a poll's reads can land between them. Such changes do not take `_switching` either.

While they wait for the projector to start up, a source switch made while it is on, a Weather update and a tunnel request let go of `_switching` between attempts. A power change, Restart and the switch to a source chosen in standby keep it.

`_switching` is taken before the client's lock, never the other way round, and it cannot be taken twice: code that already holds it must not call a coordinator method that takes it.

## Where to change things

**A setting read with a command**

1. `protocol.py`: the opcodes (`Op`), a decoder, a field of `ProjectorState`, and an entry with the same name in `STATE_READS`.
2. `client.py`: a setter that returns the value read back. `command()` does the rest: it takes the lock, connects, encrypts and plans the disconnect. A new kind of request gets the same from `_secured_link()`.
3. The platform module: an entity, in most platforms one more description in a table.
4. Names and icon: `translations/en.json` and the tables and `build()` in `tools/translations.py` (then run it; see the translations skill), and `icons.json`.
5. `tests/fake_projector.py`: the fake's answer, then a test (`loaded` in `tests/conftest.py` sets the integration up with the fake). `docs/protocol.md`: what is known, and whether a projector was seen doing it. The entity in [details.md](details.md#entities) and, in short, in the README's table.

**A setting behind the HTTP API:** the request in `web_api.py`, the setting in `web_settings.py` (`WebSettings`, `SETTINGS`, `READS`, a setter that goes through `_async_change`, and a line in `diagnostics()`), and an entity based on `LSPXWebEntity` (disabled by default unless it says otherwise). Only the settings of enabled entities are read.

**A control on the card:** add it to `KEYS` and to the card's markup, and update it in one of the `_refresh…(view)` methods, which `_refresh()` calls on every change. The card finds an entity by its device and `translation_key`, so renaming a translation key also changes the card. Change values through `_act()`, and put settings that affect each other in one lane (`LANES`). Words that Home Assistant does not translate go into `WORDS`, by hand in every language.

**A text:** see the translations skill. Every language file except English is generated.
