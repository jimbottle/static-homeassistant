# Contributing

Thanks for helping. This is an unofficial Home Assistant integration for
[Static Radio](https://staticradio.app). It is not made or supported by
Static, so please report problems here, as an issue on this repository, and
not to Static.

## Static's rules

Static's [developer guide](https://staticradio.app/developers) sets ground
rules for every player, and its agent prompt spells them out. Read it before
changing anything that talks to Static or to a show's host. Where this file
and the guide disagree, the guide wins: open an issue saying so. Every change
keeps these:

- From Static, request only `schedule-wear.json`, `/api/counts`, and the
  audio and art addresses the schedule lists, all with `GET`. No other Static
  host or path, including the presence and bulletin-slot endpoints in
  Static's own players: the guide asks players to stick to what it publishes.
- Stream each episode from the show's own host, requesting `audioUrl` itself
  every time, never the address it redirects to, so the show's stats count
  the play.
- Never write audio to disk, cache it, re-host it, or serve it to anyone but
  the tuned speaker. Test fixtures are schedule files and generated tones,
  never episode audio.
- Keep it live: no seeking, skipping, rewinding or choosing an episode. A
  resume tunes to the live moment.
- Play bulletins where they fall, for at most 30 s. Never skip, mute or
  replace one.
- Wherever now-playing is shown, show a link labeled "Support" to
  `supportUrl` beside the `episodeUrl` link, and never on a bulletin.
- Never time anything from `startOffsetSeconds`: it leaves out the 1.5 s gaps.
- Fetch the schedule at most every 15 minutes with `If-None-Match`, listener
  counts at most once a minute, and a show's feed at most once a day. The
  one exception: before a first schedule is in hand, a request that never
  reached Static (no network yet) is tried again after a minute.
- Every outbound request carries `User-Agent: HomeAssistant-Static/<version>`.
- "unofficial" stays in the README title and the integration's name, and
  Static is credited and linked.

`tests/test_ground_rules.py` and the stream tests check what can be checked.
To see every request the integration makes, set the logger
`custom_components.static_radio.requests` to `debug`.

If you build with a coding agent, give it the agent prompt in Static's guide.

## Setting up

```bash
uv sync                      # Python 3.14, pinned in .python-version and uv.lock
scripts/install-hooks.sh     # pre-commit and commit-msg hooks, once
scripts/verify.sh            # ruff, format, mypy strict, pytest
```

`scripts/verify.sh` is the same gate CI runs. If a test fails in a way that
makes no sense, check the interpreter first (`uv run python -V`).

Python 3.14 and Home Assistant Core 2026.12.2 are what this is built and
tested against, with Home Assistant's own `pytest-homeassistant` harness at
the same version. Use the standard library and what Home Assistant ships
(ffmpeg included); open an issue before adding any other dependency.

The stream tests run real ffmpeg on generated tones, so ffmpeg must be on
your path. ffmpeg and Python releases have behaved differently here. CI runs
on GitHub's `ubuntu-latest` runner with ffmpeg from its packages (in
November 2026 that was Ubuntu 26.04, ffmpeg 8.0 and Python 3.14.4), and Home
Assistant 2026.12.2 runs Python 3.14.10 with ffmpeg 8.1. Run stream changes
on those too, for example
`uv run --isolated --python 3.14.4 --only-group pure pytest tests/test_station_audio.py`,
or in an `ubuntu:26.04` container.

`tools/deploy-dev.sh` copies the integration to a development Home Assistant
over SSH (set `STATIC_HA_SSH`); it restarts nothing.

## How the code is laid out

- One job per file, named for the job. Each file opens with a plain-language
  comment saying what it does and why; a port of Static's reference code
  names the file it ports.
- Units go in constant names and the measurement in the comment (`GAP_MS`,
  `BULLETIN_CAP_MS`, `LEAD_MS`), matching Static's reference players.
- `tests/` runs offline. Tests that need the Home Assistant harness live in
  `tests/ha/`; the rest import nothing from Home Assistant, and
  `scripts/verify.sh` runs them a second time without it installed.
- Import the integration's modules as `custom_components.static_radio.<name>`,
  never through a second import root, so no file exists under two names.
- Text from another server gets a size limit before any pattern is matched
  against it (a feed is read to its first 256 KB).
- Make a new check fail once on purpose before relying on it.
- `spikes/` holds the measurement code behind
  [docs/measurements.md](docs/measurements.md). Nothing in it is used by the
  integration.
- Spoken replies are one sentence, end in a period, and never in a question
  mark. Sentence lists are prefixed `static_`.
- A station answers only to Static's own name for it, plus other spellings
  of the same spoken name and the name in Static's own listen address
  (`/listen/sheila`): no nicknames or synonyms. Every change of station is
  announced with the name as Static writes it (`tuner.py`).

## Scope

The first release covers voice, dashboard, button and (opt-in, custom
firmware) dial control of one station stream per speaker.
[FUTURE_IMPROVEMENTS.md](FUTURE_IMPROVEMENTS.md) lists what it leaves out and
why. Please open an issue before starting on one of those.

## Keep your home out of it

The repo is public. Keep anything specific to a home out of tracked files:
entity and device ids, addresses, host names and SSH aliases, recordings and
transcripts. Local settings go in untracked `.env.*` files, and measurement
output goes in `spikes/out/`; both are ignored.

## Sending a change

- Branch from `main` and open a pull request. Changes land squash-merged once
  CI is green.
- The pull request title becomes the commit subject, so it is a Conventional
  Commit: `type(scope): subject`, imperative, no trailing period, at most 60
  characters after the colon. Types: feat, fix, perf, refactor, style, docs,
  test, build, ci, chore, revert. Scopes: timeline, seek, api, stream, tuner,
  sensor, voice, dial, spike, docs, ci, deps, release.
- Say why in the body, with the measured number when there is one.
- CI runs the hooks and a secret scan, `scripts/verify.sh`, Home Assistant's
  hassfest, HACS's validation and a build of the release zip.
- `CHANGELOG.md` is generated from the commit subjects at release time; don't
  edit it or the version by hand.

## Releases

The maintainer cuts releases: `scripts/release.sh X.Y.Z` opens the release
pull request, and after it merges `scripts/release.sh tag X.Y.Z` tags it and
the release workflow attaches the zip. A version with a suffix, such as
`0.2.0-rc.1`, is published as a pre-release.
