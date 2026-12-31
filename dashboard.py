"""DOOMBOT live web dashboard (stdlib only, no extra dependencies).

Serves a single-page control room on http://127.0.0.1:PORT:
  * Forge     - choose how many accounts to forge, preview the plan, start/stop,
                watch progress, live account cards, stage pipeline and log stream
  * Accounts  - browse output/accounts.jsonl with bucket/search filters + details
  * Proxies   - pool health, per-exit state, live proxy check
  * Emails    - register account emails + IMAP inboxes (input/mailboxes.json),
                preview inbox messages / new-location links, queue custom emails
                for forging, relogin a single account by email
  * Tools     - run --check / --recover / --relogin / --join / --join-pending /
                --phone / --mail / proxy check in the background with captured output
  * Config    - effective config (secrets masked), config_report problems, files
  * Logs      - full session log with search/filter/download

Run it with:  python doombot.py --web [--port 8765] [--no-browser]
"""
from __future__ import annotations

import collections
import json
import os
import queue
import re
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BANNER_ONLY_RE = re.compile(r"^[\s█╗╔╝╚═║▀▄░]+$")

SECRET_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD")

CONFIG_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("Mail & Providers", (
        "MAIL_PROVIDER", "TEMPMAIL_BASE", "TEMPMAIL_DOMAIN", "TEMPMAILIO_BASE",
        "TEMPMAILIO_DOMAIN", "MAILCOW_KEY", "MAILCOW_HOST", "MAILCOW_DOMAIN",
        "HOTMAIL007_KEY", "HOTMAIL007_PRODUCT_ID", "HOTMAIL007_AUTO_BUY",
        "HOTMAIL007_BUY_QUANTITY", "HOTMAIL007_BASE")),
    ("Captcha Solver", (
        "CAPTCHA_SOLVER", "CAPTCHA_SOLVE_ATTEMPTS", "NONECAP_KEY", "ANYSOLVER_KEY",
        "ARTIX_KEY", "CAPTCHA_CONCURRENCY", "CAPTCHA_START_CONCURRENCY")),
    ("Forge & Turbo", (
        "FAST_MODE", "COUNT", "CONCURRENCY", "ACCOUNT_TIMEOUT", "VERIFY_SOLVE_DEADLINE",
        "WARMUP_REGISTER", "WARMUP_ASSETS", "POST_VERIFY_WARMUP", "REQUEST_SETTLE_SECONDS",
        "REQUEST_RECHECK_SECONDS", "START_STAGGER_SECONDS", "WORKER_GAP_SECONDS",
        "PROXY_CHECK", "TELEMETRY_MODE", "HUMANIZE", "HUMANIZE_SCALE", "REAL_NAMES",
        "STICKY_SESSIONS", "STICKY_MINUTES", "BAD_PROXY_COOLDOWN", "BURNED_PROXY_COOLDOWN")),
    ("Stealth & Join", (
        "STEALTH", "STEALTH_EXIT_COOLDOWN", "STEALTH_WAIT_FOR_EXIT", "STEALTH_EMAIL_DELAY",
        "STEALTH_BOOT_DELAY", "STEALTH_JOIN_DELAY", "STEALTH_PRESENCE_SECONDS",
        "STEALTH_JOIN_AGE_MIN", "STEALTH_JOIN_AGE_MAX", "STEALTH_SMITE_COOLDOWN",
        "STEALTH_DRAIN_PENDING", "GATE_ACTION_PROBE", "GATEWAY_WARMUP_SECONDS",
        "GATEWAY_IDENTIFY", "LOGIN_LOCATION_TIMEOUT", "AUTO_JOIN_INVITE")),
    ("Phone Verify", (
        "PHONE_VERIFY", "PHONE_PROVIDER", "PHONE_COUNTRIES", "PHONE_MAX_NUMBERS",
        "PHONE_SMS_TIMEOUT", "PHONE_POLL_INTERVAL", "PHONE_CHANGE_REASON",
        "PHONE_NUMBER_COOLDOWN", "PHONE_RECEIVESMS_BASE", "NUMBERPANEL_API_KEY",
        "NUMBERPANEL_BASE", "NUMBERPANEL_SERVICE", "NUMBERPANEL_COUNTRY")),
    ("Network", ("OUTBOUND_PROXY",)),
]

TOOL_LABELS = {
    "check": "Check valid.txt",
    "recover": "Recover locked.txt",
    "relogin": "Relogin invalid.txt",
    "mail": "Fetch mailbox mail",
    "join": "Join invite",
    "join-pending": "Drain join queue",
    "phone": "Phone verify",
    "proxies": "Check proxies",
}
TOOL_NAMES = tuple(TOOL_LABELS)

MAILBOX_PROVIDER_CHOICES = ("auto", "imap", "tempmail", "tempmailio", "mailcow", "hotmail007")


# --------------------------------------------------------------------------- #
# payload helpers
# --------------------------------------------------------------------------- #


def _mask_secret(value: Any) -> str:
    s = str(value or "")
    if not s:
        return ""
    if len(s) <= 8:
        return "•" * len(s)
    return s[:4] + "…" + s[-4:]


def _read_config(engine) -> tuple[dict[str, Any], list[str]]:
    try:
        cfg = engine.load_config(engine.CONFIG_PATH)
        problems = engine.config_report(cfg)
        return cfg, problems
    except Exception as exc:
        return {}, [f"config load failed: {exc}"]


def _config_summary(engine, cfg: dict[str, Any]) -> dict[str, Any]:
    invite = str(cfg.get("AUTO_JOIN_INVITE") or "")
    try:
        invite_code = engine.parse_invite_code(invite) if invite else ""
    except Exception:
        invite_code = ""

    def _int(key: str, default: int = 0) -> int:
        try:
            return int(cfg.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "provider": str(cfg.get("MAIL_PROVIDER") or ""),
        "solver": str(cfg.get("CAPTCHA_SOLVER") or ""),
        "count": _int("COUNT"),
        "concurrency": _int("CONCURRENCY"),
        "fast": bool(cfg.get("FAST_MODE")),
        "stealth": bool(cfg.get("STEALTH")),
        "humanize": bool(cfg.get("HUMANIZE")),
        "real_names": bool(cfg.get("REAL_NAMES")),
        "phone_verify": bool(cfg.get("PHONE_VERIFY")),
        "phone_provider": str(cfg.get("PHONE_PROVIDER") or ""),
        "auto_join": invite_code,
        "auto_join_url": invite if invite_code else "",
        "captcha_concurrency": _int("CAPTCHA_CONCURRENCY", 50),
        "captcha_start_concurrency": _int("CAPTCHA_START_CONCURRENCY"),
        "captcha_attempts": _int("CAPTCHA_SOLVE_ATTEMPTS", 3),
        "account_timeout": _int("ACCOUNT_TIMEOUT", 420),
        "sticky_sessions": _int("STICKY_SESSIONS", 10),
        "warmup_register": bool(cfg.get("WARMUP_REGISTER")),
        "warmup_assets": bool(cfg.get("WARMUP_ASSETS")),
        "post_verify_warmup": bool(cfg.get("POST_VERIFY_WARMUP")),
        "proxy_check": bool(cfg.get("PROXY_CHECK")),
        "gateway_identify": bool(cfg.get("GATEWAY_IDENTIFY")),
        "drain_pending": bool(cfg.get("STEALTH_DRAIN_PENDING")),
        "telemetry": str(cfg.get("TELEMETRY_MODE") or ""),
        "outbound_proxy": bool(cfg.get("OUTBOUND_PROXY")),
    }


