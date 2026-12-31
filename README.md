# DOOMBOT

Discord account forge with a real-time local web dashboard.

`doombot.py` runs the full pipeline per account: temp-mail inbox -> register with hCaptcha solve -> email verification -> post-verify warmup -> token recheck -> optional gate probe / stealth join. `dashboard.py` + `web/index.html` wrap it in a local control panel that shows what the run is planning and doing, account by account, while it happens. Account emails can also be registered with their own IMAP inbox (or provider) so the engine can read the Discord "new login location" mail when relogging an account back in.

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
  - **Emails tab**: register each account's email + inbox (IMAP host/app password, or built-in provider), fetch mail preview tagged `login link` / `verify` / `suspended` (only real new-location mail counts as a login link), flag emails as the custom forge pool, relogin a single account by email
  - Maintenance tools: check / recover / relogin / mail / join / join-pending / phone / proxies
  - Config inspector (secrets masked), file stats, session logs + download
  - 6 themes: doom, blood, ice, violet, amber, daylight
- **Engine** (`doombot.py`)
  - `--web [--port N] [--no-browser]`, `--status`, `--version`, `-y/--yes`
  - `--check`, `--recover`, `--relogin`, `--mail EMAIL`, `--join INVITE`, `--join-pending`, `--phone`, `--workers N`
  - Registered mailboxes (`input/mailboxes.json`): per-email IMAP inboxes read verification + "new login location" mail, approve the `click.discord.com` authorize link (`POST /auth/authorize-ip`), and emails flagged `use_for_forge` are claimed before generated inboxes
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

## Custom emails + new-location mail

Discord answers a login from a new exit with `400 ACCOUNT_LOGIN_VERIFICATION_EMAIL` and mails a `click.discord.com` authorize link. To let the engine approve that mail for an account:

1. Open the **Emails** tab.
2. Add the account's email and pick **imap** (custom inbox + app password):
   - `host`: e.g. `imap.gmail.com` (Gmail needs 2FA + an app password from `myaccount.google.com/apppasswords`, IMAP enabled)
   - `port`: `993` (IMAP SSL), `user`: usually the full email, `password`: the app password
   - optional `folder` (default `INBOX`) and `note`
3. Press **Save mailbox**. Use **Fetch** on the row to preview recent mail and any `click.discord.com` login links. Each message is classified as `login link` (new-location authorize mail), `verify`, or `suspended` (Discord TOS suspension notice); only the location mail is ever used to authorize a login.
4. Press **Relogin** on the row (optional Discord password if it is not in `output/accounts.jsonl`), or run **Relogin invalid.txt** from Tools. The engine logs in with the recorded identity, polls the registered inbox for the new-location link, clicks it, and posts the fragment token to `/auth/authorize-ip`. If login fails and the registered inbox contains a Discord suspension mail, the account is marked `suspended` and moved out of the invalid queue; its birth exit is smited/benched so it stops producing new accounts. Dead 401 tokens found by **Check / Recover** smite their birth exit the same way.

**Suspension warning**: the forge's speed profile (`FAST_MODE` + `HUMANIZE` off + `STEALTH_EXIT_COOLDOWN=0` + `STEALTH_JOIN_AGE_MIN/MAX=0` + immediate invite join) lets one exit birth several accounts within minutes and verify in seconds. Discord suspends these as TOS violations within ~1 minute of verification, and the gated tokens left behind are 40002-locked. For accounts that survive, turn `HUMANIZE` on, set `STEALTH_EXIT_COOLDOWN` to 3600+, `STEALTH_JOIN_AGE_MIN/MAX` above 0, and slow down `CONCURRENCY`. The dashboard shows a **Suspension risk: pacing is off** warning when the fast profile is active, and **exit(s) recently burned accounts** when exits are smited.

Other provider choices (`auto`, `tempmail`, `tempmailio`, `mailcow`, `hotmail007`) read mail via the configured provider for that address (`auto` = use `MAIL_PROVIDER`). Flagging a mailbox **use for forge** queues it in the custom email pool: the forge claims those emails before generating temp inboxes, and the verification + location mail for them is fetched from the registered inbox. Used entries can be put back with **Requeue** (or deleted). Credentials live in `input/mailboxes.json` and the dashboard API never returns the password (only a `password_set` flag).

## CLI

```
python doombot.py --web [--port 8765] [--no-browser]
python doombot.py --status
python doombot.py -y 5            # forge 5 accounts headless (0 = unlimited)
python doombot.py --check         # re-verify valid.txt tokens
python doombot.py --recover       # re-check locked.txt tokens
python doombot.py --relogin       # re-login invalid.txt accounts (uses registered mailboxes)
python doombot.py --mail EMAIL    # print recent mail + Discord login links for a registered mailbox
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
input/                runtime: proxies.txt, mailboxes.json, proxy_state.json, stealth_state.json, join_queue.json, build_cache.json (gitignored)
output/               runtime: accounts.jsonl, valid.txt, locked.txt, invalid.txt (gitignored)
```

## Dashboard API

All endpoints are bound to `127.0.0.1` only.

| Method | Route | Purpose |
| --- | --- | --- |
| GET | `/` | dashboard HTML |
| GET | `/api/state` | full snapshot: status, run, last run, accounts, logs, config (masked), proxies, mailboxes, history totals, health alerts, files |
| GET | `/api/events` | SSE stream (`log`, `bucket`, `account`, `account_done`, `run`, `stats`, `tool`, `done`) |
| POST | `/api/start` | `{ "count": N }` start forge (`0` = unlimited) |
| POST | `/api/stop` | request stop for the active run |
| GET | `/api/history?bucket=&q=&limit=` | filtered account ledger from `output/accounts.jsonl` |
| GET | `/api/proxies` | proxy pool state + per-exit rows (credentials masked) |
| POST | `/api/proxies/check` | run the proxy test tool |
| GET | `/api/mailboxes` | registered mailboxes (`password_set` flag only; passwords never returned) |
| POST | `/api/mailboxes` | add/update a mailbox: `{ "email", "provider", "host", "port", "user", "password", "folder", "note", "use_for_forge" }` (blank password keeps saved) |
| POST | `/api/mailboxes/delete` | `{ "email": "..." }` remove a mailbox |
| POST | `/api/mailboxes/requeue` | `{ "email": "..." }` put a used forge-pool mailbox back in the queue |
| POST | `/api/mailboxes/fetch` | `{ "email": "...", "limit": 12 }` fetch + parse recent mail (links + `location` flag + `kind`: `location` / `verify` / `suspend` / `other`) |
| POST | `/api/tool` | `{ "name": "check\|recover\|relogin\|mail\|join\|join-pending\|phone\|proxies", "workers": N, "invite": "...", "email": "...", "password": "..." }` (`relogin` accepts optional `email`/`password`; `mail` needs `email`) |
| GET | `/api/logs` | session log ring |

## Notes

- `config.json`, `input/` and `output/` hold live credentials and account data; they are gitignored and never committed. Only `config.example.json` ships.
- The dashboard never prints proxy passwords or API keys; config and proxy views are masked server-side. Mailbox app passwords are stored in `input/mailboxes.json` (gitignored) and are never sent back by the API.
- IMAP mailboxes are read-only: use an app password, not your main account password.
- Runs are serialized in the dashboard: one forge or tool task at a time, with stop support that settles in-flight accounts as `stopped`.
