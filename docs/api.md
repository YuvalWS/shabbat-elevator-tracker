# HTTP API (v1)

Base path `/api/v1`. JSON, UTF-8, no authentication. Timestamps are ISO-8601 UTC strings
(`"2026-11-07T14:32:10.123Z"`) with `_ms` epoch-millisecond twins where clients compute
with them. CORS follows `server.cors_origins`. Additive changes keep `api_version: 1`.

## `GET /state`

Everything a client needs. Clients compute positions and countdowns themselves from
`timeline` (+ `server_time_ms` and `clock_rate` for clock offset), so the server only
needs to push when something changes.

```json
{
  "api_version": 1, "version": "0.1.0", "instance_id": "6f1c…",
  "server_time": "2026-11-07T11:16:40.000Z", "server_time_ms": 1794061000000, "clock_rate": 1.0,
  "building": {"name": "Example building", "floors": ["G", "1", "…", "12"], "default_floor": null},
  "stream": {"state": "connected", "since": "…", "last_audio_at": "…", "last_audio_at_ms": 0,
             "reconnects_total": 0, "level_dbfs": -63.4, "last_error": null},
  "sync": {"state": "locked", "last_sync_at": "…", "last_sync_at_ms": 0, "anchor_floor": "3",
           "missed": 0, "source": "audio", "paused_since": null,
           "pending": 0, "syncs_total": 12, "next_expected_at": "…"},
  "cycle": {"seconds": 404.45, "configured_seconds": 404.4, "adaptive": true},
  "timeline": {
    "anchor_time_ms": 1794060800000, "cycle_seconds": 404.45,
    "stops": [{"floor": "3", "visit": 0, "arrive": 0.0, "door_open": 2.5, "door_close": 7.5, "depart": 10.0}],
    "moves": [{"from": "3", "to": "1", "direction": "down", "start": 10.0, "end": 27.7}]
  },
  "prediction": {
    "valid": true, "reason": null, "degraded": null,
    "position": {"kind": "move", "from": "4", "to": "6", "direction": "up", "floor_pos": 4.37, "phase": 170.2},
    "next_arrivals": {"G": {"arrive_at": "…", "arrive_at_ms": 0, "depart_at": "…", "depart_at_ms": 0, "here_now": false}}
  },
  "calendar": {
    "enabled": true,
    "now": {"in_rest_span": true, "issur_melacha": true, "in_elevator_window": true},
    "current_span": {"start": "…", "end": "…", "start_ms": 0, "end_ms": 0,
                     "window_start": "…", "window_end": "…",
                     "days": [{"date": "2026-11-07", "ids": ["shabbat"]}]},
    "next_span": {"…": "…"},
    "parsha_ids": ["chayei_sara"], "today_ids": ["shabbat"],
    "hebrew_date": {"day": 27, "month_id": "marcheshvan", "year": 5787, "day_he": "…", "year_he": "…"},
    "timezone": "Asia/Jerusalem"
  },
  "debug_enabled": true
}
```

- `sync.state`: `idle` (outside the expected Shabbat window), `searching`, `provisional`
  (one candidate heard, waiting for confirmation), `locked`, `paused` (expected stops
  missed: the elevator stopped).
- `prediction.reason` when not valid: `no_sync`, `elevator_paused`, `stale`, `outside_shabbat`.
- `prediction.degraded`: `audio_lost` while the stream is down but the last sync is fresh;
  `approximate` while locked but the last `sync.warn_after_missed` (3) stops were not heard
  (the times are a guess; the page says when the elevator was last heard);
  `unconfirmed` after a quick lock from a single stop, until the next stop is heard on time.
- `sync.confirmed`: `false` during that unconfirmed quick lock, `null` when not locked.
- Timeline offsets are seconds after the anchor floor's arrival; floor `t` arrival times
  repeat every `cycle_seconds` from `anchor_time_ms`.
- `calendar.*_ids` are ids (parsha, holiday, month); clients translate them.
- With `server.expose_debug: false`, `stream.level_dbfs`, `stream.last_error`,
  `sync.pending`, `sync.syncs_total` and `sync.next_expected_at` are omitted.

