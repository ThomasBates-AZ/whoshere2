"""Settings that can be changed in the browser (Admin > Settings).

Every setting starts with the value from its environment variable (config.py). Saving it in
the browser stores an override in the database, which wins from then on, restarts included;
Reset deletes the override. Secrets and server setup (UniFi, passwords, the Google client,
ports...) are deliberately not here: a typo there could lock everyone out or stop the app.

Overrides are stored under the environment variable's name, as text in the same format the
variable uses, and go through the same checks whether they come from the page, a backup or
the database.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass, replace
from typing import Any, Callable

from .config import Settings
from .db import Database

log = logging.getLogger("whoshere.settings")


class Invalid(ValueError):
    """The value can't be used; the message is shown next to the field."""


# ----- checks: text from the form -> value for Settings

def _line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) > limit:
        raise Invalid(f"Keep it to {limit} characters or fewer.")
    return text


def _required(limit: int):
    def parse(text: str) -> str:
        text = _line(text, limit)
        if not text:
            raise Invalid("This can't be empty.")
        return text
    return parse


def _optional(limit: int):
    return lambda text: _line(text, limit)


def _whole(low: int, high: int, scale: int = 1):
    def parse(text: str) -> int:
        text = text.strip()
        if not re.fullmatch(r"[0-9]{1,6}", text) or not low <= int(text) <= high:
            raise Invalid(f"Enter a whole number from {low} to {high}.")
        return int(text) * scale
    return parse


def _on_off(text: str) -> bool:
    return text.strip().lower() in ("1", "true", "yes", "on")


def _items(text: str) -> list[str]:
    return list(dict.fromkeys(i for i in (" ".join(p.split()) for p in re.split(r"[,\n]", text)) if i))


def _names(text: str) -> tuple[str, ...]:
    return tuple(_items(text))


_DOMAIN = r"[a-z0-9-]+(\.[a-z0-9-]+)+"


def _accounts(text: str) -> tuple[str, ...]:
    items = tuple(dict.fromkeys(i.lower() for i in _items(text)))
    for i in items:
        if not re.fullmatch(rf"[^@\s]*@{_DOMAIN}", i):
            raise Invalid(f"{i} isn't an email address or a domain. Use pat@example.org for one person "
                          "or @example.org for everyone in a domain.")
    return items


def _email(text: str) -> str:
    text = text.strip()
    if text and not re.fullmatch(rf"[^@\s]+@{_DOMAIN}", text.lower()):
        raise Invalid("Enter a full email address, like office@example.org.")
    return text


def _subnets(text: str) -> tuple:
    nets = []
    for raw in _items(text):
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise Invalid(f"{raw} isn't a subnet. Use the form 192.168.4.0/23.") from None
        # Everyone in these ranges skips sign-in, so refuse anything that covers much of the internet.
        widest = (8 if net.version == 4 else 7) if _private(net) else (24 if net.version == 4 else 48)
        if net.prefixlen < widest:
            raise Invalid(f"{raw} covers too many addresses, so people outside the church could see the "
                          "board without signing in. List only your staff subnets.")
        nets.append(net)
    return tuple(dict.fromkeys(nets))


_PRIVATE = [ipaddress.ip_network(n) for n in
            ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "fc00::/7", "::1/128")]


def _private(net) -> bool:
    return any(net.version == p.version and net.subnet_of(p) for p in _PRIVATE)


def _url(https_only: bool):
    def parse(text: str) -> str:
        text = text.strip().rstrip("/")
        if not text:
            return ""
        try:
            parts = urllib.parse.urlsplit(text)
            ok = bool(parts.hostname) and not re.search(r"\s", text) and (parts.port or True)
        except ValueError:
            ok = False
        if not ok or parts.scheme not in (("https",) if https_only else ("https", "http")):
            raise Invalid("Enter a full address that starts with https://")
        return text
    return parse


def _comma(value) -> str:
    return ", ".join(str(v) for v in value)


@dataclass(frozen=True)
class Spec:
    env: str        # environment variable, and the name it's stored and exported under
    attr: str       # field of Settings
    label: str
    help: str
    parse: Callable[[str], Any]
    kind: str = "text"   # text, number, list or switch
    show: Callable[[Any], str] = str  # value -> text, in the environment variable's format
    unit: str = ""
    low: int | None = None
    high: int | None = None
    secret: bool = False  # left out of backups and logs


