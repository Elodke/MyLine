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

"""Home Assistant level tests: config flow, reauthentication, setup and restart."""

import time
from datetime import timedelta

import aiohttp
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry, async_fire_time_changed,
)

from custom_components.lejer_eonromania.const import DOMAIN

from .conftest import (
    BAD_CREDENTIALS, CONTRACT, INVALID_CODE, INVALID_REFRESH, LOGIN_URL, MFA_URL,
    PASSWORD, REFRESH_URL, RESEND_URL, USERNAME, calls, mfa_required_response,
    mock_data_endpoints, token_response,
)

USER_INPUT = {"username": USERNAME, "password": PASSWORD, "update_interval": 3600}


def session_data(seconds_left=3600, mfa=True):
    return {
        "mfa": mfa,
        "access_token": "fake-access-0",
        "expires_at": time.time() + seconds_left,
        "lifetime": 3600,
    }


def make_entry(hass, session=None, **kwargs):
    data = {"username": USERNAME, "password": PASSWORD, "update_interval": 3600}
    if session is not None:
        data["session"] = session
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USERNAME, title=USERNAME, data=data, **kwargs)
    entry.add_to_hass(hass)
    return entry


async def start_user_flow(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)


def reauth_flows(hass):
    return [
        flow for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == config_entries.SOURCE_REAUTH
    ]


# --- initial setup --------------------------------------------------------

async def test_setup_without_mfa(hass, eon):
    """Accounts that are not asked for a code keep working as before."""
    eon.post(LOGIN_URL, payload=token_response())
    mock_data_endpoints(eon)

    result = await start_user_flow(hass)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == USERNAME
    assert result["data"]["username"] == USERNAME
    assert result["data"]["password"] == PASSWORD
    assert result["data"]["session"]["access_token"] == "fake-access-1"
    assert result["data"]["session"]["mfa"] is False
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED
    # The flow's session is reused by setup: exactly one login in total.
    assert len(calls(eon, LOGIN_URL)) == 1


async def test_setup_with_mfa(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(validity=90))
    eon.post(MFA_URL, payload=token_response(2))
    mock_data_endpoints(eon)

    result = await start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "mfa"
    assert result["description_placeholders"] == {
        "method": "EMAIL", "recipient": "u***@example.com", "validity": "90",
    }

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": " 123 456 "})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["session"]["access_token"] == "fake-access-2"
    assert result["data"]["session"]["mfa"] is True
    assert calls(eon, MFA_URL)[0].kwargs["json"]["code"] == "123456"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED
    assert len(calls(eon, LOGIN_URL)) == 1  # no second login, so no second code
    assert hass.states.async_all("sensor")  # data was fetched and entities created


