#  Copyright (c) 2026 tbutiu
#
#  Permission is hereby granted, free of charge, to any person obtaining a copy
#  of this software and associated documentation files (the "Software"), to deal
#  in the Software without restriction, including without limitation the rights
#  to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
#  copies of the Software, and to permit persons to whom the Software is
#  furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in all
#  copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
#  AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
#  OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
#  SOFTWARE.

"""Tests for authentication in the API client, against mocked API responses."""

import asyncio
import logging
import time

import aiohttp
import pytest
from aioresponses import CallbackResult

from custom_components.lejer_eonromania.api import AuthResult, EonApiClient

from .conftest import (
    BAD_CREDENTIALS, CHALLENGE_UUID, INVALID_CODE, INVALID_HEADER, INVALID_REFRESH,
    LOGIN_URL, MFA_URL, PASSWORD, REFRESH_URL, RESEND_URL, USERNAME, WALLET_URL,
    calls, mfa_required_response, token_response,
)


@pytest.fixture
async def client(eon):
    async with aiohttp.ClientSession() as session:
        yield EonApiClient(session, USERNAME, PASSWORD)


def restored(client, *, mfa=True, seconds_left=3600, lifetime=3600):
    """Put the client in the state it has after a restart with a saved session."""
    client.restore_session({
        "mfa": mfa,
        "access_token": "fake-access-0",
        "expires_at": time.time() + seconds_left,
        "lifetime": lifetime,
    })
    return client


# --- password login -------------------------------------------------------

async def test_login_success(client, eon):
    eon.post(LOGIN_URL, payload=token_response())

    assert await client.async_authenticate() is AuthResult.OK
    assert await client.async_ensure_authenticated()
    assert client.mfa_challenge is None
    assert client.export_session()["access_token"] == "fake-access-1"

    request = calls(eon, LOGIN_URL)[0]
    assert request.kwargs["json"] == {"username": USERNAME, "password": PASSWORD, "rememberMe": True}
    assert request.kwargs["headers"]["x-client-source"] == "mylineWeb"


async def test_legacy_async_login_still_returns_bool(client, eon):
    eon.post(LOGIN_URL, payload=token_response())
    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)

    assert await client.async_login() is True
    assert await client.async_login() is False


async def test_login_requires_mfa(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(validity=90))

    assert await client.async_authenticate() is AuthResult.MFA_REQUIRED
    challenge = client.mfa_challenge
    assert challenge.uuid == CHALLENGE_UUID
    assert challenge.method == "EMAIL"
    assert challenge.recipient == "u***@example.com"
    assert challenge.validity == 90
    assert "access_token" not in client.export_session()
    assert client.export_session()["mfa"] is True


async def test_login_bad_credentials(client, eon):
    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)
    assert await client.async_authenticate() is AuthResult.INVALID_AUTH


async def test_login_rejected_request_format(client, eon):
    eon.post(LOGIN_URL, status=400, payload=INVALID_HEADER)
    assert await client.async_authenticate() is AuthResult.ERROR


@pytest.mark.parametrize("failure", [
    {"exception": aiohttp.ClientConnectionError("down")},
    {"exception": asyncio.TimeoutError()},
    {"status": 503},
    {"status": 429},
])
async def test_login_network_failure(client, eon, failure):
    eon.post(LOGIN_URL, **failure)
    assert await client.async_authenticate() is AuthResult.CONNECTION_ERROR


async def test_login_success_without_token_is_an_error(client, eon):
    eon.post(LOGIN_URL, payload={"unexpected": True})
    assert await client.async_authenticate() is AuthResult.ERROR


# --- verification code ----------------------------------------------------

async def test_mfa_success(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, payload=token_response(2))
    await client.async_authenticate()

    assert await client.async_submit_mfa_code("123456") is AuthResult.OK
    assert client.mfa_challenge is None
    assert client.export_session()["access_token"] == "fake-access-2"
    assert calls(eon, MFA_URL)[0].kwargs["json"] == {"uuid": CHALLENGE_UUID, "code": "123456"}


async def test_mfa_invalid_code_can_be_retried(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, status=400, payload=INVALID_CODE)
    eon.post(MFA_URL, payload=token_response())
    await client.async_authenticate()

    assert await client.async_submit_mfa_code("000000") is AuthResult.INVALID_CODE
    assert client.mfa_challenge is not None
    assert await client.async_submit_mfa_code("123456") is AuthResult.OK


async def test_mfa_expired_code(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(validity=60))
    eon.post(MFA_URL, status=400, payload=INVALID_CODE)
    await client.async_authenticate()
    client.mfa_challenge.issued_at -= 61

    assert await client.async_submit_mfa_code("123456") is AuthResult.EXPIRED_CODE


async def test_mfa_late_code_is_still_sent_to_the_server(client, eon):
    """The server decides; the local timer only picks the error message."""
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(validity=60))
    eon.post(MFA_URL, payload=token_response())
    await client.async_authenticate()
    client.mfa_challenge.issued_at -= 61

    assert await client.async_submit_mfa_code("123456") is AuthResult.OK


