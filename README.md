# Static Radio for Home Assistant

A Home Assistant integration for [Static Radio](https://staticradio.app), the live radio dial
made of podcasts. It is made by [@jimbottle](https://github.com/jimbottle), not by Static or
Home Assistant. Questions and problems go to
[this repo's issues](https://github.com/jimbottle/static-homeassistant/issues), not to Static.

**Status: 0.1.0 is the first release.** A tuned speaker gets its station live, and it has
been heard doing so on one Home Assistant Voice Preview Edition through Music Assistant.
Nothing here has been tried on other speakers.

## What works today

The integration:

- plays a station on a speaker you choose on the Configure screen, starting at the live
  moment every other listener is hearing. A speaker that is a Music Assistant player is
  asked through Music Assistant; any other media player is asked directly;
- tunes three ways: a station selector per speaker for a dashboard, a `static_radio.tune`
  action (by station name, by a step along the dial, or back to the last station), and
  voice intents for play, tune, next and previous;
- optionally turns a speaker's own volume dial into a tuning dial. Give a speaker its
  "Button press" entity on the Configure screen (a Voice Preview Edition on stock firmware
  has one) and a double press of its button makes each click of the dial one station along
  Static's dial, until 8 seconds pass with no click. The speaker says each station's name
  as the dial reaches it and loads the one you stop on. The volume is put back after each
  click, so expect a brief flicker of it. Left alone, the dial is the volume dial again.
  Optional custom firmware for the Voice Preview Edition makes this the full
  experience: no double press, and an LED on the ring for the station the dial
  is on (see [docs/dial-firmware.md](docs/dial-firmware.md); checked by hand on one
  device);
- says the station's name at the start of the stream, in your assistant's own voice, while
  the episode is fetched. This can be switched off, and is left out when you tune by voice
  because the assistant has just said it;
- tunes a speaker again if it drops off the network while playing and returns within ten
  minutes;
- adds a sensor for every station on Static's dial with the show that is on, the episode,
  a link to the episode's page, the show's **Support** link when it has one (never on a
  community bulletin) and the cover art;
- adds a listeners sensor per station with Static's live count. These start disabled, and
  Static is asked for counts only once you switch one on;
- lists the stations in the media browser, by name, each playable on a speaker and each
  opening to show what is on with its Episode and Support links;
- raises a repair notice if Static changes its schedule format.

[examples/now-playing-card.yaml](examples/now-playing-card.yaml) is a dashboard card that
shows every station with its Episode and Support links.

## Screenshots

These were taken on a test install of Home Assistant Core 2026.12.2 with nothing tuned.
What is on changes all day, so you will see other shows.

The example card, in the order the Static app shows its stations. Two of the shows on air had a Support link:

<img src="docs/images/now-playing-card.png" width="380"
  alt="The example card: each station's show and episode with an Episode link, and a Support link beside it for two shows">

A station in the media browser, with what is on and its Episode and Support links:

<img src="docs/images/media-browser-station.png" width="640"
  alt="The Weird station in the media browser: the show's cover art, the episode, a Play button, the episode page and the Support link">

A speaker's station selector, with the stations in the order the Static app shows them.
It reads "unknown" until the speaker is first tuned:

<img src="docs/images/station-selector.png" width="380"
  alt="A speaker's station selector open, listing News, Work, Learn, Weird, Nature, SHEILA B, Make, Sleep and Unite">

## Install

It needs Home Assistant 2026.12.2 or later, and installs through Home Assistant's
own Marketplace, which took the place of HACS:

1. Marketplace → **Add from a GitHub link** →
   `https://github.com/jimbottle/static-homeassistant`, type Integration.
   Marketplace asks you to connect a GitHub account for this. Then install
   **Static Radio** and restart Home Assistant. Without Marketplace, unpack the
   zip from the
   [latest release](https://github.com/jimbottle/static-homeassistant/releases/latest)
   into your Home Assistant configuration folder (it holds
   `custom_components/static_radio/`), then restart.
2. Settings → Devices & services → Add integration → **Static Radio**. It
   needs no account.
3. Open the integration's **Configure** screen and choose the speakers that can be tuned
   to Static, the phone a show's Support link is sent to (or none, to have it read out),
   and whether the station's name is spoken at the start of the stream.
4. The next screen sets each speaker's lead (see [Timing](#timing)). The default,
   1300 ms, was measured on a Voice Preview Edition through Music Assistant.
5. Optionally, the last screen gives a speaker its "Button press" entity, so that its
   volume dial tunes for a few seconds after a double press.
6. To play, pick a station in the speaker's station selector or in the media browser, or
   ask for it by voice (see [Voice](#voice)).

[docs/setup.md](docs/setup.md) lists every setup step with how to tell it worked and
whether it has been verified by hand.

Each speaker chosen gets a station selector, which you can put on a dashboard.

Home Assistant has to have an address on your home network (Settings → System → Network),
because the speaker fetches its stream from Home Assistant.

### Tested on

| | Version |
|---|---|
| Home Assistant Core | 2026.12.2 (Python 3.14.10, ffmpeg 8.1) |
| Music Assistant | 2.10.8 and 2.10.16 |
| Speaker | Home Assistant Voice Preview Edition: the dial overlay on the 26.11.0 beta (ESPHome 2026.11.0b4) for voice and the dial, and stock firmware 26.9.0 (ESPHome 2026.6.0) for the double-press dial |

The tests run against Core 2026.12.2. The listening tests behind
[docs/setup.md](docs/setup.md) and [docs/measurements.md](docs/measurements.md) were made
in November 2026 on Core 2026.7.2 and Music Assistant 2.10.8; the reference install has
run Core 2026.12.2 with Music Assistant 2.10.16 since December, and the dial and the
spoken requests were tried again by hand on that install on 2026-12-22. On stock firmware
26.9.0 with this Core release, spoken requests were slow to be heard out on the reference
speaker: see [docs/dial-firmware.md](docs/dial-firmware.md#going-back-to-stock).

Other speakers should work through Music Assistant or as plain media players, but none has
been tried.

## Voice

An English sentence file ships in the integration. It is not switched on for you: copy
`custom_components/static_radio/sentences/en.yaml` to `custom_sentences/en/static_radio.yaml`
in your configuration, then reload conversation (Developer tools → YAML) or restart.
The copy does not change when the integration does, so copy the file again after each
update.

Every sentence has the word "Static" in it. Spoken to a speaker, it understands:

- "play Static", and "play Static News" or "tune Static to Nature" for a station;
- "next Static station" and "previous Static station";
- "what's on Static";
- "what stations are on Static", which names them all, in the order the Static app shows them;
- "what's the Static support link", and "send me the Static support link", which goes to
  the phone chosen on the Configure screen.

Station names are Static's own and no others: no nicknames. The one short form is the
name in Static's own listen address, so "Static Sheila" is SHEILA B. No sentence names a speaker.
With one speaker chosen on the Configure screen, the music goes to it. With more than one,
it goes to the speaker you spoke to: the one that is the same device as the microphone, or
failing that the only one in the same area. "Next", "previous" and the questions also find
the one speaker that is playing Static. Give each voice device and its speaker the same
area in Home Assistant; otherwise playing or tuning by voice answers "I cannot tell which
speaker you mean, so give this voice device and its speaker the same area in Home
Assistant." This matters most through Music Assistant, whose player can be a separate
device from the microphone. It has been tried with one speaker only.

What it leaves alone, on purpose:

- anything without "Static" in it. "Next station", "play the news" and "play some jazz"
  stay with whatever your home already does with them;
- "play Static on the speaker". Home Assistant's own "play … on <speaker>" sentence takes
  that one, and searches your music for "static";
- stop, pause and resume. Your usual "stop" stops Static, and playing it again tunes to
  the live moment. There is no Static sentence for them because there is nothing to resume
  from: Static is live.

## How it keeps to Static's rules

It follows the ground rules in Static's [developer guide](https://staticradio.app/developers):

- Every episode is fetched from the show's own host, by its own address every time, by
  your own Home Assistant, as you listen. Nothing is written to disk, cached or re-hosted.
- A speaker is given at most a minute more than it has had time to play. A player keeps a
  few seconds in hand to play smoothly; nothing is fetched to be kept.
- It stays live. There is no seeking or skipping, and every connection starts at the live
  moment, so stopping and playing again lands on live. So does a pause: through Music
  Assistant a pause is a stop, and a speaker that holds the stream open through a pause
  and plays on from where it was is tuned again to the live moment two seconds later, as
  Static's own players drop what has fallen behind. Bulletins play where they fall, for
  at most 30 seconds.
- An episode that fails is tried again twice, then left until the next one starts on time.
  A try that played a minute or more before the host stopped does not count, because some
  hosts cut a long download every few minutes.
- From Static itself it asks for the schedule (`schedule-wear.json`), the listener counts
  (`/api/counts`, and only once you switch a listeners sensor on) and the bulletin audio the
  schedule lists. Cover art is shown by the address the schedule gives, so the browser
  showing a dashboard or the media browser loads it from Static. The other addresses
  Static's own players use are not part of the interface Static's guide publishes, and it
  calls none of them, so a speaker tuned through Home Assistant does not add to Static's
  listener counts.
- It asks Static for the schedule at most every 15 minutes and for listener counts at most
  once a minute, and a show's own feed at most once a day. Before it has a first schedule,
  a request that never reached Static, because the network was not up yet, is tried again
  after a minute.
- Every request Home Assistant makes for it names the integration and its version in its
  User-Agent (`HomeAssistant-Static/<version>`), and the schedule is asked for with
  `If-None-Match`, so an unchanged file costs a 304.
- Each show's Support link, when it has one, is shown beside the episode's link on the
  station sensors, the example card and the media browser. Asked what is on, the voice
  reply says the show has one; "what's the Static support link" reads it out or sends it
  to your phone. Bulletins have none.

To see every request it makes, set the logger `custom_components.static_radio.requests` to
`debug`: one line per request, with its host, path and User-Agent (never the query, which
can carry a signature).

Home Assistant decodes each episode and sends the speaker one continuous stream, because
the reference speaker cannot start a file partway through. The stream's address works only
from your home network and holds a long random key for each speaker.

## Timing

A speaker makes its first sound some time after it is handed a stream, so each speaker has
a lead on the Configure screen: how far ahead of live its stream starts. Measured on a
Voice Preview Edition, the delay was 1.33 s through Music Assistant (20 starts within
0.08 s of each other, and 0.04 s of drift over two hours) and about 0.3 s on its own
ESPHome player. The default lead is 1300 ms.

A stream opens with a little over three seconds the speaker can start on at once, then the
episode joins at the live moment. A show host that is slow to answer makes that opening
longer; it does not make the stream late.

A stream can still fall behind the clock: a speaker stops reading for a few seconds, or a
host sends an episode slower than it plays. Once it is more than 0.4 s behind, it leaves
out what is late and is live again, as Static's own
[Chumby](https://github.com/madewith-bestpractice/static-chumby) and
[Playdate](https://github.com/madewith-bestpractice/static-playdate) players do. Within
an episode it drops the late part. Where an episode ends it leaves out the silence between
episodes first, then as much of the shows that follow as it has to. A host slower than
playback is heard as silence. It never cuts a bulletin to catch up: a bulletin is played
from its start, late, and the time is made up after it. Only a slow host can still cost a
bulletin its first moments, as it can any episode.

The measurements are in [docs/measurements.md](docs/measurements.md).

## Development

```bash
uv sync                      # Python 3.14, pinned in .python-version and uv.lock
scripts/install-hooks.sh     # pre-commit and commit-msg hooks, once
scripts/verify.sh            # ruff, format, mypy strict, pytest
```

The tests run offline, against a saved copy of Static's schedule and Home Assistant
Core 2026.12.2. `tools/deploy-dev.sh` copies the integration to a development Home
Assistant over SSH; it names no host of its own and restarts nothing.

Changes land as squash-merged pull requests with Conventional Commit titles.
[CONTRIBUTING.md](CONTRIBUTING.md) has the rules from Static that every change keeps, and
how to set up and send a change.

## Releasing

Releases are `vX.Y.Z` tags cut with `scripts/release.sh`. Each has a changelog generated
from the commit history ([CHANGELOG.md](CHANGELOG.md)) and a zip of the integration, built
by `scripts/dist.sh`, attached to it.

## Reporting a problem

Open an issue at https://github.com/jimbottle/static-homeassistant/issues with your Home
Assistant version, the speaker, and the log lines from `custom_components.static_radio`.
Static does not make this integration: please report its problems here, not to them.

## License

MIT, see [LICENSE](LICENSE). The license covers this repo's code. It does not cover
Static's name, logo, schedule or the shows.

## Credit

Static Radio is made by the people at [staticradio.app](https://staticradio.app). The
stations, the schedule and the shows are theirs and the podcasters'. The integration's icon
is Static's star, used with their permission. Static's name and logo are theirs and are not
covered by this repo's license.