async def test_mfa_wrong_format_is_not_sent(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    result = await start_user_flow(hass)

    for bad in ("", "12345", "1234567", "12a456"):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": bad})
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "mfa"
        assert result["errors"] == {"code": "invalid_code_format"}
    assert calls(eon, MFA_URL) == []


async def test_mfa_invalid_then_valid_code(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, status=400, payload=INVALID_CODE)
    eon.post(MFA_URL, payload=token_response())
    mock_data_endpoints(eon)
    result = await start_user_flow(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
    assert result["step_id"] == "mfa" and result["errors"] == {"base": "invalid_code"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_mfa_expired_code_then_resend(hass, eon, freezer):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(validity=60))
    eon.post(MFA_URL, status=400, payload=INVALID_CODE)
    eon.post(RESEND_URL, payload={"uuid": "new-uuid"})
    eon.post(MFA_URL, payload=token_response())
    mock_data_endpoints(eon)
    result = await start_user_flow(hass)

    freezer.tick(timedelta(seconds=120))
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["step_id"] == "mfa" and result["errors"] == {"base": "expired_code"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"resend": True})
    assert result["step_id"] == "mfa" and result["errors"] == {"base": "code_resent"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "654321"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert calls(eon, MFA_URL)[-1].kwargs["json"] == {"uuid": "new-uuid", "code": "654321"}


async def test_mfa_network_failure(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    eon.post(MFA_URL, exception=aiohttp.ClientConnectionError("down"))
    result = await start_user_flow(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    assert result["step_id"] == "mfa" and result["errors"] == {"base": "connection_error"}


async def test_bad_credentials(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)
    result = await start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    assert result["errors"] == {"base": "auth_failed"}


async def test_network_failure(hass, eon):
    eon.post(LOGIN_URL, exception=aiohttp.ClientConnectionError("down"))
    result = await start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "connection_error"}


async def test_already_configured_sends_no_code(hass, eon):
    make_entry(hass, session_data())
    result = await start_user_flow(hass)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert calls(eon, LOGIN_URL) == []


# --- restart, expiry, reauthentication ------------------------------------

async def test_restart_reuses_saved_session(hass, eon):
    mock_data_endpoints(eon)
    entry = make_entry(hass, session_data())

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert calls(eon, LOGIN_URL) == [] and calls(eon, REFRESH_URL) == []


async def test_restart_with_expired_token_refreshes_and_saves(hass, eon):
    eon.post(REFRESH_URL, payload=token_response(2))
    mock_data_endpoints(eon)
    entry = make_entry(hass, session_data(seconds_left=-60))

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["session"]["access_token"] == "fake-access-2"
    assert entry.data["password"] == PASSWORD
    assert calls(eon, LOGIN_URL) == []


async def test_existing_entry_without_mfa_still_logs_in(hass, eon):
    """An entry created by an older version has no saved session."""
    eon.post(LOGIN_URL, payload=token_response())
    mock_data_endpoints(eon)
    entry = make_entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["session"]["access_token"] == "fake-access-1"
    assert reauth_flows(hass) == []


async def test_existing_entry_hitting_mfa_starts_reauth(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    entry = make_entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1
    assert entry.data["session"] == {"mfa": True}
    assert len(calls(eon, LOGIN_URL)) == 1


async def test_setup_network_failure_is_retried_not_reauth(hass, eon):
    entry = make_entry(hass)  # no session, and the login cannot connect

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert reauth_flows(hass) == []


async def test_session_lost_while_running_starts_reauth(hass, eon, freezer):
    mock_data_endpoints(eon)
    eon.post(REFRESH_URL, status=400, payload=INVALID_REFRESH, repeat=True)
    entry = make_entry(hass, session_data(seconds_left=7000) | {"lifetime": 7200})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    freezer.tick(timedelta(seconds=7300))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(reauth_flows(hass)) == 1
    assert calls(eon, LOGIN_URL) == []  # no code was requested behind the user's back
    assert "access_token" not in entry.data["session"]


async def test_keepalive_refreshes_while_running(hass, eon, freezer):
    mock_data_endpoints(eon)
    eon.post(REFRESH_URL, payload=token_response(2))
    entry = make_entry(hass, session_data(seconds_left=3600), options={"update_interval": 86400})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    freezer.tick(timedelta(seconds=2100))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.data["session"]["access_token"] == "fake-access-2"
    assert calls(eon, LOGIN_URL) == []


async def test_reauth_flow(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=mfa_required_response())
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flow = reauth_flows(hass)[0]
    assert flow["step_id"] == "reauth_confirm"

    # Nothing is sent until the user submits the form.
    assert len(calls(eon, LOGIN_URL)) == 1

    eon.post(LOGIN_URL, status=400, payload=mfa_required_response(uuid="reauth-uuid"))
    eon.post(MFA_URL, payload=token_response(9))
    mock_data_endpoints(eon)

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "mfa"
    assert calls(eon, LOGIN_URL)[-1].kwargs["json"]["password"] == PASSWORD  # saved password kept

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["session"]["access_token"] == "fake-access-9"
    assert entry.data["username"] == USERNAME and entry.data["update_interval"] == 3600
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_reauth_with_new_password(hass, eon):
    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)
    entry = make_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flow = reauth_flows(hass)[0]

    eon.post(LOGIN_URL, status=400, payload=BAD_CREDENTIALS)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "reauth_confirm" and result["errors"] == {"base": "auth_failed"}

    eon.post(LOGIN_URL, payload=token_response(4))
    mock_data_endpoints(eon)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "new-password"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new-password"
    assert entry.state is ConfigEntryState.LOADED


# --- regression: everything else still works ------------------------------

async def test_all_platforms_load_and_unload(hass, eon):
    mock_data_endpoints(eon)
    entry = make_entry(hass, session_data())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    assert CONTRACT in coordinator.data["data_per_contract"]
    assert set(coordinator.data["data_per_contract"][CONTRACT]) == {
        "dateuser", "citireindex", "conventieconsum", "comparareanualagrafic", "arhiva",
        "facturasold", "facturasold_prosum", "prosumer_invoices_list", "paid_invoices_list",
        "rescheduling_plans", "payment_notices", "payments",
    }

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_update_interval(hass, eon):
    mock_data_endpoints(eon)
    from_setup = make_entry(hass, session_data())
    assert await hass.config_entries.async_setup(from_setup.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][from_setup.entry_id]["coordinator"]
    assert coordinator.update_interval == timedelta(seconds=3600)

    hass.config_entries.async_update_entry(from_setup, options={"update_interval": 900})
    assert await hass.config_entries.async_reload(from_setup.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][from_setup.entry_id]["coordinator"]
    assert coordinator.update_interval == timedelta(seconds=900)


async def test_options_flow_keeps_session(hass, eon):
    mock_data_endpoints(eon)
    entry = make_entry(hass, session_data())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"username": USERNAME, "password": PASSWORD, "update_interval": 1800}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"update_interval": 1800}
    assert entry.data["session"]["access_token"] == "fake-access-0"

    # Changing the password invalidates the saved session.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"username": USERNAME, "password": "other", "update_interval": 1800}
    )
    assert "session" not in entry.data
    assert entry.data["password"] == "other"
