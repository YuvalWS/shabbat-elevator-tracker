# Shabbat Elevator Tracker

**[בעברית](README.he.md)**

Know when the Shabbat elevator will reach your floor.

A Shabbat elevator runs the same round again and again. A microphone near one floor hears
it stop there; from that the tracker knows where it is in its round and counts down to the
next arrival at every floor. It also knows when Shabbat and Yom Tov start and end.

## Get started: which setup is yours?

| | **On my phone, just for me** | **For the whole building** |
|---|---|---|
| Who sees the times | the phone that listens | every neighbour, on their own phone, a wall screen, Home Assistant |
| What you need | an Android phone with Chrome, and a charger | a computer that is always on (a Raspberry Pi, a NAS, Proxmox, or a VPS in the cloud) and a microphone near one floor (a doorbell camera's audio, or a microphone wired to the computer) |
| Installing | nothing: open a link | Docker or a Proxmox container |

### On my phone, just for me

1. On an Android phone, open **<https://yuvalws.github.io/shabbat-elevator-tracker/>** in Chrome,
   choose **Listen on this phone** and allow the microphone. That is all: it is listening, with
   nothing to fill in.
2. It then offers to **finish the setup**, about a minute, all optional: **your city**
   (candle-lighting and havdalah times), **your building** (the floors, the one the phone is on,
   where the Shabbat elevator stops, and floors where it waits longer) and **Add to home screen**
   (the app then opens full screen, straight into the tracker). Or **Skip for now**: the phone
   button at the top has the same screens.
3. Before Shabbat, put the phone near your front door, **plugged in**, with the app open and the
   screen on. Nothing to tap on Shabbat: it learns the elevator's sound by itself during the first
   hour the Shabbat elevator runs (the screen shows how far it got), then counts down to the
   moment the elevator leaves your floor. On the next Shabbat it already knows.

Moving to a new phone, or have a backup? Choose **I have a settings file** instead.

<table>
  <tr>
    <td align="center"><img src="docs/screenshots/phone-setup-1-choose-en.png" alt="The first visit asks where the times come from: listen on this phone, or a tracker server" width="160"><br>1. Listen on this phone</td>
    <td align="center"><img src="docs/screenshots/phone-setup-2-listening-en.png" alt="The phone is listening; it offers to finish the setup or skip it" width="160"><br>2. Listening, finish the setup?</td>
    <td align="center"><img src="docs/screenshots/phone-setup-3-building-en.png" alt="The building wizard: where the Shabbat elevator stops, with the round shown" width="160"><br>3. Your building (optional)</td>
    <td align="center"><img src="docs/screenshots/phone-setup-4-shabbat-en.png" alt="On Shabbat the screen only shows how far the learning got, with nothing to tap" width="160"><br>4. On Shabbat: learning</td>
    <td align="center"><img src="docs/screenshots/phone-setup-5-countdown-en.png" alt="The countdown to the elevator reaching your floor, with the route" width="160"><br>5. The countdown</td>
  </tr>
</table>

Everything else is optional:

- **The building's floors and the elevator's route** (*Finish setup* when it starts listening, or
  *Floors and route* in the phone settings). Without them you see when the elevator leaves your
  floor (a few seconds early, so you are there in time), but not where it is now or when it
  reaches other floors. If the elevator stops at your floor twice in each round (up and again
  down), you see only one of the two; set up the building to see both.
- **The city.** Without it no candle-lighting or havdalah times are shown, and the phone expects
  the elevator from half an hour before Shabbat starts in Tel Aviv until half an hour after it ends.

You don't need to know anything about the elevator's sound or timing. The phone keeps no audio and
sends nothing anywhere. More in [The phone in detail](#the-phone-in-detail).

### For the whole building

One computer listens for everyone; the neighbours just open a link.

1. **A microphone near one floor.** A doorbell camera's audio (through Frigate or go2rtc), or a
   microphone wired to the computer if the computer is in the building.
2. **The tracker on a computer that is always on:** [Docker](#quick-start-docker), or a
   [Proxmox container](docs/proxmox.md). A VPS in the cloud works too, if it can reach the
   microphone's stream over the internet.
3. **Tune it to your building:** record one night, let it find the elevator's sound, and
   check it ([Setting up a new building](#setting-up-a-new-building)).
4. **Share it with the neighbours** through a Cloudflare Tunnel
   ([guide](docs/proxmox.md#6-access-from-outside-cloudflare-tunnel), [settings](#public-exposure)).
   Each neighbour opens the link, picks a floor, and can add it to the home screen.
5. Optional: a [wall screen](#keeping-the-screen-on) in the lobby, and
   [Home Assistant](#home-assistant).

## What you get

The prediction comes through:

- a thin web client: phone to wall screen, light/dark, English/Hebrew/French, keeps the
  screen on, countdown and arrival time, elevator shaft illustration on large screens;
- an HTTP API with a push stream (Server-Sent Events);
- a Home Assistant integration (in this repository, HACS-compatible).

It is one small Python process (≈ 50 MB RAM, ~1–2 % of a core) and runs in Docker
(amd64/arm64) or an LXC container (Proxmox helper script included).

## Screenshots

A wall screen or tablet gets the elevator shaft next to the countdown:

![Web client on a wall screen: countdown to floor 3, the route, Shabbat times and the elevator shaft](docs/screenshots/web-wall-en.png)

On a phone, in any of the three languages and in light or dark:

<p>
  <img src="docs/screenshots/web-phone-en.png" alt="Web client on a phone, English, light theme" width="300">
  &nbsp;
  <img src="docs/screenshots/web-phone-he.png" alt="Web client on a phone, Hebrew, dark theme" width="300">
</p>

The Home Assistant dashboard from the [integration's README](custom_components/shabbat_elevator_tracker/README.md):

![Home Assistant dashboard: next arrival at my floor, sync state, the Shabbat window, the elevator running and the sensor](docs/screenshots/ha-dashboard.png)

All screenshots show the example building from `config.example.yaml`.

## How it works

1. **Listen.** ffmpeg reads the audio stream (RTSP, HTTP, ALSA or a file).
2. **Detect.** Every 0.1 s the sound is split into 100 Hz bands and compared with the
   rolling background. A loud event in the configured band is a *candidate* stop.
3. **Sync.** A candidate is trusted only when it fits the rhythm: either it lands where
   the current lock expects the next stop (± 8 s), or two candidates one to three cycles
   apart confirm each other and sound alike. Random loud sounds (doors, people) don't
   repeat every 6 min 44 s, so they don't sync. After three missed stops the elevator
   is considered paused (the night pause), and a new confirmed pair re-locks it.
4. **Predict.** The route model (stop times, travel times, scaled to the measured cycle)
   gives every floor's arrival relative to the anchor stop. Clients compute countdowns
   locally; the server only pushes when something changes.
5. **Calendar.** Candle lighting and havdalah come from [hdate](https://github.com/py-libhdate/py-libhdate)
   (the library Home Assistant's Jewish Calendar uses), offline. Outside the Shabbat
   window the tracker is *idle*, but it still locks if it hears the elevator.

## Quick start (Docker)

```bash
mkdir -p config && cp config.example.yaml config/config.yaml   # then edit it
docker compose up -d
```

Open `http://<host>:8080/`. Set at least `audio.source` (or `SET_AUDIO_SOURCE`) and the
building's floors, route and anchor floor. See [docs/proxmox.md](docs/proxmox.md) for
an LXC container on Proxmox.

### Stream credentials

The web UI and API have no password, but the audio source can. Credentials are read only
from environment variables, never from the config file, and never logged:

| `audio.auth.type` | Environment | Use |
|---|---|---|
| `basic` | `SET_STREAM_USERNAME`, `SET_STREAM_PASSWORD` | go2rtc / Frigate RTSP restream with `rtsp: username/password` (recommended), or HTTP Basic |
| `bearer` | `SET_STREAM_TOKEN` | HTTP(S) streams with a bearer token |
| `header` | `SET_STREAM_HEADERS` | any extra HTTP headers |
| `frigate` | `SET_STREAM_USERNAME`, `SET_STREAM_PASSWORD` + `audio.auth.login_url` | logs in to Frigate's authenticated port (8971) and sends the session cookie |

`${VAR}` inside `audio.source` is also expanded from the environment.

## Setting up a new building

1. **Record** a day of audio (night-only recordings avoid capturing conversations):
   ```bash
   shabbat-elevator-tracker record --output recordings --hours 22:30-06:30
   ```
2. **Calibrate**: finds the cycle, the anchor sound's band and level, pauses, and fits
   the travel times from the faint sounds of the other floors:
   ```bash
   shabbat-elevator-tracker -c config.yaml calibrate recordings
   ```
   It prints a report and writes `calibration.yaml` with suggested values. Dwell times
   come from your config (audio can't separate dwell from travel); observe them once.
   The sound the microphone hears is the buzz that warns the doors are about to close, not
   the arrival: set `anchor.sound_before_doors_close_seconds` (about 1) so predictions are
   for the arrival.
3. **Check** the config against the recordings:
   ```bash
   shabbat-elevator-tracker -c config.yaml replay recordings
   ```

Recordings are private: keep them out of version control (this repository refuses to
push audio files; enable the hook with `git config core.hooksPath tools/git-hooks`).

## The phone in detail

A spare Android phone with Chrome can be the tracker by itself: it listens with its own
microphone, runs the same Python code in the browser (Pyodide, WebAssembly) and shows the
prediction on its own screen. Nothing is sent anywhere, and after the first load it works
without the internet.

1. Open the generic site, <https://yuvalws.github.io/shabbat-elevator-tracker/>, on the phone, or `https://<your server>/?phone=1` (any copy of
   this server works: it only serves the code), and choose **Listen on this phone**; or
   **I have a settings file** to start from a config or a backup. HTTPS is needed for the
   microphone.
2. It listens at once, with no settings. The elevator's sound is **not** assumed: the phone learns
   the cycle, the buzz's frequency band and its level from the first hour it hears the elevator
   run, and shows its progress on the screen until then. (To skip that, give `detector.band_hz`
   from `calibrate`.) Then, never during Shabbat, it offers to finish the setup or skip it: the
   city, the building wizard (floors, the phone's floor, the stop order from the usual Shabbat
   patterns or tapped in by hand, and longer stops) and the home screen. The progress is shown
   only while the Shabbat elevator runs, with nothing to tap. The same screens are in the phone
   settings, with *Edit as text* for the whole config (YAML) with every key the
   tracker reads. A config is checked before it is saved: a mistake is shown and nothing changes.
3. **Add to home screen** (the last setup step, or the phone settings): an installed page opens
   full screen, starts its audio again after a reload without a tap, and the browser keeps its
   storage.
4. Leave it plugged in with the screen on (it keeps the screen awake itself), automatic
   updates off, and battery optimisation off for Chrome. If it runs on its battery for 3 minutes,
   the page says so until it is plugged in again (the warning can be closed; the amber chip stays) (Chrome tells a page
   whether the phone is charging, without asking for a permission). If the tab is closed or Android kills
   it, nothing restarts it, so test one full Shabbat before relying on it. The phone listens only
   while the app is in front with the screen on: in the background Android gives it silence, so
   the app closes the microphone there (no battery spent if it is left open after Shabbat) and
   opens it again when it is back in front.

If the microphone is refused, or stops, a red banner says the phone is not listening and how to
fix it: *Try again* asks once more (after a closed question), or the steps in Chrome's site
settings (after "Never allow"); once allowed there, listening starts by itself.

In phone mode the header shows what the phone is doing ("Listening", "Learning 34/60 min",
"Microphone off"; amber or red when it needs help). Tapping it opens the phone panel (also in
Settings): status with a level meter, the elevator sound (learning progress, or what was
learned), the building, the files, and *Stop using this phone as the listener*. It follows the
page's language, Hebrew included.

**Files.** Each one can be exported to the phone's Downloads, and most can be imported back
(each import is checked; a file that does not fit is refused and nothing changes):

| File | Export | Import |
|---|---|---|
| Building config (`elevator-config.yaml`) | yes | yes |
| Learned sound (`learned-sound.json`: cycle, band, threshold) | yes | yes, no learning again |
| Config with the learned sound (`learned-config.yaml`) | yes | as the building config |
| Event log (`.jsonl`, two weeks) | yes | no |
| Full backup (`.zip`: all of the above, the learning reports and band features) | yes | yes |

Settings never travel in the URL: only `?phone=1` and `?api=` do.

**Tuning without listening to the building.** The phone never keeps audio (except a raw recording
someone starts by hand, below). For tuning on a PC:

- every learning attempt keeps its full `calibrate` report (cycle, the buzz's band, level,
  duration, similarity, route fit; the last 20 attempts);
- the config with the learned sound has what was learned written in as constants
  (`detector.band_hz`, thresholds, `cycle_seconds`, travel times). Import it, or use it on a
  server, and nothing is learned again;
- with `phone.feature_log: spectra` the phone also keeps the band levels it computed: 100 Hz
  bands up to 4 kHz, ten per second, for the last `feature_log_hours` (36 by default). That is
  enough to re-run the analysis, though not to play anything back;
- **Keep Shabbat's sound data for testing** (📱 → *Advanced*, or a link with `&testdata=1`, e.g.
  `https://yuvalws.github.io/shabbat-elevator-tracker/?phone=1&testdata=1`, which sets it up
  for whoever opens it) keeps the same band levels, but only while the Shabbat elevator runs.
  Each Shabbat replaces the previous one, and it stops at 150 MB. It is never sent: after
  Shabbat the phone offers, once, to save the file (`elevator-test-data-<date>.zip`: the band
  levels, the learning reports and the event log, with the config minus the building's name
  and coordinates). Speech cannot be heard from it, which makes it a way to collect test data
  from other homes without recordings;
- the full backup has all of it plus the event log. On the PC:
  `python -m shabbat_elevator_tracker calibrate --features elevator-backup-<date>.zip`
  analyses it like recordings (the zip's config is used unless `--config` is given).

**A raw recording, for testing on other buildings.** A link with `&rawaudio=1`, e.g.
`https://yuvalws.github.io/shabbat-elevator-tracker/?phone=1&rawaudio=1`, adds *Raw recording* to
📱 → *Advanced* (`&rawaudio=0` hides it again). It is real audio, **conversations included**, so it
never starts by itself, asks first, and the header says "Recording" while it is on; get the
household's consent. It is the sound exactly as the tracker gets it, which a recorder app does not
promise (many suppress steady noise, such as a buzz).

- It is written as 10-minute 16 kHz WAVs (about 115 MB an hour), flushed every 5 seconds, by a
  worker separate from the tracker. A crash or an empty battery loses seconds, not the recording,
  and after a reload it goes on in a new file.
- As with all of phone mode, the page must stay in front: in the background Android gives it silence.
- With the app open twice (installed, and in a browser tab) only one of them records; the other says
  so and takes over if the first closes. *Stop* in either stops both.
- It stops after 30 hours, or when the phone is almost out of storage, and keeps what it has.
- *Save the recording* downloads it as zips of up to 1 GB, and works while it records. Unpack them
  all into one folder on the PC and run `calibrate <folder>` or `replay <folder>`. Then delete it
  from the phone in the same place.

**A quiet buzz.** A phone inside a flat hears the buzz through the door. Learning looks for the
cycle in the whole 0.3-4 kHz range and, if nothing repeats there, in the loudest single band; it
looks for the buzz among sounds 25 dB over the background and, if that finds too few, 20 and
then 15 dB. In tests a buzz 11 dB over the background in its own band is still learned. The
learning report says where it was found. If nothing is loud enough, it looks for a sound only by
its repetition: something that comes back at the same moment of every round, even if no single
time stands out. That takes 8 rounds or more (an hour or two; longer in a noisy home). If the buzz
is as faint as the changes in the room, the phone goes on learning: move it closer to the door.

**Moved after learning.** What was learned stays: the next Shabbat the phone only needs a buzz
or two to know where the elevator is. If the phone is then put somewhere the buzz is much
quieter, it may not hear it at all. Inside the elevator window, after an hour with nothing heard,
the phone analyses that hour again and takes the new loudness and band, but only if it finds the
same cycle it learned (so it is the same elevator, not a new noise). After the Shabbat it first
learns in, and after such a change, the phone offers once to save a backup of what it learned.

**Only your floor.** With no floors and route, the phone counts down to the moment the elevator
leaves its floor: the buzz it hears comes about a second before the doors close, and the countdown
ends `phone.leave_buffer_seconds` (5) earlier, so you are at the door in time. **No city:** the
Shabbat window comes from Tel Aviv's times, widened by half an hour on both sides to cover the rest
of the country, and no exact time is shown.

Other phone-only settings (`phone:` in the config): `learn_min_minutes` (60),
`learn_every_minutes` (30), `min_cycle_seconds` (90) and `leave_buffer_seconds` (5).

**Limit:** if the elevator stops at the phone's floor twice per round (up and down), the
tracker follows one of the two sounds and may lock on the other; place the phone where only
one visit buzzes, or check the first Shabbat's event log.

A browser that has never reached its server (a first visit to a page without one, or a wrong
address) is asked, after 8 seconds, where the times should come from: this phone as the listener,
or a server address. A page with no server at all (the generic site) asks at once. A device
that has reached its server before, or has a floor chosen, is never asked: if its server drops
out (say during Shabbat) it only shows "server unreachable".

### Two sites

- **A building's own server** serves its page and its API together (`https://<your server>/`),
  always at the same version. Its residents use that address.
- **The generic site** (GitHub Pages, built by `.github/workflows/pages.yml`) is the same page
  with no default server, for a building whose phone is the listener, or for choosing any server:
  `https://yuvalws.github.io/shabbat-elevator-tracker/?api=https://<your server>` opens it on that server and remembers it.
  It is deployed on every push to `main` (or by hand), after the tests. Each push to `dev` also
  deploys a test build beside it, at `https://yuvalws.github.io/shabbat-elevator-tracker/dev/`
  (its footer says *dev build*; on a phone it keeps its own settings, apart from the main
  site's). Neither is deployed from Friday 12:00 to Saturday 21:00 (Israel time; `tools/shabbat_guard.py`), because a
  phone that restarts during Shabbat loads the site's files again. To enable it: repository
  *Settings → Pages → Source: GitHub Actions*; a custom domain is set there too (not in a
  `CNAME` file). `python tools/build_site.py _site` builds it locally.

## Keeping the screen on

The web client keeps the screen awake while it is open:

- over **HTTPS** (e.g. a Cloudflare Tunnel) or on `localhost` it uses the Screen Wake
  Lock API, supported by all current browsers;
- on plain **http://** in the local network browsers don't allow Wake Lock, so it plays a
  tiny invisible looping video after the first tap, which works on most phones but is
  less reliable (battery savers may still dim the screen).

Settings has a switch for it (on by default). The video fallback can be turned off under
*Advanced*, where the mode in use is shown. For a wall tablet, HTTPS is the reliable option.

## Public exposure

For access from outside (e.g. Cloudflare Tunnel), set `server.expose_debug: false` and
keep `server.allow_manual_sync: false`; everything left is read-only. The web client can
also be hosted elsewhere and pointed at the API (`?api=https://…` or Settings).

**Stats.** Visits are counted per day by browser and system (no IP addresses or per-client records;
`clients.json` in the data directory). Turn it off with `server.count_clients: false`.

## Home Assistant

Install `custom_components/shabbat_elevator_tracker` (HACS custom repository, or copy
the folder), then *Settings → Devices & services → Add integration → Shabbat Elevator
Tracker* and enter the server URL. It uses push (SSE) and falls back to polling.

Entities: next arrival at your floor (chosen in the setup form, changed under
*Configure*), last sync, sync state, cycle length, audio stream, elevator running, Shabbat window, car
position. The [integration README](custom_components/shabbat_elevator_tracker/README.md)
has the entity list, a ready dashboard, an automation example, and a local Home
Assistant in Docker to try it.

## API

`GET /api/v1/state` returns everything a client needs; `GET /api/v1/stream` pushes it
(SSE). See [docs/api.md](docs/api.md).

## Health check

A scheduled cloud routine can check the service every Friday through a read-only, token-protected
report (`docs/api.md`, "Admin report"). The instructions it follows are in `ops/`. The report
holds no addresses, names, paths or versions. It stays off (404) until `SET_ADMIN_TOKEN` is set.

## Development

```bash
pip install -e ".[dev]"
pytest                                   # unit, synthetic audio, server, ingest
node --test tests/web/*.test.mjs         # web model vs Python fixture, wizard routes
node tools/browser_smoke.mjs             # phone page in desktop Chrome (headless, fake mic)
sh tools/run-ha-tests.sh                 # Home Assistant tests (Docker)
```

Work goes to the `dev` branch, where CI runs the tests. `main` is what is live: a push to it
deploys the generic site, and a building's server updates from it. Merge `dev` into `main` only
once it is tested.

Tests on real recordings run when `test-data/` exists locally (it is git-ignored and
never pushed). For a live-looking demo from recordings:
`SET_DEV_CLOCK_SPEED=10` with `audio.source: "loop:<dir>"` plays them 10× faster. In
Docker, `docker compose -f docker-compose.dev.yml up --build loop` does that and serves the
web client on <http://localhost:8099>; add `homeassistant` for a local Home Assistant
(see the integration README). A git-ignored `.env` can set `TRACKER_CONFIG=./config.yaml`
(your own building) and `LOOP_SPEED=1` (real time, needed for Home Assistant).

Design and decisions: [docs/DESIGN.md](docs/DESIGN.md).

## Acknowledgements

The idea of detecting a Shabbat elevator by sound at one floor and extrapolating its
fixed route comes from **[udid/shabat_elevator](https://github.com/udid/shabat_elevator)**.
This project is an independent implementation aimed at being generic and easy to deploy.

## License

GPL-3.0-or-later — see [LICENSE](LICENSE). Copyright (c) 2026 Yuval Weiss.
