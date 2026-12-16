# Shabbat Elevator Tracker

Know when the Shabbat elevator will reach your floor.

A Shabbat elevator runs a fixed, repeating route. This service listens to a microphone
near one floor (for example a doorbell camera's audio through Frigate/go2rtc), detects
the sound of the elevator stopping there, syncs a timing model of the route to it, and
predicts the next arrival at every floor. It also knows when Shabbat and Yom Tov start
and end (computed offline). You get the prediction through:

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

## A phone as the whole tracker (no server)

A spare Android phone with Chrome can be the tracker by itself: it listens with its own
microphone, runs the same Python code in the browser (Pyodide, WebAssembly) and shows the
prediction on its own screen. Nothing is sent anywhere, and after the first load it works
without the internet.

1. Open the generic site (below) on the phone, or `https://<your server>/?phone=1` (any copy of
   this server works: it only serves the code), and choose **Set up this phone**. HTTPS is needed
   for the microphone.
2. Enter the building: floors, route, the floor the phone is on, and the calendar location; or
   **Import** a config or a backup. A config is checked before it is saved: a mistake is listed
   and nothing changes. The elevator's sound is **not** assumed: the phone learns the cycle, the
   buzz's frequency band and its level from the first hour it hears the elevator run, and shows
   "learning" until then. (To skip that, give `detector.band_hz` from `calibrate`.)
3. Right after the first setup the page offers **Add to home screen**: an installed page opens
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

**Tuning without listening to the building.** The phone never keeps audio. For tuning on a PC:

- every learning attempt keeps its full `calibrate` report (cycle, the buzz's band, level,
  duration, similarity, route fit; the last 20 attempts);
- the config with the learned sound has what was learned written in as constants
  (`detector.band_hz`, thresholds, `cycle_seconds`, travel times). Import it, or use it on a
  server, and nothing is learned again;
- with `phone.feature_log: spectra` the phone also keeps the band levels it computed: 100 Hz
  bands up to 4 kHz, ten per second, for the last `feature_log_hours` (36 by default). That is
  enough to re-run the analysis, though not to play anything back;
- the full backup has all of it plus the event log. On the PC:
  `python -m shabbat_elevator_tracker calibrate --features elevator-backup-<date>.zip`
  analyses it like recordings (the zip's config is used unless `--config` is given).

**A quiet buzz.** A phone inside a flat hears the buzz through the door. Learning looks for the
cycle in the whole 0.3-4 kHz range and, if nothing repeats there, in the loudest single band; it
looks for the buzz among sounds 25 dB over the background and, if that finds too few, 20 and
then 15 dB. In tests a buzz 11 dB over the background in its own band is still learned. The
learning report says where it was found.

Other phone-only settings (`phone:` in the config): `learn_min_minutes` (60),
`learn_every_minutes` (30) and `min_cycle_seconds` (90).

**Limit:** if the elevator stops at the phone's floor twice per round (up and down), the
tracker follows one of the two sounds and may lock on the other; place the phone where only
one visit buzzes, or check the first Shabbat's event log.

A browser that has never reached its server (a first visit to a page without one, or a wrong
address) is asked, after 8 seconds, where the times should come from: a server address, or this
phone as the listener. A page with no server at all (the generic site) asks at once. A device
that has reached its server before, or has a floor chosen, is never asked: if its server drops
out (say during Shabbat) it only shows "server unreachable".

### Two sites

- **A building's own server** serves its page and its API together (`https://<your server>/`),
  always at the same version. Its residents use that address.
- **The generic site** (GitHub Pages, built by `.github/workflows/pages.yml`) is the same page
  with no default server, for a building whose phone is the listener, or for choosing any server:
  `https://<pages address>/?api=https://<your server>` opens it on that server and remembers it.
  It is deployed only from a version tag (`git tag v0.2.0 && git push --tags`) or by hand, and
  never from Friday 12:00 to Saturday night (Israel time; `tools/shabbat_guard.py`), because a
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
node --test tests/web/model.test.mjs     # web model vs Python fixture
sh tools/run-ha-tests.sh                 # Home Assistant tests (Docker)
```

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