def _number(env, attr, label, help, unit, low, high, scale=1) -> Spec:
    return Spec(env, attr, label, help, _whole(low, high, scale), "number",
                show=lambda v: str(v // scale), unit=unit, low=low, high=high)


def _switch(env, attr, label, help) -> Spec:
    return Spec(env, attr, label, help, _on_off, "switch", show=lambda v: "true" if v else "false")


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    specs: tuple[Spec, ...]
    intro: str = ""
    warning: str = ""


SECTIONS = (
    Section("board", "Board", (
        Spec("SITE_TITLE", "title", "Title", "Shown at the top of every page.", _required(60)),
        Spec("BOARD_URL", "board_url", "Board address",
             "Used for the link in Google Chat answers and printed on the cheat sheets. With Google sign-in on, "
             "people are sent back to this address, so add the new one in Google Cloud before you change it.",
             _url(https_only=False)),
        _switch("SHOW_WIFI_NETWORK", "show_wifi_network", "Show the Wi-Fi network name",
                "Next to each person's location on the Board, History, Devices and in Google Chat answers."),
    )),
    Section("timing", "Timing", (
        _number("POLL_INTERVAL_SECONDS", "poll_interval", "Check UniFi every", "", "seconds", 10, 900),
        _number("DEPARTURE_GRACE_MINUTES", "departure_grace", "\"Here?\" lasts",
                "How long a phone can be missing before its owner counts as gone. Phones drop off Wi-Fi when they "
                "sleep, so a short time marks people as gone while they're still here.", "minutes", 1, 240, 60),
        _number("STALE_AFTER_SECONDS", "stale_after", "Say \"Can't confirm\" after",
                "How long without an answer from UniFi before the board stops saying All clear. "
                "Must be at least twice as long as the time between checks.", "seconds", 20, 3600),
    )),
    Section("wifi", "Wi-Fi", (
        Spec("WIFI_NETWORKS", "wifi_networks", "Staff networks",
             "Exactly as they're named in UniFi, separated by commas. Devices lists phones on these networks and "
             "Add my phone only accepts phones on them. Empty means all networks.", _names, "list", _comma),
        Spec("STAFF_WIFI_NAME", "staff_wifi_name", "Network name in setup steps",
             "Leave empty to use the staff networks above.", _optional(80)),
    )),
    Section("register", "Add my phone", (
        _switch("SELF_REGISTER", "self_register", "Let staff add their own phone",
                "Turns on the Add my phone page. It only works on the staff Wi-Fi."),
        Spec("REGISTER_CODE", "register_code", "Registration code",
             "Staff type this to add a phone. Leave empty for no code.", _optional(40), secret=True),
    )),
    Section("signin", "Sign-in", (
        Spec("GOOGLE_LOGIN_ALLOWED", "google_login_allowed", "Who can sign in with Google",
             "Domains (@example.org) and single email addresses, separated by commas. Someone you take off is signed "
             "out the next time they open the board. People on the Access page can sign in too.",
             _accounts, "list", _comma),
        _number("GOOGLE_LOGIN_DAYS", "google_login_days", "Ask to sign in again after", "", "days", 1, 365),
        Spec("LOCAL_NETWORKS", "local_networks", "Church network subnets",
             "Visitors from these subnets skip sign-in, for example 192.168.4.0/23, 192.168.6.0/24. "
             "Empty means everyone signs in.", _subnets, "list", _comma),
    ), warning="Be careful with the subnets: anyone on them sees the board and History without signing in. "
               "List only staff networks, never guest Wi-Fi."),
    Section("chat", "Google Chat", (
        Spec("GOOGLE_CHAT_ALLOWED", "chat_allowed", "Who can use it",
             "Domains (@example.org) and single email addresses, separated by commas. "
             "Empty means anyone the Chat app is shared with.", _accounts, "list", _comma),
        _switch("GOOGLE_CHAT_PRIVATE_REPLIES", "chat_private_replies", "Private answers in shared spaces",
                "Only the person who asked sees the answer. Off means the whole space sees it."),
        Spec("CHAT_AVATAR_URL", "chat_avatar_url", "Icon address",
             "A public https link to a PNG shown at the top of answers. Leave empty for no icon.",
             _url(https_only=True)),
    )),
    Section("history", "History and privacy", (
        _number("HISTORY_DAYS", "history_days", "Keep history for",
                "Older arrivals and departures are deleted for good.", "days", 1, 3650),
        _number("DEVICE_RETENTION_DAYS", "device_retention_days", "Forget unassigned devices after",
                "Guests' phones, for example.", "days", 1, 3650),
        Spec("ORG_NAME", "org_name", "Organization", "Named on the privacy page as who runs the board.",
             _required(80)),
        Spec("PRIVACY_CONTACT", "privacy_contact", "Privacy contact",
             "Email address shown on the privacy page.", _email),
    )),
)
SECTION = {s.id: s for s in SECTIONS}
SPEC = {spec.env: spec for s in SECTIONS for spec in s.specs}


class LiveSettings:
    """Reads like Settings, with the browser's changes applied. Everything in the app shares this
    one object, so a saved change is in effect the next time any part of it looks."""

    def __init__(self, base: Settings, db: Database):
        self._base = base
        self._db = db
        self.reload()

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._current, name)

    def reload(self) -> None:
        self._current = effective(self._base, stored(self._db))

    def base_text(self, spec: Spec) -> str:
        """What Reset goes back to."""
        return spec.show(getattr(self._base, spec.attr))

    def text(self, spec: Spec) -> str:
        return spec.show(getattr(self._current, spec.attr))

    def value_after_reset(self, spec: Spec):
        return getattr(self._base, spec.attr)

    def save(self, values: dict[str, str]) -> list[Spec]:
        """Store checked text (from check()) and apply it. Returns the settings that changed."""
        changed = [SPEC[k] for k, v in values.items() if v != self.text(SPEC[k])]
        with self._db.connect() as conn:
            for spec in changed:
                if values[spec.env] == self.base_text(spec):
                    conn.execute("DELETE FROM settings WHERE key = ?", (spec.env,))
                else:
                    _store(conn, spec.env, values[spec.env])
        self.reload()
        for spec in changed:
            log.info("Setting %s changed%s", spec.env, "" if spec.secret else f" to {values[spec.env]!r}")
        return changed

    def reset(self, spec: Spec) -> None:
        self._db.run("DELETE FROM settings WHERE key = ?", (spec.env,))
        self.reload()
        log.info("Setting %s went back to the server's value", spec.env)


def _store(conn, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                 (key, value, time.time()))


def stored(db: Database) -> dict[str, str]:
    return {r["key"]: r["value"] for r in db.all("SELECT key, value FROM settings")}


def effective(base: Settings, overrides: dict[str, str]) -> Settings:
    changes = {}
    for key, text in overrides.items():
        spec = SPEC.get(key)
        if spec is None:
            continue  # from a newer version
        try:
            changes[spec.attr] = spec.parse(text)
        except Invalid as e:
            log.warning("Ignoring the saved value for %s: %s", key, e)
    current = replace(base, **changes)
    if "poll_interval" in changes or "stale_after" in changes:
        # One of the pair can change without the other (Reset, a backup). Keep them workable.
        current = replace(current, stale_after=max(current.stale_after, 2 * current.poll_interval))
    return current


def check(settings, section: Section, raw: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Check one section of the form. Returns (tidied text by name, error by name)."""
    values, parsed, errors = {}, {}, {}
    for spec in section.specs:
        try:
            parsed[spec.env] = spec.parse(raw.get(spec.env, ""))
            values[spec.env] = spec.show(parsed[spec.env])
        except Invalid as e:
            errors[spec.env] = str(e)
    if section.id == "timing" and not errors:
        need = 2 * parsed["POLL_INTERVAL_SECONDS"]
        if parsed["STALE_AFTER_SECONDS"] < need:
            errors["STALE_AFTER_SECONDS"] = (f"Use at least {need} seconds, twice the time between checks. Otherwise "
                                             "one slow answer makes the board say it can't confirm.")
    if section.id == "signin" and settings.google_login and not parsed.get("GOOGLE_LOGIN_ALLOWED", True):
        errors["GOOGLE_LOGIN_ALLOWED"] = "Google sign-in is on, so list at least one domain or email address."
    return values, errors


# ----- backups

def export_settings(db: Database) -> dict[str, str]:
    """Settings changed in the browser, without secrets."""
    return {k: v for k, v in sorted(stored(db).items()) if k in SPEC and not SPEC[k].secret}


def import_settings(db: Database, base: Settings, raw, replace_all: bool) -> tuple[int, list[str]]:
    """Returns (how many were set, problems). Adding to a server keeps what was already changed there.
    Never shortens the history: that deletes data, so it's only done on the Settings page."""
    if not isinstance(raw, dict):
        return 0, []
    count, problems = 0, []
    have = stored(db)
    days = effective(base, have).history_days
    with db.connect() as conn:
        if replace_all:
            for key in have:
                if key in SPEC and not SPEC[key].secret and key != "HISTORY_DAYS":
                    conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        for key, text in raw.items():
            spec = SPEC.get(key)
            if spec is None or spec.secret or (key in have and not replace_all):
                continue
            try:
                value = spec.parse(str(text))
            except Invalid as e:
                problems.append(f"Setting \"{spec.label}\" skipped: {e}")
                continue
            if key == "HISTORY_DAYS" and value < days:
                problems.append(f"History is still kept for {days} days here. The file says {value}; "
                                "shorten it on the Settings page if you want that.")
                continue
            _store(conn, key, spec.show(value))
            count += 1
    return count, problems
