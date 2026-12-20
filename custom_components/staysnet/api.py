"""Async client for the (unofficial) Stays.net internal API."""

from __future__ import annotations

import asyncio
import base64
import binascii
import email.utils
import hashlib
import hmac
import json
import logging
import re
import struct
import time
from typing import Any

import aiohttp

from .const import BASE_URL_TEMPLATE, CAPTCHA_URL, LOGIN_URL, OTA_FLAGS, SIGNIN_URL

try:
    from altcha_solver import AltchaSolver
except ImportError:  # pragma: no cover - installed through manifest.json
    AltchaSolver = None

_LOGGER = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_TIMEOUT = aiohttp.ClientTimeout(total=30)
# Session cookie lasts 24h; refresh a bit earlier.
_SESSION_TTL = 20 * 3600  # seconds
# No new login for a while after a refused CAPTCHA, as in stays-sync.
_CAPTCHA_PAUSE = 3600  # seconds
# Shared per account: HA builds a new StaysApi on every setup attempt.
_captcha_until: dict[str, float] = {}
_ALTCHA_MAX_ITERATIONS = 50000
_CAPTCHA_REFUSED = "Stays.net asked for a CAPTCHA and did not accept the answer; login is retried later"
_HTML_ACCEPT = "text/html,application/xhtml+xml,*/*"
_LOGIN_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://my.stays.net",
    "Referer": "https://my.stays.net/my/user/signin/",
}
# JSON-RPC errors of a session that is logged in but lost access (2FA switched on).
_SESSION_DENIED = ("AccessDenied", "InvalidToken", "NotAuthorized", "Unauthorized")
# Stays refuses a code it has already seen, whichever client sent it.
_last_totp_window = {"value": 0}


class StaysApiError(Exception):
    """Generic API/connection error."""


class StaysCaptchaError(StaysApiError):
    """Stays asked for a CAPTCHA and did not take the answer: not a credential problem."""


PASSWORD_EXPIRED = "password_expired"
TOTP_REQUIRED = "totp_required"
TOTP_REJECTED = "totp_rejected"
TOTP_INVALID_SECRET = "totp_invalid_secret"


class StaysAuthError(StaysApiError):
    """Invalid credentials, expired password or a two-factor (2FA) problem."""


class _TwoFactorRejected(Exception):
    """The authenticator code was refused: that login session is burnt."""


