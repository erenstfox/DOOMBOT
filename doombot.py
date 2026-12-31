#!/usr/bin/env python3
"""
DOOMBOT - Discord account forge with a terminal dashboard.

One file: engine + interface.
  python doombot.py           interactive forge
  python doombot.py --check   re-verify tokens in output/valid.txt
  python doombot.py --recover re-check tokens in output/locked.txt
  python doombot.py --relogin re-login dead accounts in output/invalid.txt
  python doombot.py --mail <email> print recent mail + Discord login links for a registered mailbox
  python doombot.py --join <invite> make valid.txt tokens join a server invite
  python doombot.py --phone   phone-verify gated tokens in output/locked.txt
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import html
import imaplib
import inspect
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import ssl
import string
import struct
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from email import policy as email_policy
from email.parser import BytesParser
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

import requests
import urllib3

try:
    import tls_client
except ImportError:
    tls_client = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

VERSION = "2.2"

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
INPUT_DIR = os.path.join(HERE, "input")
OUTPUT_DIR = os.path.join(HERE, "output")
BUILD_CACHE_PATH = os.path.join(INPUT_DIR, "build_cache.json")

DISCORD = "https://discord.com"
API = DISCORD + "/api/v9"
REGISTER_URL = DISCORD + "/register"
LOGIN_URL = DISCORD + "/login"
VERIFY_URL = DISCORD + "/verify"
CLIENT_BUILD = 700817  # fallback; refreshed live from discord.com at startup
HCAPTCHA_FALLBACK_SITEKEY = "a9b5fb07-92ff-493f-86fe-352a2803b3df"
NONECAP_BASE = "https://api.nonecap.com"
ANYSOLVER_BASE = "https://api.anysolver.com"
ARTIX_BASE = "https://api.artix.artixsolv.com"
RECEIVESMSCO_BASE = "https://receivesms.co"
NUMBERPANEL_BASE = "https://api.numberpanel.tech"
PHONE_CHANGE_REASONS = ("user_action_required", "user_settings_update", "guild_phone_required",
                        "mfa_phone_update", "contact_sync")

DEFAULTS: dict[str, Any] = {
    "MAIL_PROVIDER": "tempmail", "TEMPMAIL_BASE": "https://mecx.shop",
    "TEMPMAIL_DOMAIN": "", "OUTBOUND_PROXY": "",
    "TEMPMAILIO_BASE": "https://api.internal.temp-mail.io/api", "TEMPMAILIO_DOMAIN": "",
    "MAILCOW_KEY": "", "MAILCOW_HOST": "", "MAILCOW_DOMAIN": "",
    "HOTMAIL007_KEY": "", "HOTMAIL007_PRODUCT_ID": 0, "HOTMAIL007_AUTO_BUY": False,
    "HOTMAIL007_BUY_QUANTITY": 10, "HOTMAIL007_BASE": "https://gapi.hotmail007.com",
    "CAPTCHA_SOLVER": "nonecap", "CAPTCHA_SOLVE_ATTEMPTS": 3, "WARMUP_REGISTER": True,
    "ANYSOLVER_KEY": "", "NONECAP_KEY": "", "ARTIX_KEY": "", "ACCOUNT_TIMEOUT": 420,
    "VERIFY_SOLVE_DEADLINE": 150, "LOGIN_LOCATION_TIMEOUT": 90,
    "CONCURRENCY": 3, "TELEMETRY_MODE": "fast",
    "GATEWAY_WARMUP_SECONDS": 20, "REQUEST_SETTLE_SECONDS": 3,
    "REQUEST_RECHECK_SECONDS": 5, "HUMANIZE": False, "COUNT": 10, "REAL_NAMES": True,
    "WARMUP_ASSETS": True, "POST_VERIFY_WARMUP": True, "PROXY_CHECK": True,
    "HUMANIZE_SCALE": 1.0, "BAD_PROXY_COOLDOWN": 600, "BURNED_PROXY_COOLDOWN": 900,
    "AUTO_JOIN_INVITE": "",
    # turbo: FAST_MODE strips every artificial pause; the solver gate self-tunes
    # simultaneous captcha solves to the NoneCap account's real concurrency cap
    "FAST_MODE": False, "CAPTCHA_CONCURRENCY": 50, "CAPTCHA_START_CONCURRENCY": 0,
    "START_STAGGER_SECONDS": 0.25, "WORKER_GAP_SECONDS": 0.1,
    "STICKY_SESSIONS": 10, "STICKY_MINUTES": 30,
    "GATE_ACTION_PROBE": True, "GATEWAY_IDENTIFY": True,
    # stealth layer: one fresh exit per registration, identity ledger, human cadence
    "STEALTH": True, "STEALTH_EXIT_COOLDOWN": 3600, "STEALTH_WAIT_FOR_EXIT": True,
    "STEALTH_EMAIL_DELAY": 30, "STEALTH_BOOT_DELAY": 6, "STEALTH_JOIN_DELAY": 15,
    # human timeline: idle gateway presence before joining, account aging before the
    # invite join (queue -> --join-pending / auto-drain), 40002 exit feedback
    "STEALTH_PRESENCE_SECONDS": 45, "STEALTH_JOIN_AGE_MIN": 0, "STEALTH_JOIN_AGE_MAX": 0,
    "STEALTH_SMITE_COOLDOWN": 7200, "STEALTH_DRAIN_PENDING": True,
    # phone verification (clears the 40002 phone gate); off until PHONE_VERIFY is enabled
    "PHONE_VERIFY": False, "PHONE_PROVIDER": "receivesms", "PHONE_COUNTRIES": "",
    "PHONE_MAX_NUMBERS": 4, "PHONE_SMS_TIMEOUT": 180, "PHONE_POLL_INTERVAL": 5,
    "PHONE_CHANGE_REASON": "user_action_required", "PHONE_NUMBER_COOLDOWN": 86400,
    "PHONE_RECEIVESMS_BASE": RECEIVESMSCO_BASE,
    "NUMBERPANEL_API_KEY": "", "NUMBERPANEL_BASE": NUMBERPANEL_BASE,
    "NUMBERPANEL_SERVICE": "discord", "NUMBERPANEL_COUNTRY": "random",
}

VALID_PROVIDERS = ("tempmail", "tempmailio", "mailcow", "hotmail007")
VALID_SOLVERS = ("nonecap", "anysolver", "artix", "none")
VALID_PHONE_PROVIDERS = ("receivesms", "numberpanel", "none")

CFG: dict[str, Any] = {}
TELEMETRY = "fast"
VERBOSE = False
_LOCK = threading.RLock()
# optional observer (web dashboard) hooked in --web mode; no-op for the CLI
EVENT_SINK: Optional[Any] = None


def emit(kind: str, **data: Any) -> None:
    """Broadcast a live engine event to EVENT_SINK (dashboard); silent when unset."""
    sink = EVENT_SINK
    if sink is None:
        return
    try:
        sink(kind, data)
    except Exception:
        pass

# --------------------------------------------------------------------------- #
# colour
# --------------------------------------------------------------------------- #

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DOOM = "\x1b[38;5;35m"        # royal green
DOOM_SOFT = "\x1b[38;5;29m"   # deep green, secondary
CYAN = "\x1b[38;5;51m"
GREEN = "\x1b[38;5;41m"
YELLOW = "\x1b[38;5;221m"
RED = "\x1b[38;5;210m"
GREY = "\x1b[38;5;243m"


def enable_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(handle, ctypes.byref(mode)):
            k32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        # stdin: disable QuickEdit so a click in the console to focus it doesn't drop into
        # "Select" mode, freeze output and swallow typed digits / Enter at the prompts
        in_handle = k32.GetStdHandle(-10)
        in_mode = ctypes.c_uint32()
        if k32.GetConsoleMode(in_handle, ctypes.byref(in_mode)):
            k32.SetConsoleMode(in_handle, (in_mode.value | 0x0080) & ~0x0040)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# logging (routed into the dashboard)
# --------------------------------------------------------------------------- #

LOGQ: queue.Queue = queue.Queue()


def log(msg: str, tag: str = "info", thread: str = "-") -> None:
    now = time.time()
    LOGQ.put((now, tag, thread, msg))
    if EVENT_SINK is not None:
        emit("log", ts=now, tag=tag, thread=thread, msg=str(msg))


def ok(msg: str, t: str = "-") -> None:
    log(msg, "ok", t)


def err(msg: str, t: str = "-") -> None:
    log(msg, "err", t)


def warn(msg: str, t: str = "-") -> None:
    log(msg, "warn", t)


def dbg(msg: str, t: str = "-") -> None:
    if VERBOSE:
        log(msg, "dim", t)


def trace(msg: str, t: str = "-") -> None:
    if TELEMETRY != "fast":
        log(msg, "dim", t)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return bool(value)


def load_config(path: str) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            raw = {}
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
    cfg["MAIL_PROVIDER"] = str(cfg["MAIL_PROVIDER"]).strip().lower()
    cfg["CAPTCHA_SOLVER"] = str(cfg["CAPTCHA_SOLVER"]).strip().lower()
    cfg["TELEMETRY_MODE"] = str(cfg["TELEMETRY_MODE"]).strip().lower() or "fast"
    cfg["AUTO_JOIN_INVITE"] = str(cfg.get("AUTO_JOIN_INVITE") or "").strip()
    cfg["PHONE_PROVIDER"] = str(cfg.get("PHONE_PROVIDER") or "receivesms").strip().lower()
    cfg["PHONE_COUNTRIES"] = ",".join(c.strip().upper() for c in str(cfg.get("PHONE_COUNTRIES") or "").split(",") if c.strip())
    cfg["PHONE_CHANGE_REASON"] = str(cfg.get("PHONE_CHANGE_REASON") or "").strip().lower()
    cfg["NUMBERPANEL_API_KEY"] = str(cfg.get("NUMBERPANEL_API_KEY") or "").strip()
    cfg["NUMBERPANEL_SERVICE"] = (",".join(s.strip().lower() for s in
                                            str(cfg.get("NUMBERPANEL_SERVICE") or "").split(",") if s.strip())
                                   or "discord")
    cfg["NUMBERPANEL_COUNTRY"] = str(cfg.get("NUMBERPANEL_COUNTRY") or "random").strip().lower() or "random"
    # null / numeric values in config.json must never crash provider constructors (.strip/.rstrip)
    for key in ("TEMPMAIL_BASE", "TEMPMAIL_DOMAIN", "TEMPMAILIO_BASE", "TEMPMAILIO_DOMAIN",
                "MAILCOW_KEY", "MAILCOW_HOST", "MAILCOW_DOMAIN", "HOTMAIL007_KEY", "HOTMAIL007_BASE",
                "ANYSOLVER_KEY", "NONECAP_KEY", "ARTIX_KEY", "OUTBOUND_PROXY",
                "PHONE_RECEIVESMS_BASE", "NUMBERPANEL_BASE"):
        value = cfg.get(key)
        cfg[key] = "" if value is None else str(value).strip()
    try:
        cfg["HOTMAIL007_PRODUCT_ID"] = max(0, int(cfg.get("HOTMAIL007_PRODUCT_ID") or 0))
    except (TypeError, ValueError):
        cfg["HOTMAIL007_PRODUCT_ID"] = 0
    if cfg["MAIL_PROVIDER"] not in VALID_PROVIDERS:
        cfg["MAIL_PROVIDER"] = "tempmail"
    if cfg["CAPTCHA_SOLVER"] not in VALID_SOLVERS:
        cfg["CAPTCHA_SOLVER"] = "nonecap"
    if cfg["PHONE_PROVIDER"] not in VALID_PHONE_PROVIDERS:
        cfg["PHONE_PROVIDER"] = "receivesms"
    if cfg["PHONE_CHANGE_REASON"] not in PHONE_CHANGE_REASONS:
        cfg["PHONE_CHANGE_REASON"] = "user_action_required"
    for key in ("CONCURRENCY", "CAPTCHA_SOLVE_ATTEMPTS", "HOTMAIL007_BUY_QUANTITY", "COUNT"):
        try:
            cfg[key] = max(0 if key == "COUNT" else 1, int(cfg[key]))
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    for key in ("ACCOUNT_TIMEOUT", "VERIFY_SOLVE_DEADLINE", "GATEWAY_WARMUP_SECONDS",
                "LOGIN_LOCATION_TIMEOUT"):
        try:
            cfg[key] = max(0, int(cfg[key]))
        except (TypeError, ValueError):
            cfg[key] = int(DEFAULTS[key])
    for key in ("REQUEST_SETTLE_SECONDS", "REQUEST_RECHECK_SECONDS",
                "START_STAGGER_SECONDS", "WORKER_GAP_SECONDS"):
        try:
            cfg[key] = max(0.0, float(cfg[key]))
        except (TypeError, ValueError):
            cfg[key] = float(DEFAULTS[key])
    for key, lo, hi in (("STICKY_SESSIONS", 1, 64), ("STICKY_MINUTES", 1, 1440),
                        ("CAPTCHA_CONCURRENCY", 1, 500), ("CAPTCHA_START_CONCURRENCY", 0, 500),
                        ("PHONE_MAX_NUMBERS", 1, 10), ("PHONE_SMS_TIMEOUT", 15, 900),
                        ("PHONE_POLL_INTERVAL", 2, 60), ("PHONE_NUMBER_COOLDOWN", 0, 604800),
                        ("STEALTH_EXIT_COOLDOWN", 0, 86400), ("STEALTH_EMAIL_DELAY", 0, 600),
                        ("STEALTH_BOOT_DELAY", 0, 120), ("STEALTH_JOIN_DELAY", 0, 600),
                        ("STEALTH_PRESENCE_SECONDS", 0, 600), ("STEALTH_JOIN_AGE_MIN", 0, 1440),
                        ("STEALTH_JOIN_AGE_MAX", 0, 2880), ("STEALTH_SMITE_COOLDOWN", 0, 86400)):
        try:
            cfg[key] = min(hi, max(lo, int(cfg[key])))
        except (TypeError, ValueError):
            cfg[key] = int(DEFAULTS[key])
    if cfg["STEALTH_JOIN_AGE_MAX"] < cfg["STEALTH_JOIN_AGE_MIN"]:
        cfg["STEALTH_JOIN_AGE_MAX"] = cfg["STEALTH_JOIN_AGE_MIN"]
    for key in ("WARMUP_ASSETS", "WARMUP_REGISTER", "POST_VERIFY_WARMUP", "PROXY_CHECK",
                "HUMANIZE", "HOTMAIL007_AUTO_BUY", "GATE_ACTION_PROBE", "GATEWAY_IDENTIFY",
                "PHONE_VERIFY", "STEALTH", "STEALTH_WAIT_FOR_EXIT", "STEALTH_DRAIN_PENDING",
                "REAL_NAMES", "FAST_MODE"):
        cfg[key] = _as_bool(cfg[key])
    try:
        cfg["HUMANIZE_SCALE"] = min(3.0, max(0.1, float(cfg["HUMANIZE_SCALE"])))
    except (TypeError, ValueError):
        cfg["HUMANIZE_SCALE"] = 1.0
    return cfg


def _is_set(value: Any) -> bool:
    """True when a config value is a real credential, not empty or a placeholder."""
    if value is None:
        return False
    if isinstance(value, str):
        text = value.strip()
        return bool(text) and not text.upper().startswith("YOUR_") and "HERE" not in text.upper()
    if isinstance(value, (int, float)):
        return value > 0
    return bool(value)


def config_report(cfg: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    provider, solver = cfg["MAIL_PROVIDER"], cfg["CAPTCHA_SOLVER"]
    usable = {
        "tempmail": _is_set(cfg["TEMPMAIL_BASE"]),
        "tempmailio": _is_set(cfg["TEMPMAILIO_BASE"]),
        "mailcow": all(_is_set(cfg[k]) for k in ("MAILCOW_KEY", "MAILCOW_HOST", "MAILCOW_DOMAIN")),
        "hotmail007": _is_set(cfg["HOTMAIL007_KEY"]),
    }
    if not usable[provider]:
        problems.append(f"provider '{provider}' has no credentials")
    if not any(usable.values()):
        problems.append("no email provider configured")
    if solver == "nonecap" and not _is_set(cfg["NONECAP_KEY"]):
        problems.append("NONECAP_KEY is empty")
    if solver == "anysolver" and not _is_set(cfg["ANYSOLVER_KEY"]):
        problems.append("ANYSOLVER_KEY is empty")
    if solver == "artix" and not _is_set(cfg["ARTIX_KEY"]):
        problems.append("ARTIX_KEY is empty")
    if provider == "hotmail007" and not cfg["HOTMAIL007_PRODUCT_ID"]:
        problems.append("HOTMAIL007_PRODUCT_ID is 0")
    return problems


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


class Humanizer:
    """Organic per-account pacing: lognormal think time, typing cadence, Fitts-law clicks, idle breaks."""

    MEDIANS = {
        "micro": 0.09, "click": 0.22, "move": 0.28, "read": 1.5, "page": 2.4,
        "form": 3.2, "submit": 0.7, "captcha": 2.6, "mail": 1.6, "idle": 9.0,
    }

    def __init__(self) -> None:
        self.enabled = bool(CFG.get("HUMANIZE"))
        base_scale = float(CFG.get("HUMANIZE_SCALE", 1.0) or 1.0)
        if CFG.get("FAST_MODE"):
            self.scale = 0.0
        else:
            self.scale = base_scale if self.enabled else min(0.22, base_scale)
        self.rng = random.Random()
        self.pace = self.rng.uniform(0.82, 1.28)

    def think(self, kind: str = "read", mult: float = 1.0) -> float:
        median = self.MEDIANS.get(kind, 1.0) * mult * self.pace
        sigma = 0.52 if kind in ("read", "page", "form", "idle", "mail") else 0.34
        value = median * math.exp(self.rng.gauss(0.0, sigma) - 0.5 * sigma * sigma)
        value = min(max(value, median * 0.35), median * 3.2)
        wait = value * self.scale
        if wait > 0:
            time.sleep(wait)
        return wait

    def move(self, distance: Optional[float] = None, target: Optional[float] = None) -> float:
        dist = distance if distance is not None else self.rng.uniform(90, 950)
        width = target if target is not None else self.rng.uniform(28, 160)
        fitts = 0.14 + 0.16 * math.log2(dist / width + 1.0)
        value = max(0.06, fitts * self.pace * (1.0 + self.rng.gauss(0.0, 0.05)))
        wait = value * self.scale
        time.sleep(wait)
        return wait

    def click(self) -> None:
        self.move()
        time.sleep(self.rng.uniform(0.045, 0.13) * self.pace * self.scale)
        self.think("micro")

    def _type_raw(self, text: str) -> float:
        total = 0.0
        prev = ""
        for ch in text:
            gap = self.rng.gammavariate(4.0, 0.024)
            if ch == " ":
                gap *= 1.15
            if prev and prev.isdigit() != ch.isdigit():
                gap += self.rng.uniform(0.03, 0.12)
            if ch in "@._-!$#%^&*":
                gap += self.rng.uniform(0.08, 0.28)
            if self.rng.random() < 0.035:
                gap += self.rng.uniform(0.18, 0.65)
            total += gap
            prev = ch
        return total

    def type_text(self, text: str) -> float:
        wait = self._type_raw(text) * self.pace * self.scale
        time.sleep(wait)
        return wait

    def type_form(self, fields: list[str]) -> float:
        raw = 0.0
        for i, text in enumerate(fields):
            if i:
                raw += self.rng.uniform(0.35, 0.95)
            raw += self._type_raw(text)
        wait = raw * self.pace * self.scale
        time.sleep(wait)
        return wait

    def have_break(self, chance: float = 0.04) -> None:
        if self.enabled and self.rng.random() < chance:
            self.think("idle", self.rng.uniform(0.6, 1.6))


def humanize(base: float = 1.0) -> None:
    if CFG.get("FAST_MODE"):
        return
    scale = 1.0 if CFG.get("HUMANIZE") else 0.22
    time.sleep(max(0.0, base * random.lognormvariate(0.1, 0.45) * scale))


def rand_str(n: int, alphabet: str = string.ascii_lowercase + string.digits) -> str:
    return "".join(random.choice(alphabet) for _ in range(n))


def rand_hex(n: int) -> str:
    return rand_str(n, "0123456789abcdef")


def rand_fingerprint() -> str:
    """Discord's experiment fingerprint shape: snowflake + '.' + 27 base64url chars."""
    return (f"{random.randint(10**18, (1 << 63) - 1)}."
            f"{rand_str(27, string.ascii_letters + string.digits + '-_')}")


def rand_installation() -> str:
    return rand_fingerprint()


# real given/family names as they appear on real people's profiles (lowercase for handles)
FIRST_NAMES = (
    "emma", "olivia", "sophia", "isabella", "mia", "charlotte", "amelia", "harper", "evelyn",
    "abigail", "emily", "elizabeth", "sofia", "avery", "ella", "scarlett", "grace", "chloe",
    "victoria", "riley", "aria", "lily", "aubrey", "zoey", "penelope", "layla", "nora",
    "camila", "hannah", "addison", "eleanor", "natalie", "luna", "savannah", "brooklyn", "leah",
    "zoe", "stella", "hazel", "ellie", "paisley", "audrey", "skylar", "claire", "lucy", "anna",
    "samantha", "caroline", "kennedy", "maya", "willow", "kinsley", "naomi", "aaliyah", "elena",
    "sarah", "ariana", "allison", "gabriella", "alice", "madelyn", "cora", "ruby", "eva",
    "serenity", "autumn", "adeline", "hailey", "gianna", "valentina", "isla", "eliana", "quinn",
    "nevaeh", "ivy", "sadie", "piper", "lydia", "alexa", "josephine", "emery", "julia",
    "delilah", "arianna", "kaylee", "paige", "rylee", "emersyn", "margaret", "brielle", "rachel",
    "liliana", "melody", "jade", "mackenzie", "brianna", "june", "molly", "priya", "ananya",
    "aisha", "fatima", "mei", "yuna", "jiwoo", "leila", "dalia", "ines", "beatriz", "valeria",
    "camille", "margot", "talia", "esme", "freya", "astrid", "maren", "sloane", "diana",
    "tessa", "clara", "iris", "lena", "vera", "lyra", "maeve", "wren", "dahlia", "nadia",
    "liam", "noah", "oliver", "elijah", "james", "william", "benjamin", "lucas", "henry",
    "theodore", "jack", "levi", "alexander", "jackson", "mateo", "daniel", "michael", "mason",
    "sebastian", "ethan", "logan", "owen", "samuel", "jacob", "asher", "aiden", "john",
    "joseph", "wyatt", "david", "leo", "luke", "julian", "hudson", "gabriel", "carter",
    "matthew", "maverick", "lincoln", "isaac", "anthony", "dylan", "grayson", "thomas",
    "jayden", "caleb", "nathan", "ryan", "isaiah", "adrian", "christopher", "joshua", "eli",
    "andrew", "cooper", "nolan", "hunter", "rowan", "easton", "connor", "landon", "roman",
    "miles", "cameron", "ezekiel", "colton", "theo", "marcus", "milo", "ezra", "finn", "cole",
    "seth", "otto", "nico", "axel", "drew", "kai", "silas", "reid", "philip", "hugo",
    "arjun", "rohan", "vikram", "rahul", "omar", "ali", "hassan", "yusuf", "tariq", "kenji",
    "haruto", "ren", "minho", "jin", "wei", "chen", "diego", "santiago", "javier", "andres",
    "luca", "matteo", "leon", "felix", "oscar", "arthur", "george", "edward", "harry", "sam",
    "adam", "max", "ben", "tom", "nick", "chris", "matt", "alex", "dan", "joe",
)

LAST_NAMES = (
    "smith", "johnson", "williams", "brown", "jones", "garcia", "miller", "davis", "rodriguez",
    "martinez", "hernandez", "lopez", "gonzalez", "wilson", "anderson", "thomas", "taylor",
    "moore", "jackson", "martin", "lee", "perez", "thompson", "white", "harris", "sanchez",
    "clark", "ramirez", "lewis", "robinson", "walker", "young", "allen", "king", "wright",
    "scott", "torres", "nguyen", "hill", "flores", "green", "adams", "nelson", "baker",
    "hall", "rivera", "campbell", "mitchell", "carter", "roberts", "gomez", "phillips",
    "evans", "turner", "diaz", "parker", "cruz", "edwards", "collins", "reyes", "stewart",
    "morris", "morales", "murphy", "cook", "rogers", "gutierrez", "ortiz", "morgan", "cooper",
    "peterson", "bailey", "reed", "kelly", "howard", "ramos", "kim", "cox", "ward",
    "richardson", "watson", "brooks", "chavez", "wood", "bennett", "gray", "mendoza", "ruiz",
    "hughes", "price", "alvarez", "castillo", "sanders", "patel", "myers", "long", "ross",
    "foster", "jimenez", "powell", "jenkins", "perry", "russell", "sullivan", "bell", "coleman",
    "butler", "henderson", "barnes", "gonzales", "fisher", "vasquez", "simmons", "romero",
    "jordan", "patterson", "alexander", "hamilton", "graham", "reynolds", "griffin", "wallace",
    "moreno", "west", "cole", "hayes", "bryant", "herrera", "gibson", "ellis", "tran", "medina",
    "aguilar", "stevens", "murray", "ford", "castro", "marshall", "owens", "harrison",
    "fernandez", "mcdonald", "woods", "washington", "kennedy", "wells", "vargas", "henry",
    "chen", "freeman", "webb", "tucker", "guzman", "burns", "crawford", "olson", "simpson",
    "porter", "hunter", "gordon", "mendez", "silva", "shaw", "snyder", "mason", "dixon",
    "munoz", "hunt", "hicks", "holmes", "palmer", "wagner", "black", "robertson", "boyd",
    "rose", "stone", "salazar", "fox", "warren", "mills", "meyer", "rice", "schmidt", "garza",
    "daniels", "ferguson", "nichols", "stephens", "soto", "mora", "hoffman", "holland",
    "peters", "dean", "sims", "hart", "reid", "fuller", "knight", "carr", "lawson", "lynch",
    "dunn", "perkins", "hudson", "larson", "hansen", "wu", "zhang", "wang", "li", "liu",
    "yang", "huang", "zhao", "zhou", "xu", "sun", "zhu", "guo", "lin", "gao", "luo", "zheng",
    "liang", "xie", "tang", "dong", "xiao", "cheng", "cao", "yuan", "deng", "shen", "peng",
    "su", "lu", "jiang", "cai", "jia", "ding", "wei", "xue", "ye", "yan", "du", "dai",
    "xia", "zhong", "tian", "ren", "fan", "fang", "shi", "yao", "pan", "zou", "xiong", "jin",
    "hao", "kong", "bai", "cui", "kuang", "mao", "qiu", "qin", "singh", "kumar", "sharma",
    "gupta", "verma", "reddy", "rao", "nair", "desai", "mehta", "chopra", "kaur", "ali",
    "ahmed", "khan", "hussain", "rahman", "islam", "hossain", "karim", "malik", "sheikh",
    "park", "choi", "jung", "kang", "cho", "yoon", "jang", "lim", "han", "oh", "seo", "shin",
    "kwon", "hwang", "ahn", "song", "hong", "sato", "suzuki", "takahashi", "tanaka",
    "watanabe", "ito", "yamamoto", "nakamura", "kobayashi", "kato", "yoshida", "yamada",
    "sasaki", "yamaguchi", "matsumoto", "inoue", "kimura", "hayashi", "shimizu", "yamazaki",
    "mori", "abe", "ikeda", "hashimoto", "ishikawa", "ogawa", "goto", "okada", "hasegawa",
    "murakami", "kondo", "ishii", "saito", "sakamoto", "endo", "aoki", "fujii", "nishimura",
    "fukuda", "oka", "miura", "fujiwara", "okamoto", "matsuda", "nakagawa", "nakano",
    "harada", "ono", "tamura", "takeuchi", "kaneko", "wada", "nakayama", "ishida", "uesugi",
    "morita", "hara", "shibata", "sakai", "kudo", "yokoyama", "miyazaki", "miyamoto",
    "uchida", "takagi", "ando", "taniguchi", "ohara", "matsui", "iwasaki", "kubo", "sakurai",
    "ichikawa", "noguchi", "kataoka", "fujita", "ozawa", "kawamura",
    "nishida", "hirano", "kawahara", "kaneda", "matsuo", "kuroda", "sugiyama",
    "kurokawa", "sugimoto", "arai", "kawasaki", "kikuchi", "toyoda", "honda", "yoshikawa",
    "aoyama", "hirose", "kawai", "kitamura", "maeda", "matsumura", "nagai",
    "nakanishi", "okabe", "sakaguchi", "shimada", "takeda", "tanabe", "tokuda", "tsuchiya",
    "uchiyama", "yagi", "yokota", "yoshimura",
)

USERNAME_WORDS = ("northpines", "quietfox", "saltwater", "nightowl", "redwood", "silvermoon",
                  "cinder", "driftwood", "evergreen", "fable", "granite", "halcyon", "indigo",
                  "juniper", "kestrel", "lantern", "mosaic", "nimbus", "orchard", "pebble",
                  "quartz", "ripple", "sable", "thicket", "umber", "velvet", "willow", "zephyr",
                  "frostline", "harbor", "ivory", "jasper", "kettle", "lumen", "meadow",
                  "nebula", "opal", "prairie", "quarry", "riverbend", "sparrow", "timber",
                  "upland", "voyager", "wander", "yarrow", "zenith", "amber", "birch", "cobalt")

PASSWORD_WORDS_CAP = ("Harbor", "Mint", "Cobalt", "Velvet", "Ember", "Quartz", "Willow", "Falcon",
                      "Saffron", "Onyx", "Cedar", "Lumen", "Maple", "Raven", "Solstice", "Tundra",
                      "Vesper", "Zephyr", "Alder", "Briar", "Cinder", "Drift", "Fable", "Glacier")
PASSWORD_WORDS_LOW = ("harbor", "mint", "cobalt", "velvet", "ember", "quartz", "willow", "falcon",
                      "saffron", "onyx", "cedar", "lumen", "maple", "raven", "drift", "alder",
                      "briar", "cinder", "fable", "glacier", "moth", "pine", "reef", "spruce")


def rand_password(n: int = 0) -> str:
    symbols = "!@#$%&*?"
    roll = random.random()
    if roll < 0.55:
        pwd = (f"{random.choice(PASSWORD_WORDS_CAP)}{random.choice(symbols)}"
               f"{random.choice(PASSWORD_WORDS_LOW)}{random.randint(10, 999)}")
    elif roll < 0.82:
        pwd = (f"{random.choice(PASSWORD_WORDS_LOW)}_{random.choice(PASSWORD_WORDS_CAP)}"
               f"{random.randint(100, 9999)}{random.choice(symbols)}")
    else:
        length = max(14, int(n or 14))
        pools = [string.ascii_lowercase, string.ascii_uppercase, string.digits, symbols]
        chars = [random.choice(p) for p in pools]
        chars += [random.choice(string.ascii_letters + string.digits) for _ in range(length - 4)]
        random.shuffle(chars)
        pwd = "".join(chars)
    return pwd[:72]


def rand_username() -> str:
    roll = random.random()
    if roll < 0.40:
        name = f"{random.choice(FIRST_NAMES)}.{random.choice(LAST_NAMES)}"
    elif roll < 0.60:
        name = f"{random.choice(FIRST_NAMES)}_{random.choice(LAST_NAMES)}"
    elif roll < 0.80:
        name = random.choice(USERNAME_WORDS)
    elif roll < 0.90:
        name = f"{random.choice(USERNAME_WORDS)}{random.choice(('x', 'hq', 'daily', 'irl'))}"
    else:
        name = f"{random.choice(FIRST_NAMES)}{random.choice(LAST_NAMES)}"
    if random.random() < 0.28:
        name += random.choice(("07", "11", "17", "21", "23", "29", "31", "42", "64", "88",
                               "99", "04", "13", "98", "05", "16", "24", "27"))
    name = name[:32].rstrip("._")
    return name if len(name) >= 2 else f"user{rand_str(4)}"


# --------------------------------------------------------------------------- #
# display-name "fonts" (unicode styled names, like people use on Discord)
# --------------------------------------------------------------------------- #

def _glyph_table(upper_start: int, lower_start: int, *,
                 upper_holes: Optional[dict[str, str]] = None,
                 lower_holes: Optional[dict[str, str]] = None,
                 digits_start: int = 0) -> dict[str, str]:
    table: dict[str, str] = {}
    for i in range(26):
        up = chr(ord("A") + i)
        lo = chr(ord("a") + i)
        table[up] = (upper_holes or {}).get(up, chr(upper_start + i))
        table[lo] = (lower_holes or {}).get(lo, chr(lower_start + i))
    if digits_start:
        for i in range(10):
            table[str(i)] = chr(digits_start + i)
    return table


_SMALL_CAPS = {
    "a": "\u1d00", "b": "\u0299", "c": "\u1d04", "d": "\u1d05", "e": "\u1d07", "f": "\ua730",
    "g": "\u0262", "h": "\u029c", "i": "\u026a", "j": "\u1d0a", "k": "\u1d0b", "l": "\u029f",
    "m": "\u1d0d", "n": "\u0274", "o": "\u1d0f", "p": "\u1d18", "q": "\u01eb", "r": "\u0280",
    "s": "\ua731", "t": "\u1d1b", "u": "\u1d1c", "v": "\u1d20", "w": "\u1d21", "x": "x",
    "y": "\u028f", "z": "\u1d22",
}
_SMALL_CAPS.update({k.upper(): v for k, v in list(_SMALL_CAPS.items()) if k != "x"})
_SMALL_CAPS["X"] = "x"

_FONTS: dict[str, dict[str, str]] = {
    "bold": _glyph_table(0x1D400, 0x1D41A, digits_start=0x1D7CE),
    "italic": _glyph_table(0x1D434, 0x1D44E, lower_holes={"h": "\u210e"}),
    "bold_italic": _glyph_table(0x1D468, 0x1D482),
    "script": _glyph_table(0x1D49C, 0x1D4B6,
                           upper_holes={"B": "\u212c", "E": "\u2130", "F": "\u2131", "H": "\u210b",
                                        "I": "\u2110", "L": "\u2112", "M": "\u2133", "R": "\u211b"},
                           lower_holes={"e": "\u212f", "g": "\u210a", "o": "\u2134"}),
    "bold_script": _glyph_table(0x1D4D0, 0x1D4EA),
    "fraktur": _glyph_table(0x1D504, 0x1D51E,
                            upper_holes={"C": "\u212d", "H": "\u210c", "I": "\u2111",
                                         "R": "\u211c", "Z": "\u2128"}),
    "double_struck": _glyph_table(0x1D538, 0x1D552,
                                  upper_holes={"C": "\u2102", "H": "\u210d", "N": "\u2115",
                                               "P": "\u2119", "Q": "\u211a", "R": "\u211d",
                                               "Z": "\u2124"},
                                  digits_start=0x1D7D8),
    "monospace": _glyph_table(0x1D670, 0x1D68A, digits_start=0x1D7F6),
    "fullwidth": {**{chr(ord("A") + i): chr(0xFF21 + i) for i in range(26)},
                  **{chr(ord("a") + i): chr(0xFF41 + i) for i in range(26)},
                  **{str(i): chr(0xFF10 + i) for i in range(10)}},
    "small_caps": _SMALL_CAPS,
}
FONT_NAMES = tuple(_FONTS)


def stylize_display(text: str, font: str = "") -> str:
    """Apply a unicode 'font' table to a display name ('' = plain, no font)."""
    table = _FONTS.get(font)
    if not table:
        return text
    return "".join(table.get(ch, ch) for ch in text)


def pick_display_font(plain_chance: float = 0.45) -> str:
    """Most display names get a random font; some stay plain like ordinary users."""
    if random.random() < plain_chance:
        return ""
    return random.choice(FONT_NAMES)


def rand_email_local() -> str:
    """Human-looking mailbox local part (first.last12 / firstlast / first_last etc.)."""
    first = random.choice(FIRST_NAMES)
    last = random.choice(LAST_NAMES)
    digits = str(random.randint(10, 999)) if random.random() < 0.72 else ""
    roll = random.random()
    if roll < 0.42:
        local = f"{first}.{last}{digits}"
    elif roll < 0.66:
        local = f"{first}{last}{digits}"
    elif roll < 0.80:
        local = f"{first}_{last}{digits}"
    elif roll < 0.90:
        local = f"{first}{last[:1]}{digits or random.randint(10, 99)}"
    else:
        local = f"{last}.{first}{digits or random.randint(1, 99)}"
    return local[:64]


def rand_dob(minimum_age: int = 13) -> str:
    min_age = max(18, int(minimum_age or 13) + 1)
    age = random.randint(min_age, 33)
    days = age * 365 + random.randint(20, 360)
    born = datetime.date.today() - datetime.timedelta(days=days)
    return born.isoformat()


def read_lines(path: str) -> list[str]:
    if not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8-sig", errors="ignore") as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]


def atomic_write_text(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def atomic_write_lines(path: str, lines: list[str]) -> None:
    atomic_write_text(path, "".join(f"{line}\n" for line in lines))


def _mask_proxy(proxy: Optional[str]) -> str:
    if not proxy:
        return "-"
    try:
        parts = urlsplit(proxy)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        scheme = f"{parts.scheme}://" if parts.scheme else ""
        return f"{scheme}{host}{port}"
    except Exception:
        return "-"


# --------------------------------------------------------------------------- #
# outbound http for mailbox / captcha-service APIs
# --------------------------------------------------------------------------- #

_OUTBOUND = requests.Session()
_OUTBOUND.trust_env = False  # never inherit stale HTTP_PROXY/HTTPS_PROXY from the shell
try:
    # many accounts hit the solver / mailbox APIs at once: don't cap the pool at 10
    import requests.adapters as _requests_adapters
    _adapter = _requests_adapters.HTTPAdapter(pool_connections=64, pool_maxsize=256)
    _OUTBOUND.mount("https://", _adapter)
    _OUTBOUND.mount("http://", _adapter)
except Exception:
    pass
_OUTBOUND_PROXY_APPLIED = ""


def outbound_session() -> requests.Session:
    """Shared requests session for provider + solver APIs; ignores env proxies."""
    global _OUTBOUND_PROXY_APPLIED
    proxy = str(CFG.get("OUTBOUND_PROXY", "") or "").strip()
    if proxy != _OUTBOUND_PROXY_APPLIED:
        _OUTBOUND_PROXY_APPLIED = proxy
        _OUTBOUND.proxies = {"http": proxy, "https": proxy} if proxy else {}
    return _OUTBOUND


def outbound_request(method: str, url: str, *, params=None, json_body=None, data=None,
                     headers=None, timeout: float = 20, attempts: int = 3,
                     backoff: float = 0.7, verify: bool = True):
    """HTTP call with retries. 502/503/504 and transport errors are retried."""
    last: Optional[Exception] = None
    sess = outbound_session()
    for i in range(max(1, attempts)):
        try:
            res = sess.request(method.upper(), url, params=params, json=json_body, data=data,
                               headers=headers, timeout=timeout, verify=verify)
            if res.status_code in (502, 503, 504) and i < attempts - 1:
                time.sleep(backoff * (i + 1))
                continue
            return res
        except Exception as exc:
            last = exc
            if i < attempts - 1:
                time.sleep(backoff * (i + 1))
    raise last if last is not None else RuntimeError(f"outbound request failed: {url}")


class Output:
    def __init__(self) -> None:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        self.files = {"valid": os.path.join(OUTPUT_DIR, "valid.txt"),
                      "locked": os.path.join(OUTPUT_DIR, "locked.txt"),
                      "invalid": os.path.join(OUTPUT_DIR, "invalid.txt")}
        self.log_path = os.path.join(OUTPUT_DIR, "accounts.jsonl")
        self.counts = {k: 0 for k in self.files}
        self.counts["error"] = 0
        self.seen: set[str] = set()
        self.lock = threading.Lock()
        for bucket, path in self.files.items():
            open(path, "a", encoding="utf-8").close()
            for line in read_lines(path):
                self.seen.add(f"{bucket}:{line}")

    def push(self, bucket: str, email: str, password: str, token: str = "") -> bool:
        if bucket == "error" or (bucket == "invalid" and not str(token or "").strip()):
            # network/proxy failure before any account existed: never write an empty
            # token line into invalid.txt (invalid.txt is only for dead real tokens)
            with self.lock:
                self.counts["error"] += 1
                counts_now = dict(self.counts)
            if EVENT_SINK is not None:
                emit("bucket", bucket="error", email=email, token=False, counts=counts_now)
            return True
        if bucket not in self.files:
            # an unknown/inconclusive state must never be labeled dead (invalid.txt)
            log(f"unknown bucket {bucket!r}; holding line in locked.txt", "warn")
            bucket = "locked"
        line = f"{email}:{password}:{token}"
        key = f"{bucket}:{line}"
        written = False
        with self.lock:
            if not email or key not in self.seen:
                if email:
                    self.seen.add(key)
                    with open(self.files[bucket], "a", encoding="utf-8") as fh:
                        fh.write(f"{line}\n")
                self.counts[bucket] += 1
                written = True
            counts_now = dict(self.counts)
        if EVENT_SINK is not None:
            emit("bucket", bucket=bucket, email=email,
                 token=bool(str(token or "").strip()), counts=counts_now)
        if written:
            if email:
                log(f"saved {bucket}.txt  {email}",
                    "ok" if bucket == "valid" else ("warn" if bucket == "locked" else "err"))
            else:
                log(f"account dropped ({bucket})", "err")
        return written

    def record(self, entry: dict[str, Any]) -> None:
        try:
            with self.lock:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass

    def summary(self) -> str:
        with self.lock:
            return (f"valid={self.counts['valid']} locked={self.counts['locked']} "
                    f"invalid={self.counts['invalid']} errors={self.counts['error']}")


_JOIN_QUEUE_LOCK = threading.Lock()
JOIN_QUEUE_NAME = "join_queue.json"


def join_queue_path() -> str:
    return os.path.join(INPUT_DIR, JOIN_QUEUE_NAME)


def load_join_queue() -> list[dict[str, Any]]:
    """Deferred invite joins waiting for the account to age (input/join_queue.json)."""
    try:
        with open(join_queue_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def save_join_queue(items: list[dict[str, Any]]) -> None:
    try:
        os.makedirs(INPUT_DIR, exist_ok=True)
        atomic_write_text(join_queue_path(), json.dumps(items, indent=1))
    except Exception:
        pass


def queue_deferred_join(email: str, password: str, token: str, invite: str,
                        due_at: float) -> bool:
    """Queue an account's invite join for later (one entry per token)."""
    if not token:
        return False
    with _JOIN_QUEUE_LOCK:
        items = [it for it in load_join_queue() if str(it.get("token") or "") != token]
        items.append({"email": email, "password": password, "token": token,
                      "invite": invite, "due_at": round(float(due_at), 1),
                      "created": round(time.time(), 1), "attempts": 0})
        save_join_queue(items)
    return True


def stealth_join_age_seconds() -> float:
    """Random account-age delay before the invite join (0 = join in this same run).

    Real accounts do not verify an email and join a server in the same breath; the
    triangular draw leans on the low end with a long tail up to STEALTH_JOIN_AGE_MAX.
    """
    if not CFG.get("STEALTH", True):
        return 0.0
    try:
        lo = float(CFG.get("STEALTH_JOIN_AGE_MIN", 0) or 0)
        hi = float(CFG.get("STEALTH_JOIN_AGE_MAX", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    hi = max(lo, hi)
    if hi <= 0:
        return 0.0
    if hi == lo:
        return lo * 60.0
    return random.triangular(lo, hi, lo) * 60.0


GEO_URL = ("http://ip-api.com/json/?fields=status,countryCode,regionName,city,"
           "timezone,isp,mobile,proxy,hosting")


class ProxyPool:
    def __init__(self) -> None:
        os.makedirs(INPUT_DIR, exist_ok=True)
        path = os.path.join(INPUT_DIR, "proxies.txt")
        if not os.path.isfile(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("# host:port:user:pass  |  http://user:pass@host:port  |  socks5://user:pass@host:port\n")
        lines = [p for p in (self.normalise(line) for line in read_lines(path)) if p]
        # paste-heavy exports often repeat the same gateway line hundreds of times;
        # probe each unique exit once instead of timing out on N copies of one line
        unique = list(dict.fromkeys(lines))
        self.source_lines = len(lines)
        self.dedupe_count = len(unique)
        self.raw = self.expand_sessions(unique)
        self.lock = threading.Lock()
        self.stats: dict[str, dict[str, Any]] = {
            p: {"ok": 0, "fail": 0, "leased": False, "active": 0, "last": 0.0, "cooldown": 0.0,
                "last_reg": 0.0, "smite": 0, "last_smite": 0.0, "dead": ""}
            for p in self.raw
        }
        self.healthy = list(self.raw)
        self.direct_only = False
        self.geo: dict[Optional[str], dict[str, Any]] = {}
        self.geo_lock = threading.Lock()
        self.state_path = os.path.join(INPUT_DIR, "proxy_state.json")
        self._load_state()
        alive = [p for p in self.raw if not self.stats[p].get("dead")]
        if self.raw and not alive:
            # every configured exit died last run: don't hand them out again
            self.healthy = []
            self.direct_only = True
        else:
            self.healthy = alive

    @staticmethod
    def _state_key(proxy: str) -> str:
        return hashlib.sha256(proxy.encode("utf-8")).hexdigest()[:16]

    def _load_state(self) -> None:
        """Restore ok/fail/cooldown so burned exits stay benched across runs."""
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
        except Exception:
            return
        if not isinstance(saved, dict):
            return
        for proxy in self.raw:
            entry = saved.get(self._state_key(proxy))
            if not isinstance(entry, dict):
                continue
            st = self.stats[proxy]
            try:
                st["ok"] = max(0, int(entry.get("ok") or 0))
                st["fail"] = max(0, int(entry.get("fail") or 0))
                st["cooldown"] = float(entry.get("cooldown") or 0.0)
                st["last_reg"] = float(entry.get("last_reg") or 0.0)
                st["smite"] = max(0, int(entry.get("smite") or 0))
                st["last_smite"] = float(entry.get("last_smite") or 0.0)
                st["dead"] = str(entry.get("dead") or "")
            except (TypeError, ValueError):
                continue

    def _save_state(self) -> None:
        data: dict[str, dict[str, Any]] = {}
        for proxy in self.raw:
            st = self.stats[proxy]
            data[self._state_key(proxy)] = {"ok": st["ok"], "fail": st["fail"],
                                            "cooldown": round(float(st["cooldown"]), 1),
                                            "last_reg": round(float(st.get("last_reg") or 0.0), 1),
                                            "smite": int(st.get("smite") or 0),
                                            "last_smite": round(float(st.get("last_smite") or 0.0), 1),
                                            "dead": str(st.get("dead") or "")}
        try:
            os.makedirs(INPUT_DIR, exist_ok=True)
            atomic_write_text(self.state_path, json.dumps(data, indent=2))
        except Exception:
            pass

    def geo_for(self, proxy: Optional[str]) -> dict[str, Any]:
        """Resolve the proxy exit's country/timezone once and cache it.

        A client whose X-Discord-Timezone/locale contradicts its IP geolocation
        is an obvious fraud signal, so profiles are aligned to the exit IP.
        """
        with self.geo_lock:
            if proxy in self.geo:
                return self.geo[proxy]
        info: dict[str, Any] = {}
        try:
            sess = new_session(make_footprint(), proxy)
            res = sess.execute_request(url=GEO_URL, method="GET",
                                       headers={"Accept": "application/json"},
                                       timeout_seconds=10)
            data = body_json(res)
            if data.get("status") == "success":
                info = {"country_code": str(data.get("countryCode") or "US").upper(),
                        "timezone": str(data.get("timezone") or ""),
                        "isp": str(data.get("isp") or ""),
                        "mobile": bool(data.get("mobile")),
                        "proxy": bool(data.get("proxy")),
                        "hosting": bool(data.get("hosting"))}
        except Exception:
            info = {}
        if not info and not proxy:
            # direct egress geolocation unavailable: keep the historical US fallback
            info = {"country_code": "US", "timezone": "America/New_York"}
        with self.geo_lock:
            self.geo[proxy] = info
        return info

    def __bool__(self) -> bool:
        return bool(self.raw)

    def __len__(self) -> int:
        return len(self.raw)

    @staticmethod
    def normalise(line: str) -> str:
        line = line.strip()
        if not line or line.startswith("#"):
            return ""
        if "://" in line:
            return line
        if "@" in line:
            return "http://" + line
        parts = line.split(":")
        if len(parts) == 4:
            host, port, user, pwd = parts
            return f"http://{user}:{pwd}@{host}:{port}"
        if len(parts) == 2:
            return f"http://{parts[0]}:{parts[1]}"
        return line

    @staticmethod
    def _is_rotating_gateway_line(proxy: str) -> bool:
        """True for gateway-style lines whose username has no sticky session yet.

        Vital Data (and similar) mobile/residential gateways mint a new exit IP on
        every TCP connection for `user-package-mobile`. Appending
        `-session-<id>-time-<minutes>` pins one IP per session id, which is what
        Discord sessions need (a rotating IP mid-register triggers challenges).
        """
        if "://" not in proxy or "@" not in proxy:
            return False
        rest = proxy.split("://", 1)[1]
        creds = rest.rsplit("@", 1)[0]
        user = creds.split(":", 1)[0].lower()
        return "-package-" in user and "-session-" not in user

    @classmethod
    def expand_sessions(cls, proxies: list[str]) -> list[str]:
        base = max(1, int(CFG.get("STICKY_SESSIONS", DEFAULTS["STICKY_SESSIONS"]) or 1))
        minutes = max(1, int(CFG.get("STICKY_MINUTES", DEFAULTS["STICKY_MINUTES"]) or 30))
        if base <= 1:
            return list(proxies)
        out: list[str] = []
        for proxy in proxies:
            if not cls._is_rotating_gateway_line(proxy):
                out.append(proxy)
                continue
            scheme, rest = proxy.split("://", 1)
            creds, host = rest.rsplit("@", 1)
            user, sep, password = creds.partition(":")
            for i in range(base):
                sid = hashlib.sha256(f"{proxy}|{i}".encode("utf-8")).hexdigest()[:8]
                out.append(f"{scheme}://{user}-session-{sid}-time-{minutes}{sep}{password}@{host}")
        return out

    def check(self, timeout: float = 12.0, workers: int = 24, progress=None) -> tuple[int, int]:
        """Validate proxies concurrently against Discord. Returns (alive, total)."""
        if not self.raw:
            return 0, 0
        fast = bool(CFG.get("FAST_MODE"))
        attempts = 1 if fast else 2
        if fast:
            timeout = min(float(timeout), 6.0)

        def probe(proxy: str) -> bool:
            for attempt in range(attempts):
                try:
                    prof = make_footprint()
                    sess = new_session(prof, proxy)
                    res = request(sess, "GET", f"{API}/experiments",
                                  params={"with_guild_experiments": "true"},
                                  headers=api_headers(prof, "", REGISTER_URL, json_body=False,
                                                      origin=False),
                                  timeout=timeout)
                    if res.status_code == 200:
                        return True
                    if res.status_code in (401, 403, 404):
                        return False  # Discord edge answered: this exit is blocked, retrying won't help
                    if res.status_code == 429 and attempt < attempts - 1:
                        time.sleep(1.2 + attempt)
                except Exception:
                    if attempt < attempts - 1:
                        time.sleep(0.6)
            return False

        from concurrent.futures import ThreadPoolExecutor, as_completed
        alive_set: set[str] = set()
        done = 0
        try:
            with ThreadPoolExecutor(max_workers=max(1, min(workers, len(self.raw)))) as pool:
                futures = {pool.submit(probe, p): p for p in self.raw}
                for fut in as_completed(futures):
                    proxy = futures[fut]
                    try:
                        good = bool(fut.result())
                    except Exception:
                        good = False
                    done += 1
                    if good:
                        alive_set.add(proxy)
                    if callable(progress):
                        try:
                            progress(done, len(self.raw), len(alive_set))
                        except Exception:
                            pass
            alive = [p for p in self.raw if p in alive_set]
        except Exception:
            alive = list(self.raw)
        with self.lock:
            # if nothing answers, do NOT hand out dead exits: go direct with coherent geo
            self.direct_only = bool(self.raw) and not alive
            self.healthy = list(alive)
            for p in self.raw:
                if p in alive:
                    self.stats[p]["fail"] = 0
                    self.stats[p]["dead"] = ""
                else:
                    self.stats[p]["dead"] = self.stats[p].get("dead") or "proxy check failed"
            self._save_state()
        return len(alive), len(self.raw)

    @staticmethod
    def _stealth_cooldown() -> float:
        """Seconds an exit sits out from new registrations after creating an account."""
        try:
            return max(0.0, float(CFG.get("STEALTH_EXIT_COOLDOWN",
                                          DEFAULTS["STEALTH_EXIT_COOLDOWN"]) or 0.0))
        except (TypeError, ValueError):
            return float(DEFAULTS["STEALTH_EXIT_COOLDOWN"])

    @staticmethod
    def _smite_cooldown() -> float:
        """Seconds an exit that burned an account (40002 / disabled) stays deprioritized."""
        try:
            return max(0.0, float(CFG.get("STEALTH_SMITE_COOLDOWN",
                                          DEFAULTS["STEALTH_SMITE_COOLDOWN"]) or 0.0))
        except (TypeError, ValueError):
            return float(DEFAULTS["STEALTH_SMITE_COOLDOWN"])

    def _smited(self, st: dict[str, Any], now: float) -> bool:
        window = self._smite_cooldown()
        return (window > 0 and float(st.get("last_smite") or 0.0) > 0.0
                and now < float(st.get("last_smite") or 0.0) + window)

    def _rank_key(self, now: float, hot_cooldown: float = 0.0):
        def rank(p: str) -> tuple[Any, ...]:
            st = self.stats[p]
            total = st["ok"] + st["fail"]
            score = (st["ok"] + 1.0) / (total + 2.0)
            smited = 1 if self._smited(st, now) else 0
            cooling = 1 if st["cooldown"] > now else 0
            leased = 1 if st["leased"] else 0
            hot = 1 if (hot_cooldown > 0
                        and now < float(st.get("last_reg") or 0.0) + hot_cooldown) else 0
            return (smited, cooling, leased, hot, -score, st["last"])
        return rank

    def pick(self, for_register: bool = False) -> Optional[str]:
        if not self.raw or self.direct_only:
            return None
        now = time.time()
        hot_cooldown = (self._stealth_cooldown()
                        if for_register and CFG.get("STEALTH", True) else 0.0)
        with self.lock:
            pool = self.healthy or self.raw
            rank = self._rank_key(now, hot_cooldown)
            choice = sorted(pool, key=rank)[0]
            leased = [p for p in pool if self.stats[p]["leased"]]
            if len(leased) == len(pool) and len(pool) > 1:
                choice = min(pool, key=lambda p: self.stats[p]["last"])
            st = self.stats[choice]
            st["leased"] = True
            st["last"] = now
            return choice

    def mark_register(self, proxy: Optional[str]) -> None:
        """Remember that this exit just created an account (persisted across runs)."""
        if not proxy:
            return
        with self.lock:
            st = self.stats.get(proxy)
            if not st:
                return
            st["last_reg"] = time.time()
            self._save_state()

    def mark_exit_dead(self, proxy: Optional[str], reason: str = "") -> None:
        """Retire an exit whose proxy layer itself failed (dead gateway, auth refused).

        Removes it from the healthy set so no other account is handed the same dead
        exit; when nothing healthy is left the pool flips to direct_only and in-flight
        accounts fail over to direct egress on their next rotation.
        """
        if not proxy:
            return
        flipped = False
        with self.lock:
            st = self.stats.get(proxy)
            if not st:
                return
            already = bool(st.get("dead"))
            st["dead"] = (reason or "proxy failure")[:120]
            if not already:
                st["fail"] = int(st.get("fail") or 0) + 1
            if proxy in self.healthy:
                self.healthy.remove(proxy)
            if self.raw and not self.healthy:
                self.direct_only = True
                flipped = not already
            self._save_state()
        if flipped:
            warn("all proxies dead; switching to direct egress", "-")

    def mark_smite(self, proxy: Optional[str], reason: str = "") -> None:
        """Remember that Discord refused/burned an account on this exit (40002, disabled).

        Unlike a transport failure this is an anti-abuse verdict: the exit is ranked
        last for new registrations for STEALTH_SMITE_COOLDOWN seconds, persisted.
        """
        if not proxy:
            return
        with self.lock:
            st = self.stats.get(proxy)
            if not st:
                return
            st["smite"] = int(st.get("smite") or 0) + 1
            st["last_smite"] = time.time()
            self._save_state()
        if reason:
            dbg(f"stealth: exit smited ({reason})", "-")

    def resolve_masked(self, masked: Optional[str]) -> Optional[str]:
        """Map a masked proxy label (socks5://host:port) from accounts.jsonl to a pool exit."""
        if not masked or masked == "-":
            return None
        label = str(masked).strip().lower()
        bare = label.split("://", 1)[-1]
        with self.lock:
            for p in self.raw:
                if _mask_proxy(p).lower() == label:
                    return p
            for p in self.raw:
                tail = p.rsplit("@", 1)[-1].strip().lower()
                if tail == bare or tail == label:
                    return p
        return None

    def smite_masked(self, masked: Optional[str], reason: str = "") -> bool:
        """Smite + bench the pool exit that birthed an account later found dead/suspended.

        Token checks and relogin only see the masked proxy label stored in
        accounts.jsonl, so resolve it back to a live pool line first.
        """
        resolved = self.resolve_masked(masked)
        if not resolved:
            return False
        self.mark_smite(resolved, reason)
        try:
            seconds = float(CFG.get("BURNED_PROXY_COOLDOWN", 3600) or 3600)
        except (TypeError, ValueError):
            seconds = 3600.0
        self.cooldown(resolved, seconds)
        return True

    def exit_smite_seconds(self, proxy: Optional[str], now: Optional[float] = None) -> float:
        """Remaining seconds this exit stays deprioritized after burning an account."""
        if not proxy:
            return 0.0
        window = self._smite_cooldown()
        if window <= 0:
            return 0.0
        st = self.stats.get(proxy) or {}
        last = float(st.get("last_smite") or 0.0)
        if not last:
            return 0.0
        return max(0.0, last + window - (now if now is not None else time.time()))

    def exit_hot_seconds(self, proxy: Optional[str], now: Optional[float] = None) -> float:
        """Remaining seconds before this exit is cold again for registrations."""
        if not proxy or not CFG.get("STEALTH", True):
            return 0.0
        cooldown = self._stealth_cooldown()
        if cooldown <= 0:
            return 0.0
        st = self.stats.get(proxy) or {}
        last_reg = float(st.get("last_reg") or 0.0)
        if not last_reg:
            return 0.0
        return max(0.0, last_reg + cooldown - (now if now is not None else time.time()))

    def reserve_register(self, stop_event=None) -> Optional[str]:
        """Lease an exit for a new registration; with stealth on hold out for a cold one.

        One account per exit per STEALTH_EXIT_COOLDOWN: several accounts born on the
        same exit IP within minutes is the loudest clustering signal Discord sees.
        Returns None when the pool is empty/direct-only or stop_event fired.
        """
        if not self.raw or self.direct_only:
            return None
        stealth = bool(CFG.get("STEALTH", True))
        cooldown = self._stealth_cooldown() if stealth else 0.0
        wait_ok = (stealth and cooldown > 0
                   and bool(CFG.get("STEALTH_WAIT_FOR_EXIT", True)))
        announced = 0.0
        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            wait = 0.0
            with self.lock:
                now = time.time()
                pool = self.healthy or self.raw
                free = [p for p in pool if not self.stats[p]["leased"]]
                cold = ([p for p in free if now >= float(self.stats[p].get("last_reg") or 0.0) + cooldown]
                        if cooldown > 0 else list(free))
                if cold:
                    # exits that just burned an account to a 40002/disable verdict go last
                    clean = [p for p in cold if not self._smited(self.stats[p], now)]
                    choice = sorted(clean or cold, key=self._rank_key(now))[0]
                elif free and not wait_ok:
                    choice = sorted(free, key=self._rank_key(now))[0]
                elif wait_ok:
                    choice = ""
                    # every free exit is hot: wait for the next cold exit (or lease to free)
                    upcoming = [max(0.0, float(self.stats[p].get("last_reg") or 0.0)
                                    + cooldown - now) for p in pool]
                    wait = max(0.5, min(upcoming)) if upcoming else 1.0
                    if not free:
                        wait = min(wait, 5.0)
                else:
                    # no wait allowed and nothing free: share the pool evenly instead of
                    # piling every extra account onto the single best-ranked exit
                    rank = self._rank_key(now)
                    choice = min(pool, key=lambda p: (int(self.stats[p].get("active") or 0),
                                                      rank(p)))
                if choice:
                    st = self.stats[choice]
                    st["leased"] = True
                    st["active"] = int(st.get("active") or 0) + 1
                    st["last"] = now
                    return choice
            if not announced or time.time() - announced > 60.0:
                announced = time.time()
                warn(f"stealth: no cold exit free — holding ~{max(1, int(math.ceil(wait / 60.0)))}m "
                     f"for the next one", "-")
            sleep_for = min(wait, 1.0)
            if stop_event is not None:
                if stop_event.wait(sleep_for):
                    return None
            else:
                time.sleep(sleep_for)

    def pick_for_geo(self, country: str = "", timezone: str = "") -> Optional[str]:
        """Lease the best free exit matching an account's original country/timezone.

        Re-checking a token from an exit in a different country is a location jump
        for that session; prefer the country (then timezone) it was born in.
        """
        if not self.raw or self.direct_only:
            return None
        now = time.time()
        with self.lock:
            pool = list(self.healthy or self.raw)
            choices = pool
            if country:
                matches = [p for p in pool if self.geo.get(p, {}).get("country_code") == country]
                if matches:
                    choices = matches
            if timezone:
                matches = [p for p in choices if self.geo.get(p, {}).get("timezone") == timezone]
                if matches:
                    choices = matches

            def rank(p: str) -> tuple[Any, ...]:
                st = self.stats[p]
                total = st["ok"] + st["fail"]
                score = (st["ok"] + 1.0) / (total + 2.0)
                cooling = 1 if st["cooldown"] > now else 0
                leased = 1 if st["leased"] else 0
                return (cooling, leased, -score, st["last"])

            choice = sorted(choices, key=rank)[0]
            st = self.stats[choice]
            st["leased"] = True
            st["last"] = now
            return choice

    def release(self, proxy: Optional[str], ok: Optional[bool] = None) -> None:
        if not proxy:
            return
        with self.lock:
            st = self.stats.get(proxy)
            if not st:
                return
            active = int(st.get("active") or 0)
            if active > 0:
                st["active"] = active - 1
            st["leased"] = int(st.get("active") or 0) > 0
            st["last"] = time.time()
            if ok is True:
                st["ok"] += 1
            elif ok is False:
                st["fail"] += 1
            self._save_state()

    def penalize(self, proxy: Optional[str], seconds: float = 60.0) -> None:
        if not proxy:
            return
        with self.lock:
            st = self.stats.get(proxy)
            if st:
                st["fail"] += 1
                st["cooldown"] = time.time() + seconds
                self._save_state()

    def cooldown(self, proxy: Optional[str], seconds: float = 120.0) -> None:
        """Put a proxy on cooldown without touching its lease/score."""
        if not proxy:
            return
        with self.lock:
            st = self.stats.get(proxy)
            if st:
                st["cooldown"] = time.time() + max(0.0, seconds)
                self._save_state()


def check_proxy_pool(proxies) -> tuple[int, int]:
    """Run proxies.check() with a live one-line progress counter on a terminal.

    Falls back to a plain check() call for test doubles whose check() has no
    `progress` keyword.
    """
    tty = bool(getattr(sys.stdout, "isatty", lambda: False)())

    def _progress(done: int, total: int, alive_now: int) -> None:
        if tty:
            sys.stdout.write(f"\r\x1b[2K  {DOOM}checking proxies {done}/{total}{RESET}  "
                             f"{DOOM_SOFT}{alive_now} alive{RESET}")
            sys.stdout.flush()

    try:
        alive, total = proxies.check(progress=_progress if tty else None)
    except TypeError:
        alive, total = proxies.check()
    if tty:
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()
    return alive, total


def prewarm_geo(proxies, limit: int = 64, workers: int = 8) -> None:
    """Resolve exit geo for up to `limit` pool entries concurrently; never raises.

    A huge proxy file (or an expanded sticky pool) must not stall the CLI on
    hundreds of sequential ip-api lookups; entries past the cap resolve lazily
    when picked.
    """
    raw = list(getattr(proxies, "raw", []) or [])
    geo_for = getattr(proxies, "geo_for", None)
    if not raw or not callable(geo_for):
        return
    from concurrent.futures import ThreadPoolExecutor
    targets = raw[:max(1, int(limit))]
    try:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(targets)))) as gpool:
            list(gpool.map(geo_for, targets))
    except Exception:
        pass


class Fingerprints:
    def __init__(self) -> None:
        os.makedirs(INPUT_DIR, exist_ok=True)
        self.path = os.path.join(INPUT_DIR, "fingerprints.txt")
        self.items = read_lines(self.path)
        self.lock = threading.Lock()

    def pick(self) -> dict[str, Any]:
        with self.lock:
            if not self.items:
                return {}
            line = self.items.pop(0)
            try:
                atomic_write_lines(self.path, self.items)
            except Exception:
                pass
        try:
            parsed = json.loads(line)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {"fingerprint": line}


class RateGovernor:
    """Shared pause so one 429 slows the whole forge instead of just one thread."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.resume_at = 0.0

    def slow(self, seconds: float) -> None:
        with self.lock:
            self.resume_at = max(self.resume_at, time.time() + max(0.0, seconds))

    def wait(self) -> None:
        while True:
            with self.lock:
                delay = self.resume_at - time.time()
            if delay <= 0:
                return
            time.sleep(min(delay, 0.5))


class SolverGate:
    """Global admission for captcha solves, tuned to the solver account's real cap.

    NoneCap limits solves in flight per account (5 on the free trial, 50 after $5 in
    purchases, 150 at $20, 350 at $100, 800 at $500).  Submitting past the cap just
    answers 429 concurrency_limit_exceeded.  The gate starts small, learns the true
    cap from those 429s (limit drops to the count actually in flight), and probes
    upward multiplicatively while solves keep completing, backing off when refused.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.inflight = 0
        self.limit = 0
        self.max_limit = 0
        self.start_limit = 0
        self.started = False
        self.probing = False
        self.pause_until = 0.0
        self.successes = 0
        self.probe_after = 5
        self.cap_hits = 0
        self.solved = 0

    def _configure_locked(self) -> None:
        try:
            ceiling = max(1, int(CFG.get("CAPTCHA_CONCURRENCY", 50) or 50))
        except (TypeError, ValueError):
            ceiling = 50
        try:
            start = max(0, int(CFG.get("CAPTCHA_START_CONCURRENCY", 0) or 0))
        except (TypeError, ValueError):
            start = 0
        self.max_limit, self.start_limit = ceiling, start
        initial = min(ceiling, start) if start > 0 else min(ceiling, 5)
        if not self.started:
            self.started = True
            self.limit = initial
            self.probe_after = max(1, self.limit)
        elif self.limit <= 0 or self.limit > ceiling:
            self.limit = initial
            self.probe_after = max(1, self.limit)

    def current_limit(self) -> int:
        with self.cv:
            self._configure_locked()
            return self.limit

    def acquire(self, cancelled=None) -> bool:
        """Block until a solve slot is free; returns False only if cancelled."""
        with self.cv:
            self._configure_locked()
            while True:
                if cancelled is not None and cancelled.is_set():
                    return False
                now = time.time()
                if self.inflight < self.limit and now >= self.pause_until:
                    self.inflight += 1
                    return True
                wait = 0.25
                if now < self.pause_until:
                    wait = min(0.5, max(0.05, self.pause_until - now))
                self.cv.wait(timeout=wait)

    def release(self, ok: bool = True) -> None:
        with self.cv:
            self._configure_locked()
            self.inflight = max(0, self.inflight - 1)
            if ok:
                self.solved += 1
                self.successes += 1
                if self.limit < self.max_limit and self.successes >= self.probe_after:
                    self.limit = min(self.max_limit, max(self.limit + 1, self.limit * 2))
                    self.successes = 0
                    self.probe_after = max(1, self.limit)
                    self.probing = True
            self.cv.notify_all()

    def on_concurrency_429(self, retry_after: float = 1.0) -> int:
        """A submit hit the account cap: drop the limit to what actually fit."""
        with self.cv:
            self._configure_locked()
            self.cap_hits += 1
            learned = max(1, self.inflight - 1)
            if learned < self.limit:
                self.limit = learned
            if self.probing:
                self.probing = False
                self.probe_after = min(10000, max(self.limit * 4, self.probe_after * 2))
            self.successes = 0
            try:
                pause = float(retry_after)
            except (TypeError, ValueError):
                pause = 1.0
            self.pause_until = max(self.pause_until, time.time() + min(max(pause, 0.25), 10.0))
            self.cv.notify_all()
            return self.limit

    def reset(self) -> None:
        with self.cv:
            self.inflight = 0
            self.limit = 0
            self.max_limit = 0
            self.start_limit = 0
            self.started = False
            self.probing = False
            self.pause_until = 0.0
            self.successes = 0
            self.probe_after = 5
            self.cap_hits = 0
            self.solved = 0
            self.cv.notify_all()


class Metrics:
    """Running success rates per mail provider / captcha solver (Laplace smoothed)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.providers: dict[str, list[int]] = {}
        self.solvers: dict[str, list[int]] = {}

    def _note(self, table: dict[str, list[int]], name: str, success: bool) -> None:
        with self.lock:
            row = table.setdefault(name, [0, 0])
            row[1] += 1
            if success:
                row[0] += 1

    def note_provider(self, name: str, success: bool) -> None:
        self._note(self.providers, name, success)

    def note_solver(self, name: str, success: bool) -> None:
        self._note(self.solvers, name, success)

    def provider_rate(self, name: str) -> float:
        with self.lock:
            ok, total = self.providers.get(name, [0, 0])
        return (ok + 1.0) / (total + 2.0)

    def solver_rate(self, name: str) -> float:
        with self.lock:
            ok, total = self.solvers.get(name, [0, 0])
        return (ok + 1.0) / (total + 2.0)


GOVERNOR = RateGovernor()
SOLVER_GATE = SolverGate()
METRICS = Metrics()
WEB_ENV: dict[str, Any] = {"build_number": CLIENT_BUILD, "assets": [], "live": False}


def refresh_web_env(force: bool = False) -> dict[str, Any]:
    """Resolve the live Discord web client build number + asset paths, with disk cache."""
    global CLIENT_BUILD
    os.makedirs(INPUT_DIR, exist_ok=True)
    cache: dict[str, Any] = {}
    try:
        if os.path.isfile(BUILD_CACHE_PATH):
            with open(BUILD_CACHE_PATH, "r", encoding="utf-8") as fh:
                cache = json.load(fh)
    except Exception:
        cache = {}
    fetched_at = float(cache.get("fetched_at", 0) or 0)
    fresh = (not force and bool(cache.get("build_number"))
             and time.time() - fetched_at < 12 * 3600)
    if not fresh:
        try:
            prof = make_footprint()
            sess = new_session(prof)
            res = request(sess, "GET", REGISTER_URL, headers=document_headers(prof), timeout=12)
            html = getattr(res, "text", "") or ""
            match = re.search(r'"BUILD_NUMBER"\s*:\s*"(\d+)"', html)
            assets = list(dict.fromkeys(
                re.findall(r'(?:src|href)="(/assets/[^"]+\.(?:js|css))"', html)))
            if match:
                cache = {"fetched_at": time.time(), "build_number": int(match.group(1)),
                         "assets": assets[:16], "live": True}
                try:
                    atomic_write_text(BUILD_CACHE_PATH, json.dumps(cache, indent=2))
                except Exception:
                    pass
        except Exception:
            pass
    if cache.get("build_number"):
        CLIENT_BUILD = int(cache["build_number"])
    stale = time.time() - float(cache.get("fetched_at", 0) or 0) >= 12 * 3600
    WEB_ENV["build_number"] = CLIENT_BUILD
    WEB_ENV["assets"] = list(cache.get("assets") or [])
    WEB_ENV["live"] = bool(cache.get("live") and not stale)
    return WEB_ENV


# --------------------------------------------------------------------------- #
# footprint / spoofed browser profiles
# --------------------------------------------------------------------------- #

TLS_CHROME_IDS = ("chrome_124", "chrome_131", "chrome_133", "chrome_144",
                  "chrome_146", "chrome_150", "chrome_152")
CHROME_WEIGHTS = {124: 1, 131: 1, 133: 1, 144: 2, 146: 2, 150: 3, 152: 3}

LOCALE_POOL = (
    ("en-US", "en-US,en;q=0.9", ("America/New_York", "America/Chicago", "America/Denver",
                                 "America/Los_Angeles", "America/Phoenix",
                                 "America/Indiana/Indianapolis")),
    ("en-GB", "en-GB,en;q=0.9", ("Europe/London",)),
    ("en-CA", "en-CA,en;q=0.9,en-US;q=0.8", ("America/Toronto", "America/Vancouver")),
    ("en-AU", "en-AU,en;q=0.9", ("Australia/Sydney",)),
)

SCREEN_POOL = ((1920, 1080), (1920, 1080), (1920, 1080), (2560, 1440), (2560, 1440),
               (1366, 768), (1536, 864), (1440, 900), (1680, 1050), (2560, 1600),
               (3440, 1440), (1280, 720))

# country -> (navigator.language / X-Discord-Locale, Accept-Language)
COUNTRY_LOCALES: dict[str, tuple[str, str]] = {
    "US": ("en-US", "en-US,en;q=0.9"),
    "CA": ("en-CA", "en-CA,en;q=0.9,en-US;q=0.8"),
    "GB": ("en-GB", "en-GB,en;q=0.9"),
    "AU": ("en-AU", "en-AU,en;q=0.9"),
    "NZ": ("en-NZ", "en-NZ,en;q=0.9"),
    "IE": ("en-IE", "en-IE,en;q=0.9"),
    "BR": ("pt-BR", "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PT": ("pt-PT", "pt-PT,pt;q=0.9,en-US;q=0.8,en;q=0.7"),
    "FR": ("fr-FR", "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7"),
    "VN": ("vi-VN", "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7"),
    "IN": ("en-IN", "en-IN,en;q=0.9"),
    "RU": ("ru-RU", "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7"),
    "UA": ("uk-UA", "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7"),
    "DE": ("de-DE", "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"),
    "AT": ("de-AT", "de-AT,de;q=0.9,en-US;q=0.8,en;q=0.7"),
    "NL": ("nl-NL", "nl-NL,nl;q=0.9,en-US;q=0.8,en;q=0.7"),
    "ES": ("es-ES", "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "MX": ("es-MX", "es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "AR": ("es-AR", "es-AR,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "CO": ("es-CO", "es-CO,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "CL": ("es-CL", "es-CL,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PE": ("es-PE", "es-PE,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "ID": ("id-ID", "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PH": ("en-PH", "en-PH,en;q=0.9"),
    "TR": ("tr-TR", "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PL": ("pl-PL", "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7"),
    "IT": ("it-IT", "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7"),
    "JP": ("ja-JP", "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7"),
    "KR": ("ko-KR", "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"),
    "TH": ("th-TH", "th-TH,th;q=0.9,en-US;q=0.8,en;q=0.7"),
    "MY": ("ms-MY", "ms-MY,ms;q=0.9,en;q=0.8"),
    "ZA": ("en-ZA", "en-ZA,en;q=0.9"),
    "NG": ("en-NG", "en-NG,en;q=0.9"),
    "KE": ("en-KE", "en-KE,en;q=0.9"),
    "PK": ("en-PK", "en-PK,en;q=0.9"),
    "BD": ("bn-BD", "bn-BD,bn;q=0.9,en-US;q=0.8,en;q=0.7"),
    "EG": ("ar-EG", "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    # wider coverage so an exit in an unlisted country never falls back to en-US
    # next to a local timezone (an obvious locale/timezone mismatch)
    "KZ": ("ru-KZ", "ru-KZ,ru;q=0.9,en-US;q=0.8,en;q=0.7"),
    "UZ": ("uz-UZ", "uz-UZ,uz;q=0.9,ru;q=0.8,en-US;q=0.7"),
    "KG": ("ky-KG", "ky-KG,ky;q=0.9,ru;q=0.8,en-US;q=0.7"),
    "BY": ("ru-BY", "ru-BY,ru;q=0.9,en-US;q=0.8,en;q=0.7"),
    "MD": ("ro-MD", "ro-MD,ro;q=0.9,ru;q=0.8,en-US;q=0.7"),
    "GE": ("ka-GE", "ka-GE,ka;q=0.9,en-US;q=0.8,en;q=0.7"),
    "AM": ("hy-AM", "hy-AM,hy;q=0.9,ru;q=0.8,en-US;q=0.7"),
    "AZ": ("az-AZ", "az-AZ,az;q=0.9,ru;q=0.8,en-US;q=0.7"),
    "BO": ("es-BO", "es-BO,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "VE": ("es-VE", "es-VE,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "EC": ("es-EC", "es-EC,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PY": ("es-PY", "es-PY,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "UY": ("es-UY", "es-UY,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "CR": ("es-CR", "es-CR,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PA": ("es-PA", "es-PA,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "GT": ("es-GT", "es-GT,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "DO": ("es-DO", "es-DO,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "PR": ("es-PR", "es-PR,es;q=0.9,en-US;q=0.8,en;q=0.7"),
    "SE": ("sv-SE", "sv-SE,sv;q=0.9,en-US;q=0.8,en;q=0.7"),
    "NO": ("nb-NO", "nb-NO,nb;q=0.9,en-US;q=0.8,en;q=0.7"),
    "DK": ("da-DK", "da-DK,da;q=0.9,en-US;q=0.8,en;q=0.7"),
    "FI": ("fi-FI", "fi-FI,fi;q=0.9,en-US;q=0.8,en;q=0.7"),
    "IS": ("is-IS", "is-IS,is;q=0.9,en-US;q=0.8,en;q=0.7"),
    "CH": ("de-CH", "de-CH,de;q=0.9,en-US;q=0.8,en;q=0.7"),
    "BE": ("nl-BE", "nl-BE,nl;q=0.9,en-US;q=0.8,en;q=0.7"),
    "CZ": ("cs-CZ", "cs-CZ,cs;q=0.9,en-US;q=0.8,en;q=0.7"),
    "SK": ("sk-SK", "sk-SK,sk;q=0.9,en-US;q=0.8,en;q=0.7"),
    "HU": ("hu-HU", "hu-HU,hu;q=0.9,en-US;q=0.8,en;q=0.7"),
    "RO": ("ro-RO", "ro-RO,ro;q=0.9,en-US;q=0.8,en;q=0.7"),
    "BG": ("bg-BG", "bg-BG,bg;q=0.9,en-US;q=0.8,en;q=0.7"),
    "GR": ("el-GR", "el-GR,el;q=0.9,en-US;q=0.8,en;q=0.7"),
    "HR": ("hr-HR", "hr-HR,hr;q=0.9,en-US;q=0.8,en;q=0.7"),
    "RS": ("sr-RS", "sr-RS,sr;q=0.9,en-US;q=0.8,en;q=0.7"),
    "SI": ("sl-SI", "sl-SI,sl;q=0.9,en-US;q=0.8,en;q=0.7"),
    "LT": ("lt-LT", "lt-LT,lt;q=0.9,en-US;q=0.8,en;q=0.7"),
    "LV": ("lv-LV", "lv-LV,lv;q=0.9,en-US;q=0.8,en;q=0.7"),
    "EE": ("et-EE", "et-EE,et;q=0.9,en-US;q=0.8,en;q=0.7"),
    "IL": ("he-IL", "he-IL,he;q=0.9,en-US;q=0.8,en;q=0.7"),
    "SA": ("ar-SA", "ar-SA,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "AE": ("ar-AE", "ar-AE,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "QA": ("ar-QA", "ar-QA,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "KW": ("ar-KW", "ar-KW,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "BH": ("ar-BH", "ar-BH,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "OM": ("ar-OM", "ar-OM,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "JO": ("ar-JO", "ar-JO,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "LB": ("ar-LB", "ar-LB,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "IQ": ("ar-IQ", "ar-IQ,ar;q=0.9,en-US;q=0.8,en;q=0.7"),
    "IR": ("fa-IR", "fa-IR,fa;q=0.9,en-US;q=0.8,en;q=0.7"),
    "AF": ("fa-AF", "fa-AF,fa;q=0.9,en-US;q=0.8,en;q=0.7"),
    "LK": ("si-LK", "si-LK,si;q=0.9,en-US;q=0.8,en;q=0.7"),
    "NP": ("ne-NP", "ne-NP,ne;q=0.9,en-US;q=0.8,en;q=0.7"),
    "MM": ("my-MM", "my-MM,my;q=0.9,en-US;q=0.8,en;q=0.7"),
    "KH": ("km-KH", "km-KH,km;q=0.9,en-US;q=0.8,en;q=0.7"),
    "LA": ("lo-LA", "lo-LA,lo;q=0.9,en-US;q=0.8,en;q=0.7"),
    "MN": ("mn-MN", "mn-MN,mn;q=0.9,en-US;q=0.8,en;q=0.7"),
    "TW": ("zh-TW", "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7"),
    "HK": ("zh-HK", "zh-HK,zh;q=0.9,en-US;q=0.8,en;q=0.7"),
    "SG": ("en-SG", "en-SG,en;q=0.9"),
}

# NoneCap's hCaptcha enterprise solver presents this iPhone Safari UA (and keeps
# it when it is already the requested user_agent), so sessions start with it.
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/26.6 Mobile/15E148 Safari/604.1")

GREASE_BRANDS = (("Not_A Brand", "24"), ("Not_A Brand", "8"),
                 ("Not-A.Brand", "99"), ("Not)A;Brand", "99"))

GPU_POOLS = {
    "Windows": (
        ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 2060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6700 XT Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 Series Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ),
    "Mac OS X": (
        ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"),
        ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M2, Unspecified Version)"),
        ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M3, Unspecified Version)"),
        ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(TM) Plus Graphics 640, OpenGL 4.1)"),
    ),
    "Linux": (
        ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6)"),
        ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650/PCIe/SSE2, OpenGL 4.6.0)"),
        ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6600 (radeonsi, navi23, LLVM 15.0.7, DRM 3.54, 6.8.0), OpenGL 4.6)"),
    ),
}

OS_POOL = (
    ("Windows", "Windows NT 10.0; Win64; x64", "Windows", 76),
    ("Mac OS X", "Macintosh; Intel Mac OS X 10_15_7", "macOS", 16),
    ("Linux", "X11; Linux x86_64", "Linux", 8),
)

OS_VERSIONS = {
    "Windows": (("10.0.0", 6), ("15.0.0", 4)),
    "Mac OS X": (("13.6.0", 3), ("14.5.0", 4), ("14.7.0", 3), ("15.1.0", 3)),
    "Linux": (("6.8.0", 4), ("6.11.0", 3), ("6.6.0", 2)),
}

LOCK_MARKERS = ("locked", "disabled", "flagged", "suspended", "terminated")


def _weighted_choice(options: list[tuple[Any, int]]) -> Any:
    roll = random.uniform(0, sum(weight for _, weight in options))
    upto = 0.0
    for value, weight in options:
        upto += weight
        if roll <= upto:
            return value
    return options[-1][0]


def _tls_chrome_pairs() -> list[tuple[int, str]]:
    ids: Any = None
    if tls_client is not None:
        try:
            from tls_client.settings import CLIENT_IDENTIFIERS as ids  # type: ignore
        except Exception:
            ids = None
    pairs: list[tuple[int, str]] = []
    for ident in TLS_CHROME_IDS:
        if ids is not None and ident not in ids:
            continue
        pairs.append((int(ident.split("_")[1]), ident))
    return pairs


def _pick_tls(major: int) -> str:
    pairs = _tls_chrome_pairs()
    if not pairs:
        return "chrome_124"
    return min(pairs, key=lambda item: abs(item[0] - major))[1]


def _tls_ident_exists(ident: str) -> bool:
    if tls_client is None:
        return False
    try:
        from tls_client.settings import CLIENT_IDENTIFIERS as ids  # type: ignore
        return ident in ids
    except Exception:
        return False


def _pick_tls_ios(safari_version: str) -> str:
    """Closest Safari iOS TLS profile for a UA's Version/x.y."""
    nums = re.findall(r"\d+", safari_version or "")
    vmajor = int(nums[0]) if nums else 18
    vminor = int(nums[1]) if len(nums) > 1 else 0
    if vmajor >= 26:
        ident = "safari_ios_26_0"
    elif vmajor >= 18:
        ident = "safari_ios_18_5" if (vmajor > 18 or vminor >= 5) else "safari_ios_18_0"
    elif vmajor == 17:
        ident = "safari_ios_17_0"
    elif vmajor == 16:
        ident = "safari_ios_16_0"
    elif vmajor == 15:
        ident = "safari_ios_15_6"
    else:
        ident = "safari_ios_18_5"
    for candidate in (ident, "safari_ios_18_5", "safari_ios_18_0"):
        if _tls_ident_exists(candidate):
            return candidate
    return ident


def _pick_tls_firefox(major: int) -> str:
    """Closest Firefox TLS profile for a UA's Firefox/x.y ('' when unavailable)."""
    if tls_client is None:
        return ""
    try:
        from tls_client.settings import CLIENT_IDENTIFIERS as ids  # type: ignore
    except Exception:
        return ""
    pairs: list[tuple[int, str]] = []
    for ident in ids:
        match = re.match(r"firefox_(\d+)", str(ident))
        if match:
            pairs.append((int(match.group(1)), str(ident)))
    if not pairs:
        return ""
    return min(pairs, key=lambda item: abs(item[0] - int(major or 0)))[1]


@dataclass
class Footprint:
    os: str
    os_version: str
    platform: str
    user_agent: str
    browser: str
    browser_major: int
    browser_version: str
    locale: str
    accept_language: str
    timezone: str
    screen_w: int
    screen_h: int
    viewport_w: int
    viewport_h: int
    pixel_ratio: float
    color_depth: int
    hardware_concurrency: int
    device_memory: int
    gpu_vendor: str
    gpu_renderer: str
    canvas_hash: str
    audio_hash: str
    webgl_hash: str
    fonts_hash: str
    do_not_track: Optional[str]
    build_number: int
    client_launch_id: str
    launch_signature: str
    heartbeat_session_id: str
    tls_identifier: str
    grease: tuple[str, str]
    preset_fingerprint: str = ""
    preset_installation: str = ""
    device: str = ""

    def uses_client_hints(self) -> bool:
        """Only Chromium browsers send Sec-CH-UA* client hints."""
        return self.browser in ("Chrome", "Edge", "Opera", "Brave")

    def apply_geo(self, geo: Optional[dict[str, Any]]) -> None:
        """Align locale + timezone with the proxy exit's country."""
        if not geo:
            return
        code = str(geo.get("country_code") or "").upper()
        locale, accept = COUNTRY_LOCALES.get(code, ("en-US", "en-US,en;q=0.9"))
        self.locale, self.accept_language = locale, accept
        timezone = str(geo.get("timezone") or "").strip()
        if timezone and "/" in timezone:
            self.timezone = timezone

    def snapshot(self) -> dict[str, Any]:
        """JSON-safe copy of the full client identity for accounts.jsonl replay."""
        keys = ("os", "os_version", "platform", "user_agent", "browser", "browser_major",
                "browser_version", "locale", "accept_language", "timezone", "screen_w",
                "screen_h", "viewport_w", "viewport_h", "pixel_ratio", "color_depth",
                "hardware_concurrency", "device_memory", "gpu_vendor", "gpu_renderer",
                "canvas_hash", "audio_hash", "webgl_hash", "fonts_hash", "do_not_track",
                "build_number", "client_launch_id", "launch_signature",
                "heartbeat_session_id", "tls_identifier", "device")
        data: dict[str, Any] = {key: getattr(self, key) for key in keys}
        data["grease"] = list(self.grease)
        return data

    def sec_ch_ua(self) -> str:
        brand, version = self.grease
        major = self.browser_major
        return (f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
                f'"{brand}";v="{version}"')

    def super_properties(self) -> str:
        payload = {
            "os": self.os, "browser": self.browser, "device": self.device or "",
            "device_model_name": "",
            "system_locale": self.locale,
            "has_client_mods": False,
            "browser_user_agent": self.user_agent,
            "browser_version": self.browser_version,
            "os_version": self.os_version,
            "referrer": "", "referring_domain": "",
            "referrer_current": "", "referring_domain_current": "",
            "release_channel": "stable",
            "client_build_number": self.build_number,
            "client_event_source": None,
            "client_launch_id": self.client_launch_id,
            "launch_signature": self.launch_signature or None,
            "client_heartbeat_session_id": self.heartbeat_session_id,
            "client_app_state": "focused",
        }
        return base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()

    def apply_user_agent(self, user_agent: str) -> None:
        """Adopt a UA returned by a captcha solver without lying in other headers.

        Mirrors the Discord web client's browser/os detection so the UA header,
        X-Super-Properties and Sec-CH-UA hints stay mutually consistent.
        """
        if not user_agent:
            return
        self.user_agent = user_agent
        if re.search(r"iPhone", user_agent):
            self.device = "iPhone"
        elif re.search(r"iPad", user_agent):
            self.device = "iPad"
        elif re.search(r"Android", user_agent):
            self.device = "Android"
        else:
            self.device = ""

        browser, version = "Chrome", ""
        match = re.search(r"(?:Edg|EdgA|EdgiOS)/([\d.]+)", user_agent)
        if match:
            browser, version = "Edge", match.group(1)
        elif (match := re.search(r"(?:Firefox|FxiOS)/([\d.]+)", user_agent)):
            browser, version = "Firefox", match.group(1)
        elif (match := re.search(r"Chrome/([\d.]+)", user_agent)):
            browser, version = "Chrome", match.group(1)
        elif (match := re.search(r"Version/([\d.]+).*Safari/", user_agent)):
            mobile = bool(re.search(r"(iPhone|iPad|iPod)", user_agent)) and "Mobile/" in user_agent
            browser, version = ("Mobile Safari" if mobile else "Safari"), match.group(1)
        elif re.search(r"AppleWebKit/[\d.]+.*Safari/", user_agent):
            mobile = bool(re.search(r"(iPhone|iPad|iPod)", user_agent)) and "Mobile/" in user_agent
            browser, version = ("Mobile Safari" if mobile else "Safari"), ""
        self.browser = browser
        if version:
            try:
                self.browser_major = int(version.split(".")[0])
            except ValueError:
                pass
            self.browser_version = (f"{self.browser_major}.0.0.0" if browser == "Chrome"
                                    else version)
        elif browser == "Chrome":
            self.browser_version = f"{self.browser_major}.0.0.0"

        if "Windows" in user_agent:
            self.os, self.platform = "Windows", "Windows"
            versions = OS_VERSIONS.get("Windows")
            if versions:
                self.os_version = _weighted_choice(list(versions))
        elif re.search(r"iPhone|iPad|iPod", user_agent):
            self.os, self.platform = "iOS", "iOS"
            match = re.search(r"OS (\d+)[_](\d+)(?:[_](\d+))?", user_agent)
            self.os_version = ".".join(g for g in match.groups() if g) if match else self.os_version
            # phone-class hardware / viewport so the profile stays coherent
            self.screen_w, self.screen_h = random.choice(((390, 844), (393, 852), (430, 932)))
            self.viewport_w = self.screen_w
            self.viewport_h = self.screen_h - random.randint(100, 130)
            self.pixel_ratio, self.color_depth = 3.0, 24
            self.hardware_concurrency, self.device_memory = 6, 4
            self.gpu_vendor, self.gpu_renderer = "Apple", "Apple GPU"
        elif "Android" in user_agent:
            self.os, self.platform = "Android", "Android"
            match = re.search(r"Android ([\d.]+)", user_agent)
            if match:
                self.os_version = match.group(1)
        elif "Macintosh" in user_agent or "Mac OS X" in user_agent:
            self.os, self.platform = "Mac OS X", "macOS"
            versions = OS_VERSIONS.get(self.os)
            if versions:
                self.os_version = _weighted_choice(list(versions))
        elif "Linux" in user_agent:
            self.os, self.platform = "Linux", "Linux"
            versions = OS_VERSIONS.get(self.os)
            if versions:
                self.os_version = _weighted_choice(list(versions))

        if browser in ("Chrome", "Edge", "Opera", "Brave"):
            # Edge/Opera/Brave are Chromium: same TLS family, Chromium's major version
            self.tls_identifier = _pick_tls(self.browser_major)
        elif browser == "Firefox":
            ident = _pick_tls_firefox(self.browser_major)
            if ident:
                self.tls_identifier = ident
        elif browser in ("Mobile Safari", "Safari") and self.os == "iOS":
            self.tls_identifier = _pick_tls_ios(self.browser_version)
        elif browser == "Safari":
            if _tls_ident_exists("safari_16_0"):
                self.tls_identifier = "safari_16_0"


def make_footprint(preset: Optional[dict[str, Any]] = None,
                   geo: Optional[dict[str, Any]] = None) -> Footprint:
    preset = preset or {}
    os_name, ua_os, platform, _weight = _weighted_choice(
        [(item, item[3]) for item in OS_POOL])
    os_version = _weighted_choice(list(OS_VERSIONS[os_name]))
    locale, accept_language, zones = _weighted_choice(
        [(item, 8 if item[0] == "en-US" else 2) for item in LOCALE_POOL])
    timezone = random.choice(zones)
    major, tls_ident = random.choice(
        [(major, ident) for major, ident in _tls_chrome_pairs()
         for _ in range(CHROME_WEIGHTS.get(major, 1))])
    screen_w, screen_h = random.choice(SCREEN_POOL)
    if os_name == "Mac OS X":
        dpr = 2.0
    else:
        dpr = random.choice((1.0, 1.0, 1.0, 1.25, 1.5))
    if os_name == "Windows":
        cores = random.choice((4, 6, 8, 8, 12, 16, 16, 20, 24))
        memory = random.choice((4, 8, 8, 8))
    elif os_name == "Mac OS X":
        cores = random.choice((8, 8, 10, 12))
        memory = 8
    else:
        cores = random.choice((4, 8, 8, 12, 16))
        memory = random.choice((4, 8, 8))
    gpu_vendor, gpu_renderer = random.choice(GPU_POOLS[os_name])
    ua = (f"Mozilla/5.0 ({ua_os}) AppleWebKit/537.36 (KHTML, like Gecko) "
          f"Chrome/{major}.0.0.0 Safari/537.36")
    fp = Footprint(
        os=os_name, os_version=os_version, platform=platform,
        user_agent=ua, browser="Chrome", browser_major=major,
        browser_version=f"{major}.0.0.0",
        locale=locale, accept_language=accept_language, timezone=timezone,
        screen_w=screen_w, screen_h=screen_h,
        viewport_w=screen_w,
        viewport_h=max(360, screen_h - random.randint(80, 150)),
        pixel_ratio=dpr, color_depth=24,
        hardware_concurrency=cores, device_memory=memory,
        gpu_vendor=gpu_vendor, gpu_renderer=gpu_renderer,
        canvas_hash=rand_hex(64), audio_hash=rand_hex(64),
        webgl_hash=rand_hex(64), fonts_hash=rand_hex(64),
        do_not_track=random.choice((None, None, None, "1")),
        build_number=CLIENT_BUILD,
        client_launch_id=str(uuid.uuid4()),
        launch_signature="",
        heartbeat_session_id=str(uuid.uuid4()),
        tls_identifier=tls_ident,
        grease=random.choice(GREASE_BRANDS),
    )
    ua_override = preset.get("user_agent") or preset.get("ua")
    if ua_override:
        fp.apply_user_agent(str(ua_override))
    for key in ("os", "os_version", "platform", "browser", "browser_major", "browser_version",
                "locale", "timezone", "accept_language",
                "hardware_concurrency", "device_memory", "screen_w", "screen_h",
                "viewport_w", "viewport_h", "pixel_ratio", "color_depth", "gpu_vendor",
                "gpu_renderer", "canvas_hash", "audio_hash", "webgl_hash", "fonts_hash",
                "build_number", "do_not_track", "client_launch_id", "launch_signature",
                "heartbeat_session_id", "tls_identifier", "device"):
        if key in preset and preset[key] is not None:
            setattr(fp, key, preset[key])
    grease = preset.get("grease")
    if isinstance(grease, (list, tuple)) and len(grease) == 2:
        fp.grease = (str(grease[0]), str(grease[1]))
    if preset.get("fingerprint"):
        fp.preset_fingerprint = str(preset["fingerprint"])
    if preset.get("installation"):
        fp.preset_installation = str(preset["installation"])
    if geo and not any(preset.get(k) for k in ("locale", "timezone", "accept_language")):
        fp.apply_geo(geo)
    return fp


def make_account_footprint(preset: Optional[dict[str, Any]] = None,
                           geo: Optional[dict[str, Any]] = None) -> Footprint:
    """Footprint for the web registration flow (iPhone Safari from request #1).

    NoneCap's hCaptcha enterprise solver always presents iPhone Safari, so the
    account starts as iPhone Safari (TLS + UA + headers) instead of switching
    browser identity between the challenge request and the solved submit.
    """
    preset = preset or {}
    fp = make_footprint(preset, geo)
    if not (preset.get("user_agent") or preset.get("ua")):
        fp.apply_user_agent(IPHONE_UA)
        if geo and not any(preset.get(k) for k in ("locale", "timezone", "accept_language")):
            fp.apply_geo(geo)
    return fp


# --------------------------------------------------------------------------- #
# stealth: identity coherence audit + persistent identity ledger
# --------------------------------------------------------------------------- #

_FINGERPRINT_SHAPE = re.compile(r"^\d{15,20}\.[A-Za-z0-9_-]{20,32}$")


def audit_identity(profile: Footprint, geo: Optional[dict[str, Any]] = None) -> list[str]:
    """List client-side tells where the identity contradicts itself.

    Discord scores consistency: a UA that disagrees with the TLS family, a locale or
    timezone that disagrees with the exit IP, or a malformed fingerprint all read as
    automation.  Empty list = coherent identity.
    """
    tells: list[str] = []
    ua = str(profile.user_agent or "")
    tls = str(profile.tls_identifier or "").lower()
    browser = str(profile.browser or "")

    if browser in ("Chrome", "Edge", "Opera", "Brave"):
        if not tls.startswith("chrome_"):
            tells.append(f"tls={tls or '-'} does not match {browser} UA")
        major = re.search(r"(?:Chrome|Edg|OPR|Brave)/(\d+)", ua)
        if major and str(profile.browser_major) != major.group(1):
            tells.append(f"browser_major {profile.browser_major} != UA {major.group(1)}")
    elif browser == "Firefox":
        if not tls.startswith("firefox_"):
            tells.append(f"tls={tls or '-'} does not match Firefox UA")
    elif browser in ("Mobile Safari", "Safari"):
        want = "safari_ios_" if str(profile.platform).lower() in ("ios", "ipados") else "safari_"
        if not tls.startswith(want):
            tells.append(f"tls={tls or '-'} does not match {browser} UA")
        ver = re.search(r"Version/([\d.]+)", ua)
        if ver and profile.browser_version and not str(profile.browser_version).startswith(ver.group(1)):
            tells.append(f"browser_version {profile.browser_version} != UA Version/{ver.group(1)}")
    elif browser:
        tells.append(f"unknown browser family {browser}")

    ios = re.search(r"iPhone OS (\d+)[_](\d+)", ua)
    if ios and profile.os == "iOS":
        ua_os = f"{ios.group(1)}.{ios.group(2)}"
        if profile.os_version and not str(profile.os_version).startswith(ua_os):
            tells.append(f"os_version {profile.os_version} != UA {ua_os}")
    if profile.uses_client_hints() and browser in ("Mobile Safari", "Safari", "Firefox"):
        tells.append("client hints on a non-Chromium UA")

    if geo:
        code = str(geo.get("country_code") or "").upper()
        if code in COUNTRY_LOCALES:
            want_locale = COUNTRY_LOCALES[code][0]
            if profile.locale != want_locale:
                tells.append(f"locale {profile.locale} != exit {code} ({want_locale})")
        tz = str(geo.get("timezone") or "")
        if tz and "/" in tz and profile.timezone != tz:
            tells.append(f"timezone {profile.timezone} != exit {tz}")

    if profile.viewport_w > profile.screen_w or profile.viewport_h > profile.screen_h:
        tells.append("viewport larger than screen")
    for label, value in (("fingerprint", profile.preset_fingerprint),
                         ("installation", profile.preset_installation)):
        if value and not _FINGERPRINT_SHAPE.match(str(value)):
            tells.append(f"{label} malformed")
    return tells


class StealthLedger:
    """Persistent device-identity ledger: no two accounts ever share a client identity."""

    KINDS = ("launch", "heartbeat", "fingerprint", "installation", "username", "display")

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.used: dict[str, set[str]] = {kind: set() for kind in self.KINDS}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
        except Exception:
            return
        blob = saved.get("used") if isinstance(saved, dict) else None
        if not isinstance(blob, dict):
            return
        for kind in self.KINDS:
            values = blob.get(kind)
            if isinstance(values, list):
                self.used[kind] = {str(v) for v in values if v}

    def _save(self) -> None:
        payload = {"used": {kind: sorted(self.used[kind])[-4000:] for kind in self.KINDS},
                   "updated": round(time.time(), 1)}
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            atomic_write_text(self.path, json.dumps(payload))
        except Exception:
            pass

    def seen(self, kind: str, value: str) -> bool:
        with self.lock:
            return str(value) in self.used.get(kind, set())

    def claim_device(self, fp: Footprint) -> list[str]:
        """Claim an account's client-chosen identity; regenerate anything already used."""
        regen: list[str] = []
        with self.lock:
            for kind, attr in (("launch", "client_launch_id"), ("heartbeat", "heartbeat_session_id")):
                value = str(getattr(fp, attr) or "")
                if value and value in self.used[kind]:
                    setattr(fp, attr, str(uuid.uuid4()))
                    regen.append(attr)
                if str(getattr(fp, attr) or ""):
                    self.used[kind].add(str(getattr(fp, attr)))
            for kind, attr in (("fingerprint", "preset_fingerprint"),
                               ("installation", "preset_installation")):
                value = str(getattr(fp, attr) or "")
                if value and value in self.used[kind]:
                    setattr(fp, attr, "")
                    regen.append(attr)
                elif value:
                    self.used[kind].add(value)
            self._save()
        return regen


_LEDGERS: dict[str, StealthLedger] = {}
_LEDGER_LOCK = threading.Lock()


def _stealth_ledger() -> StealthLedger:
    path = os.path.join(INPUT_DIR, "stealth_state.json")
    with _LEDGER_LOCK:
        ledger = _LEDGERS.get(path)
        if ledger is None or ledger.path != path:
            ledger = StealthLedger(path)
            _LEDGERS[path] = ledger
        return ledger


def rand_human_handle(first: str = "", last: str = "") -> str:
    """Realistic Discord username: first.last / first_last / firstlast (+ optional digits)."""
    first = first or random.choice(FIRST_NAMES)
    last = last or random.choice(LAST_NAMES)
    digits = str(random.randint(1, 99)) if random.random() < 0.32 else ""
    roll = random.random()
    if roll < 0.32:
        handle = f"{first}.{last}{digits}"
    elif roll < 0.54:
        handle = f"{first}_{last}{digits}"
    elif roll < 0.72:
        handle = f"{first}{last}{digits}"
    elif roll < 0.84:
        handle = f"{first}.{last[:1]}{digits or random.randint(10, 99)}"
    elif roll < 0.94:
        handle = f"{first}{last[:1]}{digits or random.randint(10, 99)}"
    else:
        handle = f"{last}.{first}{digits}"
    handle = handle[:32].rstrip("._")
    return handle if len(handle) >= 3 else f"{first}{random.randint(100, 999)}"


def claim_human_handle() -> str:
    """A username never used by any earlier account (persistent ledger)."""
    ledger = _stealth_ledger()
    for _ in range(120):
        handle = rand_human_handle()
        with ledger.lock:
            if handle in ledger.used["username"]:
                continue
            ledger.used["username"].add(handle)
            ledger._save()
            return handle
    return f"{random.choice(FIRST_NAMES)}{random.randint(1000, 99999)}"


def claim_human_identity() -> tuple[str, str]:
    """Return (username, global_name) for a fresh account: real name, unique, maybe styled.

    Some display names carry a unicode font (bold/script/fraktur/...), some stay plain
    like ordinary users.  The plain name is claimed too, so the same person never shows
    up twice in either form.
    """
    ledger = _stealth_ledger()
    for _ in range(120):
        first = random.choice(FIRST_NAMES)
        last = random.choice(LAST_NAMES)
        handle = rand_human_handle(first, last)
        plain = f"{first.capitalize()} {last.capitalize()}"
        font = pick_display_font()
        display = (stylize_display(plain, font)[:32] if font else plain)
        with ledger.lock:
            if (handle in ledger.used["username"] or plain in ledger.used["display"]
                    or display in ledger.used["display"]):
                continue
            ledger.used["username"].add(handle)
            ledger.used["display"].add(plain)
            ledger.used["display"].add(display)
            ledger._save()
            return handle, display
    handle = claim_human_handle()
    plain = f"{random.choice(FIRST_NAMES).capitalize()} {random.choice(LAST_NAMES).capitalize()}"
    return handle, stylize_display(plain, random.choice(FONT_NAMES))[:32]


def copy_cookies(src, dst) -> int:
    """Carry the cookie jar to a rebuilt transport (same browser, new TLS/exit)."""
    jar = getattr(src, "cookies", None)
    target = getattr(dst, "cookies", None)
    if jar is None or target is None:
        return 0
    copied = 0
    try:
        items = list(jar)
    except Exception:
        return 0
    for cookie in items:
        name = getattr(cookie, "name", "")
        if not name:
            continue
        try:
            target.set(name, getattr(cookie, "value", ""),
                       domain=getattr(cookie, "domain", "") or "",
                       path=getattr(cookie, "path", "/") or "/")
            copied += 1
        except Exception:
            pass
    return copied


def is_locked_response(data: Any) -> bool:
    try:
        blob = json.dumps(data, ensure_ascii=False).lower()
    except (TypeError, ValueError):
        blob = str(data).lower()
    return any(marker in blob for marker in LOCK_MARKERS)


def is_action_gate(data: Any) -> bool:
    """True for Discord's 40002 verify/phone action gate payload (guilds/settings/invites)."""
    if not isinstance(data, dict):
        return False
    if data.get("code") == 40002:
        return True
    text = str(data.get("message") or "").lower()
    return bool(is_locked_response(data) or "verif" in text or "phone" in text)


def is_email_invalid(data: Any) -> bool:
    """True for Discord's register 400 EMAIL_INVALID (blocked/disposable domain or bad address)."""
    try:
        blob = json.dumps(data, ensure_ascii=False).lower() if isinstance(data, (dict, list)) else str(data).lower()
    except (TypeError, ValueError):
        blob = str(data).lower()
    return "email_invalid" in blob or ("invalid email" in blob and "email" in blob)


def is_login_location_challenge(data: Any) -> bool:
    """400 from /auth/login telling us Discord mailed a new-location authorize link."""
    try:
        blob = json.dumps(data, ensure_ascii=False).lower()
    except (TypeError, ValueError):
        blob = str(data).lower()
    return ("account_login_verification_email" in blob
            or "new login location" in blob)


def is_captcha_challenge(data: Any) -> bool:
    """True when a 400 carries an hCaptcha challenge to solve (sitekey/rqdata/etc.).

    The phone endpoint words its captcha_key differently ("You need to update your app to
    verify your phone number.") so detection keys on the challenge fields, not the text.
    """
    if not isinstance(data, dict):
        return False
    ckey = data.get("captcha_key") or []
    if isinstance(ckey, str):
        ckey = [ckey]
    if "captcha-required" in ckey:
        return True
    return bool(data.get("captcha_sitekey") or data.get("captcha_rqdata")
                or data.get("captcha_rqtoken") or data.get("captcha_session_id"))


def is_phone_invalid(data: Any) -> bool:
    """True for Discord's 400 INVALID_PHONE_NUMBER form error."""
    try:
        blob = json.dumps(data, ensure_ascii=False).lower() if isinstance(data, (dict, list)) else str(data).lower()
    except (TypeError, ValueError):
        blob = str(data).lower()
    return "invalid_phone_number" in blob or "phone number is invalid" in blob


def phone_message_key(msg: Any) -> str:
    """Stable identity for an inbox message (sender + text, no relative age)."""
    if not isinstance(msg, dict):
        return ""
    sender = str(msg.get("sender") or "").strip()
    text = str(msg.get("text") or "").strip()
    if not sender and not text:
        return ""
    return f"{sender}|{text}"


def extract_discord_code(msg: Any) -> str:
    """Pull the verification code out of a Discord SMS inbox entry (localized-safe)."""
    if not isinstance(msg, dict):
        return ""
    sender = str(msg.get("sender") or "")
    text = str(msg.get("text") or "")
    if "discord" not in f"{sender} {text}".lower():
        return ""
    code = str(msg.get("code") or "").strip()
    if re.fullmatch(r"\d{6,8}", code):
        return code
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    return m.group(1) if m else ""


INVITE_CODE_RE = re.compile(r"(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9\-_]+)", re.I)
INVITE_PLAIN_RE = re.compile(r"^[A-Za-z0-9\-_]{2,64}$")


def parse_invite_code(value: Any) -> str:
    """Extract a Discord invite code from a full link or a bare code."""
    text = str(value or "").strip()
    if not text:
        return ""
    match = INVITE_CODE_RE.search(text)
    if match:
        return match.group(1)
    if INVITE_PLAIN_RE.match(text):
        return text
    return ""


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #


@dataclass
class Mailbox:
    email: str
    password: str = ""
    provider: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class ProviderError(RuntimeError):
    pass


class BaseProvider:
    name = "base"

    def available(self) -> bool:
        return True

    def create(self) -> Mailbox:
        raise NotImplementedError

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        raise NotImplementedError


class TempMailProvider(BaseProvider):
    name = "tempmail"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base = cfg["TEMPMAIL_BASE"].rstrip("/")
        self.domain = cfg["TEMPMAIL_DOMAIN"].strip()
        self.domains: list[str] = []
        self._domains_at = 0.0
        self._lock = threading.Lock()

    def available(self) -> bool:
        return _is_set(self.base)

    def _domain_options(self) -> list[str]:
        """mecx-style API: GET /api/generate?domains=true -> {success, domains:[...]}."""
        now = time.time()
        with self._lock:
            if self._domains_at and now - self._domains_at < (600 if self.domains else 120):
                return list(self.domains)
            self._domains_at = now
        found: list[str] = []
        for url, params in ((f"{self.base}/api/generate", {"domains": "true"}),
                            (f"{self.base}/api/domains", None)):
            try:
                res = outbound_request("GET", url, params=params, timeout=10, attempts=2)
                data = res.json()
            except Exception:
                continue
            items: Any = data
            if isinstance(data, dict):
                items = data.get("domains") or data.get("data") or data.get("result") or []
            for item in items or []:
                if isinstance(item, str):
                    dom = item
                elif isinstance(item, dict):
                    dom = item.get("domain") or item.get("name") or item.get("value")
                else:
                    dom = None
                if isinstance(dom, str) and "." in dom and "@" not in dom:
                    dom = dom.strip()
                    if dom and "*" not in dom and " " not in dom:
                        found.append(dom)
            if found:
                break
        with self._lock:
            self.domains = list(dict.fromkeys(found))
            self._domains_at = time.time()
        return list(self.domains)

    def create(self) -> Mailbox:
        """mecx-style API: POST /api/generate json {domain?, customUsername?} -> {success, email}."""
        if self.domain:
            candidates: list[Optional[str]] = [self.domain]
        else:
            options = self._domain_options()
            random.shuffle(options)
            candidates = list(options[:3]) + [None]
        errors: list[str] = []
        for domain in candidates:
            # a plausible human local part reads far better than the API's random gibberish
            for custom in (True, False):
                body: dict[str, Any] = {}
                if domain:
                    body["domain"] = domain
                if custom:
                    body["customUsername"] = rand_email_local()
                try:
                    res = outbound_request("POST", f"{self.base}/api/generate", json_body=body,
                                           timeout=20, attempts=2)
                    data = res.json()
                except Exception as exc:
                    raise ProviderError(f"tempmail generate failed: {exc}") from exc
                if isinstance(data, dict) and data.get("success") and data.get("email"):
                    return Mailbox(email=str(data["email"]), provider=self.name)
                errors.append(f"{domain or 'auto'}: {str(data)[:110]}")
        raise ProviderError("tempmail rejected: " + " | ".join(errors[-2:]))

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        try:
            res = outbound_request("GET", f"{self.base}/api/emails",
                                   params={"address": box.email, "bundle": "true"},
                                   timeout=20, attempts=1)
            data = res.json()
        except Exception:
            return []
        items = data.get("emails") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        out: list[tuple[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = item.get("id")
            if not mid:
                continue
            blob = json.dumps(item)
            if not any(key in item for key in ("html", "text", "content", "body")):
                try:
                    one = outbound_request("GET", f"{self.base}/api/emails",
                                           params={"address": box.email, "id": mid},
                                           timeout=20, attempts=1).json()
                    got = None
                    if isinstance(one, dict):
                        got = one.get("email") or one.get("emails")
                    if isinstance(got, list) and got:
                        blob = json.dumps(got[0])
                    elif isinstance(got, dict):
                        blob = json.dumps(got)
                except Exception:
                    pass
            out.append((str(mid), blob))
        return out


class TempMailIOProvider(BaseProvider):
    """temp-mail.io public API: POST /v3/email/new -> {email, token}; GET /v3/email/{email}/messages."""
    name = "tempmailio"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base = str(cfg.get("TEMPMAILIO_BASE") or "https://api.internal.temp-mail.io/api").rstrip("/")
        self.domain = str(cfg.get("TEMPMAILIO_DOMAIN") or "").strip()
        self.domains: list[str] = []
        self._domains_at = 0.0
        self._lock = threading.Lock()

    def available(self) -> bool:
        return _is_set(self.base)

    @staticmethod
    def _headers() -> dict[str, str]:
        return {"Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://temp-mail.io", "Referer": "https://temp-mail.io/",
                "Application-Name": "web", "Application-Version": "1.0",
                "X-CORS-Header": "1"}

    def _domain_options(self) -> list[str]:
        now = time.time()
        with self._lock:
            if self._domains_at and now - self._domains_at < (600 if self.domains else 120):
                return list(self.domains)
            self._domains_at = now
        found: list[str] = []
        try:
            res = outbound_request("GET", f"{self.base}/v4/domains", headers=self._headers(),
                                   timeout=15, attempts=2)
            data = res.json()
            items = data.get("domains") if isinstance(data, dict) else data
            for item in items or []:
                name = item.get("name") if isinstance(item, dict) else item
                if isinstance(name, str) and "." in name and " " not in name:
                    found.append(name.strip())
        except Exception:
            pass
        with self._lock:
            self.domains = list(dict.fromkeys(found))
            self._domains_at = time.time()
        return list(self.domains)

    def create(self) -> Mailbox:
        if self.domain:
            options = [self.domain]
        else:
            options = self._domain_options()
            random.shuffle(options)
            options = options[:4] or [""]
        errors: list[str] = []
        for domain in options:
            body: dict[str, Any] = {"min_name_length": 10, "max_name_length": 10}
            if domain:
                body["domain"] = domain
            try:
                res = outbound_request("POST", f"{self.base}/v3/email/new",
                                       headers=self._headers(), json_body=body,
                                       timeout=20, attempts=2)
                data = res.json()
            except Exception as exc:
                raise ProviderError(f"tempmailio generate failed: {exc}") from exc
            if isinstance(data, dict) and data.get("email"):
                return Mailbox(email=str(data["email"]), provider=self.name,
                               meta={"token": str(data.get("token") or "")})
            errors.append(f"{domain or 'auto'}: {str(data)[:110]}")
        raise ProviderError("tempmailio rejected: " + " | ".join(errors[-2:]))

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        # the @ in the path must stay raw: percent-encoding it answers 400 "Email not found"
        try:
            res = outbound_request("GET", f"{self.base}/v3/email/{box.email}/messages",
                                   headers=self._headers(), timeout=20, attempts=1)
            data = res.json()
        except Exception:
            return []
        items = data if isinstance(data, list) else (
            data.get("messages") if isinstance(data, dict) else None)
        if not isinstance(items, list):
            return []
        out: list[tuple[str, str]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            out.append((str(item["id"]), json.dumps(item)))
        return out


class MailcowProvider(BaseProvider):
    name = "mailcow"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.host = cfg["MAILCOW_HOST"].strip()
        self.domain = cfg["MAILCOW_DOMAIN"].strip()
        self.key = cfg["MAILCOW_KEY"].strip()
        self.api = f"https://{self.host}/api/v1" if self.host else ""

    def available(self) -> bool:
        return all(_is_set(v) for v in (self.host, self.domain, self.key))

    def create(self) -> Mailbox:
        local = "d" + rand_str(11)
        password = rand_password(16)
        body = {"local_part": local, "domain": self.domain, "name": local,
                "password": password, "password2": password, "quota": "1024",
                "active": "1", "force_pw_update": "0",
                "tls_enforce_in": "0", "tls_enforce_out": "0"}
        try:
            res = outbound_request("POST", f"{self.api}/add/mailbox", json_body=body,
                                   headers={"X-API-Key": self.key,
                                            "Content-Type": "application/json"},
                                   timeout=30, verify=False, attempts=2)
        except Exception as exc:
            raise ProviderError(f"mailcow create failed: {exc}") from exc
        try:
            data = res.json()
        except Exception:
            raise ProviderError(f"mailcow HTTP {res.status_code}")
        first = data[0] if isinstance(data, list) and data else data
        if isinstance(first, dict) and first.get("type") == "error":
            raise ProviderError(f"mailcow: {first.get('msg')}")
        return Mailbox(email=f"{local}@{self.domain}", password=password, provider=self.name)

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        conn = None
        try:
            conn = imaplib.IMAP4_SSL(self.host, 993, timeout=30)
            conn.login(box.email, box.password)
            conn.select("INBOX", readonly=False)
            for criterion in ('(UNSEEN FROM "discord")', "(UNSEEN)", "(ALL)"):
                status, ids = conn.search(None, criterion)
                if status != "OK" or not ids or not ids[0]:
                    continue
                for num in reversed(ids[0].split()[-10:]):
                    status, parts = conn.fetch(num, "(RFC822)")
                    if status != "OK":
                        continue
                    for part in parts:
                        if isinstance(part, tuple):
                            out.append((num.decode(), part[1].decode("utf-8", "ignore")))
                if out:
                    break
        except Exception as exc:
            dbg(f"imap error: {exc}")
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass
        return out


class Hotmail007Provider(BaseProvider):
    name = "hotmail007"

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.base = cfg["HOTMAIL007_BASE"].rstrip("/")
        self.key = cfg["HOTMAIL007_KEY"].strip()
        self.product = cfg["HOTMAIL007_PRODUCT_ID"]
        self.auto_buy = bool(cfg["HOTMAIL007_AUTO_BUY"])
        self.quantity = cfg["HOTMAIL007_BUY_QUANTITY"]
        self.pool: list[Mailbox] = []
        self.lock = threading.Lock()
        self.buying = False

    def available(self) -> bool:
        return _is_set(self.key)

    def _parse(self, data: Any) -> list[Mailbox]:
        found: list[Mailbox] = []
        raw = data.get("data") if isinstance(data, dict) else data
        items: list[Any] = raw if isinstance(raw, list) else (
            [c for c in re.split(r"[\r\n,]+", raw) if c.strip()] if isinstance(raw, str) else [])
        for item in items:
            if isinstance(item, dict):
                email = item.get("email") or item.get("mail") or item.get("account")
                pwd = item.get("password") or item.get("pass") or ""
                if email:
                    found.append(Mailbox(email=str(email), password=str(pwd),
                                         provider=self.name, meta=item))
            elif isinstance(item, str) and "@" in item:
                text = item.strip()
                parts = re.split(r"\s*[:\t|]\s*", text, maxsplit=1)
                if len(parts) == 1:
                    parts = text.split(None, 1)
                if "@" in parts[0]:
                    found.append(Mailbox(email=parts[0].strip(),
                                         password=(parts[1].strip() if len(parts) > 1 else ""),
                                         provider=self.name))
        return found

    def buy(self, qty: int) -> None:
        with self.lock:
            if self.buying:
                return
            self.buying = True
        try:
            payload = {"client_key": self.key, "product_id": self.product, "quantity": qty}
            res = outbound_request("POST", f"{self.base}/api/buy", json_body=payload,
                                   timeout=60, attempts=2)
            if res.status_code >= 400:
                res = outbound_request("POST", f"{self.base}/api/buy", data=payload,
                                       timeout=60, attempts=1)
            accounts = self._parse(res.json())
            with self.lock:
                self.pool.extend(accounts)
            ok(f"hotmail007 bought {len(accounts)}")
        except Exception as exc:
            err(f"hotmail007 buy failed: {exc}")
        finally:
            with self.lock:
                self.buying = False

    def create(self) -> Mailbox:
        with self.lock:
            if self.pool:
                return self.pool.pop(0)
        if self.auto_buy:
            self.buy(self.quantity)
            with self.lock:
                if self.pool:
                    return self.pool.pop(0)
        raise ProviderError("hotmail007 pool empty")

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        params = {"client_key": self.key, "email": box.email}
        order_id = box.meta.get("order_id") or box.meta.get("id")
        if order_id:
            params["order_id"] = order_id
        try:
            data = outbound_request("GET", f"{self.base}/api/get-code", params=params,
                                    timeout=30, attempts=1).json()
        except Exception:
            return []
        blob = json.dumps(data)
        return [(box.email, blob)] if ("@" in blob or "http" in blob) else []


# --------------------------------------------------------------------------- #
# custom mailboxes (input/mailboxes.json)
#
# He can register the email an account belongs to and where its inbox lives
# (IMAP host + app password, or any built-in provider looked up by address).
# The engine reads verification mail and the "new login location" authorize
# mail from the registered mailbox, and emails flagged use_for_forge are
# claimed first when forging.
# --------------------------------------------------------------------------- #

MAILBOX_PROVIDERS = ("imap", "tempmail", "tempmailio", "mailcow", "hotmail007")
_MAILBOX_CACHE: dict[str, Any] = {"key": None, "entries": []}
_MAILBOX_CACHE_LOCK = threading.RLock()
_MAILBOX_POOL_LOCK = threading.RLock()
_MAIL_URL_RE = re.compile(r"https?://[^\s\"'<>\\\)\]]+")


def mailboxes_path() -> str:
    return os.path.join(INPUT_DIR, "mailboxes.json")


def _norm_mailbox_entry(raw: Any, now: float = 0.0) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    email = str(raw.get("email") or "").strip().lower()
    if "@" not in email or " " in email or email.startswith("@") or email.endswith("@"):
        return None
    provider = str(raw.get("provider") or "").strip().lower()
    host = str(raw.get("host") or "").strip()
    if provider in ("", "auto", "custom"):
        provider = "imap" if host else "auto"
    elif provider in ("gmail", "outlook", "imaps", "imap_ssl"):
        provider = "imap"
    if provider not in MAILBOX_PROVIDERS and provider != "auto":
        provider = "imap" if host else "auto"
    if provider == "auto" and host:
        provider = "imap"
    try:
        port = int(raw.get("port") or 993)
    except (TypeError, ValueError):
        port = 993
    port = max(1, min(65535, port))
    try:
        added = float(raw.get("added_at") or 0) or (now or time.time())
        used_at = float(raw.get("used_at") or 0) or None
    except (TypeError, ValueError):
        added, used_at = (now or time.time()), None
    return {
        "email": email,
        "provider": provider,
        "host": host,
        "port": port,
        "user": str(raw.get("user") or "").strip(),
        "password": str(raw.get("password") or ""),
        "folder": str(raw.get("folder") or "").strip() or "INBOX",
        "note": str(raw.get("note") or "").strip()[:200],
        "use_for_forge": _as_bool(raw.get("use_for_forge", False)),
        "used": _as_bool(raw.get("used", False)),
        "added_at": added,
        "used_at": used_at,
    }


def _read_mailbox_entries() -> list[dict[str, Any]]:
    path = mailboxes_path()
    try:
        st = os.stat(path)
        key: Any = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    with _MAILBOX_CACHE_LOCK:
        if key is not None and _MAILBOX_CACHE.get("key") == key:
            return [dict(e) for e in _MAILBOX_CACHE.get("entries") or []]
        if key is None:
            _MAILBOX_CACHE.update({"key": None, "entries": []})
            return []
        entries: list[dict[str, Any]] = []
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            raw = data.get("mailboxes") if isinstance(data, dict) else data
            seen: set[str] = set()
            for item in raw or []:
                entry = _norm_mailbox_entry(item)
                if entry and entry["email"] not in seen:
                    seen.add(entry["email"])
                    entries.append(entry)
        except Exception:
            entries = []
        _MAILBOX_CACHE.update({"key": key, "entries": entries})
        return [dict(e) for e in entries]


def load_custom_mailboxes() -> list[dict[str, Any]]:
    """Return the normalized mailbox registry (input/mailboxes.json), cached by mtime."""
    return _read_mailbox_entries()


def save_custom_mailboxes(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    clean: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in entries or []:
        entry = _norm_mailbox_entry(item)
        if entry and entry["email"] not in seen:
            seen.add(entry["email"])
            clean.append(entry)
    with _MAILBOX_CACHE_LOCK:
        os.makedirs(INPUT_DIR, exist_ok=True)
        atomic_write_text(mailboxes_path(), json.dumps({"mailboxes": clean}, indent=2) + "\n")
        _MAILBOX_CACHE.update({"key": None, "entries": []})
    return clean


def custom_mailbox_for(email: Any) -> Optional[dict[str, Any]]:
    key = str(email or "").strip().lower()
    if "@" not in key:
        return None
    for entry in _read_mailbox_entries():
        if entry["email"] == key:
            return entry
    return None


def mailbox_meta(entry: dict[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if entry.get("host"):
        meta["host"] = str(entry["host"])
        meta["port"] = int(entry.get("port") or 993)
    if entry.get("user"):
        meta["user"] = str(entry["user"])
    if entry.get("folder"):
        meta["folder"] = str(entry["folder"])
    return meta


def mailbox_from_entry(entry: dict[str, Any], fallback_provider: str = "") -> Mailbox:
    pname = str(entry.get("provider") or "auto")
    if pname in ("", "auto"):
        pname = "imap" if entry.get("host") else str(fallback_provider or CFG.get("MAIL_PROVIDER") or "tempmail")
    return Mailbox(email=str(entry.get("email") or ""), password=str(entry.get("password") or ""),
                   provider=pname, meta=mailbox_meta(entry))


def mailbox_for_account(email: str, fallback_provider: str = "") -> Mailbox:
    """Mailbox for an existing account: registry entry wins, else the recorded provider."""
    entry = custom_mailbox_for(email)
    if entry is not None:
        return mailbox_from_entry(entry, fallback_provider=fallback_provider)
    return Mailbox(email=str(email or "").strip(),
                   provider=str(fallback_provider or CFG.get("MAIL_PROVIDER") or "tempmail"))


def claim_custom_mailbox() -> Optional[dict[str, Any]]:
    """Atomically mark the next unused use_for_forge email as claimed and return it."""
    with _MAILBOX_POOL_LOCK:
        entries = _read_mailbox_entries()
        for entry in entries:
            if entry.get("use_for_forge") and not entry.get("used"):
                entry["used"] = True
                entry["used_at"] = time.time()
                save_custom_mailboxes(entries)
                return entry
    return None


def _strip_html(text: str) -> str:
    plain = re.sub(r"<[^>]+>", " ", str(text or ""))
    return re.sub(r"\s+", " ", html.unescape(plain)).strip()


def extract_mail_links(text: str) -> list[str]:
    out: list[str] = []
    for match in _MAIL_URL_RE.finditer(str(text or "")):
        url = match.group(0).replace("&amp;", "&").rstrip(".,;:")
        if url not in out:
            out.append(url)
    return out


def parse_raw_mail(raw: Any, limit: int = 8000) -> dict[str, Any]:
    """Decode RFC822 bytes (IMAP) into a flat dict the mail + location flows can read."""
    data = raw if isinstance(raw, (bytes, bytearray)) else str(raw or "").encode("utf-8", "ignore")
    try:
        msg = BytesParser(policy=email_policy.default).parsebytes(bytes(data))
    except Exception:
        text = str(raw or "")
        return {"message_id": "", "subject": "", "from": "", "to": "", "date": "",
                "text": text[:limit], "html": "", "snippet": re.sub(r"\s+", " ", text)[:280],
                "links": extract_mail_links(text)}

    def hdr(name: str) -> str:
        try:
            return str(msg.get(name) or "").strip()
        except Exception:
            return ""

    texts: list[str] = []
    htmls: list[str] = []
    try:
        parts = list(msg.walk()) if msg.is_multipart() else [msg]
    except Exception:
        parts = [msg]
    for part in parts:
        try:
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            if part.get_content_disposition() == "attachment":
                continue
            body = part.get_content()
        except Exception:
            continue
        if ctype == "text/plain":
            texts.append(str(body))
        else:
            htmls.append(str(body))
    text = "\n".join(texts).strip()
    html_text = "\n".join(htmls).strip()
    plain = text or _strip_html(html_text)
    return {
        "message_id": hdr("Message-ID"), "subject": hdr("Subject"), "from": hdr("From"),
        "to": hdr("To"), "date": hdr("Date"),
        "text": text[:limit], "html": html_text[:limit],
        "snippet": re.sub(r"\s+", " ", plain)[:280],
        "links": extract_mail_links(text + "\n" + html_text),
    }


# Mail classification.  Discord's verification and suspension notices also carry
# click.discord.com tracking links, so "has a click link" alone is not a location mail.
# Lists cover the common localized templates (subject/body) and English template bits
# that Discord keeps untranslated ("Trust and Safety", "Verify Email").
_MAIL_SUSPEND_TERMS = (
    "account suspended", "account has been suspended", "account was suspended",
    "suspended your account", "suspended due to", "suspension of your account",
    "account has been disabled", "account disabled", "account terminated",
    "violation of our terms", "violation of terms", "violated our terms",
    "terms of service violation", "community guidelines violation",
    "trust and safety", "anti-abuse", "platform abuse", "spam and/or abuse",
    "cuenta suspendida", "cuenta ha sido suspendida", "suspendimos tu cuenta",
    "conta suspensa", "conta foi suspensa", "suspendemos sua conta",
    "аккаунт заблокирован", "учетная запись заблокирована", "приостановлен",
    "нарушение условий", "tài khoản bị đình chỉ", "tài khoản của bạn đã bị đình chỉ",
    "đình chỉ tài khoản", "akun ditangguhkan", "akun anda telah ditangguhkan",
    "penangguhan akun", "konto zostało zawieszone", "zawiesiliśmy twoje konto",
    "zawieszono konto", "paskyra sustabdyta", "paskyra buvo sustabdyta",
    "sustabdėme jūsų paskyrą", "account is opgeschort", "account werd geschorst",
    "je account is geschorst", "konto wurde gesperrt", "konto gesperrt",
    "compte suspendu", "compte a été suspendu", "hesabınız askıya alındı",
    "hesap askıya alındı", "تم تعليق حسابك", "تعليق حسابك", "खाता निलंबित",
    "आपका खाता निलंबित", "アカウントが停止", "アカウントを停止", "계정이 정지",
    "계정이 일시 정지", "账号已被停用", "账号已被封禁", "账户已被暂停",
    "บัญชีถูกระงับ", "ระงับการใช้งาน",
)
_MAIL_VERIFY_TERMS = (
    "verify email", "verify your email", "verify your e-mail", "verify email address",
    "confirm your email", "confirm your e-mail", "confirm email address",
    "thanks for registering", "thank you for registering", "email verification",
    "verification email", "activate your account",
    "ยืนยันที่อยู่อีเมล", "ยืนยันอีเมล",
    "verifica tu correo", "confirma tu correo", "gracias por registrarte",
    "verifique seu e-mail", "confirme seu e-mail", "obrigado por se registrar",
    "подтвердите свою электронную почту", "подтвердите email", "спасибо за регистрацию",
    "xác minh địa chỉ email", "xác minh email", "cảm ơn bạn đã đăng ký",
    "verifikasi alamat email", "verifikasi email", "terima kasih telah mendaftar",
    "zweryfikuj swój adres e-mail", "zweryfikuj e-mail", "dziękujemy za rejestrację",
    "patvirtinkite savo el. pašto", "patvirtinkite el. paštą",
    "verifieer je e-mailadres", "bevestig je e-mailadres",
    "bestätige deine e-mail-adresse", "bestätigen sie ihre e-mail-adresse",
    "vérifiez votre adresse e-mail", "confirmez votre adresse e-mail",
    "メールアドレスを確認", "メールアドレスの確認", "이메일 주소를 인증",
    "이메일 주소 확인", "验证您的电子邮件地址", "验证你的邮箱地址",
)
_MAIL_LOCATION_TERMS = (
    "login location", "new login", "new-location", "new location", "unrecognized login",
    "verify your login", "authorize this login", "suspicious login", "new sign-in",
    "new sign in", "новое местоположение", "новый вход", "нового входа",
    "nueva ubicación", "nuevo inicio de sesión", "novo local", "novo login",
    "nova localização", "novo início de sessão", "vị trí mới", "đăng nhập mới",
    "lokasi baru", "login baru", "nowej lokalizacji", "nowa lokalizacja",
    "nowego logowania", "naują vietą", "nauja vieta", "naujo prisijungimo",
    "nieuwe locatie", "nieuwe inlog", "nieuwe aanmelding", "neuen ort", "neuer ort",
    "neue anmeldung", "neuen standort", "nouvel emplacement", "nouvelle connexion",
    "yeni konum", "yeni giriş", "新しい場所", "新しいログイン", "새로운 위치",
    "새 위치", "새 로그인", "新位置", "新地点", "新登录", "สถานที่ใหม่",
    "ตำแหน่งที่ตั้งใหม่",
)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def mail_kind(item: dict[str, Any]) -> str:
    """Classify a mail item: 'suspend' | 'verify' | 'location' | 'other'."""
    if not isinstance(item, dict):
        return "other"
    subject = str(item.get("subject") or "")
    body = " ".join(str(item.get(k) or "") for k in ("text", "snippet"))
    html_text = _strip_html(str(item.get("html") or ""))
    blob = f"{subject}\n{body}\n{html_text}".lower()
    links = [str(u).lower() for u in (item.get("links") or [])]
    has_click = "click.discord.com" in blob or any("click.discord.com" in u for u in links)
    has_discord = has_click or "discord" in blob or any("discord" in u for u in links)
    if any(t in blob for t in _MAIL_SUSPEND_TERMS):
        return "suspend"
    if any(t in blob for t in _MAIL_VERIFY_TERMS):
        return "verify"
    if any(t in blob for t in _MAIL_LOCATION_TERMS) and has_discord:
        return "location"
    if has_click and _IPV4_RE.search(blob):
        # localized location template that matched none of the words above: it is
        # the only Discord mail carrying the login IP plus a click link
        return "location"
    return "other"


def _mail_item_from_blob(blob: Any) -> dict[str, Any]:
    item: Any = blob
    if isinstance(blob, (str, bytes, bytearray)):
        try:
            item = json.loads(blob)
        except Exception:
            item = None
    if not isinstance(item, dict):
        item = {"text": str(blob or ""), "html": ""}
    text = str(item.get("text") or item.get("body") or "")
    html_text = str(item.get("html") or item.get("content") or "")
    plain = text or _strip_html(html_text)
    links = item.get("links")
    if not isinstance(links, list):
        links = extract_mail_links(text + "\n" + html_text + "\n" + str(blob or "")[:4000])
    links = [str(u) for u in links if isinstance(u, str) and u]
    discord = [u for u in links if "discord" in u.lower()]
    ordered = list(dict.fromkeys(discord + links))
    subject = str(item.get("subject") or "")
    sender = str(item.get("from") or item.get("sender") or "")
    date = str(item.get("date") or item.get("created_at") or "")
    snippet = str(item.get("snippet") or re.sub(r"\s+", " ", plain))
    kind = mail_kind({"subject": subject, "from": sender, "text": text, "html": html_text,
                      "snippet": snippet, "links": ordered})
    return {
        "subject": subject,
        "from": sender,
        "date": date,
        "snippet": snippet[:280],
        "links": ordered[:8],
        "text": text[:1500], "html": html_text[:1500],
        "kind": kind,
    }


def mail_is_location(item: dict[str, Any]) -> bool:
    """True only for a Discord new-login-location mail (verify/suspend mail excluded)."""
    return mail_kind(item) == "location"


def _imap_pull(host: str, port: int, user: str, password: str, folder: str = "INBOX",
               limit: int = 12) -> tuple[list[tuple[str, bytes]], str]:
    """Read the latest `limit` messages over IMAP SSL (read-only). Returns ([(uid, raw)], error)."""
    conn = None
    found: list[tuple[str, bytes]] = []
    try:
        conn = imaplib.IMAP4_SSL(host, int(port or 993), timeout=30)
        conn.login(user, password)
        status, _data = conn.select(folder or "INBOX", readonly=True)
        if status != "OK":
            return [], f"cannot open folder {folder!r}: {status}"
        status, data = conn.uid("search", None, "ALL")
        uids = data[0].split() if status == "OK" and data and data[0] else []
        for uid in reversed(uids[-max(1, int(limit)):]):
            try:
                status, parts = conn.uid("fetch", uid, "(RFC822)")
            except Exception:
                status, parts = "NO", []
            if status != "OK":
                continue
            for part in parts or []:
                if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], (bytes, bytearray)):
                    found.append((uid.decode("ascii", "ignore"), bytes(part[1])))
        return found, ""
    except imaplib.IMAP4.error as exc:
        return [], f"imap login/command failed: {exc}"
    except Exception as exc:
        return [], f"imap error: {type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


class ImapProvider(BaseProvider):
    """Read-only IMAP mailbox (host + app password) for a registered email."""
    name = "imap"

    def __init__(self, cfg: Optional[dict[str, Any]] = None) -> None:
        self.cfg = cfg or CFG

    def available(self) -> bool:
        return True

    def create(self) -> Mailbox:
        raise ProviderError("imap mailboxes are read-only - add emails in the dashboard Emails tab")

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        host = str(box.meta.get("host") or "").strip()
        if not host:
            return []
        port = int(box.meta.get("port") or 993)
        user = str(box.meta.get("user") or box.email).strip()
        password = str(box.password or box.meta.get("password") or "")
        folder = str(box.meta.get("folder") or "INBOX").strip() or "INBOX"
        raw_items, error = _imap_pull(host, port, user, password, folder, limit=12)
        if error:
            dbg(f"imap {host}: {error}")
            return []
        out: list[tuple[str, str]] = []
        for uid, raw in raw_items:
            parsed = parse_raw_mail(raw)
            mid = parsed.get("message_id") or f"uid:{uid}"
            out.append((str(mid), json.dumps(parsed)))
        return out


def fetch_entry_mail(entry: dict[str, Any], providers: Optional[list[Any]] = None) -> list[tuple[str, str]]:
    """Fetch mail for a registry entry: IMAP for custom mailboxes, provider API otherwise."""
    pname = str(entry.get("provider") or "auto").lower()
    if pname in ("", "auto"):
        pname = "imap" if entry.get("host") else str(CFG.get("MAIL_PROVIDER") or "tempmail")
    box = Mailbox(email=str(entry.get("email") or ""), password=str(entry.get("password") or ""),
                  provider=pname, meta=mailbox_meta(entry))
    if pname == "imap":
        return ImapProvider(CFG).fetch(box)
    for prov in providers or []:
        if getattr(prov, "name", "") == pname and pname in PROVIDER_CLASSES and pname != "custom":
            try:
                return prov.fetch(box)
            except Exception as exc:
                dbg(f"mailbox fetch {pname}: {exc}")
                return []
    cls = PROVIDER_CLASSES.get(pname) if pname != "custom" else None
    if cls is not None:
        try:
            inst = cls(CFG)
            if inst.available():
                return inst.fetch(box)
        except Exception as exc:
            dbg(f"mailbox fetch {pname}: {exc}")
    return []


class CustomMailboxProvider(BaseProvider):
    """Emails registered in input/mailboxes.json with use_for_forge=true, claimed before generated inboxes."""
    name = "custom"

    def __init__(self, cfg: Optional[dict[str, Any]] = None) -> None:
        self.cfg = cfg or CFG

    def pool_available(self) -> int:
        try:
            return sum(1 for e in _read_mailbox_entries() if e.get("use_for_forge") and not e.get("used"))
        except Exception:
            return 0

    def available(self) -> bool:
        return self.pool_available() > 0

    def create(self) -> Mailbox:
        entry = claim_custom_mailbox()
        if not entry:
            raise ProviderError("no unused custom emails left in input/mailboxes.json")
        return mailbox_from_entry(entry)

    def fetch(self, box: Mailbox) -> list[tuple[str, str]]:
        entry = custom_mailbox_for(box.email)
        if entry is None:
            return []
        return fetch_entry_mail(entry, self.cfg)


def mailbox_messages(email: str, limit: int = 10) -> dict[str, Any]:
    """Read recent mail for a registered mailbox (used by dashboard preview, --mail, tool)."""
    key = str(email or "").strip().lower()
    entry = custom_mailbox_for(key)
    if entry is None:
        return {"ok": False,
                "error": f"{key or 'email'} is not registered - add it in the Emails tab (input/mailboxes.json) first"}
    try:
        limit = max(1, min(50, int(limit or 10)))
    except (TypeError, ValueError):
        limit = 10
    pname = str(entry.get("provider") or "auto")
    if pname in ("", "auto"):
        pname = "imap" if entry.get("host") else str(CFG.get("MAIL_PROVIDER") or "tempmail")
    pairs: list[tuple[str, str]] = []
    error = ""
    host_txt = ""
    if pname == "imap":
        host = str(entry.get("host") or "").strip()
        if not host:
            return {"ok": False, "error": f"imap host missing for {key}", "email": key, "provider": pname}
        host_txt = f"{host}:{int(entry.get('port') or 993)}"
        raw_items, error = _imap_pull(host, int(entry.get("port") or 993),
                                      str(entry.get("user") or key), str(entry.get("password") or ""),
                                      str(entry.get("folder") or "INBOX"), limit)
        for uid, raw in raw_items:
            parsed = parse_raw_mail(raw)
            mid = parsed.get("message_id") or f"uid:{uid}"
            pairs.append((str(mid), json.dumps(parsed)))
    else:
        pairs = fetch_entry_mail(entry)
    messages: list[dict[str, Any]] = []
    for mid, blob in pairs[:limit]:
        item = _mail_item_from_blob(blob)
        item["id"] = mid
        item["location"] = mail_is_location(item)
        messages.append(item)
    if error and not messages:
        return {"ok": False, "error": error, "email": key, "provider": pname}
    return {"ok": True, "email": key, "provider": pname, "host": host_txt, "count": len(messages),
            "messages": messages, "error": error}


def show_mailbox(email: str) -> int:
    """--mail EMAIL / dashboard 'mail' tool: print recent mail + any Discord login link."""
    res = mailbox_messages(email, 10)
    if not res.get("ok"):
        sys.stdout.write(f"  {RED}✕ {res.get('error')}{RESET}\n")
        sys.stdout.flush()
        return 1
    via = str(res.get("provider") or "") + (f" · {res['host']}" if res.get("host") else "")
    sys.stdout.write(f"  {BOLD}{DOOM}mailbox{RESET}  {res['email']}  {GREY}via {via}{RESET}\n")
    if not res.get("messages"):
        sys.stdout.write(f"  {DOOM_SOFT}no messages in the mailbox{RESET}\n\n")
        sys.stdout.flush()
        return 0
    for item in res["messages"]:
        kind = str(item.get("kind") or ("location" if item.get("location") else "other"))
        if item.get("location") or kind == "location":
            flag = f"{CYAN}[login link]{RESET} "
        elif kind == "suspend":
            flag = f"{RED}[suspended]{RESET} "
        elif kind == "verify":
            flag = f"{GREY}[verify]{RESET} "
        else:
            flag = ""
        sys.stdout.write(f"  {flag}{BOLD}{item.get('subject') or '(no subject)'}{RESET}\n")
        sys.stdout.write(f"    {GREY}from {item.get('from') or '-'} · {item.get('date') or '-'}{RESET}\n")
        if item.get("snippet"):
            sys.stdout.write(f"    {str(item['snippet'])[:160]}\n")
        for url in (item.get("links") or [])[:4]:
            sys.stdout.write(f"    {CYAN}{url}{RESET}\n")
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 0


def suspension_mail_seen(email: str, limit: int = 6) -> bool:
    """True when the registered mailbox for email holds a Discord suspension notice."""
    key = str(email or "").strip().lower()
    if not key or custom_mailbox_for(key) is None:
        return False
    try:
        res = mailbox_messages(key, limit)
    except Exception:
        return False
    if not isinstance(res, dict) or not res.get("ok"):
        return False
    for item in res.get("messages") or []:
        if isinstance(item, dict) and str(item.get("kind") or "") == "suspend":
            return True
    return False


PROVIDER_CLASSES = {"tempmail": TempMailProvider, "tempmailio": TempMailIOProvider,
                    "mailcow": MailcowProvider, "hotmail007": Hotmail007Provider,
                    "custom": CustomMailboxProvider}


def build_providers(cfg: dict[str, Any]) -> list[BaseProvider]:
    # registered emails flagged "use for forge" are claimed before generated inboxes;
    # once the pool is empty create_mailbox falls through to the configured providers
    chain: list[BaseProvider] = []
    pool = CustomMailboxProvider(cfg)
    if pool.available():
        chain.append(pool)
    order = [cfg["MAIL_PROVIDER"]] + [p for p in VALID_PROVIDERS if p != cfg["MAIL_PROVIDER"]]
    for name in order:
        candidate = PROVIDER_CLASSES[name](cfg)
        if candidate.available():
            chain.append(candidate)
    if not chain:
        raise ProviderError("no usable provider")
    return chain


# --------------------------------------------------------------------------- #
# phone number providers (free SMS panels -> number for the 40002 phone gate)
# --------------------------------------------------------------------------- #


@dataclass
class PhoneLease:
    provider: str
    phone: str
    country: str = ""
    url: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class BasePhoneProvider:
    name = "base"

    def __init__(self, cfg: Optional[dict[str, Any]] = None) -> None:
        conf = cfg if cfg is not None else CFG
        try:
            self.cooldown = float(conf.get("PHONE_NUMBER_COOLDOWN", 86400) or 0)
        except (TypeError, ValueError):
            self.cooldown = 86400.0
        self.state_path = os.path.join(OUTPUT_DIR, "phone_state.json")
        self._lock = threading.RLock()
        self._used: set[str] = set()
        self._state: dict[str, dict[str, Any]] = self._load_state()

    def _load_state(self) -> dict[str, dict[str, Any]]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self) -> None:
        try:
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            atomic_write_text(self.state_path, json.dumps(self._state, indent=1, sort_keys=True))
        except Exception:
            pass

    def _blocked(self, phone: str) -> bool:
        """A verified number stays blocked forever; a failed one until its cooldown ends."""
        entry = self._state.get(phone)
        if not entry:
            return False
        if entry.get("ok"):
            return True
        age = time.time() - float(entry.get("ts") or 0)
        return age < self.cooldown

    def _mark(self, phone: str, ok: bool, reason: str, country: str = "") -> None:
        with self._lock:
            self._state[phone] = {"ok": bool(ok), "reason": str(reason)[:60],
                                  "ts": time.time(), "country": country}
            self._save_state()
            self._used.add(phone)

    def available(self) -> bool:
        return True

    def list_numbers(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def rent(self, prefer_countries: Optional[list[str]] = None,
             exclude: Optional[set[str]] = None) -> Optional[PhoneLease]:
        raise NotImplementedError

    def fetch(self, lease: PhoneLease) -> list[dict[str, Any]]:
        raise NotImplementedError

    def snapshot(self, lease: PhoneLease) -> set[str]:
        """Message keys already in the (public, shared) inbox before we ask for an SMS."""
        keys: set[str] = set()
        for msg in self.fetch(lease) or []:
            key = phone_message_key(msg)
            if key:
                keys.add(key)
        return keys

    def release(self, lease: PhoneLease, ok: bool = True, reason: str = "") -> None:
        return None


class ReceiveSmsCoProvider(BasePhoneProvider):
    """receivesms.co: server-rendered active number list + per-number message pages.

    Page 1 of /active-numbers lists numbers as
      <a class="card card-link" href="/xx-phone-number/<id>/">...<strong>+48 ...</strong>...</a>
    and each number page renders <article class="entry-card"> blocks with the sender
    (class="from-link"), optional data-code, relative age and the SMS body (class="sms").
    """

    name = "receivesms"

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__(cfg)
        self.base = str(cfg.get("PHONE_RECEIVESMS_BASE") or RECEIVESMSCO_BASE).rstrip("/")
        self._numbers: list[dict[str, Any]] = []
        self._numbers_at = 0.0

    @staticmethod
    def _headers() -> dict[str, str]:
        return {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/144.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _get(self, path: str):
        url = path if path.startswith("http") else f"{self.base}{path}"
        return outbound_request("GET", url, headers=self._headers(), timeout=25, verify=False)

    @staticmethod
    def _strip_tags(fragment: str) -> str:
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()

    @classmethod
    def parse_numbers(cls, page: str) -> list[dict[str, Any]]:
        numbers: list[dict[str, Any]] = []
        seen: set[str] = set()
        for m in re.finditer(r"<a([^>]*)>(.*?)</a>", page, re.S | re.I):
            attrs, card = m.group(1), m.group(2)
            hm = re.search(r'href="(/[a-z]{2}-phone-number/\d+/?)[^"]*"', attrs)
            if not hm:
                continue
            strong = re.search(r"<strong>\s*(\+[0-9][0-9\s\-()]{6,22})\s*</strong>", card)
            if not strong:
                continue
            phone = "+" + re.sub(r"\D", "", strong.group(1))
            if len(phone) < 8 or phone in seen:
                continue
            fm = re.search(r'(?:alt|title)="([A-Z]{2})"', card)
            country = fm.group(1) if fm else hm.group(1)[1:3].upper()
            seen.add(phone)
            numbers.append({"phone": phone, "country": country, "url": hm.group(1),
                            "number_id": hm.group(1).rstrip("/").rsplit("/", 1)[-1]})
        return numbers

    @classmethod
    def parse_messages(cls, page: str) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        for m in re.finditer(r'<article[^>]*class="[^"]*entry-card[^"]*"[^>]*>(.*?)</article>',
                             page, re.S | re.I):
            block = m.group(1)
            sm = re.search(r'class="from-link"[^>]*>(.*?)</a>', block, re.S | re.I)
            tm = re.search(r'class="sms"[^>]*>(.*?)</div>', block, re.S | re.I)
            cm = re.search(r'data-code="(\d+)"', block)
            am = re.search(r'<span class="muted">([^<]+)</span>', block)
            messages.append({
                "sender": cls._strip_tags(sm.group(1)) if sm else "",
                "text": cls._strip_tags(tm.group(1)) if tm else "",
                "code": cm.group(1) if cm else "",
                "age": am.group(1).strip() if am else "",
            })
        return messages

    def list_numbers(self) -> list[dict[str, Any]]:
        try:
            res = self._get("/active-numbers")
        except Exception:
            return []
        if getattr(res, "status_code", 0) != 200:
            return []
        return self.parse_numbers(res.text)

    def rent(self, prefer_countries: Optional[list[str]] = None,
             exclude: Optional[set[str]] = None) -> Optional[PhoneLease]:
        skip = {str(p) for p in (exclude or ())}
        prefs = [str(c).strip().upper() for c in (prefer_countries or []) if str(c).strip()]
        with self._lock:
            if not self._numbers or time.time() - self._numbers_at > 30:
                self._numbers = self.list_numbers()
                self._numbers_at = time.time()

            def candidates() -> list[dict[str, Any]]:
                pool = [n for n in self._numbers
                        if n["phone"] not in skip and n["phone"] not in self._used
                        and not self._blocked(n["phone"])]
                if prefs:
                    pool.sort(key=lambda n: prefs.index(n["country"])
                              if n["country"] in prefs else len(prefs))
                return pool

            pool = candidates()
            if not pool:
                self._numbers = self.list_numbers()
                self._numbers_at = time.time()
                pool = candidates()
            if not pool:
                return None
            chosen = pool[0] if prefs else random.choice(pool)
            self._used.add(chosen["phone"])
        return PhoneLease(provider=self.name, phone=chosen["phone"], country=chosen["country"],
                          url=chosen["url"], meta={"number_id": chosen.get("number_id", "")})

    def fetch(self, lease: PhoneLease) -> list[dict[str, Any]]:
        if not lease or not lease.phone:
            return []
        path = lease.url
        if not path:
            with self._lock:
                found = next((n for n in self._numbers if n["phone"] == lease.phone), None)
                if found is None:
                    self._numbers = self.list_numbers()
                    self._numbers_at = time.time()
                    found = next((n for n in self._numbers if n["phone"] == lease.phone), None)
            path = found["url"] if found else ""
        if not path:
            return []
        try:
            res = self._get(path)
        except Exception:
            return []
        if getattr(res, "status_code", 0) != 200:
            return []
        return self.parse_messages(res.text)

    def release(self, lease: PhoneLease, ok: bool = True, reason: str = "") -> None:
        if not lease or not lease.phone:
            return
        self._mark(lease.phone, ok, reason, lease.country)


class NumberPanelProvider(BasePhoneProvider):
    """numberpanel.tech: API-key rental panel (20-minute numbers, OTP polling).

    Endpoints (Authorization: Bearer <api key>, JSON):
      GET  /api/services                           -> inventory by service
      POST /api/request_number {service, country}  -> {success, rental_id, number}
      GET  /api/latest_otp?number=<e164>           -> {success, has_otp, data:{number, otp, service, timestamp}}
      POST /api/release_number {number}            -> early release / refund
    """

    name = "numberpanel"

    def __init__(self, cfg: dict[str, Any]) -> None:
        super().__init__(cfg)
        self.base = str(cfg.get("NUMBERPANEL_BASE") or NUMBERPANEL_BASE).rstrip("/")
        self.key = str(cfg.get("NUMBERPANEL_API_KEY") or "").strip()
        raw_services = str(cfg.get("NUMBERPANEL_SERVICE") or "discord")
        self.services: list[str] = []
        for part in raw_services.split(","):
            part = part.strip().lower()
            if part and part not in self.services:
                self.services.append(part)
        if not self.services:
            self.services = ["discord"]
        self.service = self.services[0]
        self.country = str(cfg.get("NUMBERPANEL_COUNTRY") or "random").strip().lower() or "random"
        self.last_error = ""

    def available(self) -> bool:
        return bool(self.key)

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/144.0 Safari/537.36"),
            "Accept": "application/json",
            "Authorization": f"Bearer {self.key}",
            "Origin": "https://numberpanel.tech",
            "Referer": "https://numberpanel.tech/dashboard",
        }

    def _api(self, method: str, path: str, *, params=None, json_body=None):
        url = path if path.startswith("http") else f"{self.base}{path}"
        return outbound_request(method, url, params=params, json_body=json_body,
                                headers=self._headers(), timeout=25, attempts=2, verify=False)

    @staticmethod
    def _json(res) -> dict:
        try:
            data = res.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def list_numbers(self) -> list[dict[str, Any]]:
        """Panel inventory by service (empty list while the panel has no stock)."""
        try:
            res = self._api("GET", "/api/services")
        except Exception:
            return []
        if getattr(res, "status_code", 0) != 200:
            return []
        out: list[dict[str, Any]] = []
        for item in self._json(res).get("services") or []:
            if isinstance(item, str):
                out.append({"service": item, "count": 0})
            elif isinstance(item, dict):
                name = item.get("service") or item.get("name") or item.get("id") or ""
                count = item.get("count", item.get("available", item.get("numbers", 0)))
                if isinstance(name, str) and name:
                    out.append({"service": name, "count": count if isinstance(count, int) else 0})
        return out

    def _request_number(self, country: str, service: str = "") -> Optional[PhoneLease]:
        svc = str(service or self.service).strip().lower() or self.service
        try:
            res = self._api("POST", "/api/request_number",
                            json_body={"service": svc, "country": country})
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            return None
        data = self._json(res)
        raw = str(data.get("number") or data.get("phone") or "").strip()
        digits = re.sub(r"\D", "", raw)
        if getattr(res, "status_code", 0) != 200 or not data.get("success") or not digits:
            self.last_error = str(data.get("error") or data.get("message")
                                  or f"http {getattr(res, 'status_code', 0)}")[:160]
            return None
        country_out = str(data.get("country") or (country if country != "random" else "")).strip().upper()[:24]
        return PhoneLease(provider=self.name, phone="+" + digits, country=country_out, url="",
                          meta={"rental_id": str(data.get("rental_id") or data.get("id") or ""),
                                "service": svc, "requested_country": country})

    def rent(self, prefer_countries: Optional[list[str]] = None,
             exclude: Optional[set[str]] = None) -> Optional[PhoneLease]:
        if not self.key:
            return None
        skip = {str(p) for p in (exclude or ())}
        countries: list[str] = []
        candidates = ([self.country if self.country != "random" else ""]
                      + [str(c).strip().lower() for c in (prefer_countries or [])] + ["random"])
        for c in candidates:
            c = str(c or "").strip().lower()
            if c and c not in countries:
                countries.append(c)
        countries = countries[:4]
        # the service is only the panel's rental bucket: any service's number works for Discord,
        # so NUMBERPANEL_SERVICE may list several buckets ("discord,whatsapp,tiktok") as fallbacks
        combos = [(country, svc) for country in countries for svc in self.services][:8]
        with self._lock:
            attempts = 0
            idx = 0
            while idx < len(combos) and attempts < 8:
                country, svc = combos[idx]
                idx += 1
                attempts += 1
                lease = self._request_number(country, svc)
                if lease is None:
                    continue
                if lease.phone in skip or lease.phone in self._used or self._blocked(lease.phone):
                    # already burned / verified: hand the number back and ask for another
                    self._release_remote(lease.phone)
                    self._used.add(lease.phone)
                    if idx >= len(combos) and attempts < 4:
                        idx = len(combos) - 1  # ask the last bucket again for a different number
                    continue
                self._used.add(lease.phone)
                return lease
        return None

    def _release_remote(self, phone: str) -> None:
        try:
            self._api("POST", "/api/release_number", json_body={"number": phone})
        except Exception:
            pass

    @staticmethod
    def parse_otp(data: Any, lease: Optional[PhoneLease] = None) -> list[dict[str, Any]]:
        """Normalise a /api/latest_otp answer into the inbox message shape."""
        if not isinstance(data, dict) or data.get("has_otp") is False:
            return []
        payload = data.get("data")
        if isinstance(payload, str):
            payload = {"otp": payload}
        if not isinstance(payload, dict):
            payload = data if (data.get("otp") or data.get("code")) else {}
        code = str(payload.get("otp") or payload.get("code") or "").strip()
        sender = str(payload.get("service") or payload.get("sender") or "").strip()
        text = str(payload.get("message") or payload.get("text") or payload.get("sms") or "").strip()
        if not sender and not text and not code:
            return []
        service = str((lease.meta.get("service") if lease else "") or "").lower()
        if not sender:
            sender = service or "numberpanel"
        if not text:
            text = f"Code: {code}" if code else ""
        if "discord" not in f"{sender} {text}".lower():
            # the engine only hands this number to Discord, whatever bucket the panel rented
            # it from (discord / whatsapp / tiktok / ...): the SMS that arrives is Discord's
            text = f"Discord verification code: {code}" if code else f"Discord {text}".strip()
        return [{"sender": sender, "text": text, "code": code, "age": "",
                 "ts": str(payload.get("timestamp") or payload.get("created_at") or "")}]

    def fetch(self, lease: PhoneLease) -> list[dict[str, Any]]:
        if not lease or not lease.phone or not self.key:
            return []
        try:
            res = self._api("GET", "/api/latest_otp", params={"number": lease.phone})
        except Exception:
            return []
        if getattr(res, "status_code", 0) != 200:
            return []
        return self.parse_otp(self._json(res), lease)

    def release(self, lease: PhoneLease, ok: bool = True, reason: str = "") -> None:
        if not lease or not lease.phone:
            return
        self._release_remote(lease.phone)
        self._mark(lease.phone, ok, reason, lease.country)


PHONE_PROVIDER_CLASSES = {"receivesms": ReceiveSmsCoProvider, "numberpanel": NumberPanelProvider}


def build_phone_provider(cfg: Optional[dict[str, Any]] = None):
    """Return the configured phone-number provider, or None when disabled/unavailable."""
    conf = cfg if cfg is not None else CFG
    choice = str(conf.get("PHONE_PROVIDER") or "receivesms").strip().lower()
    if choice in ("", "none", "off", "false"):
        return None
    cls = PHONE_PROVIDER_CLASSES.get(choice, ReceiveSmsCoProvider)
    try:
        prov = cls(conf)
    except Exception:
        return None
    return prov if prov.available() else None


# --------------------------------------------------------------------------- #
# captcha
# --------------------------------------------------------------------------- #


@dataclass
class Solve:
    token: str
    user_agent: str
    solve_id: str = ""
    resp_key: str = ""


class SolverError(RuntimeError):
    pass


class BaseSolver:
    name = "none"

    def solve(self, sitekey, url, rqdata="", proxy=None, user_agent="") -> Solve:
        raise NotImplementedError


class NoneCapSolver(BaseSolver):
    name = "nonecap"

    def __init__(self, key: str, attempts: int) -> None:
        self.key = key
        self.attempts = attempts
        self.headers = {"Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json"}

    def _body(self, sitekey, url, rqdata, proxy, user_agent) -> dict[str, Any]:
        body = {"type": "hcaptcha_enterprise" if rqdata else "hcaptcha",
                "sitekey": sitekey, "url": url}
        if rqdata:
            body["rqdata"] = rqdata
        if proxy:
            body["proxy"] = proxy
        if user_agent:
            body["user_agent"] = user_agent
        return body

    def _cancel(self, solve_id: str) -> None:
        """Best-effort cancel of an in-flight solve (unstarted solves aren't charged)."""
        try:
            outbound_request("DELETE", f"{NONECAP_BASE}/v1/solves/{solve_id}",
                             headers=self.headers, timeout=10, attempts=1)
        except Exception:
            pass

    def _wait(self, solve_id: str, cancelled=None) -> dict[str, Any]:
        deadline = time.time() + max(60, CFG.get("VERIFY_SOLVE_DEADLINE", 150))
        while time.time() < deadline:
            if cancelled is not None and cancelled.is_set():
                self._cancel(solve_id)
                raise SolverError("nonecap cancelled")
            res = outbound_request("GET", f"{NONECAP_BASE}/v1/solves/{solve_id}",
                                   params={"wait": 30}, headers=self.headers,
                                   timeout=60, attempts=2)
            if res.status_code == 429:
                time.sleep(int(res.headers.get("Retry-After", 3)) + 1)
                continue
            data = body_json(res)
            if not data:
                time.sleep(1.5)
                continue
            if data.get("status") in ("solved", "failed", "cancelled", "expired"):
                return data
            time.sleep(1.5)
        raise SolverError("solve deadline hit")

    @staticmethod
    def _error_text(data: Any, status: str = "") -> str:
        if not isinstance(data, dict):
            return status or "unknown"
        err = data.get("error")
        if isinstance(err, dict):
            code = err.get("code") or ""
            msg = err.get("message") or ""
            return ": ".join(x for x in (str(code), str(msg)[:150]) if x) or status
        return str(data.get("status") or status or "unknown")

    def feedback(self, solve_id: str, outcome: str, reason: str = "", context: str = "") -> None:
        """Tell NoneCap whether a solved token was accepted downstream (free, best effort)."""
        if not solve_id:
            return
        item: dict[str, Any] = {"solve_id": solve_id, "outcome": outcome}
        if reason:
            item["reason"] = str(reason)[:512]
        if context:
            item["context"] = str(context)[:2000]
        try:
            outbound_request("POST", f"{NONECAP_BASE}/v1/feedback", headers=self.headers,
                             json_body={"feedback": [item]}, timeout=15, attempts=1)
        except Exception:
            pass

    def solve(self, sitekey, url, rqdata="", proxy=None, user_agent="",
              cancelled=None) -> Solve:
        last = "unknown"
        fast = bool(CFG.get("FAST_MODE"))
        pause = 0.1 if fast else 1.5
        attempt = 0
        shed = 0
        stopped = lambda: cancelled is not None and cancelled.is_set()
        while attempt < self.attempts:
            if stopped():
                raise SolverError("nonecap cancelled")
            attempt += 1
            if not SOLVER_GATE.acquire(cancelled=cancelled):
                raise SolverError("nonecap cancelled")
            solved_ok = False
            try:
                try:
                    res = outbound_request("POST", f"{NONECAP_BASE}/v1/solves",
                                           params={"wait": 45}, headers=self.headers,
                                           json_body=self._body(sitekey, url, rqdata, proxy, user_agent),
                                           timeout=90, attempts=1)
                except Exception as exc:
                    last = str(exc)
                    time.sleep(pause)
                    continue
                if res.status_code in (401, 402, 403):
                    raise SolverError(f"billing/auth: {res.text[:140]}")
                if res.status_code == 429:
                    data = body_json(res)
                    err = data.get("error") if isinstance(data, dict) else None
                    code = str(err.get("code") or "") if isinstance(err, dict) else ""
                    try:
                        retry = float(res.headers.get("Retry-After") or 1)
                    except (TypeError, ValueError):
                        retry = 1.0
                    if code == "concurrency_limit_exceeded" and shed < 30:
                        # the account's real cap is lower than the gate thought:
                        # tighten (not a solver failure, no attempt burned)
                        shed += 1
                        attempt -= 1
                        limit = SOLVER_GATE.on_concurrency_429(retry)
                        last = "concurrency limit"
                        dbg(f"nonecap concurrency cap -> {limit} (retry in {retry:.1f}s)", "-")
                    else:
                        last = f"HTTP 429 {code}".strip()
                        if fast:
                            time.sleep(min(max(retry, 0.1), 10.0))
                        else:
                            time.sleep(int(retry) + 2)
                    continue
                if res.status_code not in (200, 202):
                    body = body_json(res)
                    last = f"HTTP {res.status_code}"
                    if body:
                        last += f" {self._error_text(body)}"
                    else:
                        last += f" {res.text[:120]}"
                    warn(f"nonecap HTTP {res.status_code}: {last[7:200]}")
                    time.sleep(pause)
                    continue
                data = body_json(res)
                if not data:
                    last = f"HTTP {res.status_code} empty/unparseable body"
                    time.sleep(pause)
                    continue
                if data.get("status") != "solved":
                    if not data.get("id"):
                        last = self._error_text(data, str(data.get("status") or ""))
                        warn(f"nonecap attempt {attempt}: {last}")
                        time.sleep(pause)
                        continue
                    if stopped():
                        self._cancel(data["id"])
                        raise SolverError("nonecap cancelled")
                    data = self._wait(data["id"], cancelled)
                if data.get("status") == "solved" and data.get("token"):
                    solved_ok = True
                    return Solve(data["token"], data.get("user_agent") or user_agent,
                                 data.get("id", ""), data.get("resp_key") or "")
                last = self._error_text(data, str(data.get("status") or ""))
                warn(f"nonecap attempt {attempt}: {last}")
            finally:
                SOLVER_GATE.release(solved_ok)
            time.sleep(pause)
        raise SolverError(f"nonecap gave up: {last}")


class TwoCaptchaSolver(BaseSolver):
    def __init__(self, base: str, key: str, attempts: int, name: str) -> None:
        self.base, self.key, self.attempts, self.name = base, key, attempts, name

    def solve(self, sitekey, url, rqdata="", proxy=None, user_agent="") -> Solve:
        last = "unknown"
        for attempt in range(1, self.attempts + 1):
            try:
                params = {"key": self.key, "method": "hcaptcha", "sitekey": sitekey,
                          "pageurl": url, "json": 1, "userAgent": user_agent}
                if rqdata:
                    params["data"] = rqdata
                if proxy:
                    proxy_clean = proxy
                    proxy_type = "HTTP"
                    for scheme, kind in (("http://", "HTTP"), ("https://", "HTTP"),
                                         ("socks5://", "SOCKS5"), ("socks4://", "SOCKS4")):
                        if proxy_clean.startswith(scheme):
                            proxy_clean = proxy_clean[len(scheme):]
                            proxy_type = kind
                            break
                    params["proxy"] = proxy_clean
                    params["proxytype"] = proxy_type
                res = outbound_request("GET", f"{self.base}/in.php", params=params,
                                       timeout=40, attempts=2).json()
                if res.get("status") != 1:
                    last = str(res.get("request"))
                    time.sleep(2)
                    continue
                task_id = res["request"]
                deadline = time.time() + max(60, CFG.get("VERIFY_SOLVE_DEADLINE", 150))
                while time.time() < deadline:
                    time.sleep(4)
                    poll = outbound_request("GET", f"{self.base}/res.php",
                                            params={"key": self.key, "action": "get",
                                                    "id": task_id, "json": 1},
                                            timeout=40, attempts=2).json()
                    if poll.get("status") == 1:
                        return Solve(poll["request"], poll.get("useragent") or user_agent, task_id)
                    if poll.get("request") not in ("CAPCHA_NOT_READY", "CAPTCHA_NOT_READY"):
                        last = str(poll.get("request"))
                        break
            except Exception as exc:
                last = str(exc)
            time.sleep(2)
        raise SolverError(f"{self.name} gave up: {last}")


def build_solver(cfg: dict[str, Any]) -> BaseSolver:
    solver, attempts = cfg["CAPTCHA_SOLVER"], cfg["CAPTCHA_SOLVE_ATTEMPTS"]
    if solver == "nonecap":
        return NoneCapSolver(cfg["NONECAP_KEY"], attempts)
    if solver == "anysolver":
        return TwoCaptchaSolver(ANYSOLVER_BASE, cfg["ANYSOLVER_KEY"], attempts, "anysolver")
    if solver == "artix":
        return TwoCaptchaSolver(ARTIX_BASE, cfg["ARTIX_KEY"], attempts, "artix")
    return BaseSolver()


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #


CHROME_HEADER_ORDER = [
    ":method", ":authority", ":scheme", ":path",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "upgrade-insecure-requests",
    "user-agent", "accept", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user",
    "sec-fetch-dest", "accept-encoding", "accept-language", "priority",
    "referer", "origin", "content-type", "x-debug-options", "x-discord-locale",
    "x-discord-timezone", "x-super-properties", "x-fingerprint", "x-installation-id",
    "authorization",
]
CHROME_HEADER_PRIORITY = {
    "u=0": ["sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "upgrade-insecure-requests",
            "user-agent", "accept", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user",
            "sec-fetch-dest", "accept-encoding", "accept-language", "priority"],
    "u=1": ["x-super-properties", "x-fingerprint", "x-installation-id", "referer",
            "origin", "content-type", "authorization"],
}
SAFARI_HEADER_ORDER = [
    ":method", ":authority", ":scheme", ":path",
    "user-agent", "accept", "accept-language", "accept-encoding", "priority",
    "upgrade-insecure-requests", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user",
    "sec-fetch-dest", "referer", "origin", "content-type", "x-debug-options",
    "x-discord-locale", "x-discord-timezone", "x-super-properties", "x-fingerprint",
    "x-installation-id", "authorization",
]
SAFARI_HEADER_PRIORITY = {
    "u=0": ["user-agent", "accept", "accept-language", "accept-encoding", "priority"],
    "u=1": ["sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "x-super-properties",
            "x-fingerprint", "x-installation-id", "referer", "origin", "content-type",
            "authorization"],
}


def new_session(profile: Footprint, proxy: Optional[str] = None):
    session = None
    hints = profile.uses_client_hints()
    order = CHROME_HEADER_ORDER if hints else SAFARI_HEADER_ORDER
    priority = CHROME_HEADER_PRIORITY if hints else SAFARI_HEADER_PRIORITY
    if tls_client is not None:
        fallbacks = [(profile.tls_identifier, hints)]
        if profile.tls_identifier != "chrome_124":
            fallbacks.append(("chrome_124", True))
        for ident, use_hints in fallbacks:
            ident_order = CHROME_HEADER_ORDER if use_hints else order
            ident_priority = CHROME_HEADER_PRIORITY if use_hints else priority
            try:
                session = tls_client.Session(
                    client_identifier=ident, random_tls_extension_order=True,
                    pseudo_header_order=[":method", ":authority", ":scheme", ":path"],
                    header_order=ident_order, header_priority=ident_priority)
                break
            except Exception:
                try:
                    session = tls_client.Session(client_identifier=ident,
                                                 random_tls_extension_order=True)
                    break
                except Exception:
                    session = None
    if session is None:
        session = requests.Session()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    headers = {"User-Agent": profile.user_agent,
               "Accept-Language": profile.accept_language,
               "Accept-Encoding": "gzip, deflate, br",
               "Accept": "*/*",
               **client_hint_headers(profile),
               "Sec-Fetch-Dest": "empty",
               "Sec-Fetch-Mode": "cors",
               "Sec-Fetch-Site": "same-origin"}
    if isinstance(session, requests.Session):
        session.headers = requests.structures.CaseInsensitiveDict(headers)
    else:
        session.headers = headers
    return session


def request(session, method, url, *, headers=None, json_body=None, data=None,
            params=None, timeout=45, allow_redirects=True):
    GOVERNOR.wait()
    if isinstance(session, requests.Session):
        return session.request(method, url, headers=headers, json=json_body, data=data,
                               params=params, timeout=timeout, allow_redirects=allow_redirects)
    return session.execute_request(url=url, method=method.upper(), headers=headers or {},
                                   json=json_body, data=data, params=params,
                                   timeout_seconds=timeout, allow_redirects=allow_redirects)


def client_hint_headers(profile: Footprint) -> dict[str, str]:
    if not profile.uses_client_hints():
        return {}
    return {"Sec-Ch-Ua": profile.sec_ch_ua(),
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": f'"{profile.platform}"'}


def document_headers(profile: Footprint, referer: str = "") -> dict[str, str]:
    chromium = profile.uses_client_hints()
    headers = {
        "User-Agent": profile.user_agent,
        "Accept": (("text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,image/apng,*/*;q=0.8,"
                    "application/signed-exchange;v=b3;q=0.7") if chromium
                   else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
        "Accept-Language": profile.accept_language,
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        **({"Priority": "u=0, i"} if chromium else {}),
        **client_hint_headers(profile),
    }
    if referer:
        headers["Referer"] = referer
        headers["Sec-Fetch-Site"] = "same-origin"
    return headers


def api_headers(profile: Footprint, fingerprint: str = "", referer: str = REGISTER_URL,
                *, auth: str = "", json_body: bool = True, origin: bool = True,
                installation: str = "") -> dict[str, str]:
    chromium = profile.uses_client_hints()
    headers = {
        "User-Agent": profile.user_agent,
        "Accept": "*/*",
        "Accept-Language": profile.accept_language,
        "Referer": referer,
        "X-Discord-Locale": profile.locale,
        "X-Discord-Timezone": profile.timezone,
        "X-Debug-Options": "bugReporterEnabled",
        "X-Super-Properties": profile.super_properties(),
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        **({"Priority": "u=1, i"} if chromium else {}),
        **client_hint_headers(profile),
    }
    if origin:
        headers["Origin"] = DISCORD
    if json_body:
        headers["Content-Type"] = "application/json"
    if fingerprint:
        headers["X-Fingerprint"] = fingerprint
    if installation:
        headers["X-Installation-ID"] = installation
    if auth:
        headers["Authorization"] = auth
    return headers


def body_json(response) -> dict[str, Any]:
    try:
        parsed = response.json()
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def describe_response(data: Any) -> str:
    """Compact one-liner of a Discord error payload for logs / accounts.jsonl."""
    if not isinstance(data, dict):
        return str(data)[:160]
    bits: list[str] = []
    for key in ("message", "code", "captcha_key", "email", "username", "errors"):
        value = data.get(key)
        if value:
            bits.append(f"{key}={value}")
    return "; ".join(bits)[:200] or str(data)[:160]


# --------------------------------------------------------------------------- #
# token checks (shared by forge + --check / --recover)
# --------------------------------------------------------------------------- #


def probe_action_gate(session, token: str, profile: Footprint,
                      fingerprint: str = "") -> tuple[str, dict]:
    """Ask an authenticated action endpoint whether the 40002 verify/phone gate is active.

    A verified /users/@me only says the token is alive: phone-gated accounts still
    answer 200 there while /users/@me/guilds (and settings, invites, consent...)
    return 403 40002.  Returns 'open' | 'gated' | 'unknown'; only a definite gate
    payload counts as gated, anything else (network/429/5xx/other 4xx) is 'unknown'.
    """
    fp = fingerprint or getattr(profile, "preset_fingerprint", "")
    inst = getattr(profile, "preset_installation", "")
    headers = api_headers(profile, fp, f"{DISCORD}/channels/@me", auth=token,
                          json_body=False, installation=inst)
    try:
        res = request(session, "GET", f"{API}/users/@me/guilds", headers=headers, timeout=30)
    except Exception:
        return "unknown", {"message": "gate probe unreachable"}
    data = body_json(res)
    if res.status_code == 200:
        return "open", {}
    if res.status_code in (401, 403) and is_action_gate(data):
        return "gated", data
    return "unknown", data


def check_token(token: str, session, profile: Footprint, fingerprint: str = "") -> tuple[str, dict]:
    """Classify a token: 'valid' (200 + verified + action endpoints open), 'locked' (403 /
    unverified / locked / 40002 phone-verify action gate), 'invalid' (definitive 401 dead
    token), 'error' (inconclusive: network/429/5xx exhausted).

    'error' is never a token state — callers must not move or drop a token on 'error'.
    """
    if not token:
        return "invalid", {"message": "no token"}
    if session is None:
        return "error", {"message": "no session"}
    fp = fingerprint or getattr(profile, "preset_fingerprint", "")
    inst = getattr(profile, "preset_installation", "")
    headers = api_headers(profile, fp, f"{DISCORD}/channels/@me",
                          auth=token, json_body=False, installation=inst)
    for attempt in range(4):
        try:
            res = request(session, "GET", f"{API}/users/@me", headers=headers, timeout=30)
        except Exception:
            time.sleep(0.8 + attempt * 0.7)
            continue
        data = body_json(res)
        if res.status_code == 200:
            if data.get("verified") is False:
                return "locked", data
            if CFG.get("GATE_ACTION_PROBE", True):
                gate, gate_data = probe_action_gate(session, token, profile, fingerprint)
                if gate == "gated":
                    locked = dict(data)
                    locked["message"] = str(
                        gate_data.get("message")
                        or "You need to verify your account in order to perform this action.")
                    locked["code"] = gate_data.get("code") or 40002
                    locked["action_gate"] = True
                    return "locked", locked
            return "valid", data
        if res.status_code == 403:
            # 40333 "internal network error" is a transient Discord edge failure, not a token state
            if data.get("code") == 40333 or "internal network" in str(data.get("message") or "").lower():
                time.sleep(1.0 + attempt * 0.9)
                continue
            return "locked", data
        if res.status_code == 429:
            try:
                retry = float(data.get("retry_after")
                              or res.headers.get("Retry-After") or 4)
            except (TypeError, ValueError):
                retry = 4.0
            if not CFG.get("FAST_MODE"):
                GOVERNOR.slow(retry)
                time.sleep(min(retry, 20.0) + random.uniform(0.4, 1.4))
            else:
                time.sleep(min(retry, 20.0) + random.uniform(0.0, 0.25))
            continue
        if res.status_code >= 500:
            time.sleep(1.0 + attempt * 0.8)
            continue
        if res.status_code == 401:
            text = str(data.get("message") or "").lower()
            if data.get("code") == 40002 or "verif" in text or "disabled" in text:
                return "locked", data
            return "invalid", data
        # any other 4xx (CDN/edge/proxy weirdness) is not proof the token is dead
        time.sleep(0.6 + attempt * 0.5)
    return "error", {"message": "check unreachable (network/429/5xx after retries)"}


def check_token_confirmed(token: str, session, profile: Footprint, fingerprint: str = "",
                          *, retries: int = 2, direct_fallback: bool = False) -> tuple[str, dict]:
    """check_token with short same-session retries and optional direct-egress fallback.

    A dead proxy/SOCKS gateway must never turn a live token into 'invalid': only an
    explicit Discord answer (200/403/401) classifies the token, otherwise 'error' sticks.
    """
    status, data = check_token(token, session, profile, fingerprint)
    tries = 0
    while status == "error" and tries < retries:
        tries += 1
        time.sleep(1.2 + tries * 1.1)
        status, data = check_token(token, session, profile, fingerprint)
    if status == "error" and direct_fallback:
        try:
            direct = new_session(profile, None)
            status, data = check_token(token, direct, profile, fingerprint)
        except Exception:
            pass
    return status, data


def _is_network_error(exc: BaseException) -> bool:
    if isinstance(exc, (requests.RequestException, TimeoutError, ConnectionError)):
        return True
    return type(exc).__module__.startswith("tls_client")


def _is_proxy_failure(exc: BaseException) -> bool:
    """True when the error came from the proxy layer itself (dead gateway / auth refused)."""
    text = f"{type(exc).__name__}: {exc}".lower()
    needles = ("username/password authentication failed", "proxy authentication",
               "socks connect", "socks5", "proxy rejected", "proxy error",
               "proxy connect", "proxyresolve", "could not resolve proxy")
    if any(n in text for n in needles):
        return True
    return "407" in text and "proxy" in text


def parse_account_line(line: str) -> tuple[str, str, str]:
    line = line.strip()
    if ":" not in line:
        return "", "", line
    parts = line.split(":", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2].strip()
    return parts[0], "", parts[1].strip()


def _accept_for_locale(locale: str) -> str:
    for loc, accept in COUNTRY_LOCALES.values():
        if loc == locale:
            return accept
    if "-" in locale:
        return f"{locale},{locale.split('-')[0]};q=0.9"
    return locale


def _country_for_locale(locale: str) -> str:
    for code, (loc, _accept) in COUNTRY_LOCALES.items():
        if loc == locale:
            return code
    return ""


def load_account_records(log_path: str) -> tuple[dict[str, dict], dict[str, dict]]:
    """Index output/accounts.jsonl by token and by email (latest record wins)."""
    by_token: dict[str, dict] = {}
    by_email: dict[str, dict] = {}
    for line in read_lines(log_path):
        try:
            rec = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        token = str(rec.get("token") or "")
        email = str(rec.get("email") or "").lower()
        if token:
            by_token[token] = rec
        if email:
            by_email[email] = rec
    return by_token, by_email


def record_country(rec: Optional[dict[str, Any]]) -> tuple[str, str]:
    """Original exit country + timezone for an account record."""
    rec = rec or {}
    country = str(rec.get("country") or "").upper()
    if not country:
        country = _country_for_locale(str(rec.get("locale") or ""))
    return country, str(rec.get("timezone") or "")


def footprint_for_record(rec: Optional[dict[str, Any]],
                         geo: Optional[dict[str, Any]] = None) -> Footprint:
    """Rebuild the client identity an account was registered with.

    Discord binds a web session to its client identity (UA + TLS + super-properties
    + experiment fingerprint/installation ids): showing the token up under another
    footprint gets it revoked or trips the action gate.  New records carry the full
    `profile` snapshot plus `fingerprint`/`installation` and replay them exactly;
    older flat records fall back to UA/locale/timezone/tls reconstruction.
    """
    rec = rec or {}
    snap = rec.get("profile") if isinstance(rec.get("profile"), dict) else {}
    preset: dict[str, Any] = {str(k): v for k, v in snap.items() if v is not None}
    if not preset.get("user_agent"):
        ua = str(rec.get("user_agent") or "")
        if ua:
            preset["user_agent"] = ua
    if not preset.get("locale") and rec.get("locale"):
        preset["locale"] = str(rec["locale"])
    if not preset.get("timezone") and rec.get("timezone"):
        preset["timezone"] = str(rec["timezone"])
    if preset.get("locale") and not preset.get("accept_language"):
        preset["accept_language"] = _accept_for_locale(str(preset["locale"]))
    if not preset.get("user_agent") and (
            str(rec.get("os") or "") == "iOS" or "Safari" in str(rec.get("browser") or "")):
        preset["user_agent"] = IPHONE_UA
    fingerprint = str(rec.get("fingerprint") or preset.get("fingerprint") or "")
    if fingerprint:
        preset["fingerprint"] = fingerprint
    installation = str(rec.get("installation") or preset.get("installation") or "")
    if installation:
        preset["installation"] = installation
    if preset.get("user_agent"):
        fp = make_footprint(preset, geo)
    elif rec and str(rec.get("os") or "") != "iOS":
        fp = make_footprint(preset or None, geo)
    else:
        fp = make_account_footprint(preset or None, geo)
    if not preset.get("tls_identifier") and rec.get("tls"):
        fp.tls_identifier = str(rec["tls"])
    return fp


# --------------------------------------------------------------------------- #
# gateway identify (raw websocket over TLS/SOCKS5, stdlib only)
# --------------------------------------------------------------------------- #


def _recv_exact(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("socket closed")
        buf += chunk
    return buf


def _open_proxy_tunnel(proxy: Optional[str], host: str, port: int, timeout: float = 15.0):
    """TCP tunnel to host:port through a socks5:// or http:// proxy (or direct)."""
    if not proxy:
        return socket.create_connection((host, port), timeout=timeout)
    parts = urlsplit(proxy)
    scheme = (parts.scheme or "socks5").lower()
    phost = parts.hostname or ""
    pport = parts.port or (1080 if scheme.startswith("socks") else 8080)
    user = unquote(parts.username or "")
    password = unquote(parts.password or "")
    sock = socket.create_connection((phost, pport), timeout=timeout)
    sock.settimeout(timeout)
    try:
        if scheme.startswith("socks"):
            sock.sendall(b"\x05\x02\x00\x02" if user else b"\x05\x01\x00")
            head = _recv_exact(sock, 2)
            if head[0] != 5:
                raise OSError("socks5 bad greeting")
            if head[1] == 2:
                ub, pb = user.encode(), password.encode()
                sock.sendall(b"\x01" + bytes([len(ub)]) + ub + bytes([len(pb)]) + pb)
                if _recv_exact(sock, 2)[1] != 0:
                    raise OSError("socks5 auth failed")
            elif head[1] != 0:
                raise OSError(f"socks5 method {head[1]} rejected")
            hb = host.encode()
            sock.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack(">H", port))
            head = _recv_exact(sock, 4)
            if head[0] != 5 or head[1] != 0:
                raise OSError(f"socks5 connect failed ({head[1]})")
            if head[3] == 1:
                _recv_exact(sock, 6)
            elif head[3] == 3:
                _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
            elif head[3] == 4:
                _recv_exact(sock, 18)
            return sock
        sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("proxy closed during CONNECT")
            buf += chunk
        if b" 200 " not in buf.split(b"\r\n", 1)[0] + b" ":
            raise OSError("proxy CONNECT refused")
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


class _RawWS:
    def __init__(self, sock, rest: bytes = b"") -> None:
        self.sock, self.buf = sock, rest

    def send_text(self, payload: str, opcode: int = 1) -> None:
        data = payload.encode()
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(head + mask + masked)

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise OSError("ws closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._read(2)
        opcode = b1 & 0x0F
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8))[0]
        mask = self._read(4) if b2 & 0x80 else None
        data = self._read(n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return opcode, data


def gateway_identify(token: str, profile: Footprint, installation: str = "",
                     proxy: Optional[str] = None, online_seconds: float = 8.0,
                     timeout: float = 15.0) -> dict[str, Any]:
    """Open the gateway and IDENTIFY like the web client; READY exposes required_action.

    Returns {opened, ready, required_action, session_id, error}.  A phone-gated
    account still gets READY (token alive) with required_action=REQUIRE_VERIFIED_PHONE.
    """
    info: dict[str, Any] = {"opened": False, "ready": False, "required_action": "",
                            "session_id": "", "guild_ids": [], "error": ""}
    if not token:
        info["error"] = "no token"
        return info
    host = "gateway.discord.gg"
    sock = None
    try:
        raw = _open_proxy_tunnel(proxy, host, 443, timeout=timeout)
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /?v=9&encoding=json HTTP/1.1\r\nHost: {host}\r\nConnection: Upgrade\r\n"
               f"Upgrade: websocket\r\nSec-WebSocket-Key: {key}\r\n"
               f"Sec-WebSocket-Version: 13\r\nUser-Agent: {profile.user_agent}\r\n"
               f"Origin: {DISCORD}\r\nAccept-Language: {profile.accept_language}\r\n"
               f"Cache-Control: no-cache\r\nPragma: no-cache\r\n\r\n")
        sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("closed during ws handshake")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line + b" ":
            raise OSError("ws upgrade failed: " + status_line.decode(errors="replace"))
        ws = _RawWS(sock, rest)
        deadline = time.time() + max(8.0, timeout)
        online_until = 0.0
        heartbeat = 41.25
        last_hb = time.time()
        while time.time() < deadline:
            if info["ready"] and online_until and time.time() >= online_until:
                break
            if info["opened"] and time.time() - last_hb >= heartbeat:
                ws.send_text(json.dumps({"op": 1, "d": None}))
                last_hb = time.time()
            try:
                opcode, data = ws.recv_frame()
            except (socket.timeout, TimeoutError):
                if info["ready"]:
                    continue
                continue
            if opcode == 9:  # ping -> pong
                try:
                    ws.send_text(data.decode(errors="ignore"), opcode=10)
                except Exception:
                    pass
                continue
            if opcode == 8:
                info["error"] = "gateway closed"
                break
            if opcode != 1:
                continue
            try:
                msg = json.loads(data.decode("utf-8", errors="ignore"))
            except ValueError:
                continue
            op = msg.get("op")
            if op == 10:
                hb_ms = (msg.get("d") or {}).get("heartbeat_interval") or 41250
                try:
                    heartbeat = max(5.0, float(hb_ms) / 1000.0)
                except (TypeError, ValueError):
                    heartbeat = 41.25
                props = json.loads(base64.b64decode(profile.super_properties()))
                props.update({"client_app_state": "focused", "is_fast_connect": False})
                if installation:
                    props["installation_id"] = installation
                identify = {"op": 2, "d": {
                    "token": token, "properties": props,
                    "presence": {"activities": [], "afk": False, "since": 0, "status": "online"},
                }}
                ws.send_text(json.dumps(identify, separators=(",", ":")))
                ws.send_text(json.dumps({"op": 1, "d": None}))
                info["opened"] = True
                last_hb = time.time()
                deadline = time.time() + max(10.0, timeout)
            elif op == 0:
                if msg.get("t") == "READY":
                    d0 = msg.get("d") or {}
                    info["ready"] = True
                    info["required_action"] = str(d0.get("required_action") or "")
                    info["session_id"] = str(d0.get("session_id") or "")
                    for g in d0.get("guilds") or []:
                        gid = g.get("id") if isinstance(g, dict) else g
                        if gid and str(gid) not in info["guild_ids"]:
                            info["guild_ids"].append(str(gid))
                    online_until = time.time() + max(0.0, float(online_seconds))
                    try:
                        sock.settimeout(0.5)
                    except Exception:
                        pass
                elif msg.get("t") == "GUILD_CREATE":
                    gid = str((msg.get("d") or {}).get("id") or "")
                    if gid and gid not in info["guild_ids"]:
                        info["guild_ids"].append(gid)
            elif op == 9:
                info["error"] = "invalid session"
                break
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return info


# --------------------------------------------------------------------------- #
# account
# --------------------------------------------------------------------------- #


class Account:
    def __init__(self, index, providers, solver, proxies, prints, proxy=None,
                 replay: bool = False) -> None:
        self.tag = f"#{index}"
        self.providers, self.solver, self.proxies, self.prints = providers, solver, proxies, prints
        if proxy is None and proxies is not None and not replay:
            pick_fn = getattr(proxies, "pick", None)
            if callable(pick_fn):
                try:
                    proxy = pick_fn(for_register=True)
                except TypeError:
                    proxy = pick_fn()
        self.proxy = proxy
        self.box: Optional[Mailbox] = None
        geo_fn = getattr(proxies, "geo_for", None)
        self.geo = geo_fn(self.proxy) if callable(geo_fn) else None
        if replay:
            # helper commands (relogin/join/phone) replay a recorded identity: never pop a
            # fingerprint preset or claim a new ledger identity for them
            self.profile = make_account_footprint(None, self.geo)
        else:
            self.profile = make_account_footprint(prints.pick(), self.geo)
        self.user_agent = self.profile.user_agent
        self.fingerprint = ""
        self.installation = ""
        self.promo_opt_in = False
        self.min_age = 13
        self.session = None
        self.human = Humanizer()
        self.username = rand_username()
        self.global_name = ""
        if CFG.get("REAL_NAMES", True):
            try:
                self.username, self.global_name = claim_human_identity()
            except Exception:
                pass
        self.password = rand_password()
        self.token = ""
        self.discord_id = ""
        self.joined = ""
        self.required_action = ""
        self.gateway_ready = False
        self.gateway_guilds: list[str] = []
        self.invite_deferred = ""
        self.register_invite = ""
        self.gate_detail = ""
        self.phone_number = ""
        self.phone_provider = ""
        self.phone_verified = False
        self.phone_failures: list[str] = []
        self.pushed = False
        self.cancelled = threading.Event()
        self.proxy_ok: Optional[bool] = None
        self.note = ""
        self.flag_lock = threading.Lock()
        self.stealth_info: dict[str, Any] = {"audit": [], "identity_regen": [],
                                             "exit_reg_age": -1.0}
        if CFG.get("STEALTH", True):
            if not replay:
                try:
                    self.stealth_info["identity_regen"] = _stealth_ledger().claim_device(self.profile)
                except Exception:
                    pass
            try:
                stats = getattr(proxies, "stats", None)
                st = stats.get(self.proxy) if isinstance(stats, dict) and self.proxy else None
                if isinstance(st, dict) and st.get("last_reg"):
                    self.stealth_info["exit_reg_age"] = round(time.time() - float(st["last_reg"]), 1)
            except Exception:
                pass
            self.stealth_info["audit"] = audit_identity(self.profile, self.geo)
            if self.stealth_info["audit"]:
                dbg("stealth audit: " + "; ".join(self.stealth_info["audit"]), self.tag)

    def _headers(self, referer: str = REGISTER_URL) -> dict[str, str]:
        return api_headers(self.profile, self.fingerprint, referer,
                           installation=self.installation)

    def _auth_headers(self, referer: str = f"{DISCORD}/channels/@me") -> dict[str, str]:
        return api_headers(self.profile, self.fingerprint, referer, auth=self.token,
                           json_body=False, installation=self.installation)

    def _set_ua(self, user_agent: str) -> None:
        """Adopt the solver's UA on the profile AND on the live session header bag.

        captcha tokens are bound to the UA that earned them, so the next request
        must carry the exact same User-Agent (and drop Chromium-only hints when the
        solver presented Safari/Firefox).
        """
        if not user_agent or user_agent == self.user_agent:
            return
        self.profile.apply_user_agent(user_agent)
        self.user_agent = self.profile.user_agent
        session = self.session
        if session is None:
            return
        try:
            cur_ident = str(getattr(session, "client_identifier", "") or "")
            want_ident = str(self.profile.tls_identifier or "")
            if (cur_ident and want_ident and cur_ident != want_ident and tls_client is not None):
                # a Chrome UA on a Safari TLS handshake is a blatant tell: rebuild the
                # transport for the new UA family and keep the cookie jar it earned
                fresh = new_session(self.profile, self.proxy)
                if fresh is not None and fresh is not session:
                    copy_cookies(session, fresh)
                    try:
                        session.close()
                    except Exception:
                        pass
                    self.session = fresh
                    session = fresh
                    dbg(f"stealth: transport rebuilt for UA TLS {cur_ident} -> {want_ident}", self.tag)
        except Exception:
            pass
        try:
            session.headers["User-Agent"] = self.user_agent
            hints = client_hint_headers(self.profile)
            for key in list(session.headers.keys()):
                if key.lower().startswith("sec-ch-ua") and key not in hints:
                    del session.headers[key]
            for key, value in hints.items():
                session.headers[key] = value
        except Exception:
            pass

    def _pick_register_proxy(self) -> Optional[str]:
        """Lease an exit for (re)registration, preferring exits not recently used for one."""
        if not self.proxies:
            return None
        pick_fn = getattr(self.proxies, "pick", None)
        if not callable(pick_fn):
            return None
        try:
            return pick_fn(for_register=True)
        except TypeError:
            return pick_fn()

    def _note_registration_exit(self) -> None:
        """Tell the pool this exit just created an account (stealth exit isolation)."""
        if not CFG.get("STEALTH", True) or not self.proxy or not self.proxies:
            return
        mark = getattr(self.proxies, "mark_register", None)
        if callable(mark):
            try:
                mark(self.proxy)
            except Exception:
                pass

    STEALTH_DWELL_KEYS = {"email_open": "STEALTH_EMAIL_DELAY", "boot": "STEALTH_BOOT_DELAY",
                          "join": "STEALTH_JOIN_DELAY"}

    def _stealth_dwell(self, kind: str) -> float:
        """Human-realistic pause Discord can time between visible steps.

        Client-side cadence is part of the risk score: register -> verify click ->
        app boot -> invite join all within seconds is a machine's fingerprint.  Runs
        when STEALTH and HUMANIZE are both on; cancelled via _sleep.
        """
        key = self.STEALTH_DWELL_KEYS.get(kind)
        if not key or not CFG.get("STEALTH", True) or not CFG.get("HUMANIZE", False):
            return 0.0
        try:
            median = float(CFG.get(key) or 0.0)
        except (TypeError, ValueError):
            median = 0.0
        if median <= 0:
            return 0.0
        sigma = 0.55
        value = median * math.exp(random.gauss(0.0, sigma) - 0.5 * sigma * sigma)
        value = min(max(value, median * 0.35), median * 2.6)
        self._sleep(value)
        return value

    def _stealth_presence(self) -> float:
        """Sit online on the gateway with real heartbeats before touching the invite.

        Joining a server straight out of an idle socket is a tell; a client that has
        been connected for a while (like a person who opened the app and is looking
        around the server) is not.  Same gates as the dwell: STEALTH + HUMANIZE.
        """
        if not (CFG.get("STEALTH", True) and CFG.get("HUMANIZE", False)):
            return 0.0
        try:
            seconds = float(CFG.get("STEALTH_PRESENCE_SECONDS", 0) or 0.0)
        except (TypeError, ValueError):
            seconds = 0.0
        if seconds <= 0 or not self.token:
            return 0.0
        online = max(2.0, seconds * random.uniform(0.75, 1.25))
        started = time.time()
        try:
            info = gateway_identify(self.token, self.profile, self.installation,
                                    proxy=self.proxy, online_seconds=online,
                                    timeout=max(12.0, online + 10.0))
            if info.get("ready") or info.get("opened"):
                self.gateway_ready = True
                action = str(info.get("required_action") or "")
                if action:
                    self.required_action = action
                for gid in info.get("guild_ids") or []:
                    if str(gid) not in self.gateway_guilds:
                        self.gateway_guilds.append(str(gid))
        except Exception:
            pass
        elapsed = time.time() - started
        dbg(f"stealth: idle presence {int(online)}s on gateway ({elapsed:.0f}s held)", self.tag)
        return elapsed

    def _stealth_join_age_seconds(self) -> float:
        """Random account-age delay before the invite join (0 = join in this same run)."""
        return stealth_join_age_seconds()

    def _note_exit_dead(self, reason: str = "") -> None:
        """Tell the pool this exit's proxy layer is dead (gateway down / auth refused)."""
        if not self.proxy or not self.proxies:
            return
        fn = getattr(self.proxies, "mark_exit_dead", None)
        if not callable(fn):
            return
        try:
            fn(self.proxy, reason)
        except TypeError:
            try:
                fn(self.proxy)
            except Exception:
                pass
        except Exception:
            pass

    def _note_smite(self, reason: str = "") -> None:
        """Tell the pool this exit produced a 40002 / disabled verdict (smite feedback)."""
        if not CFG.get("STEALTH", True):
            return
        if reason:
            self.stealth_info["smite"] = reason
        if not self.proxy or not self.proxies:
            return
        fn = getattr(self.proxies, "mark_smite", None)
        if not callable(fn):
            return
        try:
            fn(self.proxy, reason)
        except TypeError:
            try:
                fn(self.proxy)
            except Exception:
                pass
        except Exception:
            pass

    def _burn_exit(self, reason: str = "") -> None:
        """Account died right after creation: bench the exit and mark it smited."""
        self.proxy_ok = False
        bench = getattr(self.proxies, "cooldown", None)
        if callable(bench):
            try:
                bench(self.proxy, float(CFG.get("BURNED_PROXY_COOLDOWN", 3600) or 3600))
            except Exception:
                pass
        self._note_smite(reason)

    @staticmethod
    def _clear_captcha(payload: dict[str, Any]) -> None:
        for key in ("captcha_key", "captcha_rqtoken", "captcha_service", "captcha_rqdata"):
            payload.pop(key, None)

    @staticmethod
    def _captcha_headers(token: str, challenge: dict) -> dict[str, str]:
        """Headers the Discord web client adds when retrying a captcha-required request."""
        headers = {"X-Captcha-Key": token}
        if challenge.get("captcha_rqtoken"):
            headers["X-Captcha-Rqtoken"] = str(challenge["captcha_rqtoken"])
        if challenge.get("captcha_session_id"):
            headers["X-Captcha-Session-Id"] = str(challenge["captcha_session_id"])
        return headers

    @staticmethod
    def _username_taken(data: Any) -> bool:
        if not isinstance(data, dict):
            return False
        errors = data.get("errors")
        if isinstance(errors, dict) and errors.get("username"):
            return True
        if data.get("username"):
            return True  # legacy top-level validation shape
        try:
            return "USERNAME_ALREADY_TAKEN" in json.dumps(data)
        except (TypeError, ValueError):
            return False

    def report_solve(self, solve_id: str, outcome: str, reason: str = "", context: str = "") -> None:
        fn = getattr(self.solver, "feedback", None)
        if solve_id and callable(fn):
            try:
                fn(solve_id, outcome, reason, context)
            except Exception:
                pass

    def rotate_transport(self, warm: bool = True, reason: str = "") -> None:
        """Burn the current proxy lease, lease another and rebuild the HTTP session."""
        old = self.proxy
        try:
            if self.session is not None and hasattr(self.session, "close"):
                self.session.close()
        except Exception:
            pass
        if old:
            try:
                self.proxies.release(old, ok=False)
                self.proxies.cooldown(old, float(CFG.get("BAD_PROXY_COOLDOWN", 180) or 180))
            except Exception:
                pass
        self.proxy = self._pick_register_proxy() if self.proxies else None
        geo_fn = getattr(self.proxies, "geo_for", None)
        if not self.token and callable(geo_fn):
            self.geo = geo_fn(self.proxy)
            self.profile.apply_geo(self.geo)
        self.proxy_ok = None
        self.session = None
        if reason:
            dbg(f"rotating proxy ({reason}) -> {_mask_proxy(self.proxy)}", self.tag)
        if warm and CFG.get("WARMUP_REGISTER", True):
            self.warmup()
        else:
            self.session = new_session(self.profile, self.proxy)

    def _retry_after(self, response) -> float:
        try:
            return float(body_json(response).get("retry_after")
                         or response.headers.get("Retry-After") or 3)
        except (TypeError, ValueError):
            return 3.0

    def _sleep(self, seconds: float) -> None:
        """Cancellation-aware sleep used for long waits."""
        end = time.time() + max(0.0, seconds)
        while time.time() < end:
            if self.cancelled.is_set():
                return
            time.sleep(min(0.35, max(0.0, end - time.time())))

    def _backoff(self, response, extra: float = 2.0) -> None:
        if CFG.get("FAST_MODE"):
            # turbo: a 429 on one account must not freeze every other account
            wait = self._retry_after(response) + 0.25 + random.uniform(0.0, 0.5)
            dbg(f"429: backing off {min(wait, 60.0):.1f}s", self.tag)
            self._sleep(min(wait, 60.0))
            return
        wait = self._retry_after(response) + extra + random.uniform(0.4, 1.8)
        dbg(f"429: backing off {min(wait, 90.0):.1f}s", self.tag)
        GOVERNOR.slow(min(wait, 60.0))
        self._sleep(min(wait, 90.0))

    def _settle(self) -> None:
        """Short pause between a solved captcha and submitting it (0 in FAST_MODE)."""
        try:
            wait = max(0.0, float(CFG.get("REQUEST_SETTLE_SECONDS", 3) or 0.0))
        except (TypeError, ValueError):
            wait = 3.0
        if not CFG.get("FAST_MODE") and wait > 0:
            wait += random.uniform(0.8, 2.2)
        self._sleep(wait)

    def _recheck(self, lo: float = 0.5, hi: float = 1.5) -> None:
        """Wait between mailbox / retry polls (no jitter in FAST_MODE)."""
        try:
            wait = max(0.0, float(CFG.get("REQUEST_RECHECK_SECONDS", 5) or 0.0))
        except (TypeError, ValueError):
            wait = 5.0
        if not CFG.get("FAST_MODE") and wait > 0:
            wait += random.uniform(lo, hi)
        self._sleep(wait)

    def _web_stage(self, stage: str, note: str = "") -> None:
        """Live stage update for the web dashboard (only for web-managed forge accounts)."""
        if getattr(self, "web", False):
            emit("account_stage", tag=self.tag, stage=stage,
                 email=(self.box.email if self.box else ""),
                 username=self.username, note=str(note or "")[:160])

    def finish(self, out, bucket: str, token: str = "", stage: str = "flow") -> None:
        with self.flag_lock:
            if self.pushed:
                return
            self.pushed = True
        if bucket == "invalid" and not str(token or "").strip():
            # invalid.txt is for dead real tokens only; a tokenless failure is an error
            bucket = "error"
        email = self.box.email if self.box else ""
        out.push(bucket, email, self.password, token)
        try:
            out.record({
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "account": self.tag, "stage": stage, "bucket": bucket,
                "email": email, "password": self.password if email else "",
                "username": self.username, "global_name": self.global_name,
                "discord_id": self.discord_id,
                "token": token, "provider": (self.box.provider if self.box else ""),
                "proxy": _mask_proxy(self.proxy), "os": self.profile.os,
                "browser": f"{self.profile.browser} {self.profile.browser_major}",
                "locale": self.profile.locale, "timezone": self.profile.timezone,
                "country": str((self.geo or {}).get("country_code") or ""),
                "user_agent": self.profile.user_agent,
                "tls": self.profile.tls_identifier,
                "fingerprint": self.fingerprint,
                "installation": self.installation,
                "profile": self.profile.snapshot(),
                "joined": self.joined,
                "required_action": self.required_action,
                "register_invite": self.register_invite,
                "invite_deferred": self.invite_deferred,
                "gateway_guilds": list(self.gateway_guilds),
                "phone": self.phone_number,
                "phone_provider": self.phone_provider,
                "phone_verified": self.phone_verified,
                "stealth": dict(self.stealth_info),
                "note": self.note[:240],
            })
        except Exception:
            pass
        if getattr(self, "web", False):
            emit("account_done", tag=self.tag, bucket=bucket, stage=stage, email=email,
                 username=self.username, note=self.note[:240], has_token=bool(str(token or "").strip()),
                 joined=self.joined, discord_id=self.discord_id)

    def create_mailbox(self, exclude: Optional[set[str]] = None) -> Mailbox:
        errors = []
        skip = exclude or set()
        for provider in self.providers:
            if provider.name in skip:
                continue
            try:
                box = provider.create()
                METRICS.note_provider(provider.name, True)
                return box
            except ProviderError as exc:
                METRICS.note_provider(provider.name, False)
                errors.append(f"{provider.name}: {exc}")
        raise ProviderError(" | ".join(errors) or "no other provider available")

    def warmup_assets(self, html: str) -> None:
        if not CFG.get("WARMUP_ASSETS", True):
            return
        assets = list(dict.fromkeys(
            re.findall(r'(?:src|href)="(/assets/[^"]+\.(?:js|css))"', html or "")))
        if not assets:
            assets = [p for p in (WEB_ENV.get("assets") or []) if isinstance(p, str)]
        if not assets:
            return
        random.shuffle(assets)
        count = min(len(assets), random.randint(2, 4))
        picks = sorted(assets[:count], key=lambda p: 0 if p.endswith(".css") else 1)
        for path in picks:
            if self.cancelled.is_set():
                return
            is_js = path.endswith(".js")
            headers = {
                "Accept": "*/*",
                "Accept-Language": self.profile.accept_language,
                "Referer": REGISTER_URL,
                "Sec-Fetch-Dest": "script" if is_js else "style",
                "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Site": "same-origin",
                **({"Priority": "u=1, i" if is_js else "u=0, i"}
                   if self.profile.uses_client_hints() else {}),
                **client_hint_headers(self.profile),
            }
            try:
                res = request(self.session, "GET", DISCORD + path, headers=headers, timeout=30)
                dbg(f"asset {res.status_code} {path.rsplit('/', 1)[-1][:20]}", self.tag)
            except Exception:
                break
            self.human.think("micro")

    def warmup(self) -> None:
        fast = bool(CFG.get("FAST_MODE"))
        self.session = new_session(self.profile, self.proxy)
        self.human.think("page", 0.8)
        html = ""
        page_status = 0
        try:
            res = request(self.session, "GET", REGISTER_URL,
                          headers=document_headers(self.profile),
                          timeout=10 if fast else 30)
            page_status = res.status_code
            html = getattr(res, "text", "") or ""
        except Exception as exc:
            page_status = 0
            if _is_proxy_failure(exc):
                self._note_exit_dead(f"warmup: {str(exc)[:90]}")
        if fast and page_status == 0:
            # dead/hung exit: don't burn another 45s on metadata, let register() rotate now
            self.proxy_ok = False
            self.fingerprint = self.profile.preset_fingerprint or rand_fingerprint()
            self.installation = self.profile.preset_installation or rand_installation()
            if CFG.get("STEALTH", True):
                self.stealth_info["audit"] = audit_identity(self.profile, self.geo)
            return
        self.human.think("read")
        self.human.move()
        if page_status == 200:
            self.warmup_assets(html)
        try:
            res = request(self.session, "GET", f"{API}/auth/location-metadata",
                          headers=api_headers(self.profile, "", REGISTER_URL,
                                              json_body=False, origin=False),
                          timeout=8 if fast else 20)
            meta = body_json(res)
            if meta:
                try:
                    self.min_age = max(13, int(meta.get("minimum_age") or 13))
                except (TypeError, ValueError):
                    self.min_age = 13
                opt = meta.get("promotional_email_opt_in")
                if isinstance(opt, dict):
                    self.promo_opt_in = bool(opt.get("pre_checked"))
                elif isinstance(opt, bool):
                    self.promo_opt_in = opt
        except Exception:
            pass
        self.human.think("micro")
        exp_status = 0
        server_fp = ""
        server_inst = ""
        try:
            res = request(self.session, "GET", f"{API}/experiments",
                          params={"with_guild_experiments": "true"},
                          headers=api_headers(self.profile, "", REGISTER_URL,
                                              json_body=False, origin=False),
                          timeout=8 if fast else 25)
            exp_status = res.status_code
            exp = body_json(res)
            server_fp = str(exp.get("fingerprint") or "")
            server_inst = str(exp.get("installation") or "")
        except Exception:
            exp_status = 0
        if page_status == 200 and exp_status == 200:
            self.proxy_ok = True
        elif page_status in (0, 403, 429) or exp_status in (0, 403, 429):
            self.proxy_ok = False
        self.fingerprint = server_fp or self.profile.preset_fingerprint or rand_fingerprint()
        self.installation = server_inst or self.profile.preset_installation or rand_installation()
        self.profile.preset_fingerprint = self.fingerprint
        self.profile.preset_installation = self.installation
        if CFG.get("STEALTH", True):
            self.stealth_info["audit"] = audit_identity(self.profile, self.geo)
        self.human.think("micro")
        self.human.have_break()

    def solve_captcha(self, sitekey: str, rqdata: str, url: str = REGISTER_URL) -> Solve:
        self.human.think("captcha", 0.5)
        name = getattr(self.solver, "name", "solver")
        self._web_stage("solving", f"hCaptcha via {name}")
        started = time.time()
        kwargs: dict[str, Any] = {"rqdata": rqdata, "proxy": self.proxy,
                                  "user_agent": self.user_agent}
        if isinstance(self.solver, NoneCapSolver):
            kwargs["cancelled"] = self.cancelled
        try:
            solved = self.solver.solve(sitekey or HCAPTCHA_FALLBACK_SITEKEY, url, **kwargs)
        except SolverError:
            METRICS.note_solver(name, False)
            raise
        METRICS.note_solver(name, True)
        dbg(f"captcha solved in {time.time() - started:.1f}s id={solved.solve_id} "
            f"ua={solved.user_agent[:48]}", self.tag)
        return solved

    def register(self) -> tuple[str, dict]:
        # mirrors the web client's register action body (same keys/order/nullables).
        # When AUTO_JOIN_INVITE is set the client lands on the invite page first and
        # passes invite=<code>; the server may join the guild at creation time.
        invite_code = parse_invite_code(CFG.get("AUTO_JOIN_INVITE") or "")
        self.register_invite = invite_code
        payload = {"email": self.box.email, "username": self.username,
                   "global_name": self.global_name or None,
                   "password": self.password, "invite": invite_code or None, "consent": True,
                   "date_of_birth": rand_dob(self.min_age),
                   "fingerprint": self.fingerprint,
                   "gift_code_sku_id": None, "guild_template_code": None,
                   "promotional_email_opt_in": self.promo_opt_in}
        attempts = max(1, int(CFG.get("CAPTCHA_SOLVE_ATTEMPTS", 3) or 3))
        solves_used = 0
        rotations = 0
        username_retries = 0
        solve_id = ""
        captcha_hdrs: dict[str, str] = {}
        first = True
        while True:
            if self.cancelled.is_set():
                return "cancelled", {}
            if not self.session:
                self.session = new_session(self.profile, self.proxy)
            if self.proxy_ok is False and rotations < attempts:
                rotations += 1
                warn("warmup blocked, rotating proxy", self.tag)
                self.rotate_transport(reason="warmup blocked")
                payload["fingerprint"] = self.fingerprint
                continue
            if first:
                first = False
                self.human.type_form([self.box.email, self.username, self.password])
                self.human.click()
            else:
                self.human.think("submit")
            self._web_stage("registering")
            try:
                res = request(self.session, "POST", f"{API}/auth/register",
                              headers={**self._headers(), **captcha_hdrs},
                              json_body=payload,
                              timeout=20 if CFG.get("FAST_MODE") else 60)
            except Exception as exc:
                if not _is_network_error(exc):
                    raise
                self.proxy_ok = False
                if _is_proxy_failure(exc):
                    self._note_exit_dead(f"register network: {str(exc)[:90]}")
                if solve_id:
                    self.report_solve(solve_id, "error", "network",
                                      f"discord /auth/register: {type(exc).__name__}")
                if rotations >= attempts:
                    self.note = f"register network: {str(exc)[:120]}"
                    return "blocked", {"message": str(exc)[:120]}
                rotations += 1
                self._clear_captcha(payload)
                captcha_hdrs = {}
                solve_id = ""
                warn("register network error, rotating proxy", self.tag)
                self.rotate_transport(reason="network error")
                payload["fingerprint"] = self.fingerprint
                continue
            if res.status_code != 403:
                self.proxy_ok = True
            data = body_json(res)
            if res.status_code in (200, 201) and data.get("token"):
                self.token = data["token"]
                self.invite_deferred = str(data.get("invite_join_deferred_code") or "")
                if invite_code:
                    dbg(f"register invite={invite_code} deferred={self.invite_deferred or '-'}",
                        self.tag)
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord /auth/register")
                    dbg(f"register token accepted (solve {solve_id})", self.tag)
                self._note_registration_exit()
                return "ok", data
            if res.status_code == 200 and not data.get("captcha_key"):
                self.invite_deferred = str(data.get("invite_join_deferred_code") or "")
                if invite_code:
                    dbg(f"register invite={invite_code} deferred={self.invite_deferred or '-'}",
                        self.tag)
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord /auth/register")
                self._note_registration_exit()
                return "ok", data
            if res.status_code == 429:
                try:
                    retry = float(data.get("retry_after")
                                  or res.headers.get("Retry-After") or 3)
                except (TypeError, ValueError):
                    retry = 3.0
                if CFG.get("FAST_MODE") and retry > 5.0 and rotations < attempts:
                    # exit is rate-limited: move to a fresh exit instead of idling out the
                    # full Retry-After; a 429 doesn't consume the solved captcha token
                    rotations += 1
                    self.proxy_ok = None
                    warn(f"register 429 (retry {retry:.0f}s): rotating exit", self.tag)
                    self.rotate_transport(reason="register HTTP 429")
                    payload["fingerprint"] = self.fingerprint
                    continue
                self._backoff(res)
                continue
            if res.status_code == 403 or res.status_code >= 500:
                self.proxy_ok = False
                if solve_id:
                    self.report_solve(solve_id, "error", f"http-{res.status_code}",
                                      f"discord /auth/register: {describe_response(data)}")
                if rotations >= attempts:
                    self.note = self.note or f"register HTTP {res.status_code}: {describe_response(data)}"
                    return "blocked", data
                rotations += 1
                self.note = f"register HTTP {res.status_code}; rotated proxy"
                warn(f"register HTTP {res.status_code}, rotating proxy", self.tag)
                self._clear_captcha(payload)
                captcha_hdrs = {}
                solve_id = ""
                self.rotate_transport(reason=f"HTTP {res.status_code}")
                payload["fingerprint"] = self.fingerprint
                continue
            captcha_key = data.get("captcha_key") or []
            if isinstance(captcha_key, str):
                captcha_key = [captcha_key]
            if res.status_code == 400 and "captcha-required" in captcha_key:
                if solves_used >= attempts:
                    self.note = self.note or f"captcha unresolved: {describe_response(data)}"
                    return "captcha_failed", data
                solves_used += 1
                rqdata = data.get("captcha_rqdata") or ""
                try:
                    solved = self.solve_captcha(data.get("captcha_sitekey") or
                                                HCAPTCHA_FALLBACK_SITEKEY, rqdata)
                except SolverError as exc:
                    warn(f"captcha failed: {exc}", self.tag)
                    self.note = f"captcha: {exc}"
                    if solves_used >= attempts:
                        return "captcha_failed", data
                    self._recheck()
                    continue
                solve_id = solved.solve_id
                self._set_ua(solved.user_agent)
                payload["captcha_key"] = solved.token
                payload["captcha_rqtoken"] = data.get("captcha_rqtoken") or ""
                payload["captcha_service"] = data.get("captcha_service") or "hcaptcha"
                if rqdata:
                    payload["captcha_rqdata"] = rqdata
                captcha_hdrs = self._captcha_headers(solved.token, data)
                self._settle()
                continue
            if captcha_key:
                # solver returned a token but Discord/hCaptcha refused it — usually a flagged exit IP
                reason = str(captcha_key[0])
                self.report_solve(solve_id, "rejected", reason,
                                  f"discord /auth/register: {describe_response(data)}")
                self.note = f"captcha rejected: {reason} on {_mask_proxy(self.proxy)}"
                if self.proxy is None:
                    self.note += " (direct egress: solve IP != submit IP; add a live proxy)"
                warn(f"captcha rejected ({reason}), rotating if possible", self.tag)
                solve_id = ""
                captcha_hdrs = {}
                self._clear_captcha(payload)
                if solves_used >= attempts or rotations >= attempts:
                    return "captcha_failed", data
                rotations += 1
                self.proxy_ok = False
                self.rotate_transport(reason=f"captcha rejected: {reason}")
                payload["fingerprint"] = self.fingerprint
                continue
            if self._username_taken(data):
                username_retries += 1
                if username_retries > 8:
                    return "error", data
                if CFG.get("REAL_NAMES", True):
                    try:
                        self.username = claim_human_handle()
                    except Exception:
                        base = rand_username()
                        self.username = f"{base[:27]}{random.randint(100, 9999)}"[:32]
                else:
                    base = rand_username()
                    self.username = f"{base[:27]}{random.randint(100, 9999)}"[:32]
                payload["username"] = self.username
                self._sleep(random.uniform(0.6, 1.4))
                continue
            if is_locked_response(data):
                return "locked", data
            if is_email_invalid(data):
                return "email_invalid", data
            joined = " ".join(str(data.get(k) or "") for k in ("email", "username")).lower()
            if "already registered" in joined:
                return "email_taken", data
            return "error", data

    def provider_fetch(self) -> list[tuple[str, str]]:
        if not self.box:
            return []
        entry = custom_mailbox_for(self.box.email)
        if entry is not None:
            # registered mailbox wins: IMAP (host + app password) or the named provider
            pname = str(entry.get("provider") or "auto")
            if pname in ("", "auto"):
                pname = "imap" if entry.get("host") else str(CFG.get("MAIL_PROVIDER") or "tempmail")
            box = mailbox_from_entry(entry)
            if not box.password:
                box.password = self.box.password
            if pname == "imap":
                try:
                    return ImapProvider(CFG).fetch(box)
                except Exception as exc:
                    dbg(f"imap fetch {box.email}: {exc}", self.tag)
                    return []
            for provider in self.providers:
                if provider.name == pname:
                    try:
                        return provider.fetch(box)
                    except Exception as exc:
                        dbg(f"mailbox fetch {pname}: {exc}", self.tag)
                        return []
            cls = PROVIDER_CLASSES.get(pname)
            if cls is not None and pname != "custom":
                try:
                    inst = cls(CFG)
                    if inst.available():
                        return inst.fetch(box)
                except Exception as exc:
                    dbg(f"mailbox fetch {pname}: {exc}", self.tag)
            return []
        for provider in self.providers:
            if provider.name == self.box.provider:
                return provider.fetch(self.box)
        return []

    def find_link(self, deadline: float, exclude: Optional[set[str]] = None) -> Optional[str]:
        seen: set[str] = set()
        skip = exclude or set()
        while time.time() < deadline and not self.cancelled.is_set():
            self.human.think("micro")
            for mid, blob in self.provider_fetch():
                if mid in seen:
                    continue
                seen.add(mid)
                match = re.search(r"https://click\.discord\.com/[^\s\"'<>\\]+", blob)
                if not match:
                    match = re.search(
                        r"https?://[^\s\"'<>\\]*discord[^\s\"'<>\\]*/(?:verify|confirm)[^\s\"'<>\\]*",
                        blob)
                if match:
                    link = match.group(0).replace("&amp;", "&")
                    if link not in skip:
                        return link
            self._recheck(0.3, 1.2)
        return None

    def _resend_verify(self) -> bool:
        """Ask Discord for a fresh verification mail (204 on success)."""
        try:
            res = request(self.session, "POST", f"{API}/auth/verify/resend",
                          headers=self._auth_headers(referer=VERIFY_URL),
                          json_body={}, timeout=12 if CFG.get("FAST_MODE") else 30)
        except Exception:
            return False
        if res.status_code == 429:
            self._backoff(res)
            return False
        trace(f"verify resend {res.status_code}", self.tag)
        return res.status_code in (200, 201, 202, 204)

    def _click_verify_link(self, link: str) -> str:
        """Open the mailed link and pull the one-time fragment token.

        click.discord.com redirects to https://discord.com/verify#token=<frag>;
        the fragment never reaches Discord's server, the web client POSTs it to
        /auth/verify itself.
        """
        try:
            res = request(self.session, "GET", link,
                          headers=document_headers(self.profile),
                          timeout=15 if CFG.get("FAST_MODE") else 45)
        except Exception as exc:
            self.proxy_ok = False
            if _is_proxy_failure(exc):
                self._note_exit_dead(f"verify click: {str(exc)[:80]}")
            trace(f"verify click error {type(exc).__name__}", self.tag)
            return ""
        fragments = [str(getattr(res, "url", "") or "")]
        headers = getattr(res, "headers", None) or {}
        try:
            fragments.append(str(headers.get("Location") or headers.get("location") or ""))
        except Exception:
            pass
        frag = ""
        for blob in fragments:
            match = re.search(r"#token=([^\s&\"'<>]+)", blob)
            if match:
                frag = match.group(1)
                break
        if not frag:
            body = getattr(res, "text", "") or ""
            match = re.search(r"#token=([A-Za-z0-9._~-]{16,})", body)
            if match:
                frag = match.group(1)
        trace(f"verify click {getattr(res, 'status_code', 0)} frag={len(frag)}", self.tag)
        return frag

    def _post_verify_token(self, frag: str) -> tuple[str, dict]:
        """POST the fragment to /auth/verify, solving its captcha if demanded."""
        payload: dict[str, Any] = {"token": frag}
        attempts = max(1, int(CFG.get("CAPTCHA_SOLVE_ATTEMPTS", 3) or 3))
        solves_used = 0
        rotations = 0
        solve_id = ""
        captcha_hdrs: dict[str, str] = {}
        first = True
        while True:
            if self.cancelled.is_set():
                return "cancelled", {}
            if not self.session:
                self.session = new_session(self.profile, self.proxy)
            if first:
                first = False
                self.human.think("read", 0.6)
            else:
                self.human.think("submit")
            try:
                res = request(self.session, "POST", f"{API}/auth/verify",
                              headers={**self._headers(referer=VERIFY_URL), **captcha_hdrs},
                              json_body=payload,
                              timeout=20 if CFG.get("FAST_MODE") else 45)
            except Exception as exc:
                if not _is_network_error(exc):
                    raise
                self.proxy_ok = False
                if _is_proxy_failure(exc):
                    self._note_exit_dead(f"verify network: {str(exc)[:90]}")
                if solve_id:
                    self.report_solve(solve_id, "error", "network",
                                      f"discord /auth/verify: {type(exc).__name__}")
                if rotations >= 2:
                    return "error", {"message": str(exc)[:120]}
                rotations += 1
                self._clear_captcha(payload)
                captcha_hdrs = {}
                solve_id = ""
                self.rotate_transport(reason="verify network error")
                payload["token"] = frag
                continue
            data = body_json(res)
            if res.status_code == 200:
                self.proxy_ok = True
                if data.get("token"):
                    self.token = data["token"]
                if data.get("user_id"):
                    self.discord_id = str(data["user_id"])
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord /auth/verify")
                return "ok", data
            if res.status_code == 429:
                try:
                    retry = float(data.get("retry_after")
                                  or res.headers.get("Retry-After") or 3)
                except (TypeError, ValueError):
                    retry = 3.0
                if CFG.get("FAST_MODE") and retry > 5.0 and rotations < 2:
                    rotations += 1
                    self.proxy_ok = None
                    warn(f"verify 429 (retry {retry:.0f}s): rotating exit", self.tag)
                    self.rotate_transport(reason="verify HTTP 429")
                    payload["token"] = frag
                    continue
                self._backoff(res)
                continue
            if res.status_code == 403 or res.status_code >= 500:
                if solve_id:
                    self.report_solve(solve_id, "error", f"http-{res.status_code}",
                                      f"discord /auth/verify: {describe_response(data)}")
                if rotations >= 2:
                    return "error", data
                rotations += 1
                self.proxy_ok = False
                self._clear_captcha(payload)
                captcha_hdrs = {}
                solve_id = ""
                self.note = f"verify HTTP {res.status_code}; rotated proxy"
                self.rotate_transport(reason=f"verify HTTP {res.status_code}")
                payload["token"] = frag
                continue
            captcha_key = data.get("captcha_key") or []
            if isinstance(captcha_key, str):
                captcha_key = [captcha_key]
            if res.status_code == 400 and "captcha-required" in captcha_key:
                if solves_used >= attempts:
                    self.note = self.note or f"verify captcha unresolved: {describe_response(data)}"
                    return "captcha_failed", data
                solves_used += 1
                rqdata = data.get("captcha_rqdata") or ""
                try:
                    solved = self.solve_captcha(data.get("captcha_sitekey") or
                                                HCAPTCHA_FALLBACK_SITEKEY, rqdata,
                                                VERIFY_URL)
                except SolverError as exc:
                    warn(f"verify captcha failed: {exc}", self.tag)
                    self.note = f"verify captcha: {exc}"
                    if solves_used >= attempts:
                        return "captcha_failed", data
                    self._recheck()
                    continue
                solve_id = solved.solve_id
                self._set_ua(solved.user_agent)
                payload["captcha_key"] = solved.token
                payload["captcha_rqtoken"] = data.get("captcha_rqtoken") or ""
                payload["captcha_service"] = data.get("captcha_service") or "hcaptcha"
                if rqdata:
                    payload["captcha_rqdata"] = rqdata
                captcha_hdrs = self._captcha_headers(solved.token, data)
                self._settle()
                continue
            if captcha_key:
                reason = str(captcha_key[0])
                self.report_solve(solve_id, "rejected", reason,
                                  f"discord /auth/verify: {describe_response(data)}")
                self.note = f"verify captcha rejected: {reason} on {_mask_proxy(self.proxy)}"
                if self.proxy is None:
                    self.note += " (direct egress: solve IP != submit IP; add a live proxy)"
                warn(f"verify captcha rejected ({reason}), rotating if possible", self.tag)
                solve_id = ""
                captcha_hdrs = {}
                self._clear_captcha(payload)
                if solves_used >= attempts or rotations >= attempts:
                    return "rejected", data
                rotations += 1
                self.proxy_ok = False
                self.rotate_transport(reason=f"verify captcha rejected: {reason}")
                payload["token"] = frag
                continue
            return "retry", data

    def verify_email(self) -> bool:
        """Click the mailed link, then POST the fragment token to /auth/verify.

        The verify page only exists to hand the client the #token fragment; the
        account stays verified=false until that fragment is exchanged server-side
        (which can trigger its own hCaptcha challenge).
        """
        if not self.box:
            return False
        self._stealth_dwell("email_open")
        self.human.think("mail")
        self._web_stage("verify_wait")
        deadline = time.time() + max(30.0, float(CFG.get("VERIFY_SOLVE_DEADLINE", 150) or 150))
        tried: set[str] = set()
        link = self.find_link(min(deadline, time.time() + 15.0), exclude=tried)
        if not link:
            self._resend_verify()
            link = self.find_link(min(deadline, time.time() + 60.0), exclude=tried)
        if not link:
            warn("no verification mail", self.tag)
            self.note = "no verification mail"
            return False
        for round_no in range(2):
            if self.cancelled.is_set():
                return False
            tried.add(link)
            self.human.click()
            self._web_stage("verify_click")
            frag = self._click_verify_link(link)
            if not frag:
                if round_no == 0 and self._resend_verify():
                    fresh = self.find_link(
                        time.time() + min(60.0, max(20.0, deadline - time.time())),
                        exclude=tried)
                    if fresh:
                        link = fresh
                        continue
                warn("verify link had no token fragment", self.tag)
                self.note = self.note or "verify link had no fragment"
                return False
            self._web_stage("verify_submit")
            state, data = self._post_verify_token(frag)
            if state == "ok":
                self.human.think("page", 0.5)
                return True
            if state == "rejected" and round_no == 0:
                continue  # fresh rotate inside _post_verify_token may have been exhausted; retry same frag once
            if state == "retry" and round_no == 0 and self._resend_verify():
                fresh = self.find_link(
                    time.time() + min(60.0, max(20.0, deadline - time.time())),
                    exclude=tried)
                if fresh:
                    link = fresh
                    continue
            detail = describe_response(data)
            self.note = self.note or f"verify {state}: {detail}"
            warn(f"verify failed ({state}) {detail[:100]}", self.tag)
            return False
        return False

    def _click_authorize_link(self, link: str) -> str:
        """Open a mailed link and return the #token fragment if it lands on /authorize-ip."""
        try:
            res = request(self.session, "GET", link,
                          headers=document_headers(self.profile),
                          timeout=15 if CFG.get("FAST_MODE") else 45)
        except Exception as exc:
            trace(f"authorize click error {type(exc).__name__}", self.tag)
            return ""
        urls = [str(getattr(res, "url", "") or "")]
        headers = getattr(res, "headers", None) or {}
        try:
            urls.append(str(headers.get("Location") or headers.get("location") or ""))
        except Exception:
            pass
        for blob in urls:
            if "authorize-ip" not in blob:
                continue
            match = re.search(r"#token=([^\s&\"'<>]+)", blob)
            if match:
                return match.group(1)
        trace(f"authorize click {getattr(res, 'status_code', 0)} no fragment", self.tag)
        return ""

    def _post_authorize_ip(self, frag: str) -> tuple[str, dict]:
        """POST the authorize-ip fragment (solving its own captcha if asked)."""
        payload: dict[str, Any] = {"token": frag}
        auth_url = f"{DISCORD}/authorize-ip"
        attempts = max(1, int(CFG.get("CAPTCHA_SOLVE_ATTEMPTS", 3) or 3))
        solves_used = 0
        solve_id = ""
        captcha_hdrs: dict[str, str] = {}
        for _ in range(4):
            if self.cancelled.is_set():
                return "cancelled", {}
            try:
                res = request(self.session, "POST", f"{API}/auth/authorize-ip",
                              headers={**self._headers(referer=auth_url), **captcha_hdrs},
                              json_body=payload, timeout=45)
            except Exception as exc:
                if not _is_network_error(exc):
                    raise
                self._sleep(1.5 + random.uniform(0.2, 0.8))
                continue
            data = body_json(res)
            if res.status_code in (200, 201, 202, 204):
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord /auth/authorize-ip")
                return "ok", data
            if res.status_code == 429:
                self._backoff(res)
                continue
            if res.status_code >= 500:
                self._sleep(1.5 + random.uniform(0.3, 1.0))
                continue
            captcha_key = data.get("captcha_key") or []
            if isinstance(captcha_key, str):
                captcha_key = [captcha_key]
            if res.status_code == 400 and "captcha-required" in captcha_key:
                if solves_used >= attempts:
                    self.note = self.note or f"authorize captcha unresolved: {describe_response(data)}"
                    return "captcha_failed", data
                solves_used += 1
                rqdata = data.get("captcha_rqdata") or ""
                try:
                    solved = self.solve_captcha(data.get("captcha_sitekey") or
                                                HCAPTCHA_FALLBACK_SITEKEY, rqdata, auth_url)
                except SolverError as exc:
                    self.note = f"authorize captcha: {exc}"
                    return "captcha_failed", data
                solve_id = solved.solve_id
                self._set_ua(solved.user_agent)
                payload["captcha_key"] = solved.token
                payload["captcha_rqtoken"] = data.get("captcha_rqtoken") or ""
                payload["captcha_service"] = data.get("captcha_service") or "hcaptcha"
                if rqdata:
                    payload["captcha_rqdata"] = rqdata
                captcha_hdrs = self._captcha_headers(solved.token, data)
                self._settle()
                continue
            if captcha_key:
                reason = str(captcha_key[0])
                self.report_solve(solve_id, "rejected", reason,
                                  f"discord /auth/authorize-ip: {describe_response(data)}")
                self.note = f"authorize captcha rejected: {reason}"
                return "rejected", data
            return "error", data
        return "error", {}

    def _authorize_login_location(self, prior_mids: Optional[set[str]] = None,
                                  timeout: Optional[float] = None) -> bool:
        """Approve the 'new login location' mail: click its link, POST /auth/authorize-ip.

        /auth/login answers 400 ACCOUNT_LOGIN_VERIFICATION_EMAIL from an unknown
        exit; the mailed link (subject/text is localized, so match any click link
        and keep the one that lands on /authorize-ip) redirects to
        /authorize-ip#token=<frag>, which the web client exchanges server-side.
        """
        if not self.box:
            return False
        if timeout is None:
            timeout = float(CFG.get("LOGIN_LOCATION_TIMEOUT", 90) or 90)
        entry = custom_mailbox_for(self.box.email)
        via = "registered mailbox"
        if entry is not None:
            pname = str(entry.get("provider") or "auto")
            if pname in ("", "auto"):
                pname = "imap" if entry.get("host") else str(CFG.get("MAIL_PROVIDER") or "tempmail")
            via = f"registered {pname}"
            if pname == "imap" and entry.get("host"):
                via += f" {entry['host']}:{int(entry.get('port') or 993)}"
        else:
            via = f"provider {self.box.provider or '-'}"
        dbg(f"login location: polling {self.box.email} ({via})", self.tag)
        prior = prior_mids or set()
        deadline = time.time() + max(25.0, timeout)
        tried: set[str] = set()
        while time.time() < deadline and not self.cancelled.is_set():
            fresh: list[str] = []
            every: list[str] = []
            for mid, blob in self.provider_fetch():
                try:
                    item = _mail_item_from_blob(blob)
                except Exception:
                    item = {"kind": "other", "text": str(blob or ""), "html": "", "links": []}
                if str(item.get("kind") or "other") in ("suspend", "verify"):
                    # suspension / verification mail carry click.discord.com links too but
                    # neither authorizes a new IP (reset link / verify token)
                    continue
                text = " ".join(str(item.get(k) or "") for k in ("text", "html"))
                for match in re.finditer(r"https://click\.discord\.com/[^\s\"'<>\\]+", text):
                    url = match.group(0).replace("&amp;", "&").rstrip(")")
                    if url not in every:
                        every.append(url)
                    if mid not in prior and url not in fresh:
                        fresh.append(url)
                for link in item.get("links") or []:
                    if not isinstance(link, str) or "click.discord.com/" not in link:
                        continue
                    url = link.replace("&amp;", "&").rstrip(")")
                    if url not in every:
                        every.append(url)
                    if mid not in prior and url not in fresh:
                        fresh.append(url)
            candidates = [u for u in fresh if u not in tried]
            if not candidates and time.time() > deadline - timeout * 0.35:
                # mail delayed: older location links still authorize this IP if it matches
                candidates = [u for u in every if u not in tried]
            for url in candidates[:6]:
                tried.add(url)
                self.human.click()
                frag = self._click_authorize_link(url)
                if not frag:
                    continue
                state, data = self._post_authorize_ip(frag)
                if state == "ok":
                    trace("login location authorized", self.tag)
                    return True
                self.note = self.note or f"authorize-ip {state}: {describe_response(data)}"
                if state == "cancelled":
                    return False
            self._sleep(2.5 + random.uniform(0.3, 1.0))
        return False

    def login(self) -> tuple[str, str]:
        if not self.box:
            return "invalid", ""
        payload = {"login": self.box.email, "password": self.password,
                   "gift_code_sku_id": None, "login_source": None, "undelete": False}
        attempts = max(1, int(CFG.get("CAPTCHA_SOLVE_ATTEMPTS", 3) or 3))
        solves_used = 0
        rotations = 0
        solve_id = ""
        captcha_hdrs: dict[str, str] = {}
        prior_mids = {mid for mid, _ in self.provider_fetch()} if self.box else set()
        location_attempts = 0
        first = True
        while True:
            if self.cancelled.is_set():
                return "cancelled", ""
            if not self.session:
                self.session = new_session(self.profile, self.proxy)
            if first:
                first = False
                self.human.type_form([self.box.email, self.password])
                self.human.click()
            else:
                self.human.think("submit")
            try:
                res = request(self.session, "POST", f"{API}/auth/login",
                              headers={**self._headers(referer=LOGIN_URL), **captcha_hdrs},
                              json_body=payload, timeout=60)
            except Exception as exc:
                if not _is_network_error(exc) or rotations >= 2:
                    self.proxy_ok = False if _is_network_error(exc) else self.proxy_ok
                    self.note = self.note or f"login error: {type(exc).__name__}: {exc}"[:160]
                    return "error", ""
                if solve_id:
                    self.report_solve(solve_id, "error", "network",
                                      f"discord /auth/login: {type(exc).__name__}")
                rotations += 1
                self.proxy_ok = False
                self._clear_captcha(payload)
                captcha_hdrs = {}
                solve_id = ""
                self.rotate_transport(reason="login network error")
                continue
            data = body_json(res)
            if res.status_code == 200 and data.get("token"):
                if data.get("mfa"):
                    return "locked", ""
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord /auth/login")
                self.proxy_ok = True
                return "ok", data["token"]
            if res.status_code == 200 and data.get("mfa"):
                return "locked", ""
            if res.status_code == 429:
                try:
                    retry = float(data.get("retry_after")
                                  or res.headers.get("Retry-After") or 3)
                except (TypeError, ValueError):
                    retry = 3.0
                if CFG.get("FAST_MODE") and retry > 5.0 and rotations < 2:
                    rotations += 1
                    self.proxy_ok = None
                    warn(f"login 429 (retry {retry:.0f}s): rotating exit", self.tag)
                    self.rotate_transport(reason="login HTTP 429")
                    continue
                self._backoff(res)
                continue
            if res.status_code == 403 or res.status_code >= 500:
                if solve_id:
                    self.report_solve(solve_id, "error", f"http-{res.status_code}",
                                      f"discord /auth/login: {describe_response(data)}")
                if rotations >= 2:
                    self.note = self.note or f"login HTTP {res.status_code}: {describe_response(data)}"[:160]
                    return "error", ""
                rotations += 1
                self.proxy_ok = False
                self._clear_captcha(payload)
                captcha_hdrs = {}
                solve_id = ""
                self.rotate_transport(reason=f"login HTTP {res.status_code}")
                continue
            captcha_key = data.get("captcha_key") or []
            if isinstance(captcha_key, str):
                captcha_key = [captcha_key]
            if "captcha-required" in captcha_key:
                if solves_used >= attempts:
                    self.note = self.note or "login captcha attempts exhausted"
                    return "error", ""
                solves_used += 1
                rqdata = data.get("captcha_rqdata") or ""
                try:
                    solved = self.solve_captcha(data.get("captcha_sitekey") or
                                                HCAPTCHA_FALLBACK_SITEKEY, rqdata,
                                                LOGIN_URL)
                except SolverError as exc:
                    self.note = f"login captcha: {exc}"
                    if solves_used >= attempts:
                        return "error", ""
                    self._recheck()
                    continue
                solve_id = solved.solve_id
                self._set_ua(solved.user_agent)
                payload["captcha_key"] = solved.token
                payload["captcha_rqtoken"] = data.get("captcha_rqtoken") or ""
                payload["captcha_service"] = data.get("captcha_service") or "hcaptcha"
                if rqdata:
                    payload["captcha_rqdata"] = rqdata
                captcha_hdrs = self._captcha_headers(solved.token, data)
                self._settle()
                continue
            if captcha_key:
                reason = str(captcha_key[0])
                self.report_solve(solve_id, "rejected", reason,
                                  f"discord /auth/login: {describe_response(data)}")
                self.note = f"login captcha rejected: {reason} on {_mask_proxy(self.proxy)}"
                solve_id = ""
                captcha_hdrs = {}
                self._clear_captcha(payload)
                if solves_used >= attempts or rotations >= attempts:
                    return "error", ""
                rotations += 1
                self.proxy_ok = False
                self.rotate_transport(reason=f"login captcha rejected: {reason}")
                continue
            if is_login_location_challenge(data):
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord /auth/login")
                    solve_id = ""
                if location_attempts < 1:
                    location_attempts += 1
                    dbg("new login location: checking mail", self.tag)
                    if self._authorize_login_location(prior_mids):
                        self.note = "login location authorized"
                        self._clear_captcha(payload)
                        captcha_hdrs = {}
                        self._settle()
                        continue
                self.note = f"login location challenge: {describe_response(data)}"
                return "error", ""
            if is_locked_response(data):
                return "locked", ""
            self.note = self.note or f"login rejected: {describe_response(data)}"[:160]
            return "invalid", ""

    def join_invite(self, invite: str) -> tuple[str, dict]:
        """Join a guild via invite using this account's token/session/footprint.

        Returns (status, detail) where status is one of:
        joined | already | bad_invite | locked | invalid | failed | error
        """
        code = parse_invite_code(invite)
        if not code:
            return "bad_invite", {"message": f"invalid invite: {str(invite)[:80]}"}
        if not self.token:
            return "error", {"message": "no token"}
        if not self.session:
            self.session = new_session(self.profile, self.proxy)
        invite_ref = f"{DISCORD}/invite/{code}"
        # invite lookup is public: an authenticated GET trips the 40002 action gate on
        # accounts that Discord wants phone-verified, which would hide invite validity
        lookup_headers = api_headers(self.profile, self.fingerprint, invite_ref,
                                     auth="", json_body=False,
                                     installation=self.installation)
        auth_headers = api_headers(self.profile, self.fingerprint, invite_ref,
                                   auth=self.token, json_body=False,
                                   installation=self.installation)
        data: dict = {}
        res = None
        for attempt in range(3):
            try:
                res = request(self.session, "GET", f"{API}/invites/{code}",
                              params={"with_counts": "true", "with_expiration": "true"},
                              headers=lookup_headers, timeout=30)
            except Exception:
                res = None
                self._sleep(1.0 + attempt * 0.8)
                continue
            data = body_json(res)
            if res.status_code == 200:
                break
            if res.status_code == 401:
                return "invalid", data or {"message": "401: Unauthorized"}
            if res.status_code == 429:
                self._backoff(res)
                continue
            if res.status_code in (400, 404):
                return "bad_invite", data or {"message": f"invite lookup HTTP {res.status_code}"}
            self._sleep(1.0 + attempt * 0.8)
        if res is None or res.status_code != 200:
            return "error", {"message": "invite lookup unreachable"}
        guild = data.get("guild") if isinstance(data.get("guild"), dict) else {}
        guild_id = str(guild.get("id") or "")
        guild_name = str(guild.get("name") or "")
        if not guild_id:
            return "bad_invite", {"message": "not a server invite"}
        info = {"code": code, "guild_id": guild_id, "guild_name": guild_name,
                "channel_id": str((data.get("channel") or {}).get("id") or "")}
        if CFG.get("STEALTH", True) and getattr(self.human, "enabled", False):
            # someone reading the server invite page before pressing accept
            self.human.think("read", random.uniform(1.2, 3.0))
        try:
            gres = request(self.session, "GET", f"{API}/users/@me/guilds",
                           headers=auth_headers, timeout=30)
            if gres.status_code == 200:
                guilds = gres.json()
                if isinstance(guilds, list) and any(
                        isinstance(g, dict) and str(g.get("id") or "") == guild_id
                        for g in guilds):
                    return "already", info
            elif gres.status_code == 401:
                return "invalid", body_json(gres) or {"message": "401: Unauthorized"}
            elif gres.status_code == 403:
                gbody = body_json(gres)
                if is_action_gate(gbody):
                    return "locked", {**info, **gbody}
        except Exception:
            pass
        attempts = max(1, int(CFG.get("CAPTCHA_SOLVE_ATTEMPTS", 3) or 3))
        post_headers = api_headers(self.profile, self.fingerprint, invite_ref,
                                   auth=self.token, json_body=True,
                                   installation=self.installation)
        payload: dict[str, Any] = {}
        solves_used = 0
        solve_id = ""
        captcha_hdrs: dict[str, str] = {}
        last: dict = {}
        for attempt in range(4):
            try:
                res = request(self.session, "POST", f"{API}/invites/{code}",
                              headers={**post_headers, **captcha_hdrs},
                              json_body=payload, timeout=30)
            except Exception as exc:
                if solve_id:
                    self.report_solve(solve_id, "error", "network",
                                      f"discord invite join: {type(exc).__name__}")
                self._sleep(1.0 + attempt * 0.8)
                continue
            body = body_json(res)
            last = body or {}
            ckey = body.get("captcha_key") or []
            if isinstance(ckey, str):
                ckey = [ckey]
            if res.status_code in (200, 204) and not ckey:
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", "discord invite join")
                extra = {"new_member": body.get("new_member")} if "new_member" in body else {}
                return "joined", {**info, **extra}
            if res.status_code == 401:
                return "invalid", body or {"message": "401: Unauthorized"}
            if res.status_code == 429:
                self._backoff(res)
                continue
            if res.status_code >= 500:
                self._sleep(1.0 + attempt * 0.8)
                continue
            if "captcha-required" in ckey:
                if solves_used >= attempts:
                    return "error", {**info, **body, "message": "join captcha unresolved"}
                solves_used += 1
                rqdata = body.get("captcha_rqdata") or ""
                try:
                    solved = self.solve_captcha(body.get("captcha_sitekey") or
                                                HCAPTCHA_FALLBACK_SITEKEY, rqdata, invite_ref)
                except SolverError as exc:
                    self.note = f"join captcha: {exc}"
                    if solves_used >= attempts:
                        return "error", {**info, "message": f"join captcha: {exc}"}
                    self._recheck()
                    continue
                solve_id = solved.solve_id
                self._set_ua(solved.user_agent)
                payload["captcha_key"] = solved.token
                payload["captcha_rqtoken"] = body.get("captcha_rqtoken") or ""
                payload["captcha_service"] = body.get("captcha_service") or "hcaptcha"
                if rqdata:
                    payload["captcha_rqdata"] = rqdata
                captcha_hdrs = self._captcha_headers(solved.token, body)
                self._settle()
                continue
            if ckey:
                reason = str(ckey[0])
                self.report_solve(solve_id, "rejected", reason,
                                  f"discord invite join: {describe_response(body)}")
                self.note = f"join captcha rejected: {reason}"
                solve_id = ""
                captcha_hdrs = {}
                self._clear_captcha(payload)
                if solves_used >= attempts:
                    return "error", {**info, **body, "message": f"join captcha rejected: {reason}"}
                self._recheck()
                continue
            if res.status_code == 403:
                if is_action_gate(body):
                    return "locked", {**info, **body}
                return "error", {**info, "message": describe_response(body) or "HTTP 403", **body}
            if res.status_code == 400:
                msg = str(body.get("message") or "")
                if (body.get("code") == 10006 or "unknown invite" in msg.lower()
                        or "invalid invite" in msg.lower()):
                    return "bad_invite", {**info, **body}
                return "failed", {**info, **body}
            return "failed", {**info, **body}
        return "error", {**info, **last, "message": "invite join unreachable"}

    def token_status(self, token: str) -> tuple[str, dict]:
        # keep the experiment fingerprint/installation on the profile so check_token
        # (and its action-gate probe) replay the same client identity as the forge
        self.profile.preset_fingerprint = self.fingerprint or self.profile.preset_fingerprint
        self.profile.preset_installation = self.installation or self.profile.preset_installation
        return check_token(token, self.session, self.profile, self.fingerprint)

    def token_status_confirmed(self, token: str, retries: int = 2) -> tuple[str, dict]:
        """token_status with retries + direct-egress fallback on inconclusive 'error'."""
        status, me = self.token_status(token)
        tries = 0
        while status == "error" and tries < retries and not self.cancelled.is_set():
            tries += 1
            self._sleep(1.2 + tries * 1.1)
            status, me = self.token_status(token)
        if status == "error":
            try:
                direct = new_session(self.profile, None)
                status, me = check_token(token, direct, self.profile, self.fingerprint)
            except Exception:
                pass
        return status, me

    def finalize_account(self, data: dict) -> tuple[str, str]:
        """Turn a freshly registered account into (bucket, token)."""
        if self.token and data.get("verified") is True:
            status, _me = self.token_status_confirmed(self.token)
            if status == "valid":
                return "valid", self.token
        self._web_stage("verify_email")
        self.verify_email()
        if self.token:
            self._web_stage("verify_check")
            status, me = self.token_status_confirmed(self.token)
            # the verify click can take a moment to flip verified=true; recheck before calling it locked
            if status == "locked" and isinstance(me, dict) and me.get("verified") is False:
                for _ in range(4):
                    if self.cancelled.is_set():
                        break
                    if CFG.get("FAST_MODE"):
                        self._sleep(0.2)
                    else:
                        try:
                            recheck = float(CFG.get("REQUEST_RECHECK_SECONDS", 5) or 5)
                        except (TypeError, ValueError):
                            recheck = 5.0
                        self._sleep(max(1.5, recheck * 0.6))
                    status, me = self.token_status(self.token)
                    if status != "locked" or not (isinstance(me, dict) and me.get("verified") is False):
                        break
            if status in ("valid", "locked"):
                if status == "locked" and isinstance(me, dict) and me.get("action_gate"):
                    self.gate_detail = describe_response(me)
                return status, self.token
            if status == "error":
                return "error", self.token
        self._web_stage("login")
        state, token = self.login()
        if state == "ok" and token:
            self._web_stage("recheck")
            status, _ = self.token_status_confirmed(token)
            if status in ("valid", "locked"):
                return status, token
            if status == "error":
                return "error", token
            return "invalid", token
        if state == "locked":
            return "locked", ""
        if state == "error":
            return "error", ""
        return "invalid", ""

    def post_verify_warmup(self) -> None:
        """Look like the web client booting: pull settings + guild list before idling."""
        if not self.token:
            return
        headers = self._auth_headers()
        for path in ("/users/@me/settings", "/users/@me/guilds", "/applications/detectable"):
            if self.cancelled.is_set():
                return
            self.human.think("micro")
            try:
                res = request(self.session, "GET", f"{API}{path}", headers=headers, timeout=20)
                trace(f"boot {path.rsplit('/', 1)[-1]} {res.status_code}", self.tag)
            except Exception:
                break
            self.human.think("micro")

    def gateway_warmup(self) -> None:
        seconds = CFG.get("GATEWAY_WARMUP_SECONDS", 20)
        if seconds <= 0:
            return
        started = time.time()
        headers = self._auth_headers()
        try:
            request(self.session, "GET", f"{API}/gateway", headers=headers, timeout=20)
        except Exception:
            pass
        self.human.think("idle", 0.4)
        if CFG.get("GATEWAY_IDENTIFY", True) and self.token:
            online = max(2.0, min(float(seconds) * 0.6, 12.0))
            try:
                info = gateway_identify(self.token, self.profile, self.installation,
                                        proxy=self.proxy, online_seconds=online, timeout=12.0)
                if info.get("ready") or info.get("opened"):
                    self.gateway_ready = True
                    self.required_action = str(info.get("required_action") or "")
                    self.gateway_guilds = [str(g) for g in (info.get("guild_ids") or [])]
                    trace(f"gateway READY={int(bool(info.get('ready')))} "
                          f"required_action={self.required_action or '-'} "
                          f"guilds={len(self.gateway_guilds)}", self.tag)
                else:
                    trace(f"gateway identify skipped: {str(info.get('error') or 'no answer')[:80]}",
                          self.tag)
            except Exception as exc:
                trace(f"gateway identify error {type(exc).__name__}", self.tag)
        try:
            request(self.session, "GET", f"{API}/users/@me", headers=headers, timeout=20)
        except Exception:
            pass
        self.human.think("micro")
        remaining = max(0.0, float(seconds) - (time.time() - started))
        if remaining > 0:
            self._sleep(remaining + random.uniform(0.3, 1.7))

    # ------------------------------------------------------------------ #
    # phone verification (clears the 40002 REQUIRE_VERIFIED_PHONE gate)
    # ------------------------------------------------------------------ #

    def _phone_headers(self) -> dict[str, str]:
        return api_headers(self.profile, self.fingerprint, f"{DISCORD}/channels/@me",
                           auth=self.token, json_body=True, installation=self.installation)

    def _phone_post(self, path: str, payload: dict[str, Any], *, url: str,
                    context: str) -> tuple[str, int, dict]:
        """POST an authenticated phone payload, backing off on 429 and solving hCaptcha.

        Returns (state, status_code, data).  state 'ok' means Discord answered (status_code
        and data hold the answer), 'invalid' means 401 dead token, 'captcha_failed' |
        'error' | 'cancelled' mean the loop gave up.
        """
        body = dict(payload)
        attempts = max(1, int(CFG.get("CAPTCHA_SOLVE_ATTEMPTS", 3) or 3))
        solves_used = 0
        rate_waits = 0
        err_attempts = 0
        solve_id = ""
        captcha_hdrs: dict[str, str] = {}
        status_code, data = 0, {}
        while True:
            if self.cancelled.is_set():
                return "cancelled", 0, {}
            if not self.session:
                self.session = new_session(self.profile, self.proxy)
            try:
                res = request(self.session, "POST", f"{API}{path}",
                              headers={**self._phone_headers(), **captcha_hdrs},
                              json_body=body, timeout=60)
            except Exception as exc:
                if solve_id:
                    self.report_solve(solve_id, "error", "network",
                                      f"discord {path}: {type(exc).__name__}")
                if not _is_network_error(exc) or err_attempts >= 2:
                    self.note = self.note or f"phone {context} network: {str(exc)[:120]}"
                    return "error", 0, {"message": str(exc)[:160]}
                err_attempts += 1
                self._sleep(1.0 + err_attempts)
                continue
            status_code = res.status_code
            data = body_json(res)
            if status_code in (200, 201, 202, 204) and not data.get("captcha_key"):
                self.proxy_ok = True
                if solve_id:
                    self.report_solve(solve_id, "accepted", "", f"discord {path}")
                return "ok", status_code, data
            if status_code == 401:
                if solve_id:
                    self.report_solve(solve_id, "error", "http-401", f"discord {path}")
                return "invalid", status_code, data
            if status_code == 429:
                rate_waits += 1
                if rate_waits > 4:
                    self.note = self.note or f"phone {context} rate limited"
                    return "error", status_code, data
                self._backoff(res)
                continue
            if status_code >= 500:
                err_attempts += 1
                if err_attempts > 3:
                    return "error", status_code, data
                self._sleep(1.0 + err_attempts * 0.8)
                continue
            ckey = data.get("captcha_key") or []
            if isinstance(ckey, str):
                ckey = [ckey]
            if status_code == 400 and is_captcha_challenge(data):
                if solves_used >= attempts:
                    self.note = self.note or f"phone {context} captcha unresolved: {describe_response(data)}"
                    return "captcha_failed", status_code, data
                solves_used += 1
                rqdata = data.get("captcha_rqdata") or ""
                try:
                    solved = self.solve_captcha(data.get("captcha_sitekey") or
                                                HCAPTCHA_FALLBACK_SITEKEY, rqdata, url)
                except SolverError as exc:
                    self.note = f"phone captcha: {exc}"
                    warn(f"phone captcha failed: {exc}", self.tag)
                    if solves_used >= attempts:
                        return "captcha_failed", status_code, data
                    self._recheck()
                    continue
                solve_id = solved.solve_id
                self._set_ua(solved.user_agent)
                body["captcha_key"] = solved.token
                body["captcha_rqtoken"] = data.get("captcha_rqtoken") or ""
                body["captcha_service"] = data.get("captcha_service") or "hcaptcha"
                if rqdata:
                    body["captcha_rqdata"] = rqdata
                captcha_hdrs = self._captcha_headers(solved.token, data)
                self._settle()
                continue
            if ckey:
                reason = str(ckey[0])
                self.report_solve(solve_id, "rejected", reason,
                                  f"discord {path}: {describe_response(data)}")
                self.note = f"phone captcha rejected: {reason}"
                solve_id = ""
                captcha_hdrs = {}
                self._clear_captcha(body)
                if solves_used >= attempts:
                    return "captcha_failed", status_code, data
                self._recheck()
                continue
            return "ok", status_code, data

    def _phone_begin(self, phone: str, reason: str) -> tuple[str, dict]:
        """POST /users/@me/phone {phone, change_phone_reason} -> SMS sent or refusal."""
        state, status, data = self._phone_post(
            "/users/@me/phone", {"phone": phone, "change_phone_reason": reason},
            url=f"{DISCORD}/channels/@me", context="begin")
        if state != "ok":
            return state, data
        if status in (200, 201, 202, 204):
            return "sent", data
        code = data.get("code")
        msg = str(data.get("message") or "").lower()
        if status == 400:
            if code in (70012, 70003) or "unable to send sms" in msg:
                return "unable_send", data
            if code == 70011 or "already" in msg:
                return "claimed", data
            if code == 70005 or "carrier" in msg:
                return "not_mobile", data
            if is_phone_invalid(data):
                return "invalid_number", data
            return "rejected", data
        if status == 403:
            return "rejected", data
        return "error", data

    def _phone_verify_sms(self, phone: str, code: str) -> tuple[str, dict]:
        """POST /phone-verifications/verify {phone, code} -> {phone_token}."""
        state, status, data = self._phone_post(
            "/phone-verifications/verify", {"phone": phone, "code": code},
            url=f"{DISCORD}/channels/@me", context="verify")
        if state != "ok":
            return state, data
        if status == 200:
            if data.get("phone_token") or data.get("token"):
                return "ok", data
            return "error", {**data, "message": "verify returned no phone_token"}
        if status == 400:
            return "bad_code", data
        return "error", data

    def _phone_add(self, phone_token: str, password: str, reason: str) -> tuple[str, dict]:
        """POST /users/@me/phone {phone_token, password, change_phone_reason}."""
        state, status, data = self._phone_post(
            "/users/@me/phone",
            {"phone_token": phone_token, "password": password or "", "change_phone_reason": reason},
            url=f"{DISCORD}/channels/@me", context="add")
        if state != "ok":
            return state, data
        if status in (200, 201, 204):
            return "ok", data
        if status == 400:
            try:
                blob = json.dumps(data, ensure_ascii=False).lower() if isinstance(data, dict) else ""
            except (TypeError, ValueError):
                blob = ""
            if "password" in blob or data.get("code") == 60003:
                return "bad_password", data
            if data.get("code") == 70011 or "already" in str(data.get("message") or "").lower():
                return "claimed", data
            return "rejected", data
        if is_action_gate(data):
            return "locked", data
        return "error", data

    def _phone_wait_code(self, provider, lease: PhoneLease, baseline: set[str],
                         timeout: float, poll: float) -> tuple[str, dict]:
        """Poll the rented inbox until a Discord SMS newer than baseline shows up."""
        deadline = time.time() + timeout
        while not self.cancelled.is_set() and time.time() < deadline:
            try:
                messages = provider.fetch(lease) or []
            except Exception:
                messages = []
            for msg in messages:
                key = phone_message_key(msg)
                if key and key in baseline:
                    continue
                code = extract_discord_code(msg)
                if code:
                    return code, msg
            if self.cancelled.is_set():
                break
            self._sleep(min(poll, max(0.2, deadline - time.time())))
        return "", {}

    @staticmethod
    def _phone_release(provider, lease: PhoneLease, ok: bool, reason: str = "") -> None:
        fn = getattr(provider, "release", None)
        if callable(fn):
            try:
                fn(lease, ok=ok, reason=reason)
            except Exception:
                pass

    def _phone_gate_active(self) -> bool:
        if not self.token or not self.session:
            return False
        try:
            gate, _data = probe_action_gate(self.session, self.token, self.profile, self.fingerprint)
        except Exception:
            return False
        return gate == "gated"

    def phone_verify(self, provider=None) -> tuple[str, dict]:
        """Clear the 40002 phone gate: rent a number, add it, read the SMS code, verify it.

        Mirrors the web client: beginAddPhone -> hCaptcha -> SMS -> verifyPhone ->
        addPhone(phone_token, password).  Returns (status, detail) with status one of
        verified | not_needed | no_number | no_sms | bad_password | rejected |
        captcha_failed | invalid | unsupported | cancelled | error.
        """
        if not self.token:
            return "error", {"message": "no token"}
        if not self.session:
            self.session = new_session(self.profile, self.proxy)
        gate, _gdata = probe_action_gate(self.session, self.token, self.profile, self.fingerprint)
        if gate == "open":
            return "not_needed", {"gate": "open"}
        if provider is None:
            provider = build_phone_provider(CFG)
        if provider is None:
            return "unsupported", {"message": "no phone provider configured"}
        reason = str(CFG.get("PHONE_CHANGE_REASON") or "user_action_required")
        if reason not in PHONE_CHANGE_REASONS:
            reason = "user_action_required"
        max_numbers = max(1, int(CFG.get("PHONE_MAX_NUMBERS", 4) or 4))
        sms_timeout = max(10, int(CFG.get("PHONE_SMS_TIMEOUT", 180) or 180))
        poll = max(2, int(CFG.get("PHONE_POLL_INTERVAL", 5) or 5))
        countries = [c.strip().upper() for c in str(CFG.get("PHONE_COUNTRIES") or "").split(",") if c.strip()]
        tried: set[str] = set()
        last_status, last_data = "no_number", {}
        for _ in range(max_numbers):
            if self.cancelled.is_set():
                return "cancelled", {}
            try:
                lease = provider.rent(prefer_countries=countries, exclude=tried)
            except Exception as exc:
                return "error", {"message": f"phone provider: {type(exc).__name__}: {str(exc)[:120]}"}
            if lease is None:
                break
            tried.add(lease.phone)
            self.phone_number = lease.phone
            self.phone_provider = lease.provider
            # snapshot the shared inbox first: codes from earlier users must not be tried
            try:
                baseline = provider.snapshot(lease)
            except Exception:
                baseline = set()
            state, data = self._phone_begin(lease.phone, reason)
            if state in ("cancelled", "invalid", "captcha_failed", "error"):
                self._phone_release(provider, lease, ok=False, reason=state)
                return state, {**data, "phone": lease.phone, "provider": lease.provider}
            if state != "sent":
                why = describe_response(data) or state
                trace(f"phone {lease.phone} ({lease.country or '?'}) refused: {state} — {why}", self.tag)
                self.phone_failures.append(f"{lease.phone}:{state}")
                self._phone_release(provider, lease, ok=False, reason=state)
                last_status = state
                last_data = {**data, "phone": lease.phone, "provider": lease.provider}
                continue
            code, _sms = self._phone_wait_code(provider, lease, baseline, float(sms_timeout), float(poll))
            if not code:
                if self.cancelled.is_set():
                    self._phone_release(provider, lease, ok=False, reason="cancelled")
                    return "cancelled", {"phone": lease.phone}
                self.phone_failures.append(f"{lease.phone}:no_sms")
                self._phone_release(provider, lease, ok=False, reason="no_sms")
                last_status = "no_sms"
                last_data = {"phone": lease.phone, "provider": lease.provider,
                             "message": "no Discord SMS arrived"}
                continue
            vstate, vdata = self._phone_verify_sms(lease.phone, code)
            if vstate != "ok":
                if vstate in ("cancelled", "invalid", "captcha_failed", "error"):
                    self._phone_release(provider, lease, ok=False, reason=vstate)
                    return vstate, {**vdata, "phone": lease.phone}
                self.phone_failures.append(f"{lease.phone}:{vstate}")
                self._phone_release(provider, lease, ok=False, reason=vstate)
                last_status = vstate
                last_data = {**vdata, "phone": lease.phone, "provider": lease.provider}
                continue
            phone_token = str(vdata.get("phone_token") or vdata.get("token") or "")
            if not phone_token:
                self._phone_release(provider, lease, ok=False, reason="no_token")
                last_status = "error"
                last_data = {"phone": lease.phone, "message": "verify returned no phone_token"}
                continue
            astate, adata = self._phone_add(phone_token, self.password, reason)
            if astate == "ok":
                self._phone_release(provider, lease, ok=True, reason="verified")
                self.phone_verified = True
                gate2, _g2 = probe_action_gate(self.session, self.token, self.profile, self.fingerprint)
                return "verified", {"phone": lease.phone, "country": lease.country,
                                    "provider": lease.provider, "gate": gate2}
            if astate in ("invalid", "cancelled", "captcha_failed", "error", "locked"):
                self._phone_release(provider, lease, ok=False, reason=astate)
                return astate, {**adata, "phone": lease.phone}
            self.phone_failures.append(f"{lease.phone}:{astate}")
            self._phone_release(provider, lease, ok=False, reason=astate)
            last_status = astate
            last_data = {**adata, "phone": lease.phone, "provider": lease.provider}
            if astate == "bad_password":
                break
        if last_status == "no_number":
            self.note = self.note or "phone: no numbers available"
            panel_error = str(getattr(provider, "last_error", "") or "")
            if panel_error:
                last_data = {**(last_data or {}), "message": panel_error}
        return last_status, last_data

    def run(self, out) -> None:
        stage = "start"
        try:
            self.box = self.create_mailbox()
            ok(f"inbox {self.box.email} ({self.box.provider})", self.tag)
            self._web_stage("mailbox", self.box.email)
            stage = "warmup"
            if CFG.get("WARMUP_REGISTER", True):
                self._web_stage("warmup")
                self.warmup()
            else:
                self.session = new_session(self.profile, self.proxy)
            if self.cancelled.is_set():
                return
            stage = "register"
            self._web_stage("register")
            state, data = self.register()
            # disposable-domain blocklist (EMAIL_INVALID) or a taken address: swap the
            # mailbox (same provider once, then a different provider) and register again
            mailbox_swaps = 0
            while (state in ("email_invalid", "email_taken") and mailbox_swaps < 3
                   and not self.cancelled.is_set()):
                mailbox_swaps += 1
                failed_provider = self.box.provider if self.box else ""
                same_provider = mailbox_swaps == 1
                warn(f"register {state} ({self.box.email if self.box else '-'}): "
                     f"swapping to {'new' if same_provider else 'another'} mailbox", self.tag)
                try:
                    self.box = self.create_mailbox(exclude=set() if same_provider else {failed_provider})
                except ProviderError as exc:
                    self.note = f"mailbox fallback failed: {exc}"
                    break
                ok(f"inbox {self.box.email} ({self.box.provider})", self.tag)
                self._web_stage("register", "mailbox swapped")
                stage = "register"
                state, data = self.register()
            if state != "ok":
                # register failed before any token existed: network/proxy/blocked/captcha
                # failures are inconclusive, never a dead token (invalid.txt is dead tokens only)
                bucket = "locked" if state == "locked" else "error"
                detail = describe_response(data)
                self.note = self.note or f"register:{state} {detail}".strip()
                if bucket == "error":
                    err(f"register {state} (no account created, not saved to invalid.txt)", self.tag)
                else:
                    warn(f"register failed ({state}) {detail[:120]}", self.tag)
                    self._note_smite("register_locked")
                self.finish(out, bucket, self.token, stage=f"register:{state}")
                return
            stage = "finalize"
            status, token = self.finalize_account(data or {})
            self.token = token
            me: dict = {}
            warmed = False
            if status == "valid":
                stage = "post_verify"
                self._web_stage("post_verify")
                warmed = True
                self._stealth_dwell("boot")
                if CFG.get("POST_VERIFY_WARMUP", True):
                    self.post_verify_warmup()
                self.gateway_warmup()
                self.human.think("micro")
                stage = "recheck"
                self._web_stage("recheck")
                status, me = self.token_status_confirmed(token)
                if status == "valid":
                    self.discord_id = str(me.get("id") or "")
                elif status == "locked":
                    if isinstance(me, dict) and me.get("action_gate"):
                        self.gate_detail = describe_response(me)
                elif status == "invalid":
                    # verified, then Discord disabled the account during warmup:
                    # the exit IP got the account killed, so bench it for a while
                    self._burn_exit("disabled_after_verify")
                    self.note = "disabled right after verify; exit cooled down"
                    warn("account disabled right after verify, benching exit", self.tag)
            if status == "locked":
                if (token and self.gate_detail and not warmed
                        and not CFG.get("FAST_MODE")):
                    # token is alive but gated: still boot the app like the client would
                    # (REST boot + gateway READY exposes the exact required_action)
                    stage = "post_verify"
                    self._web_stage("post_verify")
                    try:
                        self._stealth_dwell("boot")
                        if CFG.get("POST_VERIFY_WARMUP", True):
                            self.post_verify_warmup()
                        self.gateway_warmup()
                    except Exception:
                        pass
                if self.gate_detail:
                    gate_note = f"verify/phone gated (40002): {self.gate_detail}"[:180]
                elif self.required_action:
                    gate_note = f"phone/verify gated: gateway required_action={self.required_action}"
                else:
                    gate_note = "token locked/unverified"
                if self.required_action and self.required_action not in gate_note:
                    gate_note = f"{gate_note}; gateway required_action={self.required_action}"[:200]
                self.note = self.note or gate_note
                warn("account locked" + (" (phone/verify gate)" if self.gate_detail or self.required_action else ""),
                     self.tag)
                # phone verification: rent a number, add + verify it, then the 40002 gate clears
                if (token and CFG.get("PHONE_VERIFY", False) and not self.cancelled.is_set()
                        and (self.gate_detail or self.required_action == "REQUIRE_VERIFIED_PHONE"
                             or self._phone_gate_active())):
                    stage = "phone"
                    self._web_stage("phone")
                    pstatus, pdetail = self.phone_verify()
                    if pstatus == "verified":
                        ok(f"phone verified {self.phone_number}; gate cleared", self.tag)
                        self.gate_detail = ""
                        self.required_action = ""
                        self.note = (self.note + "; " if self.note else "") + f"phone verified {self.phone_number}"[:140]
                        stage = "post_verify"
                        try:
                            self._stealth_dwell("boot")
                            if CFG.get("POST_VERIFY_WARMUP", True):
                                self.post_verify_warmup()
                            self.gateway_warmup()
                        except Exception:
                            pass
                        stage = "recheck"
                        self._web_stage("recheck")
                        status, me = self.token_status_confirmed(token)
                        if status == "valid":
                            self.discord_id = str(me.get("id") or self.discord_id)
                        elif status == "invalid":
                            self.note = "token invalid right after phone verify"
                            self._burn_exit("dead_after_phone")
                            warn("token invalid right after phone verify, benching exit", self.tag)
                            self.finish(out, "invalid", token, stage="done:invalid@phone")
                            return
                        else:
                            self.note = (self.note + "; " if self.note else "") + f"phone verified but recheck={status}"
                    else:
                        detail = describe_response(pdetail) or pstatus
                        self.note = (self.note + "; " if self.note else "") + f"phone verify {pstatus}: {detail}"[:200]
                        warn(f"phone verify {pstatus}: {detail[:100]}", self.tag)
                if status != "valid":
                    self._note_smite("verify_40002" if (self.gate_detail or self.required_action)
                                     else "locked_after_verify")
                    self.finish(out, "locked" if token else "error", token, stage="done:locked")
                    return
            if status == "valid":
                ok(f"verified + token {token[:14]}…", self.tag)
                auto_invite = str(CFG.get("AUTO_JOIN_INVITE") or "").strip()
                if auto_invite:
                    age = 0.0 if self.cancelled.is_set() else self._stealth_join_age_seconds()
                    if self.cancelled.is_set():
                        self.note = self.note or "auto-join skipped: cancelled"
                    elif age > 0:
                        # account aging: a real account does not join a server in the same
                        # breath as verifying its email; queue the join for later
                        queue_deferred_join(self.box.email if self.box else "", self.password,
                                            self.token, auto_invite, time.time() + age)
                        self.stealth_info["join_deferred_sec"] = round(age)
                        self.joined = f"join deferred ~{max(1, int(round(age / 60.0)))}m"
                        ok(f"aged join queued (~{max(1, int(round(age / 60.0)))}m): "
                           f"{self.joined}; run --join-pending or leave the forge running", self.tag)
                    else:
                        self._web_stage("join")
                        self._stealth_presence()
                        self._stealth_dwell("join")
                        jstatus, jdetail = self.join_invite(auto_invite)
                        guild_name = str(jdetail.get("guild_name") or jdetail.get("guild_id") or "")
                        if jstatus == "joined":
                            self.joined = f"joined {guild_name}".strip()
                            ok(f"joined server {guild_name}".strip(), self.tag)
                        elif jstatus == "already":
                            self.joined = f"already in {guild_name}".strip()
                            ok(f"already in server {guild_name}".strip(), self.tag)
                        elif jstatus == "locked":
                            # phone/verify action gate (40002): the account is alive but
                            # phone-locked, so it goes to locked.txt instead of valid.txt
                            detail = describe_response(jdetail) or "locked"
                            self.joined = f"join locked: {detail}"[:160]
                            self.note = (self.note + "; " if self.note else "") + f"join locked: {detail}"[:160]
                            warn("invite join phone-locked, moving to locked.txt", self.tag)
                            self._note_smite("join_40002")
                            self.finish(out, "locked", token, stage="done:locked@join")
                            return
                        elif jstatus == "invalid":
                            detail = describe_response(jdetail) or "401"
                            self.joined = f"join invalid: {detail}"[:160]
                            self.note = "token invalid at invite join: " + detail[:140]
                            self._burn_exit("dead_at_join")
                            warn("token invalid at invite join, benching exit", self.tag)
                            self.finish(out, "invalid", token, stage="done:invalid@join")
                            return
                        else:
                            detail = describe_response(jdetail) or jstatus
                            self.joined = f"join failed ({jstatus})"
                            self.note = (self.note + "; " if self.note else "") + f"join {jstatus}: {detail}"[:160]
                            warn(f"invite join failed ({jstatus}): {detail[:120]}", self.tag)
                self.finish(out, "valid", token, stage="done")
            elif status == "error":
                # never call an unreachable check dead or valid: hold in locked.txt so --recover can re-check it
                if token:
                    self.note = self.note or "check unreachable (proxy + direct); token held, not dead"
                    warn("token check unreachable, holding token for --recover", self.tag)
                else:
                    self.note = self.note or "finalize unreachable (login/check); held, not dead"
                    warn("finalize unreachable, holding slot for --recover", self.tag)
                self.finish(out, "locked" if token else "error", token, stage="done:unresolved")
            else:
                self.note = self.note or ("token invalid" if token else "register/login rejected")
                warn("account invalid" if token else "account not created (no token)", self.tag)
                if token and not self.stealth_info.get("smite"):
                    self._note_smite("dead_after_verify")
                self.finish(out, "invalid" if token else "error", token, stage="done:invalid")
        except ProviderError as exc:
            self.note = f"provider: {exc}"
            err(f"provider: {exc}", self.tag)
            self.proxy_ok = None
            self.finish(out, "error", stage="provider")
        except Exception as exc:
            if _is_network_error(exc):
                self.proxy_ok = False
                if _is_proxy_failure(exc):
                    self._note_exit_dead(f"crash@{stage}: {str(exc)[:80]}")
            line = traceback.format_exc(limit=2).strip().splitlines()[-1]
            self.note = f"crash@{stage}: {line}"
            err(f"crash: {line}", self.tag)
            if self.token:
                # a crash after a token exists is unresolved, not proof the token is dead
                self.finish(out, "locked", self.token, stage=f"crash:unresolved@{stage}")
            else:
                # crashed before any token existed: inconclusive, not a dead token
                self.finish(out, "error", stage=f"crash:{stage}")


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

BANNER = (
    "██████╗   ██████╗   ██████╗  ███╗   ███╗ ██████╗   ██████╗  ████████╗",
    "██╔══██╗ ██╔═══██╗ ██╔═══██╗ ████╗ ████║ ██╔══██╗ ██╔═══██╗ ╚══██╔══╝",
    "██║  ██║ ██║   ██║ ██║   ██║ ██╔████╔██║ ██████╔╝ ██║   ██║    ██║   ",
    "██║  ██║ ██║   ██║ ██║   ██║ ██║╚██╔╝██║ ██╔══██╗ ██║   ██║    ██║   ",
    "██████╔╝ ╚██████╔╝ ╚██████╔╝ ██║ ╚═╝ ██║ ██████╔╝ ╚██████╔╝    ██║   ",
    "╚═════╝   ╚═════╝   ╚═════╝  ╚═╝     ╚═╝ ╚═════╝   ╚═════╝     ╚═╝   ",
)

SOLID = set("█▀▄░")


def banner() -> list[str]:
    lines: list[str] = []
    for raw in BANNER:
        parts: list[str] = []
        current = ""
        buf = ""
        for ch in raw:
            colour = ""
            if ch != " ":
                colour = f"{BOLD}{DOOM}" if ch in SOLID else DOOM_SOFT
            if colour and colour != current and buf:
                parts.append(current + buf)
                buf = ""
            if colour:
                current = colour
            buf += ch
        if buf:
            parts.append(current + buf)
        lines.append("".join(parts) + RESET)
    return lines


class Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ok = 0
        self.locked = 0
        self.retry = 0
        self.fail = 0

    def bump(self, name: str, amount: int = 1) -> None:
        with self.lock:
            setattr(self, name, getattr(self, name) + amount)

    def snapshot(self) -> tuple[int, int, int, int]:
        with self.lock:
            return self.ok, self.locked, self.retry, self.fail


class CliOutput(Output):
    def __init__(self, stats: Stats) -> None:
        super().__init__()
        self.stats = stats

    def push(self, bucket: str, email: str, password: str, token: str = "") -> bool:
        written = super().push(bucket, email, password, token)
        norm = bucket if (bucket in self.files or bucket == "error") else "locked"
        if written:
            if norm == "valid":
                self.stats.bump("ok")
            elif norm == "locked":
                self.stats.bump("locked")
            else:
                self.stats.bump("fail")
        return written


def ask(prompt: str) -> str:
    sys.stdout.write(f"  {BOLD}{DOOM}{prompt}{RESET}")
    sys.stdout.flush()
    line = ""
    if sys.stdin is not None:
        try:
            line = sys.stdin.readline()
        except Exception:
            line = ""
    if not line and sys.stdin is None and os.name == "nt":
        # launched without a stdin pipe (pythonw / detached launcher): read the console directly
        try:
            with open("CONIN$", "r", encoding="utf-8", errors="replace") as con:
                line = con.readline()
        except Exception:
            line = ""
    if line == "":
        sys.stdout.write("\n")
        raise SystemExit(0)
    return line.strip()


def parse_count_input(raw: str, default: int) -> Optional[int]:
    """Parse the 'how many to generate' answer; None = invalid, '' = config default."""
    cleaned = raw.strip().lower().replace(",", "").replace("_", "")
    if cleaned == "":
        return max(0, int(default))
    if cleaned in ("0", "-1", "inf", "infinite", "unlimited", "endless", "∞", "none"):
        return 0
    if cleaned.isdigit():
        return int(cleaned)
    return None


def launch_forge(cfg: dict[str, Any], count: int, stats: Stats,
                 stop_event: threading.Event) -> list[threading.Thread]:
    global CFG, TELEMETRY
    CFG = dict(cfg)
    CFG["COUNT"] = count
    TELEMETRY = CFG["TELEMETRY_MODE"]
    if CFG.get("STEALTH", True):
        log(f"stealth on: one account per exit / {int(CFG.get('STEALTH_EXIT_COOLDOWN', 0) or 0)}s cooldown, "
            f"cold-exit wait {'on' if CFG.get('STEALTH_WAIT_FOR_EXIT', True) else 'off'}, "
            f"dwell {CFG.get('STEALTH_EMAIL_DELAY')}/{CFG.get('STEALTH_BOOT_DELAY')}/"
            f"{CFG.get('STEALTH_JOIN_DELAY')}s, presence {CFG.get('STEALTH_PRESENCE_SECONDS')}s, "
            f"join age {CFG.get('STEALTH_JOIN_AGE_MIN')}-{CFG.get('STEALTH_JOIN_AGE_MAX')}m "
            f"(humanize={'on' if CFG.get('HUMANIZE') else 'off'})",
            "info")
    else:
        log("stealth off: exits and identities are not isolated", "warn")
    refresh_web_env()
    out = CliOutput(stats)
    providers = build_providers(CFG)
    solver = build_solver(CFG)
    proxies = ProxyPool()
    if proxies and CFG.get("PROXY_CHECK", True):
        alive, total = check_proxy_pool(proxies)
        src_note = ""
        source_lines = int(getattr(proxies, "source_lines", total) or total)
        if source_lines != total:
            src_note = f"  {GREY}({source_lines} lines -> {total} sessions){RESET}"
        colour = GREEN if alive else YELLOW
        sys.stdout.write(f"  {colour}proxies alive {alive}/{total}{RESET}{src_note}\n")
        sys.stdout.flush()
        log(f"proxies alive {alive}/{total}", "ok" if alive else "warn")
        if not alive:
            log("no healthy proxies, continuing direct", "warn")
    prints = Fingerprints()
    fast = bool(CFG.get("FAST_MODE"))
    if fast:
        log(f"turbo on: zero pauses, solve slots auto-tuned to the solver cap "
            f"(max {int(CFG.get('CAPTCHA_CONCURRENCY', 50) or 50)} concurrent)", "info")
    counter = {"n": 0, "inflight": 0, "slots": 0}
    cv = threading.Condition()
    # only NoneCap solves pass through SOLVER_GATE; other solvers (anysolver/artix/none)
    # have no learned cap there, so the gate's initial limit must not throttle them
    uses_solver_gate = solver is None or isinstance(solver, NoneCapSolver)

    def admission_target() -> int:
        """How many accounts may be in flight: keeps the solver saturated, no more.

        With N solves running at once and ~2 solves per account, ~3N accounts in
        flight keeps the solve lane full without stacking long queues behind it.
        """
        ceiling = max(1, int(CFG.get("CONCURRENCY") or 1))
        if not uses_solver_gate:
            return ceiling
        try:
            limit = SOLVER_GATE.current_limit()
        except Exception:
            limit = 5
        return max(1, min(ceiling, max(2, 3 * limit + 2)))

    def worker(_wid: int) -> None:
        if fast:
            with cv:
                slot = counter["slots"]
                counter["slots"] += 1
            stagger = float(CFG.get("START_STAGGER_SECONDS", 0.25) or 0.0)
            delay = random.uniform(0.0, 0.15) + slot * stagger
        else:
            delay = random.uniform(0.2, max(0.4, CFG["CONCURRENCY"] * 1.2))
        if stop_event.wait(delay):
            return
        while not stop_event.is_set():
            with cv:
                while True:
                    if stop_event.is_set():
                        return
                    if count and counter["n"] >= count:
                        return
                    target = admission_target() if fast else max(1, int(CFG["CONCURRENCY"]))
                    if counter["inflight"] < target:
                        counter["n"] += 1
                        index = counter["n"]
                        counter["inflight"] += 1
                        break
                    cv.wait(0.25)
            try:
                GOVERNOR.wait()
                reserved = None
                reserve = getattr(proxies, "reserve_register", None)
                if callable(reserve) and CFG.get("STEALTH", True):
                    try:
                        reserved = reserve(stop_event=stop_event)
                    except TypeError:
                        reserved = reserve()
                    if reserved is None and stop_event.is_set():
                        return
                try:
                    account = Account(index, providers, solver, proxies, prints, proxy=reserved)
                    account.web = True
                    acct_tag = str(getattr(account, "tag", f"#{index}") or f"#{index}")
                    acct_geo = getattr(account, "geo", None)
                    emit("account_start", tag=acct_tag, index=index,
                         proxy=_mask_proxy(getattr(account, "proxy", None)),
                         country=str((acct_geo or {}).get("country_code") or "")
                         if isinstance(acct_geo, dict) else "",
                         username=str(getattr(account, "username", "") or ""))

                    def _run(acc=account) -> None:
                        try:
                            acc.run(out)
                        finally:
                            proxies.release(acc.proxy, ok=acc.proxy_ok)
                            emit("account_end", tag=acct_tag, index=index)

                    runner = threading.Thread(target=_run, daemon=True)
                    runner.start()
                    deadline = time.time() + CFG["ACCOUNT_TIMEOUT"]
                    while runner.is_alive() and time.time() < deadline and not stop_event.is_set():
                        runner.join(0.4)
                    if runner.is_alive():
                        stop_requested = stop_event.is_set() and time.time() < deadline
                        account.cancelled.set()
                        runner.join(2.0)
                        if stop_requested:
                            # Ctrl+C / stop: cancel quietly, never label a user stop as a timeout
                            dbg("stop requested: account cancelled", account.tag)
                        else:
                            warn(f"timed out after {CFG['ACCOUNT_TIMEOUT']}s", account.tag)
                            account.note = account.note or f"timed out after {CFG['ACCOUNT_TIMEOUT']}s; unresolved"
                            # timeout is inconclusive: hold in locked.txt (with any token) for --recover, never call it dead
                            account.finish(out, "locked" if account.token else "error", account.token,
                                           stage="timeout:unresolved")
                except Exception as exc:
                    if reserved and proxies is not None:
                        try:
                            proxies.release(reserved, ok=False)
                        except Exception:
                            pass
                    err(f"worker: {exc}", f"#{index}")
                    emit("account_end", tag=f"#{index}", index=index, error=str(exc)[:160])
                    stats.bump("fail")
            finally:
                with cv:
                    counter["inflight"] = max(0, counter["inflight"] - 1)
                    cv.notify_all()
            if not count or index < count:
                gap = (random.uniform(0.0, max(0.0, float(CFG.get("WORKER_GAP_SECONDS", 0.1) or 0.0)))
                       if fast else random.uniform(1.2, 3.0))
                if gap > 0 and stop_event.wait(gap):
                    return

    workers = max(1, int(CFG["CONCURRENCY"]))
    if count:
        workers = max(1, min(workers, count))
    threads = [threading.Thread(target=worker, args=(i,), daemon=True)
               for i in range(workers)]
    for thread in threads:
        thread.start()
    return threads


def consume_logs(stats: Stats) -> None:
    while True:
        try:
            _stamp, tag, _thread, msg = LOGQ.get_nowait()
        except queue.Empty:
            return
        if tag == "warn" and not str(msg).startswith("saved "):
            stats.bump("retry")


def progress_line(done: int, total: int, bar_w: int) -> str:
    if total > 0:
        ratio = min(1.0, done / total)
        filled = int(round(ratio * bar_w))
        bar = f"{DOOM}{'█' * filled}{DOOM_SOFT}{'░' * (bar_w - filled)}{RESET}"
        tail = (f"{BOLD}{DOOM}{int(round(ratio * 100)):3d}%{RESET}  "
                f"{DOOM}{done}/{total}{RESET}")
    else:
        segment = max(4, bar_w // 4)
        span = bar_w - segment
        phase = (time.time() * 0.55) % 2.0
        pos = int((1.0 - abs(phase - 1.0)) * span)
        bar = (f"{DOOM_SOFT}{'░' * pos}{DOOM}{'█' * segment}"
               f"{DOOM_SOFT}{'░' * (span - pos)}{RESET}")
        tail = f"{BOLD}{DOOM}{done}{RESET} {DOOM}generated{RESET}"
    return f"  {bar}  {tail}"


def stats_line(ok_n: int, locked_n: int, retry_n: int, fail_n: int) -> str:
    return (f"  {GREEN}✓ {ok_n} valid{RESET}"
            f"    {YELLOW}⊘ {locked_n} locked{RESET}"
            f"    {YELLOW}↻ {retry_n} retrying{RESET}"
            f"    {RED}✕ {fail_n} failed{RESET}")


def draw(bar: str, stats_text: str) -> None:
    sys.stdout.write("\r\x1b[2K" + bar + "\n\r\x1b[2K" + stats_text + "\x1b[1A\r")
    sys.stdout.flush()


def run_cli(count_override: Optional[int] = None, assume_yes: bool = False) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.stdout.write("\n")
    for line in banner():
        sys.stdout.write(f"  {line}\n")
    sys.stdout.write("\n")

    if not assume_yes:
        while True:
            answer = ask("have you set up config.json: y/n  ").lower()
            if answer in ("y", "yes"):
                break
            if answer in ("n", "no"):
                sys.stdout.write(f"  {DOOM}config.json is not set up, please set it up{RESET}\n")
                return
            sys.stdout.write(f"  {DOOM_SOFT}please answer y or n{RESET}\n")

    cfg = load_config(CONFIG_PATH)
    problems = config_report(cfg)
    if problems:
        for item in problems:
            sys.stdout.write(f"  {RED}✕ {item}{RESET}\n")
        sys.stdout.write(f"  {DOOM}config.json is not set up, please set it up{RESET}\n")
        return

    if count_override is not None:
        count = max(0, int(count_override))
        sys.stdout.write(f"  {DOOM_SOFT}generating {count if count else 'unlimited'} account(s)"
                         f"{RESET}\n")
    else:
        default_count = max(0, int(cfg.get("COUNT") or 0))
        while True:
            raw = ask(f"how many to generate [{default_count}]> ")
            parsed = parse_count_input(raw, default_count)
            if parsed is not None:
                count = parsed
                break
            sys.stdout.write(f"  {DOOM_SOFT}enter a number (0 = no limit, Enter = "
                             f"{default_count} from config.json COUNT){RESET}\n")

    sys.stdout.write("\n")
    stats = Stats()
    stop_event = threading.Event()
    try:
        threads = launch_forge(cfg, count, stats, stop_event)
    except KeyboardInterrupt:
        sys.stdout.write(f"\n  {DOOM_SOFT}stopped before start{RESET}\n")
        return
    except Exception as exc:
        sys.stdout.write(f"  {RED}✕ {exc}{RESET}\n")
        return

    width = shutil.get_terminal_size((100, 24))[0]
    bar_w = max(14, min(44, width - 34))

    def paint() -> None:
        consume_logs(stats)
        ok_n, locked_n, retry_n, fail_n = stats.snapshot()
        draw(progress_line(ok_n + locked_n + fail_n, count, bar_w),
             stats_line(ok_n, locked_n, retry_n, fail_n))

    started_at = time.time()
    interrupted = False
    try:
        while any(thread.is_alive() for thread in threads):
            paint()
            time.sleep(0.08)
    except KeyboardInterrupt:
        interrupted = True
        stop_event.set()
        for thread in threads:
            thread.join(timeout=1.5)
    paint()
    sys.stdout.write("\n\n")
    ok_n, locked_n, _retry_n, fail_n = stats.snapshot()
    done_n = ok_n + locked_n + fail_n
    elapsed = max(0.0, time.time() - started_at)
    rate = (done_n / elapsed * 60.0) if elapsed > 0 else 0.0
    stop_note = f"  {DOOM_SOFT}stopped early{RESET}" if interrupted else ""
    sys.stdout.write(f"  {BOLD}{DOOM}summary{RESET}  {done_n} account(s) in {elapsed:.1f}s "
                     f"({rate:.1f}/min)  {GREEN}✓ {ok_n} valid{RESET}  "
                     f"{YELLOW}⊘ {locked_n} locked{RESET}  {RED}✕ {fail_n} failed{RESET}{stop_note}\n")
    sys.stdout.flush()

    if not interrupted and CFG.get("STEALTH_DRAIN_PENDING", True) and load_join_queue():
        rel = os.path.relpath(join_queue_path(), HERE)
        sys.stdout.write(f"  {DOOM_SOFT}aged joins queued: draining when due "
                         f"(Ctrl+C leaves them in {rel}){RESET}\n\n")
        sys.stdout.flush()
        try:
            join_pending_accounts(workers=max(1, int(CFG.get("CONCURRENCY", 3))))
        except KeyboardInterrupt:
            sys.stdout.write(f"\n  {DOOM_SOFT}left queued in {rel} — run --join-pending later{RESET}\n\n")
            sys.stdout.flush()


# --------------------------------------------------------------------------- #
# token check / recovery
# --------------------------------------------------------------------------- #


def _account_replay(cls, index, providers, solver, proxies, prints, proxy=None):
    """Build a helper-command Account that replays a recorded identity.

    Real Account accepts replay=True (skips prints.pick() / ledger claim); test
    doubles and other callables without that keyword still get the plain call.
    """
    try:
        accepts = "replay" in inspect.signature(cls).parameters
    except (TypeError, ValueError):
        accepts = False
    if accepts:
        return cls(index, providers, solver, proxies, prints, proxy=proxy, replay=True)
    return cls(index, providers, solver, proxies, prints, proxy=proxy)


def recheck_accounts(source_key: str = "valid", workers: int = 4) -> int:
    """Re-verify tokens in output/<source_key>.txt.

    valid  -> valid stays, locked moves to locked.txt, dead moves to invalid.txt
    locked -> locked stays, live+verified moves to valid.txt, dead moves to invalid.txt
    """
    global CFG, TELEMETRY
    cfg = load_config(CONFIG_PATH)
    CFG = dict(cfg)
    TELEMETRY = CFG["TELEMETRY_MODE"]
    refresh_web_env()
    out = Output()
    src_key = source_key if source_key in out.files else "valid"
    src_path = out.files[src_key]
    title = "token check" if src_key == "valid" else "locked recovery"
    sys.stdout.write("\n")
    for line in banner():
        sys.stdout.write(f"  {line}\n")
    sys.stdout.write(f"\n  {BOLD}{DOOM}{title}{RESET}  "
                     f"{GREY}{os.path.relpath(src_path, HERE)}{RESET}\n\n")
    lines = read_lines(src_path)
    if not lines:
        sys.stdout.write(f"  {DOOM_SOFT}nothing to check{RESET}\n")
        return 0
    records_by_token, records_by_email = load_account_records(out.log_path)
    from concurrent.futures import ThreadPoolExecutor
    proxies = ProxyPool()
    if proxies and CFG.get("PROXY_CHECK", True):
        alive, total = check_proxy_pool(proxies)
        if alive:
            sys.stdout.write(f"  {DOOM}proxies alive {alive}/{total}{RESET}\n")
        else:
            sys.stdout.write(f"  {YELLOW}proxies alive 0/{total} (unreachable; direct fallback enabled){RESET}\n")
    if proxies:
        prewarm_geo(proxies)
    results = {k: 0 for k in out.files}
    results["error"] = 0
    kept: list[str] = []
    lock = threading.Lock()

    def handle(line: str) -> None:
        email, password, token = parse_account_line(line)
        rec: Optional[dict[str, Any]] = None
        if not token:
            if src_key == "locked":
                with lock:
                    kept.append(line)
                    results["locked"] += 1
                sys.stdout.write(f"  {YELLOW}⊘ locked {RESET}  {email or '(no email)'}  "
                                 f"{GREY}no token to test{RESET}\n")
                return
            status = "invalid"
        else:
            rec = records_by_token.get(token) or records_by_email.get(email.lower())
            country, timezone = record_country(rec)
            proxy = proxies.pick_for_geo(country, timezone) if proxies else None
            geo = proxies.geo.get(proxy) if (proxies and proxy) else None
            prof = footprint_for_record(rec, geo)
            sess = new_session(prof, proxy)
            status = "error"
            try:
                status, _ = check_token(token, sess, prof)
                if status == "error":
                    # proxy/dead gateway: confirm over direct egress with the exact same footprint
                    try:
                        direct = new_session(prof, None)
                        dstatus, _d = check_token(token, direct, prof)
                        if dstatus != "error":
                            status = dstatus
                    except Exception:
                        pass
            finally:
                if proxies:
                    proxies.release(proxy, ok=(status != "error"))
        if status == "invalid" and proxies and rec and CFG.get("STEALTH", True):
            # dead 401 on an account born on this exit: Discord disabled/suspended it,
            # so bench + smite the birth exit even though the forge run is long over
            smite_fn = getattr(proxies, "smite_masked", None)
            if callable(smite_fn):
                try:
                    smite_fn(str(rec.get("proxy") or ""), "dead 401 (suspended?)")
                except Exception:
                    pass
        with lock:
            results[status] = results.get(status, 0) + 1
            if status == "error" or status == src_key:
                kept.append(line)
                target = f"  {GREY}unreachable, kept{RESET}" if status == "error" else ""
            else:
                out.push(status, email, password, token)
                target = f"  {GREY}-> {status}.txt{RESET}"
        if status == "valid":
            colour, mark = GREEN, "✓"
        elif status == "locked":
            colour, mark = YELLOW, "⊘"
        elif status == "error":
            colour, mark = YELLOW, "?"
        else:
            colour, mark = RED, "✕"
        sys.stdout.write(f"  {colour}{mark} {status:<7}{RESET}  {email or token[:18]}{target}\n")
        sys.stdout.flush()

    pool_size = max(1, min(int(workers), len(lines)))
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        list(pool.map(handle, lines))
    atomic_write_lines(src_path, kept)
    sys.stdout.write("\n")
    extra = f"    {YELLOW}? {results['error']} unreachable (kept){RESET}" if results["error"] else ""
    sys.stdout.write(f"  {GREEN}✓ {results['valid']} valid{RESET}    "
                     f"{YELLOW}⊘ {results['locked']} locked{RESET}    "
                     f"{RED}✕ {results['invalid']} invalid{RESET}{extra}\n")
    sys.stdout.write(f"  {DOOM_SOFT}{src_key}.txt now holds {len(kept)} token(s){RESET}\n\n")
    sys.stdout.flush()
    return 0


def relogin_accounts(workers: int = 3, email: str = "", password: str = "") -> int:
    """Re-login accounts whose tokens in output/invalid.txt died.

    Looks up password + original exit country in output/accounts.jsonl, logs in
    from a matching exit when one is in rotation (authorizing the new-location
    mail when Discord demands it via the registered mailbox for that email),
    verifies the fresh token, and moves the account to valid.txt. Recovered
    emails are dropped from invalid.txt. Pass email (and optional password) to
    re-login one specific account even if it is not queued in invalid.txt.
    """
    global CFG, TELEMETRY
    cfg = load_config(CONFIG_PATH)
    CFG = dict(cfg)
    TELEMETRY = CFG["TELEMETRY_MODE"]
    refresh_web_env()
    out = Output()
    src_path = out.files["invalid"]
    sys.stdout.write("\n")
    for line in banner():
        sys.stdout.write(f"  {line}\n")
    sys.stdout.write(f"\n  {BOLD}{DOOM}token relogin{RESET}  "
                     f"{GREY}{os.path.relpath(src_path, HERE)}{RESET}\n\n")
    lines = read_lines(src_path)
    records_by_token, records_by_email = load_account_records(out.log_path)
    target = str(email or "").strip().lower()
    override_password = str(password or "")
    items: list[tuple[str, str, str, dict]] = []
    seen_emails: set[str] = set()
    for line in lines:
        line_email, line_password, token = parse_account_line(line)
        key = line_email.lower()
        if not line_email or not line_password or key in seen_emails:
            continue
        if target and key != target:
            continue
        rec = records_by_email.get(key)
        if not rec:
            continue
        seen_emails.add(key)
        items.append((line_email, override_password or line_password, token, rec))
    if target and target not in seen_emails:
        # relogin a single registered account even when it is not queued in invalid.txt
        rec = records_by_email.get(target) or {}
        pw = override_password or str(rec.get("password") or "")
        token = ""
        for line in lines:
            line_email, line_password, line_token = parse_account_line(line)
            if line_email.lower() == target and line_password:
                pw = pw or line_password
                token = line_token
        if not pw:
            sys.stdout.write(f"  {RED}✕ no password for {target}: pass one or forge the account first{RESET}\n\n")
            return 1
        items.append((str(rec.get("email") or target), pw, token, rec))
        sys.stdout.write(f"  {GREY}single account: {target}{RESET}\n")
    if not items:
        sys.stdout.write(f"  {DOOM_SOFT}no dead accounts to re-login{RESET}\n")
        return 0
    try:
        providers = build_providers(cfg)
    except ProviderError:
        providers = []
    solver = build_solver(cfg)
    proxies = ProxyPool()
    if proxies and CFG.get("PROXY_CHECK", True):
        alive, total = check_proxy_pool(proxies)
        if alive:
            sys.stdout.write(f"  {DOOM}proxies alive {alive}/{total}{RESET}\n")
        else:
            sys.stdout.write(f"  {YELLOW}proxies alive 0/{total} (unreachable; logins go direct with local geo){RESET}\n")
    if proxies:
        prewarm_geo(proxies)
    prints = Fingerprints()
    results = {"valid": 0, "locked": 0, "invalid": 0, "error": 0}
    moved: set[str] = set()
    lock = threading.Lock()

    def handle(item: tuple[str, str, str, dict]) -> None:
        email, password, _old_token, rec = item
        country, timezone = record_country(rec)
        proxy = proxies.pick_for_geo(country, timezone) if proxies else None
        geo = proxies.geo.get(proxy) if (proxies and proxy) else None
        prof = footprint_for_record(rec, geo)
        acc = _account_replay(Account, 1, providers, solver, proxies, prints, proxy=proxy)
        # log back in with the identity the account was registered on: Discord binds
        # the web session to UA/TLS/fingerprint, a fresh profile trips login challenges
        acc.profile = prof
        acc.user_agent = prof.user_agent
        acc.fingerprint = str(rec.get("fingerprint") or prof.preset_fingerprint or "")
        acc.installation = str(rec.get("installation") or prof.preset_installation or "")
        acc.box = mailbox_for_account(
            email, fallback_provider=str(rec.get("provider") or cfg.get("MAIL_PROVIDER") or "tempmail"))
        acc.password = password
        if rec.get("username"):
            acc.username = str(rec["username"])
        status = "error"
        suspended = False
        try:
            if CFG.get("WARMUP_REGISTER", True):
                acc.warmup()
            else:
                acc.session = new_session(acc.profile, acc.proxy)
            if acc.cancelled.is_set():
                return
            state, tok = acc.login()
            if state == "ok" and tok:
                acc.token = tok
                status, me = check_token_confirmed(tok, acc.session, acc.profile, acc.fingerprint,
                                                   retries=2, direct_fallback=True)
                if status == "valid":
                    acc.discord_id = str(me.get("id") or rec.get("discord_id") or "")
                    acc.note = acc.note or "relogin ok"
                    acc.finish(out, "valid", tok, stage="relogin")
                    with lock:
                        moved.add(email.lower())
                elif status == "locked":
                    acc.note = acc.note or "token locked/unverified"
                    acc.finish(out, "locked", tok, stage="relogin:locked")
                    with lock:
                        moved.add(email.lower())
                elif status == "error":
                    # fresh token exists but could not be confirmed: hold it in locked.txt for --recover
                    acc.note = acc.note or "fresh token check unreachable; held in locked.txt, not dead"
                    acc.finish(out, "locked", tok, stage="relogin:unresolved")
                    with lock:
                        moved.add(email.lower())
                else:
                    suspended = suspension_mail_seen(email)
                    if suspended:
                        acc.note = "suspended: Discord suspension mail received"
                    else:
                        acc.note = acc.note or "fresh token invalid"
            elif state == "locked":
                if suspension_mail_seen(email):
                    # suspended accounts are dead, not phone-gated: drop from invalid queue
                    suspended = True
                    status = "invalid"
                    acc.note = "suspended: Discord suspension mail received"
                    acc.finish(out, "invalid", _old_token, stage="relogin:suspended")
                    with lock:
                        moved.add(email.lower())
                else:
                    status = "locked"
                    acc.note = acc.note or "account locked/disabled"
                    acc.finish(out, "locked", "", stage="relogin:locked")
                    with lock:
                        moved.add(email.lower())
            elif state == "error":
                status = "error"
                acc.note = acc.note or "login inconclusive (network/captcha/location); left in invalid.txt"
            else:
                status = "invalid"
                if suspension_mail_seen(email):
                    suspended = True
                    acc.note = "suspended: Discord suspension mail received"
                else:
                    acc.note = acc.note or f"login {state}"
        except Exception:
            status = "error"
            line = traceback.format_exc(limit=2).strip().splitlines()[-1]
            acc.note = f"crash: {line}"
        finally:
            if proxies:
                proxies.release(proxy, ok=(status != "error"))
        if status == "invalid" and proxies and CFG.get("STEALTH", True):
            smite_fn = getattr(proxies, "smite_masked", None)
            if callable(smite_fn):
                try:
                    smite_fn(str(rec.get("proxy") or ""),
                             "suspended mail" if suspended else "dead 401")
                except Exception:
                    pass
        with lock:
            results[status if status in results else "error"] += 1
        if status == "valid":
            colour, mark = GREEN, "✓"
        elif status == "locked":
            colour, mark = YELLOW, "⊘"
        elif status == "error":
            colour, mark = YELLOW, "?"
        else:
            colour, mark = RED, "✕"
        note = f"  {GREY}{acc.note[:80]}{RESET}" if acc.note else ""
        sys.stdout.write(f"  {colour}{mark} {status:<7}{RESET}  {email}{note}\n")
        sys.stdout.flush()

    from concurrent.futures import ThreadPoolExecutor
    pool_size = max(1, min(int(workers), len(items)))
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        list(pool.map(handle, items))
    if moved:
        kept = [l for l in read_lines(src_path)
                if parse_account_line(l)[0].lower() not in moved]
        atomic_write_lines(src_path, kept)
    sys.stdout.write("\n")
    extra = f"    {YELLOW}? {results['error']} inconclusive (kept){RESET}" if results["error"] else ""
    sys.stdout.write(f"  {GREEN}✓ {results['valid']} valid{RESET}    "
                     f"{YELLOW}⊘ {results['locked']} locked{RESET}    "
                     f"{RED}✕ {results['invalid']} still dead{RESET}{extra}\n")
    sys.stdout.write(f"  {DOOM_SOFT}valid.txt now holds "
                     f"{len(read_lines(out.files['valid']))} token(s){RESET}\n\n")
    sys.stdout.flush()
    return 0


def join_accounts(invite: str, workers: int = 4) -> int:
    """Make every token in output/valid.txt join a Discord server invite."""
    global CFG, TELEMETRY
    cfg = load_config(CONFIG_PATH)
    CFG = dict(cfg)
    TELEMETRY = CFG["TELEMETRY_MODE"]
    refresh_web_env()
    out = Output()
    src_path = out.files["valid"]
    sys.stdout.write("\n")
    for line in banner():
        sys.stdout.write(f"  {line}\n")
    sys.stdout.write(f"\n  {BOLD}{DOOM}invite join{RESET}  "
                     f"{GREY}{invite}  ->  {os.path.relpath(src_path, HERE)}{RESET}\n\n")
    code = parse_invite_code(invite)
    if not code:
        sys.stdout.write(f"  {RED}✕ invalid invite link: {invite}{RESET}\n\n")
        return 1
    lines = read_lines(src_path)
    if not lines:
        sys.stdout.write(f"  {DOOM_SOFT}no valid tokens to join with{RESET}\n")
        return 0
    records_by_token, records_by_email = load_account_records(out.log_path)
    from concurrent.futures import ThreadPoolExecutor
    proxies = ProxyPool()
    if proxies and CFG.get("PROXY_CHECK", True):
        alive, total = check_proxy_pool(proxies)
        if alive:
            sys.stdout.write(f"  {DOOM}proxies alive {alive}/{total}{RESET}\n")
        else:
            sys.stdout.write(f"  {YELLOW}proxies alive 0/{total} (unreachable; direct fallback enabled){RESET}\n")
    if proxies:
        prewarm_geo(proxies)
    solver = build_solver(cfg)
    prints = Fingerprints()
    results = {"joined": 0, "already": 0, "bad_invite": 0, "locked": 0,
               "invalid": 0, "failed": 0, "error": 0}
    moved: set[str] = set()
    lock = threading.Lock()

    def handle(line: str) -> None:
        email, _password, token = parse_account_line(line)
        if not token:
            with lock:
                results["failed"] += 1
            sys.stdout.write(f"  {RED}✕ failed   {RESET}  {email or '(no email)'}  {GREY}-> no token in line{RESET}\n")
            sys.stdout.flush()
            return
        rec = records_by_token.get(token) or records_by_email.get(email.lower())
        country, timezone = record_country(rec)
        proxy = proxies.pick_for_geo(country, timezone) if proxies else None
        geo = proxies.geo.get(proxy) if (proxies and proxy) else None
        prof = footprint_for_record(rec, geo)
        acc = _account_replay(Account, 1, [], solver, proxies, prints, proxy=proxy)
        acc.profile = prof
        acc.user_agent = prof.user_agent
        acc.fingerprint = str((rec or {}).get("fingerprint") or prof.preset_fingerprint or "")
        acc.installation = str((rec or {}).get("installation") or prof.preset_installation or "")
        acc.token = token
        acc.session = new_session(prof, proxy)
        status, detail = "error", {}
        try:
            status, detail = acc.join_invite(invite)
        except Exception as exc:
            status = "error"
            detail = {"message": f"{type(exc).__name__}: {exc}"}
        finally:
            if proxies:
                proxies.release(proxy, ok=(status != "error"))
        with lock:
            results[status if status in results else "error"] += 1
        if status in ("locked", "invalid") and email:
            # the token was in valid.txt but is gated/dead: re-bucket it so valid.txt stays honest
            out.push(status, email, _password, token)
            with lock:
                moved.add(email.lower())
        guild_name = str(detail.get("guild_name") or detail.get("guild_id") or "")
        reason = describe_response(detail) or str(detail.get("message") or "")
        if status == "joined":
            colour, mark, tail = GREEN, "✓", f"-> joined {guild_name}".strip()
        elif status == "already":
            colour, mark, tail = DOOM, "•", f"-> already in {guild_name}".strip()
        elif status == "locked":
            colour, mark, tail = YELLOW, "⊘", f"-> verify-gated: {reason[:100]}  => locked.txt"
        elif status == "invalid":
            colour, mark, tail = RED, "✕", "-> token dead (401)  => invalid.txt"
        elif status == "bad_invite":
            colour, mark, tail = RED, "✕", f"-> bad invite: {reason[:100]}"
        elif status == "failed":
            colour, mark, tail = RED, "✕", f"-> failed: {reason[:100]}"
        else:
            colour, mark, tail = YELLOW, "?", f"-> error: {reason[:100]}"
        sys.stdout.write(f"  {colour}{mark} {status:<9}{RESET}  {email or token[:18]}  {GREY}{tail}{RESET}\n")
        sys.stdout.flush()

    pool_size = max(1, min(int(workers), len(lines)))
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        list(pool.map(handle, lines))
    if moved:
        kept = [l for l in read_lines(src_path)
                if parse_account_line(l)[0].lower() not in moved]
        atomic_write_lines(src_path, kept)
    sys.stdout.write("\n")
    extra = f"    {YELLOW}? {results['error']} error{RESET}" if results["error"] else ""
    moved_note = f"  {DOOM_SOFT}({len(moved)} moved out of valid.txt){RESET}" if moved else ""
    sys.stdout.write(f"  {GREEN}✓ {results['joined']} joined{RESET}    "
                     f"{DOOM}• {results['already']} already in{RESET}    "
                     f"{YELLOW}⊘ {results['locked']} gated (verify required){RESET}    "
                     f"{RED}✕ {results['invalid']} dead tokens{RESET}    "
                     f"{RED}✕ {results['failed'] + results['bad_invite']} failed{RESET}{extra}"
                     f"{moved_note}\n\n")
    sys.stdout.flush()
    return 0


def join_pending_accounts(workers: int = 4) -> int:
    """Join aged accounts whose deferred invite join is due (input/join_queue.json).

    Accounts queued by STEALTH_JOIN_AGE_MIN/MAX are picked up once their delay has
    elapsed: gateway idle presence, then invite join with their original footprint.
    Locked/invalid tokens are re-bucketed out of valid.txt like --join does.
    """
    global CFG, TELEMETRY
    cfg = load_config(CONFIG_PATH)
    CFG = dict(cfg)
    TELEMETRY = CFG["TELEMETRY_MODE"]
    refresh_web_env()
    out = Output()
    sys.stdout.write("\n")
    for line in banner():
        sys.stdout.write(f"  {line}\n")
    sys.stdout.write(f"\n  {BOLD}{DOOM}aged join queue{RESET}  "
                     f"{GREY}{os.path.relpath(join_queue_path(), HERE)}{RESET}\n\n")
    if not load_join_queue():
        sys.stdout.write(f"  {DOOM_SOFT}no deferred joins queued{RESET}\n\n")
        return 0
    from concurrent.futures import ThreadPoolExecutor
    proxies = ProxyPool()
    if proxies and CFG.get("PROXY_CHECK", True):
        alive, total = check_proxy_pool(proxies)
        if alive:
            sys.stdout.write(f"  {DOOM}proxies alive {alive}/{total}{RESET}\n")
        else:
            sys.stdout.write(f"  {YELLOW}proxies alive 0/{total} (unreachable; direct fallback enabled){RESET}\n")
    if proxies:
        prewarm_geo(proxies)
    solver = build_solver(cfg)
    prints = Fingerprints()
    results = {"joined": 0, "already": 0, "locked": 0, "invalid": 0,
               "failed": 0, "error": 0}
    moved: set[str] = set()
    lock = threading.Lock()
    announced = 0.0

    def handle(entry: dict[str, Any]) -> tuple[str, str]:
        email = str(entry.get("email") or "")
        password = str(entry.get("password") or "")
        token = str(entry.get("token") or "")
        invite = str(entry.get("invite") or CFG.get("AUTO_JOIN_INVITE") or "")
        status, detail = "failed", {}
        if token and parse_invite_code(invite):
            records_by_token, records_by_email = load_account_records(out.log_path)
            rec = records_by_token.get(token) or records_by_email.get(email.lower())
            country, timezone = record_country(rec)
            proxy = proxies.pick_for_geo(country, timezone) if proxies else None
            geo = proxies.geo.get(proxy) if (proxies and proxy) else None
            prof = footprint_for_record(rec, geo)
            acc = _account_replay(Account, 1, [], solver, proxies, prints, proxy=proxy)
            acc.profile = prof
            acc.user_agent = prof.user_agent
            acc.fingerprint = str((rec or {}).get("fingerprint") or prof.preset_fingerprint or "")
            acc.installation = str((rec or {}).get("installation") or prof.preset_installation or "")
            acc.token = token
            acc.session = new_session(prof, proxy)
            try:
                presence = getattr(acc, "_stealth_presence", None)
                if callable(presence):
                    presence()
                status, detail = acc.join_invite(invite)
            except Exception as exc:
                status, detail = "error", {"message": f"{type(exc).__name__}: {exc}"}
            finally:
                if proxies:
                    proxies.release(proxy, ok=(status != "error"))
        with lock:
            results[status if status in results else "error"] += 1
        if status in ("locked", "invalid") and email:
            # the token was in valid.txt but is gated/dead: re-bucket it so valid.txt stays honest
            out.push(status, email, password, token)
            with lock:
                moved.add(email.lower())
        guild_name = str(detail.get("guild_name") or detail.get("guild_id") or "")
        reason = describe_response(detail) or str(detail.get("message") or "")
        if status == "joined":
            colour, mark, tail = GREEN, "✓", f"-> joined {guild_name}".strip()
        elif status == "already":
            colour, mark, tail = DOOM, "•", f"-> already in {guild_name}".strip()
        elif status == "locked":
            colour, mark, tail = YELLOW, "⊘", f"-> verify-gated: {reason[:100]}  => locked.txt"
        elif status == "invalid":
            colour, mark, tail = RED, "✕", "-> token dead (401)  => invalid.txt"
        elif status == "bad_invite":
            colour, mark, tail = RED, "✕", f"-> bad invite: {reason[:100]}"
        elif status == "failed":
            colour, mark, tail = RED, "✕", f"-> failed: {reason[:100]}"
        else:
            colour, mark, tail = YELLOW, "?", f"-> error: {reason[:100]}"
        sys.stdout.write(f"  {colour}{mark} {status:<9}{RESET}  {email or token[:18]}  {GREY}{tail}{RESET}\n")
        sys.stdout.flush()
        return token, status

    attempted: set[str] = set()
    while True:
        items = load_join_queue()
        pending = [it for it in items if str(it.get("token") or "") not in attempted]
        if not pending:
            break
        now = time.time()
        due = [it for it in pending if float(it.get("due_at") or 0) <= now]
        if not due:
            wait = max(0.0, min(float(it.get("due_at") or 0) for it in pending) - now)
            if not announced or time.time() - announced > 60.0:
                announced = time.time()
                sys.stdout.write(f"  {DOOM_SOFT}queue: {len(pending)} aged account(s) pending, next join in "
                                 f"{max(1, int(math.ceil(wait / 60.0)))}m{RESET}\n")
                sys.stdout.flush()
            time.sleep(min(5.0, max(0.5, wait)))
            continue
        announced = 0.0
        pool_size = max(1, min(int(workers), len(due)))
        with ThreadPoolExecutor(max_workers=pool_size) as pool:
            outcomes = list(pool.map(handle, due))
        for token_done, status_done in outcomes:
            attempted.add(token_done)
            with _JOIN_QUEUE_LOCK:
                kept: list[dict[str, Any]] = []
                for it in load_join_queue():
                    if str(it.get("token") or "") != token_done:
                        kept.append(it)
                    elif status_done == "error":
                        attempts = int(it.get("attempts") or 0) + 1
                        if attempts < 3:
                            kept.append(dict(it, attempts=attempts,
                                             due_at=round(time.time() + 600.0, 1)))
                save_join_queue(kept)
    if moved:
        src_path = out.files["valid"]
        kept_lines = [l for l in read_lines(src_path)
                      if parse_account_line(l)[0].lower() not in moved]
        atomic_write_lines(src_path, kept_lines)
    sys.stdout.write("\n")
    extra = f"    {YELLOW}? {results['error']} error{RESET}" if results["error"] else ""
    sys.stdout.write(f"  {GREEN}✓ {results['joined']} joined{RESET}    "
                     f"{DOOM}• {results['already']} already in{RESET}    "
                     f"{YELLOW}⊘ {results['locked']} gated (verify required){RESET}    "
                     f"{RED}✕ {results['invalid']} dead tokens{RESET}    "
                     f"{RED}✕ {results['failed']} failed{RESET}{extra}\n\n")
    sys.stdout.flush()
    return 0


def phone_verify_accounts(workers: int = 3) -> int:
    """Phone-verify gated tokens in output/locked.txt and move cleared ones to valid.txt.

    When locked.txt is empty, gated tokens are pulled from accounts.jsonl instead (latest
    record per email with bucket == 'locked').  Uses the PHONE_PROVIDER number panel.
    """
    global CFG, TELEMETRY
    cfg = load_config(CONFIG_PATH)
    CFG = dict(cfg)
    TELEMETRY = CFG["TELEMETRY_MODE"]
    refresh_web_env()
    out = Output()
    src_path = out.files["locked"]
    sys.stdout.write("\n")
    for line in banner():
        sys.stdout.write(f"  {line}\n")
    sys.stdout.write(f"\n  {BOLD}{DOOM}phone verification{RESET}  "
                     f"{GREY}{os.path.relpath(src_path, HERE)}{RESET}\n\n")
    provider = build_phone_provider(cfg)
    if provider is None:
        sys.stdout.write(f"  {YELLOW}no phone provider configured "
                         f"(PHONE_PROVIDER={cfg.get('PHONE_PROVIDER')}; add its API key or set none){RESET}\n\n")
        return 1
    lines = read_lines(src_path)
    records_by_token, records_by_email = load_account_records(out.log_path)
    items: list[tuple[str, str, str, dict]] = []
    seen_tokens: set[str] = set()
    for line in lines:
        email, password, token = parse_account_line(line)
        if not token or token in seen_tokens:
            continue
        rec = records_by_token.get(token) or records_by_email.get(email.lower()) or {}
        seen_tokens.add(token)
        items.append((email or str(rec.get("email") or ""),
                      password or str(rec.get("password") or ""), token, rec))
    from_records = False
    if not items:
        # locked.txt is empty (e.g. cleared buckets): fall back to gated records in accounts.jsonl
        from_records = True
        latest: dict[str, dict] = {}
        for token, rec in records_by_token.items():
            if token and rec.get("bucket") == "locked":
                key = str(rec.get("email") or "").lower()
                prev = latest.get(key)
                if prev is None or str(rec.get("ts") or "") >= str(prev.get("ts") or ""):
                    latest[key] = rec
        for rec in latest.values():
            token = str(rec.get("token") or "")
            if token and token not in seen_tokens:
                seen_tokens.add(token)
                items.append((str(rec.get("email") or ""), str(rec.get("password") or ""), token, rec))
    if not items:
        sys.stdout.write(f"  {DOOM_SOFT}no locked tokens to phone-verify{RESET}\n")
        return 0
    if from_records:
        sys.stdout.write(f"  {GREY}locked.txt empty — using {len(items)} gated record(s) "
                         f"from accounts.jsonl{RESET}\n")
    solver = build_solver(cfg)
    proxies = ProxyPool()
    if proxies and CFG.get("PROXY_CHECK", True):
        alive, total = check_proxy_pool(proxies)
        if alive:
            sys.stdout.write(f"  {DOOM}proxies alive {alive}/{total}{RESET}\n")
        else:
            sys.stdout.write(f"  {YELLOW}proxies alive 0/{total} (unreachable; direct fallback enabled){RESET}\n")
    if proxies:
        prewarm_geo(proxies)
    prints = Fingerprints()
    results = {"verified": 0, "locked": 0, "invalid": 0, "error": 0}
    moved: set[str] = set()
    lock = threading.Lock()

    def handle(item: tuple[str, str, str, dict]) -> None:
        email, password, token, rec = item
        country, timezone = record_country(rec)
        proxy = proxies.pick_for_geo(country, timezone) if proxies else None
        geo = proxies.geo.get(proxy) if (proxies and proxy) else None
        prof = footprint_for_record(rec, geo)
        acc = _account_replay(Account, 1, [], solver, proxies, prints, proxy=proxy)
        acc.profile = prof
        acc.user_agent = prof.user_agent
        acc.fingerprint = str(rec.get("fingerprint") or prof.preset_fingerprint or "")
        acc.installation = str(rec.get("installation") or prof.preset_installation or "")
        acc.token = token
        acc.password = password or str(rec.get("password") or "")
        acc.box = mailbox_for_account(email or str(rec.get("email") or ""), fallback_provider="")
        if rec.get("username"):
            acc.username = str(rec["username"])
        if rec.get("discord_id"):
            acc.discord_id = str(rec["discord_id"])
        acc.session = new_session(prof, proxy)
        status = "error"
        try:
            pstatus, pdetail = acc.phone_verify(provider)
            if pstatus == "verified":
                tok_status, me = acc.token_status_confirmed(token)
                if tok_status == "valid":
                    acc.discord_id = str(me.get("id") or acc.discord_id)
                    invite = str(CFG.get("AUTO_JOIN_INVITE") or "").strip()
                    if invite:
                        jstatus, jdetail = acc.join_invite(invite)
                        guild_name = str(jdetail.get("guild_name") or jdetail.get("guild_id") or "")
                        if jstatus == "joined":
                            acc.joined = f"joined {guild_name}".strip()
                        elif jstatus == "already":
                            acc.joined = f"already in {guild_name}".strip()
                        else:
                            acc.joined = f"join failed ({jstatus})"
                    acc.finish(out, "valid", token, stage="phone")
                    status = "verified"
                elif tok_status == "invalid":
                    acc.note = "token invalid after phone verify"
                    acc.finish(out, "invalid", token, stage="phone:invalid")
                    status = "invalid"
                else:
                    acc.note = f"phone verified but token check {tok_status}"
                    status = "error"
            elif pstatus == "invalid":
                acc.note = "token dead: " + (describe_response(pdetail) or "401")
                acc.finish(out, "invalid", token, stage="phone:invalid")
                status = "invalid"
            elif pstatus == "not_needed":
                acc.note = "gate already open (run --recover to move it)"
                status = "locked"
            elif pstatus in ("error", "unsupported", "cancelled"):
                acc.note = f"phone {pstatus}: {describe_response(pdetail)}".strip()
                status = "error"
            else:
                acc.note = f"phone {pstatus}: {describe_response(pdetail)}".strip()
                status = "locked"
        except Exception:
            status = "error"
            line = traceback.format_exc(limit=2).strip().splitlines()[-1]
            acc.note = f"crash: {line}"
        finally:
            if proxies:
                proxies.release(proxy, ok=(status != "error"))
        with lock:
            results[status if status in results else "error"] += 1
            if status in ("verified", "invalid") and email:
                moved.add(email.lower())
        if status == "verified":
            colour, mark, tail = GREEN, "✓", f"-> valid.txt  {acc.joined}".strip()
        elif status == "locked":
            colour, mark, tail = YELLOW, "⊘", "-> still locked"
        elif status == "invalid":
            colour, mark, tail = RED, "✕", "-> invalid.txt"
        else:
            colour, mark, tail = YELLOW, "?", "-> error"
        note = f"  {GREY}{acc.note[:90]}{RESET}" if acc.note else ""
        sys.stdout.write(f"  {colour}{mark} {status:<8}{RESET}  {email or token[:18]}  {GREY}{tail}{RESET}{note}\n")
        sys.stdout.flush()

    from concurrent.futures import ThreadPoolExecutor
    pool_size = max(1, min(int(workers), len(items)))
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        list(pool.map(handle, items))
    if moved:
        kept = [l for l in read_lines(src_path)
                if parse_account_line(l)[0].lower() not in moved]
        atomic_write_lines(src_path, kept)
    sys.stdout.write("\n")
    extra = f"    {YELLOW}? {results['error']} error{RESET}" if results["error"] else ""
    sys.stdout.write(f"  {GREEN}✓ {results['verified']} verified{RESET}    "
                     f"{YELLOW}⊘ {results['locked']} still locked{RESET}    "
                     f"{RED}✕ {results['invalid']} dead{RESET}{extra}\n")
    sys.stdout.write(f"  {DOOM_SOFT}valid.txt now holds "
                     f"{len(read_lines(out.files['valid']))} token(s){RESET}\n\n")
    sys.stdout.flush()
    return 0


# --------------------------------------------------------------------------- #
# offline status dashboard
# --------------------------------------------------------------------------- #


def status_snapshot(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Offline snapshot of buckets, records, queue, proxies, ledger and config."""
    cfg = cfg if cfg is not None else load_config(CONFIG_PATH)
    buckets: dict[str, int] = {}
    for bucket in ("valid", "locked", "invalid"):
        buckets[bucket] = len(read_lines(os.path.join(OUTPUT_DIR, f"{bucket}.txt")))

    record_buckets = {"valid": 0, "locked": 0, "invalid": 0, "error": 0}
    latest: dict[str, str] = {}
    stages: dict[str, int] = {}
    recent: list[dict[str, Any]] = []
    records = 0
    for line in read_lines(os.path.join(OUTPUT_DIR, "accounts.jsonl")):
        try:
            rec = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        records += 1
        bucket = str(rec.get("bucket") or "error")
        # tokenless 'invalid' rows are historical error rows, not dead tokens
        if bucket == "invalid" and not str(rec.get("token") or "").strip():
            bucket = "error"
        if bucket not in record_buckets:
            bucket = "error"
        record_buckets[bucket] += 1
        stage = str(rec.get("stage") or "-")
        stages[stage] = stages.get(stage, 0) + 1
        email = str(rec.get("email") or "").lower()
        key = email or str(rec.get("token") or "") or f"row-{records}"
        latest[key] = bucket
        recent.append({"ts": str(rec.get("ts") or ""), "bucket": bucket, "stage": stage,
                       "email": email, "note": str(rec.get("note") or "")})
    latest_buckets = {k: list(latest.values()).count(k) for k in record_buckets}

    queue = load_join_queue()
    now = time.time()
    due = [float(it.get("due_at") or 0) for it in queue]
    join_queue = {"pending": len(queue), "due": sum(1 for d in due if d <= now),
                  "next_in": round(max(0.0, min(due) - now), 1) if due else 0.0}

    ledger: dict[str, int] = {}
    try:
        with open(os.path.join(INPUT_DIR, "stealth_state.json"), "r", encoding="utf-8") as fh:
            blob = json.load(fh)
        used = blob.get("used") if isinstance(blob, dict) else {}
        if isinstance(used, dict):
            ledger = {str(k): len(v) for k, v in used.items() if isinstance(v, list)}
    except Exception:
        ledger = {}

    proxies: dict[str, Any] = {"lines": 0, "sessions": 0, "alive": 0, "dead": 0,
                               "smited": 0, "hot": 0, "direct_only": False}
    try:
        pool = ProxyPool()
        proxies = {
            "lines": int(getattr(pool, "source_lines", 0) or 0),
            "sessions": len(pool),
            "alive": len(pool.healthy),
            "dead": sum(1 for st in pool.stats.values() if st.get("dead")),
            "smited": sum(1 for p in pool.raw if pool.exit_smite_seconds(p) > 0),
            "hot": sum(1 for p in pool.raw if pool.exit_hot_seconds(p) > 0),
            "direct_only": bool(pool.direct_only),
        }
    except Exception:
        pass

    settings = {
        "provider": str(cfg.get("MAIL_PROVIDER") or ""),
        "solver": str(cfg.get("CAPTCHA_SOLVER") or ""),
        "count": int(cfg.get("COUNT") or 0),
        "concurrency": int(cfg.get("CONCURRENCY") or 0),
        "fast": bool(cfg.get("FAST_MODE")),
        "stealth": bool(cfg.get("STEALTH")),
        "humanize": bool(cfg.get("HUMANIZE")),
        "phone_verify": bool(cfg.get("PHONE_VERIFY")),
        "phone_provider": str(cfg.get("PHONE_PROVIDER") or ""),
        "auto_join": parse_invite_code(cfg.get("AUTO_JOIN_INVITE") or ""),
    }
    try:
        mboxes = load_custom_mailboxes()
        mailboxes = {"registered": len(mboxes),
                     "forge_pool": sum(1 for e in mboxes if e.get("use_for_forge") and not e.get("used"))}
    except Exception:
        mailboxes = {"registered": 0, "forge_pool": 0}
    return {"buckets": buckets, "records": records, "record_buckets": record_buckets,
            "latest_buckets": latest_buckets, "stages": stages, "recent": recent[-8:],
            "join_queue": join_queue, "ledger": ledger, "proxies": proxies,
            "mailboxes": mailboxes, "config": settings, "problems": config_report(cfg)}


def show_status() -> int:
    cfg = load_config(CONFIG_PATH)
    snap = status_snapshot(cfg)
    w = sys.stdout.write
    w("\n")
    for line in banner():
        w(f"  {line}\n")
    w(f"\n  {BOLD}{DOOM}status{RESET}  {GREY}doombot {VERSION}{RESET}\n\n")
    b = snap["buckets"]
    w(f"  {BOLD}buckets{RESET}   {GREEN}valid {b['valid']}{RESET}   "
      f"{YELLOW}locked {b['locked']}{RESET}   {RED}invalid {b['invalid']}{RESET}   "
      f"{GREY}output/*.txt{RESET}\n")
    rb, lb = snap["record_buckets"], snap["latest_buckets"]
    w(f"  {BOLD}accounts{RESET}  {snap['records']} row(s)  {GREY}all:{RESET} valid {rb['valid']} "
      f"locked {rb['locked']} invalid {rb['invalid']} error {rb['error']}  "
      f"{GREY}latest/account:{RESET} valid {lb['valid']} locked {lb['locked']} "
      f"invalid {lb['invalid']} error {lb['error']}\n")
    top_stages = sorted(snap["stages"].items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    if top_stages:
        w(f"  {BOLD}stages{RESET}    " + "  ".join(f"{k}={v}" for k, v in top_stages) + "\n")
    p = snap["proxies"]
    if p["sessions"]:
        mode = f"  {YELLOW}direct only{RESET}" if p["direct_only"] else ""
        w(f"  {BOLD}proxies{RESET}   {p['alive']}/{p['sessions']} alive  {GREY}({p['lines']} line(s), "
          f"{p['dead']} dead, {p['smited']} smited, {p['hot']} hot){RESET}{mode}\n")
    else:
        w(f"  {BOLD}proxies{RESET}   none configured  {GREY}(input/proxies.txt){RESET}\n")
    q = snap["join_queue"]
    if q["pending"]:
        next_txt = "due now" if q["due"] else f"next in {max(1, int(math.ceil(q['next_in'] / 60.0)))}m"
        w(f"  {BOLD}join queue{RESET} {q['pending']} pending, {q['due']} due, {next_txt}\n")
    else:
        w(f"  {BOLD}join queue{RESET} empty\n")
    if snap["ledger"]:
        w(f"  {BOLD}ledger{RESET}    " + "  ".join(f"{k}={v}" for k, v in sorted(snap["ledger"].items()))
          + "\n")
    c = snap["config"]
    flags = (f"fast={'on' if c['fast'] else 'off'} stealth={'on' if c['stealth'] else 'off'} "
             f"humanize={'on' if c['humanize'] else 'off'} phone={'on' if c['phone_verify'] else 'off'}")
    w(f"  {BOLD}config{RESET}    provider={c['provider']} solver={c['solver']} count={c['count']} "
      f"concurrency={c['concurrency']} auto_join={c['auto_join'] or '-'}  {flags}\n")
    if snap["problems"]:
        for item in snap["problems"]:
            w(f"  {RED}✕ config: {item}{RESET}\n")
    else:
        w(f"  {GREEN}✓ config ok{RESET}\n")
    if snap["recent"]:
        w(f"\n  {BOLD}recent{RESET}\n")
        for rec in snap["recent"]:
            colour = GREEN if rec["bucket"] == "valid" else (YELLOW if rec["bucket"] == "locked" else RED)
            ts = rec["ts"][:19].replace("T", " ")
            note = f"  {GREY}{rec['note'][:70]}{RESET}" if rec["note"] else ""
            w(f"    {GREY}{ts}{RESET}  {colour}{rec['bucket']:<7}{RESET}  {rec['stage']:<22}  "
              f"{rec['email']}{note}\n")
    w("\n")
    sys.stdout.flush()
    return 0


def main() -> None:
    global tls_client, CFG
    parser = argparse.ArgumentParser(
        prog="doombot", description="DOOMBOT - Discord account forge",
        epilog="no flags = interactive forge")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true",
                       help="re-verify tokens in output/valid.txt; move locked/dead ones out")
    group.add_argument("--recover", action="store_true",
                       help="re-check output/locked.txt; move recovered tokens to valid.txt")
    group.add_argument("--relogin", action="store_true",
                       help="re-login dead accounts in output/invalid.txt; live ones move to valid.txt")
    group.add_argument("--mail", metavar="EMAIL",
                       help="print recent mail + Discord login links for a mailbox registered in input/mailboxes.json")
    group.add_argument("--join", metavar="INVITE",
                       help="make tokens in output/valid.txt join a server invite (link or code)")
    group.add_argument("--join-pending", action="store_true",
                       help="join aged accounts queued in input/join_queue.json once their delay elapsed")
    group.add_argument("--phone", action="store_true",
                       help="phone-verify gated tokens in output/locked.txt (uses PHONE_PROVIDER)")
    group.add_argument("--status", action="store_true",
                       help="offline overview: bucket counts, account history, queue, proxies, ledger, config")
    group.add_argument("--web", action="store_true",
                       help="open the live web dashboard (forge control panel, live view, tools, accounts)")
    parser.add_argument("--port", type=int, default=8765,
                       help="dashboard port for --web (default 8765, auto-increments if busy)")
    parser.add_argument("--no-browser", action="store_true",
                       help="--web: do not auto-open the browser")
    parser.add_argument("--workers", type=int, default=4,
                       help="parallel workers for --check / --recover / --relogin / --join / --phone (default 4)")
    parser.add_argument("-y", "--yes", action="store_true",
                       help="interactive forge: skip the config.json setup prompt")
    parser.add_argument("--version", action="version", version=f"doombot {VERSION}")
    parser.add_argument("count", nargs="?", type=int, metavar="N",
                       help="interactive forge: generate N accounts and skip the count prompt "
                            "(0 = no limit; also works as start.bat N)")
    args = parser.parse_args()

    if args.status:
        enable_ansi()
        sys.exit(show_status())

    if args.web:
        # dashboard is stdlib-only: start it without touching tls_client / network installs
        enable_ansi()
        try:
            import dashboard
            sys.exit(dashboard.launch_web(sys.modules[__name__], port=args.port,
                                         open_browser=not args.no_browser))
        except KeyboardInterrupt:
            sys.exit(0)

    if args.mail:
        enable_ansi()
        CFG = dict(load_config(CONFIG_PATH))
        sys.exit(show_mailbox(args.mail))

    if tls_client is None:
        os.system(f'"{sys.executable}" -m pip install --quiet tls_client')
        try:
            import importlib
            tls_client = importlib.import_module("tls_client")
        except Exception:
            tls_client = None
    enable_ansi()
    try:
        if args.check or args.recover:
            sys.exit(recheck_accounts("valid" if args.check else "locked", args.workers))
        if args.relogin:
            sys.exit(relogin_accounts(args.workers))
        if args.join:
            sys.exit(join_accounts(args.join, args.workers))
        if args.join_pending:
            sys.exit(join_pending_accounts(args.workers))
        if args.phone:
            sys.exit(phone_verify_accounts(args.workers))
        run_cli(args.count, assume_yes=args.yes)
    except KeyboardInterrupt:
        sys.stdout.write("\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
