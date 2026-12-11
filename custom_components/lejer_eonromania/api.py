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

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Dict, List, Any, Callable
from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import (
    URLS, HEADERS_POST,
    KEY_CITIREINDEX, KEY_CONVENTIECONSUM, KEY_COMPARAREANUALAGRAFIC,
    KEY_ARHIVA, KEY_FACTURASOLD, KEY_FACTURASOLD_PROSUM,
    KEY_PROSUMER_INVOICES, KEY_PAID_INVOICES, KEY_RESCHEDULING_PLANS,
    KEY_PAYMENT_NOTICES, KEY_PAYMENTS, KEY_DATEUSER,
    API_CODE_MFA_REQUIRED, API_CODE_MFA_INVALID, API_CODE_INVALID_HEADER,
    API_CODE_BAD_CREDENTIALS, AUTH_TIMEOUT, TOKEN_DEFAULT_LIFETIME,
    TOKEN_EXPIRY_MARGIN, MFA_DEFAULT_VALIDITY,
)

_LOGGER = logging.getLogger(__name__)


class AuthResult(Enum):
    """Outcome of an authentication request."""

    OK = "ok"
    MFA_REQUIRED = "mfa_required"
    INVALID_AUTH = "invalid_auth"
    INVALID_CODE = "invalid_code"
    EXPIRED_CODE = "expired_code"
    CONNECTION_ERROR = "connection_error"
    ERROR = "error"


@dataclass
class MfaChallenge:
    """A pending two-factor challenge started by a password login."""

    uuid: str
    method: str = "EMAIL"
    recipient: str = ""
    validity: int = MFA_DEFAULT_VALIDITY
    issued_at: float = field(default_factory=time.time)

    @property
    def expired(self) -> bool:
        """True once the validity window reported by the API has passed."""
        return time.time() >= self.issued_at + self.validity