class StaysApi:
    """Minimal Stays.net client: login, calendar, reservation details."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        totp_secret: str | None = None,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._totp_secret = normalize_totp_secret(totp_secret)
        self.system_id: str | None = None
        self.user_id: str | None = None
        self._base_url: str | None = None
        self._cookie: str | None = None
        self._cookie_at: float | None = None
        self._logins = 0
        self._lock = asyncio.Lock()

    # ── auth ────────────────────────────────────────────────

    def _session_valid(self) -> bool:
        return bool(
            self._cookie
            and self.user_id
            and self._cookie_at is not None
            and time.monotonic() - self._cookie_at < _SESSION_TTL
        )

    async def async_login(self, ignore_pause: bool = False) -> None:
        """Log in and discover system_id, user_id and base URL."""
        async with self._lock:
            await self._login(ignore_pause)

    async def _login(self, ignore_pause: bool = False) -> None:
        if not ignore_pause and time.monotonic() < _captcha_until.get(self._username, 0.0):
            raise StaysCaptchaError(_CAPTCHA_REFUSED)
        try:
            try:
                await self._login_once()
            except _TwoFactorRejected:
                # A refused code burns that login: start over, in the next 30 s window.
                await self._login_once()
        except _TwoFactorRejected as err:
            raise StaysAuthError(TOTP_REJECTED) from err
        except StaysCaptchaError:
            _captcha_until[self._username] = time.monotonic() + _CAPTCHA_PAUSE
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StaysApiError(f"Connection error: {err}") from err

    async def _login_once(self) -> None:
        system_id, sms_url = await self._find_my_stays()
        cookie_name = f"hdbid_sn_{system_id}"
        base_url = BASE_URL_TEMPLATE.format(system_id=system_id)

        # NOTE: no X-Requested-With here, otherwise the cookie comes back empty.
        browser_headers = {"User-Agent": _USER_AGENT, "Accept": _HTML_ACCEPT}
        async with self._session.get(
            sms_url,
            headers=browser_headers,
            allow_redirects=False,
            timeout=_TIMEOUT,
        ) as resp:
            cookie = _cookie_value(resp, cookie_name)
        if not cookie:
            raise StaysAuthError("invalid_auth")

        status, html, date = await self._home(base_url, browser_headers, cookie_name, cookie)
        if status == 403:
            # 2FA screen: the session has no access until the authenticator code is taken.
            cookie = await self._verify_two_factor(
                base_url, cookie_name, cookie, _clock_offset(date)
            )
            status, html, _ = await self._home(base_url, browser_headers, cookie_name, cookie)
            if status != 200:
                raise StaysApiError(f"Dashboard HTTP {status} after 2FA")
        user_id = _extract_user_id(html)
        if not user_id:
            raise StaysAuthError("invalid_auth")

        self.system_id = system_id
        self.user_id = user_id
        self._base_url = base_url
        self._cookie = cookie
        self._cookie_at = time.monotonic()
        self._logins += 1

    async def _find_my_stays(self) -> tuple[str, str]:
        """E-mail and password on my.stays.net -> (system_id, one-time login URL)."""
        jar: dict[str, str] = {}
        status, text = await self._post_credentials(jar, None)
        if status != 200 and _wants_captcha(text):
            _LOGGER.debug("Stays.net asked for a CAPTCHA on login; solving it")
            status, text = await self._post_credentials(jar, await self._solve_captcha(jar))
            if status != 200 and _wants_captcha(text):
                raise StaysCaptchaError(_CAPTCHA_REFUSED)
        if status != 200:
            if "is not valid" in text:
                raise StaysAuthError("invalid_auth")
            raise StaysApiError(f"Login HTTP {status}")

        try:
            data = json.loads(text)
        except ValueError as err:
            # Non-JSON body: Stays answers with a message instead of the stay list.
            low = text.lower()
            if "senha" in low and ("expirou" in low or "trocar" in low):
                raise StaysAuthError(PASSWORD_EXPIRED) from err
            raise StaysAuthError("invalid_auth") from err

        entry = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
        system_id = entry.get("name")
        sms_url = entry.get("url")
        if not system_id or not sms_url:
            raise StaysAuthError("invalid_auth")
        return system_id, sms_url

    async def _post_credentials(
        self, jar: dict[str, str], altcha: str | None
    ) -> tuple[int, str]:
        payload: dict[str, Any] = {
            "login": self._username,
            "password": self._password,
            "_t_son": "out",
            "_t_st": 3,
        }
        if altcha:
            payload["altcha"] = altcha
        async with self._session.post(
            LOGIN_URL,
            data={"_t_jsonq": json.dumps(payload)},
            headers=_with_cookies(_LOGIN_HEADERS, jar),
            allow_redirects=False,
            timeout=_TIMEOUT,
        ) as resp:
            _remember(jar, resp)
            return resp.status, await resp.text()

    async def _solve_captcha(self, jar: dict[str, str]) -> str:
        """Solve the ALTCHA proof of work; returns the payload the sign-in page would send."""
        if AltchaSolver is None:
            raise StaysCaptchaError(_CAPTCHA_REFUSED)
        # Stays only takes the answer together with the cookies of its sign-in page.
        async with self._session.get(
            SIGNIN_URL,
            headers=_with_cookies({**_LOGIN_HEADERS, "Accept": _HTML_ACCEPT}, jar),
            allow_redirects=True,
            timeout=_TIMEOUT,
        ) as resp:
            _remember(jar, resp)
        async with self._session.get(
            CAPTCHA_URL,
            headers=_with_cookies(_LOGIN_HEADERS, jar),
            allow_redirects=False,
            timeout=_TIMEOUT,
        ) as resp:
            _remember(jar, resp)
            if resp.status != 200:
                raise StaysCaptchaError(_CAPTCHA_REFUSED)
            try:
                challenge = await resp.json(content_type=None)
            except ValueError as err:
                raise StaysCaptchaError(_CAPTCHA_REFUSED) from err
        try:
            # CPU bound (thousands of PBKDF2 rounds): keep it off the event loop.
            solution = await asyncio.get_running_loop().run_in_executor(
                None, AltchaSolver(max_iterations=_ALTCHA_MAX_ITERATIONS).solve, challenge
            )
            answer = {
                "challenge": challenge,
                "solution": {
                    "counter": solution["counter"],
                    "derivedKey": solution.get("derivedKey", solution.get("derived_key", "")),
                    "time": solution.get("time", 0),
                },
            }
        except (ArithmeticError, AttributeError, LookupError, RuntimeError, TypeError, ValueError) as err:
            raise StaysCaptchaError(_CAPTCHA_REFUSED) from err
        return base64.b64encode(json.dumps(answer).encode()).decode()

    async def _home(
        self, base_url: str, headers: dict[str, str], cookie_name: str, cookie: str
    ) -> tuple[int, str, str | None]:
        async with self._session.get(
            f"{base_url}/i/home",
            headers={**headers, "Cookie": f"{cookie_name}={cookie}"},
            allow_redirects=True,
            timeout=_TIMEOUT,
        ) as resp:
            return resp.status, await resp.text(), resp.headers.get("Date")

    async def _verify_two_factor(
        self, base_url: str, cookie_name: str, cookie: str, clock_offset: float
    ) -> str:
        """Answer the 2FA screen with the authenticator code; returns the session cookie."""
        if not self._totp_secret:
            raise StaysAuthError(TOTP_REQUIRED)
        # Never send a code twice: when this 30 s window was used (or is about to
        # end), wait for the next one.
        now = _wall_clock() + clock_offset
        if int(now) // 30 <= _last_totp_window["value"] or 30 - int(now) % 30 < 3:
            await _sleep(31 - int(now) % 30)
            now = _wall_clock() + clock_offset
        try:
            code = totp_code(self._totp_secret, now)
        except (binascii.Error, ValueError) as err:
            raise StaysAuthError(TOTP_INVALID_SECRET) from err
        _last_totp_window["value"] = int(now) // 30
        async with self._session.post(
            f"{base_url}/twofa-verify",
            json={"factor": "app", "code": code},
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{base_url}/i/home",
                "Origin": base_url,
                "Cookie": f"{cookie_name}={cookie}",
            },
            allow_redirects=False,
            timeout=_TIMEOUT,
        ) as resp:
            try:
                body = await resp.json(content_type=None)
                accepted = resp.status == 200 and bool(body.get("success"))
            except (AttributeError, ValueError):
                accepted = False
            if not accepted:
                raise _TwoFactorRejected(f"HTTP {resp.status}")
            return _cookie_value(resp, cookie_name) or cookie

    def _note_renewal(self, used: str | None, fresh: str | None) -> None:
        """Stays extends the session while it is used: count the 24 h from the last renewal."""
        if fresh and self._cookie == used:
            self._cookie = fresh
            self._cookie_at = time.monotonic()

    # ── low level ───────────────────────────────────────────

    async def _post(
        self, path: str, body: Any, *, _retry: bool = True
    ) -> Any:
        async with self._lock:
            if not self._session_valid():
                await self._login()
            used_cookie = self._cookie

        assert self._base_url and self.system_id
        cookie_name = f"hdbid_sn_{self.system_id}"
        try:
            async with self._session.post(
                f"{self._base_url}{path}",
                json=body,
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{self._base_url}/",
                    "Origin": self._base_url,
                    "Cookie": f"{cookie_name}={used_cookie}",
                },
                allow_redirects=False,
                timeout=_TIMEOUT,
            ) as resp:
                if resp.status in (301, 302, 303, 401, 403):
                    expired = True
                else:
                    expired = False
                    if resp.status >= 400:
                        raise StaysApiError(f"HTTP {resp.status} on {path}")
                    try:
                        data = await resp.json(content_type=None)
                    except ValueError:
                        expired = True  # HTML login page instead of JSON
                    else:
                        self._note_renewal(used_cookie, _cookie_value(resp, cookie_name))
                        return data
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StaysApiError(f"Connection error: {err}") from err

        if expired:
            if not _retry:
                # We had just logged in, so credentials are fine: not a reauth case.
                raise StaysApiError("Session rejected right after login")
            async with self._lock:
                # Concurrent requests share one re-login: only drop the cookie that
                # failed, not a fresh one another request already obtained.
                if self._cookie == used_cookie:
                    self._cookie = None
            return await self._post(path, body, _retry=False)
        return None  # pragma: no cover

    async def _jsonrpc(
        self, method: str, params: list[Any], *, _retry: bool = True
    ) -> Any:
        """Call Stays' custom JSON-RPC (reserve.* methods use '' as first param)."""
        async with self._lock:
            if not self._session_valid():
                await self._login()
            logins = self._logins
        data = await self._post(
            "/jsonrpc", {"uid": self.user_id, "method": method, "params": params}
        )
        if isinstance(data, dict):
            if "error" in data:
                if _retry and any(s in str(data["error"]) for s in _SESSION_DENIED):
                    # Logged in but without access (2FA was switched on): log in again once.
                    async with self._lock:
                        if self._logins == logins:
                            self._cookie = None
                    return await self._jsonrpc(method, params, _retry=False)
                raise StaysApiError(f"JSON-RPC error: {data['error']}")
            return data.get("result", data)
        return data

    # ── high level ──────────────────────────────────────────

    async def async_get_apartments(
        self, from_date: str, to_date: str
    ) -> list[dict[str, Any]]:
        """Return all apartments (units) visible in the calendar."""
        qs = f"from={from_date}&to={to_date}&" + "&".join(
            f"type[]={t}" for t in ("reserved", "booked", "contract")
        )
        data = await self._post(f"/i/calendars?{qs}", {})
        apartments: list[dict[str, Any]] = []
        if isinstance(data, list):
            for group in data:
                building = group.get("_t_building") or {}
                for apt in group.get("apartments", []):
                    apt["_t_building"] = building
                    apartments.append(apt)
        return apartments

    async def async_get_reservations(
        self, apartment_id: str, from_date: str, to_date: str
    ) -> list[dict[str, Any]]:
        """Return calendar entries (summaries) for one apartment."""
        result = await self._jsonrpc(
            "reserve.getCalendarEx",
            [
                "",
                apartment_id,
                from_date,
                to_date,
                {
                    "rejectCanceled": True,
                    "includeLastMinute": True,  # as stays-sync; fakes filtered below
                    "fields": {
                        "_id": 1,
                        "id": 1,
                        "_dtcheckIn": 1,
                        "_dtcheckOut": 1,
                        "type": 1,
                        "_idclient": 1,
                        **{flag: 1 for flag in OTA_FLAGS},
                    },
                },
            ],
        )
        raw: list[Any] = []
        if isinstance(result, list) and result:
            raw = result[0] if isinstance(result[0], list) else result
        return [
            r
            for r in raw
            if isinstance(r, dict)
            and not r.get("_t_isFake")
            and not r.get("_t_lastMinuteBlock")
        ]

    async def async_get_apartment_times(self) -> dict[str, tuple[int | None, int | None]]:
        """Return {apartment _id: (default check-in hour, default check-out hour)}."""
        async with self._lock:
            if not self._session_valid():
                await self._login()
        # apartment.* methods take system_id as first param (unlike reserve.*)
        result = await self._jsonrpc(
            "apartment.getSimpleApartments",
            [
                self.system_id,
                {"active": "yes"},
                {"id": 1, "avatar": 1, "arrival": 1, "departure": 1},
            ],
        )
        apartments: list[Any] = []
        if isinstance(result, list) and result:
            apartments = result[0] if isinstance(result[0], list) else result
        times: dict[str, tuple[int | None, int | None]] = {}
        for apt in apartments:
            if not isinstance(apt, dict) or not apt.get("_id"):
                continue
            arrival = apt.get("arrival") or {}
            departure = apt.get("departure") or {}
            value = (
                _as_hour(arrival.get("_i_defCheckIn")),
                _as_hour(departure.get("_i_defCheckOut")),
            )
            times[apt["_id"]] = value
            if apt.get("id"):  # also by Stays code (e.g. NK01J)
                times[apt["id"]] = value
        return times

    async def async_get_reservation_details(
        self, reservation_mongo_id: str
    ) -> dict[str, Any]:
        """Return the full reservation (guest, partner, number of guests...)."""
        result = await self._jsonrpc(
            "reserve.getReserveForCalendar", ["", reservation_mongo_id]
        )
        if isinstance(result, list) and result and isinstance(result[0], dict):
            return result[0]
        return result if isinstance(result, dict) else {}


