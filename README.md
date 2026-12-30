# DOOMBOT

Discord account forge with a real-time local web dashboard.

`doombot.py` runs the full pipeline per account: temp-mail inbox -> register with hCaptcha solve -> email verification -> post-verify warmup -> token recheck -> optional gate probe / stealth join. `dashboard.py` + `web/index.html` wrap it in a local control panel that shows what the run is planning and doing, account by account, while it happens.

```
start.bat            -> launches the dashboard and opens the browser (http://127.0.0.1:8765)
start.bat --status   -> offline CLI snapshot
start.bat -y 5       -> headless forge of 5 accounts (no UI)
```

## Features

- **Live dashboard** (`dashboard.py`, stdlib only + single-file `web/index.html`)
  - Count picker (1/5/10/27/50/unlimited) with a live plan preview (workers, solver admission, solve budget, proxy verdict, pacing, stealth, auto-join)
  - Live run panel: progress, valid/locked/invalid/error tiles, rate, elapsed, ETA, solver limit/in-flight
  - Live account cards: stage pill, stage trail, proxy, geo, note, last log line
  - Streaming log console (SSE `/api/events`, state polling fallback)
  - Accounts ledger with bucket filters, search, full-record modal
  - Proxy pool health, per-exit table, one-click proxy test
  - Maintenance tools: check / recover / relogin / join / join-pending / phone / proxies
  - Config inspector (secrets masked), file stats, session logs + download
  - 6 themes: doom, blood, ice, violet, amber, daylight
- **Engine** (`doombot.py`)
  - `--web [--port N] [--no-browser]`, `--status`, `--version`, `-y/--yes`
  - `--check`, `--recover`, `--relogin`, `--join INVITE`, `--join-pending`, `--phone`, `--workers N`
  - Forge end summary: `N account(s) in Xs (R/min)  valid/locked/failed`
  - Buckets: `output/valid.txt`, `output/locked.txt`, `output/invalid.txt`; tokenless failures go to `accounts.jsonl` as `error` only
  - Sticky proxy sessions, exit cooldown/smite tracking, stealth join queue, optional phone verification
  - Event hooks (`EVENT_SINK` / `emit`) are no-ops when no dashboard is attached

## Quick start

1. Install Python 3.10+ (the `start.bat` bootstrap installs it on Windows if missing) and the deps:

   ```
   pip install -r requirements.txt
   ```

2. Copy `config.example.json` to `config.json` and fill in your keys:
   - `NONECAP_KEY` (captcha solver) or another `CAPTCHA_SOLVER` key
   - `MAIL_PROVIDER` settings if not using the default temp-mail
   - optionally `NUMBERPANEL_API_KEY` + `PHONE_VERIFY` for phone-gated accounts
   - `AUTO_JOIN_INVITE` if you want valid accounts to auto-join a server

3. Add proxies to `input/proxies.txt` (one per line):

   ```
   host:port:user:pass
   user:pass@host:port
   socks5://user:pass@host:port
   ```

   Proxies are required for hCaptcha to pass: direct egress usually gets `invalid-response` (solve IP != submit IP) and register 429. When the pool is dead the dashboard shows a red alert and the forge falls back to direct, which will fail at captcha.

4. Run:

   ```
   start.bat
   ```

   The dashboard opens at `http://127.0.0.1:8765/` (falls back to the next free port, override with `DOOMBOT_PORT`). Go to **Proxies -> Test proxies now**, then **Forge -> pick a count -> Start forge**.

## CLI

```
python doombot.py --web [--port 8765] [--no-browser]
python doombot.py --status
python doombot.py -y 5            # forge 5 accounts headless (0 = unlimited)
python doombot.py --check         # re-verify valid.txt tokens
python doombot.py --recover       # re-check locked.txt tokens
python doombot.py --relogin       # re-login invalid.txt accounts
python doombot.py --join INVITE   # join invite with valid.txt tokens
python doombot.py --join-pending  # drain the stealth join queue
python doombot.py --phone         # phone-verify locked.txt tokens
python doombot.py --version
```

## Project layout

```
doombot.py            engine + CLI + web event hooks
dashboard.py          local dashboard server (HTTP + SSE + WebHub)
web/index.html        single-page dashboard UI (no external assets)
start.bat             Windows launcher (no args -> dashboard)
config.example.json   config template
requirements.txt      python deps
input/                runtime: proxies.txt, proxy_state.json, stealth_state.json, join_queue.json, build_cache.json (gitignored)
output/               runtime: accounts.jsonl, valid.txt, locked.txt, invalid.txt (gitignored)
```

## Dashboard API

All endpoints are bound to `127.0.0.1` only.

| Method | Route | Purpose |
| --- | --- | --- |
| GET | `/` | dashboard HTML |
| GET | `/api/state` | full snapshot: status, run, last run, accounts, logs, config (masked), proxies, history totals, health alerts, files |
| GET | `/api/events` | SSE stream (`log`, `bucket`, `account`, `account_done`, `run`, `stats`, `tool`, `done`) |
| POST | `/api/start` | `{ "count": N }` start forge (`0` = unlimited) |
| POST | `/api/stop` | request stop for the active run |
| GET | `/api/history?bucket=&q=&limit=` | filtered account ledger from `output/accounts.jsonl` |
| GET | `/api/proxies` | proxy pool state + per-exit rows (credentials masked) |
| POST | `/api/proxies/check` | run the proxy test tool |
| POST | `/api/tool` | `{ "name": "check\|recover\|relogin\|join\|join-pending\|phone\|proxies", "workers": N, "invite": "..." }` |
| GET | `/api/logs` | session log ring |

## Notes

- `config.json`, `input/` and `output/` hold live credentials and account data; they are gitignored and never committed. Only `config.example.json` ships.
- The dashboard never prints proxy passwords or API keys; config and proxy views are masked server-side.
- Runs are serialized in the dashboard: one forge or tool task at a time, with stop support that settles in-flight accounts as `stopped`.
