"""StaysApi login when Stays.net asks for a CAPTCHA (ALTCHA) or for 2FA (authenticator code)."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from email.utils import formatdate

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.staysnet import api as api_module
from custom_components.staysnet.api import (
    StaysApi,
    StaysApiError,
    StaysAuthError,
    StaysCaptchaError,
    normalize_totp_secret,
    totp_code,
    totp_secret_valid,
)

from .test_api import COOKIE, USER_ID, FakeStays

pytestmark = pytest.mark.usefixtures("socket_enabled")


@pytest.fixture(autouse=True)
def _clear_captcha_pause():
    # The pause is module-level now; each test starts without one.
    api_module._captcha_until.clear()
    yield
    api_module._captcha_until.clear()

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 test key ("12345678901234567890")
T0 = 2_000_000_020.0  # 10 s into a 30 s window, far from the real clock
CHALLENGE = {
    "parameters": {
        "algorithm": "PBKDF2/SHA-256",
        "nonce": "00112233445566778899aabbccddeeff",
        "salt": "ffeeddccbbaa99887766554433221100",
        "cost": 5,
        "keyLength": 32,
        "keyPrefix": "0",
    },
    "signature": "signed-by-stays",
}


class Clock:
    def __init__(self) -> None:
        self.t = T0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class SecureStays(FakeStays):
    """FakeStays plus the CAPTCHA on sign-in and the 2FA screen."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock
        self.captcha = False
        self.refuse_captcha = False
        self.challenge_status = 200
        self.posts = 0
        self.accepted_altcha: list[dict] = []
        self.cookies_seen: dict[str, str] = {}
        self.twofa = False
        self.reject_codes = 0
        self.codes: list[str] = []
        self.verified: set[int] = set()
        self.server_ahead = 0.0
        self.denied: set[str] = set()
        self.renew = False
        self.bad_credentials = False

    def app(self) -> web.Application:
        app = super().app()
        app.router.add_get("/my/user/signin/", self.signin)
        app.router.add_get("/restapi/public/twofa/captcha", self.challenge)
        app.router.add_post("/twofa-verify", self.verify)
        return app

    # ── CAPTCHA

    def _altcha_ok(self, encoded: str) -> bool:
        answer = json.loads(base64.b64decode(encoded))
        params, solution = answer["challenge"]["parameters"], answer["solution"]
        key = hashlib.pbkdf2_hmac(
            "sha256",
            bytes.fromhex(params["nonce"]) + int(solution["counter"]).to_bytes(4, "big"),
            bytes.fromhex(params["salt"]),
            params["cost"],
            params["keyLength"],
        ).hex()
        ok = (
            answer["challenge"] == CHALLENGE
            and key == solution["derivedKey"]
            and key.startswith(params["keyPrefix"])
        )
        if ok:
            self.accepted_altcha.append(answer)
        return ok

    async def find(self, request: web.Request) -> web.Response:
        self.posts += 1
        payload = json.loads((await request.post())["_t_jsonq"])
        if self.captcha:
            altcha = payload.get("altcha")
            self.cookies_seen["retry" if altcha else "first"] = request.headers.get("Cookie", "")
            if altcha and self.bad_credentials:
                return web.json_response(
                    {"message": "Log-in, password or both is not valid", "subject": "Invalid Data", "_b_captcha": 1},
                    status=422,
                )
            if not altcha or self.refuse_captcha or not self._altcha_ok(altcha):
                resp = web.json_response(
                    {"_b_captcha": True, "message": "Please confirm you are not a robot"},
                    status=400,
                )
                resp.set_cookie("prelogin", "p1")
                return resp
        return await super().find(request)

    async def signin(self, request: web.Request) -> web.Response:
        resp = web.Response(text="<html>sign in</html>", content_type="text/html")
        resp.set_cookie("signin", "s1")
        return resp

    async def challenge(self, request: web.Request) -> web.Response:
        self.cookies_seen["challenge"] = request.headers.get("Cookie", "")
        if self.challenge_status != 200:
            return web.Response(status=self.challenge_status)
        resp = web.json_response(CHALLENGE)
        resp.set_cookie("captcha", "c1")
        return resp

    # ── 2FA

    async def home(self, request: web.Request) -> web.Response:
        current = request.cookies.get(COOKIE) == f"session-{self.logins}"
        if self.twofa and current and self.logins not in self.verified:
            headers = {}
            if self.server_ahead:
                headers["Date"] = formatdate(self.clock.now() + self.server_ahead, usegmt=True)
            return web.Response(status=403, text="two-factor required", headers=headers)
        return await super().home(request)

    async def verify(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.codes.append(body["code"])
        ok = (
            request.cookies.get(COOKIE) == f"session-{self.logins}"
            and body.get("factor") == "app"
            and body["code"] == totp_code(SECRET, self.clock.now() + self.server_ahead)
        )
        if self.reject_codes:
            self.reject_codes -= 1
            ok = False
        if not ok:
            return web.json_response({"success": False}, status=400)
        self.verified.add(self.logins)
        return web.json_response({"success": True})

    # ── API

    async def rpc(self, request: web.Request) -> web.Response:
        if request.cookies.get(COOKIE) in self.denied:
            return web.json_response({"error": {"subject": "AccessDenied", "message": "no access"}})
        resp = await super().rpc(request)
        if self.renew and resp.status == 200:
            resp.set_cookie(COOKIE, request.cookies[COOKIE])
        return resp


@pytest.fixture
async def secure(monkeypatch: pytest.MonkeyPatch):
    clock = Clock()
    fake = SecureStays(clock)
    server = TestServer(fake.app())
    await server.start_server()
    host = f"http://{server.host}:{server.port}"
    monkeypatch.setattr(api_module, "LOGIN_URL", f"{host}/restapi/undefined/users/findMyStays")
    monkeypatch.setattr(api_module, "SIGNIN_URL", f"{host}/my/user/signin/")
    monkeypatch.setattr(api_module, "CAPTCHA_URL", f"{host}/restapi/public/twofa/captcha")
    monkeypatch.setattr(api_module, "BASE_URL_TEMPLATE", host)
    monkeypatch.setattr(api_module, "_wall_clock", clock.now)
    monkeypatch.setattr(api_module, "_sleep", clock.sleep)
    monkeypatch.setitem(api_module._last_totp_window, "value", 0)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        yield fake, session, clock
    await server.close()


def _client(session: aiohttp.ClientSession, totp: str | None = None) -> StaysApi:
    return StaysApi(session, "user@example.com", "secret", totp)


# ── CAPTCHA


async def test_captcha_is_solved_and_login_goes_on(secure) -> None:
    fake, session, _ = secure
    fake.captcha = True
    client = _client(session)
    await client.async_login()

    assert client.user_id == USER_ID
    assert fake.posts == 2 and len(fake.accepted_altcha) == 1
    assert set(fake.accepted_altcha[0]["solution"]) == {"counter", "derivedKey", "time"}
    # Stays only takes the answer with the cookies of its sign-in page
    assert fake.cookies_seen["first"] == ""
    assert "prelogin=p1" in fake.cookies_seen["challenge"] and "signin=s1" in fake.cookies_seen["challenge"]
    for cookie in ("prelogin=p1", "signin=s1", "captcha=c1"):
        assert cookie in fake.cookies_seen["retry"]


async def test_no_captcha_means_no_extra_requests(secure) -> None:
    fake, session, _ = secure
    await _client(session).async_login()
    assert fake.posts == 1 and fake.cookies_seen == {}


async def test_refused_captcha_is_not_an_auth_error_and_pauses_login(secure) -> None:
    fake, session, _ = secure
    fake.captcha = fake.refuse_captcha = True
    client = _client(session)
    with pytest.raises(StaysCaptchaError) as err:
        await client.async_login()
    assert not isinstance(err.value, StaysAuthError)  # must not open a reauth flow
    assert fake.posts == 2

    fake.refuse_captcha = False
    with pytest.raises(StaysCaptchaError):  # paused: Stays is not called again
        await client.async_get_reservations("a1", "2026-10-01", "2026-11-01")
    assert fake.posts == 2

    await _client(session).async_login(ignore_pause=True)  # the config flow ignores the pause
    assert fake.posts == 4
    with pytest.raises(StaysCaptchaError):  # a scheduled setup still respects the pause
        await _client(session).async_login()
    assert fake.posts == 4


async def test_captcha_endpoint_down(secure) -> None:
    fake, session, _ = secure
    fake.captcha = True
    fake.challenge_status = 503
    with pytest.raises(StaysCaptchaError):
        await _client(session).async_login()
    assert fake.posts == 1


async def test_wrong_password_flagged_with_captcha_is_an_auth_error(secure) -> None:
    fake, session, _ = secure
    fake.captcha = True
    fake.bad_credentials = True
    with pytest.raises(StaysAuthError) as err:
        await _client(session).async_login()
    assert not isinstance(err.value, StaysCaptchaError)
    assert fake.posts == 2  # CAPTCHA solved once; the credential answer ends it


# ── 2FA


async def test_two_factor_needs_the_key(secure) -> None:
    fake, session, _ = secure
    fake.twofa = True
    with pytest.raises(StaysAuthError, match="^totp_required$"):
        await _client(session).async_login()
    assert fake.codes == []


async def test_two_factor_login(secure) -> None:
    fake, session, clock = secure
    fake.twofa = True
    client = _client(session, "gezd gnbv-gy3t qojq gezd gnbv gy3t qojq")
    await client.async_login()

    assert client.user_id == USER_ID
    assert fake.codes == [totp_code(SECRET, T0)] and clock.slept == []
    res = await client.async_get_reservations("a1", "2026-10-01", "2026-11-01")
    assert [r["id"] for r in res] == ["GU01J"]


async def test_two_factor_never_sends_a_code_twice(secure) -> None:
    fake, session, clock = secure
    fake.twofa = True
    await _client(session, SECRET).async_login()
    await _client(session, SECRET).async_login()  # same 30 s window

    assert clock.slept == [21]  # waited for the next window
    assert fake.codes == [totp_code(SECRET, T0), totp_code(SECRET, T0 + 21)]
    assert fake.codes[0] != fake.codes[1]


async def test_two_factor_waits_when_the_window_is_ending(secure) -> None:
    fake, session, clock = secure
    fake.twofa = True
    clock.t = T0 + 18  # 28 s into the window
    await _client(session, SECRET).async_login()
    assert clock.slept == [3]
    assert fake.codes == [totp_code(SECRET, T0 + 21)]


async def test_two_factor_refused_once_starts_a_new_login(secure) -> None:
    fake, session, clock = secure
    fake.twofa = True
    fake.reject_codes = 1
    client = _client(session, SECRET)
    await client.async_login()

    assert client.user_id == USER_ID
    assert fake.logins == 2  # the refused code burnt the first session
    assert fake.codes == [totp_code(SECRET, T0), totp_code(SECRET, T0 + 21)]


async def test_two_factor_refused_twice_is_an_auth_error(secure) -> None:
    fake, session, _ = secure
    fake.twofa = True
    fake.reject_codes = 2
    with pytest.raises(StaysAuthError, match="^totp_rejected$"):
        await _client(session, SECRET).async_login()
    assert len(fake.codes) == 2


async def test_two_factor_follows_the_clock_of_stays(secure) -> None:
    fake, session, _ = secure
    fake.twofa = True
    fake.server_ahead = 120.0
    await _client(session, SECRET).async_login()
    assert fake.codes == [totp_code(SECRET, T0 + 120)]
    assert fake.codes[0] != totp_code(SECRET, T0)


async def test_key_that_is_not_base32(secure) -> None:
    fake, session, _ = secure
    fake.twofa = True
    with pytest.raises(StaysAuthError, match="^totp_invalid_secret$"):
        await _client(session, "123456").async_login()
    assert fake.codes == []


# ── session


async def test_session_without_access_logs_in_again(secure) -> None:
    """2FA switched on at Stays: the old session answers AccessDenied instead of expiring."""
    fake, session, _ = secure
    client = _client(session)
    await client.async_login()
    fake.denied = {"session-1"}
    res = await client.async_get_reservations("a1", "2026-10-01", "2026-11-01")
    assert [r["id"] for r in res] == ["GU01J"]
    assert fake.logins == 2


async def test_session_still_denied_after_a_new_login(secure) -> None:
    fake, session, _ = secure
    client = _client(session)
    await client.async_login()
    fake.denied = {"session-1", "session-2"}
    with pytest.raises(StaysApiError) as err:
        await client.async_get_reservations("a1", "2026-10-01", "2026-11-01")
    assert not isinstance(err.value, StaysAuthError)
    assert fake.logins == 2  # exactly one new login


async def test_renewed_cookie_restarts_the_session_clock(secure) -> None:
    fake, session, _ = secure
    client = _client(session)
    await client.async_login()
    fake.renew = True
    client._cookie_at = an_hour_ago = time.monotonic() - 3600
    await client.async_get_reservations("a1", "2026-10-01", "2026-11-01")
    assert client._cookie_at > an_hour_ago and fake.logins == 1


# ── helpers


def test_totp_rfc_6238_vectors() -> None:
    assert totp_code(SECRET, 59) == "287082"
    assert totp_code(SECRET, 1111111109) == "081804"
    assert totp_code(SECRET, 1234567890) == "005924"


def test_normalize_totp_secret() -> None:
    assert normalize_totp_secret(" jbsw y3dp-ehpk 3pxp ") == "JBSWY3DPEHPK3PXP"
    uri = "otpauth://totp/Stays:user%40example.com?secret=jbswy3dpehpk3pxp&issuer=Stays"
    assert normalize_totp_secret(uri) == "JBSWY3DPEHPK3PXP"
    assert normalize_totp_secret(None) == "" and normalize_totp_secret("otpauth://totp/x") == ""
    assert totp_secret_valid("JBSWY3DPEHPK3PXP") and totp_secret_valid(SECRET)
    assert not totp_secret_valid("123456") and not totp_secret_valid("")