## `GET /stream`

Server-Sent Events. `event: state` with the full `/state` body on connect and on every
change (sync, state transition, stream status, calendar flags); `event: ping` every 15 s;
`retry: 5000`.

## Other endpoints

A phone in phone mode (`/?phone=1`) answers the same `/state`, `/calendar`, `/events`, `/config/public`, `/debug` and `/floors/{floor}` inside the page (`embedded.Phone.get`), with an extra `phone` object in the state (learning progress, what was learned).

| Method / path | Returns |
|---|---|
| `GET /floors/{floor}` | `{floor, valid, reason, next_arrive_at, next_depart_at, here_now, here_until, seconds_until, on_route}`; 404 for an unknown floor |
| `GET /health` | `{ok, version, api_version, instance_id, stream: {state}, sync: {state}}` |
| `GET /calendar?days=30` | `{enabled, spans: [...]}`: rest spans and expected elevator windows |
| `GET /events?limit=100` | `{events: [...]}`: recent events, newest first (transitions, syncs, misses, pauses, stream changes; candidates only with debug) |
| `GET /config/public` | building, route and timing model, calendar rules (never the audio source or the location) |
| `GET /debug` | detector score, background, recent candidates, pending, cycle history, ffmpeg stderr tail (404 when `expose_debug: false`) |
| `GET /phone/tracker.zip` | the Python code a phone runs in the browser (phone mode): this package without the server parts, plus the calendar's pure-Python libraries. `ETag`, `no-cache` |
| `POST /sync` | manual sync `{"floor": "3", "event": "arrive"|"depart", "at": <epoch ms, default now>}` (404 unless `allow_manual_sync: true`) |

## Admin report (for the scheduled check)

`GET /api/v1/admin/report?weeks=2` (1 to 4) with `Authorization: Bearer <token>` answers a
health digest as JSON, `Cache-Control: no-store`, no CORS headers. The token is read from the
environment only (`SET_ADMIN_TOKEN`, 32+ characters; `SET_ADMIN_TOKEN_NEXT` accepts a second one
while rotating). Without a valid token, or when `admin.enabled` is false, or when no token is set,
the answer is a plain `404`, and the route does not announce itself. A wrong guess costs half a
second and one rate-limited warning in the log.

The digest is built from a fixed list of fields and contains **no** addresses, host names, URLs,
paths, versions, building name or camera details:

| Key | Content |
|---|---|
| `now` | server time, uptime, process starts in the last 14 days |
| `audio` | stream state, seconds since the last audio, times lost and longest gap (14 days) |
| `tracker` | sync state, misses in a row, prediction validity/reason/degraded, cycle |
| `calendar` | in-window now, the next two rest spans and elevator windows |
| `config_effective` | an allow-listed set of tuning values (see `CONFIG_KEYS` in `report.py`) |
| `weeks[]` | per Shabbat window: minutes to first lock, locks, syncs, timing error (median, spread, max), misses, misses with a loud sound nearby, pauses (expected-off or not), candidates on the expected beat that were not accepted, minutes not locked, stream losses, restarts |
| `clients` | the aggregate visit counts (today and the last days) |
| `disk` | free percent of the data directory, number and size of clips |
| `logs` | the last 200 warning lines and sync decisions, scrubbed (`redact.py`); lines that still looked unsafe are dropped and counted |

`detail=1` adds `detail_last_window`: for the latest elevator window the state changes, locks, pauses, sync errors, every missed slot (with the loudest sound, the background and the candidates nearby), the candidates that were neither syncs nor duplicates, the stream changes and the names of the saved clips (numbers, times and file names only).

`ops/friday-check.md` (Friday noon) and `ops/shabbat-summary.md` (Saturday 21:00) say how the report is used.

## Clock handling

Compute `server_now = server_time_ms + (local_now − local_receipt) × clock_rate`; take the
offset from the response with the smallest round trip. `clock_rate` is 1 except in the
dev speed-up mode (`server.dev_clock_speed` with a looped recording).