def _config_detail(engine, cfg: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    grouped = []
    seen: set[str] = set()
    for title, keys in CONFIG_GROUPS:
        items = []
        for key in keys:
            if key not in cfg:
                continue
            seen.add(key)
            value = cfg.get(key)
            is_secret = any(h in key.upper() for h in SECRET_HINTS)
            if isinstance(value, bool):
                shown = "on" if value else "off"
            elif value is None or value == "":
                shown = ""
            elif is_secret:
                shown = _mask_secret(value)
            else:
                shown = str(value)
            items.append({
                "key": key, "value": shown,
                "bool": isinstance(value, bool), "on": bool(value) if isinstance(value, bool) else None,
                "secret": bool(is_secret and value), "empty": (value is None or value == ""),
            })
        grouped.append({"title": title, "items": items})
    extra = [k for k in cfg if k not in seen]
    if extra:
        items = []
        for key in sorted(extra):
            value = cfg.get(key)
            shown = "" if value is None or value == "" else (("on" if value else "off")
                                                             if isinstance(value, bool) else str(value))
            items.append({"key": key, "value": shown, "bool": isinstance(value, bool),
                          "on": bool(value) if isinstance(value, bool) else None,
                          "secret": False, "empty": (value is None or value == "")})
        grouped.append({"title": "Other", "items": items})
    return {"groups": grouped, "problems": list(problems)}


def _health(cfg: dict[str, Any], problems: list[str], proxies: dict[str, Any],
            mailboxes: Optional[dict[str, Any]] = None) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    for item in problems:
        alerts.append({"level": "error", "title": "Config problem", "detail": str(item)})
    if proxies.get("configured"):
        if proxies.get("direct_only") or int(proxies.get("alive") or 0) == 0:
            alerts.append({
                "level": "error",
                "title": "All proxies are dead - account creation will fail",
                "detail": ("Every exit failed its proxy check (SOCKS auth rejected / unreachable). "
                           "Direct egress cannot match the hCaptcha solve IP, so registers end as "
                           "'captcha rejected (invalid-response)'. Paste a fresh line into "
                           "input/proxies.txt (host:port:user:pass or socks5://user:pass@host:port) "
                           "and run Check Proxies."),
            })
        elif int(proxies.get("dead") or 0) > 0:
            alerts.append({
                "level": "warn",
                "title": f"{proxies['dead']} dead exit(s) in the pool",
                "detail": f"{proxies.get('alive', 0)}/{proxies.get('sessions', 0)} exits alive; "
                          "dead exits are skipped at runtime.",
            })
        if int(proxies.get("smited") or 0) > 0:
            alerts.append({
                "level": "warn",
                "title": f"{proxies['smited']} exit(s) recently burned accounts",
                "detail": ("These exits produced 40002-gated or suspended accounts and are ranked last "
                           "for new registrations until STEALTH_SMITE_COOLDOWN expires. If every exit "
                           "is smited, rotate in fresh IPs."),
            })
    else:
        alerts.append({
            "level": "warn",
            "title": "No proxies configured",
            "detail": "The forge falls back to direct egress; hCaptcha solves usually fail "
                      "without a matching proxy exit. Add lines to input/proxies.txt.",
        })
    if cfg.get("PHONE_VERIFY"):
        alerts.append({
            "level": "info", "title": "Phone verification is ON",
            "detail": f"provider={cfg.get('PHONE_PROVIDER')} - gated tokens will try SMS verification.",
        })
    if cfg.get("STEALTH", True) and not cfg.get("HUMANIZE", False):
        try:
            exit_cd = float(cfg.get("STEALTH_EXIT_COOLDOWN", 1) or 0)
        except (TypeError, ValueError):
            exit_cd = 1.0
        if cfg.get("FAST_MODE") or exit_cd <= 0:
            alerts.append({
                "level": "warn",
                "title": "Suspension risk: pacing is off",
                "detail": ("FAST_MODE / HUMANIZE off with STEALTH_EXIT_COOLDOWN=0 means several "
                           "accounts can be born on one exit within minutes and verify in seconds - "
                           "Discord suspends these as TOS violations. Turn HUMANIZE on, set "
                           "STEALTH_EXIT_COOLDOWN to 3600+ and STEALTH_JOIN_AGE_MIN/MAX above 0."),
            })
    if isinstance(mailboxes, dict):
        pool_n = int(mailboxes.get("forge_pool") or 0)
        if pool_n > 0:
            alerts.append({
                "level": "info",
                "title": f"Custom email pool: {pool_n} unused mailbox(es) ready",
                "detail": "Emails flagged 'use for forge' in the Emails tab are claimed before "
                          "generated inboxes. Their new-location / verification mail is read from "
                          "the registered inbox.",
            })
    return alerts


def _files_info(engine) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name in ("valid.txt", "locked.txt", "invalid.txt", "accounts.jsonl"):
        p = os.path.join(engine.OUTPUT_DIR, name)
        try:
            st = os.stat(p)
            size, mtime = st.st_size, st.st_mtime
        except OSError:
            size, mtime = 0, None
        lines = None
        if name.endswith(".txt"):
            try:
                lines = len(engine.read_lines(p))
            except Exception:
                lines = 0
        out.append({"name": name, "size": size, "mtime": mtime, "lines": lines,
                    "path": os.path.relpath(p, engine.HERE), "bucket": True})
    for name in ("proxies.txt", "mailboxes.json", "join_queue.json", "stealth_state.json",
                 "proxy_state.json", "fingerprints.txt"):
        p = os.path.join(engine.INPUT_DIR, name)
        try:
            st = os.stat(p)
            size, mtime = st.st_size, st.st_mtime
        except OSError:
            size, mtime = 0, None
        out.append({"name": name, "size": size, "mtime": mtime, "lines": None,
                    "path": os.path.relpath(p, engine.HERE), "bucket": False})
    return out


def _load_history(engine, hub) -> dict[str, Any]:
    """Parse output/accounts.jsonl once per file change (cached on the hub)."""
    path = os.path.join(engine.OUTPUT_DIR, "accounts.jsonl")
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (path, None, None)
    cache = hub._history_cache
    if cache.get("key") == key and cache.get("parsed") is not None:
        return cache["parsed"]
    rows: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                bucket = str(rec.get("bucket") or "error")
                raw_bucket = bucket
                token = str(rec.get("token") or "").strip()
                if bucket == "invalid" and not token:
                    bucket = "error"
                if bucket not in ("valid", "locked", "invalid", "error"):
                    bucket = "error"
                rec["_bucket"] = bucket
                rec["_raw_bucket"] = raw_bucket
                rec["_row"] = idx
                rows.append(rec)
    except OSError:
        rows = []
    buckets = {"valid": 0, "locked": 0, "invalid": 0, "error": 0}
    latest: dict[str, str] = {}
    for rec in rows:
        b = rec["_bucket"]
        buckets[b] += 1
        email = str(rec.get("email") or "").lower()
        token = str(rec.get("token") or "")
        acct_key = email or token or f"row-{rec['_row']}"
        latest[acct_key] = b
    latest_counts = {k: 0 for k in buckets}
    for b in latest.values():
        latest_counts[b] += 1
    parsed = {"rows": rows, "buckets": buckets, "latest": latest_counts, "total": len(rows)}
    cache["key"] = key
    cache["parsed"] = parsed
    return parsed


def _history_payload(engine, hub, bucket: str = "", q: str = "", limit: int = 500) -> dict[str, Any]:
    parsed = _load_history(engine, hub)
    rows = parsed["rows"]
    bucket = (bucket or "").strip().lower()
    if bucket in ("valid", "locked", "invalid", "error"):
        rows = [r for r in rows if r["_bucket"] == bucket]
    q = (q or "").strip().lower()
    if q:
        fields = ("email", "username", "global_name", "note", "stage", "discord_id",
                  "token", "country", "proxy", "phone")

        def _match(rec: dict[str, Any]) -> bool:
            return q in " ".join(str(rec.get(k) or "") for k in fields).lower()

        rows = [r for r in rows if _match(r)]
    matched = len(rows)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, 5000))
    out_rows = []
    for r in reversed(rows[-limit:]):
        rr = {k: v for k, v in r.items() if not k.startswith("_")}
        rr["_bucket"] = r["_bucket"]
        rr["_row"] = r["_row"]
        out_rows.append(rr)
    return {"total": parsed["total"], "buckets": parsed["buckets"],
            "latest": parsed["latest"], "matched": matched, "rows": out_rows}