def _wall_clock() -> float:
    return time.time()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _wants_captcha(text: str) -> bool:
    # Stays also flags a wrong e-mail/password with _b_captcha, but its message says
    # the credentials are invalid; only the robot check is a real CAPTCHA.
    if "is not valid" in text:
        return False
    return "_b_captcha" in text or "not a robot" in text


def _remember(jar: dict[str, str], resp: aiohttp.ClientResponse) -> None:
    """The session keeps no cookies (DummyCookieJar): carry the sign-in ones by hand."""
    for hop in (*resp.history, resp):
        for name, morsel in hop.cookies.items():
            if morsel.value:
                jar[name] = morsel.coded_value


def _with_cookies(headers: dict[str, str], jar: dict[str, str]) -> dict[str, str]:
    if not jar:
        return headers
    return {**headers, "Cookie": "; ".join(f"{k}={v}" for k, v in jar.items())}


def _cookie_value(resp: aiohttp.ClientResponse, name: str) -> str | None:
    morsel = resp.cookies.get(name)
    if morsel is not None and morsel.value:
        return morsel.value
    for header in resp.headers.getall("Set-Cookie", []):
        match = re.search(rf"{re.escape(name)}=([^;]+)", header)
        if match:
            return match.group(1)
    return None


def _clock_offset(date_header: str | None) -> float:
    """Seconds between Stays' clock (Date header) and ours: the code follows theirs."""
    try:
        server = email.utils.parsedate_to_datetime(date_header or "").timestamp()
    except (IndexError, TypeError, ValueError):
        return 0.0
    offset = server + 0.5 - _wall_clock()  # Date has a 1 s resolution
    return offset if abs(offset) < 600 else 0.0