async def test_mfa_network_failure_keeps_challenge(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, exception=aiohttp.ClientConnectionError("down"))
    await client.async_authenticate()

    assert await client.async_submit_mfa_code("123456") is AuthResult.CONNECTION_ERROR
    assert client.mfa_challenge is not None


async def test_mfa_without_challenge(client):
    assert await client.async_submit_mfa_code("123456") is AuthResult.EXPIRED_CODE


async def test_mfa_resend(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(RESEND_URL, payload={"uuid": "new-uuid", "recipient": "u***@example.com"})
    eon.post(MFA_URL, payload=token_response())
    await client.async_authenticate()
    client.mfa_challenge.issued_at -= 61

    assert await client.async_resend_mfa_code() is AuthResult.MFA_REQUIRED
    assert client.mfa_challenge.uuid == "new-uuid"
    assert not client.mfa_challenge.expired
    assert calls(eon, RESEND_URL)[0].kwargs["json"] == {
        "uuid": CHALLENGE_UUID, "secondFactorValidity": None, "type": "EMAIL",
        "action": "AUTHORIZATION", "recipient": None,
    }
    assert await client.async_submit_mfa_code("123456") is AuthResult.OK
    assert calls(eon, MFA_URL)[0].kwargs["json"]["uuid"] == "new-uuid"


async def test_mfa_resend_refused_starts_a_new_login(client, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(RESEND_URL, status=400, payload=INVALID_CODE)
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(uuid="second-uuid"))
    await client.async_authenticate()

    assert await client.async_resend_mfa_code() is AuthResult.MFA_REQUIRED
    assert client.mfa_challenge.uuid == "second-uuid"


# --- session restore, expiry and refresh ----------------------------------

async def test_restored_session_needs_no_login(client, eon):
    eon.get(WALLET_URL, payload={"balance": 1})
    restored(client)

    assert await client.async_fetch_user_wallet() == {"balance": 1}
    assert calls(eon, LOGIN_URL) == [] and calls(eon, REFRESH_URL) == []
    request = calls(eon, WALLET_URL, "GET")[0]
    assert request.kwargs["headers"]["Authorization"] == "Bearer fake-access-0"


async def test_export_restore_round_trip(client, eon):
    eon.post(LOGIN_URL, payload={**token_response(), "refreshToken": "fake-refresh-1"})
    await client.async_authenticate()
    saved = client.export_session()

    async with aiohttp.ClientSession() as session:
        other = EonApiClient(session, USERNAME, PASSWORD)
        other.restore_session(saved)
        assert other.export_session() == saved
        assert await other.async_ensure_authenticated()
    assert len(calls(eon, LOGIN_URL)) == 1


@pytest.mark.parametrize("bad", [None, "x", {}, {"access_token": 5}, {"access_token": "t", "expires_at": "x"}])
async def test_restore_tolerates_bad_data(client, bad):
    client.restore_session(bad)
    assert not client.reauth_required


async def test_expired_token_is_refreshed_without_login(client, eon):
    eon.post(REFRESH_URL, payload=token_response(2))
    eon.get(WALLET_URL, payload={})
    restored(client, seconds_left=-10)
    seen = []
    client.set_session_listener(seen.append)

    assert await client.async_fetch_user_wallet() == {}
    assert calls(eon, LOGIN_URL) == []
    assert calls(eon, REFRESH_URL)[0].kwargs["json"] == {"token": "fake-access-0"}
    assert calls(eon, WALLET_URL, "GET")[0].kwargs["headers"]["Authorization"] == "Bearer fake-access-2"
    assert seen[-1]["access_token"] == "fake-access-2"


async def test_refresh_token_from_response_is_tried_first(client, eon):
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    eon.post(REFRESH_URL, payload=token_response(2))
    client.restore_session({
        "mfa": True, "access_token": "fake-access-0", "refresh_token": "fake-refresh-0",
        "expires_at": time.time() - 1,
    })

    assert await client.async_ensure_authenticated()
    assert [c.kwargs["json"]["token"] for c in calls(eon, REFRESH_URL)] == ["fake-refresh-0", "fake-access-0"]


async def test_401_refreshes_and_retries(client, eon):
    eon.get(WALLET_URL, status=401)
    eon.post(REFRESH_URL, payload=token_response(2))
    eon.get(WALLET_URL, payload={"ok": True})
    restored(client)

    assert await client.async_fetch_user_wallet() == {"ok": True}
    assert len(calls(eon, REFRESH_URL)) == 1 and calls(eon, LOGIN_URL) == []


async def test_concurrent_401s_refresh_once(client, eon):
    def wallet(url, **kwargs):
        # Like the real API: the old token is rejected, the new one accepted.
        if kwargs["headers"]["Authorization"] == "Bearer fake-access-2":
            return CallbackResult(payload={"ok": True})
        return CallbackResult(status=401)

    eon.get(WALLET_URL, callback=wallet, repeat=True)
    eon.post(REFRESH_URL, payload=token_response(2))
    restored(client)

    results = await asyncio.gather(*(client.async_fetch_user_wallet() for _ in range(5)))
    assert results == [{"ok": True}] * 5
    assert len(calls(eon, REFRESH_URL)) == 1


async def test_refresh_rejected_on_mfa_account_requires_reauth_without_login(client, eon):
    """No password login in the background: it would only email an unused code."""
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    restored(client, mfa=True, seconds_left=-10)
    seen = []
    client.set_session_listener(seen.append)

    assert not await client.async_ensure_authenticated()
    assert client.reauth_required
    assert calls(eon, LOGIN_URL) == []
    assert seen[-1] == {"mfa": True}

    # Later calls stay quiet too.
    assert await client.async_fetch_user_wallet() is None
    assert len(calls(eon, REFRESH_URL)) == 1 and calls(eon, LOGIN_URL) == []


async def test_refresh_rejected_without_mfa_falls_back_to_password(client, eon):
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    eon.post(LOGIN_URL, payload=token_response(3))
    restored(client, mfa=False, seconds_left=-10)

    assert await client.async_ensure_authenticated()
    assert not client.reauth_required
    assert client.export_session()["access_token"] == "fake-access-3"


async def test_background_login_hitting_mfa_requires_reauth_and_stops(client, eon):
    """An entry created before 2FA: one login attempt, then wait for the user."""
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())

    assert not await client.async_ensure_authenticated()
    assert client.reauth_required
    assert not await client.async_ensure_authenticated()
    assert len(calls(eon, LOGIN_URL)) == 1


