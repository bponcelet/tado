# Tado room climate monitor

Records the temperature and relative humidity measured by your tado° smart radiator
thermostats, and shows how they change over time in a local web dashboard. It is built
mainly to spot rooms that stay too humid.

- **Room cards**: current humidity with a status (too dry / OK / elevated / too humid),
  temperature, dew point, and the share of the period spent above 60%.
- **Humidity and temperature charts** for each room, with the 60% and 70% thresholds marked.
- **Thermostat health**: shaded bands on the charts where a thermostat was disconnected
  (from tado's own connection log), dotted lines where data is missing, and "offline" /
  "battery low" warnings on the room cards.
- **Heatmap** of average humidity per room, by hour, day or week depending on the range.
- **Summary table** for the selected period, plus CSV export.
- Ranges: 24 h, 7 days, 30 days, 90 days, 1 year.

Only Python 3.11+ is required. There is nothing to `pip install`; the dashboard loads
Chart.js from a CDN.

## Quick start

```powershell
# Optional: preview the dashboard with synthetic data (no tado account needed)
python -m tado_monitor demo           # then open http://localhost:8765/

# Real use
python -m tado_monitor                # start collector + dashboard
```

Open <http://localhost:8765/> and click **Connect tado° account**. You sign in on
tado's own login page (OAuth device code flow), so your password never passes through
this app. Readings start arriving right away.

To log in from a terminal instead, run `python -m tado_monitor login`.
`python -m tado_monitor status` prints a quick summary of the stored data.

## How data is collected (and the 100 requests/day limit)

tado limits its REST API to **100 requests per day** without an Auto-Assist
subscription (20,000/day with one). The collector is designed around that limit:

| What | Endpoint | Cost |
|---|---|---|
| Live readings for **all** rooms | `GET /homes/{id}/zoneStates` | 1 request per poll (48/day at 30 min) |
| Full 15-minute history of one room for one past day | `GET /homes/{id}/zones/{zone}/dayReport?date=` | 1 request per room per day |
| Room list + battery/connection state | `/homes/{id}/zones` | 4/day |
| Home discovery | `/me`, `/homes/{id}` | once (cached) |

After a start or an interruption, rooms with a hole in today's readings get today's
partial report straight away (1 request per affected room), so you don't have to wait
for tonight's full report. History is backfilled newest day first, and only while the remaining quota stays above
`request_reserve + live polls per day`, so it never starves live polling. With 6 rooms
and the defaults, about 40 room-days of history load per day. The 30-day backfill
therefore completes within about 5 days, after which only yesterday's reports are
fetched each night. The quota left is read from tado's `ratelimit` response header and
shown in the dashboard.

## Configuration

Copy `config.example.json` to `config.json` and edit it. Every key is optional.

| Key | Default | Meaning |
|---|---|---|
| `port` | 8765 | Dashboard port |
| `host` | `127.0.0.1` | Use `0.0.0.0` to open the dashboard from your phone on the home network (it has no login, so only do this on a trusted network) |
| `poll_interval_minutes` | 30 | Live polling interval (min 5). Keep ≥ 20 on the free API tier |
| `backfill_days` | 30 | Days of history to fetch per room (0 disables) |
| `daily_request_limit` | 100 | Fallback quota until tado reports the real one |
| `request_reserve` | 10 | Requests never spent on history backfill |
| `home_id` | – | Only needed if your account has several homes |
| `humidity_dry` / `humidity_elevated` / `humidity_high` | 30 / 60 / 70 | Status thresholds (%) |

## Run it permanently on Windows

The collector only records while it is running. To start it at logon without a
console window:

```powershell
schtasks /Create /TN "Tado monitor" /SC ONLOGON /RL LIMITED `
  /TR "\"$((Get-Command pythonw).Source)\" -m tado_monitor --config \"$PWD\config.json\"" `
  /F
```

Note: the task's working directory must be this folder for `-m tado_monitor` to be
found. If it is not, create a small `.bat` file that runs `cd /d <this folder>` followed
by `pythonw -m tado_monitor`, and schedule that file instead. Logs are written to
`data/tado-monitor.log`.

## Data

Everything is stored locally in `data/`:

- `climate.db` (SQLite): readings, rooms, API call log
- `tokens.json`: tado OAuth tokens. **Keep this private.** Delete it to log out.
- `tado-monitor.log`

Refresh tokens rotate and expire after 30 days without use. If the monitor is
stopped for longer than that, click *Connect* again.

## Project layout

```
tado_monitor/
  auth.py        OAuth device code flow, token rotation
  api.py         tado API client + response parsers, rate-limit header tracking
  collector.py   background polling + quota-aware history backfill
  storage.py     SQLite
  dashboard.py   aggregates data for the UI (buckets, stats, heatmap)
  server.py      local HTTP server / JSON API
  demo.py        synthetic data for `demo`
  static/        dashboard (HTML/CSS/JS, Chart.js)
tests/           python -m unittest discover -s tests -t .
```

## Known limitations

- Built for tado° V3/V3+ (`my.tado.com` API). **tado° X** homes are detected and
  read from `hops.tado.com`, but that path is untested. On tado X, history backfill
  turns itself off if `dayReport` is not available.
- tado's REST API is not officially supported for third parties and may change.