def _safe_seconds(fn, proxy) -> float:
    try:
        return float(fn(proxy) or 0.0)
    except Exception:
        return 0.0


def _short_user(user: str) -> str:
    return (user[:4] + "…") if len(user) > 5 else "…"


def _proxy_label(proxy: Any) -> str:
    """Mask proxy credentials but keep a short user prefix so sessions stay distinguishable."""
    if not proxy:
        return "-"
    s = str(proxy).strip()
    if not s:
        return "-"
    try:
        if "://" in s:
            parts = urlsplit(s)
            host = parts.hostname or ""
            if not host:
                return "-"
            port = f":{parts.port}" if parts.port else ""
            scheme = f"{parts.scheme}://"
            user = parts.username or ""
            return f"{scheme}{_short_user(user)}@{host}{port}" if user else f"{scheme}{host}{port}"
        if "@" in s:
            cred, hostport = s.rsplit("@", 1)
            return f"{_short_user(cred.split(':', 1)[0])}@{hostport}"
        bits = s.split(":")
        if len(bits) == 4:  # host:port:user:pass
            return f"{bits[0]}:{bits[1]}:{_short_user(bits[2])}"
        return s
    except Exception:
        return "-"


def _proxies_payload(engine) -> dict[str, Any]:
    try:
        pool = engine.ProxyPool()
    except Exception as exc:
        return {"configured": False, "error": str(exc), "lines": 0, "unique": 0, "sessions": 0,
                "alive": 0, "dead": 0, "smited": 0, "hot": 0, "direct_only": False, "items": []}
    raw = list(getattr(pool, "raw", []) or [])
    healthy = set(getattr(pool, "healthy", []) or [])
    now = time.time()
    items = []
    for idx, p in enumerate(raw[:128], start=1):
        st = pool.stats.get(p, {})
        try:
            cool_left = max(0.0, float(st.get("cooldown") or 0) - now)
        except (TypeError, ValueError):
            cool_left = 0.0
        items.append({
            "session": idx,
            "proxy": _proxy_label(p),
            "healthy": p in healthy,
            "dead": str(st.get("dead") or ""),
            "ok": int(st.get("ok") or 0),
            "fail": int(st.get("fail") or 0),
            "active": int(st.get("active") or 0),
            "leased": bool(st.get("leased")),
            "smite": int(st.get("smite") or 0),
            "smite_left": int(_safe_seconds(pool.exit_smite_seconds, p)),
            "hot_left": int(_safe_seconds(pool.exit_hot_seconds, p)),
            "cooldown_left": int(cool_left),
        })
    dead = sum(1 for st in pool.stats.values() if st.get("dead"))
    smited = sum(1 for p in raw if _safe_seconds(pool.exit_smite_seconds, p) > 0)
    hot = sum(1 for p in raw if _safe_seconds(pool.exit_hot_seconds, p) > 0)
    return {
        "configured": bool(raw),
        "lines": int(getattr(pool, "source_lines", len(raw)) or 0),
        "unique": int(getattr(pool, "dedupe_count", len(raw)) or 0),
        "sessions": len(raw),
        "alive": len(healthy),
        "dead": dead,
        "smited": smited,
        "hot": hot,
        "direct_only": bool(getattr(pool, "direct_only", False)),
        "items": items,
    }


# --------------------------------------------------------------------------- #
# custom mailboxes (input/mailboxes.json)
#
# He registers the email each account belongs to + where its inbox lives
# (IMAP host/app password, or the provider that holds the address). The engine
# reads verification and "new login location" mail from there. Passwords are
# never returned by the API - only a password_set flag.
# --------------------------------------------------------------------------- #


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return bool(value)


def _mailbox_entries(engine) -> list[dict[str, Any]]:
    fn = getattr(engine, "load_custom_mailboxes", None)
    if callable(fn):
        try:
            raw = fn()
            if isinstance(raw, list):
                return [dict(e) for e in raw if isinstance(e, dict)]
        except Exception:
            pass
    path = os.path.join(str(getattr(engine, "INPUT_DIR", "") or ""), "mailboxes.json")
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        raw = data.get("mailboxes") if isinstance(data, dict) else data
        return [dict(e) for e in (raw or []) if isinstance(e, dict)]
    except Exception:
        return []


def _mailbox_item(entry: dict[str, Any]) -> dict[str, Any]:
    provider = str(entry.get("provider") or "auto")
    host = str(entry.get("host") or "")
    try:
        port = int(entry.get("port") or 993)
    except (TypeError, ValueError):
        port = 993
    if provider == "imap":
        via = f"imap {host}:{port}".strip()
    elif provider in ("", "auto"):
        via = "configured provider"
    else:
        via = provider
    return {
        "email": str(entry.get("email") or ""),
        "provider": provider or "auto",
        "host": host,
        "port": port,
        "user": str(entry.get("user") or ""),
        "folder": str(entry.get("folder") or "INBOX"),
        "note": str(entry.get("note") or ""),
        "password_set": bool(entry.get("password")),
        "use_for_forge": bool(entry.get("use_for_forge")),
        "used": bool(entry.get("used")),
        "added_at": entry.get("added_at"),
        "used_at": entry.get("used_at"),
        "read_via": via,
    }