async def test_background_bad_credentials_require_reauth(client, eon):
    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)

    assert not await client.async_ensure_authenticated()
    assert client.reauth_required


async def test_network_failure_keeps_session(client, eon):
    eon.post(REFRESH_URL, exception=aiohttp.ClientConnectionError("down"))
    eon.post(REFRESH_URL, payload=token_response(2))
    restored(client, seconds_left=-10)

    assert not await client.async_ensure_authenticated()
    assert not client.reauth_required
    assert await client.async_ensure_authenticated()
    assert calls(eon, LOGIN_URL) == []


async def test_background_login_network_failure_is_retried_later(client, eon):
    eon.post(LOGIN_URL, exception=aiohttp.ClientConnectionError("down"))
    eon.post(LOGIN_URL, payload=token_response())

    assert not await client.async_ensure_authenticated()
    assert not client.reauth_required
    assert await client.async_ensure_authenticated()


async def test_interactive_login_clears_reauth(client, eon):
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, payload=token_response(5))
    restored(client, seconds_left=-10)
    await client.async_ensure_authenticated()
    assert client.reauth_required

    assert await client.async_authenticate() is AuthResult.MFA_REQUIRED
    assert await client.async_submit_mfa_code("123456") is AuthResult.OK
    assert not client.reauth_required
    assert await client.async_ensure_authenticated()


# --- keep-alive -----------------------------------------------------------

async def test_keepalive_leaves_fresh_token_alone(client, eon):
    restored(client, seconds_left=3000)
    await client.async_keepalive()
    assert calls(eon, REFRESH_URL) == []


async def test_keepalive_refreshes_past_half_life(client, eon):
    eon.post(REFRESH_URL, payload=token_response(2))
    restored(client, seconds_left=1700)

    await client.async_keepalive()
    assert client.export_session()["access_token"] == "fake-access-2"
    await client.async_keepalive()
    assert len(calls(eon, REFRESH_URL)) == 1


async def test_keepalive_never_logs_in_and_does_not_hammer(client, eon):
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    restored(client, mfa=False, seconds_left=1700)

    await client.async_keepalive()
    await client.async_keepalive()
    assert len(calls(eon, REFRESH_URL)) == 1
    assert calls(eon, LOGIN_URL) == []
    assert not client.reauth_required
    assert client.export_session()["access_token"] == "fake-access-0"


async def test_keepalive_without_session_does_nothing(client, eon):
    await client.async_keepalive()
    assert eon.requests == {}


# --- secrets --------------------------------------------------------------

async def test_no_secrets_in_logs(client, eon, caplog):
    caplog.set_level(logging.DEBUG)
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, status=400, payload=INVALID_CODE)
    eon.post(MFA_URL, payload={**token_response(7), "refreshToken": "fake-refresh-7"})
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH)
    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)

    await client.async_authenticate()
    await client.async_submit_mfa_code("654321")
    await client.async_submit_mfa_code("123456")
    client._expires_at = 0
    await client.async_ensure_authenticated()
    await client.async_authenticate()

    for secret in (PASSWORD, "123456", "654321", "fake-access-7", "fake-refresh-7", CHALLENGE_UUID, "u***@example.com"):
        assert secret not in caplog.text
