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

"""Shared fixtures and fake E-ON API responses. No real credentials or tokens."""

import re

import pytest
from aioresponses import aioresponses

from custom_components.lejer_eonromania.const import BASE_URL, URLS

USERNAME = "user@example.com"
PASSWORD = "test-password"
CONTRACT = "001234567890"

LOGIN_URL = URLS["login"]
REFRESH_URL = URLS["refresh_token"]
MFA_URL = URLS["mfa_login"]
RESEND_URL = URLS["mfa_resend"]
WALLET_URL = URLS["user_wallet"]
DATA_URLS = re.compile(rf"^{re.escape(BASE_URL)}/(partners|meterreadings|invoices|messaging|utils)/.*$")

CHALLENGE_UUID = "11111111-2222-3333-4444-555555555555"


def token_response(n: int = 1, expires_in: int = 3600) -> dict:
    """A login / verification / refresh success body."""
    return {"accessToken": f"fake-access-{n}", "expiresIn": expires_in}


def mfa_required_response(uuid: str = CHALLENGE_UUID, validity: int = 60) -> dict:
    """The body the API returns (HTTP 400) when a verification code is needed."""
    return {
        "code": "6054",
        "description": uuid,
        "secondFactorType": "EMAIL",
        "secondFactorAlternativeType": "SMS",
        "secondFactorRecipient": "u***@example.com",
        "secondFactorValidity": validity,
    }


BAD_CREDENTIALS = {"code": "6101", "description": "Bad credentials", "secondFactorAlternativeType": None}
INVALID_CODE = {"code": "6055", "description": "Invalid second factor auth", "secondFactorAlternativeType": None}
INVALID_REFRESH = {"code": "6047", "description": "Invalid refresh token", "secondFactorAlternativeType": None}
INVALID_HEADER = {"code": "6075", "description": "Missing or invalid header", "secondFactorAlternativeType": None}


def calls(mock: aioresponses, url: str, method: str = "POST") -> list:
    """Requests recorded for a URL."""
    return [
        request
        for (verb, target), requests in mock.requests.items()
        if verb == method and str(target) == url
        for request in requests
    ]


def mock_data_endpoints(mock: aioresponses) -> None:
    """Answer every data endpoint with one contract and otherwise empty data."""
    mock.get(
        URLS["account_contracts_list"],
        payload=[{"contractDetails": {"accountContract": CONTRACT}}],
        repeat=True,
    )
    mock.get(WALLET_URL, payload={}, repeat=True)
    mock.get(DATA_URLS, payload={}, repeat=True)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration from custom_components."""
    yield


@pytest.fixture
def eon():
    """Intercept all HTTP traffic; unmatched requests fail as connection errors."""
    with aioresponses() as mock:
        yield mock