def _mailboxes_payload(engine) -> dict[str, Any]:
    entries = [e for e in _mailbox_entries(engine) if "@" in str(e.get("email") or "")]
    items = [_mailbox_item(e) for e in entries]
    return {
        "total": len(items),
        "forge_pool": sum(1 for e in entries if e.get("use_for_forge") and not e.get("used")),
        "forge_queued": sum(1 for e in entries if e.get("use_for_forge")),
        "providers": list(MAILBOX_PROVIDER_CHOICES),
        "items": items,
    }


def _save_mailbox_entries(engine, entries: list[dict[str, Any]]) -> None:
    fn = getattr(engine, "save_custom_mailboxes", None)
    if callable(fn):
        fn(entries)
        return
    path = os.path.join(str(engine.INPUT_DIR), "mailboxes.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"mailboxes": entries}, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _normalize_mailbox_body(engine, body: dict[str, Any],
                            existing: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    email = str(body.get("email") or "").strip().lower()
    if "@" not in email or " " in email or email.startswith("@") or email.endswith("@"):
        raise ValueError("a valid email address is required")
    host = str(body.get("host") or "").strip()
    alias = {
        "": "auto", "auto": "auto", "custom": "imap", "gmail": "imap", "outlook": "imap",
        "imap": "imap", "imaps": "imap", "imap_ssl": "imap",
        "tempmail": "tempmail", "tempmailio": "tempmailio",
        "mailcow": "mailcow", "hotmail007": "hotmail007",
    }
    raw_provider = str(body.get("provider") or "").strip().lower()
    if raw_provider not in alias:
        raise ValueError(f"unknown mailbox provider: {raw_provider}")
    provider = alias[raw_provider]
    if provider == "auto" and host:
        provider = "imap"
    try:
        port = int(body.get("port") or 993)
    except (TypeError, ValueError):
        raise ValueError("port must be an integer between 1 and 65535")
    port = max(1, min(65535, port))
    password = str(body.get("password") or "")
    if not password and existing:
        password = str(existing.get("password") or "")
    if provider == "imap":
        if not host:
            raise ValueError("IMAP host is required for an IMAP mailbox (e.g. imap.gmail.com)")
        if not password:
            raise ValueError("mailbox password / app password is required")
    if "use_for_forge" in body:
        use_for_forge = _truthy(body.get("use_for_forge"))
    else:
        use_for_forge = bool(existing.get("use_for_forge")) if existing else False
    entry: dict[str, Any] = {
        "email": email,
        "provider": provider,
        "host": host,
        "port": port,
        "user": str(body.get("user") or "").strip(),
        "password": password,
        "folder": str(body.get("folder") or "").strip() or "INBOX",
        "note": str(body.get("note") or "").strip()[:200],
        "use_for_forge": use_for_forge,
        "used": (bool(existing.get("used")) if existing else False),
        "added_at": (existing.get("added_at") if existing and existing.get("added_at") else time.time()),
        "used_at": (existing.get("used_at") if existing else None),
    }
    norm = getattr(engine, "_norm_mailbox_entry", None)
    if callable(norm):
        try:
            cleaned = norm(entry)
            if isinstance(cleaned, dict):
                entry = cleaned
        except Exception:
            pass
    return entry


def _upsert_mailbox(engine, body: dict[str, Any]) -> dict[str, Any]:
    entries = _mailbox_entries(engine)
    email = str(body.get("email") or "").strip().lower()
    existing = next((e for e in entries
                     if str(e.get("email") or "").strip().lower() == email), None)
    entry = _normalize_mailbox_body(engine, body, existing)
    target = str(entry.get("email") or "").strip().lower()
    replaced = False
    for idx, old in enumerate(entries):
        if str(old.get("email") or "").strip().lower() == target:
            entries[idx] = entry
            replaced = True
            break
    if not replaced:
        entries.append(entry)
    _save_mailbox_entries(engine, entries)
    return _mailbox_item(entry)


def _delete_mailbox(engine, email: str) -> dict[str, Any]:
    key = str(email or "").strip().lower()
    if not key:
        raise ValueError("email is required")
    entries = _mailbox_entries(engine)
    kept = [e for e in entries if str(e.get("email") or "").strip().lower() != key]
    if len(kept) == len(entries):
        raise ValueError(f"{key} is not a registered mailbox")
    _save_mailbox_entries(engine, kept)
    return {"ok": True, "deleted": key, "total": len(kept)}


def _requeue_mailbox(engine, email: str) -> dict[str, Any]:
    key = str(email or "").strip().lower()
    if not key:
        raise ValueError("email is required")
    entries = _mailbox_entries(engine)
    found: Optional[dict[str, Any]] = None
    for e in entries:
        if str(e.get("email") or "").strip().lower() == key:
            e["used"] = False
            e["used_at"] = None
            found = e
            break
    if found is None:
        raise ValueError(f"{key} is not a registered mailbox")
    _save_mailbox_entries(engine, entries)
    return {"ok": True, "item": _mailbox_item(found)}


def _fetch_mailbox(engine, email: str, limit: Any = 10) -> dict[str, Any]:
    key = str(email or "").strip().lower()
    if "@" not in key:
        raise ValueError("a registered email address is required")
    entries = _mailbox_entries(engine)
    if not any(str(e.get("email") or "").strip().lower() == key for e in entries):
        raise ValueError(f"{key} is not a registered mailbox - add it in the Emails tab first")
    try:
        lim = max(1, min(30, int(limit or 10)))
    except (TypeError, ValueError):
        lim = 10
    fn = getattr(engine, "mailbox_messages", None)
    if callable(fn):
        res = fn(key, lim)
        if not isinstance(res, dict):
            res = {"ok": False, "error": "mailbox fetch returned no data", "email": key}
        return res
    return {"ok": False, "error": "engine does not support mailbox fetch", "email": key}


class _CaptureStream:
    """sys.stdout replacement that forwards tool output lines into the hub log."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, hub, thread: str = "tool") -> None:
        self.hub = hub
        self.thread = thread
        self.buf = ""
        self.lock = threading.Lock()

    def write(self, s: Any) -> int:
        if not s:
            return 0
        text = str(s)
        with self.lock:
            self.buf += text
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                self._emit(line)
        return len(text)

    def _emit(self, line: str) -> None:
        clean = _ANSI_RE.sub("", line).rstrip()
        if not clean.strip():
            return
        if _BANNER_ONLY_RE.match(clean):
            return
        self.hub.publish_log(time.time(), "info", self.thread, clean)

    def flush(self) -> None:
        with self.lock:
            if self.buf.strip():
                self._emit(self.buf)
                self.buf = ""

    def isatty(self) -> bool:
        return False

    def reconfigure(self, **kwargs: Any) -> None:
        pass

    def close(self) -> None:
        pass


class WebHub:
    """Live state + task runner shared between the HTTP server and the engine."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.lock = threading.RLock()
        self.logs: collections.deque = collections.deque(maxlen=4000)
        self.seq = 0
        self._subs: list[queue.Queue] = []
        self.status = "idle"            # idle | running | stopping | tool | finished
        self.active_task: Optional[str] = None
        self.run: Optional[dict[str, Any]] = None
        self.run_seq = 0
        self.last_run: Optional[dict[str, Any]] = None
        self.last_tool: Optional[dict[str, Any]] = None
        self.accounts: dict[str, dict[str, Any]] = {}
        self.stop_event: Optional[threading.Event] = None
        self.stats_obj: Any = None
        self._history_cache: dict[str, Any] = {"key": None, "parsed": None}
        self._stdout_lock = threading.Lock()
        self._tool_name: Optional[str] = None

    # ------------------------------------------------------------------ #
    # pub/sub
    # ------------------------------------------------------------------ #

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=4000)
        with self.lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            try:
                self._subs.remove(q)
            except ValueError:
                pass

    def _broadcast(self, evt: dict[str, Any]) -> None:
        with self.lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(evt)
            except queue.Full:
                pass

    def publish(self, kind: str, payload: Optional[dict[str, Any]] = None) -> None:
        evt: dict[str, Any] = {"type": kind}
        if payload:
            evt.update(payload)
        self._broadcast(evt)

    def publish_log(self, ts: float, tag: str, thread: str, msg: str) -> None:
        with self.lock:
            self.seq += 1
            entry = {"seq": self.seq, "ts": float(ts or time.time()),
                     "tag": str(tag or "info"), "thread": str(thread or "-"),
                     "msg": str(msg)}
            self.logs.append(entry)
            acct = self.accounts.get(entry["thread"])
            if acct is not None:
                acct["last_log"] = entry["msg"][:200]
                acct["updated"] = entry["ts"]
        self._broadcast({"type": "log", "log": entry})

    # ------------------------------------------------------------------ #
    # engine event sink
    # ------------------------------------------------------------------ #

    def on_event(self, kind: str, data: Optional[dict[str, Any]] = None) -> None:
        try:
            self._on_event(kind, data or {})
        except Exception:
            pass

    def _account_counts_locked(self) -> dict[str, int]:
        counts = {"active": 0, "valid": 0, "locked": 0, "invalid": 0, "error": 0,
                  "stopped": 0, "done": 0}
        for entry in self.accounts.values():
            status = str(entry.get("status") or "active")
            counts[status] = counts.get(status, 0) + 1
        return counts

    def _bucket_counts_locked(self) -> dict[str, int]:
        counts = {"valid": 0, "locked": 0, "invalid": 0, "error": 0}
        for entry in self.accounts.values():
            status = str(entry.get("status") or "")
            if status in counts:
                counts[status] += 1
        return counts

    def _on_event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "log":
            self.publish_log(data.get("ts") or time.time(), data.get("tag") or "info",
                             data.get("thread") or "-", data.get("msg") or "")
            return
        if kind == "bucket":
            payload = None
            with self.lock:
                if self.run is not None and self.run.get("finished_at") is None:
                    counts = data.get("counts")
                    if isinstance(counts, dict) and any(
                            k in counts for k in ("valid", "locked", "invalid", "error")):
                        for key in ("valid", "locked", "invalid", "error"):
                            if key in counts:
                                self.run["counts"][key] = int(counts.get(key) or 0)
                    else:
                        self.run["counts"] = self._bucket_counts_locked()
                    payload = {"bucket": data.get("bucket"), "counts": dict(self.run["counts"]),
                               "run": self._run_payload()}
            if payload:
                self.publish("bucket", payload)
                self.publish("stats", {"run": payload["run"]})
            return
        if kind == "account_start":
            tag = str(data.get("tag") or "")
            now = time.time()
            with self.lock:
                entry = {
                    "tag": tag, "index": int(data.get("index") or 0), "email": "",
                    "username": str(data.get("username") or ""), "stage": "starting",
                    "status": "active", "bucket": "", "note": "",
                    "proxy": str(data.get("proxy") or "-"),
                    "country": str(data.get("country") or ""), "started": now, "updated": now,
                    "finished": None, "last_log": "", "stages": ["starting"],
                    "joined": "", "discord_id": "", "has_token": False, "ended": False,
                }
                self.accounts[tag] = entry
                payload = {"account": dict(entry), "counts": self._account_counts_locked()}
            self.publish("account", payload)
            return
        if kind in ("account_stage", "account_done"):
            tag = str(data.get("tag") or "")
            now = time.time()
            with self.lock:
                entry = self.accounts.get(tag)
                if entry is None:
                    idx = int(tag.lstrip("#")) if tag.lstrip("#").isdigit() else 0
                    entry = {
                        "tag": tag, "index": idx, "email": "", "username": "",
                        "stage": "starting", "status": "active", "bucket": "", "note": "",
                        "proxy": "-", "country": "", "started": now, "updated": now,
                        "finished": None, "last_log": "", "stages": [], "joined": "",
                        "discord_id": "", "has_token": False, "ended": False,
                    }
                    self.accounts[tag] = entry
                if kind == "account_stage":
                    stage = str(data.get("stage") or "working")
                    entry["stage"] = stage
                    if data.get("email"):
                        entry["email"] = str(data["email"])
                    if data.get("username"):
                        entry["username"] = str(data["username"])
                    if data.get("note"):
                        entry["note"] = str(data["note"])[:200]
                    if not entry["stages"] or entry["stages"][-1] != stage:
                        entry["stages"].append(stage)
                        entry["stages"] = entry["stages"][-14:]
                else:
                    bucket = str(data.get("bucket") or "error")
                    entry["status"] = bucket
                    entry["bucket"] = bucket
                    entry["stage"] = str(data.get("stage") or "done")
                    if data.get("email"):
                        entry["email"] = str(data["email"])
                    if data.get("username"):
                        entry["username"] = str(data["username"])
                    entry["note"] = str(data.get("note") or "")[:240]
                    entry["joined"] = str(data.get("joined") or "")
                    entry["discord_id"] = str(data.get("discord_id") or "")
                    entry["has_token"] = bool(data.get("has_token"))
                    entry["finished"] = now
                    entry["ended"] = True
                    if (bucket in ("valid", "locked", "invalid", "error")
                            and self.run is not None and self.run.get("finished_at") is None):
                        self.run["counts"] = self._bucket_counts_locked()
                        run_now = self._run_payload()
                    else:
                        run_now = None
                entry["updated"] = now
                payload = {"account": dict(entry), "counts": self._account_counts_locked()}
            self.publish("account", payload)
            if run_now is not None:
                self.publish("stats", {"run": run_now})
            return
        if kind == "account_end":
            tag = str(data.get("tag") or "")
            with self.lock:
                entry = self.accounts.get(tag)
                if entry is None:
                    return
                entry["ended"] = True
                entry["updated"] = time.time()
                if entry.get("status") == "active":
                    stopped = self.stop_event is not None and self.stop_event.is_set()
                    entry["status"] = "stopped" if stopped else "done"
                    if stopped:
                        entry["stage"] = "stopped"
                    if data.get("error"):
                        entry["note"] = str(data["error"])[:200]
                payload = {"account": dict(entry), "counts": self._account_counts_locked()}
            self.publish("account", payload)

    # ------------------------------------------------------------------ #
    # forge run
    # ------------------------------------------------------------------ #

    def _status_payload(self) -> dict[str, Any]:
        with self.lock:
            return {"status": self.status, "active_task": self.active_task,
                    "tool": dict(self.last_tool) if self.last_tool else None}

    def _run_payload(self) -> Optional[dict[str, Any]]:
        d = self.engine
        with self.lock:
            run = self.run
            if run is None:
                return None
            counts = dict(run.get("counts") or {})
            retrying = 0
            stats_obj = self.stats_obj
            if stats_obj is not None:
                try:
                    _ok, _locked, retry, _fail = stats_obj.snapshot()
                    retrying = int(retry)
                except Exception:
                    pass
            now = time.time()
            finished = run.get("finished_at")
            started = float(run.get("started_at") or now)
            elapsed = max(0.0, float(finished or now) - started)
            done = sum(int(counts.get(k) or 0) for k in ("valid", "locked", "invalid", "error"))
            count = int(run.get("count") or 0)
            rate = (done / elapsed * 60.0) if elapsed > 0 else 0.0
            remaining = max(0, count - done) if count else None
            eta = (remaining / (rate / 60.0)) if (remaining is not None and rate > 0) else None
            active_n = sum(1 for a in self.accounts.values() if a.get("status") == "active")
            solver_limit = 0
            solver_inflight = 0
            try:
                solver_limit = int(d.SOLVER_GATE.current_limit())
                solver_inflight = int(getattr(d.SOLVER_GATE, "inflight", 0))
            except Exception:
                pass
            return {
                "id": run.get("id"), "count": count, "started_at": started,
                "finished_at": finished, "elapsed": round(elapsed, 2),
                "rate": round(rate, 2),
                "eta": round(eta, 1) if eta is not None else None,
                "counts": counts, "retrying": retrying, "done": done,
                "remaining": remaining, "inflight": active_n,
                "solver_limit": solver_limit, "solver_inflight": solver_inflight,
                "stop_requested": bool(run.get("stop_requested")),
                "stopped": bool(run.get("stopped")),
                "summary": str(run.get("summary") or ""),
            }

    def start_forge(self, count: Optional[int]) -> dict[str, Any]:
        d = self.engine
        with self.lock:
            if self.status in ("running", "stopping", "tool"):
                raise RuntimeError("another task is already running")
            cfg, problems = _read_config(d)
            if problems:
                raise ValueError("config.json is not ready: " + "; ".join(problems))
            if count is None:
                try:
                    count = int(cfg.get("COUNT") or 0)
                except (TypeError, ValueError):
                    count = 0
            count = max(0, int(count))
            self.run_seq += 1
            self.run = {
                "id": self.run_seq, "count": count, "started_at": time.time(),
                "finished_at": None,
                "counts": {"valid": 0, "locked": 0, "invalid": 0, "error": 0},
                "stop_requested": False, "summary": "", "stopped": False,
            }
            self.last_run = None
            self.accounts.clear()
            self.stats_obj = None
            self.stop_event = threading.Event()
            self.status = "running"
            self.active_task = "forge"
            stop_event = self.stop_event
            run_payload = self._run_payload()
        self.publish("run_reset", {"run": run_payload})
        self.publish("stats", {"run": run_payload})
        self.publish("status", self._status_payload())
        threading.Thread(target=self._forge_worker, args=(cfg, count, stop_event),
                         daemon=True).start()
        return run_payload

    def stop(self) -> bool:
        with self.lock:
            if self.status != "running" or self.stop_event is None:
                return False
            self.status = "stopping"
            if self.run is not None:
                self.run["stop_requested"] = True
            ev = self.stop_event
        self.publish_log(time.time(), "warn", "web", "stop requested: cancelling in-flight accounts...")
        ev.set()
        self.publish("status", self._status_payload())
        return True

    def _run_captured(self, func, thread: str = "tool") -> Any:
        with self._stdout_lock:
            old_stdout = sys.stdout
            capture = _CaptureStream(self, thread=thread)
            sys.stdout = capture
            try:
                return func()
            finally:
                capture.flush()
                sys.stdout = old_stdout

    def _forge_worker(self, cfg: dict[str, Any], count: int,
                      stop_event: threading.Event) -> None:
        d = self.engine
        stats = d.Stats()
        self.stats_obj = stats
        self.publish_log(time.time(), "info", "web",
                         f"launching forge: {count if count else 'unlimited'} account(s)")
        threads: list[threading.Thread] = []
        launch_error = ""
        try:
            threads = d.launch_forge(cfg, count, stats, stop_event)
        except Exception as exc:
            launch_error = f"{type(exc).__name__}: {exc}"
            self.publish_log(time.time(), "err", "web", f"launch failed: {launch_error}")
        if not launch_error:
            last_pub = 0.0
            while any(t.is_alive() for t in threads):
                try:
                    d.consume_logs(stats)
                except Exception:
                    pass
                now = time.time()
                if now - last_pub >= 0.2:
                    self.publish("stats", {"run": self._run_payload()})
                    last_pub = now
                if (stop_event.is_set() and self.run is not None
                        and not self.run.get("stop_requested")):
                    self.run["stop_requested"] = True
                    self.publish("status", self._status_payload())
                time.sleep(0.08)
            try:
                d.consume_logs(stats)
            except Exception:
                pass
            if (not stop_event.is_set() and d.CFG.get("STEALTH_DRAIN_PENDING", True)
                    and d.load_join_queue()):
                self.publish_log(time.time(), "info", "web",
                                 "aged joins queued: draining due joins now")
                try:
                    self._run_captured(lambda: d.join_pending_accounts(
                        workers=max(1, int(d.CFG.get("CONCURRENCY", 3) or 3))),
                        thread="drain")
                except Exception as exc:
                    self.publish_log(time.time(), "err", "web", f"join drain error: {exc}")
        self._finish_run(stats, launch_error)

    def _finish_run(self, stats: Any, launch_error: str = "") -> None:
        with self.lock:
            if self.run is None:
                return
            self.run["finished_at"] = time.time()
            stopped = bool(self.stop_event is not None and self.stop_event.is_set()
                           and not launch_error)
            self.run["stopped"] = stopped
            settled = []
            for entry in self.accounts.values():
                if entry.get("status") == "active":
                    entry["status"] = "stopped" if stopped else "done"
                    entry["ended"] = True
                    if stopped:
                        entry["stage"] = "stopped"
                    entry["updated"] = time.time()
                    settled.append(dict(entry))
            payload = self._run_payload()
            counts = payload["counts"]
            if launch_error:
                summary = f"launch failed: {launch_error}"
            else:
                summary = (f"{payload['done']} account(s) in {payload['elapsed']:.1f}s "
                           f"({payload['rate']:.1f}/min) - {counts.get('valid', 0)} valid, "
                           f"{counts.get('locked', 0)} locked, {counts.get('invalid', 0)} invalid, "
                           f"{counts.get('error', 0)} errors"
                           + (" - stopped early" if stopped else ""))
            self.run["summary"] = summary
            payload = self._run_payload()
            self.last_run = dict(payload)
            self.status = "finished"
            self.active_task = None
            settled_counts = self._account_counts_locked()
        self.publish("stats", {"run": payload})
        for entry in settled:
            self.publish("account", {"account": entry, "counts": settled_counts})
        self.publish("done", {"run": payload, "summary": payload})
        self.publish("status", self._status_payload())
        self.publish_log(time.time(), "ok" if not launch_error else "err", "web",
                         "forge finished: " + summary)

    # ------------------------------------------------------------------ #
    # maintenance tools
    # ------------------------------------------------------------------ #

    def start_tool(self, name: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        params = params or {}
        name = str(name or "").strip().lower()
        if name not in TOOL_NAMES:
            raise ValueError(f"unknown tool: {name}")
        try:
            workers = max(1, min(64, int(params.get("workers") or 4)))
        except (TypeError, ValueError):
            workers = 4
        invite = str(params.get("invite") or "").strip()
        if name == "join" and not invite:
            raise ValueError("invite link or code is required")
        email = str(params.get("email") or "").strip()
        password = str(params.get("password") or "")
        if name == "relogin" and email and "@" not in email:
            raise ValueError("relogin email must be a valid email address")
        if name == "mail":
            if not email:
                raise ValueError("email is required for the mail tool")
            if not any(str(e.get("email") or "").strip().lower() == email.lower()
                       for e in _mailbox_entries(self.engine)):
                raise ValueError(f"{email} is not a registered mailbox - add it in the Emails tab first")
        with self.lock:
            if self.status in ("running", "stopping", "tool"):
                raise RuntimeError("another task is already running")
            self.status = "tool"
            self.active_task = f"tool:{name}"
            self._tool_name = name
            self.last_tool = {"name": name, "started_at": time.time(),
                              "finished_at": None, "rc": None, "error": ""}
            payload = self._status_payload()
        self.publish("tool_start", {"name": name, "label": TOOL_LABELS.get(name, name),
                                    "started_at": time.time()})
        self.publish("status", payload)
        threading.Thread(target=self._tool_worker, args=(name, workers, invite, email, password),
                         daemon=True).start()
        return {"ok": True, "tool": name}

    def _tool_worker(self, name: str, workers: int, invite: str,
                     email: str = "", password: str = "") -> None:
        d = self.engine
        started = time.time()
        rc: Any = 0
        error = ""
        self.publish_log(time.time(), "info", "web",
                         f"tool started: {TOOL_LABELS.get(name, name)} (workers={workers})")
        try:
            with self._stdout_lock:
                old_stdout = sys.stdout
                capture = _CaptureStream(self, thread="tool")
                sys.stdout = capture
                try:
                    if name == "check":
                        rc = d.recheck_accounts("valid", workers)
                    elif name == "recover":
                        rc = d.recheck_accounts("locked", workers)
                    elif name == "relogin":
                        if email:
                            rc = d.relogin_accounts(workers, email=email, password=password)
                        else:
                            rc = d.relogin_accounts(workers)
                    elif name == "mail":
                        rc = d.show_mailbox(email)
                    elif name == "join":
                        rc = d.join_accounts(invite, workers)
                    elif name == "join-pending":
                        rc = d.join_pending_accounts(workers)
                    elif name == "phone":
                        rc = d.phone_verify_accounts(workers)
                    elif name == "proxies":
                        pool = d.ProxyPool()
                        if not pool:
                            self.publish_log(time.time(), "warn", "tool",
                                             "no proxies configured in input/proxies.txt")
                            rc = 1
                        else:
                            lines = int(getattr(pool, "source_lines", len(pool)) or len(pool))
                            self.publish_log(time.time(), "info", "tool",
                                             f"probing {len(pool)} session(s) from {lines} line(s)...")
                            alive, total = d.check_proxy_pool(pool)
                            self.publish_log(time.time(), "ok" if alive else "warn", "tool",
                                             f"proxies alive {alive}/{total}")
                            if alive == 0:
                                self.publish_log(
                                    time.time(), "err", "tool",
                                    "all exits dead: paste a fresh proxy line into input/proxies.txt")
                            rc = 0
                finally:
                    capture.flush()
                    sys.stdout = old_stdout
        except Exception as exc:
            rc = 1
            error = str(exc)
            self.publish_log(time.time(), "err", "tool",
                             f"tool crashed: {type(exc).__name__}: {exc}")
        finished = time.time()
        with self.lock:
            self.last_tool = {"name": name, "started_at": started, "finished_at": finished,
                              "rc": rc, "error": error,
                              "duration": round(finished - started, 1)}
            self.status = "idle"
            self.active_task = None
            self._tool_name = None
            result = dict(self.last_tool)
        self.publish_log(time.time(), "ok" if rc in (0, None) else "err", "tool",
                         f"tool finished: {TOOL_LABELS.get(name, name)} rc={rc} "
                         f"({result['duration']}s)")
        self.publish("tool_done", result)
        self.publish("status", self._status_payload())

    # ------------------------------------------------------------------ #
    # data views
    # ------------------------------------------------------------------ #

    def history(self, bucket: str = "", q: str = "", limit: int = 500) -> dict[str, Any]:
        return _history_payload(self.engine, self, bucket=bucket, q=q, limit=limit)

    def snapshot(self) -> dict[str, Any]:
        d = self.engine
        with self.lock:
            run_payload = self._run_payload()
            last_run = dict(self.last_run) if self.last_run else None
            status = self.status
            active_task = self.active_task
            tool = dict(self.last_tool) if self.last_tool else None
            accounts = [dict(a) for a in list(self.accounts.values())[-300:]]
            account_counts = self._account_counts_locked()
            logs = list(self.logs)[-400:]
            seq = self.seq
        cfg, problems = _read_config(d)
        proxies = _proxies_payload(d)
        mailboxes = _mailboxes_payload(d)
        history = _load_history(d, self)
        queue_items: list[dict[str, Any]] = []
        try:
            queue_items = d.load_join_queue()
        except Exception:
            pass
        now = time.time()
        due_list: list[float] = []
        for item in queue_items:
            try:
                due_list.append(float(item.get("due_at") or 0))
            except (TypeError, ValueError):
                due_list.append(0.0)
        join_queue = {
            "pending": len(queue_items),
            "due": sum(1 for x in due_list if x <= now),
            "next_in": round(max(0.0, min(due_list) - now), 1) if due_list else None,
        }
        return {
            "version": str(getattr(d, "VERSION", "")),
            "now": now,
            "status": status,
            "active_task": active_task,
            "run": run_payload,
            "last_run": last_run,
            "tool": tool,
            "accounts": accounts,
            "account_counts": account_counts,
            "logs": logs,
            "seq": seq,
            "config": _config_summary(d, cfg),
            "config_detail": _config_detail(d, cfg, problems),
            "health": _health(cfg, problems, proxies, mailboxes),
            "proxies": proxies,
            "mailboxes": mailboxes,
            "history": {"total": history["total"], "buckets": history["buckets"],
                        "latest": history["latest"]},
            "join_queue": join_queue,
            "files": _files_info(d),
            "paths": {"config": d.CONFIG_PATH, "input": d.INPUT_DIR, "output": d.OUTPUT_DIR},
        }


def make_handler(hub: WebHub, engine, html_bytes: bytes):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "DOOMBOT-Dashboard"
        sys_version = ""

        def log_message(self, fmt, *args):  # keep the terminal clean
            pass

        def _send(self, code: int, body, ctype: str) -> None:
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def _json(self, code: int, obj: Any) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str),
                       "application/json; charset=utf-8")

        def _body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            if length <= 0:
                return {}
            try:
                raw = self.rfile.read(min(length, 1_000_000))
            except OSError:
                return {}
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            try:
                parsed = urlsplit(self.path)
                path = parsed.path
                qs = parse_qs(parsed.query)
                if path in ("/", "/index.html"):
                    self._send(200, html_bytes, "text/html; charset=utf-8")
                elif path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif path == "/api/state":
                    self._json(200, hub.snapshot())
                elif path == "/api/events":
                    self._sse()
                elif path == "/api/history":
                    bucket = (qs.get("bucket") or [""])[0]
                    q = (qs.get("q") or [""])[0]
                    try:
                        limit = int((qs.get("limit") or ["500"])[0])
                    except (TypeError, ValueError):
                        limit = 500
                    self._json(200, hub.history(bucket=bucket, q=q, limit=limit))
                elif path == "/api/proxies":
                    self._json(200, _proxies_payload(engine))
                elif path == "/api/mailboxes":
                    self._json(200, _mailboxes_payload(engine))
                elif path == "/api/logs":
                    with hub.lock:
                        logs = list(hub.logs)[-2000:]
                    self._json(200, {"logs": logs})
                else:
                    self._json(404, {"ok": False, "error": "not found"})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:
                try:
                    self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass

        def _sse(self) -> None:
            q = hub.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.wfile.write(b"retry: 1500\n\n")
                self.wfile.flush()
                while True:
                    try:
                        evt = q.get(timeout=12.0)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    payload = json.dumps(evt, ensure_ascii=False, default=str)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            except Exception:
                pass
            finally:
                hub.unsubscribe(q)
                self.close_connection = True

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            body = self._body()
            try:
                if path == "/api/start":
                    raw_count = body.get("count")
                    if raw_count is None or raw_count == "":
                        count: Optional[int] = None
                    else:
                        try:
                            count = int(raw_count)
                        except (TypeError, ValueError):
                            raise ValueError("count must be an integer (0 = unlimited)")
                        if count < 0:
                            raise ValueError("count must be >= 0")
                    run = hub.start_forge(count)
                    self._json(200, {"ok": True, "run": run})
                elif path == "/api/stop":
                    self._json(200, {"ok": True, "stopping": hub.stop()})
                elif path == "/api/tool":
                    res = hub.start_tool(str(body.get("name") or ""), body)
                    self._json(200, res)
                elif path == "/api/proxies/check":
                    res = hub.start_tool("proxies", body)
                    self._json(200, res)
                elif path == "/api/mailboxes":
                    item = _upsert_mailbox(engine, body)
                    self._json(200, {"ok": True, "item": item,
                                     "mailboxes": _mailboxes_payload(engine)})
                elif path == "/api/mailboxes/delete":
                    res = _delete_mailbox(engine, str(body.get("email") or ""))
                    res["mailboxes"] = _mailboxes_payload(engine)
                    self._json(200, res)
                elif path == "/api/mailboxes/requeue":
                    res = _requeue_mailbox(engine, str(body.get("email") or ""))
                    res["mailboxes"] = _mailboxes_payload(engine)
                    self._json(200, res)
                elif path == "/api/mailboxes/fetch":
                    res = _fetch_mailbox(engine, str(body.get("email") or ""),
                                         body.get("limit", 10))
                    self._json(200, res)
                else:
                    self._json(404, {"ok": False, "error": "not found"})
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
            except RuntimeError as exc:
                self._json(409, {"ok": False, "error": str(exc)})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:
                try:
                    self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass

    return Handler


