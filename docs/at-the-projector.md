# At the projector

Set up the development environment first ([README, Development](../README.md#development)).

Some things can only be checked by someone looking at the projector. Still open are [#6](https://github.com/kachkaev/ha-sony-lspx-p1/issues/6) and, with a phone and Sony's app, [#41](https://github.com/kachkaev/ha-sony-lspx-p1/issues/41) and [#42](https://github.com/kachkaev/ha-sony-lspx-p1/issues/42); what was seen for [#1](https://github.com/kachkaev/ha-sony-lspx-p1/issues/1), [#2](https://github.com/kachkaev/ha-sony-lspx-p1/issues/2), [#4](https://github.com/kachkaev/ha-sony-lspx-p1/issues/4), [#5](https://github.com/kachkaev/ha-sony-lspx-p1/issues/5), [#9](https://github.com/kachkaev/ha-sony-lspx-p1/issues/9) and [#14](https://github.com/kachkaev/ha-sony-lspx-p1/issues/14) comes from one projector. `tools/at_projector.py` walks through those checks in one sitting of about 45 minutes, 70 with the optional steps; sittings with other projectors and firmware are welcome:

1. Once, register the computer with the projector (an entry "Home Assistant (dev)" under **Smartphones added**, next to the others). Use a computer other than the one Home Assistant runs on.

   ```bash
   .venv/bin/python tools/lspx_cli.py pair
   ```

   - Switch **Restrict adding smartphones** off in Sony's app first. Or, with it on, switch the projector on first: macOS asks for a passcode, and the projector shows it (six digits) on its picture; in standby it has none, and pairing fails after timeouts.
   - Close Sony's app on the phone (swipe it away): while it was open, `pair` once did not find the projector at all.
   - On macOS, a **Connection Request** window from the projector appears during pairing: click **Connect**. It goes away by itself after a few seconds; if it did, run `pair` again and be quicker.

2. In Home Assistant, free the projector's one Bluetooth connection: **Settings → Devices & services → Sony LSPX-P1 Projector**, ⋮ on the projector's entry → **Disable**. Close Sony's app on the phone.
3. From a terminal that may use Bluetooth, near the projector:

   ```bash
   .venv/bin/python tools/at_projector.py
   ```

4. Answer each question with its letter, optionally followed by a note (`y 11:20 on a 12-hour face`), then Enter; where it asks what the picture shows, type a few words instead. `s` skips a step, `q` ends the session. During a wait, Enter ends the wait early, and `s` and `q` work too.
5. Paste `.at-projector/<date-time>/shareable.md` (addresses and names left out) into the issues. `results.json`, `frames.jsonl` and `client.log` beside it have everything, unredacted; the folder is git-ignored.
6. Give the connection back: the same page in Home Assistant, the disabled entry → **Enable**.

In order: the Weather poster's pictures for codes 1–11, each shown by switching to Clock 1 and back to the Weather poster (#2), the clock over the Bluetooth tunnel, set 90 minutes back and returned (#1), the picture direction, notifications from the power button (#9), and the HDMI status while a source is plugged in and out (#14, needs an HDMI source). The first sitting (firmware 3.1.15) is written up in [docs/protocol.md](protocol.md). `--list` shows what each settles and how long it takes; `--step weather,clock` runs only some.

Then, over the Bluetooth tunnel: the initial mode and the slideshow interval (#6), timers of the session's own, made, watched and deleted (#5), and reads on HDMI and in standby. Three optional steps follow, skipped unless you type `y`: the smartphone detection switches (#42), and blocking, allowing and finally removing the computer's own entry (#4, #41), which you do in Home Assistant or Sony's app. Removing it is not undone: register the computer again afterwards.

Each step puts back the settings it changed, except that removal, the clock Sony's app sets when it opens and a timer the projector will not delete (it fires once at most), and the end of the session puts back the source and the power, also on the first Ctrl-C (a second one quits at once). Switching on after a long standby takes 45–100 s and a switch to or from HDMI about 17 s, which the session waits for. The session never changes the volume, never sends Restart, never pairs and only reads **Smartphones added**. Run it again to continue where it stopped; `--new` starts over. If it could not put something back (the link lost for good, or the terminal closed), it says how to by hand, and `--restore-only` tries again.
