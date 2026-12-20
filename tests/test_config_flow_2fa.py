"""Config and reauth flows with the authenticator key (2FA) and the CAPTCHA error."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.staysnet import config_flow
from custom_components.staysnet.api import StaysAuthError, StaysCaptchaError
from custom_components.staysnet.const import (
    CONF_PASSWORD,
    CONF_PROPERTIES,
    CONF_TOTP_SECRET,
    CONF_USERNAME,
    DOMAIN,
)
from custom_components.staysnet.diagnostics import TO_REDACT

from .conftest import APT_ID

USER = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"}
KEY = "JBSWY3DPEHPK3PXP"
COMPONENT = Path(config_flow.__file__).parent


async def _start(hass: HomeAssistant, user_input: dict) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def test_key_is_stored_normalized_and_given_to_the_client(hass: HomeAssistant, mock_api) -> None:
    result = await _start(hass, {**USER, CONF_TOTP_SECRET: "jbsw y3dp ehpk 3pxp"})
    assert result["step_id"] == "properties"
    assert config_flow.StaysApi.call_args.args[1:] == ("user@example.com", "secret", KEY)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PROPERTIES: [APT_ID]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOTP_SECRET] == KEY


async def test_account_without_2fa_stores_no_key(hass: HomeAssistant, mock_api) -> None:
    result = await _start(hass, USER)
    assert config_flow.StaysApi.call_args.args[3] is None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PROPERTIES: [APT_ID]}
    )
    assert CONF_TOTP_SECRET not in result["data"]


async def test_six_digit_code_is_refused_before_any_login(hass: HomeAssistant, mock_api) -> None:
    result = await _start(hass, {**USER, CONF_TOTP_SECRET: "123456"})
    assert result["errors"] == {CONF_TOTP_SECRET: "totp_invalid_secret"}
    mock_api.async_login.assert_not_called()


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (StaysAuthError("totp_required"), "totp_required"),
        (StaysAuthError("totp_rejected"), "totp_rejected"),
        (StaysAuthError("totp_invalid_secret"), "totp_invalid_secret"),
        (StaysCaptchaError("refused"), "captcha"),
    ],
)
async def test_login_errors_have_their_own_message(hass: HomeAssistant, mock_api, error, key) -> None:
    mock_api.async_login.side_effect = error
    result = await _start(hass, USER)
    assert result["errors"] == {"base": key}


async def test_reauth_adds_the_key(hass: HomeAssistant, mock_api, config_entry) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)

    mock_api.async_login.side_effect = StaysAuthError("totp_required")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "secret"}
    )
    assert result["errors"] == {"base": "totp_required"}

    mock_api.async_login.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "secret", CONF_TOTP_SECRET: KEY.lower()}
    )
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_TOTP_SECRET] == KEY
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_reauth_keeps_the_stored_key(hass: HomeAssistant, mock_api, config_entry) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_TOTP_SECRET: KEY}
    )
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "new-pass"}
    )
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_PASSWORD] == "new-pass"
    assert config_entry.data[CONF_TOTP_SECRET] == KEY
    await hass.async_block_till_done()
    assert config_flow.StaysApi.call_args.args[1:] == ("user@example.com", "new-pass", KEY)
    await hass.config_entries.async_unload(config_entry.entry_id)


def test_key_is_redacted_in_diagnostics() -> None:
    assert CONF_TOTP_SECRET in TO_REDACT


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json", "translations/pt-BR.json"])
def test_every_new_text_is_translated(name: str) -> None:
    config = json.loads((COMPONENT / name).read_text(encoding="utf-8"))["config"]
    for key in ("totp_required", "totp_rejected", "totp_invalid_secret", "captcha"):
        assert config["error"][key]
    for step in ("user", "reauth_confirm"):
        assert config["step"][step]["data"][CONF_TOTP_SECRET]
        assert config["step"][step]["data_description"][CONF_TOTP_SECRET]
