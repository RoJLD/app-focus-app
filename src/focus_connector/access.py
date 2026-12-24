# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Who may call the connector: the PC's own page, or a paired device through the network profile.

**The profile** (``<state>/profile.json``, ``v`` :data:`PROFILE_V`), written by ``install.ps1``: ``local`` (no file:
the PC alone, as before) or ``network``: the same server, still bound to 127.0.0.1, reached from the phone through an
entry proxy that holds the HTTPS certificate of ``origin`` (``https://focus.<entry>``) and forwards over the tailnet to
Tailscale serve, which answers only its own name: the proxy sends that name, ``via``, as the ``Host``.

**A request** is *local* when its ``Host`` is the loopback address of the server's port and it carries no forwarding
header (the PC's own page, as before); *remote* when the profile is ``network`` and its ``Host`` is ``via`` or the
origin's host; anything else is refused (0x02). A remote request needs a paired device's token in the cookie
:data:`COOKIE` (but the app's shell and the pairing itself), a remote write an ``Origin`` that is the profile's, and a
remote device acts only under its own device id.

**Pairing.** The PC (its page, or ``focus-connector pair``) makes a one-time code: :data:`CODE_LEN` characters of
Crockford's base32 (40 bits), valid :data:`CODE_TTL_MS`, used once. A device that posts it gets a device id and a token
(256 bits) set as an HttpOnly, Secure, SameSite=Strict cookie for a year; the store keeps only the token's SHA-256.
:data:`WRONG_MAX` wrong codes burn every pending code, and :data:`TRIES_PER_HOUR` tries an hour at most are read.
``focus-connector devices`` lists the devices and revokes one.

The store is ``<state>/devices.json`` (``v`` :data:`DEVICES_V`), written atomically; the server reads it again when its
file changed (``pair`` and ``devices revoke`` from the command line). A file of a newer version, or one it cannot read,
is never overwritten: no device is paired then (a remote call is refused) and the connector says why.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

PROFILE_V = 1
PROFILE_FILE = "profile.json"
DEVICES_V = 1
DEVICES_FILE = "devices.json"
COOKIE = "focus_device"
COOKIE_MAX_AGE_S = 365 * 86_400
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"   # Crockford's base32: no I, L, O, U
CODE_LEN = 8
CODE_TTL_MS = 10 * 60_000
WRONG_MAX = 5
TRIES_PER_HOUR = 20
HOUR_MS = 3_600_000
SEEN_EVERY_MS = HOUR_MS   # a device's last_seen_ms saved at most this often
MAX_NAME = 60
FORWARDING = ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "Tailscale-User-Login")


class ProfileError(Exception):
    """The profile file is of a newer version, or not one this connector reads."""


class AccessError(Exception):
    """A pairing refused: ``status`` is the HTTP status (401 a wrong code, 429 too many tries, 422 a body)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --- the profile ---

class Profile:
    """``local``, or ``network`` with its ``origin`` (https://host) and ``via`` (the tailnet name:port)."""

    def __init__(self, name: str = "local", origin: str = "", via: str = ""):
        self.name, self.origin, self.via = name, origin.rstrip("/"), via
        self.origin_host = urlsplit(self.origin).netloc if self.origin else ""

    @property
    def network(self) -> bool:
        return self.name == "network"

    def remote_hosts(self) -> set[str]:
        return {h for h in (self.via, self.origin_host) if h} if self.network else set()

    def describe(self) -> str:
        if not self.network:
            return "local (this PC only)"
        return f"network ({self.origin}, via {self.via or 'no via'})"


def _check_origin(origin: str) -> str:
    url = urlsplit(origin)
    if url.scheme != "https" or not url.netloc or url.path not in ("", "/") or url.query:
        raise ProfileError(f"origin {origin!r}: an https origin such as https://focus.example.sslip.io")
    return f"https://{url.netloc}"


def load_profile(state_dir: Path, origin: str = "", via: str = "") -> Profile:
    """The profile of ``<state>/profile.json`` (local without it); ``origin`` and ``via`` given override it (and an
    origin given alone makes it network)."""
    path = Path(state_dir) / PROFILE_FILE
    data: dict = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise ProfileError(f"{path} cannot be read ({exc}): fix it or run install.ps1 again") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{path}: not an object")
    v = data.get("v", 1)
    if not isinstance(v, int) or v > PROFILE_V:
        raise ProfileError(f"{path} is v {v}, newer than this connector (v {PROFILE_V})")
    name = "network" if origin else str(data.get("profile") or "local")
    if name not in ("local", "network"):
        raise ProfileError(f"{path}: profile {name!r} is neither local nor network")
    if name == "local":
        return Profile()
    return Profile("network", _check_origin(origin or str(data.get("origin") or "")), via or str(data.get("via") or ""))


# --- the devices ---

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalise_code(text: str) -> str:
    """A typed code as stored: upper case, without separators, I and L read as 1, O as 0."""
    out = "".join(ch for ch in str(text).upper() if ch.isalnum())
    return out.translate(str.maketrans("ILO", "110"))


def show_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


class DeviceStore:
    def __init__(self, state_dir: Path, now_ms: Callable[[], int]):
        self.path = Path(state_dir) / DEVICES_FILE
        self.now_ms = now_ms
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self.data: dict = {"v": DEVICES_V, "devices": {}, "codes": [], "wrong": 0, "tries": []}
        self.error: str | None = None   # why the file cannot be read: no device is paired then
        self._reload()

    # --- the file ---

    def _reload(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self._mtime, self.error = None, None
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.error = f"{self.path} cannot be read ({exc}); left as it is: no device is paired until it is fixed"
            return
        v = data.get("v") if isinstance(data, dict) else None
        if not isinstance(v, int) or v > DEVICES_V or not isinstance(data.get("devices"), dict):
            self.error = f"{self.path} is not a v {DEVICES_V} device store; left as it is: no device is paired"
            return
        data.setdefault("codes", [])
        data.setdefault("wrong", 0)
        data.setdefault("tries", [])
        self.data, self.error = data, None

    def _save(self) -> None:
        if self.error:
            raise AccessError(503, self.error)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(self.data, ensure_ascii=False, indent=1) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        self._mtime = self.path.stat().st_mtime

    # --- pairing ---

    def new_code(self) -> dict:
        """A one-time code: ``{code, expires_at_ms}`` (the code shown as XXXX-XXXX)."""
        with self._lock:
            self._reload()
            now = self.now_ms()
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
            self.data["codes"] = [c for c in self.data["codes"] if c.get("expires_at_ms", 0) > now]
            self.data["codes"].append({"sha256": _sha(code), "expires_at_ms": now + CODE_TTL_MS})
            self.data["wrong"] = 0
            self._save()
            return {"code": show_code(code), "expires_at_ms": now + CODE_TTL_MS}

    def pair(self, code: str, name: str) -> tuple[str, str]:
        """``(device_id, token)`` for a valid pending code, used up; AccessError otherwise."""
        name = (name or "").strip()[:MAX_NAME] or "device"
        with self._lock:
            self._reload()
            now = self.now_ms()
            tries = [t for t in self.data["tries"] if t > now - HOUR_MS]
            if len(tries) >= TRIES_PER_HOUR:
                raise AccessError(429, "too many pairing tries this hour: wait, then make a new code on the PC")
            tries.append(now)
            self.data["tries"] = tries
            digest = _sha(normalise_code(code))
            live = [c for c in self.data["codes"] if c.get("expires_at_ms", 0) > now]
            hit = next((c for c in live if hmac.compare_digest(c["sha256"], digest)), None)
            if hit is None:
                self.data["wrong"] = int(self.data.get("wrong") or 0) + 1
                if self.data["wrong"] >= WRONG_MAX:
                    live, self.data["wrong"] = [], 0
                self.data["codes"] = live
                self._save()
                raise AccessError(401, "this code is wrong, used or expired: make a new one on the PC")
            self.data["codes"] = [c for c in live if c is not hit]
            device_id = f"dev-{secrets.token_hex(4)}"
            token = secrets.token_urlsafe(32)
            self.data["devices"][device_id] = {"name": name, "token_sha256": _sha(token), "paired_at_ms": now,
                                               "last_seen_ms": now}
            self._save()
            return device_id, token

    def device(self, token: str | None) -> tuple[str, dict] | None:
        """The paired device of ``token``, or None."""
        if not token:
            return None
        digest = _sha(token)
        with self._lock:
            self._reload()
            if self.error:
                return None
            for device_id, d in self.data["devices"].items():
                if hmac.compare_digest(str(d.get("token_sha256", "")), digest):
                    now = self.now_ms()
                    if now - int(d.get("last_seen_ms") or 0) > SEEN_EVERY_MS:
                        d["last_seen_ms"] = now
                        try:
                            self._save()
                        except (OSError, AccessError):
                            pass
                    return device_id, d
        return None

    def list(self) -> list[dict]:
        with self._lock:
            self._reload()
            return [{"device_id": k, "name": d.get("name"), "paired_at_ms": d.get("paired_at_ms"),
                     "last_seen_ms": d.get("last_seen_ms")} for k, d in self.data["devices"].items()]

    def revoke(self, device_id: str) -> bool:
        with self._lock:
            self._reload()
            if device_id not in self.data["devices"]:
                return False
            del self.data["devices"][device_id]
            self._save()
            return True


def cookie_header(token: str) -> str:
    return f"{COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={COOKIE_MAX_AGE_S}"


def token_of(cookie_header_value: str | None) -> str | None:
    for part in (cookie_header_value or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == COOKIE and value:
            return value
    return None