def _find_server(handler, port: int):
    last_err: Optional[Exception] = None
    for candidate in range(port, port + 30):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            server.daemon_threads = True
            return server, candidate
        except OSError as exc:
            last_err = exc
    raise OSError(f"no free port in {port}..{port + 29}: {last_err}")


def _load_page(engine) -> bytes:
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "web", "index.html")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            html = fh.read()
    except OSError:
        html = ("<!doctype html><title>DOOMBOT</title><body style=\"background:#050807;color:#3ef07c;"
                "font-family:monospace;padding:40px\"><h1>DOOMBOT dashboard</h1>"
                "<p>web/index.html is missing next to dashboard.py.</p></body>")
    return html.replace("__VERSION__", str(getattr(engine, "VERSION", ""))).encode("utf-8")


def launch_web(engine, port: int = 8765, open_browser: bool = True) -> int:
    hub = WebHub(engine)
    engine.EVENT_SINK = hub.on_event
    html_bytes = _load_page(engine)
    handler = make_handler(hub, engine, html_bytes)
    try:
        port = int(os.environ.get("DOOMBOT_PORT") or port or 8765)
    except (TypeError, ValueError):
        port = 8765
    port = max(1024, min(65535, port))
    try:
        server, actual_port = _find_server(handler, port)
    except OSError as exc:
        engine.EVENT_SINK = None
        sys.stdout.write(f"\n  [x] dashboard could not bind: {exc}\n\n")
        sys.stdout.flush()
        return 1
    url = f"http://127.0.0.1:{actual_port}/"
    try:
        sys.stdout.write(
            f"\n  {getattr(engine, 'DOOM', '')}{getattr(engine, 'BOLD', '')}DOOMBOT dashboard"
            f"{getattr(engine, 'RESET', '')}  {url}\n"
            f"  {getattr(engine, 'GREY', '')}forge control + live view + accounts + proxies + "
            f"tools + config{getattr(engine, 'RESET', '')}\n"
            f"  {getattr(engine, 'GREY', '')}config: {engine.CONFIG_PATH}"
            f"{getattr(engine, 'RESET', '')}\n"
            f"  {getattr(engine, 'GREY', '')}Ctrl+C stops the server{getattr(engine, 'RESET', '')}\n\n")
        sys.stdout.flush()
    except Exception:
        print(f"DOOMBOT dashboard: {url}")
    hub.publish_log(time.time(), "info", "web",
                    f"dashboard online at {url} (doombot {getattr(engine, 'VERSION', '?')})")
    if open_browser:
        def _open() -> None:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Timer(0.7, _open).start()
    try:
        server.serve_forever(poll_interval=0.35)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            hub.stop()
        except Exception:
            pass
        engine.EVENT_SINK = None
        try:
            server.server_close()
        except Exception:
            pass
        try:
            sys.stdout.write("\n  dashboard closed\n\n")
            sys.stdout.flush()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    import doombot as _engine
    raise SystemExit(launch_web(_engine))
