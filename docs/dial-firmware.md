# The dial on custom firmware

The integration works on a Home Assistant Voice Preview Edition left on its
stock firmware: voice, the dashboard and, after a double press, the volume
dial all tune it (see [setup.md](setup.md), step 8). Nothing here is needed.

Flashing the overlay in [`esphome/static-dial.yaml`](../esphome/static-dial.yaml)
gives the dial the full experience. This page says what changes, how to
install it, how to go back, and what has been tried.

**Status: checked by hand on the reference speaker on the 26.11.0 beta base,
2026-12-22.** The dial tuned with each station's name said and its LED lit,
round the whole dial, a held turn changed the volume with the volume shown,
and hold to tune, a timer and the mute switch behaved as on stock (see
[Tried so far](#tried-so-far)). The way back to stock over the network, and
the overlay put back after it, were tried the same day. The way back over USB
has not been.

## What changes

| | Stock firmware | With the overlay |
|---|---|---|
| Tuning by the dial | A double press, then turn within 8 s | Turn, whenever Static is playing on the speaker |
| Volume while Static plays | Turn | Hold the button and turn (or the other way round: see "hold to tune" below) |
| Volume the rest of the time | Turn | Turn, unchanged |
| The ring while tuning | The volume display, which jumps as the volume is moved and put back, and shows red if the volume touches 0 | One LED for the station the dial is on, for 3 s after the last click |
| A click | Read from a volume change, about 0.15 s later | Reported by the device itself |
| Firmware uploads over the network | Taken from anyone on it | Refused without your key |
| Firmware updates | Offered by the device | Rebuild and flash the overlay for each stock release |

Everything else is the stock firmware's own configuration, pulled from its
release tag and not edited: the wake word, the voice assistant, timers, the
mute switch, the button's presses and playback.

The overlay adds three entities to the device:

- **Static dial** (switch). On: a turn tunes. It is off whenever the device
  boots. The integration turns it on while Static plays on the speaker and off
  when it stops, for a speaker given its "Button press" entity on the
  Configure screen.
- **Static dial: hold to tune** (switch). On: a plain turn stays the volume
  and a turn with the button held tunes.
- **Static dial station** (number). The dial's place, 1 for the first station
  and 0 for none. The integration sets it; the ring lights that LED.

With "Static dial" on, a turn with the button held no longer changes the
group volume or the ring's colour, as it does on stock firmware. The ring
shows what that turn did, the volume or the station, where the stock ring
lights whole under a held button.

## What you give up

- The device's own firmware update entity, and Bluetooth set-up of Wi-Fi.
  The overlay is built from the stock configuration without the factory
  image's extras, and gets its Wi-Fi from a file at build time.
- Uploads without your key. If you lose the key, the device can only be
  flashed over USB.
- Stock updates as they come out. A new stock release needs the overlay's
  three pins moved to it (the release tag, the `voice_kit` commit and the
  ESPHome release), a compile, and a flash.

## Install

1. Copy `esphome/secrets.example.yaml` to `esphome/secrets.yaml` and fill in
   your Wi-Fi. The file is ignored by git. The device's radio is 2.4 GHz
   only: name a network it can join. The stock firmware's remembered Wi-Fi is
   not used, so a network it cannot join leaves the device off the network
   until it is flashed again over USB (step 3, with the device's USB port in
   place of its address).

   Make a key with `openssl rand -base64 32`, put it in the same file as
   `ota_encryption_key`, and keep a copy in your password manager. Once the
   overlay is on the device, firmware can only be sent over the network with
   this key. It is not the key Home Assistant uses to talk to the device, which
   stays as it is.
2. Compile, from the `esphome/` folder:
   `uvx esphome==2026.11.0b4 compile static-dial.yaml`
3. Flash. The first time, the device does not have your key yet, so send the
   image by itself, from the `esphome/` folder:
   `uvx esphome==2026.11.0b4 upload --file .esphome/build/home-assistant-voice/build/firmware.ota.bin --device <the device's address>`

   This one upload is not encrypted, and the image holds your Wi-Fi password
   and the key. On a network you do not trust, flash over USB instead:
   `uvx esphome==2026.11.0b4 upload static-dial.yaml --device <the USB port>`

   Every time after that, the key goes along by itself:
   `uvx esphome==2026.11.0b4 upload static-dial.yaml --device <the device's address>`

   Do the same first upload again if the device has been back on stock, or
   still runs an overlay built before the key was added.
4. In Home Assistant, the device shows "Static dial", "Static dial: hold to
   tune" and "Static dial station". If the integration's Configure screen
   already has the speaker's "Button press" entity, reload the integration.
5. Check that the key is needed: send the image by itself again, as in step 3.
   The device should refuse it, saying it "requires an encrypted OTA
   connection".

## Going back to stock

- **Over USB:** connect the device to a computer and use the stock firmware's
  own web installer at <https://esphome.github.io/home-assistant-voice-pe/>.
  This works whatever the device is running.
- **Over the network:** download `home-assistant-voice-esp32s3.ota.bin` from
  the stock release at
  <https://github.com/esphome/home-assistant-voice-pe/releases> and send it
  with `uvx esphome==2026.11.0b4 upload static-dial.yaml --device <address> --file <the image>`.
  Your key goes along from `secrets.yaml`. Stock firmware does not ask for a
  key, so from then on anyone on the network can send the device firmware again.

Then reload the integration: until then the double press does nothing. The
integration looks for the "Static dial" switch in Home Assistant's entity
registry when it loads. On the reference install (Core 2026.12.2) the three
"Static dial" entities left the registry by themselves when the device came
back on stock; if yours still show, remove them before the reload.

Tried on 2026-12-22, over the network to stock 26.9.0: the upload took 28 s,
and the device rejoined the Wi-Fi it remembered from its first set-up and kept
its name, its encryption key and its wake word. Putting the overlay back was
the upload in [Install](#install), step 3. The overlay had no key then. Check the volume after each flash:
the reference speaker came back from the second one at 0.74, having been at
0.10.

One thing to know before staying on stock 26.9.0 with Core 2026.12.2: on the
reference speaker, four of seven spoken requests kept listening for 4 to 12 s
and were then misheard, on a silent speaker as well as a playing one. Back on
the 26.11.0 base the next morning, twelve requests listened for 2 to 4 s and
eleven were understood. This happens before the integration is asked
anything, and the stock 26.11.0 beta itself was not tried.

## Tried so far

| What | Status |
|---|---|
| The overlay passes ESPHome 2026.6.0's config check | Done 2026-11-20 |
| The overlay compiles in full with ESPHome 2026.6.0 | Done 2026-11-20: 2,852,224 bytes, 35.1 % of flash, 21.6 % of RAM |
| The integration takes the overlay's clicks and sets the station number | Verified 2026-11-20 |
| The integration switches "Static dial" on and off with playback | Verified 2026-12-14: on while Static played, off about 15 s after a stop. Again 2026-12-22: the dial tuned while Static played and was the volume dial again about 20 s after a stop |
| Flashed on a device over the network, and over USB | Done 2026-11-20. The device kept its name and its encryption key, and Home Assistant found the three new entities |
| A plain turn tunes: each name said, one LED per station, the station stopped on loaded | Verified 2026-11-20 |
| On from the last station round to the first, by the dial and by "next Static station" | Verified 2026-11-20 |
| A held turn changes the volume and the ring shows the volume | Verified 2026-11-20 |
| Letting go of the button after a held turn, with Static playing, is not taken as a press: no click to stop Static, no long press | Verified 2026-12-22, letting go after about 2 s and after less than 1 s. Before 2026-12-14 the overlay let it through |
| The wake word and a spoken request | Verified 2026-11-20 |
| "Static dial: hold to tune", timers and the mute switch | Verified 2026-12-22 |
| Going back to stock over the network, and the overlay put back | Done 2026-12-22, to stock 26.9.0 and back (see [Going back to stock](#going-back-to-stock)) |
| Going back to stock by USB | Not yet |
| Rebased on the 26.11.0 beta (wake word audio for Home Assistant 2026.12's second opinion), built with ESPHome 2026.11.0b4 | Done 2026-12-11: 2,871,167 bytes, 35.3 % of flash, 43.0 % of RAM; `wake_word_audio` buffer 1500 ms in the config |
| 26.11.0 overlay flashed over the network | Done 2026-12-11. Name, key, wake word settings and the three dial entities kept; the new timer list entity appeared |
| The overlay with an upload key required, compiled in full | Done 2026-12-29: 2,871,147 bytes, 35.3 % of flash, 43.0 % of RAM |
| An upload with no key or a wrong one is refused, and one with the key is taken | Verified 2026-12-29 on a small ESPHome 2026.11.0b4 test build with the same setting, run on a computer |
| The overlay with an upload key, flashed over the network with the image sent by itself | Done 2026-12-29: 24 s, and the device was back with the same settings and volume. It then refused the same image sent again without the key, and took the key in ESPHome's own key check, which sends no firmware |
| The dial on the 26.11.0 overlay | Verified 2026-12-22: every station round the dial both ways, one click at a time and on a quick turn |

The overlay followed the stock firmware onto the **26.11.0 beta** on 2026-12-11. That beta is the
firmware Home Assistant 2026.12's Labs "Next-generation voice" needs. To go back to the stable base,
set the package ref to `26.9.0`, the voice_kit ref to `2644f4c794271d735d182ca7ebf899ed46164f4e`,
and build and upload with `esphome==2026.6.0`.

The 26.11.0 tag points to `c16a4d010f39b06e6b14ef9aea85e2f5f280e20a` (2026-11-13), and its
`.github/workflows/build.yml` builds with `esphome-version: 2026.11.0b4`. Its dial turns
(`on_clockwise`, `on_anticlockwise`) and `control_leds_center_button_touched` are the same as
26.9.0's, so the overlay's copies of them stand. Checked 2026-12-12.