def _as_int(value: Any, default: int) -> int:
    """Convert an API value to a positive int, falling back to a default."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


class EonApiClient:
    """Class for communicating with the E-ON Romania API."""

    def __init__(self, session: ClientSession, username: str, password: str):
        """Initialize the API client."""
        self._session = session
        self._username = username
        self._password = password
        self._token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._expires_at: float = 0.0
        self._lifetime: int = TOKEN_DEFAULT_LIFETIME
        # Bumped on every token change, so concurrent requests that all got a
        # 401 renew the token only once.
        self._generation: int = 0
        self._auth_lock = asyncio.Lock()
        self._mfa_challenge: Optional[MfaChallenge] = None
        # True once the account is known to require a verification code. A
        # background password login is then pointless (it would only send a
        # code nobody is waiting for), so the user is asked to reauthenticate.
        self._mfa_account: bool = False
        self._reauth_required: bool = False
        self._keepalive_failed_generation: int = -1
        self._session_listener: Optional[Callable[[dict], None]] = None

    # ------------------------------------------------------------------
    # Session state
    # ------------------------------------------------------------------

    @property
    def mfa_challenge(self) -> Optional[MfaChallenge]:
        """Return the pending two-factor challenge, if any."""
        return self._mfa_challenge

    @property
    def reauth_required(self) -> bool:
        """True when the session is gone and only the user can restore it."""
        return self._reauth_required

    def set_session_listener(self, listener: Optional[Callable[[dict], None]]) -> None:
        """Register a callback invoked with the session data whenever it changes."""
        self._session_listener = listener

    def export_session(self) -> dict:
        """Return the session data to persist across restarts."""
        data: dict = {"mfa": self._mfa_account}
        if self._token:
            data["access_token"] = self._token
            data["expires_at"] = self._expires_at
            data["lifetime"] = self._lifetime
            if self._refresh_token:
                data["refresh_token"] = self._refresh_token
        return data

    def restore_session(self, data: Optional[dict]) -> None:
        """Load session data previously returned by export_session."""
        if not isinstance(data, dict):
            return
        self._mfa_account = bool(data.get("mfa"))
        token = data.get("access_token")
        if not token or not isinstance(token, str):
            return
        self._token = token
        refresh_token = data.get("refresh_token")
        self._refresh_token = refresh_token if isinstance(refresh_token, str) else None
        self._lifetime = _as_int(data.get("lifetime"), TOKEN_DEFAULT_LIFETIME)
        try:
            self._expires_at = float(data.get("expires_at") or 0)
        except (TypeError, ValueError):
            self._expires_at = 0.0
        self._generation += 1
        self._reauth_required = False

    def _notify_session_changed(self) -> None:
        if self._session_listener is None:
            return
        try:
            self._session_listener(self.export_session())
        except Exception:  # noqa: BLE001 - a listener must never break authentication
            _LOGGER.exception("Could not persist the E-ON session.")

    def _apply_token_response(self, data: Any) -> bool:
        """Store the tokens from a login, verification or refresh response."""
        if not isinstance(data, dict):
            return False
        token = data.get("accessToken") or data.get("access_token") or data.get("token")
        if not token or not isinstance(token, str):
            return False
        self._token = token
        refresh_token = data.get("refreshToken") or data.get("refresh_token")
        if isinstance(refresh_token, str) and refresh_token:
            self._refresh_token = refresh_token
        self._lifetime = _as_int(
            data.get("expiresIn") or data.get("expires_in"), TOKEN_DEFAULT_LIFETIME
        )
        self._expires_at = time.time() + self._lifetime
        self._generation += 1
        self._reauth_required = False
        self._notify_session_changed()
        return True

    def _clear_tokens(self) -> None:
        had_token = self._token is not None
        self._token = None
        self._refresh_token = None
        self._expires_at = 0.0
        if had_token:
            self._generation += 1

    def _require_reauth(self, reason: str) -> None:
        """Drop the session and flag that the user has to log in again."""
        self._clear_tokens()
        self._mfa_challenge = None
        if not self._reauth_required:
            _LOGGER.warning("E-ON session can no longer be renewed automatically: %s", reason)
        self._reauth_required = True
        self._notify_session_changed()

    def _seconds_left(self) -> float:
        return self._expires_at - time.time()

    # ------------------------------------------------------------------
    # Authentication requests
    # ------------------------------------------------------------------

    async def _post_auth(self, url: str, payload: dict) -> tuple:
        """POST to an authentication endpoint.

        Returns (status, body). Status 0 means the request never completed.
        Bodies are never logged: they hold tokens, challenge ids and recipients.
        """
        try:
            async with self._session.post(
                url, json=payload, headers=HEADERS_POST,
                timeout=ClientTimeout(total=AUTH_TIMEOUT),
            ) as resp:
                status = resp.status
                text = await resp.text()
        except (ClientError, asyncio.TimeoutError, OSError) as err:
            _LOGGER.warning("Could not reach the E-ON auth API: %s", type(err).__name__)
            return 0, {}
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = {}
        return status, data if isinstance(data, dict) else {}

    @staticmethod
    def _is_transient(status: int) -> bool:
        return status == 0 or status == 429 or status >= 500

    async def async_authenticate(self) -> AuthResult:
        """Log in with username and password.

        Returns MFA_REQUIRED when the account needs a verification code; the
        code has then been sent and the challenge is available as mfa_challenge.
        """
        async with self._auth_lock:
            return await self._password_login()

    async def async_login(self) -> bool:
        """Obtain a new authentication token (True only when fully logged in)."""
        return await self.async_authenticate() is AuthResult.OK

    async def _password_login(self) -> AuthResult:
        self._mfa_challenge = None
        payload = {
            "username": self._username,
            "password": self._password,
            "rememberMe": True,
        }
        status, data = await self._post_auth(URLS["login"], payload)
        if self._is_transient(status):
            return AuthResult.CONNECTION_ERROR

        if status == 200:
            if self._apply_token_response(data):
                _LOGGER.debug("Token obtained successfully.")
                return AuthResult.OK
            _LOGGER.error("Login succeeded but the response held no access token.")
            return AuthResult.ERROR

        code = str(data.get("code") or "")
        if code == API_CODE_MFA_REQUIRED:
            uuid = data.get("description")
            if not uuid or not isinstance(uuid, str):
                _LOGGER.error("Two-factor challenge without an identifier.")
                return AuthResult.ERROR
            self._mfa_account = True
            self._mfa_challenge = MfaChallenge(
                uuid=uuid,
                method=str(data.get("secondFactorType") or "EMAIL"),
                recipient=str(data.get("secondFactorRecipient") or ""),
                validity=_as_int(data.get("secondFactorValidity"), MFA_DEFAULT_VALIDITY),
            )
            _LOGGER.debug("Login requires a verification code (%s).", self._mfa_challenge.method)
            return AuthResult.MFA_REQUIRED

        if code == API_CODE_BAD_CREDENTIALS or status in (401, 403):
            _LOGGER.error("Login rejected: bad credentials (status=%s, code=%s).", status, code)
            return AuthResult.INVALID_AUTH

        if code == API_CODE_INVALID_HEADER:
            _LOGGER.error(
                "Login rejected: E-ON no longer accepts this request format "
                "(code %s). The integration needs an update.", code
            )
        else:
            _LOGGER.error("Login error (status=%s, code=%s).", status, code)
        return AuthResult.ERROR

    async def async_submit_mfa_code(self, code: str) -> AuthResult:
        """Finish a login by submitting the verification code."""
        async with self._auth_lock:
            challenge = self._mfa_challenge
            if challenge is None:
                return AuthResult.EXPIRED_CODE
            status, data = await self._post_auth(
                URLS["mfa_login"], {"uuid": challenge.uuid, "code": code}
            )
            if self._is_transient(status):
                return AuthResult.CONNECTION_ERROR
            if status == 200 and self._apply_token_response(data):
                self._mfa_challenge = None
                _LOGGER.debug("Verification code accepted.")
                return AuthResult.OK

            api_code = str(data.get("code") or "")
            _LOGGER.warning("Verification failed (status=%s, code=%s).", status, api_code)
            if api_code == API_CODE_MFA_INVALID:
                # The API answers the same for a wrong and for an expired code;
                # the validity window tells them apart.
                return AuthResult.EXPIRED_CODE if challenge.expired else AuthResult.INVALID_CODE
            return AuthResult.ERROR

    async def async_resend_mfa_code(self) -> AuthResult:
        """Send a new verification code.

        Uses the resend endpoint while a challenge is pending; if that is
        refused (or no challenge exists) it starts a new login, which also
        sends a code. Returns MFA_REQUIRED when a new code is on its way.
        """
        async with self._auth_lock:
            challenge = self._mfa_challenge
            if challenge is not None:
                payload = {
                    "uuid": challenge.uuid,
                    "secondFactorValidity": None,
                    "type": challenge.method,
                    "action": "AUTHORIZATION",
                    "recipient": None,
                }
                status, data = await self._post_auth(URLS["mfa_resend"], payload)
                if self._is_transient(status):
                    return AuthResult.CONNECTION_ERROR
                if status == 200:
                    self._mfa_challenge = MfaChallenge(
                        uuid=str(data.get("uuid") or challenge.uuid),
                        method=challenge.method,
                        recipient=str(data.get("recipient") or challenge.recipient),
                        validity=_as_int(data.get("secondFactorValidity"), challenge.validity),
                    )
                    return AuthResult.MFA_REQUIRED
                _LOGGER.debug("Resend refused (status=%s); starting a new login.", status)
            return await self._password_login()

    async def _refresh(self) -> AuthResult:
        """Exchange the current session for a new token (no password, no code)."""
        candidates = [t for t in (self._refresh_token, self._token) if t]
        result = AuthResult.INVALID_AUTH
        for candidate in dict.fromkeys(candidates):
            status, data = await self._post_auth(URLS["refresh_token"], {"token": candidate})
            if self._is_transient(status):
                return AuthResult.CONNECTION_ERROR
            if status == 200 and self._apply_token_response(data):
                _LOGGER.debug("Token refreshed.")
                return AuthResult.OK
            _LOGGER.debug(
                "Token refresh refused (status=%s, code=%s).", status, data.get("code")
            )
        return result

    async def _renew_locked(self) -> bool:
        """Get a usable token: refresh first, password login as a last resort.

        Must be called with the auth lock held.
        """
        if self._reauth_required:
            return False

        if self._token:
            result = await self._refresh()
            if result is AuthResult.OK:
                return True
            if result is AuthResult.CONNECTION_ERROR:
                return False

        if self._mfa_account:
            self._require_reauth("a new verification code is needed")
            return False

        result = await self._password_login()
        if result is AuthResult.OK:
            return True
        if result is AuthResult.MFA_REQUIRED:
            # Nobody is there to type the code that was just sent.
            self._require_reauth("the account requires a verification code")
        elif result is AuthResult.INVALID_AUTH:
            self._require_reauth("the saved credentials were rejected")
        return False

    async def async_ensure_authenticated(self) -> bool:
        """Make sure a token is available, renewing it when needed."""
        return await self._ensure_token()

    async def async_keepalive(self) -> None:
        """Refresh the token ahead of expiry so the session never lapses.

        Only ever refreshes; it never logs in and never triggers a code.
        """
        async with self._auth_lock:
            if not self._token or self._reauth_required:
                return
            if self._keepalive_failed_generation == self._generation:
                return
            if self._seconds_left() > max(self._lifetime / 2, TOKEN_EXPIRY_MARGIN):
                return
            generation = self._generation
            if await self._refresh() is AuthResult.INVALID_AUTH:
                self._keepalive_failed_generation = generation

    async def async_fetch_dateuser_data(self, cod_incasare: str) -> Optional[dict]:
        """Fetch user contract data."""
        return await self._request_with_token(
            "GET",
            URLS["dateuser"].format(cod_incasare=cod_incasare),
            "Error fetching user data."
        )

    async def async_fetch_citireindex_data(self, cod_incasare: str) -> Optional[dict]:
        """Fetch current index data."""
        return await self._request_with_token(
            "GET",
            URLS["citireindex"].format(cod_incasare=cod_incasare),
            "Error fetching current index."
        )

    async def async_fetch_conventieconsum_data(self, cod_incasare: str) -> Optional[dict]:
        """Fetch consumption convention data."""
        return await self._request_with_token(
            "GET",
            URLS["conventieconsum"].format(cod_incasare=cod_incasare),
            "Error fetching consumption convention."
        )

    async def async_fetch_comparareanualagrafic_data(self, cod_incasare: str) -> Optional[dict]:
        """Fetch annual graphic comparison data."""
        return await self._request_with_token(
            "GET",
            URLS["comparareanualagrafic"].format(cod_incasare=cod_incasare),
            "Error fetching annual graphic comparison."
        )

    async def async_fetch_arhiva_data(self, cod_incasare: str) -> Optional[dict]:
        """Fetch archive data."""
        return await self._request_with_token(
            "GET",
            URLS["arhiva"].format(cod_incasare=cod_incasare),
            "Error fetching archive data."
        )

    async def async_fetch_facturasold_data(self, cod_incasare: str) -> Optional[dict]:
        """Fetch invoice balance data."""
        return await self._request_with_token(
            "GET",
            URLS["facturasold"].format(cod_incasare=cod_incasare),
            "Error fetching invoice balance."
        )

    async def async_fetch_account_contracts_list(self) -> Optional[dict]:
        """Fetch account contracts list using list-with-subcontracts."""
        return await self._request_with_token(
            "GET",
            URLS["account_contracts_list"],
            "Error fetching account contracts list."
        )

    async def async_fetch_unread_messages(self) -> Optional[dict]:
        """Fetch count of unread messages."""
        return await self._request_with_token(
            "GET",
            URLS["unread_messages"],
            "Error fetching unread messages count."
        )

    async def async_fetch_current_date(self) -> Optional[dict]:
        """Fetch current date from API."""
        return await self._request_with_token(
            "GET",
            URLS["current_date"],
            "Error fetching current date."
        )

    async def async_fetch_invoice_balance(self, cod_incasare: str) -> Optional[dict]:
        """Fetch invoice balance with subcontracts."""
        return await self._request_with_token(
            "GET",
            URLS["invoice_balance"].format(cod_incasare=cod_incasare),
            "Error fetching invoice balance (with subcontracts)."
        )

    async def async_fetch_invoice_balance_prosum(self, cod_incasare: str) -> Optional[dict]:
        """Fetch prosumer invoice balance."""
        return await self._request_with_token(
            "GET",
            URLS["invoice_balance_prosum"].format(cod_incasare=cod_incasare),
            "Error fetching prosumer balance."
        )

    async def async_fetch_invoices_list_paid(self, cod_incasare: str) -> Optional[dict]:
        """Fetch paid invoices list (page 1)."""
        return await self._request_with_token(
            "GET",
            URLS["invoices_list_paid"].format(cod_incasare=cod_incasare),
            "Error fetching paid invoices."
        )

    async def async_fetch_rescheduling_plans(self, cod_incasare: str) -> Optional[dict]:
        """Fetch rescheduling plans."""
        return await self._request_with_token(
            "GET",
            URLS["rescheduling_plans"].format(cod_incasare=cod_incasare),
            "Error fetching rescheduling plans."
        )

    async def async_fetch_invoices_list_prosum(self, cod_incasare: str) -> Optional[dict]:
        """Fetch prosumer invoices list."""
        return await self._request_with_token(
            "GET",
            URLS["invoices_list_prosum"].format(cod_incasare=cod_incasare),
            "Error fetching prosumer invoices."
        )
    
    async def async_fetch_payment_notices(self, cod_incasare: str) -> Optional[dict]:
        """Fetch payment notices."""
        return await self._request_with_token(
            "GET",
            URLS["payment_notices"].format(cod_incasare=cod_incasare),
            "Error fetching payment notices."
        )

    async def async_fetch_user_wallet(self) -> Optional[dict]:
        """Fetch user wallet data."""
        return await self._request_with_token(
            "GET",
            URLS["user_wallet"],
            "Error fetching user wallet."
        )

    async def async_fetch_payments_data(self, cod_incasare: str) -> List[dict]:
        """Fetch all payment records with manual pagination."""
        if not await self._ensure_token():
            return []

        results = []
        page = 1
        while True:
            url = URLS["payments_list"].format(cod_incasare=cod_incasare, page=page)
            
            generation = self._generation
            data, status = await self._do_request("GET", url)
            
            if status == 401:
                 # Retry logic
                 if await self._renew_after_401(generation):
                     data, status = await self._do_request("GET", url)
                 else:
                     break
            
            if status != 200 or not data:
                break

            chunk = data.get("list", [])
            results.extend(chunk)

            if not data.get("hasNext", False):
                break
            page += 1

        return results

    async def async_trimite_index(self, account_contract: str, ablbelnr: str, index_value: int) -> Optional[dict]:
        """Send meter reading to API."""
        payload = {
            "accountContract": account_contract,
            "channel": "WEBSITE",
            "indexes": [{"ablbelnr": ablbelnr, "indexValue": index_value}],
        }
        return await self._request_with_token(
            "POST",
            URLS["trimite_index"],
            "Error sending index.",
            json_data=payload
        )

    async def async_get_invoice_pdf(self, cod_incasare: str, invoice_number: str) -> Optional[bytes]:
        """Download invoice PDF."""
        url = URLS["download_invoice"].format(cod_incasare=cod_incasare, invoice_number=invoice_number)
        
        if not await self._ensure_token():
            return None

        headers = {**HEADERS_POST}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        try:
            async with self._session.get(url, headers=headers) as resp:
                if resp.status == 200:
                    return await resp.read()
                else:
                    _LOGGER.error("Error downloading PDF. Status=%s", resp.status)
                    return None
        except Exception as e:
            _LOGGER.error("Error downloading PDF: %s", e)
            return None

    async def _ensure_token(self) -> bool:
        """Ensure a valid token exists."""
        if self._token and self._seconds_left() > TOKEN_EXPIRY_MARGIN:
            return True
        async with self._auth_lock:
            if self._token and self._seconds_left() > TOKEN_EXPIRY_MARGIN:
                return True
            return await self._renew_locked()

    async def _renew_after_401(self, generation: int) -> bool:
        """Renew the token after a 401, unless another request already did."""
        async with self._auth_lock:
            if self._token and self._generation != generation:
                return True
            return await self._renew_locked()

    async def _request_with_token(self, method: str, url: str, on_error: str, json_data: dict = None) -> Optional[Any]:
        """Execute request with automatic token refresh."""
        if not await self._ensure_token():
            return None

        # First attempt
        generation = self._generation
        resp_data, status = await self._do_request(method, url, json_data)
        if status != 401:
            return resp_data

        # Retry logic for 401
        _LOGGER.debug("%s (Status 401) -> Refreshing token...", on_error)
        if not await self._renew_after_401(generation):
            return None

        resp_data, status = await self._do_request(method, url, json_data)
        if status == 401:
            _LOGGER.error("%s (Status 401 persistent) -> Abort.", on_error)
            return None

        return resp_data

    async def _do_request(self, method: str, url: str, json_data: dict = None):
        """Perform the actual HTTP request."""
        headers = {**HEADERS_POST}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        try:
            async with self._session.request(method, url, headers=headers, json=json_data) as resp:
                if resp.status == 200:
                    try:
                        return (await resp.json()), resp.status
                    except Exception:
                        return (await resp.text()), resp.status
                else:
                    text = await resp.text()
                    if resp.status != 401:
                         _LOGGER.error("%s %s failed. Status=%s, Response=%s", method, url, resp.status, text)
                    return None, resp.status
        except Exception as e:
            _LOGGER.error("Request error %s %s: %s", method, url, e)
            return None, 0