def normalize_totp_secret(value: str | None) -> str:
    """Accept the bare key (spaces, dashes, lower case) or a whole otpauth:// URI."""
    text = (value or "").strip()
    if text.lower().startswith("otpauth://"):
        match = re.search(r"[?&]secret=([^&#]+)", text, re.IGNORECASE)
        text = match.group(1) if match else ""
    return re.sub(r"[\s-]", "", text).upper().rstrip("=")


def totp_secret_valid(secret: str) -> bool:
    try:
        totp_code(secret, 0)
    except (binascii.Error, ValueError):
        return False
    return bool(secret)


def totp_code(secret: str, at: float | None = None) -> str:
    """RFC 6238 code (SHA-1, 6 digits, 30 s) from a base32 key."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    counter = int(_wall_clock() if at is None else at) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def _as_hour(value: Any) -> int | None:
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return None
    return hour if 0 <= hour <= 23 else None


def _extract_user_id(html: str) -> str | None:
    if not html:
        return None
    for pattern in (
        r"['\"]userId['\"]:\s*['\"]([a-f0-9]{24})['\"]",
        r"_user:\s*\{\s*_id:\s*['\"]([a-f0-9]{24})['\"]",
        r"client_id['\"]?\s*[:=]\s*['\"]([a-f0-9]{24})['\"]",
    ):
        match = re.search(pattern, html)
        if match:
            return match.group(1)
    return None


def detect_channel(entry: dict[str, Any]) -> str:
    """Detect OTA channel from calendar flags."""
    for flag, name in OTA_FLAGS.items():
        if entry.get(flag):
            return name
    return "Direct"


def extract_phone(client: dict[str, Any]) -> str:
    """Return the guest's phone in +E.164-ish form, or ''."""
    phones = client.get("phones") or []
    if not phones:
        return ""
    phone = next((p for p in phones if p.get("type") == "MOBILE"), phones[0])
    iso = re.sub(r"\D", "", phone.get("iso") or "")
    num = re.sub(r"\D", "", phone.get("num") or "")
    if iso and num:
        candidate = f"+{num}" if num.startswith(iso) else f"+{iso}{num}"
    elif num:
        candidate = f"+{num}" if len(num) >= 10 else num
    else:
        return ""
    return candidate if 8 <= len(re.sub(r"\D", "", candidate)) <= 15 else ""


def extract_name(client: dict[str, Any]) -> str:
    name = client.get("name")
    if name:
        return name
    return f"{client.get('fName', '')} {client.get('lName', '')}".strip()


def extract_email(client: dict[str, Any]) -> str:
    personal = client.get("personal")
    if isinstance(personal, dict) and personal.get("email"):
        return personal["email"]
    emails = client.get("emails") or []
    if emails:
        main = next((e for e in emails if e.get("type") == "main"), emails[0])
        return main.get("adr", "") or ""
    return ""
