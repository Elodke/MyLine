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

"""ConfigFlow for E-ON Romania integration."""

import logging
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DOMAIN, DEFAULT_UPDATE_INTERVAL, DEFAULT_USER, DEFAULT_PASS,
    CONF_USERNAME, CONF_PASSWORD, CONF_UPDATE_INTERVAL, CONF_SESSION,
    MFA_CODE_LENGTH,
)
from .api import AuthResult, EonApiClient

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
CONF_RESEND = "resend"

# AuthResult -> translation key under config.error
_ERRORS = {
    AuthResult.INVALID_AUTH: "auth_failed",
    AuthResult.CONNECTION_ERROR: "connection_error",
    AuthResult.INVALID_CODE: "invalid_code",
    AuthResult.EXPIRED_CODE: "expired_code",
    AuthResult.ERROR: "unknown",
}


class EonRomaniaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle ConfigFlow for E-ON Romania."""

    VERSION = 1

    def __init__(self):
        """Initialize the flow."""
        self._client = None
        self._username = None
        self._password = None
        self._update_interval = DEFAULT_UPDATE_INTERVAL
        self._reauth_entry = None

    async def _async_authenticate(self, errors):
        """Log in with the collected credentials.

        Returns the next flow step on success or when a code is needed, and
        None (with errors filled in) when the form has to be shown again.
        """
        session = async_get_clientsession(self.hass)
        self._client = EonApiClient(session, self._username, self._password)
        result = await self._client.async_authenticate()
        if result is AuthResult.OK:
            return self._async_finish()
        if result is AuthResult.MFA_REQUIRED:
            return await self.async_step_mfa()
        errors["base"] = _ERRORS.get(result, "unknown")
        return None

    @callback
    def _async_finish(self):
        """Create or update the entry once fully authenticated."""
        session_data = self._client.export_session()
        if self._reauth_entry is not None:
            return self.async_update_reload_and_abort(
                self._reauth_entry,
                data={
                    **self._reauth_entry.data,
                    CONF_PASSWORD: self._password,
                    CONF_SESSION: session_data,
                },
            )
        return self.async_create_entry(
            title=f"{self._username}",
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_UPDATE_INTERVAL: self._update_interval,
                CONF_SESSION: session_data,
            },
        )

    async def async_step_user(self, user_input=None):
        """Handle the initial step."""
        errors = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._update_interval = user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)

            # Check for duplicates before logging in, so no code is sent for
            # an account that is already configured.
            await self.async_set_unique_id(self._username)
            self._abort_if_unique_id_configured()

            result = await self._async_authenticate(errors)
            if result is not None:
                return result
            _LOGGER.error("Auth failed for user %s", self._username)

        data_schema = vol.Schema({
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Optional(CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL): int,
        })

        return self.async_show_form(step_id="user", data_schema=data_schema, errors=errors)

    async def async_step_mfa(self, user_input=None):
        """Ask for the verification code sent by E-ON."""
        errors = {}

        if user_input is not None:
            code = "".join(str(user_input.get(CONF_CODE, "")).split())
            if user_input.get(CONF_RESEND):
                result = await self._client.async_resend_mfa_code()
                if result is AuthResult.OK:
                    # A fresh login went through without asking for a code.
                    return self._async_finish()
                if result is AuthResult.MFA_REQUIRED:
                    errors["base"] = "code_resent"
                else:
                    errors["base"] = _ERRORS.get(result, "unknown")
            elif len(code) != MFA_CODE_LENGTH or not code.isdigit():
                errors[CONF_CODE] = "invalid_code_format"
            else:
                result = await self._client.async_submit_mfa_code(code)
                if result is AuthResult.OK:
                    return self._async_finish()
                errors["base"] = _ERRORS.get(result, "unknown")

        challenge = self._client.mfa_challenge
        data_schema = vol.Schema({
            vol.Optional(CONF_CODE, default=""): str,
            vol.Optional(CONF_RESEND, default=False): bool,
        })
        return self.async_show_form(
            step_id="mfa",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "method": challenge.method if challenge else "",
                "recipient": (challenge.recipient if challenge else "") or self._username,
                "validity": str(challenge.validity) if challenge else "",
            },
        )

    async def async_step_reauth(self, entry_data):
        """Start reauthentication after the session could not be renewed."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        self._username = entry_data[CONF_USERNAME]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Confirm the password; submitting sends a new verification code."""
        errors = {}

        if user_input is not None:
            # An empty field keeps the saved password.
            self._password = user_input.get(CONF_PASSWORD) or self._reauth_entry.data[CONF_PASSWORD]
            result = await self._async_authenticate(errors)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={"username": self._username},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return EonRomaniaOptionsFlow(config_entry)


class EonRomaniaOptionsFlow(config_entries.OptionsFlow):
    """Handle OptionsFlow for E-ON Romania."""

    def __init__(self, config_entry):
        # Not named config_entry: Home Assistant now provides that attribute
        # itself and rejects assignments to it.
        self._entry = config_entry

    async def async_step_init(self, user_input=None):
        """Manage the options."""
        if user_input is not None:
            # We can only update 'options' here directly via async_create_entry 
            # or we enforce new data via async_update_entry if we want to change credentials too.
            updated_data = {
                **self._entry.data,
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            if (
                updated_data[CONF_USERNAME] != self._entry.data.get(CONF_USERNAME)
                or updated_data[CONF_PASSWORD] != self._entry.data.get(CONF_PASSWORD)
            ):
                # The saved session belongs to the old credentials.
                updated_data.pop(CONF_SESSION, None)
            updated_options = {
                CONF_UPDATE_INTERVAL: user_input[CONF_UPDATE_INTERVAL]
            }
            
            self.hass.config_entries.async_update_entry(
                self._entry,
                data=updated_data,
                options=updated_options
            )
            return self.async_create_entry(title="", data=updated_options)

        data_schema = vol.Schema({
            vol.Optional(CONF_USERNAME, default=self._entry.data.get(CONF_USERNAME, "")): str,
            vol.Optional(CONF_PASSWORD, default=self._entry.data.get(CONF_PASSWORD, "")): str,
            vol.Optional(CONF_UPDATE_INTERVAL, default=self._entry.options.get(
                CONF_UPDATE_INTERVAL,
                self._entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
            )): int,
        })

        return self.async_show_form(step_id="init", data_schema=data_schema)
